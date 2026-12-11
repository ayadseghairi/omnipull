"""Live per-range contribution-grid visualizer."""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QToolTip, QWidget

from omnipull.core.i18n import I18nManager


@dataclass
class ChunkState:
    status: str = "pending"
    received: int = 0
    total: int = 0
    speed: float = 0.0
    verified: bool = False


class ChunkCommitGrid(QWidget):
    """Paint a compact grid where each cell represents one transfer range."""

    COLORS = {
        "pending": QColor(255, 255, 255, 15),
        "connecting": QColor("#7F1D1D"),
        "downloading": QColor("#F97316"),
        "completed": QColor("#EF4444"),
        "failed": QColor("#991B1B"),
        "paused": QColor("#A8A29E"),
    }

    def __init__(
        self,
        chunks: int = 16,
        parent: QWidget | None = None,
        i18n: I18nManager | None = None,
    ) -> None:
        super().__init__(parent)
        self.i18n = i18n or I18nManager()
        self._states = [ChunkState() for _ in range(max(16, min(32, chunks)))]
        self._cell_rects: list[QRectF] = []
        self._hover_index = -1
        self._pulse = False
        self.setMouseTracking(True)
        self.setMinimumSize(178, 52)
        self.setMaximumHeight(76)
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(480)
        self._pulse_timer.timeout.connect(self._toggle_pulse)
        self._pulse_timer.start()

    @property
    def chunk_count(self) -> int:
        return len(self._states)

    def reset(self, chunks: int | None = None) -> None:
        count = self.chunk_count if chunks is None else max(16, min(32, chunks))
        self._states = [ChunkState() for _ in range(count)]
        self.update()

    def update_chunk(
        self,
        index: int,
        status: str,
        *,
        received: int = 0,
        total: int = 0,
        speed: float = 0.0,
        verified: bool = False,
    ) -> None:
        if not 0 <= index < self.chunk_count:
            return
        if status not in self.COLORS:
            raise ValueError(f"Unknown chunk state: {status}")
        self._states[index] = ChunkState(status, max(0, received), max(0, total), max(0.0, speed), verified)
        self.update()

    def set_chunk_map(self, states: list[dict]) -> None:
        self.reset(max(16, min(32, len(states) or 16)))
        for index, state in enumerate(states[: self.chunk_count]):
            self.update_chunk(
                index,
                state.get("status", "pending"),
                received=int(state.get("received", 0)),
                total=int(state.get("total", 0)),
                speed=float(state.get("speed", 0.0)),
                verified=bool(state.get("verified", False)),
            )

    def _toggle_pulse(self) -> None:
        self._pulse = not self._pulse
        if any(state.status == "downloading" for state in self._states):
            self.update()

    def _cell_geometry(self) -> tuple[float, float, float, float]:
        columns = min(16, self.chunk_count)
        rows = (self.chunk_count + columns - 1) // columns
        gap = 5.0
        cell = min(14.0, (self.width() - 12 - (columns - 1) * gap) / columns)
        total_width = columns * cell + (columns - 1) * gap
        total_height = rows * cell + (rows - 1) * gap
        start_x = max(6.0, (self.width() - total_width) / 2)
        start_y = max(5.0, (self.height() - total_height) / 2)
        return start_x, start_y, cell, gap

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._cell_rects.clear()
        start_x, start_y, cell, gap = self._cell_geometry()
        columns = min(16, self.chunk_count)
        for index, state in enumerate(self._states):
            row, column = divmod(index, columns)
            rect = QRectF(start_x + column * (cell + gap), start_y + row * (cell + gap), cell, cell)
            self._cell_rects.append(rect)
            color = QColor(self.COLORS[state.status])
            if state.status == "completed" and state.verified and index % 2:
                color = QColor("#FCA5A5")
            if state.status == "downloading" and self._pulse:
                color = QColor("#FDBA74")
            if index == self._hover_index:
                painter.setPen(QPen(QColor("#FFF7ED"), 1.2))
            else:
                painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawRoundedRect(rect, 3.0, 3.0)
            if state.status == "downloading":
                painter.setPen(QPen(QColor(249, 115, 22, 100), 3))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(rect.adjusted(-1, -1, 1, 1), 4.0, 4.0)
        painter.end()

    def mouseMoveEvent(self, event) -> None:
        position = event.position()
        hover_index = next(
            (index for index, rect in enumerate(self._cell_rects) if rect.contains(position)),
            -1,
        )
        if hover_index != self._hover_index:
            self._hover_index = hover_index
            self.update()
        if hover_index >= 0:
            state = self._states[hover_index]
            percent = state.received * 100 / state.total if state.total else 0
            speed = state.speed / (1024 * 1024)
            status = self.i18n.t("states.verified" if state.verified else f"states.{state.status}")
            message = self.i18n.t(
                "chunk_grid.tooltip",
                index=hover_index + 1,
                percent=percent,
                speed=speed,
                status=status,
            )
            QToolTip.showText(event.globalPosition().toPoint(), message, self)
        else:
            QToolTip.hideText()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:
        self._hover_index = -1
        self.update()
        super().leaveEvent(event)

