"""Broker wrapper against a scripted Alpaca client: no network."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest
import requests
from alpaca.common.exceptions import APIError
from alpaca.trading.requests import LimitOrderRequest, StopOrderRequest

from app import broker as broker_mod
from app.broker import HTTP_TIMEOUT, Broker, ExitFailed, OrderRejected, OrderUncertain


def api_error(status, message="nope"):
    http = NS(response=NS(status_code=status), request=None)
    return APIError(json.dumps({"code": status * 100000, "message": message}), http)


def order(**kw):
    base = dict.fromkeys(
        ["client_order_id", "order_type", "type", "order_class", "qty", "notional", "filled_qty", "filled_avg_price",
         "limit_price", "stop_price", "time_in_force", "submitted_at", "filled_at", "legs"]
    )
    return NS(**{**base, "id": "o1", "symbol": "AAA", "side": "sell", "status": "new", **kw})


def position(symbol="AAA", qty="10"):
    fields = ["avg_entry_price", "current_price", "market_value", "cost_basis", "unrealized_pl", "unrealized_plpc",
              "unrealized_intraday_pl", "change_today"]
    return NS(**dict.fromkeys(fields), symbol=symbol, side="long", qty=qty)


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

    def close_position(self, symbol):
        return self._give(self.close_results.pop(0) if len(self.close_results) > 1 else self.close_results[0])

    def close_all_positions(self, cancel_orders):
        return self._give(self.bulk)

    def submit_order(self, order_data):
        self.submitted.append(order_data)
        return self._give(self.submit_results.pop(0)) if self.submit_results else order(id="new")

    def get_order_by_client_id(self, cid):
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
    assert e.value.unprotected is False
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
    b.trading.submit_results = [api_error(500)] * 3
    with pytest.raises(ExitFailed) as e:
        b.exit_position("AAA")
    assert e.value.unprotected is True and "could not restore" in str(e.value)


def test_exit_timeout_that_went_through_is_not_an_error(b):
    b.trading.close_results = [requests.ReadTimeout()]
    cancel = b.trading.cancel_order_by_id

    def cancel_then_market(oid):  # the close order shows up at Alpaca
        cancel(oid)
        b.trading.open = [o for o in b.trading.open if o.type == "market"] + (
            [] if any(o.type == "market" for o in b.trading.open) else [order(id="mkt", type="market")]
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
    b.trading.submit_results = [api_error(500)] * 3
    out = b.close_all()
    assert out["submitted"] == ["BBB"]
    assert list(out["failed"]) == ["AAA"] and out["unprotected"] == ["AAA"]


def test_close_all_retries_a_failed_symbol(b):
    b.trading.bulk = [bulk("AAA", 500)]
    b.trading.close_results = [order(id="mkt")]
    assert b.close_all() == {"submitted": ["AAA"], "failed": {}, "unprotected": []}


def test_close_all_cancels_pending_buys_without_positions(b):
    b.trading.held = []
    b.trading.open = [order(id="b1", side="buy")]
    assert b.close_all() == {"submitted": [], "failed": {}, "unprotected": []}
    assert b.trading.cancelled_all == 1


def test_close_all_reports_a_buy_it_could_not_cancel(b):
    b.trading.held = []
    b.trading.open = [order(id="b1", side="buy", symbol="CCC")]
    b.trading.cancel_orders = lambda: (_ for _ in ()).throw(requests.ReadTimeout())
    assert "CCC" in b.close_all()["failed"]
