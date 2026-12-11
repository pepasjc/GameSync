"""ROM Manager tab — see what's installed on a device, and fix it.

Lists the games on the selected profile's device (per system), flags anything
its loader won't like, and lets the user delete, rename, normalize names and
repair the card.  The device-specific work lives in ``rom_manager``; this file
is only the UI and its worker thread (card I/O is slow, never block the UI).
"""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import Qt, QThread, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

import rom_manager as rm
from config import load_config, save_config
from rom_installer import available_systems_for_profiles, repair_installed_files
from table_columns import flexible_columns
from table_sorting import SORT_ROLE, SortableItem, make_sortable, sorting_suspended

_ISSUE_COLOR = QColor("#ff8a4c")
_COL_NAME, _COL_SYSTEM, _COL_DETAIL, _COL_SIZE, _COL_ISSUES = range(5)
_REPAIR_HELP = {
    rm.LAYOUT_GDEMU: (
        "Bring every game folder on this card up to the standard GDEMU layout\n"
        "(disc.gdi + trackNN.* filenames, name.txt and the other metadata\n"
        "caches), renumber the game folders so 02, 03, ... run in alphabetical\n"
        "order, then rebuild the menu's game list?\n\n"
        "Folder 01 keeps its place. The list is also patched into the menu\n"
        "image in folder 01 (the copy the console reads); its original bytes\n"
        "are backed up first."
    ),
    rm.LAYOUT_OPL: (
        "Create the missing APPS/ POPStarter launcher (renamed POPSTARTER.ELF +\n"
        "title.cfg) for every PS1 VCD, and remove launchers whose VCD is gone?\n\n"
        "Requires POPSTARTER.ELF in POPS/. Safe to run repeatedly."
    ),
    rm.LAYOUT_PSIO: (
        "Rename every file and folder that breaks PSIO's limits (names over 60\n"
        "characters or non-ASCII)?\n\n"
        "Each game's .bin/.cu2 pair stays on a matching name and MULTIDISC.LST\n"
        "is rewritten to match. Game folders without a cover.bmp get one from\n"
        "PSIO-Library when it has the game's serial."
    ),
}


def _fmt_size(num_bytes: int | None) -> str:
    if not num_bytes or num_bytes <= 0:
        return ""
    for unit, scale in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if num_bytes >= scale:
            return f"{num_bytes / scale:.1f} {unit}"
    return f"{num_bytes} B"


class _TaskWorker(QThread):
    """Run one callable off the UI thread."""

    done = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self):
        try:
            self.done.emit(self._fn())
        except Exception as exc:
            self.failed.emit(str(exc) or exc.__class__.__name__)


class _LogDialog(QDialog):
    """A scrollable report (or a confirmation, with ``confirm=True``)."""

    def __init__(self, parent, title: str, intro: str, lines: list[str], confirm=False):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(720, 420)
        layout = QVBoxLayout(self)
        label = QLabel(intro)
        label.setWordWrap(True)
        layout.addWidget(label)
        text = QPlainTextEdit("\n".join(lines) or "(nothing)")
        text.setReadOnly(True)
        text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        layout.addWidget(text)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
            if confirm
            else QDialogButtonBox.StandardButton.Ok
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class RomManagerTab(QWidget):
    # folder, system, device type — the window switches to the Normalizer.
    open_normalizer = pyqtSignal(str, str, str)

    def __init__(self, profiles_tab):
        super().__init__()
        self.profiles_tab = profiles_tab
        self._scan: rm.DeviceScan | None = None
        self._worker: _TaskWorker | None = None
        self._init_ui()
        self.refresh_profiles()

    # ── layout ──────────────────────────────────────────────────────────

    def _init_ui(self):
        layout = QVBoxLayout(self)

        top = QHBoxLayout()
        top.addWidget(QLabel("Profile:"))
        self.profile_combo = QComboBox()
        self.profile_combo.currentIndexChanged.connect(self._on_profile_changed)
        top.addWidget(self.profile_combo, 2)
        top.addWidget(QLabel("System:"))
        self.system_combo = QComboBox()
        self.system_combo.currentIndexChanged.connect(lambda _i: self.scan())
        top.addWidget(self.system_combo)
        self.scan_btn = QPushButton("Rescan")
        self.scan_btn.clicked.connect(self.scan)
        top.addWidget(self.scan_btn)
        self.open_btn = QPushButton("Open Folder")
        self.open_btn.clicked.connect(self._open_folder)
        top.addWidget(self.open_btn)
        layout.addLayout(top)

        self.warning_label = QLabel("")
        self.warning_label.setWordWrap(True)
        self.warning_label.setStyleSheet(
            "color: #ffb938; border: 1px solid #ffb938; border-radius: 4px; padding: 6px;"
        )
        self.warning_label.hide()
        layout.addWidget(self.warning_label)

        filter_row = QHBoxLayout()
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Filter installed games...")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._apply_filter)
        filter_row.addWidget(self.search_edit, 1)
        self.issues_only = QCheckBox("Problems only")
        self.issues_only.toggled.connect(self._apply_filter)
        filter_row.addWidget(self.issues_only)
        layout.addLayout(filter_row)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Name", "System", "Detail", "Size", "Problems"])
        flexible_columns(self.table, fill={_COL_NAME: 3, _COL_ISSUES: 2}, widths={_COL_SIZE: 90})
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        self.table.doubleClicked.connect(lambda _i: self.rename_selected())
        self.table.itemSelectionChanged.connect(self._update_buttons)
        make_sortable(self.table)
        layout.addWidget(self.table)

        actions = QHBoxLayout()
        self.delete_btn = QPushButton("Delete...")
        self.delete_btn.clicked.connect(self.delete_selected)
        self.rename_btn = QPushButton("Rename...")
        self.rename_btn.clicked.connect(self.rename_selected)
        self.normalize_btn = QPushButton("Normalize Names...")
        self.normalize_btn.clicked.connect(self.normalize)
        self.repair_btn = QPushButton("Repair Card...")
        self.repair_btn.clicked.connect(self.repair)
        self.sort_btn = QPushButton("Sort A-Z")
        self.sort_btn.setToolTip("Renumber game folders alphabetically (folder order is menu order).")
        self.sort_btn.clicked.connect(self.sort_gdemu)
        self.menu_btn = QPushButton("Rebuild Menu")
        self.menu_btn.setToolTip("Regenerate the game list inside the folder-01 menu disc.")
        self.menu_btn.clicked.connect(self.rebuild_menu)
        for btn in (
            self.delete_btn, self.rename_btn, self.normalize_btn,
            self.repair_btn, self.sort_btn, self.menu_btn,
        ):
            actions.addWidget(btn)
        actions.addStretch()
        self.space_label = QLabel("")
        actions.addWidget(self.space_label)
        layout.addLayout(actions)

        self.status_label = QLabel("")
        layout.addWidget(self.status_label)
        self._update_buttons()

    # ── profile / system ────────────────────────────────────────────────

    def refresh_profiles(self):
        current = self.profile_combo.currentText() or load_config().get(
            "last_manager_profile", ""
        )
        profiles = [p for p in self.profiles_tab.get_profiles() if p.get("path")]
        self.profile_combo.blockSignals(True)
        self.profile_combo.clear()
        for profile in profiles:
            self.profile_combo.addItem(profile.get("name", "Profile"), profile)
        idx = self.profile_combo.findText(current) if current else -1
        if idx >= 0:
            self.profile_combo.setCurrentIndex(idx)
        self.profile_combo.blockSignals(False)
        self._on_profile_changed()

    def _profile(self) -> dict | None:
        data = self.profile_combo.currentData()
        return data if isinstance(data, dict) else None

    def _on_profile_changed(self):
        profile = self._profile()
        name = self.profile_combo.currentText().strip()
        if name:
            cfg = load_config()
            if cfg.get("last_manager_profile") != name:
                cfg["last_manager_profile"] = name
                save_config(cfg)
        layout = rm.device_layout(profile) if profile else rm.LAYOUT_GENERIC
        systems = available_systems_for_profiles([profile]) if profile else []
        if layout == rm.LAYOUT_GDEMU:
            systems = ["DC"]
        current = self.system_combo.currentText()
        self.system_combo.blockSignals(True)
        self.system_combo.clear()
        self.system_combo.addItems(systems)
        idx = self.system_combo.findText(current)
        if idx >= 0:
            self.system_combo.setCurrentIndex(idx)
        self.system_combo.blockSignals(False)
        self.scan()

    # ── scanning ────────────────────────────────────────────────────────

    def scan(self):
        profile = self._profile()
        system = self.system_combo.currentText()
        if not profile:
            self._show_scan(None)
            self.status_label.setText("Add a sync profile with a device folder first.")
            return
        self.status_label.setText("Reading device...")
        self._run(lambda: rm.scan_device(profile, system), self._show_scan, quiet=True)

    def _show_scan(self, scan: rm.DeviceScan | None):
        self._scan = scan
        games = scan.games if scan else []
        with sorting_suspended(self.table):
            self.table.setRowCount(0)
            self.table.setRowCount(len(games))
            for row, game in enumerate(games):
                cells = [
                    game.name,
                    game.system,
                    game.detail,
                    _fmt_size(game.size),
                    "; ".join(game.issues),
                ]
                for col, text in enumerate(cells):
                    item = SortableItem(text)
                    if col == _COL_NAME:
                        item.setData(Qt.ItemDataRole.UserRole, game.key)
                        item.setToolTip(str(game.path))
                    if col == _COL_SIZE:
                        item.setData(SORT_ROLE, game.size)
                    if col == _COL_DETAIL and scan.layout == rm.LAYOUT_GDEMU:
                        # Folder number first: sort numerically by it.
                        item.setData(SORT_ROLE, int(game.path.name) if game.path.name.isdigit() else 0)
                    if game.issues:
                        item.setForeground(_ISSUE_COLOR)
                    if game.is_menu:
                        item.setForeground(QColor("#6b789f"))
                    self.table.setItem(row, col, item)
        warnings = scan.warnings if scan else []
        self.warning_label.setText("\n".join(f"⚠ {w}" for w in warnings))
        self.warning_label.setVisible(bool(warnings))
        if scan:
            problems = sum(1 for g in games if g.issues)
            total = sum(g.size for g in games)
            self.status_label.setText(
                f"{len([g for g in games if not g.is_menu])} game(s), {_fmt_size(total) or '0 B'}"
                + (f" — {problems} with problems" if problems else "")
                + f"   ({scan.root})"
            )
            if scan.free_bytes is not None:
                self.space_label.setText(
                    f"Free: {_fmt_size(scan.free_bytes)} of {_fmt_size(scan.total_bytes)}"
                )
        else:
            self.space_label.setText("")
        self._apply_filter()
        self._update_buttons()

    def _apply_filter(self):
        needle = self.search_edit.text().strip().casefold()
        problems_only = self.issues_only.isChecked()
        for row in range(self.table.rowCount()):
            name = self.table.item(row, _COL_NAME)
            issues = self.table.item(row, _COL_ISSUES)
            text = " ".join(
                (self.table.item(row, c).text() if self.table.item(row, c) else "")
                for c in (_COL_NAME, _COL_DETAIL)
            ).casefold()
            hide = bool(needle and needle not in text)
            if problems_only and not (issues and issues.text()):
                hide = True
            self.table.setRowHidden(row, hide or name is None)

    # ── selection helpers ───────────────────────────────────────────────

    def _selected_games(self) -> list[rm.InstalledGame]:
        if not self._scan:
            return []
        by_key = {g.key: g for g in self._scan.games}
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        games = []
        for row in rows:
            item = self.table.item(row, _COL_NAME)
            game = by_key.get(item.data(Qt.ItemDataRole.UserRole)) if item else None
            if game is not None:
                games.append(game)
        return games

    def _update_buttons(self):
        busy = self._worker is not None and self._worker.isRunning()
        layout = self._scan.layout if self._scan else None
        selected = [g for g in self._selected_games() if not g.is_menu]
        has_scan = self._scan is not None and not busy
        self.delete_btn.setEnabled(has_scan and bool(selected))
        self.rename_btn.setEnabled(has_scan and len(selected) == 1)
        self.normalize_btn.setEnabled(has_scan)
        self.repair_btn.setEnabled(has_scan and layout in _REPAIR_HELP)
        is_gdemu = layout == rm.LAYOUT_GDEMU
        self.sort_btn.setVisible(is_gdemu)
        self.menu_btn.setVisible(is_gdemu)
        self.sort_btn.setEnabled(has_scan)
        self.menu_btn.setEnabled(has_scan)
        self.scan_btn.setEnabled(not busy)
        self.open_btn.setEnabled(self._scan is not None)

    def _context_menu(self, pos):
        if not self._selected_games():
            return
        menu = QMenu(self)
        menu.addAction("Rename...", self.rename_selected).setEnabled(self.rename_btn.isEnabled())
        menu.addAction("Delete...", self.delete_selected).setEnabled(self.delete_btn.isEnabled())
        menu.addSeparator()
        menu.addAction("Show in folder", self._reveal_selected)
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _open_folder(self):
        if self._scan and self._scan.root.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._scan.root)))

    def _reveal_selected(self):
        games = self._selected_games()
        if games:
            target = games[0].path if games[0].path.is_dir() else games[0].path.parent
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    # ── running work ────────────────────────────────────────────────────

    def _run(self, fn, on_done, quiet=False):
        if self._worker is not None and self._worker.isRunning():
            return
        self._worker = _TaskWorker(fn, self)
        self._worker.done.connect(on_done)
        self._worker.failed.connect(lambda msg: self._on_failed(msg, quiet))
        self._worker.finished.connect(self._update_buttons)
        self._worker.start()
        self._update_buttons()

    def _on_failed(self, message: str, quiet: bool):
        if quiet:  # a failed scan: empty the table, explain in the status line
            self._show_scan(None)
        else:
            QMessageBox.critical(self, "ROM Manager", message)
        self.status_label.setText(message)

    def _report_and_rescan(self, title: str):
        def done(log):
            lines = [str(line) for line in (log or [])]
            if lines:
                _LogDialog(self, title, f"{title}: done.", lines).exec()
            self.scan()
        return done

    # ── actions ─────────────────────────────────────────────────────────

    def delete_selected(self):
        games = [g for g in self._selected_games() if not g.is_menu]
        if not games or not self._scan:
            return
        lines = [f"{g.name}    ({_fmt_size(g.size)})" for g in games]
        for g in games:
            lines.extend(f"    {p}" for p in g.paths)
        intro = (
            f"Permanently delete {len(games)} game(s) from the device? "
            "This cannot be undone. Save files are not touched."
        )
        if self._scan.layout == rm.LAYOUT_GDEMU:
            intro += (
                "\n\nThe remaining game folders are renumbered to close the gaps and "
                "the menu list is rebuilt."
            )
        if _LogDialog(self, "Delete Games", intro, lines, confirm=True).exec() != QDialog.DialogCode.Accepted:
            return
        scan = self._scan
        self.status_label.setText("Deleting...")
        self._run(lambda: rm.delete_games(scan, games), self._report_and_rescan("Delete"))

    def rename_selected(self):
        games = [g for g in self._selected_games() if not g.is_menu]
        if len(games) != 1 or not self._scan:
            return
        game, scan = games[0], self._scan
        hint = {
            rm.LAYOUT_GDEMU: "Menu name (written to name.txt):",
            rm.LAYOUT_OPL: "Game name (the serial prefix is kept):",
            rm.LAYOUT_PSIO: "Game name (made ASCII, max 60 characters):",
        }.get(scan.layout, "New name (the extension is kept):")
        new_name, ok = QInputDialog.getText(
            self, "Rename Game", hint, QLineEdit.EchoMode.Normal, rm.suggested_rename(scan, game)
        )
        if not ok or not new_name.strip() or new_name.strip() == game.name:
            return
        self.status_label.setText("Renaming...")
        self._run(lambda: rm.rename_game(scan, game, new_name), self._report_and_rescan("Rename"))

    def normalize(self):
        if not self._scan:
            return
        scan = self._scan
        if scan.layout == rm.LAYOUT_GDEMU:
            games = [g for g in self._selected_games() if not g.is_menu] or scan.games
            self.status_label.setText("Looking up names in the Dreamcast DAT...")
            self._run(
                lambda: rm.gdemu_normalized_names(scan, games),
                lambda names: self._confirm_gdemu_names(scan, names),
            )
            return
        profile = self._profile() or {}
        self.open_normalizer.emit(
            str(scan.root), self.system_combo.currentText(), str(profile.get("device_type", ""))
        )

    def _confirm_gdemu_names(self, scan: rm.DeviceScan, names: dict):
        self.status_label.setText("")
        if not names:
            QMessageBox.information(
                self, "Normalize Names",
                "Every game already carries its DAT name (or isn't in the DAT).",
            )
            return
        by_path = {str(g.path): g for g in scan.games}
        lines = [
            f"{Path(p).name}: {by_path[p].name if p in by_path else '?'}  ->  {n}"
            for p, n in sorted(names.items())
        ]
        intro = f"Set the menu name of {len(names)} game(s) to the Redump DAT name?"
        if _LogDialog(self, "Normalize Names", intro, lines, confirm=True).exec() != QDialog.DialogCode.Accepted:
            return
        self._run(lambda: rm.apply_gdemu_names(scan, names), self._report_and_rescan("Normalize"))

    def repair(self):
        profile, scan = self._profile(), self._scan
        if not profile or not scan or scan.layout not in _REPAIR_HELP:
            return
        reply = QMessageBox.question(
            self, "Repair Card", f"{_REPAIR_HELP[scan.layout]}\n\nFolder:\n{scan.root}",
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        system = self.system_combo.currentText()
        self.status_label.setText("Repairing...")

        def work():
            return [f"{a}  ->  {b}" for a, b in repair_installed_files(profile, system)]

        def done(log):
            if not log:
                QMessageBox.information(self, "Repair Card", "Nothing needed fixing.")
                self.scan()
            else:
                self._report_and_rescan("Repair")(log)

        self._run(work, done)

    def sort_gdemu(self):
        scan = self._scan
        if not scan:
            return
        reply = QMessageBox.question(
            self, "Sort A-Z",
            "Renumber the game folders so they run alphabetically from 02 and rebuild "
            "the menu list? Folder 01 (the menu) stays put.",
        )
        if reply == QMessageBox.StandardButton.Yes:
            self._run(lambda: rm.sort_gdemu(scan), self._report_and_rescan("Sort"))

    def rebuild_menu(self):
        scan = self._scan
        if scan:
            self._run(lambda: rm.rebuild_gdemu_menu(scan), self._report_and_rescan("Rebuild Menu"))
