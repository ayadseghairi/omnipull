"""System tray controls."""

from __future__ import annotations

from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from omnipull.core.i18n import I18nManager
from omnipull.gui.icons import application_icon


class OmniPullTray:
    def __init__(self, window, on_paste, on_pause, on_clipboard, i18n: I18nManager) -> None:
        self.i18n = i18n
        self.icon = application_icon()
        self.tray = None
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray = QSystemTrayIcon(self.icon, window)
        self.tray.setToolTip(self.i18n.t("app.title"))
        menu = QMenu()
        self.show_action = QAction(window)
        self.show_action.triggered.connect(window.showNormal)
        self.paste_action = QAction(window)
        self.paste_action.triggered.connect(on_paste)
        self.pause_action = QAction(window)
        self.pause_action.triggered.connect(on_pause)
        self.clipboard_action = QAction(window)
        self.clipboard_action.setCheckable(True)
        self.clipboard_action.toggled.connect(on_clipboard)
        self.quit_action = QAction(window)
        self.quit_action.triggered.connect(QApplication.quit)
        for action in (
            self.show_action,
            self.paste_action,
            self.pause_action,
            self.clipboard_action,
            self.quit_action,
        ):
            menu.addAction(action)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(lambda reason: window.showNormal() if reason == QSystemTrayIcon.ActivationReason.Trigger else None)
        self.tray.show()
        self.retranslate_ui()

    def retranslate_ui(self) -> None:
        if self.tray is None:
            return
        self.tray.setToolTip(self.i18n.t("app.title"))
        self.show_action.setText(self.i18n.t("tray.open"))
        self.paste_action.setText(self.i18n.t("tray.paste"))
        self.pause_action.setText(self.i18n.t("tray.pause"))
        self.clipboard_action.setText(self.i18n.t("tray.monitor"))
        self.quit_action.setText(self.i18n.t("tray.quit"))

    def notify(self, title: str, message: str) -> None:
        if self.tray is not None:
            self.tray.showMessage(title, message, self.icon, 4000)

