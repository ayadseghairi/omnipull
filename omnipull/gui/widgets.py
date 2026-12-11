"""Reusable OmniPull desktop widgets."""

from __future__ import annotations

from collections import deque
from typing import Callable

from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFormLayout, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QProgressBar, QPushButton, QSpinBox,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from omnipull.core.i18n import I18nManager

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
            item = self.item(index, column) or QTableWidgetItem()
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
            self.setItem(index, column, item)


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
        self.links = QListWidget()
        self.links.setAcceptDrops(True)
        layout.addWidget(self.links)
        self.input = QLineEdit()
        self.add_button = QPushButton()
        self.add_button.clicked.connect(self._add)
        row = QHBoxLayout()
        row.addWidget(self.input, 1)
        row.addWidget(self.add_button)
        layout.addLayout(row)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Ok)
        self.buttons = buttons
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.links.setAcceptDrops(False)
        self.retranslate_ui()

    def retranslate_ui(self) -> None:
        self.setWindowTitle(self.i18n.t("dialogs.batch.title"))
        self.instruction.setText(self.i18n.t("dialogs.batch.instruction"))
        self.links.setToolTip(self.i18n.t("widgets.batch_links_tooltip"))
        self.input.setPlaceholderText(self.i18n.t("dialogs.batch.input_placeholder"))
        self.add_button.setText(self.i18n.t("dialogs.batch.add_link"))
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(
            self.i18n.t("common.cancel")
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText(
            self.i18n.t("common.ok")
        )

    def _add(self) -> None:
        value = self.input.text().strip()
        if value and value not in [self.links.item(i).text() for i in range(self.links.count())]:
            self.links.addItem(value)
            self.input.clear()

    def urls(self) -> list[str]:
        return [self.links.item(i).text() for i in range(self.links.count())]


class SettingsDialog(QDialog):
    def __init__(
        self,
        directory: str,
        segments: int,
        save: Callable[[str, int], None],
        parent=None,
        i18n: I18nManager | None = None,
        register_browser: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.i18n = i18n or I18nManager()
        self.save_callback = save
        self.register_browser_callback = register_browser
        layout = QFormLayout(self)
        self.directory = QLineEdit(directory)
        self.segments = QSpinBox()
        self.segments.setRange(1, 32)
        self.segments.setValue(segments)
        self.directory_label = QLabel()
        self.segments_label = QLabel()
        self.register_browser_button = QPushButton()
        if register_browser:
            self.register_browser_button.clicked.connect(register_browser)
        layout.addRow(self.directory_label, self.directory)
        layout.addRow(self.segments_label, self.segments)
        if register_browser:
            layout.addRow(self.register_browser_button)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Save)
        self.buttons = buttons
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)
        self.retranslate_ui()

    def retranslate_ui(self) -> None:
        self.setWindowTitle(self.i18n.t("widgets.settings_title"))
        self.directory_label.setText(self.i18n.t("widgets.download_directory"))
        self.segments_label.setText(self.i18n.t("widgets.max_segments"))
        if self.register_browser_callback:
            self.register_browser_button.setText(self.i18n.t("widgets.register_browser"))
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(
            self.i18n.t("common.cancel")
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setText(
            self.i18n.t("common.save")
        )

    def _save(self) -> None:
        self.save_callback(self.directory.text(), self.segments.value())
        self.accept()

