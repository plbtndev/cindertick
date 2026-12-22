"""Broker wrapper against a scripted Alpaca client: no network."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest
import requests
from alpaca.common.exceptions import APIError
from alpaca.trading.requests import LimitOrderRequest, StopOrderRequest

from app import broker as broker_mod
from app.broker import HTTP_TIMEOUT, Broker, ExitFailed, OrderRejected, OrderUncertain, OtherShares


def api_error(status, message="nope"):
    http = NS(response=NS(status_code=status), request=None)
    return APIError(json.dumps({"code": status * 100000, "message": message}), http)


def order(**kw):
    base = dict.fromkeys(
        ["client_order_id", "order_type", "type", "order_class", "qty", "notional", "filled_qty", "filled_avg_price",
         "limit_price", "stop_price", "time_in_force", "submitted_at", "filled_at", "canceled_at", "expired_at", "replaced_at",
         "failed_at", "legs"]
    )
    return NS(**{**base, "id": "o1", "symbol": "AAA", "side": "sell", "status": "new", **kw})


def position(symbol="AAA", qty="10"):
    fields = ["avg_entry_price", "current_price", "market_value", "cost_basis", "unrealized_pl", "unrealized_plpc",
              "unrealized_intraday_pl", "change_today"]
    return NS(**dict.fromkeys(fields), symbol=symbol, side="long", qty=qty)


CLEAN = {"failed": {}, "unprotected": [], "unconfirmed": None}
BRACKET = [order(id="tp", type="limit", limit_price="12", qty="10",
                 legs=[order(id="sl", type="stop", stop_price="9", qty="10", status="held")])]


class FakeClient:
    """Each attribute is what the API would do; exceptions in it are raised."""

    def __init__(self):
        self.held = [position()]
        self.open = list(BRACKET)
        self.close_results = []  # exceptions or orders, used in turn
        self.submit_results = []
        self.by_client_id = None
        self.bulk = []
        self.submitted, self.cancelled, self.cancelled_all = [], [], 0

    @staticmethod
    def _give(x):
        if isinstance(x, Exception):
            raise x
        return x

    def get_all_positions(self):
        return self._give(self.held)

    def get_orders(self, filter):
        wanted = filter.symbols
        return [o for o in self.open if not wanted or o.symbol in wanted]

    def cancel_order_by_id(self, oid):
        self.cancelled.append(oid)
        self.open = [o for o in self.open if o.id != oid]

    def cancel_orders(self):
        self.cancelled_all += 1
        self.open = []

    def liquidate(self, symbol, oid="mkt"):
        """What an accepted close looks like while the market is closed."""
        qty = next(p.qty for p in self.held if p.symbol == symbol)
        self.open.append(order(id=oid, symbol=symbol, type="market", qty=qty))
        return self.open[-1]

    def close_position(self, symbol, close_options=None):
        self.close_qty = close_options and close_options.qty
        if not self.close_results:
            return self.liquidate(symbol)
        return self._give(self.close_results.pop(0) if len(self.close_results) > 1 else self.close_results[0])

    def close_all_positions(self, cancel_orders):
        for r in self._give(self.bulk):
            if r.status == 200:
                self.liquidate(r.symbol, f"bulk-{r.symbol}")
        return self.bulk

    def submit_order(self, order_data):
        self.submitted.append(order_data)
        return self._give(self.submit_results.pop(0)) if self.submit_results else order(id="new")

    @staticmethod
    def get_clock():
        """Alpaca's time, a little behind ours: orders made by a test just before count as later."""
        return NS(timestamp=datetime.now(timezone.utc) - timedelta(seconds=10))

    def get_order_by_client_id(self, cid):
        if self.by_client_id is None:
            raise api_error(404)
        return self._give(self.by_client_id)


@pytest.fixture
def b(monkeypatch):
    monkeypatch.setattr(broker_mod, "CLOSE_RETRY_SECONDS", 0)
    out = Broker("k", "s", paper=True)
    out.trading = FakeClient()
    return out


# -------------------------------------------------------------------- reads
def test_every_request_has_a_timeout(monkeypatch):
    seen = []

    def send(self, request, **kw):
        seen.append(kw["timeout"])
        raise requests.ConnectTimeout("stalled")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    br = Broker("k", "s", paper=True)
    with pytest.raises(requests.ConnectTimeout):
        br.clock()
    with pytest.raises(requests.ConnectTimeout):
        br.latest_prices(["AAA"])
    assert seen == [HTTP_TIMEOUT, HTTP_TIMEOUT]


def test_latest_prices_ignores_old_trades(b):
    now = datetime.now(timezone.utc)
    b.data = NS(get_stock_latest_trade=lambda req: {
        "NEW": NS(price=10, timestamp=now - timedelta(minutes=1)),
        "OLD": NS(price=10, timestamp=now - timedelta(hours=2)),
    })
    assert b.latest_prices(["NEW", "OLD"]) == {"NEW": 10.0}


# ---------------------------------------------------------------------- buy
@pytest.mark.parametrize(
    "tp, sl, cls, tif",
    [(12, 9, "bracket", "gtc"), (None, 9, "oto", "gtc"), (12, None, "oto", "gtc"), (None, None, None, "day")],
)
def test_buy_attaches_whichever_legs_are_given(b, tp, sl, cls, tif):
    b.buy("AAA", 5, tp, sl, "id1")
    req = b.trading.submitted[0]
    assert (req.order_class and req.order_class.value) == cls and req.time_in_force.value == tif
    assert (req.take_profit and req.take_profit.limit_price) == tp
    assert (req.stop_loss and req.stop_loss.stop_price) == sl


def test_buy_found_after_an_error_counts_as_sent(b):
    # 504, SDK retry, then "client_order_id must be unique": the first one got through
    b.trading.submit_results = [api_error(422, "client_order_id must be unique")]
    b.trading.by_client_id = order(id="real", side="buy")
    assert b.buy("AAA", 5, 12, 9, "id1")["id"] == "real"


def test_buy_rejected(b):
    b.trading.submit_results = [api_error(403)]
    b.trading.by_client_id = api_error(404)
    with pytest.raises(OrderRejected):
        b.buy("AAA", 5, 12, 9, "id1")


@pytest.mark.parametrize(
    "failure, lookup",
    [
        (requests.ReadTimeout(), api_error(404)),  # may still be on its way
        (requests.ReadTimeout(), requests.ReadTimeout()),
        (api_error(403), requests.ReadTimeout()),
        (api_error(504), api_error(404)),
    ],
)
def test_buy_uncertain(b, failure, lookup):
    b.trading.submit_results = [failure]
    b.trading.by_client_id = lookup
    with pytest.raises(OrderUncertain):
        b.buy("AAA", 5, 12, 9, "id1")


# --------------------------------------------------------------------- exit
def test_exit_cancels_both_legs_and_waits_for_the_shares(b):
    b.trading.close_results = [api_error(403, "insufficient qty"), order(id="mkt", type="market")]
    assert b.exit_position("AAA")["id"] == "mkt"
    assert sorted(b.trading.cancelled) == ["sl", "tp"] and b.trading.submitted == []


def test_failed_exit_puts_the_protection_back(b):
    b.trading.close_results = [api_error(403)]
    with pytest.raises(ExitFailed) as e:
        b.exit_position("AAA")
    assert e.value.unprotected is False and e.value.selling is False
    req = b.trading.submitted[0]
    assert req.order_class.value == "oco" and req.qty == 10 and req.side.value == "sell"
    assert req.take_profit.limit_price == 12 and req.stop_loss.stop_price == 9


@pytest.mark.parametrize(
    "leg, kind", [(dict(type="stop", stop_price="9"), StopOrderRequest), (dict(type="limit", limit_price="12"), LimitOrderRequest)]
)
def test_failed_exit_restores_a_single_leg(b, leg, kind):
    b.trading.open = [order(id="leg", qty="10", **leg)]
    b.trading.close_results = [api_error(403)]
    with pytest.raises(ExitFailed) as e:
        b.exit_position("AAA")
    assert isinstance(b.trading.submitted[0], kind) and e.value.unprotected is False


def test_failed_exit_says_when_the_position_is_unprotected(b):
    b.trading.close_results = [api_error(403)]
    b.trading.submit_results = [api_error(500)] * 10
    with pytest.raises(ExitFailed) as e:
        b.exit_position("AAA")
    assert e.value.unprotected is True and "could not restore" in str(e.value)


def test_exit_timeout_that_went_through_is_not_an_error(b):
    b.trading.close_results = [requests.ReadTimeout()]
    cancel = b.trading.cancel_order_by_id

    def cancel_then_market(oid):  # the close order shows up at Alpaca
        cancel(oid)
        b.trading.open = [o for o in b.trading.open if o.type == "market"] + (
            [] if any(o.type == "market" for o in b.trading.open) else [order(id="mkt", type="market", qty="10")]
        )

    b.trading.cancel_order_by_id = cancel_then_market
    assert b.exit_position("AAA")["id"] == "mkt"
    assert b.trading.submitted == []


def test_exit_of_a_position_that_is_already_gone(b):
    b.trading.held = []
    b.trading.close_results = [api_error(404)]
    assert b.exit_position("AAA")["status"] == "no_position"


# ---------------------------------------------------------------- close all
def bulk(symbol, status):
    return NS(symbol=symbol, status=status, body=None)


def test_close_all_reports_each_symbol(b):
    b.trading.held = [position("AAA"), position("BBB")]
    b.trading.bulk = [bulk("AAA", 500), bulk("BBB", 200)]
    b.trading.close_results = [api_error(403)]
    b.trading.submit_results = [api_error(500)] * 10
    out = b.close_all()
    assert out["submitted"] == ["BBB"]
    assert list(out["failed"]) == ["AAA"] and out["unprotected"] == ["AAA"]


def test_close_all_retries_a_failed_symbol(b):
    b.trading.bulk = [bulk("AAA", 500)]
    assert b.close_all() == {"submitted": ["AAA"], **CLEAN}


def test_close_all_cancels_pending_buys_without_positions(b):
    b.trading.held = []
    b.trading.open = [order(id="b1", side="buy")]
    assert b.close_all() == {"submitted": [], **CLEAN}
    assert b.trading.cancelled_all == 1


def test_close_all_reports_a_buy_it_could_not_cancel(b):
    b.trading.held = []
    b.trading.open = [order(id="b1", side="buy", symbol="CCC")]
    b.trading.cancel_orders = lambda: (_ for _ in ()).throw(requests.ReadTimeout())
    assert "CCC" in b.close_all()["failed"]


def test_close_all_catches_a_buy_that_fills_while_being_cancelled(b):
    t = b.trading
    t.held, t.cancel_orders = [], lambda: None
    t.open = [order(id="b1", side="buy", symbol="CCC", type="market", status="pending_cancel")]
    reads = []
    get_orders = t.get_orders

    def fills_on_the_third_read(filter):
        reads.append(1)
        if len(reads) == 3:
            t.open, t.held = [], [position("CCC")]
        return get_orders(filter)

    t.get_orders = fills_on_the_third_read
    assert b.close_all() == {"submitted": ["CCC"], **CLEAN}


def test_close_all_keeps_what_it_knows_when_the_last_check_fails(b):
    b.trading.bulk = [bulk("AAA", 500)]
    b.trading.close_results = [api_error(403)]
    submit = b.trading.submit_order

    def last_submit(order_data):
        if len(b.trading.submitted) == 9:  # the final try; everything after it times out
            b.trading.get_orders = lambda filter: (_ for _ in ()).throw(requests.ReadTimeout("down"))
        return submit(order_data)

    b.trading.submit_order = last_submit
    b.trading.submit_results = [api_error(500)] * 10
    out = b.close_all()
    assert out["unprotected"] == ["AAA"] and "AAA" in out["failed"] and out["unconfirmed"] == "down"


def test_close_all_reports_another_order_left_open(b):
    b.trading.held = []
    b.trading.open = [order(id="s1", symbol="DDD", type="limit", limit_price="5", qty="1")]
    b.trading.cancel_orders = lambda: None
    assert "DDD" in b.close_all()["failed"]


def sales_that_fill_at_once(t, lag=0, rejected=False):
    """Market sales leave the open orders on the first read after they are placed. The
    position goes too, unless `rejected`, but is still listed for `lag` more reads."""
    get_orders, held, left = t.get_orders, t.get_all_positions, {"sold": False, "lag": 0}

    def orders(filter):
        out = get_orders(filter)
        sales = [o for o in t.open if o.type == "market"]
        if sales:
            t.open = [o for o in t.open if o not in sales]
            left.update(sold=not rejected, lag=lag)
        return out

    def positions():
        if not left["sold"]:
            return held()
        if left["lag"]:
            left["lag"] -= 1
            return held()
        return []

    t.get_orders, t.get_all_positions = orders, positions


def test_close_all_waits_for_the_position_list_to_catch_up(b):
    b.trading.bulk = [bulk("AAA", 200)]
    sales_that_fill_at_once(b.trading, lag=3)
    assert b.close_all() == {"submitted": ["AAA"], **CLEAN}


def test_close_all_warns_about_a_sale_that_did_not_happen(b):
    b.trading.bulk = [bulk("AAA", 200)]
    sales_that_fill_at_once(b.trading, rejected=True)
    out = b.close_all()
    assert out["unprotected"] == ["AAA"] and out["submitted"] == []
    assert "still open. AAA is not fully covered by a stop-loss" in out["failed"]["AAA"]


def test_close_all_names_an_unsold_position_when_its_protection_cannot_be_checked(b):
    b.trading.bulk = [bulk("AAA", 200)]
    sales_that_fill_at_once(b.trading, rejected=True)
    b._exposure = lambda: (_ for _ in ()).throw(requests.ReadTimeout("down"))
    out = b.close_all()
    assert out["submitted"] == [] and out["failed"] == {"AAA": "The position is still open"}
    assert out["unconfirmed"] == "down"


def filled_sale(qty="10", minutes_ago=0):
    at = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return order(id=f"sold-{qty}-{minutes_ago}", type="market", status="filled", filled_qty=qty,
                 submitted_at=at, filled_at=at)


@pytest.mark.parametrize("order_left", [False, True])
def test_close_all_drops_a_failure_once_the_position_is_sold(b, order_left):
    b.trading.bulk, b.trading.close_results = [bulk("AAA", 500)], [api_error(403)]
    b.trading.submit_results = [api_error(500)] * 10
    submit = b.trading.submit_order

    def sold_meanwhile(order_data):
        if len(b.trading.submitted) == 9:  # the last try to put the stop-loss back
            b.trading.held = []
            left = order(id="s1", type="limit", limit_price="12", qty="10")
            b.trading.open = [left] if order_left else [filled_sale()]
        return submit(order_data)

    b.trading.submit_order = sold_meanwhile
    out = b.close_all()
    if order_left:  # still needs a look
        assert out["submitted"] == [] and "AAA" in out["failed"]
    else:
        assert out == {"submitted": ["AAA"], **CLEAN}


def after_the_last_order_wait(b, change):
    """Run `change` once the final wait for open orders is over, before positions are read."""
    reads, not_closing = [], b._not_closing

    def read():
        reads.append(1)
        if len(reads) == 2:  # the first one is for closing one by one
            change()
        return not_closing()

    b._not_closing = read


@pytest.mark.parametrize("late_buy", [None, "open", "filled"])
def test_close_all_looks_again_after_waiting_for_positions(b, late_buy):
    """The position is sold and its order ends while we wait for the position list. A buy
    that could not be cancelled may still be open at the next look, or have just filled."""
    t = b.trading
    t.bulk, t.close_results, t.submit_results = [bulk("AAA", 500)], [api_error(403)], [api_error(500)] * 10
    get_orders = t.get_orders

    def next_look(filter):
        t.get_orders = get_orders
        if late_buy == "filled":
            t.held = [position()]
        return [order(id="b1", side="buy", type="market", qty="10")] if late_buy == "open" else []

    def sold():
        t.held, t.open, t.get_orders = [], [filled_sale()], next_look

    after_the_last_order_wait(b, sold)
    out = b.close_all()
    if late_buy:
        assert out["submitted"] == [] and "AAA" in out["failed"]
        assert out["unprotected"] == ["AAA"]  # its shares may not be listed yet
    else:
        assert out == {"submitted": ["AAA"], **CLEAN}


def late_buy(qty="5", minutes_ago=0):
    at = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return order(id="late", side="buy", type="market", status="filled", filled_qty=qty,
                 submitted_at=at, filled_at=at)


@pytest.mark.parametrize(
    "sale",
    [None, "too small", "too early", "late buy", "before the read", "partly before the read", "no clock",
     "no clock at first", "clocks apart"],
)
def test_close_all_keeps_the_warning_for_shares_that_vanish_unsold(b, sale):
    """The position list may lag behind, also for shares that just arrived: not seeing a
    position proves nothing. Only sales of all its shares, and of those bought since, do."""
    t = b.trading
    t.bulk, t.close_results, t.submit_results = [bulk("AAA", 500)], [api_error(403)], [api_error(500)] * 10
    found = {
        None: [],
        "too small": [filled_sale("9")],
        "too early": [filled_sale(minutes_ago=5)],
        "late buy": [filled_sale("10"), late_buy("5")],  # its 5 shares aren't listed yet
        # 5 of the 10 sold just before the read, which saw the other 5; a late buy adds 5
        "before the read": [filled_sale("5", minutes_ago=0.5), late_buy("5"), filled_sale("5")],
        # placed before the read, which saw 5 of the 10 sold; cancelled after it
        "partly before the read": [order(id="part", type="market", status="canceled", filled_qty="5",
                                         submitted_at=datetime.now(timezone.utc) - timedelta(seconds=30),
                                         canceled_at=datetime.now(timezone.utc))],
        "no clock": [filled_sale("10")],
        "no clock at first": [filled_sale("10")],  # when the sales were sent
        # Alpaca's clock is 5 minutes behind ours: the late buy is recent on its clock
        "clocks apart": [filled_sale("10", minutes_ago=4.99), late_buy("5", minutes_ago=5)],
    }[sale]
    if sale in ("before the read", "partly before the read"):
        t.held = [position(qty="5")]
    if sale == "no clock":
        t.get_clock = lambda: (_ for _ in ()).throw(requests.ReadTimeout("down"))
    if sale == "no clock at first":
        t.get_clock = failing_first(t.get_clock)
    if sale == "clocks apart":
        t.get_clock = lambda: NS(timestamp=datetime.now(timezone.utc) - timedelta(minutes=5))
    after_the_last_order_wait(b, lambda: setattr(t, "held", []) or setattr(t, "open", found))
    out = b.close_all()
    assert out["submitted"] == [] and out["unprotected"] == ["AAA"] and out["unconfirmed"] is None
    assert "AAA is not fully covered by a stop-loss" in out["failed"]["AAA"]


def test_close_all_does_not_count_a_sale_that_the_position_check_already_saw(b):
    """5 of 10 shares sell just as the positions are read, so the read shows 5. Then a late
    buy of 5 fills and 5 more sell: 5 shares are left, which the list doesn't show yet."""
    t = b.trading
    t.bulk, t.close_results, t.submit_results = [bulk("AAA", 500)], [api_error(403)], [api_error(500)] * 10
    t.get_clock = lambda: NS(timestamp=datetime.now(timezone.utc))  # exactly Alpaca's time
    reads = []

    def positions():
        if not reads:  # the sale is just in time for this read
            t.open.append(filled_sale("5"))
            t.held = [position(qty="5")]
        reads.append(1)
        return t.held

    t.get_all_positions = positions
    later = [late_buy("5"), filled_sale("5", minutes_ago=-0.01)]
    after_the_last_order_wait(b, lambda: setattr(t, "held", []) or t.open.extend(later))
    out = b.close_all()
    assert out["submitted"] == [] and out["unprotected"] == ["AAA"]


def test_close_all_drops_a_failure_once_the_late_shares_are_sold_too(b):
    t = b.trading
    t.bulk, t.close_results, t.submit_results = [bulk("AAA", 500)], [api_error(403)], [api_error(500)] * 10
    found = [late_buy("5"), filled_sale("15")]
    after_the_last_order_wait(b, lambda: setattr(t, "held", []) or setattr(t, "open", found))
    assert b.close_all() == {"submitted": ["AAA"], **CLEAN}


@pytest.mark.parametrize("late", [None, "5", "filled meanwhile"])
def test_close_all_counts_late_shares_against_a_sale_of_what_is_listed(b, late):
    """The position is still listed and an order sells all of what the list shows, but
    shares that a late buy added may not be listed yet. The sale may also fill between
    the look at open orders and the one at past orders: it counts once."""
    t = b.trading
    t.bulk, t.close_results, t.submit_results = [bulk("AAA", 500)], [api_error(403)], [api_error(500)] * 10
    sale = order(id="s1", type="market", qty="10", submitted_at=datetime.now(timezone.utc))
    found = [sale] + ([late_buy("5")] if late else [])
    after_the_last_order_wait(b, lambda: setattr(t, "open", found))
    if late == "filled meanwhile":
        history = b._history

        def filled_first(*args):
            sale.status, sale.filled_qty, sale.filled_at = "filled", "10", datetime.now(timezone.utc)
            return history(*args)

        b._history = filled_first
    out = b.close_all()
    if late:
        assert out["submitted"] == [] and out["unprotected"] == ["AAA"]
        assert "AAA is not fully covered by a stop-loss" in out["failed"]["AAA"]
    else:
        assert out == {"submitted": ["AAA"], **CLEAN}


def test_close_all_keeps_the_warning_when_the_position_is_gone_from_the_last_look(b):
    """Still listed while we wait, gone from the list when its stop-loss is looked at:
    that proves neither a sale nor a stop-loss."""
    t = b.trading
    t.bulk, t.close_results, t.submit_results = [bulk("AAA", 500)], [api_error(403)], [api_error(500)] * 10
    reads, not_closing = [], b._not_closing

    def read():
        reads.append(1)
        out = not_closing()
        if len(reads) == 1 + broker_mod.CLOSE_ATTEMPTS:  # the last look while waiting
            t.held = []
        return out

    b._not_closing = read
    out = b.close_all()
    assert out["submitted"] == [] and out["unprotected"] == ["AAA"]
    assert "AAA is not fully covered by a stop-loss" in out["failed"]["AAA"]


def test_close_all_reports_every_warning_when_a_later_check_fails(b):
    """Two failures are proven sold, but the second proof can't be read. The first must
    not leave a warning behind without its failure: the engine looks each one up."""
    t = b.trading
    t.held = [position("AAA"), position("BBB")]
    t.bulk, t.close_results = [bulk("AAA", 500), bulk("BBB", 500)], [api_error(403)]
    t.submit_results = [api_error(500)] * 20
    sold = [filled_sale(), NS(**{**vars(filled_sale()), "id": "sold-b", "symbol": "BBB"})]
    after_the_last_order_wait(b, lambda: setattr(t, "held", []) or setattr(t, "open", sold))
    history, calls = b._history, []

    def flaky(*args):
        calls.append(1)
        if len(calls) > 1:
            raise requests.ReadTimeout("down")
        return history(*args)

    b._history = flaky
    out = b.close_all()
    assert out["unconfirmed"] == "down" and out["unprotected"]
    assert all(sym in out["failed"] for sym in out["unprotected"])


def failing_first(read):
    calls = []

    def later():
        calls.append(1)
        if len(calls) == 1:
            raise requests.ReadTimeout("down")
        return read()

    return later


def test_close_all_keeps_what_the_position_list_showed_before_it_stopped_answering(b):
    t = b.trading
    t.bulk = [bulk("AAA", 200)]
    sales_that_fill_at_once(t, rejected=True)
    after_the_last_order_wait(b, lambda: setattr(b, "_not_closing", failing_after_one(b._not_closing)))
    out = b.close_all()
    assert out["submitted"] == [] and out["failed"] == {"AAA": "The position is still open"}
    assert out["unconfirmed"] == "down"


def failing_after_one(read):
    calls = []

    def once():
        calls.append(1)
        if len(calls) > 1:
            raise requests.ReadTimeout("down")
        return read()

    return once


def test_close_all_drops_the_warning_once_the_stop_loss_is_back(b):
    t = b.trading
    t.bulk, t.close_results, t.submit_results = [bulk("AAA", 500)], [api_error(403)], [api_error(500)] * 10
    after_the_last_order_wait(b, lambda: t.open.extend(BRACKET))
    out = b.close_all()
    assert out["unprotected"] == [] and "AAA" in out["failed"]


@pytest.mark.parametrize("held", ["10", "1.5"])
def test_close_all_says_when_what_was_put_back_has_no_stop_loss(b, held):
    b.trading.held = [position(qty=held)]
    b.trading.open = [order(id="tp", type="limit", limit_price="12", qty="10")]
    b.trading.bulk, b.trading.close_results = [bulk("AAA", 500)], [api_error(403)]
    out = b.close_all()
    assert out["unprotected"] == ["AAA"]
    assert "was put back." in out["failed"]["AAA"]
    assert "AAA is not fully covered by a stop-loss" in out["failed"]["AAA"]


def test_close_all_does_not_warn_about_an_unsold_position_that_kept_its_stop_loss(b):
    b.trading.bulk = [bulk("AAA", 200)]
    b.trading.cancel_orders = lambda: None  # the bracket stays
    b.trading.close_all_positions = lambda cancel_orders: b.trading.liquidate("AAA") and b.trading.bulk
    sales_that_fill_at_once(b.trading, rejected=True)
    out = b.close_all()
    assert out["unprotected"] == [] and "AAA" in out["failed"]


def test_close_all_closes_a_short(b):
    b.trading.open = []
    b.trading.held = [position("SSS", "-5")]
    b.trading.held[0].side = "short"
    b.trading.bulk = [bulk("SSS", 500)]
    b.trading.close_position = lambda s, options=None: b.trading.open.append(order(id="c", symbol=s, side="buy", type="market", qty="5")) or b.trading.open[-1]
    assert b.close_all() == {"submitted": ["SSS"], **CLEAN}


# ------------------------------------------------- what counts as protection
@pytest.mark.parametrize("submit_fails", [False, True])
def test_partial_market_sell_is_not_a_complete_close(b, submit_fails):
    half = order(id="half", type="market", qty="5")
    b.trading.open = [*BRACKET, half]
    b.trading.close_results = [api_error(403)]

    def cancel(oid):
        b.trading.cancelled.append(oid)
        if oid != "half":  # this one can't be cancelled
            b.trading.open = [o for o in b.trading.open if o.id != oid]

    b.trading.cancel_order_by_id = cancel
    b.trading.submit_results = [api_error(500)] * 10 if submit_fails else []
    with pytest.raises(ExitFailed) as e:
        b.exit_position("AAA")
    assert e.value.unprotected is submit_fails
    assert submit_fails or e.value.selling is True  # the stop doesn't cover those yet
    assert {r.qty for r in b.trading.submitted} == {5}  # the other five, never more than is held


@pytest.mark.parametrize(
    "sell, stop, exposed", [("10", None, False), ("5", "5", False), ("5", None, True), (None, "5", True), (None, None, True)]
)
def test_exposed_shares_are_neither_being_sold_nor_covered(b, sell, stop, exposed):
    b.trading.open = [order(id="m", type="market", qty=sell)] if sell else []
    b.trading.open += [order(id="s", type="stop", stop_price="9", qty=stop)] if stop else []
    assert b.exposed() == ({"AAA"} if exposed else set())


def test_exit_waits_for_a_pending_buy_before_it_touches_the_stop(b):
    t, log = b.trading, []
    t.open = [order(id="buy", side="buy", type="market", qty="5"), *BRACKET]
    get_orders, cancel, close = t.get_orders, t.cancel_order_by_id, t.close_position

    def slow_cancel(oid):
        log.append(oid)
        if oid == "buy":
            t.open[0].status = "pending_cancel"
        else:
            cancel(oid)

    def slow_get(filter):
        out = get_orders(filter)
        if log == ["buy"]:
            log.append("still there")
        elif log == ["buy", "still there"]:
            log.append("gone")
            t.open, t.held = list(BRACKET), [position("AAA", "12")]  # two more shares got in
            out = t.open
        return out

    t.cancel_order_by_id, t.get_orders = slow_cancel, slow_get
    t.close_position = lambda s, options: log.append("sell") or close(s)
    assert b.exit_position("AAA")["qty"] == 12
    assert log[:3] == ["buy", "still there", "gone"] and sorted(log[3:5]) == ["sl", "tp"] and log[5] == "sell"


@pytest.mark.parametrize("held, has_stop", [("10", True), ("15", True), ("10", False)])
@pytest.mark.parametrize("lookup_fails", [True, False])
def test_exit_keeps_the_stop_while_a_buy_cannot_be_ended(b, held, has_stop, lookup_fails):
    t = b.trading
    t.held = [position(qty=held)]
    t.open = [order(id="buy", side="buy", type="market", qty="5"), *(BRACKET if has_stop else [])]
    cancel, get_orders = t.cancel_order_by_id, t.get_orders

    def stuck(oid):
        t.cancelled.append(oid) if oid == "buy" else cancel(oid)
        if oid == "buy" and lookup_fails:
            t.get_orders = lambda filter: (_ for _ in ()).throw(requests.ReadTimeout())

    t.cancel_order_by_id = stuck
    if has_stop:
        with pytest.raises(ExitFailed) as e:
            b.exit_position("AAA")
        assert t.cancelled == ["buy"]
        # what can't be confirmed counts as unprotected
        assert e.value.unprotected is (lookup_fails or held == "15")
        assert ("10 of 15" in str(e.value)) is (held == "15" and not lookup_fails)
    else:
        assert b.exit_position("AAA")["id"] == "mkt"  # nothing protects it: sell now


T0 = datetime(2026, 1, 5, 15, tzinfo=timezone.utc)


def at(minutes):
    return None if minutes is None else T0 + timedelta(minutes=minutes)


def our_buy(b, ended=1, **kw):
    """Placed at T0, partly filled, the rest cancelled."""
    return b._order(order(**{"id": "b1", "side": "buy", "filled_qty": "10", "submitted_at": T0, "status": "canceled",
                             "canceled_at": at(ended), **kw}))


@pytest.mark.parametrize(
    "other, expected",
    [
        (dict(filled_qty="5", filled_at=at(60), status="filled"), True),
        (dict(filled_qty="5", filled_at=at(-60), status="filled"), False),  # from before our buy
        (dict(filled_qty="5"), True),  # still filling
        (dict(), True),  # may fill any moment
        (dict(canceled_at=at(60), status="canceled"), False),
        (dict(filled_qty="5", filled_at=at(60), status="filled", id="b1"), False),  # our own
    ],
)
def test_trades_since_notices_other_buys(b, other, expected):
    b.trading.open = [order(**{"id": "u", "side": "buy", **other})]
    assert b.trades_since(our_buy(b))["others_bought"] is expected


def test_trades_since_adds_up_every_order_of_the_symbol(b):
    stop = order(id="sl", filled_qty="3", status="filled", filled_at=at(60))
    target = order(id="tp", filled_qty="1", status="canceled", canceled_at=at(60), legs=[stop])
    b.trading.open = [
        order(id="b1", side="buy", filled_qty="10", status="canceled", canceled_at=at(1), legs=[target]),
        stop,  # listed on its own as well: counts once
        order(id="u1", side="buy", filled_qty="5", submitted_at=at(-60), status="filled", filled_at=at(60)),
        order(id="u2", filled_qty="2", submitted_at=at(60), status="partially_filled"),
        order(id="u3", filled_qty="7", submitted_at=at(-60), status="filled", filled_at=at(-60)),
        order(id="u4", filled_qty="7", submitted_at=at(-60), status="rejected"),
        order(id="u5", submitted_at=at(60)),
    ]
    assert b.trades_since(our_buy(b))["net"] == 10 - 1 - 3 + 5 - 2
    b.trading.open = []  # the list is behind: the buy itself still counts
    assert b.trades_since(our_buy(b))["net"] == 10


@pytest.mark.parametrize("side, net", [("buy", 15), ("sell", 10)])
@pytest.mark.parametrize("minute", [-3, -5.5])
def test_trades_between_reading_the_position_and_the_buy_never_hide_shares(b, side, net, minute):
    """The position was read at -5 and may or may not include these: assume the higher number."""
    b.trading.open = [order(id="u", side=side, filled_qty="5", status="filled", filled_at=at(minute))]
    assert b.trades_since(our_buy(b), at(-5).isoformat())["net"] == net


def test_trades_since_reads_the_whole_history(b, monkeypatch):
    monkeypatch.setattr(broker_mod, "HISTORY_PAGE", 2)
    orders = [order(id=f"u{i}", side="buy", filled_qty="1", status="filled", submitted_at=at(i), filled_at=at(i))
              for i in range(9, 0, -1)]
    filters = []

    def get_orders(filter):
        filters.append(filter)
        return [o for o in orders if filter.until is None or o.submitted_at <= filter.until][:2]

    b.trading.get_orders = get_orders
    assert b.trades_since(our_buy(b))["net"] == 10 + 9
    assert all(at(-101 * 1440) < f.after < at(-99 * 1440) for f in filters)  # no order lives longer
    assert filters[0].status.value == "all" and filters[0].nested is True and filters[0].symbols == ["AAA"]
    monkeypatch.setattr(broker_mod, "HISTORY_PAGES", 3)
    with pytest.raises(RuntimeError, match="too many"):
        b.trades_since(our_buy(b))


def test_new_stop_next_to_an_unknown_position_is_not_called_safe(b):
    t = b.trading
    t.open = [order(id="buy", side="buy", type="market", qty="9")]

    def stuck(oid):
        t.cancelled.append(oid)
        t.open, t.held = [*t.open, *BRACKET], requests.ReadTimeout("down")

    t.cancel_order_by_id = stuck
    with pytest.raises(ExitFailed) as e:
        b.exit_position("AAA")
    assert e.value.unprotected is True and t.cancelled == ["buy"]


@pytest.mark.parametrize("held", ["10", "100", "1234567", "123.456789"])
def test_late_shares_are_sold_by_number(b, held):
    b.trading.held = [position(qty=held)]
    assert b.exit_position("AAA", only=float(held))["id"] == "mkt" and b.trading.close_qty == held
    b.trading.open = list(BRACKET)
    assert b.exit_position("AAA")["id"] == "mkt" and b.trading.close_qty is None


@pytest.mark.parametrize("held, other_buy", [("15", False), ("10", True)])
def test_late_shares_are_left_alone_next_to_others(b, held, other_buy):
    b.trading.held = [position(qty=held)]
    b.trading.open = [*BRACKET, *([order(id="u", side="buy", type="limit", qty="5")] if other_buy else [])]
    with pytest.raises(OtherShares):
        b.exit_position("AAA", only=10)
    assert b.trading.cancelled == [] and not hasattr(b.trading, "close_qty")


@pytest.mark.parametrize("lookup_fails", [False, True])
def test_shares_that_arrive_while_waiting_for_a_buy_are_reported(b, lookup_fails):
    t = b.trading
    t.open = [order(id="buy", side="buy", type="market", qty="9"), *BRACKET]

    def stuck(oid):
        t.cancelled.append(oid)
        t.held = requests.ReadTimeout("down") if lookup_fails else [position(qty="15")]

    t.cancel_order_by_id = stuck
    with pytest.raises(ExitFailed) as e:
        b.exit_position("AAA")
    assert e.value.unprotected is True and t.cancelled == ["buy"]
    assert ("can't be asked" if lookup_fails else "10 of 15") in str(e.value)


def test_exit_does_not_cancel_a_close_that_is_already_waiting(b):
    b.trading.open = [order(id="mkt", type="market", qty="10")]
    assert b.exit_position("AAA")["id"] == "mkt" and b.trading.cancelled == []


def test_stop_being_cancelled_is_not_protection(b):
    b.trading.open = [order(id="sl", type="stop", stop_price="9", qty="10")]
    b.trading.close_results = [api_error(403)]

    def cancel(oid):
        b.trading.open[0].status = "pending_cancel"  # and it stays that way

    b.trading.cancel_order_by_id = cancel
    with pytest.raises(ExitFailed) as e:
        b.exit_position("AAA")
    assert e.value.unprotected is True and "still being cancelled" in str(e.value)


@pytest.mark.parametrize(
    "orders, safe",
    [
        (BRACKET, True),
        ([order(type="stop", stop_price="9", qty="10")], True),
        ([order(type="stop", stop_price="9", qty="4")], False),  # covers only a part
        ([order(type="stop", stop_price="9", qty="10", filled_qty="6")], False),
        ([order(type="limit", limit_price="12", qty="10")], False),  # a target is no stop
        ([order(type="stop", stop_price="9", qty="10", status="pending_cancel")], False),
        # exits of a buy that has only partly filled are not active yet
        ([order(id="in", side="buy", type="market", status="partially_filled", legs=BRACKET)], False),
        ([order(id="in", side="buy", type="market", status="filled", legs=BRACKET)], True),
        ([], False),
    ],
)
def test_stop_protected(b, orders, safe):
    b.trading.open = orders
    assert b.stop_protected() == ({"AAA"} if safe else set())


@pytest.mark.parametrize("stop_qty, safe", [("10", False), ("10.5", True)])
def test_fraction_without_a_stop_is_not_protected(b, stop_qty, safe):
    b.trading.held = [position("AAA", "10.5")]
    b.trading.open = [order(type="stop", stop_price="9", qty=stop_qty)]
    assert b.stop_protected() == ({"AAA"} if safe else set())


@pytest.mark.parametrize("cancel_works", [True, False])
def test_failed_exit_flags_the_uncovered_fraction(b, cancel_works):
    b.trading.held = [position("AAA", "10.5")]
    b.trading.close_results = [api_error(403)]
    if not cancel_works:
        b.trading.cancel_order_by_id = lambda oid: None
    with pytest.raises(ExitFailed) as e:
        b.exit_position("AAA")
    assert e.value.unprotected is True and "0.5 share is not covered" in str(e.value)
    assert [r.qty for r in b.trading.submitted] == ([10] if cancel_works else [])


def test_close_all_reports_a_market_sell_without_a_position(b):
    b.trading.held = []
    b.trading.open = [order(id="s1", symbol="DDD", type="market", qty="1")]
    b.trading.cancel_orders = lambda: None
    assert "DDD" in b.close_all()["failed"]


def test_trades_since_counts_only_sales_of_this_buy_as_sold(b):
    def sell(oid, minutes, filled):
        return order(id=oid, filled_qty=filled, submitted_at=at(minutes), filled_at=at(90), status="filled")

    b.trading.open = [
        order(id="b1", side="buy", legs=[order(id="tp", legs=[sell("own-leg", 0, "3")])]),
        sell("earlier", -1, "10"),  # of a holding from before the buy
        sell("while-buying", 0.5, "10"),  # may have filled before the buy did
        sell("later", 2, "1.5"),
        sell("unfilled", 2, None),
    ]
    assert b.trades_since(our_buy(b))["sold"] == 4.5
    # no end known: only its own exits are certain
    assert b.trades_since(our_buy(b, ended=None))["sold"] == 3


def placed(req, **kw):
    """How Alpaca lists exits it accepted: the stop waits under the target, with its own id."""
    leg = order(id="own-sl", client_order_id="alpacas", type="stop", stop_price="9", qty=req.qty, status="held")
    return order(id="own", client_order_id=req.client_order_id, type="limit", limit_price="12", qty=req.qty, legs=[leg])


@pytest.mark.parametrize("users_stop", [None, "5", "2"])
def test_protect_covers_its_shares_next_to_the_users(b, users_stop):
    b.trading.held = [position("AAA", "15")]
    users = [order(id="u", client_order_id="mine", type="stop", stop_price="8", qty=users_stop)] if users_stop else []
    b.trading.open = list(users)
    assert b.protect("AAA", 10, 12, 9, "bot-1") and [r.qty for r in b.trading.submitted] == [10]
    b.trading.open = [*users, placed(b.trading.submitted[0])]
    assert b.protect("AAA", 10, 12, 9, "bot-1") and len(b.trading.submitted) == 1  # safe to repeat


def test_protect_never_covers_more_than_is_held(b):
    b.trading.held = [position("AAA", "15")]
    b.trading.open = [order(id="u", type="stop", stop_price="8", qty="12")]
    assert b.protect("AAA", 10, 12, 9, "bot-1") and [r.qty for r in b.trading.submitted] == [3]


def test_protect_leaves_the_fraction_to_the_stop_check(b):
    b.trading.held = [position("AAA", "14.5")]
    b.trading.open = []
    assert b.protect("AAA", 9.5, 12, 9, "bot-1") and [r.qty for r in b.trading.submitted] == [9]
    b.trading.open = [placed(b.trading.submitted[0]), order(id="u", type="stop", stop_price="8", qty="5")]
    assert b.stop_protected() == set()


def test_exits_accepted_without_an_answer_are_not_placed_twice(b):
    b.trading.held = [position("AAA", "15")]
    b.trading.open = [order(id="u", type="stop", stop_price="8", qty="5")]
    b.trading.submit_results = [requests.ReadTimeout()]
    b.trading.by_client_id = order(id="own", type="limit", limit_price="12", qty="10")
    assert b.protect("AAA", 10, 12, 9, "bot-1") and len(b.trading.submitted) == 1


def test_the_users_stop_does_not_hide_that_placing_exits_failed(b):
    b.trading.held = [position("AAA", "15")]
    b.trading.open = [order(id="u", type="stop", stop_price="8", qty="5")]
    b.trading.submit_results = [api_error(500)] * 10
    with pytest.raises(ExitFailed):
        b.protect("AAA", 5, 12, 9, "bot-1")
    assert len({r.client_order_id for r in b.trading.submitted}) == 1  # Alpaca refuses an id it already has


def test_protect_says_when_there_is_no_position(b):
    b.trading.held = []
    assert b.protect("AAA", 4, 12, 9, "bot-1") is False and b.trading.submitted == []


def test_protect_covers_a_partial_fill_once(b):
    b.trading.open = []
    assert b.protect("AAA", 4, 12, 9, "bot-1") is True
    assert b.trading.submitted[0].qty == 4 and b.trading.submitted[0].stop_loss.stop_price == 9
    b.trading.open = list(BRACKET)  # every share held has a stop now
    b.protect("AAA", 4, 12, 9, "bot-1")
    assert len(b.trading.submitted) == 1


def test_protect_failure_is_unprotected(b):
    b.trading.open = []
    b.trading.submit_results = [api_error(422)] * 10
    with pytest.raises(ExitFailed) as e:
        b.protect("AAA", 4, 12, 9, "bot-1")
    assert e.value.unprotected is True


def test_end_order_cancels_and_returns_the_final_state(b):
    live = order(id="b1", side="buy", status="partially_filled", qty="10", filled_qty="4")
    b.trading.by_client_id = live
    b.trading.cancel_order_by_id = lambda oid: setattr(live, "status", "canceled")
    out = b.end_order("id1")
    assert out["status"] == "canceled" and out["filled_qty"] == 4
