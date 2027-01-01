"""Fire-red glass theme shared by OmniPull desktop dialogs and views."""

from __future__ import annotations

FIRE_RED = "#EF4444"
EMBER = "#F97316"
CRIMSON = "#DC2626"
PALETTE = {
    "background": "rgba(12, 10, 9, 224)",
    "surface": "rgba(28, 25, 23, 184)",
    "surface_raised": "rgba(41, 37, 36, 210)",
    "border": "rgba(239, 68, 68, 72)",
    "text": "#FAFAF9",
    "muted": "#A8A29E",
    "success": "#34D399",
    "warning": "#FBBF24",
}

APP_STYLESHEET = """
* { color: #FAFAF9; font-family: Inter, "Segoe UI", sans-serif; font-size: 13px; }
QMainWindow { background: transparent; }
QDialog, QMessageBox { background: #171412; }
QMenu {
  background: #1C1917; border: 1px solid rgba(239, 68, 68, 90); padding: 5px;
}
QMenu::item { padding: 7px 26px; border-radius: 5px; background: transparent; }
QMenu::item:selected { background: #7F1D1D; }
QMenu::item:disabled { color: #78716C; }
QMenu::separator { height: 1px; background: rgba(255, 255, 255, 24); margin: 4px 8px; }
QHeaderView, QTableCornerButton::section { background: rgba(41, 37, 36, 210); border: 0; }
QTabWidget::pane { border: 1px solid rgba(255, 255, 255, 24); border-radius: 8px; }
QTabBar::tab { background: #1C1917; padding: 8px 16px; }
QTabBar::tab:selected { background: #7F1D1D; }
QPlainTextEdit, QCalendarWidget QWidget { background: #1C1917; }
QPushButton:disabled, QComboBox:disabled, QLineEdit:disabled { color: #78716C; }
QFrame#glassRoot {
  background: rgba(12, 10, 9, 224);
  border: 1px solid rgba(239, 68, 68, 72);
  border-radius: 17px;
}
QFrame#titleBar { background: transparent; border: 0; }
QFrame#commandBar, QFrame#inspectorDock {
  background: rgba(28, 25, 23, 184);
  border: 1px solid rgba(255, 255, 255, 18);
  border-radius: 12px;
}
QFrame#glassCard, QFrame#emptyStateCard {
  background: rgba(28, 25, 23, 184);
  border: 1px solid rgba(255, 255, 255, 18);
  border-radius: 14px;
}
QTreeWidget, QTableWidget, QTableView {
  background: rgba(12, 10, 9, 96);
  alternate-background-color: rgba(255, 255, 255, 7);
  border: 1px solid rgba(255, 255, 255, 16);
  border-radius: 10px;
  gridline-color: rgba(255, 255, 255, 15);
  selection-background-color: rgba(239, 68, 68, 40);
  selection-color: #FFF7ED;
}
QHeaderView::section {
  color: #D6D3D1;
  background: rgba(41, 37, 36, 210);
  border: 0;
  border-bottom: 1px solid rgba(255, 255, 255, 18);
  padding: 9px 7px;
  font-weight: 650;
}
QTreeWidget::item { min-height: 28px; padding: 3px 5px; border-radius: 5px; }
QTreeWidget::item:selected {
  background: rgba(239, 68, 68, 40);
  border-left: 3px solid #EF4444;
}
QLineEdit, QComboBox, QSpinBox, QDateTimeEdit {
  background: rgba(12, 10, 9, 180);
  border: 1px solid rgba(255, 255, 255, 28);
  border-radius: 8px;
  padding: 8px 10px;
  selection-background-color: #DC2626;
}
QLineEdit:focus, QComboBox:focus { border-color: #EF4444; }
QComboBox QAbstractItemView { background: #1C1917; selection-background-color: #7F1D1D; }
QPushButton, QToolButton {
  background: rgba(41, 37, 36, 194);
  border: 1px solid rgba(255, 255, 255, 24);
  border-radius: 8px;
  padding: 7px 10px;
}
QPushButton:hover, QToolButton:hover { background: rgba(127, 29, 29, 180); border-color: rgba(239, 68, 68, 120); }
QPushButton:pressed, QToolButton:pressed { background: #7F1D1D; }
QToolButton#commandButton { min-width: 68px; min-height: 52px; border: 0; background: transparent; }
QToolButton#commandButton:hover { background: rgba(239, 68, 68, 30); }
QPushButton#primaryButton {
  color: white; font-weight: 700;
  background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #DC2626, stop:1 #F97316);
  border: 1px solid rgba(252, 165, 165, 120);
}
QPushButton#primaryButton:hover { background: #DC2626; }
QPushButton#dangerButton { color: #FCA5A5; }
QProgressBar {
  background: rgba(255, 255, 255, 14); border: 0; border-radius: 5px;
  min-height: 9px; max-height: 9px; text-align: center;
}
QTableWidget QProgressBar { min-height: 0; max-height: 200px; margin: 11px 6px; }
QProgressBar::chunk {
  border-radius: 5px;
  background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #DC2626, stop:1 #F97316);
}
QScrollBar:vertical { width: 9px; background: transparent; margin: 3px; }
QScrollBar::handle:vertical { background: rgba(252, 165, 165, 90); border-radius: 4px; min-height: 24px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar:horizontal { height: 9px; background: transparent; margin: 3px; }
QScrollBar::handle:horizontal { background: rgba(252, 165, 165, 90); border-radius: 4px; min-width: 24px; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
QLabel#mutedLabel { color: #A8A29E; }
QLabel#sectionTitle { color: #F5F5F4; font-size: 14px; font-weight: 700; }
QLabel#engineBadge { border-radius: 7px; padding: 3px 7px; font-size: 11px; font-weight: 700; }
QLabel#resumeBadge { color: #34D399; background: rgba(52, 211, 153, 28); border-radius: 8px; padding: 5px 9px; }
QLabel#streamBadge { color: #FBBF24; background: rgba(251, 191, 36, 28); border-radius: 8px; padding: 5px 9px; }
QToolTip { color: #FFF7ED; background: #1C1917; border: 1px solid #7F1D1D; padding: 5px; }
"""

