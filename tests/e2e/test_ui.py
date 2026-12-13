"""Browser tests for the mobile UI (iPhone 13 viewport) against FakeBroker.

Run:  pytest tests/e2e            (headless Chromium)
      pytest tests/e2e --headed   (watch it)
Screenshots of every screen land in test-results/screens/.
"""

import re
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e
SHOTS = Path(__file__).resolve().parents[2] / "test-results" / "screens"


def tab(page: Page, name: str):
    page.locator("#tabbar").get_by_role("button", name=name).click()
    if name == "Settings":  # don't type into the form before it has been filled
        page.locator("#settings-form[data-loaded]").wait_for()


def test_login_rejects_wrong_password(page: Page):
    page.goto("/")
    page.get_by_label("Password").fill("wrong")
    page.get_by_role("button", name="Unlock").click()
    expect(page.locator("#login-error")).to_have_text("Wrong password")
    expect(page.locator("#app")).to_be_hidden()


def test_dashboard(logged_in: Page):
    page = logged_in
    expect(page.locator("#equity")).to_contain_text("$104,382")
    expect(page.locator("#day-change")).to_contain_text("+$770.77")
    expect(page.locator("#mode-chip")).to_have_text("PAPER")
    expect(page.locator("#market-chip")).to_have_text("Market open")
    expect(page.locator("#chart path.line")).to_have_count(1)
    # Signals from the demo scan, QQQ is rigged to show a BUY
    qqq = page.locator("#signals .row", has_text="QQQ")
    expect(qqq.locator(".pill")).to_have_text("buy")
    expect(qqq).to_contain_text("dry run")


def test_chart_period_switch(logged_in: Page):
    page = logged_in
    page.locator("#period-seg").get_by_role("button", name="1D").click()
    expect(page.locator("#period-seg button.on")).to_have_text("1D")
    expect(page.locator("#chart-readout")).to_contain_text("Period")


def test_tabbar_pinned_to_bottom(logged_in: Page):
    page = logged_in
    box = page.locator("#tabbar").bounding_box()
    vh = page.viewport_size["height"]
    assert box and abs((box["y"] + box["height"]) - vh) < 2


@pytest.mark.parametrize("view", ["Home", "Positions", "Orders", "Activity", "Settings"])
def test_no_horizontal_overflow(logged_in: Page, view: str):
    page = logged_in
    tab(page, view)
    page.wait_for_timeout(400)
    overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 0, f"{view} scrolls sideways by {overflow}px"


def test_enable_requires_confirmation(logged_in: Page):
    page = logged_in
    page.locator(".switch").click()
    sheet = page.locator("#confirm")
    expect(sheet).to_be_visible()
    expect(sheet).to_contain_text("paper account")
    sheet.get_by_role("button", name="Cancel").click()
    expect(page.locator("#bot-toggle")).not_to_be_checked()

    page.locator(".switch").click()
    sheet.get_by_role("button", name="Start").click()
    expect(page.locator(".toast")).to_contain_text("Auto-trading on")
    expect(page.locator("#bot-toggle")).to_be_checked()
    expect(page.locator("#bot-card")).to_have_class(re.compile(r"\bis-on\b"))

    page.locator(".switch").click()  # turning off needs no confirmation
    expect(page.locator("#bot-toggle")).not_to_be_checked()


def test_close_position(logged_in: Page):
    page = logged_in
    tab(page, "Positions")
    rows = page.locator("#positions .row")
    expect(rows.first).to_be_visible()
    before = rows.count()
    sym = rows.first.locator("[data-close]").get_attribute("data-close")
    rows.first.get_by_role("button", name=f"Close {sym}").click()
    page.locator("#confirm").get_by_role("button", name="Sell all").click()
    expect(page.locator(".toast")).to_contain_text(f"Closing {sym}")
    expect(rows).to_have_count(before - 1)


def test_cancel_open_order(logged_in: Page):
    page = logged_in
    tab(page, "Orders")
    page.locator("#orders-seg").get_by_role("button", name="Open").click()
    rows = page.locator("#orders .row")
    expect(rows.first).to_be_visible()
    # wait until the list has re-rendered with only open (cancellable) orders
    expect(page.locator("#orders .row:not(:has([data-cancel]))")).to_have_count(0)
    before = rows.count()
    rows.first.get_by_role("button", name="Cancel").click()
    page.locator("#confirm").get_by_role("button", name="Cancel order").click()
    expect(page.locator(".toast")).to_contain_text("Order cancelled")
    expect(rows).to_have_count(before - 1)


def test_activity_filters(logged_in: Page):
    page = logged_in
    tab(page, "Activity")
    expect(page.locator("#events .row").first).to_be_visible()
    page.locator("#activity-filters").get_by_role("button", name="Trades").click()
    # wait for the filtered list to replace the old one
    expect(page.locator("#events .row:not(.k-trade)")).to_have_count(0)
    expect(page.locator("#events .row.k-trade").first).to_be_visible()


def patch_json(page: Page, path: str, change):
    """Let the real response through, altered by `change`."""

    def handle(route):
        response = route.fetch()
        body = response.json()
        change(body)
        route.fulfill(response=response, json=body)

    page.route(f"**/api{path}", handle)


def test_escape_never_confirms(logged_in: Page):
    page = logged_in
    sheet = page.locator("#confirm")
    page.locator(".switch").click()  # confirm once, so the dialog remembers "ok"
    sheet.get_by_role("button", name="Start").click()
    expect(page.locator("#bot-toggle")).to_be_checked()
    page.locator(".switch").click()
    expect(page.locator(".toast", has_text="paused")).to_be_visible()

    sent = []
    page.on("request", lambda r: sent.append(r.url) if r.method == "POST" else None)
    page.locator(".switch").click()
    expect(sheet).to_be_visible()
    page.keyboard.press("Escape")
    expect(sheet).to_be_hidden()
    expect(page.locator("#bot-toggle")).not_to_be_checked()
    page.wait_for_timeout(300)
    assert sent == []


def test_unknown_mode_is_not_called_paper(logged_in: Page):
    page = logged_in
    page.route("**/api/status", lambda r: r.fulfill(status=500, json={"detail": "status is down"}))
    page.locator(".switch").click()
    expect(page.locator(".toast.err")).to_contain_text("status is down")
    expect(page.locator("#confirm")).to_be_hidden()
    expect(page.locator("#bot-toggle")).not_to_be_checked()


@pytest.mark.parametrize("mode", [None, "toString", "demo", ["paper"], ["live"]])
def test_unrecognised_mode_disables_trading(logged_in: Page, mode):
    page = logged_in
    patch_json(page, "/status", lambda s: s.update(mode=mode))
    tab(page, "Home")  # loads the status again
    expect(page.locator("#mode-chip")).to_have_text("MODE UNKNOWN")
    expect(page.locator("#bot-toggle")).to_be_disabled()
    expect(page.locator("#run-now")).to_be_disabled()


def test_page_reloads_when_the_account_changes(logged_in: Page):
    page = logged_in
    page.evaluate("window.oldPage = true")
    patch_json(page, "/status", lambda s: s.update(account="live:OTHER", mode="live"))
    tab(page, "Positions")
    page.wait_for_function("!window.oldPage")


def test_page_remembers_the_account_while_alpaca_is_down(logged_in: Page):
    page = logged_in
    page.evaluate("window.oldPage = true")
    answer = {"account": None}
    page.route("**/api/status", lambda r: r.fulfill(json={**r.fetch().json(), **answer}))
    tab(page, "Positions")
    page.locator("#positions [data-close]").first.click()  # no account, no action
    expect(page.locator(".toast.err")).to_contain_text("Can't reach your Alpaca account")
    answer["account"] = "paper:PA3XDEMO"  # the same one again: carry on
    page.locator("#positions [data-close]").first.click()
    page.locator("#confirm").get_by_role("button", name="Cancel").click()
    assert page.evaluate("window.oldPage") is True
    answer["account"] = None
    tab(page, "Orders")
    page.wait_for_function("state.status.account === null")
    answer["account"] = "live:OTHER"
    tab(page, "Positions")
    page.wait_for_function("!window.oldPage")


def test_unknown_buy_can_be_released_after_confirming(logged_in: Page):
    page = logged_in
    patch_json(page, "/status", lambda s: s.update(unknown_buys=[{"id": "bot-AAA-1", "symbol": "AAA", "qty": 3}]))
    sent = []

    def release(route):
        sent.append((route.request.url, route.request.post_data_json))
        route.fulfill(json={"ok": True})

    page.route("**/api/orders/unknown/**", release)
    tab(page, "Positions")
    expect(page.locator("#unknown-buys")).to_contain_text("lost track of a buy of 3 AAA")
    page.get_by_role("button", name="It isn't at Alpaca").click()
    page.locator("#confirm").get_by_role("button", name="It isn't there").click()
    expect(page.locator(".toast")).to_contain_text("Released")
    assert sent[0][0].endswith("/bot-AAA-1/release") and sent[0][1] == {"account": "paper:PA3XDEMO"}


def test_run_now_trades_only_after_confirmation(logged_in: Page):
    page = logged_in
    bodies = []

    def run(route):
        bodies.append(route.request.post_data_json)
        route.fulfill(json={"dry_run": True, "orders": [], "exits": [], "notes": []})

    page.route("**/api/bot/run", run)
    button = page.locator("#run-now")
    button.click()  # paused: a scan, no question asked
    expect(page.locator(".toast").first).to_contain_text("dry run")
    assert bodies == [{"dry_run": True, "account": "paper:PA3XDEMO"}]

    patch_json(page, "/status", lambda s: s.update(enabled=True, mode="live"))
    button.click()
    sheet = page.locator("#confirm")
    expect(sheet).to_contain_text("REAL orders")
    sheet.get_by_role("button", name="Cancel").click()
    expect(button).to_be_enabled()
    assert len(bodies) == 1
    button.click()
    sheet.get_by_role("button", name="Run now").click()
    expect(button).to_be_enabled()
    assert bodies[1:] == [{"dry_run": False, "account": "paper:PA3XDEMO"}]


def test_actions_are_refused_after_the_server_changed_account(logged_in: Page):
    page = logged_in
    # The server comes back with other keys while the dialog is open. Simulated the
    # other way round: the page believes in an account the server doesn't have.
    page.unroute_all(behavior="ignoreErrors")
    page.route("**/api/status", lambda r: r.fulfill(json={**r.fetch().json(), "account": "live:OTHER", "mode": "live"}))
    page.reload()
    expect(page.locator("#mode-chip")).to_have_text("LIVE")
    page.locator(".switch").click()
    page.locator("#confirm").get_by_role("button", name="Start").click()
    expect(page.locator(".toast.err")).to_contain_text("different account (PAPER)")
    expect(page.locator("#bot-toggle")).not_to_be_checked()
    tab(page, "Positions")
    page.get_by_role("button", name="Close all & stop bot").click()
    page.locator("#confirm").get_by_role("button", name="Close all").click()
    expect(page.locator(".toast.err", has_text="different account").last).to_be_visible()
    expect(page.locator("#positions .row").first).to_be_visible()


def test_pause_with_an_order_in_flight_is_reported(logged_in: Page):
    page = logged_in
    patch_json(page, "/status", lambda s: s.update(enabled=True))
    expect(page.locator("#bot-toggle")).to_be_checked(timeout=20000)
    page.route("**/api/bot/enable", lambda r: r.fulfill(json={"enabled": False, "in_flight": True}))
    page.locator(".switch").click()
    expect(page.locator(".toast.err")).to_contain_text("still being sent")


def test_close_all_works_without_positions_and_names_failures(logged_in: Page):
    page = logged_in
    page.route("**/api/positions", lambda r: r.fulfill(json=[]))
    page.route(
        "**/api/positions/close-all",
        lambda r: r.fulfill(
            json={"submitted": [], "failed": {"CCC": "A buy order is still open"}, "unprotected": [], "unconfirmed": "down"}
        ),
    )
    tab(page, "Positions")
    page.get_by_role("button", name="Close all & stop bot").click()
    page.locator("#confirm").get_by_role("button", name="Close all").click()
    expect(page.locator(".toast.err", has_text="NOT closed: CCC")).to_be_visible()
    expect(page.locator(".toast.err", has_text="Could not confirm the result")).to_be_visible()


def test_unprotected_position_warning(logged_in: Page):
    page = logged_in
    expect(page.locator("#unprotected-banner")).to_be_hidden()
    patch_json(page, "/status", lambda s: s["engine"].update(unprotected={"AAA": "<b>AAA</b> has no stop."}))
    tab(page, "Positions")
    expect(page.locator("#unprotected-banner")).to_have_text("UNPROTECTED: <b>AAA</b> has no stop.")


def test_settings_save_and_persist(logged_in: Page):
    page = logged_in
    tab(page, "Settings")
    page.get_by_placeholder("Add symbol").fill("amd, pltr")
    page.get_by_role("button", name="Add", exact=True).click()
    expect(page.locator("#watchlist .tag", has_text="AMD")).to_be_visible()
    page.locator("#watchlist [data-remove='AAPL']").click()

    page.locator("#f-strategy").select_option("rsi_reversion")
    expect(page.locator("#strategy-params input")).to_have_count(4)
    page.locator("[data-param='oversold']").fill("25")
    page.locator("#f-maxpos").fill("3")
    page.get_by_role("button", name="Save settings").click()
    expect(page.locator(".toast")).to_contain_text("Settings saved")

    page.reload()
    tab(page, "Settings")
    expect(page.locator("#f-strategy")).to_have_value("rsi_reversion")
    expect(page.locator("[data-param='oversold']")).to_have_value("25")
    expect(page.locator("#f-maxpos")).to_have_value("3")
    expect(page.locator("#watchlist .tag", has_text="PLTR")).to_be_visible()
    expect(page.locator("#watchlist [data-remove='AAPL']")).to_have_count(0)


def test_settings_validation_error(logged_in: Page):
    page = logged_in
    tab(page, "Settings")
    page.locator("#f-interval").fill("0")
    page.get_by_role("button", name="Save settings").click()
    expect(page.locator("#settings-error")).to_contain_text("interval_minutes")


def test_sign_out(logged_in: Page):
    page = logged_in
    tab(page, "Settings")
    page.get_by_role("button", name="Sign out").click()
    expect(page.get_by_role("button", name="Unlock")).to_be_visible()
    page.reload()
    expect(page.get_by_role("button", name="Unlock")).to_be_visible()


def test_screenshots(logged_in: Page):
    """Not an assertion test: captures each screen for visual review."""
    page = logged_in
    SHOTS.mkdir(parents=True, exist_ok=True)
    for name in ["Home", "Positions", "Orders", "Activity", "Settings"]:
        tab(page, name)
        page.wait_for_timeout(800)  # let reveal animations finish
        page.screenshot(path=str(SHOTS / f"{name.lower()}.png"))  # what the phone shows
        page.screenshot(path=str(SHOTS / f"{name.lower()}-full.png"), full_page=True)
