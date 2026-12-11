"""Page asset discovery and queueing dialog."""

from __future__ import annotations

import asyncio
import threading
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit,
    QHeaderView, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from omnipull.core.config import AppConfig, validate_download_url
from omnipull.core.i18n import I18nManager
from omnipull.core.page_resolver import (
    FILE_TYPE_FILTERS, PageResolution, PageResolver, ResolvedAsset,
)
from omnipull.core.engines import safe_filename

_ACTIVE_PAGE_SCANS: set["PageScanWorker"] = set()
_SCAN_SET_LOCK = threading.Lock()


def stop_active_page_scans() -> None:
    with _SCAN_SET_LOCK:
        workers = tuple(_ACTIVE_PAGE_SCANS)
    for worker in workers:
        worker.wait()


class PageScanWorker(QThread):
    resolved = Signal(object)
    progress = Signal(str)
    failed = Signal(str)

    def __init__(
        self, url: str, file_type: str, proxy: str | None
    ) -> None:
        super().__init__()
        self.url = url
        self.file_type = file_type
        self.proxy = proxy

    def run(self) -> None:
        try:
            resolution = asyncio.run(
                PageResolver(self.proxy).scan(
                    self.url, file_type=self.file_type, progress=self.progress.emit
                )
            )
            self.resolved.emit(resolution)
        except (OSError, RuntimeError, ValueError) as exc:
            self.failed.emit(str(exc))
        finally:
            with _SCAN_SET_LOCK:
                _ACTIVE_PAGE_SCANS.discard(self)


class PageGrabberDialog(QDialog):
    """Scan a page for downloadable assets without bypassing site access controls."""

    def __init__(
        self,
        *,
        config: AppConfig,
        parent: QWidget | None = None,
        i18n: I18nManager | None = None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self.i18n = i18n or I18nManager(config.language)
        self.resolution: PageResolution | None = None
        self.action = "cancel"
        self._worker: PageScanWorker | None = None
        self._assets: list[ResolvedAsset] = []
        self.setMinimumSize(900, 600)
        self.setWindowTitle(self.i18n.t("page_grabber.title"))

        root = QVBoxLayout(self)
        source_row = QHBoxLayout()
        self.url = QLineEdit()
        self.url.setPlaceholderText(self.i18n.t("page_grabber.url_placeholder"))
        self.scan_button = QPushButton(self.i18n.t("page_grabber.scan"))
        self.scan_button.clicked.connect(self.scan)
        source_row.addWidget(self.url, 1)
        source_row.addWidget(self.scan_button)
        root.addLayout(source_row)

        filter_row = QHBoxLayout()
        self.type_filter = QComboBox()
        for filter_name in FILE_TYPE_FILTERS:
            self.type_filter.addItem(
                self.i18n.t(f"page_grabber.filter_{_filter_key(filter_name)}"),
                filter_name,
            )
        self.type_filter.currentIndexChanged.connect(self._apply_filter)
        self.select_all = QCheckBox(self.i18n.t("page_grabber.select_all"))
        self.select_all.setChecked(True)
        self.select_all.toggled.connect(self._toggle_all)
        filter_row.addWidget(QLabel(self.i18n.t("page_grabber.file_type")))
        filter_row.addWidget(self.type_filter)
        filter_row.addWidget(self.select_all)
        filter_row.addStretch(1)
        root.addLayout(filter_row)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels([
            self.i18n.t("page_grabber.column_name"),
            self.i18n.t("page_grabber.column_type"),
            self.i18n.t("page_grabber.column_size"),
            self.i18n.t("page_grabber.column_url"),
            self.i18n.t("page_grabber.column_select"),
        ])
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(
            QTableWidget.EditTrigger.DoubleClicked
            | QTableWidget.EditTrigger.EditKeyPressed
        )
        self.table.setColumnWidth(0, 220)
        self.table.setColumnWidth(1, 110)
        self.table.setColumnWidth(2, 95)
        self.table.setColumnWidth(4, 70)
        self.table.horizontalHeader().setSectionResizeMode(
            3, QHeaderView.ResizeMode.Stretch
        )
        root.addWidget(self.table, 1)

        self.status = QLabel()
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        destination_row = QHBoxLayout()
        self.destination = QLineEdit(config.download_directory)
        self.browse_button = QPushButton(self.i18n.t("page_grabber.browse"))
        self.browse_button.clicked.connect(self._browse)
        destination_row.addWidget(QLabel(self.i18n.t("page_grabber.destination")))
        destination_row.addWidget(self.destination, 1)
        destination_row.addWidget(self.browse_button)
        root.addLayout(destination_row)

        actions = QHBoxLayout()
        actions.addStretch(1)
        self.cancel_button = QPushButton(self.i18n.t("common.cancel"))
        self.queue_button = QPushButton(self.i18n.t("page_grabber.queue_selected"))
        self.download_button = QPushButton(self.i18n.t("page_grabber.download_selected"))
        self.download_button.setObjectName("primaryButton")
        self.cancel_button.clicked.connect(self.reject)
        self.queue_button.clicked.connect(lambda: self._finish("later"))
        self.download_button.clicked.connect(lambda: self._finish("now"))
        actions.addWidget(self.cancel_button)
        actions.addWidget(self.queue_button)
        actions.addWidget(self.download_button)
        root.addLayout(actions)
        self._set_action_enabled(False)

    def scan(self) -> None:
        try:
            url = validate_download_url(self.url.text())
        except ValueError as exc:
            QMessageBox.warning(
                self, self.i18n.t("page_grabber.title"), str(exc)
            )
            return
        if self._worker and self._worker.isRunning():
            return
        self.table.setRowCount(0)
        self._assets.clear()
        self.resolution = None
        self._set_action_enabled(False)
        self.status.setText(self.i18n.t("page_grabber.scanning"))
        self.scan_button.setEnabled(False)
        worker = PageScanWorker(
            url, "All", self.config.get_proxy_url()
        )
        self._worker = worker
        with _SCAN_SET_LOCK:
            _ACTIVE_PAGE_SCANS.add(worker)
        worker.progress.connect(self.status.setText)
        worker.resolved.connect(self._show_results)
        worker.failed.connect(self._scan_failed)
        worker.finished.connect(lambda: self.scan_button.setEnabled(True))
        worker.start()

    def _show_results(self, result: PageResolution) -> None:
        self.resolution = result
        self._assets = [
            replace(
                asset,
                title=result.page_title,
                filename=f"{safe_filename(Path(result.page_title).stem)}.mp4",
            )
            if asset.is_manifest and result.page_title
            else asset
            for asset in result.assets
        ]
        self._apply_filter()
        suffix = f" {result.warning}" if result.warning else ""
        self.status.setText(
            self.i18n.t("page_grabber.results", count=len(self._assets)) + suffix
        )
        self._set_action_enabled(bool(self._assets))

    def _scan_failed(self, error: str) -> None:
        self.status.setText(error)
        QMessageBox.warning(self, self.i18n.t("page_grabber.title"), error)

    def _populate_table(self) -> None:
        self.table.setRowCount(len(self._assets))
        for row, asset in enumerate(self._assets):
            name = QTableWidgetItem(asset.filename)
            name.setData(Qt.ItemDataRole.UserRole, row)
            name.setToolTip(asset.url)
            self.table.setItem(row, 0, name)
            category_item = QTableWidgetItem(
                self.i18n.t(f"category.{_category_key(asset.category)}")
            )
            category_item.setFlags(category_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.table.setItem(row, 1, category_item)
            size_item = QTableWidgetItem(_format_size(asset.size_bytes, self.i18n))
            size_item.setFlags(size_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.table.setItem(row, 2, size_item)
            url_item = QTableWidgetItem(asset.url)
            url_item.setFlags(url_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            url_item.setToolTip(asset.url)
            self.table.setItem(row, 3, url_item)
            check = QTableWidgetItem()
            check.setFlags(
                Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable
                | Qt.ItemFlag.ItemIsSelectable
            )
            check.setCheckState(Qt.CheckState.Checked)
            self.table.setItem(row, 4, check)
        self._toggle_all(self.select_all.isChecked())

    def _apply_filter(self) -> None:
        if self.resolution is None:
            return
        selected = str(self.type_filter.currentData())
        categories = FILE_TYPE_FILTERS.get(selected, set())
        had_rows = self.table.rowCount() > 0
        checked: list[ResolvedAsset] = []
        for row in range(self.table.rowCount()):
            check = self.table.item(row, 4)
            if check and check.checkState() == Qt.CheckState.Checked:
                checked.append(self._assets[row])
        self._assets = [
            asset for asset in self.resolution.assets
            if not categories or asset.category in categories
        ]
        self._populate_table()
        if had_rows:
            prior_urls = {asset.url for asset in checked}
            for row, asset in enumerate(self._assets):
                check = self.table.item(row, 4)
                if check:
                    check.setCheckState(
                        Qt.CheckState.Checked
                        if asset.url in prior_urls
                        else Qt.CheckState.Unchecked
                    )
        self._set_action_enabled(bool(self._assets))

    def _toggle_all(self, checked: bool) -> None:
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 4)
            if item:
                item.setCheckState(
                    Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
                )

    def _browse(self) -> None:
        directory = QFileDialog.getExistingDirectory(
            self, self.i18n.t("page_grabber.destination"), self.destination.text()
        )
        if directory:
            self.destination.setText(directory)

    def _set_action_enabled(self, enabled: bool) -> None:
        self.queue_button.setEnabled(enabled)
        self.download_button.setEnabled(enabled)

    def _finish(self, action: str) -> None:
        selected: list[int] = []
        for row in range(self.table.rowCount()):
            check = self.table.item(row, 4)
            if check and check.checkState() == Qt.CheckState.Checked:
                selected.append(row)
        if not selected:
            self.status.setText(self.i18n.t("page_grabber.select_at_least_one"))
            return
        self.action = action
        self.accept()

    def selected_assets(self) -> list[tuple[ResolvedAsset, str]]:
        selected: list[tuple[ResolvedAsset, str]] = []
        for row in range(self.table.rowCount()):
            check = self.table.item(row, 4)
            name = self.table.item(row, 0)
            if (
                not check
                or not name
                or check.checkState() != Qt.CheckState.Checked
            ):
                continue
            asset = self._assets[row]
            filename = safe_filename(name.text())
            selected.append((asset, filename))
        return selected


def _filter_key(name: str) -> str:
    return {
        "All": "all",
        "Video": "video",
        "Audio": "audio",
        "Images": "images",
        "Documents": "documents",
        "Software and archives": "software",
    }[name]


def _category_key(name: str) -> str:
    return {
        "Video": "video",
        "Music": "music",
        "Software": "software",
        "Compressed": "compressed",
        "Documents": "documents",
        "Torrents": "torrents",
        "Images": "images",
    }.get(name, "documents")


def _format_size(size: int, i18n: I18nManager) -> str:
    if not size:
        return i18n.t("common.unknown_size")
    amount = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if amount < 1024 or unit == "TB":
            return f"{amount:.1f} {unit}"
        amount /= 1024
    return i18n.t("common.unknown_size")
