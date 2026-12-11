"""Shared application icon lookup for the desktop window and tray."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtGui import QIcon


def icon_path() -> Path | None:
    package_logo = Path(__file__).resolve().parents[1] / "assets" / "icon.svg"
    project_logo = Path(__file__).resolve().parents[2] / "assets" / "icon.svg"
    candidates = (
        package_logo,
        project_logo,
        Path("/usr/local/share/icons/hicolor/scalable/apps/omnipull.svg"),
        Path.home() / ".local/share/icons/hicolor/scalable/apps/omnipull.svg",
    )
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def application_icon() -> QIcon:
    path = icon_path()
    if path:
        return QIcon(str(path))
    return QIcon.fromTheme("omnipull", QIcon.fromTheme("folder-download"))
