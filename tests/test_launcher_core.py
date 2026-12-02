"""启动器核心逻辑测试：环境检测、AI 配置读写、连通测试、命令流式执行。

不触网、不真装依赖：子进程用当前解释器执行无害命令，网络用假响应替换。
"""
import datetime as dt
import json
import socket
import sqlite3
import sys
import threading
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from launcher import core


@pytest.fixture
def root(tmp_path):
    (tmp_path / "backend").mkdir()
    (tmp_path / "frontend").mkdir()
    return tmp_path


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _seed_data_db(root, have=10, indices=("sh.000001", "sh.000300", "sz.399006")):
    db = root / "data" / "nine-quarter.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    db.unlink(missing_ok=True)
    c = sqlite3.connect(db)
    c.executescript(
        "CREATE TABLE stocks(code TEXT,type TEXT,status TEXT);"
        "CREATE TABLE daily_bars(code TEXT,date TEXT,close REAL);"
        "CREATE TABLE index_bars(code TEXT,date TEXT,close REAL);"
        "CREATE TABLE trade_calendar(date TEXT,is_trading_day INTEGER);"
        "CREATE TABLE app_settings(key TEXT PRIMARY KEY,value TEXT,updated_at TEXT);"
        "INSERT INTO trade_calendar VALUES ('2026-11-10',1);")
    c.executemany("INSERT INTO stocks VALUES (?, '1', '1')",
                  [(f"sh.{600000+i}",) for i in range(10)])
    c.executemany("INSERT INTO daily_bars VALUES (?, '2026-11-10', 10)",
                  [(f"sh.{600000+i}",) for i in range(have)])
    c.executemany("INSERT INTO index_bars VALUES (?, '2026-11-10', 4000)",
                  [(code,) for code in indices])
    c.commit()
    c.close()
    return db


class TestDetect:
    def test_empty_project_reports_missing_everything(self, root, monkeypatch):
        for k in ("AI_BASE_URL", "AI_API_KEY", "AI_MODEL", "ARK_API_KEY"):
            monkeypatch.delenv(k, raising=False)
        st = core.detect(root)
        assert st.venv_python is None
        assert st.python_deps is False
        assert st.node_modules is False
        assert st.db_exists is False
        assert st.bars == 0
        assert st.ai["key_configured"] is False
        assert st.needs_setup is True

    def test_node_modules_detected(self, root):
        (root / "frontend" / "node_modules" / "next").mkdir(parents=True)
        assert core.detect(root).node_modules is True

    def test_frontend_production_build_detected(self, root):
        build = root / "frontend" / ".next" / "BUILD_ID"
        build.parent.mkdir(parents=True)
        build.write_text("test-build", encoding="utf-8")
        core.write_frontend_build_stamp(root)
        assert core.frontend_built(root) is True
        assert core.detect(root).frontend_build is True

    def test_frontend_source_change_invalidates_build(self, root):
        build = root / "frontend" / ".next" / "BUILD_ID"
        build.parent.mkdir(parents=True)
        build.write_text("test-build", encoding="utf-8")
        page = root / "frontend" / "app" / "page.tsx"
        page.parent.mkdir(parents=True)
        page.write_text("old", encoding="utf-8")
        core.write_frontend_build_stamp(root)
        assert core.frontend_built(root) is True

        page.write_text("new", encoding="utf-8")
        assert core.frontend_built(root) is False
        assert core.detect(root).frontend_build is False

    def test_version_change_invalidates_frontend_build(self, root):
        build = root / "frontend" / ".next" / "BUILD_ID"
        build.parent.mkdir(parents=True)
        build.write_text("test-build", encoding="utf-8")
        (root / "VERSION").write_text("3.1.0", encoding="utf-8")
        core.write_frontend_build_stamp(root)
        assert core.frontend_built(root) is True
        (root / "VERSION").write_text("3.2.0", encoding="utf-8")
        assert core.frontend_built(root) is False

    def test_missing_frontend_build_requires_setup(self, root, monkeypatch):
        monkeypatch.setattr(core, "python_deps_ok", lambda py: True)
        monkeypatch.setattr(core, "npm_executable", lambda: "npm.cmd")
        (root / "frontend" / "node_modules" / "next").mkdir(parents=True)
        db = root / "data" / "nine-quarter.db"
        db.parent.mkdir()
        c = sqlite3.connect(db)
        c.executescript(
            "CREATE TABLE daily_bars(code TEXT,date TEXT);"
            "CREATE TABLE stocks(code TEXT);"
            "CREATE TABLE app_settings(key TEXT PRIMARY KEY,value TEXT,updated_at TEXT);"
            "INSERT INTO daily_bars VALUES ('sh.600000','2026-11-10');"
            "INSERT INTO stocks VALUES ('sh.600000');"
            "INSERT INTO app_settings VALUES ('ai_base_url','https://x','now');"
            "INSERT INTO app_settings VALUES ('ai_api_key','sk-test','now');"
            "INSERT INTO app_settings VALUES ('ai_model','ep-1','now');")
        c.commit()
        c.close()
        st = core.detect(root)
        assert st.frontend_build is False
        assert st.needs_setup is True

    def test_npm_missing_is_reported(self, root, monkeypatch):
        monkeypatch.setattr(core, "npm_executable", lambda: None)
        assert core.detect(root).npm_ok is False

    def test_npm_present_is_reported(self, root, monkeypatch):
        monkeypatch.setattr(core, "npm_executable", lambda: "C:/node/npm.cmd")
        assert core.detect(root).npm_ok is True

    def test_db_counts_read(self, root):
        db = root / "data" / "nine-quarter.db"
        db.parent.mkdir()
        c = sqlite3.connect(db)
        c.executescript(
            "CREATE TABLE daily_bars(code TEXT, date TEXT);"
            "CREATE TABLE stocks(code TEXT);"
            "CREATE TABLE app_settings(key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);")
        c.executemany("INSERT INTO daily_bars VALUES (?,?)",
                      [("sh.600000", "2026-11-09"), ("sh.600001", "2026-11-09")])
        c.execute("INSERT INTO stocks VALUES ('sh.600000')")
        c.commit()
        c.close()
        st = core.detect(root)
        assert st.db_exists is True
        assert st.bars == 2
        assert st.stocks == 1

    def test_data_ready_requires_full_coverage_and_indices(self, root):
        db = _seed_data_db(root, have=10)
        state = core.data_readiness(db)
        assert state["ready"] is True
        assert state["coverage"] == 1.0
        assert state["missing_indices"] == []

        db = _seed_data_db(root, have=8)
        state = core.data_readiness(db)
        assert state["ready"] is False
        assert state["coverage"] == pytest.approx(0.8)
        assert "80" in state["detail"]

        db = _seed_data_db(root, have=10, indices=("sh.000001", "sh.000300"))
        state = core.data_readiness(db)
        assert state["ready"] is False
        assert state["missing_indices"] == ["sz.399006"]

    def test_stale_latest_day_is_not_ready(self, root):
        db = _seed_data_db(root, have=10)
        c = sqlite3.connect(db)
        c.execute("UPDATE daily_bars SET date='2026-11-09'")
        c.execute("UPDATE index_bars SET date='2026-11-09'")
        c.commit()
        c.close()
        state = core.data_readiness(db)
        assert state["ready"] is False
        assert "交易日" in state["detail"]

    def _seed_calendar_readiness(self, root, bar_date, trading_days):
        db = _seed_data_db(root, have=10)
        c = sqlite3.connect(db)
        c.execute("UPDATE daily_bars SET date=?", (bar_date,))
        c.execute("UPDATE index_bars SET date=?", (bar_date,))
        c.executemany("INSERT OR REPLACE INTO trade_calendar VALUES (?,1)",
                      [(day,) for day in trading_days])
        c.commit()
        c.close()
        return db

    def test_monday_before_open_expects_friday_not_monday(self, root):
        # 2026-11-30 01:50 北京时间：周一尚未开盘，最近已完成交易日是周五。
        now = dt.datetime(2026, 11, 30, 1, 50, tzinfo=ZoneInfo("Asia/Shanghai"))
        db = self._seed_calendar_readiness(
            root, "2026-11-27", ["2026-11-27", "2026-11-30"])
        state = core.data_readiness(db, now=now)
        assert state["expected_date"] == "2026-11-27"
        assert state["ready"] is True

    def test_monday_with_same_day_bars_still_checks_friday(self, root):
        now = dt.datetime(2026, 11, 30, 17, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        db = self._seed_calendar_readiness(
            root, "2026-11-27", ["2026-11-27", "2026-11-30"])
        with sqlite3.connect(db) as conn:
            conn.execute("INSERT INTO daily_bars VALUES ('sh.600000', '2026-11-30', 10)")

        state = core.data_readiness(db, now=now)
        assert state["latest_date"] == state["expected_date"] == "2026-11-27"
        assert state["ready"] is True

    def test_tuesday_requires_completed_monday_data(self, root):
        db = self._seed_calendar_readiness(
            root, "2026-11-27", ["2026-11-27", "2026-11-30"])
        tuesday = dt.datetime(2026, 12, 1, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        state = core.data_readiness(db, now=tuesday)
        assert state["expected_date"] == "2026-11-30"
        assert state["ready"] is False
        assert "2026-11-30" in state["detail"]

        c = sqlite3.connect(db)
        c.execute("UPDATE daily_bars SET date='2026-11-30'")
        c.execute("UPDATE index_bars SET date='2026-11-30'")
        c.commit()
        c.close()
        assert core.data_readiness(db, now=tuesday)["ready"] is True

    def test_weekend_expects_friday(self, root):
        db = self._seed_calendar_readiness(
            root, "2026-11-27", ["2026-11-27", "2026-11-30"])
        sunday = dt.datetime(2026, 11, 29, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        state = core.data_readiness(db, now=sunday)
        assert state["expected_date"] == "2026-11-27"
        assert state["ready"] is True

    def test_detect_reports_data_readiness(self, root):
        _seed_data_db(root, have=8)
        status = core.detect(root)
        assert status.bars == 8
        assert status.data_ready is False
        assert status.data_coverage == pytest.approx(0.8)

    def test_backfill_refuses_to_finish_with_incomplete_data(self, root, monkeypatch):
        db = _seed_data_db(root, have=8)
        messages = []
        monkeypatch.setattr(core, "venv_python", lambda root: Path("python.exe"))
        monkeypatch.setattr(core, "run_step", lambda *a, **k: 0)
        assert core.backfill_data(root, messages.append) == -1
        assert any("覆盖率" in message for message in messages)
        assert core.data_readiness(db)["ready"] is False

    def test_backfill_finishes_only_when_data_is_ready(self, root, monkeypatch):
        _seed_data_db(root, have=10)
        messages = []
        monkeypatch.setattr(core, "venv_python", lambda root: Path("python.exe"))
        monkeypatch.setattr(core, "run_step", lambda *a, **k: 0)
        assert core.backfill_data(root, messages.append) == 0
        assert any("数据校验通过" in message for message in messages)

    def test_run_intraday_invokes_intraday_cli(self, root, monkeypatch):
        calls = []
        monkeypatch.setattr(core, "venv_python", lambda root: Path("python.exe"))

        def fake(cmd, cwd, log, stop=None):
            calls.append(cmd)
            return 0

        monkeypatch.setattr(core, "run_step", fake)
        assert core.run_intraday(root, lambda m: None) == 0
        assert calls[0][1:] == ["-m", "backend.cli", "intraday"]

    def test_run_gap_audit_invokes_gaps_cli(self, root, monkeypatch):
        calls = []
        monkeypatch.setattr(core, "venv_python", lambda root: Path("python.exe"))
        monkeypatch.setattr(core, "run_step",
                            lambda cmd, cwd, log, stop=None: calls.append(cmd) or 0)
        assert core.run_gap_audit(root, lambda m: None) == 0
        assert calls[0][1:] == ["-m", "backend.cli", "gaps", "--days", "60"]

    def test_port_open_false_when_nothing_listening(self):
        assert core.port_open(_free_port()) is False


class TestAIConfig:
    def test_dotenv_paths_and_ai_settings_are_read(self, root, monkeypatch):
        for k in ("DB_PATH", "AI_BASE_URL", "AI_API_KEY", "AI_MODEL", "ARK_API_KEY"):
            monkeypatch.delenv(k, raising=False)
        db = root / "custom" / "alt.db"
        db.parent.mkdir()
        (root / ".env").write_text(
            f"DB_PATH={db}\nAI_BASE_URL=https://example.test/v1\n"
            "AI_API_KEY=sk-dotenv-123456\nAI_MODEL=ep-dotenv\n",
            encoding="utf-8")
        assert core.env_value(root, "DB_PATH") == str(db)
        assert core.db_path(root) == db
        ai = core.read_ai_config(root)
        assert ai["base_url"] == "https://example.test/v1"
        assert ai["model"] == "ep-dotenv"
        assert ai["key_configured"] is True
        assert ai["source"] == "env"

    def test_process_env_wins_over_dotenv(self, root, monkeypatch):
        (root / ".env").write_text("DB_PATH=from-dotenv.db\n", encoding="utf-8")
        monkeypatch.setenv("DB_PATH", "from-process.db")
        assert core.env_value(root, "DB_PATH") == "from-process.db"

    def test_save_then_read_masked(self, root, monkeypatch):
        for k in ("AI_BASE_URL", "AI_API_KEY", "AI_MODEL", "ARK_API_KEY"):
            monkeypatch.delenv(k, raising=False)
        core.save_ai_config(root, "https://api.example.com/v1/", "ep-1", "sk-1234567890")
        ai = core.read_ai_config(root)
        assert ai["base_url"] == "https://api.example.com/v1"
        assert ai["model"] == "ep-1"
        assert ai["key_configured"] is True
        assert ai["key_masked"] == "****7890"
        assert ai["source"] == "db"

    def test_blank_key_keeps_previous(self, root, monkeypatch):
        for k in ("AI_BASE_URL", "AI_API_KEY", "AI_MODEL", "ARK_API_KEY"):
            monkeypatch.delenv(k, raising=False)
        core.save_ai_config(root, "https://api.example.com", "ep-1", "sk-firstkey123")
        core.save_ai_config(root, "https://api.example.com", "ep-2", "")
        ai = core.read_ai_config(root)
        assert ai["model"] == "ep-2"
        assert ai["key_configured"] is True

    def test_env_fallback_when_no_db_value(self, root, monkeypatch):
        monkeypatch.delenv("AI_BASE_URL", raising=False)
        monkeypatch.delenv("AI_API_KEY", raising=False)
        monkeypatch.setenv("AI_MODEL", "ep-env")
        monkeypatch.setenv("ARK_API_KEY", "sk-envkey9999")
        ai = core.read_ai_config(root)
        assert ai["base_url"] == "https://ark.cn-beijing.volces.com/api/v3"
        assert ai["model"] == "ep-env"
        assert ai["key_configured"] is True
        assert ai["source"] == "env"

    def test_probe_success(self, monkeypatch):
        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(
                    {"choices": [{"message": {"content": "OK"}}]}).encode()

        monkeypatch.setattr(core.urllib.request, "urlopen", lambda *a, **k: FakeResp())
        ok, msg = core.probe_ai("https://api.example.com", "sk-x", "ep-1")
        assert ok is True
        assert "OK" in msg

    def test_probe_http_error_reported(self, monkeypatch):
        import urllib.error

        def _raise(*a, **k):
            raise urllib.error.HTTPError(
                "https://api.example.com", 401, "Unauthorized", {}, None)

        monkeypatch.setattr(core.urllib.request, "urlopen", _raise)
        ok, msg = core.probe_ai("https://api.example.com", "sk-x", "ep-1")
        assert ok is False
        assert "401" in msg

    def test_probe_requires_complete_config(self):
        ok, msg = core.probe_ai("", "", "")
        assert ok is False
        assert msg


class TestChildOutputEncoding:
    def test_decode_utf8_and_windows_gbk_child_output(self):
        assert core.decode_child_output("中文测试".encode("utf-8")) == "中文测试"
        assert core.decode_child_output("中文测试".encode("gbk")) == "中文测试"

    def test_run_step_decodes_windows_python_chinese_output(self, tmp_path):
        lines = []
        rc = core.run_step(
            [sys.executable, "-c", "print('中文测试')"], tmp_path, lines.append)
        assert rc == 0
        assert lines == ["中文测试"]

    def test_python_child_receives_utf8_io_encoding(self, tmp_path):
        lines = []
        rc = core.run_step(
            [sys.executable, "-c",
             "import os; print(os.environ.get('PYTHONIOENCODING', ''))"],
            tmp_path, lines.append)
        assert rc == 0
        assert lines == ["utf-8"]


class TestRunStep:
    def test_streams_output_and_returns_code(self, tmp_path):
        lines = []
        code = core.run_step(
            [sys.executable, "-c", "print('hello'); print('world')"],
            cwd=tmp_path, log=lines.append)
        assert code == 0
        assert "hello" in lines and "world" in lines

    def test_nonzero_exit_propagates(self, tmp_path):
        code = core.run_step([sys.executable, "-c", "raise SystemExit(3)"],
                             cwd=tmp_path, log=lambda s: None)
        assert code == 3

    def test_stop_event_terminates_long_task(self, tmp_path):
        stop = threading.Event()
        lines = []

        def _log(s):
            lines.append(s)
            stop.set()

        t0 = time.time()
        code = core.run_step(
            [sys.executable, "-u", "-c",
             "import time; print('start', flush=True); time.sleep(30)"],
            cwd=tmp_path, log=_log, stop=stop)
        assert time.time() - t0 < 15
        assert code != 0
        assert "start" in lines

    def test_missing_executable_returns_error(self, tmp_path):
        lines = []
        code = core.run_step([str(tmp_path / "nope.exe")], cwd=tmp_path,
                             log=lines.append)
        assert code != 0
        assert lines


class TestProcessWiring:
    def test_backend_command_uses_venv_python(self, root, monkeypatch):
        captured = {}

        class FakePopen:
            def __init__(self, cmd, **kw):
                captured["cmd"] = cmd
                captured["kw"] = kw
                self.pid = 4321

            def poll(self):
                return None

        monkeypatch.setattr(core.subprocess, "Popen", FakePopen)
        py = root / ".venv" / "Scripts" / "python.exe"
        py.parent.mkdir(parents=True)
        py.write_text("")
        core.start_backend(root, log_path=root / "b.log")
        assert captured["cmd"][0] == str(py)
        assert captured["cmd"][1:4] == ["-m", "backend.cli", "serve"]
        assert captured["kw"]["cwd"] == str(root)

    def test_build_frontend_runs_production_build(self, root, monkeypatch):
        captured = {}

        def fake_run_step(cmd, cwd, log, stop=None):
            captured["cmd"] = cmd
            captured["cwd"] = cwd
            return 0

        monkeypatch.setattr(core, "run_step", fake_run_step)
        monkeypatch.setattr(core, "npm_executable", lambda: "C:/node/npm.cmd")
        assert core.build_frontend(root, lambda message: None) == 0
        assert captured["cmd"] == ["C:/node/npm.cmd", "run", "build"]
        assert captured["cwd"] == root / "frontend"
        assert (root / "frontend" / ".next" / "nine-quarter-source.sha256").is_file()

    def test_frontend_command_runs_production_server(self, root, monkeypatch):
        captured = {}

        class FakePopen:
            def __init__(self, cmd, **kw):
                captured["cmd"] = cmd
                captured["kw"] = kw
                self.pid = 5678

            def poll(self):
                return None

        build = root / "frontend" / ".next" / "BUILD_ID"
        build.parent.mkdir(parents=True)
        build.write_text("build", encoding="utf-8")
        core.write_frontend_build_stamp(root)
        monkeypatch.setattr(core.subprocess, "Popen", FakePopen)
        monkeypatch.setattr(core.shutil, "which", lambda name: "C:/node/npm.cmd")
        core.start_frontend(root, log_path=root / "f.log")
        assert captured["cmd"][0].endswith("npm.cmd")
        assert captured["cmd"][1:] == ["run", "start"]
        assert captured["kw"]["cwd"] == str(root / "frontend")

    def test_frontend_start_requires_production_build(self, root):
        with pytest.raises(RuntimeError, match="BUILD_ID"):
            core.start_frontend(root, log_path=root / "f.log")

    def test_frontend_start_rejects_stale_build(self, root):
        build = root / "frontend" / ".next" / "BUILD_ID"
        build.parent.mkdir(parents=True)
        build.write_text("build", encoding="utf-8")
        (root / "frontend" / "app").mkdir()
        page = root / "frontend" / "app" / "page.tsx"
        page.write_text("old", encoding="utf-8")
        core.write_frontend_build_stamp(root)
        page.write_text("new", encoding="utf-8")
        with pytest.raises(RuntimeError, match="已过期"):
            core.start_frontend(root, log_path=root / "f.log")


class TestPrepareEnvironment:
    def _venv(self, root):
        return root / ".venv" / "Scripts" / "python.exe"

    def test_ready_environment_skips_installs_and_build(self, root, monkeypatch):
        (root / "frontend" / "node_modules" / "next").mkdir(parents=True)
        build = root / "frontend" / ".next" / "BUILD_ID"
        build.parent.mkdir(parents=True)
        build.write_text("build", encoding="utf-8")
        core.write_frontend_build_stamp(root)

        calls = []
        logs = []
        monkeypatch.setattr(core, "ensure_prerequisites", lambda log, stop=None: 0)
        monkeypatch.setattr(core, "venv_python", lambda path: self._venv(root))
        monkeypatch.setattr(core, "python_deps_ok", lambda py: True)
        for name in ("create_venv", "install_python_deps",
                     "install_node_deps", "build_frontend"):
            monkeypatch.setattr(
                core, name,
                lambda *a, _name=name, **k: calls.append(_name) or 0)

        assert core.prepare_environment(root, logs.append) == 0
        assert calls == []
        text = "\n".join(logs)
        assert "后端依赖已就绪，跳过安装" in text
        assert "前端依赖已就绪，跳过安装" in text
        assert "前端构建已是最新，跳过构建" in text

    def test_missing_dependencies_are_installed_in_order(self, root, monkeypatch):
        calls = []
        monkeypatch.setattr(core, "ensure_prerequisites", lambda log, stop=None: 0)
        monkeypatch.setattr(core, "venv_python", lambda path: self._venv(root))
        monkeypatch.setattr(core, "python_deps_ok", lambda py: False)
        monkeypatch.setattr(core, "frontend_built", lambda path: False)
        for name in ("install_python_deps", "install_node_deps", "build_frontend"):
            monkeypatch.setattr(
                core, name,
                lambda *a, _name=name, **k: calls.append(_name) or 0)

        assert core.prepare_environment(root, lambda _msg: None) == 0
        assert calls == ["install_python_deps", "install_node_deps", "build_frontend"]

    def test_missing_venv_is_created_before_dependency_check(self, root, monkeypatch):
        calls = []
        states = iter([None, self._venv(root)])
        monkeypatch.setattr(core, "ensure_prerequisites", lambda log, stop=None: 0)
        monkeypatch.setattr(core, "venv_python", lambda path: next(states))
        monkeypatch.setattr(core, "create_venv",
                            lambda *a, **k: calls.append("create_venv") or 0)
        monkeypatch.setattr(core, "python_deps_ok",
                            lambda py: calls.append("check_deps") or True)
        (root / "frontend" / "node_modules" / "next").mkdir(parents=True)
        monkeypatch.setattr(core, "frontend_built", lambda path: True)

        assert core.prepare_environment(root, lambda _msg: None) == 0
        assert calls == ["create_venv", "check_deps"]

    def test_install_failure_stops_before_frontend_steps(self, root, monkeypatch):
        calls = []
        monkeypatch.setattr(core, "ensure_prerequisites", lambda log, stop=None: 0)
        monkeypatch.setattr(core, "venv_python", lambda path: self._venv(root))
        monkeypatch.setattr(core, "python_deps_ok", lambda py: False)
        monkeypatch.setattr(core, "install_python_deps",
                            lambda *a, **k: calls.append("pip") or -1)
        monkeypatch.setattr(core, "install_node_deps",
                            lambda *a, **k: calls.append("npm") or 0)
        monkeypatch.setattr(core, "build_frontend",
                            lambda *a, **k: calls.append("build") or 0)

        assert core.prepare_environment(root, lambda _msg: None) == -1
        assert calls == ["pip"]


class TestReadiness:
    def test_wait_ready_rejects_foreign_backend(self, monkeypatch):
        monkeypatch.setattr(core, "http_json", lambda *a, **k: {"name": "other-service"})
        ok, message = core.wait_until_ready(Path("."), timeout=0.1)
        assert not ok
        assert "8000" in message and "nine-quarter" in message

    def test_wait_ready_accepts_healthy_services(self, monkeypatch):
        monkeypatch.setattr(
            core, "http_json",
            lambda *a, **k: {"name": "nine-quarter", "ready": True})
        monkeypatch.setattr(core, "url_ok", lambda *a, **k: True)
        ok, message = core.wait_until_ready(Path("."), timeout=0.1)
        assert ok, message

    def test_wait_ready_reports_child_exit(self, monkeypatch):
        class Exited:
            def poll(self):
                return 1

        monkeypatch.setattr(core, "http_json", lambda *a, **k: {})
        ok, message = core.wait_until_ready(
            Path("."), backend_proc=Exited(), timeout=0.1)
        assert not ok
        assert "后端" in message and "logs/launcher-backend.log" in message
