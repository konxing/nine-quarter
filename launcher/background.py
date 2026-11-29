"""Low-cost animated Tk background: drifting glows, grid, and particles."""
from __future__ import annotations

import math
import tkinter as tk


class AnimatedBackground(tk.Canvas):
    """A full-window canvas that stays behind all launcher widgets."""

    BG = "#080f1a"
    GLOW_COLORS = ("#0d2340", "#12314a", "#171f46", "#102b3c")
    GRID_COLOR = "#122036"
    PARTICLE_COLORS = ("#1b3d5d", "#24506b", "#2a3d68")

    def __init__(self, master, **kwargs):
        super().__init__(master, bg=self.BG, highlightthickness=0, bd=0, **kwargs)
        self._frame = 0
        self._after_id: str | None = None
        self._glows: list[int] = []
        self._grid_lines: list[int] = []
        self._particles: list[int] = []
        self._build_items()
        self._after_id = self.after(80, self._animate)

    def _build_items(self) -> None:
        for color in self.GLOW_COLORS:
            self._glows.append(self.create_oval(0, 0, 1, 1, fill=color, outline=""))
        for x in range(-80, 2601, 80):
            self._grid_lines.append(self.create_line(
                x, -80, x, 1600, fill=self.GRID_COLOR, width=1))
        for y in range(-80, 1601, 80):
            self._grid_lines.append(self.create_line(
                -80, y, 2600, y, fill=self.GRID_COLOR, width=1))
        for i in range(16):
            color = self.PARTICLE_COLORS[i % len(self.PARTICLE_COLORS)]
            self._particles.append(self.create_oval(
                0, 0, 2, 2, fill=color, outline=""))

    def _draw_frame(self) -> None:
        width = max(self.winfo_width(), 2)
        height = max(self.winfo_height(), 2)
        phase = self._frame * 0.035
        bases = (
            (0.12, 0.20, 0.42, 0.58),
            (0.82, 0.24, 0.46, 0.64),
            (0.28, 0.92, 0.50, 0.56),
            (0.92, 0.88, 0.40, 0.52),
        )
        for i, (item, (nx, ny, rx, ry)) in enumerate(zip(self._glows, bases)):
            cx = width * (nx + math.sin(phase + i * 1.7) * 0.035)
            cy = height * (ny + math.cos(phase * 0.8 + i * 1.3) * 0.045)
            self.coords(item, cx - width * rx, cy - height * ry,
                        cx + width * rx, cy + height * ry)
        for i, item in enumerate(self._particles):
            nx = (i * 0.173 + 0.07) % 1.0
            ny = (i * 0.287 + 0.11) % 1.0
            x = width * (nx + math.sin(phase + i) * 0.006)
            y = height * (ny + math.cos(phase * 0.7 + i) * 0.008)
            size = 1 + (i % 2)
            self.coords(item, x - size, y - size, x + size, y + size)

    def _animate(self) -> None:
        self._after_id = None
        if not self.winfo_exists():
            return
        if self.winfo_viewable():
            self._frame += 1
            self._draw_frame()
        self._after_id = self.after(80, self._animate)

    def stop(self) -> None:
        if self._after_id is not None:
            self.after_cancel(self._after_id)
            self._after_id = None

    def destroy(self) -> None:
        self.stop()
        super().destroy()
