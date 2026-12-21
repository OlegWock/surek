"""Backups screen for TUI."""

from datetime import datetime

from textual.app import ComposeResult
from textual.containers import Container
from textual.widgets import DataTable

from surek.backup.client import list_runs
from surek.core.config import load_config
from surek.core.stacks import SYSTEM_STACK_NAME
from surek.utils.logging import format_bytes

# Row height for table padding (1 = default, 3 = extra vertical space)
ROW_HEIGHT = 3
CELL_PADDING = "  "  # Horizontal padding for cells

COLUMNS = ("Stack", "Taken", "Contents", "New data", "Status")


def _centered(text: str) -> str:
    """Center text vertically and add horizontal padding."""
    return f"\n{CELL_PADDING}{text}{CELL_PADDING}\n"


class BackupsPane(Container):
    """Pane showing available backups."""

    def compose(self) -> ComposeResult:
        yield DataTable(id="backups-table", zebra_stripes=True)

    def on_mount(self) -> None:
        table = self.query_one("#backups-table", DataTable)
        table.cursor_type = "row"
        table.header_height = ROW_HEIGHT
        table.add_columns(*(_centered(column) for column in COLUMNS))
        self.refresh_data()

    def _add_message_row(self, table: DataTable[str], message: str, key: str) -> None:
        cells = [_centered(message)] + [_centered("-")] * (len(COLUMNS) - 1)
        table.add_row(*cells, key=key, height=ROW_HEIGHT)

    def refresh_data(self) -> None:
        table = self.query_one("#backups-table", DataTable)
        table.clear()

        try:
            config = load_config()

            if not config.backup:
                self._add_message_row(table, "Backup not configured", "not-configured")
                return

            runs = list_runs()

            if not runs:
                self._add_message_row(table, "No backups found", "empty")
                return

            for run in runs[:50]:  # Limit to 50 for performance
                stack = "system" if run["stack"] == SYSTEM_STACK_NAME else run["stack"]
                taken = datetime.fromisoformat(run["time"]).astimezone()
                contents = ", ".join(f"{v['name']}: {v['strategy']}" for v in run["volumes"])
                table.add_row(
                    _centered(stack),
                    _centered(taken.strftime("%Y-%m-%d %H:%M")),
                    _centered(contents or "-"),
                    _centered(format_bytes(run["bytes_added"])),
                    _centered(run["status"]),
                    key=f"{run['stack']}/{run['run']}",
                    height=ROW_HEIGHT,
                )

        except Exception as e:
            self._add_message_row(table, f"Error: {e}", "error")
