"""The order form, against a local replica in a throwaway headless Chrome. Never Vest itself.

Slow, so it only runs when asked for: uv run pytest -m browser
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from vestpy.trade.form import LEVERAGES, Fields, FormError, OrderForm, number
from vestpy.trade.rules import Entry

if TYPE_CHECKING:
    from playwright.sync_api import Browser, Page

playwright = pytest.importorskip("playwright.sync_api")
pytestmark = pytest.mark.browser

REPLICA = (Path(__file__).parent / "order_form.html").read_text()
A = "00000000-0000-4000-8000-00000000000a"
B = "00000000-0000-4000-8000-00000000000b"
D = Decimal
LATE = 60  # ms: longer than Playwright takes to read a control back after clicking it


@dataclass
class Replica:
    page: Page
    form: OrderForm

    def js(self, code: str) -> None:
        self.page.evaluate(f"() => {{ {code} }}")  # in braces: Playwright calls a function it's given

    def fill(self, order: dict[str, Any], **changes: Any) -> None:
        asked = order | changes
        unit = asked.pop("unit")
        self.form.fill(Entry(side="buy", **asked), unit)

    def log(self) -> list[str]:
        return cast("list[str]", self.page.evaluate("log"))

    def settle(self) -> None:
        self.page.wait_for_timeout(3 * LATE)

    def settled(self) -> Fields:
        self.settle()
        return self.form.read()


@pytest.fixture(scope="module", autouse=True)
def browser() -> Iterator[Browser]:
    with playwright.sync_playwright() as p:
        try:
            chrome = p.chromium.launch(channel="chrome", headless=True)
        except playwright.Error as e:
            pytest.skip(f"no Chrome to test with: {e}")
        yield chrome
        chrome.close()


Open = Callable[..., Replica]


@pytest.fixture
def show(browser: Browser) -> Iterator[Open]:
    context = browser.new_context(offline=True)

    def open_replica(**settings: object) -> Replica:
        page = context.new_page()
        page.set_content(REPLICA)
        page.evaluate("settings => boot(settings)", settings)
        form = OrderForm(page, patience_ms=400, settle_ms=2 * LATE)
        return Replica(page, form)

    yield open_replica
    context.close()


MARKET: dict[str, Any] = {
    "unit": "NAS100-PERP", "size": D("0.0125"), "price": None, "tif": "IOC", "sl": D("27300.25"), "tp": D("27400.5"),
}  # fmt: skip
LIMIT: dict[str, Any] = {**MARKET, "price": D("27320.75"), "tif": "GTC"}
ON_MARKET = Fields(
    order_type="market", size=D("0.0125"), unit="NAS100-PERP", price=None, tif="IOC", reduce_only=False, leverage=10,
    exits_on=True, exits_unit="price", exits_as_limit=False, tp=D("27400.5"), sl=D("27300.25"),
    order_value=D("341.67"),
)  # fmt: skip
ON_LIMIT = replace(ON_MARKET, order_type="limit", price=D("27320.75"), tif="GTC", order_value=D("341.51"))
ORDERS = pytest.mark.parametrize(("order", "expected"), [(MARKET, ON_MARKET), (LIMIT, ON_LIMIT)], ids=["market", "limit"])

BAD_STARTS: dict[str, dict[str, Any]] = {
    "nothing wrong": {},
    "on market": {"type": "market"},
    "on limit": {"type": "limit", "tif": "GTC"},
    "on scale, which has no TP/SL": {"type": "scale", "tif": "GTC"},
    "USD units": {"unit": "USD", "size": "500"},
    "another TIF on market": {"tif": "FOK"},
    "another TIF on limit": {"type": "limit", "tif": "ALO"},
    "reduce only": {"reduceOnly": True, "positions": [A]},
    "TP/SL off": {"exits": False},
    "TP/SL in $": {"exitsUnit": "usd", "tp": "20", "sl": "10"},
    "TP/SL in %": {"exitsUnit": "pct", "tp": "2", "sl": "1"},
    "exits as limit orders": {"asLimit": True},
    "TP/SL off, with bad settings under it": {"exits": False, "exitsUnit": "usd", "asLimit": True},
    "the last order's numbers": {"size": "1,234.5", "price": "26000", "tp": "28000", "sl": "25000"},
    "everything wrong": {
        "type": "scale", "unit": "USD", "size": "9", "price": "1", "tif": "ALO", "reduceOnly": True, "positions": [A],
        "exits": False, "exitsUnit": "pct", "asLimit": True, "tp": "3", "sl": "4",
    },
}  # fmt: skip


# Fill and read


@ORDERS
@pytest.mark.parametrize("start", BAD_STARTS.values(), ids=BAD_STARTS.keys())
def test_fill_sets_everything_from_any_start(
    show: Open, start: dict[str, Any], order: dict[str, Any], expected: Fields
) -> None:
    vest = show(**start)
    vest.fill(order)
    assert vest.form.read() == expected
    assert vest.settled() == expected
    assert vest.form.can_submit("buy") and vest.form.can_submit("sell")
    assert vest.log() == []


@ORDERS
def test_fill_without_a_target_clears_the_old_one(show: Open, order: dict[str, Any], expected: Fields) -> None:
    vest = show(tp="28000", sl="25000")
    vest.fill(order, tp=None)
    assert vest.settled() == replace(expected, tp=None)


def test_filling_twice_changes_nothing_the_second_time(show: Open) -> None:
    vest = show(**BAD_STARTS["everything wrong"])
    vest.fill(LIMIT)
    vest.fill(LIMIT)
    assert vest.settled() == ON_LIMIT


def test_a_round_decimal_is_typed_out_in_full(show: Open) -> None:
    vest = show()
    vest.fill(MARKET, size=D("2E+1"), sl=D("27300.00"))
    assert vest.page.evaluate("[S.size, S.sl]") == ["20", "27300.00"]


def test_reduce_only_is_left_alone_when_disabled_and_cleared_when_enabled(show: Open) -> None:
    flat = show()
    flat.fill(MARKET)
    assert flat.form.read().reduce_only is False
    holding = show(reduceOnly=True, positions=[A])
    assert holding.form.read().reduce_only is True
    holding.fill(MARKET)
    assert holding.form.read().reduce_only is False


@pytest.mark.parametrize(
    ("start", "expected"),
    [
        ({"type": "limit", "price": "27,320.75", "tif": "ALO"}, {"order_type": "limit", "price": D("27320.75"), "tif": "ALO"}),
        ({"unit": "USD", "size": "1,234.5"}, {"unit": "USD", "size": D("1234.5"), "order_value": D("1234.50")}),
        ({"size": "2"}, {"size": D(2), "order_value": D("54667.25")}),
        ({"size": "40"}, {"size": D(40), "order_value": D("1093345.00")}),
        ({"reduceOnly": True, "positions": [A]}, {"reduce_only": True}),
        ({"leverage": 50}, {"leverage": 50}),
        ({"exitsUnit": "usd", "asLimit": True, "tp": "20"}, {"exits_unit": "usd", "exits_as_limit": True, "tp": D(20)}),
        ({"exitsUnit": "pct", "sl": "1.5"}, {"exits_unit": "pct", "sl": D("1.5")}),
        ({"exits": False}, {"exits_on": False, "exits_unit": None, "exits_as_limit": None}),
    ],
)  # fmt: skip
def test_read_reports_what_the_page_shows(show: Open, start: dict[str, Any], expected: dict[str, Any]) -> None:
    blank = Fields("market", None, "NAS100-PERP", None, "IOC", False, 10, True, "price", False, None, None, D("0.00"))
    vest = show(**start)
    assert vest.form.read() == replace(blank, **expected)
    assert vest.log() == []


@pytest.mark.parametrize(
    ("shown", "expected"),
    [
        ("$0.00", D("0.00")), ("$1,234,567.89", D("1234567.89")), ("$500", D(500)), ("$12.50 USD", None),
        ("-", None), ("N/A", None), ("", None), ("$4.98K", None), ("$1.2M", None), ("$12.5.1", None),
    ],
)  # fmt: skip
def test_order_value_is_that_number_or_nothing(show: Open, shown: str, expected: Decimal | None) -> None:
    assert show(orderValue=shown).form.read().order_value == expected


def test_order_value_is_not_taken_from_a_message(show: Open) -> None:
    vest = show(size="0.0125")
    vest.js("note.textContent = 'Min. Order Value $10.00'")
    assert vest.form.read().order_value == D("341.67")


def test_read_is_a_snapshot_and_order_value_can_lag_the_size(show: Open) -> None:
    """Not a bug in read(), but its caller can't judge an order by the first order value it sees."""
    vest = show(delay=600, size="0.5")
    vest.page.get_by_test_id("size-input").fill("0.0125")
    early = vest.form.read()
    assert (early.size, early.order_value) == (D("0.0125"), D("13666.81"))
    vest.page.wait_for_timeout(700)
    assert vest.form.read().order_value == D("341.67")


# Controls that are missing, doubled or don't take

REMOVE = "(id => $(id).remove())"
DOUBLE = "(id => $(id).after($(id).cloneNode(true)))"
BROKEN = pytest.mark.parametrize(("change", "found"), [(REMOVE, 0), (DOUBLE, 2)], ids=["missing", "doubled"])


@BROKEN
@pytest.mark.parametrize("control", ["size-input", "tpsl-input-sl", "price-input"])
def test_fill_refuses_a_missing_or_doubled_control(show: Open, control: str, change: str, found: int) -> None:
    order = LIMIT if control == "price-input" else MARKET
    vest = show(type="limit" if control == "price-input" else "market")
    vest.js(f"{change}('{control}')")
    with pytest.raises(FormError, match=f"expected one '{control}' on the page, found {found}"):
        vest.fill(order)
    assert vest.log() == []


@BROKEN
@pytest.mark.parametrize("control", ["tpsl-limit-switch", "leverage-button", "order-form"])
def test_read_refuses_a_missing_or_doubled_control(show: Open, control: str, change: str, found: int) -> None:
    vest = show()
    vest.js(f"{change}('{control}')")
    with pytest.raises(FormError, match=f"expected one '[a-z-]+' on the page, found {found}"):
        vest.form.read()


USES: list[tuple[str, Callable[[OrderForm], object]]] = [
    ("account-selector-trigger", lambda f: f.account()),
    ("account-tab-active-positions", lambda f: f.count("active-positions")),
    ("submit-long", lambda f: f.submit("buy")),
    (f"position-close-{A}", lambda f: f.press_close(A)),
]


@BROKEN
@pytest.mark.parametrize(("control", "use"), USES)
def test_every_other_action_refuses_a_missing_or_doubled_control(
    show: Open, control: str, use: Callable[[OrderForm], object], change: str, found: int
) -> None:
    vest = show(size="1", positions=[A], orders=[A])
    vest.js(f"{change}('{control}')")
    with pytest.raises(FormError, match=f"expected one '{control}' on the page, found {found}"):
        use(vest.form)
    assert vest.log() == []


@pytest.mark.parametrize("control", ["size-input", "tpsl-input-sl"])
@pytest.mark.parametrize(
    "show_instead",
    ["(+v).toFixed(1)", "'1'", "old", "''", "v + '0'.repeat(2).replace('00', '1')", "v + ' NQ'", "v.replace('.', '')"],
    ids=["rounds", "clamps", "keeps the old value", "empties", "appends a digit", "appends a unit", "drops the point"],
)
def test_fill_refuses_an_input_that_shows_another_number(show: Open, control: str, show_instead: str) -> None:
    vest = show(type="limit", size="9", tp="9", sl="9", price="9")
    vest.js(f"const box = $('{control}'), old = box.value; box.oninput = () => {{ const v = box.value; box.value = {show_instead} }}")
    with pytest.raises(FormError, match=f"{control} shows|expected a number"):
        vest.fill(LIMIT, tp=D("27400.55"))
    assert vest.log() == []


def test_an_input_may_write_the_same_number_its_own_way(show: Open) -> None:
    vest = show(type="limit")
    for control in ("size-input", "tpsl-input-sl", "tpsl-input-tp", "price-input"):
        vest.js(f"$('{control}').oninput = e => set({{ [e.target.dataset.field]: '$' + Number(e.target.value).toLocaleString('en-US', {{ minimumFractionDigits: 4 }}) }})")
    vest.fill(LIMIT)
    assert vest.page.evaluate("S.tp") == "$27,400.5000"
    assert replace(vest.form.read(), order_value=None) == replace(ON_LIMIT, order_value=None)


@pytest.mark.parametrize(
    ("start", "control", "order"),
    [
        ({}, "ordertype-tab-limit", LIMIT),
        ({"type": "limit"}, "ordertype-tab-market", MARKET),
        ({"exitsUnit": "usd"}, "tpsl-unit-price", MARKET),
        ({"exits": False}, "tpsl-toggle", MARKET),
        ({"asLimit": True}, "tpsl-limit-switch", MARKET),
        ({"reduceOnly": True, "positions": [A]}, "reduce-only-checkbox", MARKET),
    ],
)
def test_fill_refuses_a_control_that_ignores_the_click(
    show: Open, start: dict[str, Any], control: str, order: dict[str, Any]
) -> None:
    vest = show(**start)
    vest.js(f"$('{control}').onclick = $('{control}').onmousedown = null")
    with pytest.raises(FormError, match=f"couldn't (select|turn) {control}"):
        vest.fill(order)


def test_fill_refuses_a_list_that_keeps_its_old_choice(show: Open) -> None:
    vest = show(unit="USD")
    vest.js("effects.unit = () => set({ unit: 'USD' })")
    with pytest.raises(FormError, match="size-unit-select shows 'USD', not 'NAS100-PERP'"):
        vest.fill(MARKET)


def test_fill_steps_a_toggling_size_unit_to_the_market_s_own(show: Open) -> None:
    vest = show(unitToggle=True, unit="USD")
    vest.fill(MARKET)
    assert vest.form.read() == ON_MARKET


def test_fill_refuses_a_toggle_that_never_shows_the_unit(show: Open) -> None:
    vest = show(unitToggle=True, unit="USD")
    vest.js("OPTIONS.unit = () => ['USD', 'BTC-PERP']")
    with pytest.raises(FormError, match="size-unit-toggle shows 'USD', not 'NAS100-PERP'"):
        vest.fill(MARKET)


def test_fill_refuses_a_list_without_the_option(show: Open) -> None:
    vest = show()
    with pytest.raises(FormError):
        vest.fill(MARKET, tif="GTC")


@pytest.mark.parametrize("start", [{"exits": False}, {"unit": "USD"}, {"type": "limit"}, {}])
def test_fill_refuses_controls_it_cannot_reach(show: Open, start: dict[str, Any]) -> None:
    vest = show(**start)
    if start:
        vest.js("openDialog('Something else')")
    else:
        vest.js("$('size-input').disabled = true")
    with pytest.raises(FormError):
        vest.fill(MARKET)


def test_read_refuses_a_form_that_is_on_neither_type_or_on_both(show: Open) -> None:
    vest = show(type="scale")
    with pytest.raises(FormError, match="neither Market nor Limit"):
        vest.form.read()
    vest.js("for (const t of ['market', 'limit']) $(`ordertype-tab-${t}`).setAttribute('aria-selected', 'true')")
    with pytest.raises(FormError, match="neither Market nor Limit"):
        vest.form.read()


@pytest.mark.parametrize("text", ["10X", "10.5x", "Cross 10x", "10x Cross", "x", "", "1,0x"])
def test_an_unexpected_leverage_text_is_refused(show: Open, text: str) -> None:
    vest = show()
    vest.page.evaluate("t => { leverageText.textContent = t }", text)
    with pytest.raises(FormError, match="leverage shows"):
        vest.form.leverage()
    with pytest.raises(FormError, match="leverage shows"):
        vest.form.read()
    with pytest.raises(FormError, match="leverage shows"):
        vest.form.set_leverage(20)


def test_fill_refuses_reduce_only_that_is_on_and_disabled(show: Open) -> None:
    vest = show(reduceOnly=True)
    with pytest.raises(FormError):
        vest.fill(MARKET)


def test_fill_refuses_a_target_that_will_not_clear(show: Open) -> None:
    vest = show(tp="28000")
    vest.js("effects.tp = () => set({ tp: '28000' })")
    with pytest.raises(FormError):
        vest.fill(MARKET, tp=None)


def test_clear_refuses_a_size_that_will_not_clear(show: Open) -> None:
    vest = show(size="1")
    vest.js("effects.size = () => set({ size: '1' })")
    with pytest.raises(FormError):
        vest.form.clear()


def test_clear_empties_the_size(show: Open) -> None:
    vest = show(size="1")
    vest.form.clear()
    assert vest.settled().size is None
    assert not vest.form.can_submit("buy")


@pytest.mark.parametrize(
    ("control", "start"),
    [("reduce-only-checkbox", {"reduceOnly": True, "positions": [A]}), ("tpsl-limit-switch", {"asLimit": True})],
)
@pytest.mark.parametrize("change", ["removeAttribute('aria-checked')", "setAttribute('aria-checked', 'mixed')"])
def test_fill_refuses_a_checkbox_that_does_not_say_if_it_is_on(
    show: Open, control: str, start: dict[str, Any], change: str
) -> None:
    vest = show(**start)
    vest.js(f"$('{control}').{change}; set = () => {{}}")  # nothing redraws it
    with pytest.raises(FormError, match=control):
        vest.fill(MARKET)


@pytest.mark.parametrize("control", ["reduce-only-checkbox", "tpsl-limit-switch", "tpsl-toggle"])
def test_read_refuses_a_checkbox_that_does_not_say_if_it_is_on(show: Open, control: str) -> None:
    vest = show(reduceOnly=True, asLimit=True, positions=[A])
    vest.js(f"$('{control}').removeAttribute('aria-checked')")
    with pytest.raises(FormError):
        vest.form.read()


# A page that updates a moment after the click or the keystroke


@ORDERS
def test_fill_waits_for_a_slow_page(show: Open, order: dict[str, Any], expected: Fields) -> None:
    vest = show(**BAD_STARTS["everything wrong"], delay=LATE)
    vest.fill(order)
    assert vest.settled() == expected


LATE_CHANGES: dict[str, tuple[dict[str, Any], str]] = {
    "size is clamped": ({}, "effects.size = () => later(LATE, () => set({ size: '1' }))"),
    "stop is rounded": ({}, "effects.sl = v => later(LATE, () => set({ sl: String(Math.round(+v)) }))"),
    "old stop comes back": ({"sl": "25000"}, "effects.sl = () => later(LATE, () => set({ sl: '25000' }))"),
    "size is converted": ({"unit": "USD"}, "effects.unit = () => later(LATE, () => set({ size: '0.0183' }))"),
    "TIF follows the order type": ({"type": "limit"}, "effects.type = () => later(LATE, () => set({ tif: 'FOK' }))"),
    "exits are converted": ({"exitsUnit": "usd"}, "effects.exitsUnit = () => later(LATE, () => set({ sl: '', tp: '' }))"),
    "stop turns the limit switch on": ({}, "effects.sl = () => later(LATE, () => set({ asLimit: true }))"),
    "position opens reduce only": ({}, "effects.size = () => later(LATE, () => set({ positions: ['x'], reduceOnly: true }))"),
}


@pytest.mark.parametrize(("start", "change"), LATE_CHANGES.values(), ids=LATE_CHANGES.keys())
def test_fill_refuses_or_survives_a_late_change(show: Open, start: dict[str, Any], change: str) -> None:
    vest = show(**start)
    vest.js(change.replace("LATE", str(LATE)))
    try:
        vest.fill(MARKET)
    except FormError:
        return
    assert replace(vest.settled(), order_value=None) == replace(ON_MARKET, order_value=None)


@pytest.mark.parametrize(
    "change",
    [
        "effects.tp = () => set({ sl: '27000' })",
        "effects.sl = () => set({ size: '1' })",
        "effects.sl = () => set({ asLimit: true })",
        "effects.size = () => set({ unit: 'USD' })",
        "effects.size = () => set({ tif: 'FOK' })",
    ],
)
def test_fill_refuses_when_one_control_changes_another(show: Open, change: str) -> None:
    vest = show()
    vest.js(change)
    with pytest.raises(FormError):
        vest.fill(MARKET)


def test_retrying_a_slow_checkbox_never_ends_the_wrong_way_unnoticed(show: Open) -> None:
    """Two quick clicks cancel out."""
    vest = show(asLimit=True, delay=2 * LATE)
    for _ in range(2):
        try:
            vest.fill(MARKET)
        except FormError:
            continue
        assert vest.settled().exits_as_limit is False
        return


# Submit


@pytest.mark.parametrize(("side", "button"), [("buy", "submit-long"), ("sell", "submit-short")])
def test_submit_clicks_only_its_side_and_only_once(show: Open, side: str, button: str) -> None:
    vest = show()
    vest.fill(MARKET)
    assert vest.log() == []
    vest.form.submit(side)
    vest.settle()
    assert vest.log() == [button]


def test_can_submit_follows_the_button(show: Open) -> None:
    vest = show()
    assert not vest.form.can_submit("buy") and not vest.form.can_submit("sell")
    vest.js("$('submit-short').disabled = false")
    assert not vest.form.can_submit("buy") and vest.form.can_submit("sell")


def test_can_submit_is_false_while_the_button_is_busy(show: Open) -> None:
    vest = show(size="1")
    vest.js("$('submit-long').setAttribute('aria-busy', 'true')")
    assert not vest.form.can_submit("buy")


@pytest.mark.parametrize("side", ["BUY", "Buy", "long", "Long", "b", "", "buy "])
def test_an_unknown_side_is_refused(show: Open, side: str) -> None:
    vest = show(size="1")
    with pytest.raises((FormError, ValueError)):
        vest.form.submit(side)
    assert vest.log() == []


def test_a_disabled_button_is_never_clicked(show: Open) -> None:
    vest = show()
    with pytest.raises((FormError, playwright.TimeoutError)):
        vest.form.submit("buy")
    vest.js("set({ size: '1' })")
    vest.settle()
    assert vest.log() == []


@pytest.mark.parametrize("blocked", ["$('submit-long').disabled = true", "openDialog('Something else')"])
def test_submit_does_not_wait_for_a_blocked_button(show: Open, blocked: str) -> None:
    vest = show(size="1")
    vest.js(f"{blocked}; later(250, () => {{ closeDialog(); render() }})")
    with pytest.raises((FormError, playwright.TimeoutError)):
        vest.form.submit("buy")
    assert vest.log() == []


def test_a_failed_submit_sends_nothing_later(show: Open) -> None:
    vest = show(size="1")
    vest.js("openDialog('Something else')")
    with pytest.raises((FormError, playwright.TimeoutError)):
        vest.form.submit("buy")
    vest.js("closeDialog()")
    vest.settle()
    assert vest.log() == []


def test_submit_never_says_nothing_was_submitted_after_clicking(show: Open) -> None:
    """A page busy for longer than the timeout: the click goes through and Playwright still raises.

    So only FormError means nothing was sent. Wrapping submit's other errors in it would make
    the caller send the order again.
    """
    vest = show(size="1")
    vest.js("$('submit-long').addEventListener('pointerdown', () => { const t = Date.now(); while (Date.now() < t + 1000); })")
    try:
        vest.form.submit("buy")
    except FormError:
        pytest.fail("FormError, but the order went out")
    except playwright.Error:
        pass
    vest.page.wait_for_timeout(1500)
    assert vest.log() == ["submit-long"]


@pytest.mark.parametrize("event", ["pointermove", "pointerdown", "mousedown", "mouseup"])
def test_a_button_that_moves_under_the_pointer_never_gives_the_other_side(show: Open, event: str) -> None:
    vest = show(size="1")
    vest.js(f"document.addEventListener('{event}', () => submits.append(submits.firstElementChild), true)")
    try:
        vest.form.submit("buy")
    except (FormError, playwright.TimeoutError):
        pass
    vest.settle()
    assert vest.log() in ([], ["submit-long"])


def test_a_button_replaced_while_it_is_pressed_is_not_clicked_twice(show: Open) -> None:
    vest = show(size="1")
    vest.js("$('submit-long').onpointerdown = e => e.currentTarget.replaceWith(e.currentTarget.cloneNode(true))")
    try:
        vest.form.submit("buy")
    except playwright.TimeoutError:
        pass
    vest.settle()
    assert len(vest.log()) <= 1


# Leverage


@pytest.mark.parametrize("value", LEVERAGES)
def test_set_leverage_changes_it_once(show: Open, value: int) -> None:
    vest = show(leverage=10)
    vest.form.set_leverage(value)
    assert vest.form.leverage() == value
    assert vest.log() == ([] if value == 10 else [f"leverage {value}"])
    assert not vest.form.dialog_open()


@pytest.mark.parametrize("value", [0, 1, 5, 25, 100, -10])
def test_another_leverage_is_refused_before_anything_is_clicked(show: Open, value: int) -> None:
    vest = show()
    with pytest.raises(FormError, match="must be one of"):
        vest.form.set_leverage(value)
    assert not vest.form.dialog_open() and vest.log() == []


def test_a_leverage_that_did_not_change_is_refused(show: Open) -> None:
    vest = show()
    vest.js("confirmLeverage = () => closeDialog()")
    with pytest.raises(RuntimeError, match="leverage shows 10x after asking for 20x"):
        vest.form.set_leverage(20)


def test_a_leverage_dialog_that_stays_open_is_refused(show: Open) -> None:
    vest = show()
    vest.js("confirmLeverage = n => log.push(`leverage ${n}`)")
    with pytest.raises(RuntimeError):
        vest.form.set_leverage(20)
    assert vest.log() == ["leverage 20"]


def test_a_leverage_the_dialog_does_not_offer_is_refused(show: Open) -> None:
    vest = show()
    vest.js("openLeverage = () => openDialog('Change Leverage', button('10x', null))")
    with pytest.raises(FormError):
        vest.form.set_leverage(20)


def test_set_leverage_waits_for_a_slow_page(show: Open) -> None:
    vest = show(delay=LATE)
    vest.form.set_leverage(20)


# The rest of the page


def test_show_trades_selects_the_trades_tab_and_leaves_it_alone_after(show: Open) -> None:
    vest = show()
    before = vest.log()
    assert vest.form.show_trades() is True
    assert vest.page.get_by_test_id("activity-tab-trades").get_attribute("aria-selected") == "true"
    assert vest.page.get_by_test_id("activity-tab-order-book").get_attribute("aria-selected") == "false"
    assert vest.form.show_trades() is False
    assert vest.log() == before


@pytest.mark.parametrize(("change", "why"), [
    ("document.querySelector('[data-testid=\"activity-tab-trades\"]').onmousedown = null", "didn't take"),
    ("document.querySelector('[data-testid=\"activity-tab-trades\"]').remove()", "found 0"),
    ("document.querySelector('[data-testid=\"activity-tab-trades\"]').style.display = 'none'", "activity-tab-trades"),
], ids=["doesn't take", "missing", "hidden"])
def test_show_trades_fails_fast_when_the_tab_is_missing_or_does_not_take(show: Open, change: str, why: str) -> None:
    """It shares the page's thread with the stop-trigger watch, so it must never wait."""
    vest = show()
    vest.js(change)
    form = OrderForm(vest.page)  # the real patience, 1.5 s: it must not be what bounds this
    began = time.monotonic()
    with pytest.raises(FormError, match=why):
        form.show_trades()
    assert time.monotonic() - began < 0.8


@pytest.mark.parametrize("n", [0, 1, 2, 12])
def test_count_reads_the_tab_labels(show: Open, n: int) -> None:
    ids = [f"{i:08d}" for i in range(n)]
    vest = show(positions=ids)
    assert (vest.form.count("active-positions"), vest.form.count("open-orders")) == (n, 0)
    vest = show(orders=ids)
    assert (vest.form.count("active-positions"), vest.form.count("open-orders")) == (0, n)


@pytest.mark.parametrize(("label", "n"), [("Positions", 0), ("Positions (3)", 3), ("Active Positions (2)", 2)])
def test_count_reads_the_positions_tab_with_or_without_active(show: Open, label: str, n: int) -> None:
    vest = show()
    vest.page.evaluate("t => { positionsTab.textContent = t }", label)
    assert vest.form.count("active-positions") == n


@pytest.mark.parametrize(
    "label", ["", "Active Positions 1", "Active Positions (9+)", "Active Positions (1,000)", "Active Positions (…)", "Positions 1"]
)
def test_count_refuses_a_label_it_cannot_read(show: Open, label: str) -> None:
    vest = show(positions=[A])
    vest.page.evaluate("t => { positionsTab.textContent = t }", label)
    with pytest.raises(FormError):
        vest.form.count("active-positions")


def test_account_is_the_selector_text_on_one_line(show: Open) -> None:
    assert show().form.account() == "02 Account 02 Instant"


@pytest.mark.parametrize(
    "url",
    [
        "https://example.test/trade/NQ-PERP", "http://example.test/trade/NQ-PERP/", "https://example.test:8443/trade/NQ-PERP?a=/b",
    ],
)  # fmt: skip
def test_path_is_the_url_without_host_query_or_last_slash(url: str) -> None:
    page: Any = SimpleNamespace(url=url, set_default_timeout=lambda _: None)  # pyright: ignore[reportUnknownLambdaType]
    assert OrderForm(page).path() == "/trade/NQ-PERP"


def test_path_of_the_bare_site_is_empty() -> None:
    page: Any = SimpleNamespace(url="https://example.test/", set_default_timeout=lambda _: None)  # pyright: ignore[reportUnknownLambdaType]
    assert OrderForm(page).path() == ""


def test_notices_are_empty_then_the_text_shown(show: Open) -> None:
    vest = show()
    assert vest.form.notices() == ""
    vest.js("document.querySelector('section').innerHTML = '<ol><li><p>Order rejected</p><p>Not enough margin</p></li></ol>'")
    assert vest.form.notices() == "Order rejected Not enough margin"
    vest.js("document.querySelector('section').remove()")
    assert vest.form.notices() == ""


def test_dialog_open(show: Open) -> None:
    vest = show()
    assert not vest.form.dialog_open()
    vest.js("openDialog('Anything')")
    assert vest.form.dialog_open()


def test_dialog_open_sees_an_alert_dialog(show: Open) -> None:
    vest = show()
    vest.js("openDialog('Are you sure?'); document.querySelector('[role=dialog]').setAttribute('role', 'alertdialog')")
    assert vest.form.dialog_open()


# Close and cancel


@pytest.mark.parametrize("tab", ["active-positions", "open-orders", "trade-history"])
@pytest.mark.parametrize("size", [None, D("0.0001")])
def test_press_close_closes_all_of_the_named_position_through_its_dialog(show: Open, tab: str, size: D | None) -> None:
    vest = show(positions=[A, B, f"{A}-2"], orders=[A], tab=tab)
    vest.form.press_close(A, size)
    vest.settle()
    assert vest.log() == [f"close dialog {A}", f"closed {A}"]
    assert not vest.form.dialog_open()


IN_DIALOG = "document.querySelector('[data-testid=close-dialog] [data-testid={}]')"
NOT_ALL: list[tuple[str, D | None, str]] = [
    (IN_DIALOG.format("ordertype-tab-market") + ".setAttribute('aria-selected', 'false')", None, "isn't set to Market"),
    ("document.querySelector('[data-testid=close-dialog] [role=slider]').setAttribute('aria-valuenow', '50')", None, "50%"),
    ("", D("0.0002"), "not all of the position"),
    (IN_DIALOG.format("close-submit") + ".disabled = true", None, "reaching the dialog's close button"),
    (IN_DIALOG.format("close-submit") + ".remove()", None, "expected one 'close-submit' in the close dialog, found 0"),
]


@pytest.mark.parametrize(("change", "size", "why"), NOT_ALL)
def test_press_close_refuses_a_dialog_that_would_not_close_all_of_it(show: Open, change: str, size: D | None, why: str) -> None:
    vest = show(positions=[A])
    vest.js(f"const open = openClose; openClose = id => {{ open(id); {change} }}")
    with pytest.raises(FormError, match=re.escape(why)):
        vest.form.press_close(A, size)
    vest.settle()
    assert vest.log() == [f"close dialog {A}"]
    assert not vest.form.dialog_open()


def test_press_close_refuses_when_no_dialog_opens(show: Open) -> None:
    vest = show(positions=[A])
    vest.js("openClose = id => log.push(`close dialog ${id}`)")
    with pytest.raises(FormError, match="expected one 'close-dialog' on the page, found 0"):
        vest.form.press_close(A)
    assert vest.log() == [f"close dialog {A}"]


def test_press_close_refuses_a_position_that_is_not_there(show: Open) -> None:
    vest = show(positions=[B])
    with pytest.raises(FormError, match=f"expected one 'position-close-{A}' on the page, found 0"):
        vest.form.press_close(A)
    assert vest.log() == []


def test_press_close_waits_for_a_slow_page(show: Open) -> None:
    vest = show(positions=[A], tab="open-orders", delay=LATE)
    vest.form.press_close(A)


def test_press_close_waits_for_the_positions_to_appear(show: Open) -> None:
    vest = show(tab="open-orders")
    vest.js(f"effects.tab = () => later({LATE}, () => set({{ positions: ['{A}'] }}))")
    vest.form.press_close(A)


def test_press_cancel_presses_the_only_button_for_that_order(show: Open) -> None:
    vest = show(orders=[A, B])
    vest.form.press_cancel(A)
    vest.settle()
    assert vest.log() == [f"cancel {A}"]


def test_press_cancel_waits_for_the_orders_to_appear(show: Open) -> None:
    vest = show()
    vest.js(f"effects.tab = () => {{ panel.textContent = ''; later({LATE}, () => set({{ orders: ['{A}'] }})) }}")
    vest.form.press_cancel(A)
    assert vest.log() == [f"cancel {A}"]


def test_press_cancel_refuses_when_there_are_no_orders(show: Open) -> None:
    vest = show()
    with pytest.raises(FormError, match=f"expected one 'order-cancel-{A}' on the page, found 0"):
        vest.form.press_cancel(A)


@pytest.mark.parametrize("others", [[B], []])
def test_press_cancel_refuses_an_order_that_is_not_there(show: Open, others: list[str]) -> None:
    vest = show(orders=others)
    vest.js("effects.tab = () => { panel.innerHTML = panel.innerHTML.replace('No open orders yet', 'Nothing here') }")
    with pytest.raises(FormError):
        vest.form.press_cancel(A)
    assert vest.log() == []


def test_press_cancel_refuses_two_buttons_for_one_order(show: Open) -> None:
    vest = show(orders=[A])
    vest.js(f"effects.tab = () => {DOUBLE}('order-cancel-{A}')")
    with pytest.raises(FormError, match="found 2"):
        vest.form.press_cancel(A)
    assert vest.log() == []


@pytest.mark.parametrize("wanted", ["1", "12", "23", "c", "order"])
def test_press_cancel_never_presses_another_order(show: Open, wanted: str) -> None:
    vest = show(orders=["123"])
    with pytest.raises(FormError):
        vest.form.press_cancel(wanted)
    assert vest.log() == []


# Number


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("0", D(0)), ("0.0125", D("0.0125")), ("1,234,567.89", D("1234567.89")), ("$1,234.50", D("1234.50")),
        (" 12 ", D(12)), ("", None), ("  ", None),
    ],
)  # fmt: skip
def test_number(text: str, expected: Decimal | None) -> None:
    assert number(text) == expected


@pytest.mark.parametrize("text", ["abc", "-", "$", "-3.5", ".5", "1.2.3", "$4.98K", "12 NQ", "10x", "1 234", "N/A"])
def test_number_refuses_anything_else(text: str) -> None:
    with pytest.raises(FormError, match="expected a number"):
        number(text)


@pytest.mark.parametrize("text", ["NaN", "Infinity", "1_000", "1,5", "27.300,25", "$1$2", "1e5"])
def test_number_refuses_a_number_written_another_way(text: str) -> None:
    with pytest.raises(FormError, match="expected a number"):
        number(text)


# The account bar


def _bar(vest: Replica, text: str, becomes: str) -> None:
    vest.js(f"const p = [...document.querySelectorAll('#account-bar p')].find(p => p.textContent.startsWith('{text}')); p.outerHTML = `{becomes}`")


def test_money_committed_and_drawdown_left(show: Open) -> None:
    vest = show()
    assert vest.form.committed() == (D(0), D(0)) and vest.form.drawdown_left() == D("8.90")
    _bar(vest, "In Positions", "<p>In Positions: $1,049.74</p>")
    assert vest.form.committed() == (D("1049.74"), D(0))


@pytest.mark.parametrize("becomes", ["", "<p>In Positions:</p>", "<p>In Positions: -</p>", "<p>In Positions: $4.98K</p>",
                                     "<p>In Positions: $0.00</p><p>In Positions: $49.74</p>"])
def test_money_that_cannot_be_read_is_never_zero(show: Open, becomes: str) -> None:
    vest = show()
    _bar(vest, "In Positions", becomes)
    with pytest.raises(FormError):
        vest.form.committed()


def test_a_position_using_all_the_trading_power_still_counts_as_loaded(show: Open) -> None:
    vest = show()
    vest.js("document.querySelector('[data-testid=\"trading-power\"]').textContent = '$0.00'")
    with pytest.raises(FormError, match="never showed"):  # nothing in yet, or nothing at all
        vest.form.wait_loaded(500)
    _bar(vest, "In Positions", "<p>In Positions: $499.32</p>")
    vest.form.wait_loaded(500)


def test_position_ids_come_from_the_page_and_must_match_its_count(show: Open) -> None:
    assert show().form.position_ids() == []
    vest = show(positions=[A, B])
    assert sorted(vest.form.position_ids()) == sorted([A, B])
    vest.js(f"document.querySelector('[data-testid=\"position-close-{A}\"]').remove()")
    with pytest.raises(FormError, match="counts 2"):
        vest.form.position_ids()


def test_reload_refreshes_the_tab_and_waits_for_the_accounts_figures(browser: Browser) -> None:
    context = browser.new_context()
    context.route("https://replica.test/**", lambda route: route.fulfill(body=REPLICA, content_type="text/html"))
    try:
        page = context.new_page()
        page.goto("https://replica.test/trade/NAS100-PERP")
        page.evaluate("() => { window.before = true }")
        OrderForm(page, patience_ms=400).reload()
        assert page.evaluate("() => window.before === undefined")  # a new document
        assert page.get_by_test_id("trading-power").inner_text() == "$4.98K"
    finally:
        context.close()
