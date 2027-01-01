"""Reusable OmniPull desktop widgets."""

from __future__ import annotations

import threading
import urllib.error
from collections import deque
from dataclasses import fields, replace
from typing import Callable
from urllib.parse import unquote, urlsplit

from PySide6.QtCore import QByteArray, QObject, QThread, Qt, Signal
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QFrame,
    QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QProgressBar,
    QPushButton, QSpinBox, QTabWidget, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from omnipull.core.config import AppConfig, ConfigStore
from omnipull.core.engines import build_url_opener
from omnipull.core.i18n import I18nManager

_ACTIVE_PROXY_TESTS: set["ProxyTestWorker"] = set()
_PROXY_TESTS_LOCK = threading.Lock()


def stop_active_proxy_tests() -> None:
    with _PROXY_TESTS_LOCK:
        workers = tuple(_ACTIVE_PROXY_TESTS)
    for worker in workers:
        worker.wait()
from omnipull.core.postprocess import checksum

VECTOR_PATHS = {
    "add": '<path d="M12 5v14M5 12h14"/>',
    "resume": '<path d="m8 5 11 7-11 7z"/>',
    "pause": '<path d="M7 5h4v14H7zM15 5h4v14h-4z"/>',
    "pause-all": '<path d="M5 6h5v12H5zM14 6h5v12h-5z"/>',
    "delete": '<path d="M4 7h16M9 7V4h6v3m3 0-1 13H7L6 7m4 4v5m4-5v5"/>',
    "batch": '<rect x="4" y="5" width="16" height="15" rx="2"/><path d="M8 3h8M8 10h8m-8 4h8"/>',
    "search": '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 4 4"/>',
    "schedule": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "clipboard": '<rect x="6" y="5" width="12" height="16" rx="2"/><path d="M9 5V3h6v2M9 10h6m-6 4h6"/>',
    "settings": '<circle cx="12" cy="12" r="3"/><path d="m19.4 15 .1.1 1.4 1.1-1.4 2.4-1.7-.7a8 8 0 0 1-1.8 1l-.3 1.8h-2.8l-.3-1.8a8 8 0 0 1-1.8-1l-1.7.7-1.4-2.4 1.4-1.1a8 8 0 0 1 0-2l-1.4-1.1 1.4-2.4 1.7.7a8 8 0 0 1 1.8-1l.3-1.8h2.8l.3 1.8a8 8 0 0 1 1.8 1l1.7-.7 1.4 2.4-1.4 1.1a8 8 0 0 1 0 2Z"/>',
    "language": '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a15 15 0 0 1 0 18M12 3a15 15 0 0 0 0 18"/>',
}


def toolbar_icon(name: str, *, size: int = 22, color: str = "#FCA5A5") -> QPixmap:
    path = VECTOR_PATHS.get(name)
    if path is None:
        raise ValueError(f"Unknown toolbar icon: {name}")
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="0 0 24 24">'
        f'<g fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" '
        f'stroke-linejoin="round">{path}</g></svg>'
    )
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    QSvgRenderer(QByteArray(svg.encode("utf-8"))).render(painter)
    painter.end()
    return pixmap


class SpeedSparkline(QWidget):
    def __init__(self, parent: QWidget | None = None, i18n: I18nManager | None = None) -> None:
        super().__init__(parent)
        self.i18n = i18n or I18nManager()
        self.samples: deque[float] = deque(maxlen=72)
        self.setMinimumSize(190, 62)

    def set_history(self, values: list[float]) -> None:
        self.samples.clear()
        self.samples.extend(values)
        self.update()

    def push(self, bytes_per_second: float) -> None:
        self.samples.append(max(0.0, bytes_per_second))
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor(12, 10, 9, 70))
        if len(self.samples) < 2:
            painter.setPen(QColor("#A8A29E"))
            painter.drawText(
                self.rect(), Qt.AlignmentFlag.AlignCenter, self.i18n.t("inspector.waiting")
            )
            return
        bounds = self.rect().adjusted(7, 7, -7, -7)
        maximum = max(max(self.samples), 1.0)
        path = QPainterPath()
        for index, speed in enumerate(self.samples):
            x = bounds.left() + index * bounds.width() / (len(self.samples) - 1)
            y = bounds.bottom() - speed * bounds.height() / maximum
            point = (x, y)
            if index == 0:
                path.moveTo(*point)
            else:
                path.lineTo(*point)
        gradient = QLinearGradient(bounds.topLeft(), bounds.topRight())
        gradient.setColorAt(0, QColor("#DC2626"))
        gradient.setColorAt(1, QColor("#F97316"))
        painter.setPen(QPen(gradient, 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawPath(path)


class ConnectionThreadsTable(QTableWidget):
    HEADER_KEYS = ("threads", "state", "transferred", "rate")

    def __init__(
        self,
        chunks: int = 16,
        parent: QWidget | None = None,
        i18n: I18nManager | None = None,
    ) -> None:
        super().__init__(chunks, len(self.HEADER_KEYS), parent)
        self.i18n = i18n or I18nManager()
        self.verticalHeader().hide()
        self.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.setMaximumHeight(148)
        self.setMinimumWidth(280)
        self.horizontalHeader().setStretchLastSection(True)
        self.retranslate_ui()
        for index in range(chunks):
            self.update_chunk(index, "pending")

    def retranslate_ui(self) -> None:
        self.setHorizontalHeaderLabels(
            [self.i18n.t(f"widgets.{key}") for key in self.HEADER_KEYS]
        )
        for index in range(self.rowCount()):
            state_item = self.item(index, 1)
            if state_item:
                status_key = state_item.data(Qt.ItemDataRole.UserRole)
                state_item.setText(self.i18n.t(f"states.{status_key}"))

    def update_chunk(
        self, index: int, state: str, received: int = 0, total: int = 0, speed: float = 0.0
    ) -> None:
        if not 0 <= index < self.rowCount():
            return
        values = (
            f"{index + 1:02d}",
            self.i18n.t(f"states.{state}"),
            f"{received / (1024 * 1024):.1f} / {total / (1024 * 1024):.1f} MiB",
            f"{speed / (1024 * 1024):.1f} MiB/s",
        )
        for column, value in enumerate(values):
            item = self.item(index, column)
            if item is None:
                item = QTableWidgetItem()
                self.setItem(index, column, item)
            item.setText(value)
            if column == 1:
                item.setData(Qt.ItemDataRole.UserRole, state)
                color = {
                    "completed": "#FCA5A5",
                    "downloading": "#F97316",
                    "connecting": "#991B1B",
                    "failed": "#EF4444",
                    "paused": "#A8A29E",
                }.get(state, "#78716C")
                item.setForeground(QColor(color))


class EngineStatusBadge(QLabel):
    def __init__(
        self,
        engine: str,
        available: bool,
        parent: QWidget | None = None,
        i18n: I18nManager | None = None,
    ) -> None:
        super().__init__(engine, parent)
        self.i18n = i18n or I18nManager()
        self.available = available
        self.setObjectName("engineBadge")
        self.setToolTip(
            self.i18n.t(
                "widgets.engine_available",
                engine=engine,
                availability=self.i18n.t(
                    "states.available" if available else "states.not_installed"
                ),
            )
        )
        self.setStyleSheet(
            "QLabel { color: #34D399; background: rgba(52,211,153,24); }"
            if available
            else "QLabel { color: #A8A29E; background: rgba(255,255,255,12); }"
        )

    def retranslate_ui(self) -> None:
        self.setToolTip(
            self.i18n.t(
                "widgets.engine_available",
                engine=self.text(),
                availability=self.i18n.t(
                    "states.available" if self.available else "states.not_installed"
                ),
            )
        )


class DownloadCard(QFrame):
    def __init__(
        self, item: dict, parent: QWidget | None = None, i18n: I18nManager | None = None
    ) -> None:
        super().__init__(parent)
        self.i18n = i18n or I18nManager()
        self.download_id = item.get("id", "")
        self.setObjectName("downloadCard")
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        title = QLabel(item.get("title") or item.get("url") or self.i18n.t("widgets.download_card_default"))
        title.setObjectName("downloadTitle")
        state = QLabel(self.i18n.t(f"states.{item.get('status', 'queued')}"))
        state.setObjectName("downloadState")
        top.addWidget(title, 1)
        top.addWidget(state)
        layout.addLayout(top)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setValue(1000 if item.get("status") == "completed" else 0)
        self.progress.setFormat(item.get("error") or self.i18n.t(f"states.{item.get('status', 'queued')}"))
        layout.addWidget(self.progress)
        url = QLabel(item.get("url", ""))
        url.setObjectName("downloadUrl")
        url.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(url)

    def update_progress(self, received: int, total: int, speed: float) -> None:
        if total > 0:
            self.progress.setValue(min(1000, int(received * 1000 / total)))
            percentage = received * 100 / total
            self.progress.setFormat(f"{percentage:.1f}%  •  {speed / 1024:.1f} KiB/s")
        else:
            self.progress.setFormat(f"{received / 1024:.1f} KiB  •  {speed / 1024:.1f} KiB/s")


class BatchGrabberDialog(QDialog):
    def __init__(
        self, parent: QWidget | None = None, i18n: I18nManager | None = None
    ) -> None:
        super().__init__(parent)
        self.i18n = i18n or I18nManager()
        self.setWindowTitle(self.i18n.t("dialogs.batch.title"))
        self.resize(560, 360)
        layout = QVBoxLayout(self)
        self.instruction = QLabel()
        layout.addWidget(self.instruction)
        self.links = QPlainTextEdit()
        self.links.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        layout.addWidget(self.links)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Ok)
        self.buttons = buttons
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.retranslate_ui()

    def retranslate_ui(self) -> None:
        self.setWindowTitle(self.i18n.t("dialogs.batch.title"))
        self.instruction.setText(self.i18n.t("dialogs.batch.instruction"))
        self.links.setToolTip(self.i18n.t("widgets.batch_links_tooltip"))
        self.links.setPlaceholderText(self.i18n.t("dialogs.batch.input_placeholder"))
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(
            self.i18n.t("common.cancel")
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText(
            self.i18n.t("common.ok")
        )

    def urls(self) -> list[str]:
        lines = (line.strip() for line in self.links.toPlainText().splitlines())
        return list(dict.fromkeys(line for line in lines if line))


class ChecksumDialog(QDialog):
    def __init__(
        self, path: str, parent: QWidget | None = None, i18n: I18nManager | None = None
    ) -> None:
        super().__init__(parent)
        self.i18n = i18n or I18nManager()
        self.setWindowTitle(self.i18n.t("dialogs.checksum.title"))
        self.setMinimumWidth(560)
        layout = QVBoxLayout(self)
        self.path_label = QLabel(path)
        self.path_label.setWordWrap(True)
        self.path_label.setObjectName("mutedLabel")
        layout.addWidget(self.path_label)
        form = QFormLayout()
        self.sha256 = QLineEdit(checksum(path, "sha256"))
        self.sha256.setReadOnly(True)
        self.md5 = QLineEdit(checksum(path, "md5"))
        self.md5.setReadOnly(True)
        form.addRow(QLabel(self.i18n.t("dialogs.checksum.sha256")), self.sha256)
        form.addRow(QLabel(self.i18n.t("dialogs.checksum.md5")), self.md5)
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText(
            self.i18n.t("common.close")
        )
        layout.addWidget(buttons)


class SettingsDialog(QDialog):
    def __init__(
        self,
        directory: str,
        segments: int,
        save: Callable[[str, int], None],
        parent: QWidget | None = None,
        i18n: I18nManager | None = None,
        register_browser: Callable[[], None] | None = None,
        install_extension: Callable[[], None] | None = None,
        config: AppConfig | None = None,
    ) -> None:
        super().__init__(parent)
        self.i18n = i18n or I18nManager()
        self.save_callback = save
        self.register_browser_callback = register_browser
        self.config = config
        self._original_config = replace(config) if config is not None else None
        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        general = QWidget()
        general_layout = QFormLayout(general)
        self.directory = QLineEdit(directory)
        self.segments = QSpinBox()
        self.segments.setRange(1, 32)
        self.segments.setValue(segments)
        self.directory_label = QLabel()
        self.segments_label = QLabel()
        self.register_browser_button = QPushButton()
        if register_browser:
            self.register_browser_button.clicked.connect(register_browser)
        general_layout.addRow(self.directory_label, self.directory)
        general_layout.addRow(self.segments_label, self.segments)
        current = config or AppConfig()
        self.concurrent = QSpinBox()
        self.concurrent.setRange(1, 8)
        self.concurrent.setValue(current.max_concurrent)
        self.concurrent_label = QLabel()
        self.speed_limit = QSpinBox()
        self.speed_limit.setRange(0, 10_000_000)
        self.speed_limit.setSingleStep(128)
        self.speed_limit.setValue(current.speed_limit_bytes // 1024)
        self.speed_limit_label = QLabel()
        self.sponsorblock = QCheckBox()
        self.sponsorblock.setChecked(current.sponsorblock)
        general_layout.addRow(self.concurrent_label, self.concurrent)
        general_layout.addRow(self.speed_limit_label, self.speed_limit)
        general_layout.addRow(self.sponsorblock)
        self.install_extension_button = QPushButton()
        if install_extension:
            self.install_extension_button.clicked.connect(install_extension)
            general_layout.addRow(self.install_extension_button)
        if register_browser:
            general_layout.addRow(self.register_browser_button)
        self.tabs.addTab(general, "")

        network = QWidget()
        network_layout = QFormLayout(network)
        config = config or AppConfig()
        configured_proxy = config.get_proxy_url()
        parsed_proxy = urlsplit(configured_proxy or "")
        legacy_proxy_enabled = bool(configured_proxy) and not config.proxy_enabled
        self.proxy_enabled = QCheckBox()
        self.proxy_enabled.setChecked(config.proxy_enabled or legacy_proxy_enabled)
        self.proxy_type = QComboBox()
        self.proxy_type.addItem("HTTP(S)", "http")
        self.proxy_type.addItem("HTTPS", "https")
        self.proxy_type.addItem("SOCKS5", "socks5")
        self.proxy_type.addItem("SOCKS5 (remote DNS)", "socks5h")
        proxy_type = (
            parsed_proxy.scheme.lower()
            if legacy_proxy_enabled and parsed_proxy.scheme
            else config.proxy_type
        )
        self.proxy_type.setCurrentIndex(max(0, self.proxy_type.findData(proxy_type)))
        self.proxy_host = QLineEdit(
            parsed_proxy.hostname
            if legacy_proxy_enabled and parsed_proxy.hostname
            else config.proxy_host
        )
        self.proxy_port = QSpinBox()
        self.proxy_port.setRange(1, 65535)
        self.proxy_port.setValue(
            parsed_proxy.port
            if legacy_proxy_enabled and parsed_proxy.port
            else 1080
            if legacy_proxy_enabled and parsed_proxy.scheme.lower().startswith("socks")
            else 443
            if legacy_proxy_enabled and parsed_proxy.scheme.lower() == "https"
            else 80
            if legacy_proxy_enabled and parsed_proxy.scheme.lower() == "http"
            else config.proxy_port
        )
        self.proxy_username = QLineEdit(
            unquote(parsed_proxy.username)
            if legacy_proxy_enabled and parsed_proxy.username
            else config.proxy_username
        )
        self.proxy_username.setEchoMode(QLineEdit.EchoMode.Password)
        self.proxy_password = QLineEdit(
            unquote(parsed_proxy.password)
            if legacy_proxy_enabled and parsed_proxy.password
            else config.proxy_password
        )
        self.proxy_password.setEchoMode(QLineEdit.EchoMode.Password)
        self.proxy_type_label = QLabel()
        self.proxy_host_label = QLabel()
        self.proxy_port_label = QLabel()
        self.proxy_username_label = QLabel()
        self.proxy_password_label = QLabel()
        self.proxy_status = QLabel()
        self.proxy_test_button = QPushButton()
        self.proxy_test_button.clicked.connect(self._test_proxy)
        network_layout.addRow(self.proxy_enabled)
        network_layout.addRow(self.proxy_type_label, self.proxy_type)
        network_layout.addRow(self.proxy_host_label, self.proxy_host)
        network_layout.addRow(self.proxy_port_label, self.proxy_port)
        network_layout.addRow(self.proxy_username_label, self.proxy_username)
        network_layout.addRow(self.proxy_password_label, self.proxy_password)
        test_row = QHBoxLayout()
        test_row.addWidget(self.proxy_test_button)
        test_row.addWidget(self.proxy_status, 1)
        network_layout.addRow(test_row)
        self.tabs.addTab(network, "")
        self._proxy_fields = (
            self.proxy_type, self.proxy_host, self.proxy_port,
            self.proxy_username, self.proxy_password,
        )
        self.proxy_enabled.toggled.connect(self._set_proxy_fields_enabled)
        self._set_proxy_fields_enabled(self.proxy_enabled.isChecked())
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Save)
        self.buttons = buttons
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.retranslate_ui()

    def retranslate_ui(self) -> None:
        self.setWindowTitle(self.i18n.t("widgets.settings_title"))
        self.tabs.setTabText(0, self.i18n.t("widgets.settings_general"))
        self.tabs.setTabText(1, self.i18n.t("widgets.settings_network"))
        self.directory_label.setText(self.i18n.t("widgets.download_directory"))
        self.segments_label.setText(self.i18n.t("widgets.max_segments"))
        self.concurrent_label.setText(self.i18n.t("widgets.max_concurrent"))
        self.speed_limit_label.setText(self.i18n.t("widgets.speed_limit"))
        self.speed_limit.setSpecialValueText(self.i18n.t("widgets.speed_unlimited"))
        self.sponsorblock.setText(self.i18n.t("widgets.sponsorblock"))
        self.proxy_enabled.setText(self.i18n.t("widgets.proxy_enabled"))
        self.proxy_type_label.setText(self.i18n.t("widgets.proxy_type"))
        self.proxy_host_label.setText(self.i18n.t("widgets.proxy_host_label"))
        self.proxy_port_label.setText(self.i18n.t("widgets.proxy_port_label"))
        self.proxy_username_label.setText(self.i18n.t("widgets.proxy_username_label"))
        self.proxy_password_label.setText(self.i18n.t("widgets.proxy_password_label"))
        self.proxy_type.setItemText(0, self.i18n.t("widgets.proxy_http"))
        self.proxy_type.setItemText(1, self.i18n.t("widgets.proxy_https"))
        self.proxy_type.setItemText(2, self.i18n.t("widgets.proxy_socks5"))
        self.proxy_type.setItemText(3, self.i18n.t("widgets.proxy_socks5h"))
        self.proxy_host.setPlaceholderText(self.i18n.t("widgets.proxy_host"))
        self.proxy_port.setToolTip(self.i18n.t("widgets.proxy_port"))
        self.proxy_username.setPlaceholderText(self.i18n.t("widgets.proxy_username"))
        self.proxy_password.setPlaceholderText(self.i18n.t("widgets.proxy_password"))
        self.proxy_test_button.setText(self.i18n.t("widgets.proxy_test"))
        self.install_extension_button.setText(self.i18n.t("widgets.install_extension"))
        if self.register_browser_callback:
            self.register_browser_button.setText(self.i18n.t("widgets.register_browser"))
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(
            self.i18n.t("common.cancel")
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setText(
            self.i18n.t("common.save")
        )

    def _save(self) -> None:
        if self.config is None:
            candidate = None
        else:
            candidate = replace(
                self.config,
                max_concurrent=self.concurrent.value(),
                speed_limit_bytes=self.speed_limit.value() * 1024,
                sponsorblock=self.sponsorblock.isChecked(),
                proxy_enabled=self.proxy_enabled.isChecked(),
                proxy_type=str(self.proxy_type.currentData()),
                proxy_host=self.proxy_host.text().strip(),
                proxy_port=self.proxy_port.value(),
                proxy_username=self.proxy_username.text(),
                proxy_password=self.proxy_password.text(),
                proxy=None,
                tor_proxy=None,
                use_tor=False,
            )
            try:
                ConfigStore.validate(candidate)
            except ValueError as exc:
                QMessageBox.warning(
                    self, self.i18n.t("widgets.settings_title"), str(exc)
                )
                self.tabs.setCurrentIndex(1)
                return
        try:
            if candidate is not None and self.config is not None:
                self.config.max_concurrent = candidate.max_concurrent
                self.config.speed_limit_bytes = candidate.speed_limit_bytes
                self.config.sponsorblock = candidate.sponsorblock
                self.config.proxy_enabled = candidate.proxy_enabled
                self.config.proxy_type = candidate.proxy_type
                self.config.proxy_host = candidate.proxy_host
                self.config.proxy_port = candidate.proxy_port
                self.config.proxy_username = candidate.proxy_username
                self.config.proxy_password = candidate.proxy_password
                self.config.proxy = None
                self.config.tor_proxy = None
                self.config.use_tor = False
            self.save_callback(self.directory.text(), self.segments.value())
        except (OSError, ValueError) as exc:
            if self.config is not None and self._original_config is not None:
                for field in fields(self.config):
                    setattr(
                        self.config,
                        field.name,
                        getattr(self._original_config, field.name),
                    )
            QMessageBox.warning(
                self, self.i18n.t("widgets.settings_title"), str(exc)
            )
            return
        self.accept()

    def _set_proxy_fields_enabled(self, enabled: bool) -> None:
        for field in self._proxy_fields:
            field.setEnabled(enabled)
        self.proxy_test_button.setEnabled(enabled)

    def _test_proxy(self) -> None:
        if not self.config:
            return
        candidate = replace(
            self.config,
            proxy_enabled=True,
            proxy_type=str(self.proxy_type.currentData()),
            proxy_host=self.proxy_host.text().strip(),
            proxy_port=self.proxy_port.value(),
            proxy_username=self.proxy_username.text(),
            proxy_password=self.proxy_password.text(),
        )
        try:
            ConfigStore.validate(candidate)
        except ValueError as exc:
            self.proxy_status.setText(str(exc))
            return
        proxy_url = candidate.get_proxy_url()
        if not proxy_url:
            self.proxy_status.setText(self.i18n.t("widgets.proxy_test_failed"))
            return
        self.proxy_test_button.setEnabled(False)
        self.proxy_status.setText(self.i18n.t("widgets.proxy_testing"))
        self._proxy_test_worker = ProxyTestWorker(proxy_url)
        self._proxy_test_worker.result_ready.connect(self._proxy_test_finished)
        self._proxy_test_worker.finished.connect(
            lambda worker=self._proxy_test_worker: _discard_proxy_test(worker)
        )
        with _PROXY_TESTS_LOCK:
            _ACTIVE_PROXY_TESTS.add(self._proxy_test_worker)
        self._proxy_test_worker.start()

    def _proxy_test_finished(self, success: bool, result: str) -> None:
        self.proxy_test_button.setEnabled(self.proxy_enabled.isChecked())
        self.proxy_status.setText(result)
        if not success:
            QMessageBox.warning(
                self, self.i18n.t("widgets.proxy_test"), result
            )


class ProxyTestWorker(QThread):
    result_ready = Signal(bool, str)

    def __init__(self, proxy_url: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.proxy_url = proxy_url

    def run(self) -> None:
        try:
            opener = build_url_opener(self.proxy_url)
            with opener.open("https://api.ipify.org", timeout=8) as response:
                address = response.read(256).decode("ascii", "replace").strip()
            if not address:
                raise OSError("Proxy returned an empty address")
            self.result_ready.emit(True, address)
        except (
            OSError, RuntimeError, ValueError, urllib.error.URLError, TimeoutError
        ) as exc:
            self.result_ready.emit(
                False, str(exc).replace(self.proxy_url, "configured proxy")
            )


def _discard_proxy_test(worker: ProxyTestWorker) -> None:
    with _PROXY_TESTS_LOCK:
        _ACTIVE_PROXY_TESTS.discard(worker)

