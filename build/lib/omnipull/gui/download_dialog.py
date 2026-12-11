"""IDM-style confirmation dialog for browser and manual download requests."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QPushButton, QVBoxLayout,
)

from omnipull.core.engines import filename_from_url
from omnipull.core.i18n import I18nManager
from omnipull.gui.icons import application_icon

FORMAT_KEYS = {
    "Best Video MKV": "profile_best_mkv",
    "1080p MP4": "profile_1080_mp4",
    "720p MP4": "profile_720_mp4",
    "Audio Only M4A": "profile_audio_m4a",
    "Subtitles": "profile_subtitles",
    "Original / Automatic": "profile_original",
}
CATEGORY_KEYS = {
    "Video": "video",
    "Music": "music",
    "Software": "software",
    "Documents": "documents",
    "Torrents": "torrents",
}


def human_size(size: int | None, i18n: I18nManager | None = None) -> str:
    if not size or size < 0:
        return (i18n or I18nManager()).t("common.unknown_size")
    units = ("B", "KB", "MB", "GB", "TB")
    amount = float(size)
    for unit in units:
        if amount < 1024 or unit == units[-1]:
            return f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{amount:.1f} TB"


def safe_referer_origin(referer: str, i18n: I18nManager | None = None) -> str:
    try:
        parsed = urlsplit(referer)
        if parsed.scheme in {"http", "https"} and parsed.hostname:
            host = parsed.hostname
            if parsed.port:
                host = f"{host}:{parsed.port}"
            return f"{parsed.scheme}://{host}"
    except ValueError:
        pass
    return (i18n or I18nManager()).t("common.not_provided")


class DownloadConfirmDialog(QDialog):
    """Collect download options before queueing or starting a transfer."""

    def __init__(
        self,
        request: dict,
        *,
        categories: list[str],
        default_directory: str,
        engine: str,
        segments: int,
        parent=None,
        i18n: I18nManager | None = None,
    ) -> None:
        super().__init__(parent)
        self.i18n = i18n or I18nManager()
        self.request = request
        self.engine_name = str(request.get("engine") or engine)
        self.segment_count = segments
        self.action = "cancel"
        self.setWindowIcon(application_icon())
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.setMinimumWidth(560)
        self.setObjectName("confirmDialog")

        root = QVBoxLayout(self)
        heading = QHBoxLayout()
        logo = QLabel()
        logo.setFixedSize(46, 46)
        logo.setPixmap(application_icon().pixmap(46, 46))
        heading.addWidget(logo)
        title_block = QVBoxLayout()
        self.heading = QLabel()
        title_block.addWidget(self.heading)
        self.subtitle = QLabel()
        self.subtitle.setObjectName("mutedLabel")
        title_block.addWidget(self.subtitle)
        heading.addLayout(title_block, 1)
        root.addLayout(heading)

        self.form = QFormLayout()
        filename = str(
            request.get("filename")
            or request.get("title")
            or filename_from_url(request["url"])
        )
        self.filename = QLineEdit(filename)
        self.url = QLineEdit(str(request["url"]))
        self.url.setReadOnly(True)
        self.referer = QLabel(safe_referer_origin(str(request.get("referer", "")), self.i18n))
        self.referer.setObjectName("mutedLabel")
        self.file_size = QLabel(human_size(request.get("size_bytes"), self.i18n))
        self.engine = QLabel()
        self.engine.setObjectName("engineBadge")
        resumable = bool(request.get("resumable"))
        self.resume_badge = QLabel()
        self.resume_badge.setObjectName("resumeBadge" if resumable else "streamBadge")

        self.format_selector = QComboBox()
        for profile, key in FORMAT_KEYS.items():
            self.format_selector.addItem(self.i18n.t(f"dialogs.confirm.{key}"), profile)
        self.category = QComboBox()
        for category in categories:
            category_key = CATEGORY_KEYS.get(category)
            display = (
                self.i18n.t(f"category.{category_key}")
                if category_key
                else category
            )
            self.category.addItem(display, category)
        suggested_category = str(request.get("category") or "")
        index = self.category.findData(suggested_category)
        if index >= 0:
            self.category.setCurrentIndex(index)
        self.destination = QLineEdit(
            str(request.get("destination") or default_directory)
        )
        self.browse = QPushButton()
        self.browse.clicked.connect(self._browse)
        destination_row = QHBoxLayout()
        destination_row.addWidget(self.destination, 1)
        destination_row.addWidget(self.browse)

        self.labels: dict[str, QLabel] = {}
        self._add_field("filename", self.filename)
        self._add_field("url", self.url)
        self._add_field("referer", self.referer)
        self._add_field("size", self.file_size)
        self._add_field("resume_support", self.resume_badge)
        self._add_field("engine", self.engine)
        self._add_field("format", self.format_selector)
        self._add_field("category", self.category)
        self._add_field("destination", destination_row)
        root.addLayout(self.form)

        actions = QHBoxLayout()
        actions.addStretch(1)
        self.cancel_button = QPushButton()
        self.later_button = QPushButton()
        self.download_button = QPushButton()
        self.download_button.setObjectName("primaryButton")
        self.cancel_button.clicked.connect(self.reject)
        self.later_button.clicked.connect(lambda: self._finish("later"))
        self.download_button.clicked.connect(lambda: self._finish("now"))
        actions.addWidget(self.cancel_button)
        actions.addWidget(self.later_button)
        actions.addWidget(self.download_button)
        root.addLayout(actions)
        self.retranslate_ui()

    def _add_field(self, key: str, widget) -> None:
        label = QLabel()
        self.labels[key] = label
        self.form.addRow(label, widget)

    def retranslate_ui(self) -> None:
        self.setWindowTitle(self.i18n.t("dialogs.confirm.title"))
        self.heading.setText(self.i18n.t("dialogs.confirm.heading"))
        self.subtitle.setText(self.i18n.t("dialogs.confirm.description"))
        for key, label in self.labels.items():
            label.setText(self.i18n.t(f"dialogs.confirm.{key}"))
        resumable = bool(self.request.get("resumable"))
        self.resume_badge.setText(
            self.i18n.t(
                "dialogs.confirm.resumable" if resumable else "dialogs.confirm.stream_unknown"
            )
        )
        self.engine.setText(
            self.i18n.t("dialogs.confirm.aria2_connections", count=self.segment_count)
            if self.engine_name == "aria2c"
            else self.engine_name
        )
        selected_profile = self.format_selector.currentData()
        for index in range(self.format_selector.count()):
            profile = self.format_selector.itemData(index)
            self.format_selector.setItemText(
                index,
                self.i18n.t(f"dialogs.confirm.{FORMAT_KEYS[profile]}"),
            )
            if profile == selected_profile:
                self.format_selector.setCurrentIndex(index)
        selected_category = self.category.currentData()
        for index in range(self.category.count()):
            category = self.category.itemData(index)
            category_key = CATEGORY_KEYS.get(category)
            if category_key:
                self.category.setItemText(
                    index, self.i18n.t(f"category.{category_key}")
                )
            if category == selected_category:
                self.category.setCurrentIndex(index)
        self.browse.setText(self.i18n.t("common.browse"))
        self.cancel_button.setText(self.i18n.t("common.cancel"))
        self.later_button.setText(self.i18n.t("dialogs.confirm.download_later"))
        self.download_button.setText(self.i18n.t("dialogs.confirm.download_now"))

    def _browse(self) -> None:
        directory = QFileDialog.getExistingDirectory(
            self,
            self.i18n.t("dialogs.confirm.browse_title"),
            self.destination.text(),
        )
        if directory:
            self.destination.setText(directory)

    def _finish(self, action: str) -> None:
        if not self.filename.text().strip():
            self.filename.setFocus()
            return
        if not self.destination.text().strip():
            self.destination.setFocus()
            return
        self.action = action
        self.accept()

    def selection(self) -> dict[str, str]:
        return {
            "action": self.action,
            "filename": self.filename.text().strip(),
            "category": str(self.category.currentData() or ""),
            "destination": str(Path(self.destination.text()).expanduser()),
            "format_profile": str(self.format_selector.currentData() or ""),
        }
