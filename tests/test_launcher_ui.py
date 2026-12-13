"""启动器界面测试：只构建窗口并立即隐藏，不启动任何服务。

无显示环境（Tk 不可用）时自动跳过。
"""
import tkinter as tk
from types import SimpleNamespace

import pytest

from launcher import core

try:
    tk.Tk().destroy()
    _TK_OK = True
except Exception:  # noqa: BLE001 - 无显示环境
    _TK_OK = False

pytestmark = pytest.mark.skipif(not _TK_OK, reason="无可用显示环境")


@pytest.fixture
def app(tmp_path, monkeypatch):
    from launcher.app import App
    (tmp_path / "backend").mkdir()
    (tmp_path / "frontend" / "node_modules" / "next").mkdir(parents=True)
    for k in ("AI_BASE_URL", "AI_API_KEY", "AI_MODEL", "ARK_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(App, "refresh_status", lambda self, initial=False: None)
    try:
        a = App(tmp_path)
    except tk.TclError as exc:
        # GitHub Actions Windows 服务会话有时能通过首次 Tk 探测，
        # 但后续创建 Tcl 解释器缺少 tcl_findLibrary。仅针对这种
        # 不完整 Tcl 运行环境跳过；其它 UI 初始化异常继续暴露。
        if "tcl_findLibrary" in str(exc):
            pytest.skip("运行器 Tcl/Tk 安装不完整，无法验证原生窗口")
        raise
    a.withdraw()
    yield a
    a.destroy()


def _status(root, **kw):
    if kw.get("bars") == 0 and "data_ready" not in kw:
        kw["data_ready"] = False
    st = core.Status(root=root, venv_python=root / ".venv" / "Scripts" / "python.exe",
                     python_ok=True, node_ok=True, winget_ok=True,
                     python_deps=True, node_modules=True, npm_ok=True, db_exists=True,
                     frontend_build=True, bars=100, stocks=10,
                     data_ready=True, data_coverage=1.0, data_detail="覆盖率 100%",
                     ai={"configured": True, "model": "ep-1", "key_configured": True,
                         "key_masked": "****1234", "base_url": "https://x", "source": "db"})
    for k, v in kw.items():
        setattr(st, k, v)
    return st


class TestLogFont:
    def test_log_uses_same_chinese_capable_font_as_ui(self, app):
        from launcher.app import FONT

        configured = str(app.log_text.cget("font"))
        assert configured.startswith(f"{{{FONT}}}")

    def test_chinese_log_text_survives_roundtrip(self, app):
        app.log("项目目录：E:\\nine-quarter")
        app._pump()
        assert "项目目录：E:\\nine-quarter" in app.log_text.get("1.0", "end")


class TestVisuals:
    def test_animated_background_is_attached(self, app):
        assert app._background.winfo_manager() == "place"
        assert len(app._background._glows) >= 4

    def test_background_timer_stops_with_app(self, app):
        assert app._background._after_id is not None
        app._background.stop()
        assert app._background._after_id is None

    def test_active_wizard_step_is_highlighted(self, app, tmp_path):
        from launcher.app import CARD, CARD_ALT

        app._apply_status(_status(tmp_path, bars=0), initial=True)
        app._step = 1
        app._render()
        assert len(app._step_rows) == 4
        assert app._step_rows[1].cget("bg") == CARD_ALT
        assert app._step_rows[0].cget("bg") == CARD


class TestScrollablePanels:
    def test_left_panel_is_hosted_in_scrollable_canvas(self, app):
        assert app.panel.master is app._left_canvas
        assert app._left_canvas.cget("yscrollcommand")
        assert app.log_text.cget("yscrollcommand")
        assert app.log_scroll.winfo_manager() == "pack"

    def test_left_wheel_scrolls_when_content_overflows(self, app, monkeypatch):
        calls = []
        monkeypatch.setattr(app._left_canvas, "bbox", lambda *a: (0, 0, 400, 800))
        monkeypatch.setattr(app._left_canvas, "winfo_height", lambda: 300)
        monkeypatch.setattr(app._left_canvas, "yview_scroll",
                            lambda *a: calls.append(a))

        assert app._on_left_wheel(SimpleNamespace(delta=-120)) == "break"
        assert calls == [(1, "units")]
        assert app._on_left_wheel(SimpleNamespace(delta=120)) == "break"
        assert calls[-1] == (-1, "units")

    def test_left_wheel_ignored_when_content_fits(self, app, monkeypatch):
        calls = []
        monkeypatch.setattr(app._left_canvas, "bbox", lambda *a: (0, 0, 400, 200))
        monkeypatch.setattr(app._left_canvas, "winfo_height", lambda: 300)
        monkeypatch.setattr(app._left_canvas, "yview_scroll",
                            lambda *a: calls.append(a))

        assert app._on_left_wheel(SimpleNamespace(delta=-120)) is None
        assert calls == []

    def test_scrollbar_toggles_with_content_height(self, app, monkeypatch):
        monkeypatch.setattr(app._left_canvas, "bbox", lambda *a: (0, 0, 400, 800))
        monkeypatch.setattr(app._left_canvas, "winfo_height", lambda: 300)
        monkeypatch.setattr(app._left_canvas, "winfo_width", lambda: 400)
        app._sync_left_scroll()
        assert app._left_scroll.winfo_manager() == "grid"

        monkeypatch.setattr(app._left_canvas, "bbox", lambda *a: (0, 0, 400, 200))
        app._sync_left_scroll()
        assert app._left_scroll.winfo_manager() == ""

    def test_horizontal_scrollbar_appears_when_content_is_wider(self, app, monkeypatch):
        monkeypatch.setattr(app._left_canvas, "bbox", lambda *a: (0, 0, 700, 200))
        monkeypatch.setattr(app._left_canvas, "winfo_height", lambda: 300)
        monkeypatch.setattr(app._left_canvas, "winfo_width", lambda: 400)
        app._sync_left_scroll()
        assert app._left_hscroll.winfo_manager() == "grid"

        monkeypatch.setattr(app._left_canvas, "bbox", lambda *a: (0, 0, 400, 200))
        app._sync_left_scroll()
        assert app._left_hscroll.winfo_manager() == ""

    def test_all_left_panel_children_receive_wheel_binding(self, app, tmp_path):
        app._apply_status(_status(tmp_path), initial=True)
        app.update()
        assert app.panel.bind("<MouseWheel>")
        for card in app.panel.winfo_children():
            assert card.bind("<MouseWheel>")
            for child in card.winfo_children():
                assert child.bind("<MouseWheel>")


class TestConsoleLayout:
    def test_console_actions_use_two_columns(self, app, tmp_path):
        app._apply_status(_status(tmp_path), initial=True)
        app.update()
        buttons = app._actions_grid.winfo_children()
        assert len(buttons) == 10
        assert all(button.winfo_manager() == "grid" for button in buttons)
        assert {int(button.grid_info()["column"]) for button in buttons} == {0, 1}

    def test_console_actions_fit_high_dpi_left_panel(self, app, tmp_path):
        app.tk.call("tk", "scaling", 2.0)
        app._apply_status(_status(tmp_path), initial=True)
        app.update_idletasks()
        # 左栏在 1040 宽窗口下约 446px，减去滚动条仍需容纳全部按钮。
        assert app.panel.winfo_reqwidth() <= 430


class TestWizard:
    def test_restart_after_backfill_opens_console_without_ai(self, app, tmp_path):
        app._apply_status(_status(tmp_path, bars=0), initial=True)
        assert app._step == 1
        app._apply_status(_status(tmp_path, bars=514924, stocks=5565,
                                  ai={"configured": False, "model": "",
                                      "key_configured": False, "key_masked": "",
                                      "base_url": "", "source": "none"}), initial=True)
        assert app._mode_label.cget("text") == "控制台"

    def test_ready_environment_opens_console_without_ai(self, app, tmp_path):
        """环境和数据就绪后，可以进入控制台并稍后配置 AI。"""
        app._apply_status(_status(tmp_path, ai={"configured": False, "model": "",
                                                "key_configured": False,
                                                "key_masked": "", "base_url": "",
                                                "source": "none"}), initial=True)
        app.update()
        assert app._mode_label.cget("text") == "控制台"

    def test_lands_on_data_step_when_no_bars(self, app, tmp_path):
        app._apply_status(_status(tmp_path, bars=0), initial=True)
        app.update()
        assert app._step == 1

    def test_partial_backfill_stays_on_data_step(self, app, tmp_path):
        status = _status(tmp_path, bars=80, data_ready=False,
                         data_coverage=0.8, data_detail="覆盖率 80%")
        app._apply_status(status, initial=True)
        assert status.needs_setup is True
        assert app._step == 1

    def test_missing_python_returns_to_environment_step(self, app, tmp_path):
        app._apply_status(_status(tmp_path, python_ok=False), initial=True)
        app.update()
        assert app._step == 0

    def test_missing_frontend_build_returns_to_environment_step(self, app, tmp_path):
        app._apply_status(_status(tmp_path, frontend_build=False), initial=True)
        app.update()
        assert app._step == 0

    def test_console_when_everything_ready(self, app, tmp_path):
        app._apply_status(_status(tmp_path), initial=True)
        app.update()
        assert app._mode_label.cget("text") == "控制台"

    def test_wizard_renders_all_steps(self, app, tmp_path):
        st = _status(tmp_path)
        for step in range(4):
            app._step = step
            app._status = st
            app._render()
            app.update()
            assert app.panel.winfo_children()
