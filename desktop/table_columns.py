"""Column sizing for the desktop client's tables.

Every column is user-resizable (drag a divider; double-click it to fit the
contents).  One or more *fill* columns soak up whatever width the others
leave, so the important one — usually the game name — gets the room instead
of an ID or path column hogging it.  Fill columns are weighted: ``{1: 3, 2: 1}``
gives column 1 three quarters of the spare width and column 2 a quarter.

The other columns start at a fixed width, or are fitted to their contents
(capped, so one long ROM id can't take the whole table) each time the table
is filled.  Auto-fitting only ever widens a column until the table is
emptied again, so live status updates don't make columns twitch.

Once the user drags a column it is theirs: it keeps its width and is never
auto-fitted or used as fill again.  The primary fill column is the
exception — it goes back to filling the spare width the next time the table
itself is resized.
"""

from __future__ import annotations

from PyQt6.QtCore import QEvent, QObject, QTimer
from PyQt6.QtWidgets import QHeaderView, QTableView

DEFAULT_AUTO_MAX = 260
DEFAULT_FILL_MIN = 120


class FlexibleColumns(QObject):
    def __init__(
        self,
        table: QTableView,
        fill: dict[int, int] | int,
        widths: dict[int, int] | None = None,
        *,
        auto_max: int = DEFAULT_AUTO_MAX,
        fill_min: int = DEFAULT_FILL_MIN,
    ) -> None:
        super().__init__(table)
        self._table = table
        self._fill = {fill: 1} if isinstance(fill, int) else dict(fill)
        self._primary = max(self._fill, key=lambda c: self._fill[c])
        self._fixed = dict(widths or {})
        self._auto_max = auto_max
        self._fill_min = fill_min
        self._user_sized: set[int] = set()
        self._busy = False
        self._emptied = True

        header = table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setMinimumSectionSize(28)
        # Sample rows when sizing to contents; a full ROM catalog is slow.
        header.setResizeContentsPrecision(300)
        table.setHorizontalScrollMode(QTableView.ScrollMode.ScrollPerPixel)
        header.sectionResized.connect(self._on_section_resized)
        table.viewport().installEventFilter(self)

        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.setInterval(0)
        self._fit_timer.timeout.connect(self.fit)

        model = table.model()
        model.rowsInserted.connect(self._schedule_fit)
        model.modelReset.connect(self._on_emptied)
        model.rowsRemoved.connect(self._on_rows_removed)
        model.dataChanged.connect(self._schedule_fit)

        self._apply(lambda: [
            table.setColumnWidth(col, width) for col, width in self._fixed.items()
        ])
        self.fit()

    # -- public ------------------------------------------------------------

    def fit(self) -> None:
        """Size auto columns to their contents, then refill the spare width."""
        table, header = self._table, self._table.horizontalHeader()

        def resize():
            for col in range(header.count()):
                if col in self._fill or col in self._fixed or col in self._user_sized:
                    continue
                want = max(table.sizeHintForColumn(col), header.sectionSizeHint(col))
                want = min(want, self._auto_max)
                if not self._emptied:
                    want = max(want, header.sectionSize(col))
                table.setColumnWidth(col, want)

        self._apply(resize)
        if table.model().rowCount() > 0:
            self._emptied = False
        # Content changes must not undo a width the user dragged the primary
        # column to; only resizing the table (or another column) refills it.
        self.refill(keep_user_primary=True)

    def refill(self, keep_user_primary: bool = False) -> None:
        """Share the width not used by other columns among the fill columns."""
        header = self._table.horizontalHeader()
        fill = {
            col: weight
            for col, weight in self._fill.items()
            if col not in self._user_sized
            or (col == self._primary and not keep_user_primary)
        }
        fill = {c: w for c, w in fill.items() if not header.isSectionHidden(c)}
        if not fill:
            return
        used = sum(
            header.sectionSize(col)
            for col in range(header.count())
            if col not in fill and not header.isSectionHidden(col)
        )
        spare = self._table.viewport().width() - used
        total = sum(fill.values())

        def resize():
            for col, weight in fill.items():
                floor = self._fill_min * (2 if col == self._primary else 1)
                self._table.setColumnWidth(col, max(floor, spare * weight // total))

        self._apply(resize)

    # -- internals ---------------------------------------------------------

    def _apply(self, fn) -> None:
        self._busy = True
        try:
            fn()
        finally:
            self._busy = False

    def _schedule_fit(self, *_args) -> None:
        self._fit_timer.start()

    def _on_emptied(self) -> None:
        self._emptied = True
        self._schedule_fit()

    def _on_rows_removed(self, *_args) -> None:
        if self._table.model().rowCount() == 0:
            self._emptied = True

    def _on_section_resized(self, col: int, _old: int, _new: int) -> None:
        if self._busy:
            return
        self._user_sized.add(col)
        if col != self._primary:
            self.refill()

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 (Qt API)
        if event.type() == QEvent.Type.Resize:
            self.refill()
        return False


def flexible_columns(
    table: QTableView,
    fill: dict[int, int] | int,
    widths: dict[int, int] | None = None,
    **kwargs,
) -> FlexibleColumns:
    """Install :class:`FlexibleColumns` on *table* (kept alive as its child)."""
    return FlexibleColumns(table, fill, widths, **kwargs)
