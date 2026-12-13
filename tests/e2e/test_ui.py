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
    kinds = page.locator("#events .ev-kind").all_inner_texts()
    assert kinds and all(k.lower() == "trade" for k in kinds)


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
