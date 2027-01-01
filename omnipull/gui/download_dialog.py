"""IDM-style confirmation dialog for browser and manual download requests."""

from __future__ import annotations

import json
import re
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QPushButton, QVBoxLayout, QWidget,
)

from omnipull.core.config import is_magnet, validate_download_url
from omnipull.core.engines import engine_executable, filename_from_url, safe_filename
from omnipull.core.i18n import I18nManager
from omnipull.core.router import is_hls_manifest_url
from omnipull.gui.icons import application_icon

FORMAT_KEYS = {
    "Best Video MKV": "profile_best_mkv",
    "1080p MP4": "profile_1080_mp4",
    "720p MP4": "profile_720_mp4",
    "Audio Only M4A": "profile_audio_m4a",
    "Audio Only MP3": "profile_audio_mp3",
    "Subtitles": "profile_subtitles",
    "Original / Automatic": "profile_original",
}
CATEGORY_KEYS = {
    "Video": "video",
    "Music": "music",
    "Software": "software",
    "Compressed": "compressed",
    "Documents": "documents",
    "Torrents": "torrents",
    "Images": "images",
}
_ACTIVE_METADATA_PROBES: set["MediaMetadataProbe"] = set()


def _stop_active_metadata_probes() -> None:
    probes = tuple(_ACTIVE_METADATA_PROBES)
    for probe in probes:
        probe.cancel()
    for probe in probes:
        probe.wait()


class _ValidatedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        validate_download_url(new_url)
        return super().redirect_request(
            request, file_pointer, code, message, headers, new_url
        )


class MediaMetadataProbe(QThread):
    metadata_ready = Signal(object)
    failed = Signal(str)

    def __init__(
        self, url: str, *, referer: str = "", user_agent: str = "", parent=None
    ) -> None:
        super().__init__(parent)
        self.url = url
        self.referer = referer
        self.user_agent = user_agent
        self._cancelled = threading.Event()
        self._process: subprocess.Popen | None = None

    def cancel(self) -> None:
        self._cancelled.set()
        process = self._process
        if process and process.poll() is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass

    def run(self) -> None:
        if self._cancelled.is_set():
            return
        executable = engine_executable("yt-dlp")
        if not executable:
            self.failed.emit("yt-dlp is not installed")
            return
        try:
            arguments = [
                executable, "--ignore-config", "--dump-single-json",
                "--no-playlist", "--skip-download",
            ]
            if self.referer:
                arguments.extend(["--referer", self.referer])
            if self.user_agent:
                arguments.extend(["--user-agent", self.user_agent])
            arguments.append(self.url)
            process = subprocess.Popen(
                arguments,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self._process = process
            if self._cancelled.is_set():
                process.terminate()
                return
            try:
                stdout, stderr = process.communicate(timeout=25)
            except subprocess.TimeoutExpired:
                process.kill()
                stdout, stderr = process.communicate()
                if not self._cancelled.is_set():
                    raise RuntimeError("yt-dlp metadata probe timed out")
            if self._cancelled.is_set():
                return
            if process.returncode:
                detail = stderr.strip()[-1200:] or f"yt-dlp exited with status {process.returncode}"
                raise RuntimeError(detail)
            data = json.loads(stdout)
            if not isinstance(data, dict):
                raise ValueError("yt-dlp returned invalid media metadata")
            thumbnail, thumbnail_warning = self._thumbnail(data.get("thumbnail"))
            self.metadata_ready.emit({
                "title": str(data.get("title") or "").strip(),
                "duration": data.get("duration"),
                "thumbnail": thumbnail,
                "thumbnail_warning": thumbnail_warning,
                "formats": data.get("formats") or [],
            })
        except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
            if not self._cancelled.is_set():
                self.failed.emit(str(exc))
        finally:
            self._process = None

    @staticmethod
    def _thumbnail(url: object) -> tuple[bytes, str]:
        if not isinstance(url, str) or not url:
            return b"", ""
        try:
            validate_download_url(url)
            request = urllib.request.Request(
                url, headers={"User-Agent": "OmniPull/1.0 media metadata preview"}
            )
            with urllib.request.build_opener(_ValidatedRedirectHandler()).open(
                request, timeout=3
            ) as response:
                if not response.headers.get("Content-Type", "").lower().startswith("image/"):
                    return b"", "Thumbnail response was not an image"
                content = response.read(4 * 1024 * 1024 + 1)
            if len(content) > 4 * 1024 * 1024:
                return b"", "Thumbnail exceeded the 4 MiB preview limit"
            return content, ""
        except (OSError, ValueError, urllib.error.URLError) as exc:
            return b"", str(exc)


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


def safe_page_url(value: str, i18n: I18nManager | None = None) -> str:
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme in {"http", "https"}
            and parsed.hostname
            and not parsed.username
            and not parsed.password
        ):
            return value[:4096]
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
        self.is_manifest = bool(request.get("is_manifest")) or is_hls_manifest_url(
            str(request.get("url") or "")
        )
        self.segment_count = segments
        self.action = "cancel"
        self.metadata_probe: MediaMetadataProbe | None = None
        self._initial_filename = ""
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
        page_title = re.sub(
            r"\s*-\s*YouTube(?:\s+Music)?\s*$",
            "",
            str(request.get("title") or ""),
            flags=re.IGNORECASE,
        ).strip()
        is_media_engine = self.engine_name in {"yt-dlp", "spotdl"}
        url_name = (
            "torrent" if is_magnet(str(request["url"])) else filename_from_url(request["url"])
        )
        if self.is_manifest:
            filename = f"{Path(safe_filename(page_title or 'video')).stem}.mp4"
        else:
            filename = str(
                safe_filename(page_title)
                if is_media_engine and page_title
                else request.get("filename")
                or (
                    url_name if Path(url_name).suffix or not page_title
                    else safe_filename(page_title)
                )
            )
        self._initial_filename = filename
        self.filename = QLineEdit(filename)
        self.url = QLineEdit(str(request["url"]))
        self.url.setReadOnly(True)
        self.url.setToolTip(str(request["url"]))
        page_url = str(request.get("page_url") or request.get("referer") or "")
        self.referer = QLabel(safe_page_url(page_url, self.i18n))
        self.referer.setWordWrap(True)
        self.referer.setToolTip(self.referer.text())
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
        if self.engine_name == "spotdl":
            model = self.format_selector.model()
            for index in range(self.format_selector.count()):
                if self.format_selector.itemData(index) not in {
                    "Audio Only M4A", "Audio Only MP3", "Original / Automatic",
                }:
                    model.item(index).setEnabled(False)
            self.format_selector.setCurrentIndex(
                self.format_selector.findData("Audio Only MP3")
            )
        self.media_thumbnail = QLabel()
        self.media_thumbnail.setFixedSize(180, 102)
        self.media_thumbnail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.media_thumbnail.setObjectName("mediaThumbnail")
        self.media_summary = QLabel()
        self.media_summary.setWordWrap(True)
        self.media_summary.setObjectName("mutedLabel")
        self.media_status = QLabel()
        self.media_status.setWordWrap(True)
        self.media_status.setObjectName("mutedLabel")
        self.media_panel = QWidget()
        media_row = QHBoxLayout(self.media_panel)
        media_row.addWidget(self.media_thumbnail)
        media_info = QVBoxLayout()
        media_info.addWidget(self.media_summary)
        media_info.addWidget(self.media_status)
        media_info.addStretch(1)
        media_row.addLayout(media_info, 1)
        root.addWidget(self.media_panel)
        self.media_panel.setVisible(is_media_engine)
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
        if not (is_media_engine or self.is_manifest):
            # Quality profiles do not apply to ordinary files.
            self.form.setRowVisible(self.format_selector, False)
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
        self.finished.connect(self._stop_metadata_probe)
        if self.engine_name in {"yt-dlp", "spotdl"}:
            self.engine.setText(
                self.i18n.t(
                    "dialogs.confirm.hls_badge"
                    if self.is_manifest
                    else "dialogs.confirm.media_badge_ytdlp"
                    if self.engine_name == "yt-dlp"
                    else "dialogs.confirm.media_badge_spotdl"
                )
            )
            self.media_status.setText(self.i18n.t("dialogs.confirm.metadata_loading"))
            self.metadata_probe = MediaMetadataProbe(
                str(request["url"]),
                referer=str(request.get("referer") or request.get("page_url") or ""),
                user_agent=str(request.get("user_agent") or ""),
                parent=self,
            )
            _ACTIVE_METADATA_PROBES.add(self.metadata_probe)
            self.metadata_probe.finished.connect(
                lambda probe=self.metadata_probe: _ACTIVE_METADATA_PROBES.discard(probe)
            )
            application = QApplication.instance()
            if application:
                application.aboutToQuit.connect(_stop_active_metadata_probes)
            self.metadata_probe.metadata_ready.connect(self._metadata_loaded)
            self.metadata_probe.failed.connect(self._metadata_failed)
            self.metadata_probe.start()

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
            self.i18n.t("dialogs.confirm.hls_badge")
            if self.is_manifest
            else self.i18n.t("dialogs.confirm.media_badge_ytdlp")
            if self.engine_name == "yt-dlp"
            else self.i18n.t("dialogs.confirm.media_badge_spotdl")
            if self.engine_name == "spotdl"
            else self.i18n.t("dialogs.confirm.aria2_connections", count=self.segment_count)
            if self.engine_name in {"aria2c", "builtin"}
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
        if self.engine_name in {"yt-dlp", "spotdl"} and self.metadata_probe is None:
            self.media_status.setText(self.i18n.t("dialogs.confirm.metadata_unavailable"))

    def _metadata_loaded(self, metadata: dict) -> None:
        title = str(metadata.get("title") or "").strip()
        if title:
            self.media_summary.setText(
                self.i18n.t("dialogs.confirm.metadata_title", title=title)
            )
            if self.filename.text() == self._initial_filename:
                if self.is_manifest:
                    self.filename.setText(f"{Path(safe_filename(title)).stem}.mp4")
                else:
                    self.filename.setText(safe_filename(title))
        duration = metadata.get("duration")
        try:
            seconds = max(0, int(float(duration)))
        except (TypeError, ValueError):
            seconds = 0
        duration_text = (
            f"{seconds // 3600:02d}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"
            if seconds >= 3600
            else f"{seconds // 60:02d}:{seconds % 60:02d}"
        )
        if duration_text != "00:00":
            self.media_summary.setText(
                f"{self.media_summary.text()}\n"
                f"{self.i18n.t('dialogs.confirm.metadata_duration', duration=duration_text)}"
            )
        image_data = metadata.get("thumbnail")
        if image_data:
            pixmap = QPixmap()
            if pixmap.loadFromData(image_data):
                self.media_thumbnail.setPixmap(
                    pixmap.scaled(
                        self.media_thumbnail.size(),
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )
        heights = set()
        for item in metadata.get("formats", []):
            if not isinstance(item, dict) or not item.get("height") or item.get("vcodec") == "none":
                continue
            try:
                heights.add(int(item["height"]))
            except (TypeError, ValueError):
                continue
        qualities = [
            f"{height}p"
            for height in (2160, 1440, 1080, 720, 480, 360)
            if any(available >= height for available in heights)
        ]
        if qualities:
            self.media_status.setText(
                self.i18n.t("dialogs.confirm.metadata_formats", formats=", ".join(qualities))
            )
        else:
            self.media_status.setText(self.i18n.t("dialogs.confirm.metadata_no_formats"))
        if self.is_manifest:
            model = self.format_selector.model()
            for index in range(self.format_selector.count()):
                profile = self.format_selector.itemData(index)
                if profile not in {"1080p MP4", "720p MP4"}:
                    continue
                requested_height = int(profile.split("p", 1)[0])
                model.item(index).setEnabled(
                    any(height >= requested_height for height in heights)
                )
            preferred_profile = (
                "1080p MP4" if any(height >= 1080 for height in heights)
                else "720p MP4" if any(height >= 720 for height in heights)
                else "Original / Automatic"
            )
            preferred_index = self.format_selector.findData(preferred_profile)
            if preferred_index >= 0:
                self.format_selector.setCurrentIndex(preferred_index)
        warning = str(metadata.get("thumbnail_warning") or "")
        if warning:
            self.media_status.setText(
                f"{self.media_status.text()}\n"
                f"{self.i18n.t('dialogs.confirm.metadata_thumbnail_warning', error=warning)}"
            )

    def _metadata_failed(self, error: str) -> None:
        self.media_status.setText(
            self.i18n.t("dialogs.confirm.metadata_error", error=error)
        )

    def _stop_metadata_probe(self, *_args) -> None:
        if self.metadata_probe and not self.metadata_probe.isFinished():
            probe = self.metadata_probe
            probe.cancel()
            probe.setParent(None)
            probe.finished.connect(probe.deleteLater)
            if probe.isFinished():
                probe.deleteLater()
            self.metadata_probe = None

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

    def reject(self) -> None:
        self._stop_metadata_probe()
        super().reject()

    def selection(self) -> dict[str, str | bool]:
        return {
            # An untouched suggestion may be replaced by the server's own file name.
            "filename_auto": (
                self.engine_name not in {"yt-dlp", "spotdl"}
                and not self.request.get("filename")
                and self.filename.text() == self._initial_filename
            ),
            "action": self.action,
            "filename": self.filename.text().strip(),
            "category": str(self.category.currentData() or ""),
            "destination": str(Path(self.destination.text()).expanduser()),
            "format_profile": str(self.format_selector.currentData() or ""),
        }
