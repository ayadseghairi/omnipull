"""Glass-styled PySide6 desktop application."""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import http.client
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QDateTime, QThread, QTimer, Qt, Signal, QUrl, QPoint, QModelIndex
from PySide6.QtGui import QCursor, QAction, QDesktopServices, QIcon, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QDateTimeEdit, QDialog, QDialogButtonBox, QFrame, QHBoxLayout,
    QHeaderView, QMenu,
    QInputDialog, QLabel, QLineEdit, QMainWindow, QMessageBox, QProgressBar,
    QPushButton, QSplitter, QStackedWidget, QTableWidget,
    QTableWidgetItem, QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout,
    QWidget,
)

from omnipull import __version__
from omnipull.core.config import ConfigStore, category_for, is_magnet
from omnipull.core.engines import engine_executable, filename_from_url, safe_filename
from omnipull.core.i18n import I18nManager
from omnipull.core.ipc_server import RPCServer, create_handler
from omnipull.core.queue_manager import PAGE_ENGINE_CATEGORIES, QueueManager
from omnipull.core.router import URLRouter
from omnipull.gui.chunk_grid import ChunkCommitGrid
from omnipull.gui.download_dialog import DownloadConfirmDialog
from omnipull.gui.icons import application_icon
from omnipull.gui.theme import APP_STYLESHEET
from omnipull.gui.tray import OmniPullTray
from omnipull.gui.widgets import (
    ChecksumDialog, ConnectionThreadsTable, EngineStatusBadge, SpeedSparkline,
    stop_active_proxy_tests, toolbar_icon,
)

TABLE_HEADER_KEYS = (
    "file_name",
    "size",
    "status_progress",
    "transfer_rate",
    "time_left",
    "segments",
    "resume",
    "date_added",
)


def format_bytes(value: int) -> str:
    if value <= 0:
        return "—"
    amount = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if amount < 1024 or unit == "TB":
            return f"{amount:.1f} {unit}"
        amount /= 1024
    return "—"


def format_eta(seconds: float) -> str:
    if seconds <= 0 or seconds > 99 * 3600:
        return "—"
    minutes, seconds_left = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:d}:{minutes:02d}:{seconds_left:02d}" if hours else f"{minutes:02d}:{seconds_left:02d}"


class QueueWorker(QThread):
    finished_queue = Signal(object)
    item_finished = Signal(object)
    failed = Signal(str)
    progress = Signal(str, int, int, float)
    chunk = Signal(str, int, str, int, int, float, bool)

    def __init__(self, manager: QueueManager, *, scheduled_only: bool = False) -> None:
        super().__init__()
        self.manager = manager
        self.scheduled_only = scheduled_only

    def run(self) -> None:
        try:
            results = asyncio.run(
                self.manager.run_queue(
                    progress=lambda item_id, done, total, speed: self.progress.emit(
                        item_id, done, total, speed
                    ),
                    chunk_progress=lambda item_id, index, state, done, total, speed, verified:
                    self.chunk.emit(item_id, index, state, done, total, speed, verified),
                    scheduled_only=self.scheduled_only,
                    requested_only=True,
                    on_result=self.item_finished.emit,
                )
            )
            self.finished_queue.emit(results)
        except Exception as exc:
            self.failed.emit(str(exc))


class YouTubeSearchWorker(QThread):
    found = Signal(object)
    failed = Signal(str)

    def __init__(self, executable: str, query: str, parent=None) -> None:
        super().__init__(parent)
        self.executable = executable
        self.query = query

    def run(self) -> None:
        try:
            result = subprocess.run(
                [self.executable, "--flat-playlist", "--dump-single-json",
                 f"ytsearch10:{self.query}"],
                check=True, capture_output=True, text=True, timeout=30,
            )
            self.found.emit(json.loads(result.stdout).get("entries") or [])
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
            self.failed.emit(str(exc))


class EmptyState(QFrame):
    paste_requested = Signal()
    extension_requested = Signal()

    def __init__(self, i18n: I18nManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.i18n = i18n
        self.setObjectName("emptyStateCard")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(32, 24, 32, 24)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        logo = QLabel()
        logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        logo.setPixmap(application_icon().pixmap(104, 104))
        layout.addWidget(logo)
        self.title = QLabel()
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title.setStyleSheet("font-size: 22px; font-weight: 750; color: #FFF7ED;")
        layout.addWidget(self.title)
        self.instruction = QLabel()
        self.instruction.setObjectName("mutedLabel")
        self.instruction.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.instruction)
        shortcuts = QHBoxLayout()
        self.paste = QPushButton()
        self.paste.setObjectName("primaryButton")
        self.paste.clicked.connect(self.paste_requested)
        self.extension = QPushButton()
        self.extension.clicked.connect(self.extension_requested)
        shortcuts.addStretch(1)
        shortcuts.addWidget(self.paste)
        shortcuts.addWidget(self.extension)
        shortcuts.addStretch(1)
        layout.addLayout(shortcuts)
        self.drag_hint = QLabel()
        self.drag_hint.setObjectName("mutedLabel")
        self.drag_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.drag_hint)
        layout.addSpacing(8)
        engine_row = QHBoxLayout()
        engine_row.addStretch(1)
        self.engine_badges = []
        for executable, label in (
            ("yt-dlp", "yt-dlp"),
            ("aria2c", "aria2c"),
            ("spotdl", "spotDL"),
            ("gallery-dl", "gallery-dl"),
            ("streamlink", "Streamlink"),
        ):
            badge = EngineStatusBadge(label, bool(engine_executable(executable)), i18n=i18n)
            self.engine_badges.append(badge)
            engine_row.addWidget(badge)
        engine_row.addStretch(1)
        layout.addLayout(engine_row)
        self.retranslate_ui()

    def retranslate_ui(self) -> None:
        self.title.setText(self.i18n.t("empty.title"))
        self.instruction.setText(self.i18n.t("empty.instruction"))
        self.paste.setText(self.i18n.t("empty.paste_url"))
        self.extension.setText(self.i18n.t("empty.browser_extension"))
        self.extension.setToolTip(self.i18n.t("empty.extension_tooltip"))
        self.drag_hint.setText(self.i18n.t("empty.drag_drop"))
        for badge in self.engine_badges:
            badge.retranslate_ui()


class OmniPullWindow(QMainWindow):
    rpc_wake_requested = Signal()
    rpc_confirmation_requested = Signal(object)

    def __init__(
        self,
        *,
        config=None,
        i18n: I18nManager | None = None,
        recover_interrupted: bool = True,
    ) -> None:
        super().__init__()
        self.store = ConfigStore()
        self.config = config or self.store.load()
        self.i18n = i18n or I18nManager(self.config.language)
        self.rpc_wake_requested.connect(
            self._wake_from_rpc, Qt.ConnectionType.QueuedConnection
        )
        self.rpc_confirmation_requested.connect(
            self._confirm_from_rpc, Qt.ConnectionType.QueuedConnection
        )
        self._command_buttons: dict[str, QToolButton] = {}
        self.manager = QueueManager(self.config.database_path, self.config)
        self.rpc_server = None
        try:
            self.rpc_server = RPCServer(
                (self.config.rpc_host, self.config.rpc_port),
                create_handler(
                    self.manager,
                    self.config.rpc_token,
                    focus_callback=self.rpc_wake_requested.emit,
                    confirm_callback=self.rpc_confirmation_requested.emit,
                ),
            )
            self.rpc_thread = threading.Thread(
                target=self.rpc_server.serve_forever,
                name="omnipull-rpc",
                daemon=True,
            )
            self.rpc_thread.start()
        except OSError:
            logging.getLogger(__name__).exception(
                "Could not start OmniPull's loopback RPC server"
            )
        if recover_interrupted:
            self.manager.recover_interrupted()
        self.router = URLRouter()
        self._active_filter: tuple[str, str] = ("all", "")
        self._speed_history: dict[str, list[float]] = {}
        self._row_for_id: dict[str, int] = {}
        self._started_ids: set[str] = set()
        self._inspected_id: str | None = None
        self._removing_ids: set[str] = set()
        self._search_worker: YouTubeSearchWorker | None = None
        self._table_signature: list[tuple] = []
        self._chunk_count = max(16, min(32, self.config.max_segments))
        self._drag_origin = None
        self._clipboard_enabled = False
        self.worker: QueueWorker | None = None
        self.queue_timer = QTimer(self)
        self.queue_timer.setSingleShot(True)
        self.queue_timer.timeout.connect(self._start_due_scheduled)
        self.setWindowTitle(self.i18n.t("app.title"))
        self.setWindowIcon(application_icon())
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAcceptDrops(True)
        self.resize(1420, 900)
        self.setMinimumSize(1080, 690)

        self.root = QFrame()
        self.root.setObjectName("glassRoot")
        self.setCentralWidget(self.root)
        outer = QVBoxLayout(self.root)
        outer.setContentsMargins(12, 9, 12, 12)
        outer.setSpacing(8)
        self._build_titlebar(outer)
        self._build_toolbar(outer)
        self._build_workspace(outer)
        self._build_inspector(outer)

        self.clipboard = QApplication.clipboard()
        self.last_clipboard_hash = self._clipboard_hash(self.clipboard.text())
        self.tray = OmniPullTray(
            self, self._paste_clipboard, self.pause_all, self._toggle_clipboard, self.i18n
        )
        self.clipboard.dataChanged.connect(self._clipboard_changed)
        self.retranslate_ui()
        self._schedule_next_wakeup()
        # Show changes made by the command line or the browser bridge.
        self.sync_timer = QTimer(self)
        self.sync_timer.setInterval(2000)
        self.sync_timer.timeout.connect(self._sync_external_changes)
        self.sync_timer.start()

    def _sync_external_changes(self) -> None:
        if self._signature(self.manager.list()) != self._table_signature:
            self.refresh()

    @staticmethod
    def _signature(downloads: list[dict]) -> list[tuple]:
        return [(item["id"], item["status"], item["filename"]) for item in downloads]

    def _wake_from_rpc(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _confirm_from_rpc(self, request: object) -> None:
        self._wake_from_rpc()
        if isinstance(request, dict):
            self.confirm_download(request)

    def _build_titlebar(self, parent_layout: QVBoxLayout) -> None:
        bar = QFrame()
        bar.setObjectName("titleBar")
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(5, 0, 2, 0)
        logo = QLabel()
        logo.setFixedSize(36, 36)
        logo.setPixmap(application_icon().pixmap(36, 36))
        layout.addWidget(logo)
        title = QLabel("OmniPull")
        title.setStyleSheet("font-size: 19px; font-weight: 800; color: #FFF7ED;")
        layout.addWidget(title)
        self.brand_subtitle = QLabel()
        self.brand_subtitle.setObjectName("mutedLabel")
        layout.addWidget(self.brand_subtitle)
        layout.addStretch(1)
        self.about_button = QToolButton()
        self.about_button.clicked.connect(self.show_about)
        layout.addWidget(self.about_button)
        self.minimize_button = QToolButton()
        self.minimize_button.setText("—")
        self.minimize_button.clicked.connect(self.showMinimized)
        self.maximize_button = QToolButton()
        self.maximize_button.setText("□")
        self.maximize_button.clicked.connect(
            lambda: self.showNormal() if self.isMaximized() else self.showMaximized()
        )
        self.close_button = QToolButton()
        self.close_button.setText("×")
        self.close_button.setObjectName("dangerButton")
        self.close_button.clicked.connect(self.close)
        for button in (self.minimize_button, self.maximize_button, self.close_button):
            button.setFixedSize(34, 30)
            layout.addWidget(button)
        parent_layout.addWidget(bar)

    def _add_command(
        self,
        layout: QHBoxLayout,
        key: str,
        icon_name: str,
        callback,
        *,
        checkable: bool = False,
    ) -> QToolButton:
        button = QToolButton()
        button.setObjectName("commandButton")
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        button.setIcon(QIcon(toolbar_icon(icon_name)))
        button.setText(self.i18n.t(f"toolbar.{key}"))
        button.setToolTip(self.i18n.t(f"toolbar.{key}"))
        button.setCheckable(checkable)
        button.clicked.connect(callback)
        self._command_buttons[key] = button
        layout.addWidget(button)
        return button

    def _build_toolbar(self, parent_layout: QVBoxLayout) -> None:
        toolbar = QFrame()
        toolbar.setObjectName("commandBar")
        layout = QHBoxLayout(toolbar)
        layout.setContentsMargins(6, 3, 6, 3)
        layout.setSpacing(2)
        self._add_command(layout, "add_url", "add", self.add_url)
        self._add_command(layout, "start_queue", "resume", self.start_all)
        self._add_command(layout, "resume", "resume", self.resume_selected)
        self._add_command(layout, "pause", "pause", self.pause_selected)
        self._add_command(layout, "pause_all", "pause-all", self.pause_all)
        self._add_command(layout, "delete", "delete", self.delete_selected)
        self._add_command(layout, "batch_grabber", "batch", self.batch_grabber)
        self._add_command(layout, "page_grabber", "search", self.page_grabber)
        self._add_command(layout, "youtube_search", "search", self.youtube_search)
        self._add_command(layout, "schedule", "schedule", self.schedule_download)
        self.clipboard_button = self._add_command(
            layout, "clipboard_watch", "clipboard", self._toggle_clipboard, checkable=True
        )
        self._add_command(layout, "settings", "settings", self.open_settings)
        self.language_button = self._add_command(
            layout, "language", "language", self.open_language_menu
        )
        self.language_menu = QMenu(self)
        layout.addStretch(1)
        parent_layout.addWidget(toolbar)

    def _build_workspace(self, parent_layout: QVBoxLayout) -> None:
        workspace = QSplitter(Qt.Orientation.Horizontal)
        workspace.setChildrenCollapsible(False)
        self.category_tree = QTreeWidget()
        self.category_tree.setHeaderHidden(True)
        self.category_tree.setMinimumWidth(205)
        self.category_tree.setMaximumWidth(270)
        self.category_tree.itemClicked.connect(self._select_filter)
        workspace.addWidget(self.category_tree)

        center = QWidget()
        center_layout = QVBoxLayout(center)
        center_layout.setContentsMargins(0, 0, 0, 0)
        self.table_stack = QStackedWidget()
        self.download_table = QTableWidget(0, len(TABLE_HEADER_KEYS))
        self.download_table.setHorizontalHeaderLabels(
            [self.i18n.t(f"table.{key}") for key in TABLE_HEADER_KEYS]
        )
        self.download_table.setAlternatingRowColors(True)
        self.download_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.download_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.download_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.download_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.download_table.customContextMenuRequested.connect(self._show_download_context_menu)
        self.download_table.itemDoubleClicked.connect(self._open_file_on_double_click)
        self.download_table.verticalHeader().hide()
        self.download_table.setShowGrid(False)
        self.download_table.itemSelectionChanged.connect(self._selection_changed)
        self.download_table.setSortingEnabled(False)
        widths = (245, 82, 165, 100, 105, 70, 115, 130)
        for column, width in enumerate(widths):
            self.download_table.setColumnWidth(column, width)
        header = self.download_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.download_table.verticalHeader().setDefaultSectionSize(46)
        self.table_stack.addWidget(self.download_table)
        self.empty_state = EmptyState(self.i18n)
        self.empty_state.paste_requested.connect(self._paste_clipboard)
        self.empty_state.extension_requested.connect(self.show_extension_menu)
        self.table_stack.addWidget(self.empty_state)
        center_layout.addWidget(self.table_stack)
        workspace.addWidget(center)
        workspace.setSizes([225, 1120])
        parent_layout.addWidget(workspace, 1)

    def _build_inspector(self, parent_layout: QVBoxLayout) -> None:
        dock = QFrame()
        dock.setObjectName("inspectorDock")
        outer = QVBoxLayout(dock)
        outer.setContentsMargins(12, 8, 12, 10)
        title_row = QHBoxLayout()
        self.inspector_heading = QLabel()
        self.inspector_heading.setObjectName("sectionTitle")
        title_row.addWidget(self.inspector_heading)
        self.selected_label = QLabel()
        self.selected_label.setObjectName("mutedLabel")
        title_row.addWidget(self.selected_label, 1)
        outer.addLayout(title_row)
        body = QHBoxLayout()

        speed_panel = QVBoxLayout()
        self.speed_heading = QLabel()
        self.speed_heading.setObjectName("mutedLabel")
        speed_panel.addWidget(self.speed_heading)
        self.speed_value = QLabel("—")
        self.speed_value.setStyleSheet("font-size: 21px; font-weight: 800; color: #FCA5A5;")
        speed_panel.addWidget(self.speed_value)
        self.sparkline = SpeedSparkline(i18n=self.i18n)
        speed_panel.addWidget(self.sparkline)
        body.addLayout(speed_panel, 2)

        threads_panel = QVBoxLayout()
        self.thread_heading = QLabel()
        self.thread_heading.setObjectName("mutedLabel")
        threads_panel.addWidget(self.thread_heading)
        self.threads_table = ConnectionThreadsTable(
            self._chunk_count, i18n=self.i18n
        )
        threads_panel.addWidget(self.threads_table)
        body.addLayout(threads_panel, 3)

        chunks_panel = QVBoxLayout()
        self.chunk_heading = QLabel()
        self.chunk_heading.setObjectName("mutedLabel")
        chunks_panel.addWidget(self.chunk_heading)
        self.chunk_grid = ChunkCommitGrid(self._chunk_count, i18n=self.i18n)
        chunks_panel.addWidget(self.chunk_grid)
        chunks_panel.addStretch(1)
        body.addLayout(chunks_panel, 2)
        outer.addLayout(body)
        dock.setMaximumHeight(230)
        parent_layout.addWidget(dock)

    def _tree_item(self, parent, label: str, filter_value: tuple[str, str]) -> QTreeWidgetItem:
        item = QTreeWidgetItem(parent, [label])
        item.setData(0, Qt.ItemDataRole.UserRole, filter_value)
        return item

    def _refresh_categories(self, downloads: list[dict]) -> None:
        active_filter = self._active_filter
        self.category_tree.clear()
        counts = {
            "all": len(downloads),
            "downloading": sum(item["status"] == "downloading" for item in downloads),
            "queued": sum(item["status"] in {"queued", "paused"} for item in downloads),
            "completed": sum(item["status"] == "completed" for item in downloads),
        }
        overview = QTreeWidgetItem(self.category_tree, [self.i18n.t("categories.downloads")])
        overview.setFlags(overview.flags() & ~Qt.ItemFlag.ItemIsSelectable)
        self._tree_item(
            overview, self.i18n.t("categories.all", count=counts["all"]), ("all", "")
        )
        self._tree_item(
            overview,
            self.i18n.t("categories.in_progress", count=counts["downloading"]),
            ("status", "downloading"),
        )
        self._tree_item(
            overview, self.i18n.t("categories.queued", count=counts["queued"]), ("status", "queued")
        )
        self._tree_item(
            overview,
            self.i18n.t("categories.completed", count=counts["completed"]),
            ("status", "completed"),
        )
        categories = QTreeWidgetItem(self.category_tree, [self.i18n.t("categories.group")])
        categories.setFlags(categories.flags() & ~Qt.ItemFlag.ItemIsSelectable)
        entries = (
            ("music", "category", "Music"),
            ("videos", "category", "Video"),
            ("software", "category", "Software"),
            ("compressed", "category", "Compressed"),
            ("documents", "category", "Documents"),
            ("torrents", "category", "Torrents"),
            ("images", "category", "Images"),
            ("galleries", "engine", "gallery-dl"),
        )
        for label_key, kind, value in entries:
            count = sum(self._matches(item, (kind, value)) for item in downloads)
            self._tree_item(
                categories,
                self.i18n.t(f"categories.{label_key}", count=count),
                (kind, value),
            )
        overview.setExpanded(True)
        categories.setExpanded(True)
        wanted = None
        for index in range(self.category_tree.topLevelItemCount()):
            root = self.category_tree.topLevelItem(index)
            for child_index in range(root.childCount()):
                item = root.child(child_index)
                if item.data(0, Qt.ItemDataRole.UserRole) == active_filter:
                    wanted = item
        if wanted is None:
            wanted = self.category_tree.topLevelItem(0).child(0)
            self._active_filter = ("all", "")
        self.category_tree.setCurrentItem(wanted)

    @staticmethod
    def _matches(item: dict, filter_value: tuple[str, str]) -> bool:
        kind, value = filter_value
        if kind == "all":
            return True
        if kind == "status":
            return item.get("status") == value or (value == "queued" and item.get("status") == "paused")
        if kind == "category":
            return item.get("category") == value
        if kind == "engine":
            return item.get("engine") == value
        if kind == "extension":
            return Path(item.get("filename") or item.get("title") or "").suffix.lower() == value
        return False

    def _select_filter(self, item: QTreeWidgetItem, _column: int) -> None:
        value = item.data(0, Qt.ItemDataRole.UserRole)
        if value:
            self._active_filter = tuple(value)
            self.refresh()

    def refresh(self) -> None:
        selected = self._selected_id()
        downloads = self.manager.list()
        self._table_signature = self._signature(downloads)
        self._refresh_categories(downloads)
        visible = [item for item in downloads if self._matches(item, self._active_filter)]
        self.download_table.setHorizontalHeaderLabels(
            [self.i18n.t(f"table.{key}") for key in TABLE_HEADER_KEYS]
        )
        self._row_for_id.clear()
        self.download_table.setRowCount(len(visible))
        for row, item in enumerate(visible):
            self._row_for_id[item["id"]] = row
            filename = item.get("filename") or item.get("title") or item["url"]
            name_cell = QTableWidgetItem(f"{filename}\n{item['engine']}")
            name_cell.setData(Qt.ItemDataRole.UserRole, item["id"])
            name_cell.setToolTip(item["url"])
            self.download_table.setItem(row, 0, name_cell)
            self.download_table.setItem(row, 1, QTableWidgetItem(format_bytes(item.get("total_bytes", 0))))

            status = item.get("status", "queued")
            if status == "downloading":
                progress = QProgressBar()
                progress.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                total = int(item.get("total_bytes", 0))
                received = int(item.get("bytes_received", 0))
                progress.setRange(0, 1000)
                progress.setValue(int(received * 1000 / total) if total else 0)
                progress.setFormat(
                    self.i18n.t("table.progress_percent", percent=received * 100 / total)
                    if total else self.i18n.t("table.receiving")
                )
                self.download_table.setCellWidget(row, 2, progress)
            else:
                self.download_table.removeCellWidget(row, 2)
                status_cell = QTableWidgetItem(self.i18n.t(f"states.{status}"))
                if item.get("error"):
                    status_cell.setToolTip(str(item["error"])[:1500])
                self.download_table.setItem(row, 2, status_cell)
            speed = float(item.get("speed_bytes", 0))
            self.download_table.setItem(row, 3, QTableWidgetItem(f"{format_bytes(int(speed))}/s" if speed else "—"))
            total = int(item.get("total_bytes", 0))
            received = int(item.get("bytes_received", 0))
            self.download_table.setItem(
                row, 4, QTableWidgetItem(format_eta((total - received) / speed) if speed else "—")
            )
            self.download_table.setItem(row, 5, QTableWidgetItem(str(item.get("segment_count") or "—")))
            self.download_table.setItem(
                row,
                6,
                QTableWidgetItem(
                    self.i18n.t("table.yes" if item.get("resume_supported") else "table.no")
                ),
            )
            date = datetime.fromtimestamp(item["created_at"]).strftime("%Y-%m-%d %H:%M")
            self.download_table.setItem(row, 7, QTableWidgetItem(date))

        self.table_stack.setCurrentWidget(self.empty_state if not visible else self.download_table)
        if not visible:
            self.selected_label.setText(self.i18n.t("inspector.none_selected"))
        # Rows move when items are added or removed; keep showing the same item.
        self._select_id(selected)
        self._selection_changed()

    def _select_row(self, row: int) -> None:
        # QTableWidget.selectRow() silently clears the selection in right-to-left
        # layouts when the columns do not fill the viewport.
        self.download_table.setCurrentCell(row, 0)

    def _select_id(self, identifier: str | None) -> None:
        row = self._row_for_id.get(identifier or "")
        if row is not None:
            self._select_row(row)

    def _selected_id(self) -> str | None:
        rows = self.download_table.selectionModel().selectedRows()
        if not rows:
            return None
        item = self.download_table.item(rows[0].row(), 0)
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def _selected_item(self) -> dict | None:
        identifier = self._selected_id()
        if not identifier:
            return None
        return next(
            (entry for entry in self.manager.list() if entry["id"] == identifier),
            None,
        )

    def _download_path(self, item: dict) -> Path | None:
        filename = str(item.get("filename") or "")
        destination = str(item.get("destination") or "")
        if (
            not filename
            or not destination
            or Path(filename).name != filename
            or "\\" in filename
        ):
            return None
        path = Path(destination) / filename
        if path.exists():
            return path
        if item.get("status") != "completed":
            return path
        try:
            matches = [
                candidate for candidate in Path(destination).iterdir()
                if candidate.exists()
                and candidate.stem.casefold() == path.stem.casefold()
            ]
        except OSError:
            return path
        same_suffix = [
            candidate for candidate in matches
            if candidate.suffix.casefold() == path.suffix.casefold()
        ]
        recovered = (
            same_suffix[0]
            if len(same_suffix) == 1
            else matches[0]
            if len(matches) == 1
            else None
        )
        if recovered:
            try:
                self.manager.update_completed_filename(
                    str(item["id"]), recovered.name
                )
                item["filename"] = recovered.name
            except (KeyError, ValueError):
                logging.getLogger(__name__).debug(
                    "Could not update recovered download filename", exc_info=True
                )
            return recovered
        return path

    def _show_download_context_menu(self, position: QPoint) -> None:
        index = self.download_table.indexAt(position)
        if not index.isValid():
            return
        self._select_row(index.row())
        item = self._selected_item()
        if not item:
            return
        status = str(item.get("status") or "")
        path = self._download_path(item)
        file_available = bool(path and path.exists())
        menu = QMenu(self)
        open_file = menu.addAction(self.i18n.t("context_menu.open_file"))
        open_file.setShortcut(QKeySequence("Return"))
        open_file.setEnabled(status == "completed" and file_available)
        open_file.triggered.connect(self.open_selected_file)
        open_folder = menu.addAction(self.i18n.t("context_menu.open_folder"))
        open_folder.setEnabled(bool(path and path.parent.is_dir()))
        open_folder.triggered.connect(self.open_selected_folder)
        menu.addSeparator()
        resume = menu.addAction(self.i18n.t("context_menu.resume"))
        resume.setEnabled(status in {"queued", "paused"})
        resume.triggered.connect(self.resume_selected)
        pause = menu.addAction(self.i18n.t("context_menu.pause"))
        pause.setEnabled(status in {"queued", "downloading"})
        pause.triggered.connect(self.pause_selected)
        retry = menu.addAction(self.i18n.t("context_menu.retry"))
        retry.setEnabled(status == "failed")
        retry.triggered.connect(self.retry_selected)
        redownload = menu.addAction(self.i18n.t("context_menu.redownload"))
        redownload.setEnabled(status == "completed")
        redownload.triggered.connect(self.redownload_selected)
        menu.addSeparator()
        copy_url = menu.addAction(self.i18n.t("context_menu.copy_url"))
        copy_url.triggered.connect(
            lambda: QApplication.clipboard().setText(str(item.get("url") or ""))
        )
        verify = menu.addAction(self.i18n.t("context_menu.verify_checksum"))
        verify.setEnabled(status == "completed" and file_available)
        verify.triggered.connect(self.verify_selected_checksum)
        menu.addSeparator()
        remove = menu.addAction(self.i18n.t("context_menu.remove"))
        remove.triggered.connect(self.delete_selected)
        delete_file = menu.addAction(self.i18n.t("context_menu.delete_file"))
        delete_file.setEnabled(status == "completed" and file_available)
        delete_file.triggered.connect(self.delete_selected_file)
        menu.exec(self.download_table.viewport().mapToGlobal(position))

    def open_selected_file(self) -> None:
        item = self._selected_item()
        path = self._download_path(item) if item else None
        if not item or item.get("status") != "completed":
            return
        if not path or not path.exists():
            self._offer_redownload(path)
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.resolve()))):
            QMessageBox.warning(
                self,
                self.i18n.t("dialogs.errors.open_file_title"),
                str(path),
            )

    def _open_file_on_double_click(
        self, item_or_index: QTableWidgetItem | QModelIndex, _column: int = 0
    ) -> None:
        if isinstance(item_or_index, QModelIndex):
            if not item_or_index.isValid():
                return
            row = item_or_index.row()
        elif isinstance(item_or_index, QTableWidgetItem):
            row = item_or_index.row()
        else:
            return
        if row < 0 or row >= self.download_table.rowCount():
            return
        row_item = self.download_table.item(row, 0)
        if not row_item:
            return
        identifier = row_item.data(Qt.ItemDataRole.UserRole)
        selected = next(
            (entry for entry in self.manager.list() if entry["id"] == identifier),
            None,
        )
        if selected and selected.get("status") == "completed":
            self._select_row(row)
            self.open_selected_file()

    def _offer_redownload(self, path: Path | None) -> None:
        question = QMessageBox(
            QMessageBox.Icon.Warning,
            self.i18n.t("dialogs.errors.open_file_title"),
            self.i18n.t("dialogs.errors.file_moved", path=str(path or "—")),
            QMessageBox.StandardButton.NoButton,
            self,
        )
        again = question.addButton(
            self.i18n.t("context_menu.redownload"), QMessageBox.ButtonRole.AcceptRole
        )
        question.addButton(self.i18n.t("common.close"), QMessageBox.ButtonRole.RejectRole)
        question.exec()
        if question.clickedButton() is again:
            self.redownload_selected()

    def redownload_selected(self) -> None:
        identifier = self._selected_id()
        if not identifier:
            return
        try:
            self.manager.redownload(identifier)
        except KeyError:
            return
        self.manager.request_start(identifier)
        self.refresh()
        self.start_queue()

    def open_selected_folder(self) -> None:
        item = self._selected_item()
        path = self._download_path(item) if item else None
        if not path or not path.parent.is_dir():
            QMessageBox.warning(
                self,
                self.i18n.t("dialogs.errors.folder_title"),
                self.i18n.t("dialogs.errors.file_missing"),
            )
            return
        if not path.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))
            return
        uri = QUrl.fromLocalFile(str(path.resolve())).toString()
        if sys.platform.startswith("linux") and self._show_file_in_manager(uri):
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent.resolve()))):
            QMessageBox.warning(
                self,
                self.i18n.t("dialogs.errors.folder_title"),
                str(path.parent),
            )

    @staticmethod
    def _show_file_in_manager(uri: str) -> bool:
        dbus_send = shutil.which("dbus-send")
        if dbus_send:
            try:
                result = subprocess.run(
                    [
                        dbus_send, "--session",
                        "--dest=org.freedesktop.FileManager1",
                        "--type=method_call", "--print-reply",
                        "/org/freedesktop/FileManager1",
                        "org.freedesktop.FileManager1.ShowItems",
                        f"array:string:{uri}", "string:",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if result.returncode == 0:
                    return True
            except (OSError, subprocess.SubprocessError):
                logging.getLogger(__name__).debug(
                    "Could not reveal download through FileManager1", exc_info=True
                )
        gdbus = shutil.which("gdbus")
        if gdbus:
            try:
                result = subprocess.run(
                    [
                        gdbus, "call", "--session",
                        "--dest", "org.freedesktop.FileManager1",
                        "--object-path", "/org/freedesktop/FileManager1",
                        "--method", "org.freedesktop.FileManager1.ShowItems",
                        f"[{json.dumps(uri)}]", "''",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                return result.returncode == 0
            except (OSError, subprocess.SubprocessError):
                logging.getLogger(__name__).debug(
                    "Could not reveal download through gdbus", exc_info=True
                )
        return False

    def verify_selected_checksum(self) -> None:
        item = self._selected_item()
        path = self._download_path(item) if item else None
        if not path or not path.is_file():
            QMessageBox.warning(
                self,
                self.i18n.t("dialogs.errors.checksum_title"),
                self.i18n.t("dialogs.errors.file_missing"),
            )
            return
        try:
            ChecksumDialog(str(path), self, self.i18n).exec()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(
                self,
                self.i18n.t("dialogs.errors.checksum_title"),
                str(exc),
            )

    def delete_selected_file(self) -> None:
        item = self._selected_item()
        path = self._download_path(item) if item else None
        if not item or not path or item.get("status") != "completed" or not path.is_file():
            QMessageBox.warning(
                self,
                self.i18n.t("dialogs.errors.delete_title"),
                self.i18n.t("dialogs.errors.file_missing"),
            )
            return
        confirmation = QMessageBox(
            QMessageBox.Icon.Warning,
            self.i18n.t("context_menu.delete_file"),
            self.i18n.t("dialogs.confirm.delete_file", filename=path.name),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            self,
        )
        confirmation.button(QMessageBox.StandardButton.Yes).setText(
            self.i18n.t("common.yes")
        )
        confirmation.button(QMessageBox.StandardButton.No).setText(
            self.i18n.t("common.no")
        )
        if confirmation.exec() != QMessageBox.StandardButton.Yes:
            return
        try:
            path.unlink()
            self.manager.remove(str(item["id"]))
            self.refresh()
        except (OSError, KeyError) as exc:
            QMessageBox.warning(
                self,
                self.i18n.t("dialogs.errors.delete_title"),
                str(exc),
            )

    def _selection_changed(self) -> None:
        item = self._selected_item()
        if not item:
            return
        self.selected_label.setText(
            f"{item.get('filename') or item['title']}  ·  {item['engine']}"
        )
        self.speed_value.setText(f"{format_bytes(int(item.get('speed_bytes', 0)))}/s")
        self.speed_value.setToolTip(self.i18n.t("inspector.current_rate"))
        if item["id"] != self._inspected_id:
            self._inspected_id = item["id"]
            self.sparkline.set_history(self._speed_history.get(item["id"], []))
        self._show_chunks(self._chunk_states(item))

    def _chunk_states(self, item: dict) -> list[dict]:
        try:
            states = json.loads(item.get("chunk_map") or "[]")
        except json.JSONDecodeError:
            states = []
        states = states or [{} for _ in range(self._chunk_count)]
        if item["status"] == "completed":
            # Items finished by older versions never stored their cells.
            size = int(item.get("total_bytes") or 0) // len(states)
            return [
                {"status": "completed", "received": size, "total": size, "verified": True}
                for _ in states
            ]
        if item["status"] != "downloading":
            idle = "failed" if item["status"] == "failed" else "paused"
            return [
                {**state, "speed": 0.0, "status": idle}
                if state.get("status") in {"downloading", "connecting"} else state
                for state in states
            ]
        return states

    def _show_chunks(self, states: list[dict]) -> None:
        self.chunk_grid.set_chunk_map(states)
        self.threads_table.setRowCount(len(states))
        for index, state in enumerate(states):
            self.threads_table.update_chunk(
                index,
                state.get("status", "pending"),
                int(state.get("received", 0)),
                int(state.get("total", 0)),
                float(state.get("speed", 0)),
            )

    def _update_progress(self, identifier: str, received: int, total: int, speed: float) -> None:
        if identifier not in self._started_ids:
            # The item was queued when the table was drawn; show it as active now.
            self._started_ids.add(identifier)
            selected = self._selected_item()
            self.refresh()
            if not selected or selected["status"] != "downloading":
                # Follow the running transfer unless another one is being watched.
                self._select_id(identifier)
        self._speed_history.setdefault(identifier, []).append(speed)
        if len(self._speed_history[identifier]) > 72:
            self._speed_history[identifier].pop(0)
        row = self._row_for_id.get(identifier)
        if row is not None:
            progress = self.download_table.cellWidget(row, 2)
            if isinstance(progress, QProgressBar):
                progress.setRange(0, 1000)
                progress.setValue(int(received * 1000 / total) if total else 0)
                progress.setFormat(
                    self.i18n.t("table.progress_percent", percent=received * 100 / total)
                    if total else self.i18n.t("table.receiving")
                )
            self.download_table.item(row, 1).setText(format_bytes(total))
            self.download_table.item(row, 3).setText(f"{format_bytes(int(speed))}/s")
            self.download_table.item(row, 4).setText(
                format_eta((total - received) / speed) if total and speed else "—"
            )
        if self._selected_id() == identifier:
            self.speed_value.setText(f"{format_bytes(int(speed))}/s")
            self.sparkline.push(speed)

    def _update_chunk(
        self,
        identifier: str,
        index: int,
        state: str,
        received: int,
        total: int,
        speed: float,
        verified: bool,
    ) -> None:
        if self._selected_id() == identifier:
            if index >= self.chunk_grid.chunk_count:
                item = self._selected_item()
                if item:
                    self._show_chunks(self._chunk_states(item))
            self.chunk_grid.update_chunk(
                index, state, received=received, total=total, speed=speed, verified=verified
            )
            self.threads_table.update_chunk(index, state, received, total, speed)

    def _selected_and_status(self, target: str) -> None:
        identifier = self._selected_id()
        if not identifier:
            return
        item = next((entry for entry in self.manager.list() if entry["id"] == identifier), None)
        if not item:
            return
        try:
            if target == "queued" and item["status"] == "failed":
                self.manager.retry(identifier)
            else:
                self.manager.set_status(identifier, target)
            self.refresh()
        except (KeyError, ValueError) as exc:
            QMessageBox.warning(self, self.i18n.t("dialogs.errors.queue_action_title"), str(exc))

    def resume_selected(self) -> None:
        identifier = self._selected_id()
        if not identifier:
            return
        self._selected_and_status("queued")
        self.manager.request_start(identifier)
        self.start_queue()

    def start_all(self) -> None:
        self.manager.request_start()
        self.start_queue()

    def retry_selected(self) -> None:
        item = self._selected_item()
        if not item or item.get("status") != "failed":
            return
        try:
            self.manager.retry(str(item["id"]))
            self.manager.request_start(str(item["id"]))
            self.refresh()
            self.start_queue()
        except KeyError as exc:
            QMessageBox.warning(
                self, self.i18n.t("dialogs.errors.queue_action_title"), str(exc)
            )

    def pause_selected(self) -> None:
        self._selected_and_status("paused")

    def pause_all(self) -> None:
        for item in self.manager.list():
            if item["status"] in {"queued", "downloading"}:
                try:
                    self.manager.set_status(item["id"], "paused")
                except KeyError:
                    continue
        self.refresh()

    def delete_selected(self) -> None:
        identifier = self._selected_id()
        if not identifier:
            return
        item = self._selected_item()
        if item and item["status"] == "downloading":
            # Stop the transfer first; the row goes away once the engine ended.
            self._removing_ids.add(identifier)
            self._selected_and_status("paused")
            if not self._worker_running():
                self._finish_removal(identifier)
            return
        self._finish_removal(identifier)

    def _finish_removal(self, identifier: str) -> None:
        self._removing_ids.discard(identifier)
        try:
            self.manager.remove(identifier)
        except KeyError as exc:
            QMessageBox.warning(
                self, self.i18n.t("dialogs.errors.delete_title"), str(exc.args[0])
            )
        self.refresh()

    def _worker_running(self) -> bool:
        return bool(self.worker and self.worker.isRunning())

    def start_queue(self) -> None:
        self._start_queue(scheduled_only=False)

    def _start_queue(self, *, scheduled_only: bool) -> None:
        if self.worker and self.worker.isRunning():
            return
        self.worker = QueueWorker(self.manager, scheduled_only=scheduled_only)
        self.worker.progress.connect(self._update_progress)
        self.worker.chunk.connect(self._update_chunk)
        self.worker.item_finished.connect(self._queue_item_finished)
        self.worker.finished_queue.connect(self._queue_finished)
        self.worker.failed.connect(
            lambda message: QMessageBox.warning(
                self, self.i18n.t("dialogs.errors.download_title"), message
            )
        )
        self.worker.finished.connect(self._queue_worker_stopped)
        self.worker.start()

    def _queue_item_finished(self, result: dict) -> None:
        self._started_ids.discard(result["id"])
        if result["id"] in self._removing_ids:
            self._finish_removal(result["id"])
            return
        if result["status"] == "completed" and not self.isActiveWindow():
            self.tray.notify(
                self.i18n.t("tray.clipboard_title"),
                self.i18n.t(
                    "tray.completed_notice", filename=result.get("filename") or result["title"]
                ),
            )
        self.refresh()

    def _queue_finished(self, results: list[dict]) -> None:
        self.refresh()
        failures = [item for item in results if item.get("status") == "failed"]
        if failures:
            QMessageBox.warning(
                self,
                self.i18n.t("dialogs.errors.download_title"),
                "\n\n".join(
                    f"{item.get('filename') or item['title']}\n{str(item.get('error'))[:600]}"
                    for item in failures[:5]
                ),
            )

    def _schedule_next_wakeup(self) -> None:
        self.queue_timer.stop()
        scheduled = [
            item["scheduled_at"]
            for item in self.manager.list(status="queued")
            if item.get("scheduled_at") is not None
        ]
        if not scheduled:
            return
        delay_ms = min(2_147_483_647, max(1, int((min(scheduled) - time.time()) * 1000)))
        self.queue_timer.start(delay_ms)

    def _start_due_scheduled(self) -> None:
        due = [
            item for item in self.manager.list(status="queued")
            if item.get("scheduled_at") is not None and item["scheduled_at"] <= time.time()
        ]
        if due:
            self._start_queue(scheduled_only=True)
        else:
            self._schedule_next_wakeup()

    def _queue_worker_stopped(self) -> None:
        if self.manager.has_requested():
            # Requested while the previous run was ending.
            self.start_queue()
        self._schedule_next_wakeup()

    def confirm_download(self, request: dict, scheduled_at: float | None = None) -> str | None:
        try:
            url = self.manager.check_url(str(request.get("url", "")))
            route = self.router.route(url, is_manifest=bool(request.get("is_manifest")))
        except ValueError as exc:
            QMessageBox.warning(self, self.i18n.t("dialogs.errors.invalid_url_title"), str(exc))
            return None
        is_manifest = bool(request.get("is_manifest")) or route.reason == "HLS or DASH manifest"
        request = {
            **request,
            "url": url,
            "engine": route.engine if is_manifest else request.get("engine") or route.engine,
            "is_manifest": is_manifest,
        }
        request.setdefault(
            "category",
            "Video" if is_manifest
            else "Torrents" if is_magnet(url)
            else PAGE_ENGINE_CATEGORIES.get(request["engine"])
            or category_for(filename_from_url(url), self.config.categories),
        )
        dialog = DownloadConfirmDialog(
            request,
            categories=list(self.config.categories),
            default_directory=self.config.download_directory,
            engine=route.engine,
            segments=self.config.max_segments,
            parent=self,
            i18n=self.i18n,
        )
        if not dialog.exec():
            self.manager.mark_url_seen(url, "dismissed")
            return None
        selection = dialog.selection()
        try:
            identifier = self.manager.enqueue(
                url,
                title=selection["filename"],
                filename=selection["filename"],
                filename_auto=selection["filename_auto"],
                category=selection["category"],
                destination=selection["destination"],
                engine=request["engine"],
                format_profile=selection["format_profile"],
                referer=str(request.get("referer", "")),
                user_agent=str(request.get("user_agent", "")),
                is_manifest=is_manifest,
                size_bytes=int(request.get("size_bytes") or 0),
                resume_supported=bool(request.get("resumable", False)),
                scheduled_at=scheduled_at,
            )
        except (ValueError, KeyError) as exc:
            QMessageBox.warning(self, self.i18n.t("dialogs.errors.queue_title"), str(exc))
            return None
        self.manager.mark_url_seen(url, "accepted")
        self.refresh()
        self._select_id(identifier)
        if selection["action"] == "now" and scheduled_at is None:
            self.manager.request_start(identifier)
            self.start_queue()
        self._schedule_next_wakeup()
        self.tray.notify(
            self.i18n.t("tray.clipboard_title"),
            self.i18n.t("tray.queued_notice", filename=selection["filename"]),
        )
        return selection["action"]

    def add_url(self) -> None:
        url, accepted = QInputDialog.getText(
            self, self.i18n.t("dialogs.add_url.title"), self.i18n.t("dialogs.add_url.prompt")
        )
        if accepted and url.strip():
            self.confirm_download({"url": url.strip()})

    def batch_grabber(self) -> None:
        from omnipull.gui.widgets import BatchGrabberDialog

        dialog = BatchGrabberDialog(self, self.i18n)
        if not dialog.exec():
            return
        rejected: list[tuple[str, str]] = []
        for identifier in self.manager.import_urls(dialog.urls(), rejected=rejected):
            self.manager.request_start(identifier)
        self.refresh()
        self.start_queue()
        if rejected:
            QMessageBox.warning(
                self,
                self.i18n.t("dialogs.errors.queue_title"),
                "\n\n".join(f"{url}\n{error}" for url, error in rejected[:8]),
            )

    def page_grabber(self) -> None:
        from omnipull.gui.page_grabber_dialog import PageGrabberDialog

        dialog = PageGrabberDialog(config=self.config, parent=self, i18n=self.i18n)
        if not dialog.exec():
            return
        queued: list[str] = []
        try:
            for asset, filename in dialog.selected_assets():
                if asset.is_manifest:
                    page_title = (
                        dialog.resolution.page_title
                        if dialog.resolution
                        else asset.title
                    )
                    filename = f"{safe_filename(Path(page_title).stem or page_title)}.mp4"
                identifier = self.manager.enqueue(
                    asset.url,
                    title=Path(filename).stem if asset.is_manifest else asset.title or filename,
                    filename=filename,
                    category=asset.category,
                    destination=str(Path(dialog.destination.text()).expanduser() / asset.category),
                    engine="auto" if asset.is_manifest else "builtin",
                    referer=asset.referer,
                    user_agent=asset.user_agent,
                    is_manifest=asset.is_manifest,
                    request_headers=asset.request_headers,
                )
                queued.append(identifier)
        except (ValueError, KeyError) as exc:
            QMessageBox.warning(
                self, self.i18n.t("dialogs.errors.queue_title"), str(exc)
            )
            if not queued:
                return
        self.refresh()
        if dialog.action == "now":
            for identifier in queued:
                self.manager.request_start(identifier)
            self.start_queue()
        self._schedule_next_wakeup()

    def youtube_search(self) -> None:
        query, accepted = QInputDialog.getText(
            self, self.i18n.t("dialogs.search.title"), self.i18n.t("dialogs.search.prompt")
        )
        if not accepted or not query.strip():
            return
        executable = engine_executable("yt-dlp")
        if not executable:
            QMessageBox.warning(
                self,
                self.i18n.t("dialogs.search.not_installed_title"),
                self.i18n.t("dialogs.search.not_installed"),
            )
            return
        if self._search_worker and self._search_worker.isRunning():
            return
        button = self._command_buttons["youtube_search"]
        button.setEnabled(False)
        worker = YouTubeSearchWorker(executable, query.strip(), self)
        self._search_worker = worker
        worker.found.connect(self._show_search_results)
        worker.failed.connect(
            lambda error: QMessageBox.warning(
                self, self.i18n.t("dialogs.search.failed_title"), error
            )
        )
        worker.finished.connect(lambda: button.setEnabled(True))
        worker.start()

    def _show_search_results(self, entries: list[dict]) -> None:
        try:
            if not entries:
                QMessageBox.information(
                    self,
                    self.i18n.t("dialogs.search.no_results_title"),
                    self.i18n.t("dialogs.search.no_results"),
                )
                return
            labels = [str(entry.get("title") or entry.get("id")) for entry in entries]
            selected, accepted = QInputDialog.getItem(
                self,
                self.i18n.t("dialogs.search.choose_title"),
                self.i18n.t("dialogs.search.choose_prompt"),
                labels,
                0,
                False,
            )
            if not accepted:
                return
            entry = entries[labels.index(selected)]
            url = entry.get("webpage_url") or entry.get("url") or f"https://www.youtube.com/watch?v={entry['id']}"
            self.confirm_download({"url": url, "title": selected, "engine": "yt-dlp"})
        except KeyError as exc:
            QMessageBox.warning(self, self.i18n.t("dialogs.search.failed_title"), str(exc))

    def schedule_download(self) -> None:
        selected_id = self._selected_id()
        dialog = QDialog(self)
        dialog.setWindowTitle(self.i18n.t("dialogs.schedule.title"))
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(self.i18n.t("dialogs.schedule.instruction")))
        when = QDateTimeEdit(QDateTime.currentDateTime().addSecs(3600))
        when.setCalendarPopup(True)
        when.setMinimumDateTime(QDateTime.currentDateTime())
        layout.addWidget(when)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Save)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(
            self.i18n.t("common.cancel")
        )
        buttons.button(QDialogButtonBox.StandardButton.Save).setText(
            self.i18n.t("common.save")
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if not dialog.exec():
            return
        timestamp = float(when.dateTime().toSecsSinceEpoch())
        if selected_id:
            try:
                self.manager.set_scheduled(selected_id, timestamp)
                self.refresh()
                self._schedule_next_wakeup()
            except (KeyError, ValueError) as exc:
                QMessageBox.warning(self, self.i18n.t("dialogs.errors.schedule_title"), str(exc))
            return
        url, accepted = QInputDialog.getText(
            self,
            self.i18n.t("dialogs.schedule.url_title"),
            self.i18n.t("dialogs.schedule.url_prompt"),
        )
        if accepted and url.strip():
            self.confirm_download({"url": url.strip()}, scheduled_at=timestamp)

    def open_settings(self) -> None:
        from omnipull.gui.widgets import SettingsDialog

        dialog = SettingsDialog(
            self.config.download_directory,
            self.config.max_segments,
            self._save_settings,
            self,
            i18n=self.i18n,
            register_browser=self.register_browser_extension,
            install_extension=self.show_extension_menu,
            config=self.config,
        )
        dialog.exec()

    def show_about(self) -> None:
        dialog = QMessageBox(self)
        dialog.setWindowTitle(self.i18n.t("app.about_title"))
        dialog.setWindowIcon(application_icon())
        dialog.setIconPixmap(application_icon().pixmap(68, 68))
        dialog.setText(f"<h2>{self.i18n.t('app.about_heading', version=__version__)}</h2>")
        dialog.setInformativeText(self.i18n.t("app.about_text"))
        dialog.setStandardButtons(QMessageBox.StandardButton.Ok)
        dialog.button(QMessageBox.StandardButton.Ok).setText(self.i18n.t("common.ok"))
        dialog.exec()

    def _save_settings(self, directory: str, segments: int) -> None:
        previous_directory = self.config.download_directory
        previous_segments = self.config.max_segments
        limit_changed = self.manager.http.limiter.limit != self.config.speed_limit_bytes
        self.config.download_directory = str(Path(directory).expanduser())
        self.config.max_segments = segments
        try:
            self.store.save(self.config)
        except (OSError, ValueError):
            self.config.download_directory = previous_directory
            self.config.max_segments = previous_segments
            raise
        self.manager.config = self.config
        self.manager.http.segments = segments
        if limit_changed:
            # Applies to running built-in transfers immediately.
            self.manager.http.limiter.limit = self.config.speed_limit_bytes
        self.refresh()

    def _toggle_clipboard(self, checked: bool) -> None:
        self._clipboard_enabled = checked
        if checked:
            self.last_clipboard_hash = self._clipboard_hash(self.clipboard.text())
        if hasattr(self, "clipboard_button") and self.clipboard_button.isCheckable():
            self.clipboard_button.setChecked(checked)
            self._update_clipboard_button()

    def _update_clipboard_button(self) -> None:
        key = "toolbar.clipboard_watch_on" if self._clipboard_enabled else "toolbar.clipboard_watch_off"
        self.clipboard_button.setText(self.i18n.t(key))
        self.clipboard_button.setToolTip(self.i18n.t(key))

    @staticmethod
    def _clipboard_hash(text: str) -> str:
        normalized = text.strip()
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest() if normalized else ""

    def _clipboard_changed(self) -> None:
        text = self.clipboard.text().strip()
        clipboard_hash = self._clipboard_hash(text)
        if clipboard_hash == self.last_clipboard_hash:
            return
        self.last_clipboard_hash = clipboard_hash
        if (
            self._clipboard_enabled
            and text.startswith(("http://", "https://", "magnet:"))
            and not self.manager.has_seen_url(text)
        ):
            self.confirm_download({"url": text})

    def _paste_clipboard(self) -> None:
        text = self.clipboard.text().strip()
        if text:
            self.confirm_download({"url": text})

    def show_extension_menu(self) -> None:
        menu = QMenu(self)
        firefox = menu.addAction(self.i18n.t("empty.extension_firefox"))
        firefox.triggered.connect(self.open_firefox_addon)
        chromium = menu.addAction(self.i18n.t("empty.extension_chromium"))
        chromium.triggered.connect(self.open_extension_folder)
        menu.exec(QCursor.pos())

    def open_firefox_addon(self) -> None:
        from omnipull.core.native_host import FIREFOX_ADDON_URL

        if not QDesktopServices.openUrl(QUrl(FIREFOX_ADDON_URL)):
            QMessageBox.warning(
                self, self.i18n.t("empty.browser_extension"), FIREFOX_ADDON_URL
            )

    def open_extension_folder(self) -> None:
        data_home = Path(
            os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")
        )
        candidates = (
            Path(__file__).resolve().parents[2] / "extensions",
            data_home / "omnipull" / "extensions",
        )
        extension_directory = next(
            (
                path for path in candidates
                if all((path / browser).is_dir() for browser in ("chromium", "firefox"))
            ),
            candidates[-1],
        )
        if not extension_directory.is_dir():
            QMessageBox.warning(
                self,
                self.i18n.t("dialogs.errors.folder_title"),
                self.i18n.t(
                    "dialogs.errors.folder_missing", path=str(extension_directory)
                ),
            )
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(extension_directory))):
            QMessageBox.warning(
                self, self.i18n.t("dialogs.errors.folder_title"), str(extension_directory)
            )

    def register_browser_extension(self) -> None:
        from omnipull.core.native_host import register_browser_hosts

        extension_id, accepted = QInputDialog.getText(
            self,
            self.i18n.t("dialogs.browser_register.title"),
            self.i18n.t("dialogs.browser_register.prompt"),
        )
        if not accepted:
            return
        try:
            paths = register_browser_hosts(extension_id)
        except (OSError, RuntimeError, ValueError) as exc:
            QMessageBox.warning(
                self,
                self.i18n.t("dialogs.browser_register.title"),
                self.i18n.t("dialogs.browser_register.error", error=exc),
            )
            return
        QMessageBox.information(
            self,
            self.i18n.t("dialogs.browser_register.title"),
            self.i18n.t("dialogs.browser_register.success", count=len(paths)),
        )

    def open_language_menu(self) -> None:
        self.i18n.reload()
        self.language_menu.clear()
        for language in self.i18n.available_languages():
            action = QAction(
                f"{language['name']}  ·  {language['code']}", self.language_menu
            )
            action.setCheckable(True)
            action.setChecked(language["code"] == self.i18n.language)
            action.triggered.connect(
                lambda _checked=False, code=language["code"]: self.change_language(code)
            )
            self.language_menu.addAction(action)
        self.language_menu.exec(
            self.language_button.mapToGlobal(QPoint(0, self.language_button.height()))
        )

    def change_language(self, code: str) -> None:
        previous = self.i18n.language
        self.i18n.set_language(code)
        self.config.language = self.i18n.language
        try:
            self.store.save(self.config)
        except (OSError, ValueError) as exc:
            self.i18n.set_language(previous)
            self.config.language = previous
            QMessageBox.warning(
                self,
                self.i18n.t("dialogs.errors.language_title"),
                self.i18n.t("dialogs.errors.language_save", error=str(exc)),
            )
            return
        self.retranslate_ui()

    def retranslate_ui(self) -> None:
        direction = (
            Qt.LayoutDirection.RightToLeft
            if self.i18n.get_direction() == "rtl"
            else Qt.LayoutDirection.LeftToRight
        )
        application = QApplication.instance()
        if application:
            application.setLayoutDirection(direction)
        self.setLayoutDirection(direction)
        self.setWindowTitle(self.i18n.t("app.title"))
        self.brand_subtitle.setText(self.i18n.t("app.subtitle"))
        self.about_button.setText(self.i18n.t("toolbar.about"))
        self.minimize_button.setToolTip(self.i18n.t("toolbar.minimize"))
        self.maximize_button.setToolTip(self.i18n.t("toolbar.toggle_maximize"))
        self.close_button.setToolTip(self.i18n.t("toolbar.close"))
        for key, button in self._command_buttons.items():
            button.setText(self.i18n.t(f"toolbar.{key}"))
            button.setToolTip(self.i18n.t(f"toolbar.{key}"))
        self._update_clipboard_button()
        language_name = next(
            (
                item["name"]
                for item in self.i18n.available_languages()
                if item["code"] == self.i18n.language
            ),
            self.i18n.language,
        )
        self.language_button.setToolTip(
            f"{self.i18n.t('toolbar.language')}: {language_name}"
        )
        self.inspector_heading.setText(self.i18n.t("inspector.title"))
        if not self._selected_id():
            self.selected_label.setText(self.i18n.t("inspector.select_download"))
        self.speed_heading.setText(self.i18n.t("inspector.speed"))
        self.thread_heading.setText(self.i18n.t("inspector.threads"))
        self.chunk_heading.setText(self.i18n.t("inspector.chunks"))
        self.speed_value.setToolTip(self.i18n.t("inspector.current_rate"))
        self.threads_table.retranslate_ui()
        self.empty_state.retranslate_ui()
        self.tray.retranslate_ui()
        self.refresh()

    def keyPressEvent(self, event) -> None:
        if (
            self.download_table.hasFocus()
            and event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}
        ):
            item = self._selected_item()
            if item and item.get("status") == "completed":
                self.open_selected_file()
                event.accept()
                return
        if self.download_table.hasFocus() and event.key() == Qt.Key.Key_Delete:
            self.delete_selected()
            event.accept()
            return
        super().keyPressEvent(event)

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        for item in event.mimeData().urls():
            if item.scheme() in {"http", "https"}:
                self.confirm_download({"url": item.toString()})
        event.acceptProposedAction()

    def _confirm_quit(self) -> bool:
        question = QMessageBox(
            QMessageBox.Icon.Question,
            self.i18n.t("dialogs.close.title"),
            self.i18n.t("dialogs.close.message"),
            QMessageBox.StandardButton.NoButton,
            self,
        )
        leave = question.addButton(
            self.i18n.t("dialogs.close.quit"), QMessageBox.ButtonRole.DestructiveRole
        )
        stay = question.addButton(
            self.i18n.t("dialogs.close.stay"), QMessageBox.ButtonRole.RejectRole
        )
        question.setDefaultButton(stay)
        question.exec()
        return question.clickedButton() is leave

    def closeEvent(self, event) -> None:
        if self._worker_running():
            if not self._confirm_quit():
                event.ignore()
                return
            # Pause so partial data is saved and can be resumed next time.
            self.pause_all()
            self.worker.wait(15000)
        if self._search_worker and self._search_worker.isRunning():
            self._search_worker.wait(31000)
        self.sync_timer.stop()
        if self.rpc_server is not None:
            self.rpc_server.shutdown()
            self.rpc_server.server_close()
            self.rpc_server = None
        super().closeEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and event.position().y() < 52:
            self._drag_origin = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_origin is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_origin)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._drag_origin = None
        super().mouseReleaseEvent(event)


def _arguments(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--confirm-payload")
    parser.add_argument("--confirm-url")
    parser.add_argument("--confirm-title", default="")
    parser.add_argument("--confirm-referer", default="")
    parser.add_argument("--confirm-size", type=int, default=0)
    parser.add_argument("--confirm-resumable", action="store_true")
    parser.add_argument("--confirm-result")
    # Desktop handlers pass a clicked magnet link as a plain argument.
    parser.add_argument("link", nargs="?")
    return parser.parse_known_args(argv)


def _decode_confirmation_payload(value: str) -> dict:
    if len(value) > 90000:
        raise ValueError("Confirmation payload is too large")
    try:
        decoded = base64.b64decode(value, validate=True)
        payload = json.loads(decoded)
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError("Confirmation payload must be valid base64-encoded JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("Confirmation payload must be a JSON object")
    allowed = {
        "url", "title", "referer", "page_url", "user_agent", "size_bytes",
        "resumable", "is_manifest", "detected_formats",
    }
    if set(payload) - allowed:
        raise ValueError("Confirmation payload contains unsupported fields")
    return payload


def _wake_existing_instance(config, confirmation: dict | None = None) -> bool:
    endpoint = "/api/confirm" if confirmation is not None else "/api/wake"
    payload = confirmation if confirmation is not None else {}
    connection = http.client.HTTPConnection(
        config.rpc_host, config.rpc_port, timeout=5
    )
    try:
        connection.request(
            "POST",
            endpoint,
            body=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {config.rpc_token}",
                "Content-Type": "application/json",
            },
        )
        response = connection.getresponse()
        response.read()
        if response.status == 200:
            return True
        if response.status == 503:
            # `omnipull --serve` owns the port but has no window.
            return False
        server_header = str(response.getheader("Server", "") or "")
        if server_header.startswith("OmniPullRPC/"):
            logging.warning(
                "An older OmniPull instance is running; close it and relaunch to "
                "enable window wake-up and browser confirmations."
            )
            return True
        return False
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def main() -> int:
    arguments, qt_arguments = _arguments(sys.argv[1:])
    request = (
        _decode_confirmation_payload(arguments.confirm_payload)
        if arguments.confirm_payload
        else None
    )
    if request is None and arguments.confirm_url:
        request = {
            "url": arguments.confirm_url,
            "title": arguments.confirm_title,
            "referer": arguments.confirm_referer,
            "size_bytes": arguments.confirm_size,
            "resumable": arguments.confirm_resumable,
        }
    if request is None and arguments.link and is_magnet(arguments.link):
        request = {"url": arguments.link}
    config = ConfigStore().load()
    if _wake_existing_instance(config, request):
        return 0

    application = QApplication([sys.argv[0], *qt_arguments])
    application.setApplicationName("OmniPull")
    application.setDesktopFileName("omnipull")
    from omnipull.gui.page_grabber_dialog import stop_active_page_scans

    application.aboutToQuit.connect(stop_active_page_scans)
    application.aboutToQuit.connect(stop_active_proxy_tests)
    i18n = I18nManager(config.language)
    application.setLayoutDirection(
        Qt.LayoutDirection.RightToLeft
        if i18n.get_direction() == "rtl"
        else Qt.LayoutDirection.LeftToRight
    )
    icon = application_icon()
    application.setWindowIcon(icon)
    application.setStyleSheet(APP_STYLESHEET)
    window = OmniPullWindow(
        config=config,
        i18n=i18n,
    )
    window.setWindowIcon(icon)
    if request:
        action = window.confirm_download(request)
        if arguments.confirm_result:
            result_path = Path(arguments.confirm_result)
            temporary_path = result_path.with_suffix(".tmp")
            temporary_path.write_text(
                json.dumps({"accepted": action is not None, "action": action or "cancel"}),
                encoding="utf-8",
            )
            temporary_path.replace(result_path)
        if action is None:
            window.close()
            return 0
    window.show()
    return application.exec()


if __name__ == "__main__":
    raise SystemExit(main())
