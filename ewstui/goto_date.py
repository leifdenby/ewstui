"""`D` in the calendar: go to a date — browse a month calendar (`[`/`]` a
month, `j`/`k` a week, `h`/`l` a day) or type one (`14 feb`, `+8w`,
`in 2 months`, `fri`), Enter goes there, Esc stays put."""

from __future__ import annotations

from datetime import date

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, Label

from .dates import parse_date
from .widgets.date_picker import DatePicker


class GoToDateScreen(ModalScreen[date | None]):
    """Dismisses with the day picked, or None."""

    BINDINGS = [
        Binding("escape", "cancel", "Close"),
        Binding("enter", "go", "Go", show=False),
    ]

    DEFAULT_CSS = """
    GoToDateScreen {
        align: center middle;
    }
    #goto-box {
        width: 40;
        height: auto;
        border: round $accent;
        border-title-align: left;
        border-subtitle-align: right;
        background: $surface;
        padding: 0 1;
    }
    #goto-text {
        margin-top: 1;
    }
    #goto-keys {
        color: $text-muted;
        margin-top: 1;
    }
    """

    def __init__(self, start: date, today: date | None = None) -> None:
        super().__init__()
        self._start = start
        self._today = today or date.today()

    def compose(self) -> ComposeResult:
        with Vertical(id="goto-box") as box:
            box.border_title = "Go to date"
            box.border_subtitle = "Enter go · Esc close"
            yield DatePicker(value=self._start, today=self._today, id="goto-picker")
            text = Input(placeholder="14 feb, +8w, in 2 months, fri", id="goto-text")
            text.border_title = "or type a date"
            yield text
            yield Label(
                "h/l day · j/k week · [ ] month · t today\nTab to type a date",
                id="goto-keys",
                markup=False,
            )

    def on_mount(self) -> None:
        self.query_one(DatePicker).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        day = parse_date(event.value, self._today)
        if day is None:
            self.app.bell()
            self.notify(f"Couldn't read {event.value!r} as a date", severity="warning")
            return
        self.dismiss(day)

    def action_go(self) -> None:
        self.dismiss(self.query_one(DatePicker).value)

    def action_cancel(self) -> None:
        self.dismiss(None)
