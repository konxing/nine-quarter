"""动态背景组件测试：只验证结构、运动与定时器生命周期。"""
import tkinter as tk

import pytest


@pytest.fixture
def root():
    try:
        window = tk.Tk()
    except tk.TclError:
        pytest.skip("无可用显示环境")
    window.geometry("420x300")
    yield window
    window.destroy()


@pytest.fixture
def background(root):
    from launcher.background import AnimatedBackground

    canvas = AnimatedBackground(root)
    canvas.place(x=0, y=0, relwidth=1, relheight=1)
    root.update()
    yield canvas
    canvas.stop()


def test_background_has_layered_glows_grid_and_particles(background):
    assert len(background._glows) >= 4
    assert len(background._grid_lines) >= 4
    assert len(background._particles) >= 10


def test_draw_frame_moves_glows(background):
    before = [background.coords(item) for item in background._glows]
    background._frame += 1
    background._draw_frame()
    after = [background.coords(item) for item in background._glows]
    assert after != before


def test_stop_cancels_pending_animation(background):
    assert background._after_id is not None
    background.stop()
    assert background._after_id is None


def test_animation_frame_reschedules(background):
    background.stop()
    background._animate()
    assert background._after_id is not None
    background.stop()
