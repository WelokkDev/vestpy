"""Vest's order form, filled and clicked through Playwright.

Every setter waits for its control to take, and `fill` reads the whole form back
at the end, because the page remembers the last order's settings. Only `submit`,
`press_close`, `press_cancel` and `set_leverage` change the account.

FormError always means nothing was sent. Any other error from those four means the
click may have gone through.

Controls were mapped on 2026-12-01, and the Open Orders panel and leverage dialog
on 2026-12-03; a Vest release can move them.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from vestpy.trade.rules import Entry, Refused

if TYPE_CHECKING:
    from playwright.sync_api import Locator, Page

LEVERAGES = (10, 20, 30, 40, 50)
NUMBER = re.compile(r"\$?(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)")
TRADES_TAB = "activity-tab-trades"  # beside the chart, next to Book
QUICK_MS = 300  # all `show_trades` gives the page for a step
RELOAD_MS = 30_000
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
UNIT_CONTROLS = ("size-unit-select", "size-unit-toggle")  # a list on some markets, a toggle on others


class FormError(Refused):
    """The page doesn't look or behave as expected. Nothing was sent."""


@dataclass(frozen=True, slots=True)
class Fields:
    """The order form, read back from the page."""

    order_type: str
    size: Decimal | None
    unit: str
    price: Decimal | None
    tif: str
    reduce_only: bool
    leverage: int
    exits_on: bool
    exits_unit: str | None
    exits_as_limit: bool | None
    tp: Decimal | None
    sl: Decimal | None
    order_value: Decimal | None

    def expected(self, entry: Entry, unit: str) -> Fields:
        """How this form should read for `entry`; its leverage and order value are left as they are."""
        return Fields(
            order_type=entry.order_type,
            size=entry.size,
            unit=unit,
            price=entry.price,
            tif=entry.tif,
            reduce_only=False,
            leverage=self.leverage,
            exits_on=True,
            exits_unit="price",
            exits_as_limit=False,
            tp=entry.tp,
            sl=entry.sl,
            order_value=self.order_value,
        )


def number(text: str) -> Decimal | None:
    text = text.strip()
    if not text:
        return None
    m = NUMBER.fullmatch(text)
    if m is None:
        raise FormError(f"expected a number, read {text!r}")
    return Decimal(m.group(1).replace(",", ""))


@contextmanager
def _page_errors(doing: str) -> Generator[None]:
    from playwright.sync_api import Error

    try:
        yield
    except Error as e:
        raise FormError(f"{doing}: {str(e).splitlines()[0]}") from e


class OrderForm:
    def __init__(self, page: Page, *, patience_ms: int = 1500, settle_ms: int = 200) -> None:
        self._patience_ms = patience_ms
        self._settle_ms = settle_ms
        self.use(page)

    def use(self, page: Page) -> None:
        """Drive this page from now on: the tab was opened again."""
        self._page = page
        page.set_default_timeout(self._patience_ms)

    # Finding and waiting

    def _until(self, check: Callable[[], bool]) -> bool:
        for _ in range(self._patience_ms // 25):
            if check():
                return True
            self._page.wait_for_timeout(25)
        return check()

    def until(self, check: Callable[[], bool]) -> bool:
        """Whether `check` comes true within the form's patience."""
        return self._until(check)

    def _one(self, test_id: str) -> Locator:
        found = self._page.get_by_test_id(test_id)
        if not self._until(lambda: found.count() == 1):
            raise FormError(f"expected one {test_id!r} on the page, found {found.count()}")
        return found

    def _click(self, target: Locator, doing: str) -> None:
        with _page_errors(doing):
            target.click()

    def _text(self, test_id: str) -> str:
        with _page_errors(f"reading {test_id}"):
            return " ".join(self._one(test_id).inner_text().split())

    def _flag(self, test_id: str, attribute: str) -> bool:
        with _page_errors(f"reading {test_id}"):
            value = self._one(test_id).get_attribute(attribute)
        if value not in ("true", "false"):
            raise FormError(f"{test_id} doesn't say whether it is on ({attribute}={value!r})")
        return value == "true"

    def _value(self, test_id: str) -> Decimal | None:
        with _page_errors(f"reading {test_id}"):
            return number(self._one(test_id).input_value())

    def _paragraph(self, start: str) -> str:
        found = self._page.locator("p").filter(has_text=re.compile(rf"^\s*{re.escape(start)}\s*:")).filter(visible=True)
        if not self._until(lambda: found.count() == 1):
            raise FormError(f"expected one {start!r} on the page, found {found.count()}")
        with _page_errors(f"reading {start}"):
            return found.inner_text().rpartition(":")[2]

    def _money(self, start: str) -> Decimal:
        value = number(self._paragraph(start))
        if value is None:
            raise FormError(f"{start!r} shows no amount")
        return value

    # What the page shows

    def reload(self) -> None:
        """Refresh the tab, as F5 does, and wait for the account's figures."""
        with _page_errors("refreshing the tab"):
            self._page.reload(wait_until="domcontentloaded", timeout=RELOAD_MS)
        self.wait_loaded()

    def wait_loaded(self, timeout_ms: int = 20_000) -> None:
        """Wait until the account's figures are in: until then the page can look flat. A position can use
        all the trading power, so money in positions counts too."""
        power = self._page.get_by_test_id("trading-power")
        held = self._page.locator("p").filter(has_text=re.compile(r"^\s*In Positions\s*:")).filter(visible=True)
        for _ in range(timeout_ms // 250):
            if any(f.count() == 1 and re.search(r"\$(?!0(?:\.0+)?$)\d", f.inner_text().strip()) for f in (power, held)):
                self._page.wait_for_timeout(1000)
                return
            self._page.wait_for_timeout(250)
        raise FormError("the page never showed the account's trading power")

    def path(self) -> str:
        return re.sub(r"^https?://[^/]+", "", self._page.url).partition("?")[0].rstrip("/")

    def account(self) -> str:
        return self._text("account-selector-trigger")

    def count(self, tab: str) -> int:
        """How many positions (`active-positions`) or orders (`open-orders`) the page shows."""
        text = self._text(f"account-tab-{tab}")
        m = re.fullmatch(r"(?:(?:Active )?Positions|Open Orders)(?: \((\d+)\))?", text)
        if m is None:
            raise FormError(f"can't read a count from {text!r}")
        return int(m.group(1) or 0)

    def committed(self) -> tuple[Decimal, Decimal]:
        """Dollars in positions and in orders."""
        return self._money("In Positions"), self._money("In Orders")

    def drawdown_left(self) -> Decimal:
        return self._money("Max. Drawdown Left")

    def value(self) -> Decimal:
        """The account's value, open positions at their unrealized PnL included."""
        return self._money("Value")

    def position_ids(self) -> list[str]:
        shown = self.count("active-positions")
        self._tab("account-tab-active-positions")
        buttons = self._page.get_by_test_id(re.compile("^position-close-"))
        if not self._until(lambda: buttons.count() == shown):
            raise FormError(f"the page counts {shown} positions but shows {buttons.count()}")
        return [(b.get_attribute("data-testid") or "").removeprefix("position-close-") for b in buttons.all()]

    def notices(self) -> str:
        region = self._page.get_by_role("region", name=re.compile("Notifications"))
        return " ".join(region.first.inner_text().split()) if region.count() else ""

    def dialog_open(self) -> bool:
        return self._page.locator('[role="dialog"], [role="alertdialog"]').filter(visible=True).count() > 0

    def leverage(self) -> int:
        text = self._text("leverage-button")
        m = re.fullmatch(r"(\d+)x", text)
        if m is None:
            raise FormError(f"leverage shows {text!r}")
        return int(m.group(1))

    def show_trades(self) -> bool:
        """Show the Trades tab: the page sends trades only while it shows. True if it clicked.
        Looks once and never waits, unlike the rest of the form: it shares the page's thread
        with the stop-trigger watch."""
        tab = self._page.get_by_test_id(TRADES_TAB)
        if (found := tab.count()) != 1:
            raise FormError(f"expected one {TRADES_TAB!r} on the page, found {found}")

        def selected() -> bool:
            return tab.get_attribute("aria-selected", timeout=QUICK_MS) == "true"

        with _page_errors(f"showing {TRADES_TAB}"):
            if selected():
                return False
            tab.click(timeout=QUICK_MS)
            for _ in range(QUICK_MS // 25):
                if selected():
                    return True
                self._page.wait_for_timeout(25)
        raise FormError(f"clicked {TRADES_TAB}, but it didn't take")

    # Filling

    def _type(self, test_id: str, value: Decimal | None) -> None:
        with _page_errors(f"typing into {test_id}"):
            self._one(test_id).fill("" if value is None else format(value, "f"))
        if not self._until(lambda: self._value(test_id) == value):
            raise FormError(f"{test_id} shows {self._value(test_id)} after typing {value}")

    def _check(self, test_id: str, on: bool) -> None:
        if self._flag(test_id, "aria-checked") != on:
            self._click(self._one(test_id), f"clicking {test_id}")
        if not self._until(lambda: self._flag(test_id, "aria-checked") == on):
            raise FormError(f"couldn't turn {test_id} {'on' if on else 'off'}")

    def _tab(self, test_id: str) -> None:
        if not self._flag(test_id, "aria-selected"):
            self._click(self._one(test_id), f"clicking {test_id}")
        if not self._until(lambda: self._flag(test_id, "aria-selected")):
            raise FormError(f"couldn't select {test_id}")

    def _choose(self, test_id: str, option: str) -> None:
        if self._text(test_id) != option:
            self._click(self._one(test_id), f"opening {test_id}")
            try:
                self._click(self._page.get_by_role("option", name=option, exact=True), f"choosing {option!r}")
            except FormError:
                self._page.keyboard.press("Escape")
                raise
        if not self._until(lambda: self._text(test_id) == option):
            raise FormError(f"{test_id} shows {self._text(test_id)!r}, not {option!r}")

    def _unit_control(self) -> str:
        def present() -> list[str]:
            return [c for c in UNIT_CONTROLS if self._page.get_by_test_id(c).count() == 1]

        if not self._until(lambda: len(present()) == 1):
            raise FormError(f"expected one size-unit control, found {present() or 'none'}")
        return present()[0]

    def _choose_unit(self, unit: str) -> None:
        control = self._unit_control()
        if control == "size-unit-select":
            self._choose(control, unit)
            return
        clicks = 0
        while self._text(control) != unit:
            if clicks == 2:
                raise FormError(f"{control} shows {self._text(control)!r}, not {unit!r}")
            self._click(self._one(control), f"clicking {control}")
            clicks += 1
            self._until(lambda: self._text(control) == unit)

    def fill(self, entry: Entry, unit: str) -> None:
        """Fill in the order Vest gets: a stop entry's trigger stays with the trader."""
        self._tab(f"ordertype-tab-{entry.order_type}")
        self._choose_unit(unit)
        self._choose("tif-select", entry.tif)
        if self._flag("reduce-only-checkbox", "aria-checked"):
            self._check("reduce-only-checkbox", False)
        self._check("tpsl-toggle", True)
        self._tab("tpsl-unit-price")
        self._check("tpsl-limit-switch", False)
        if entry.price is not None:
            self._type("price-input", entry.price)
        self._type("size-input", entry.size)
        self._type("tpsl-input-sl", entry.sl)
        self._type("tpsl-input-tp", entry.tp)
        self._page.wait_for_timeout(self._settle_ms)
        got = self.read()
        if got != got.expected(entry, unit):
            raise FormError(f"the form changed after it was filled: {got}")

    def fill_exit(self, size: Decimal, price: Decimal, unit: str) -> None:
        """Fill in a reduce-only limit (GTC) with no stop or target of its own: an exit that rests in the book."""
        self._tab("ordertype-tab-limit")
        self._choose_unit(unit)
        self._choose("tif-select", "GTC")
        self._check("tpsl-toggle", False)
        self._check("reduce-only-checkbox", True)
        self._type("price-input", price)
        self._type("size-input", size)
        self._page.wait_for_timeout(self._settle_ms)
        got = self.read()
        shown = (got.order_type, got.size, got.unit, got.price, got.tif, got.reduce_only, got.exits_on)
        if shown != ("limit", size, unit, price, "GTC", True, False):
            raise FormError(f"the exit form shows {got}")

    def read(self) -> Fields:
        limit = self._flag("ordertype-tab-limit", "aria-selected")
        if limit == self._flag("ordertype-tab-market", "aria-selected"):
            raise FormError("the form is on neither Market nor Limit")
        on = self._flag("tpsl-toggle", "aria-checked")
        units = [u for u in ("price", "usd", "pct") if on and self._flag(f"tpsl-unit-{u}", "aria-selected")]
        return Fields(
            order_type="limit" if limit else "market",
            size=self._value("size-input"),
            unit=self._text(self._unit_control()),
            price=self._value("price-input") if limit else None,
            tif=self._text("tif-select"),
            reduce_only=self._flag("reduce-only-checkbox", "aria-checked"),
            leverage=self.leverage(),
            exits_on=on,
            exits_unit=units[0] if len(units) == 1 else None,
            exits_as_limit=self._flag("tpsl-limit-switch", "aria-checked") if on else None,
            tp=self._value("tpsl-input-tp") if on else None,
            sl=self._value("tpsl-input-sl") if on else None,
            order_value=self._order_value(),
        )

    def _order_value(self) -> Decimal | None:
        label = self._one("order-form").get_by_role("button", name="Order Value", exact=True)
        with _page_errors("reading the order value"):
            if label.count() != 1:
                return None
            text = label.locator("xpath=following::p[1]").inner_text()
        try:
            return number(text)
        except FormError:
            return None

    def clear(self) -> None:
        self._type("size-input", None)

    # Acting

    def _submit_button(self, side: str) -> Locator:
        if side not in ("buy", "sell"):
            raise FormError(f"side must be 'buy' or 'sell', not {side!r}")
        return self._one("submit-long" if side == "buy" else "submit-short")

    def can_submit(self, side: str) -> bool:
        button = self._submit_button(side)
        return button.is_enabled() and button.get_attribute("aria-busy") != "true"

    def submit(self, side: str) -> None:
        """Click once, now or not at all: a late click could send an order at an old price."""
        button = self._submit_button(side)
        if not self.can_submit(side):
            raise FormError("the page won't accept the order")
        with _page_errors("reaching the submit button"):
            button.click(trial=True, timeout=200)
        button.click(timeout=200, no_wait_after=True)

    def set_leverage(self, value: int) -> None:
        if value not in LEVERAGES:
            raise FormError(f"leverage must be one of {LEVERAGES}")
        if self.leverage() == value:
            return
        self._click(self._one("leverage-button"), "opening leverage")
        dialog = self._page.get_by_role("dialog").filter(has_text="Change Leverage")
        try:
            self._click(dialog.get_by_role("button", name=f"{value}x", exact=True), f"choosing {value}x")
        except FormError:
            self._page.keyboard.press("Escape")
            raise
        self._click(dialog.get_by_role("button", name=f"Change to {value}x", exact=True), "confirming leverage")
        if not self._until(lambda: not dialog.is_visible() and self.leverage() == value):
            raise RuntimeError(f"leverage shows {self.leverage()}x after asking for {value}x; check the page")

    def press_close(self, position_id: str, size: Decimal | None = None) -> None:
        """Close all of a position at market. Close on its row opens a dialog set to a market
        close of all of it (seen 2026-12-03); anything else is refused before its Close button."""
        self._tab("account-tab-active-positions")
        self._click(self._one(f"position-close-{position_id}"), "opening the close dialog")
        dialog = self._one("close-dialog")
        try:
            submit = self._close_all(dialog, size)
            with _page_errors("reaching the dialog's close button"):
                submit.click(trial=True, timeout=200)
        except Exception:
            self._page.keyboard.press("Escape")
            raise
        submit.click(timeout=200, no_wait_after=True)

    def _close_all(self, dialog: Locator, size: Decimal | None) -> Locator:
        """The dialog's Close button, once the dialog reads as a market close of all of the position."""

        def inside(test_id: str) -> Locator:
            found = dialog.get_by_test_id(test_id)
            if not self._until(lambda: found.count() == 1):
                raise FormError(f"expected one {test_id!r} in the close dialog, found {found.count()}")
            return found

        slider = dialog.get_by_role("slider")
        with _page_errors("reading the close dialog"):
            market = inside("ordertype-tab-market").get_attribute("aria-selected")
            amount = number(inside("size-input").input_value())
            share = slider.get_attribute("aria-valuenow") if slider.count() == 1 else None
            submit = inside("close-submit")
            label = " ".join(submit.inner_text().split())
        if market != "true":
            raise FormError("the close dialog isn't set to Market")
        if share != "100" or (size is not None and amount != size):
            raise FormError(f"the close dialog reads {label!r} ({share}%), not all of the position")
        return submit

    def press_cancel(self, order_id: str) -> None:
        """Cancels on the click, with no pop-up (seen 2026-12-03)."""
        if UUID.fullmatch(order_id) is None:
            raise FormError(f"not an order id: {order_id!r}")
        self._tab("account-tab-open-orders")
        self._one(f"order-cancel-{order_id}").click(no_wait_after=True)
