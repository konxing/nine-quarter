"""前置环境自动安装测试：只验证决策与命令，不真实安装软件。"""
import subprocess

import pytest

from launcher import core


def _completed(stdout="", returncode=0):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout)


def test_python_command_prefers_py_312(monkeypatch):
    monkeypatch.setattr(core.shutil, "which", lambda name: "C:/Windows/py.exe" if name == "py" else None)
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **k: _completed("3.12.10\n"))
    assert core.python_command() == ["C:/Windows/py.exe", "-3.12"]


def test_python_command_rejects_broken_store_stub(monkeypatch):
    monkeypatch.setattr(core.shutil, "which", lambda name: "C:/Windows/python.exe" if name == "python" else None)
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **k: _completed(returncode=1))
    assert core.python_command() is None


def test_node_runtime_ok_requires_major_20(monkeypatch):
    monkeypatch.setattr(core, "node_executable", lambda: "C:/node/node.exe")
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **k: _completed("v20.19.5\n"))
    assert core.node_runtime_ok() is True
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **k: _completed("v18.20.8\n"))
    assert core.node_runtime_ok() is False


def test_merge_path_refreshes_and_deduplicates(monkeypatch):
    monkeypatch.setenv("PATH", "C:\\old")
    assert core.merge_path("C:\\old", "C:\\new", "C:\\old") == "C:\\new;C:\\old"


def test_ensure_prerequisites_installs_only_missing_runtimes(monkeypatch):
    state = {"python": False, "node": False}
    commands = []

    monkeypatch.setattr(core, "refresh_path", lambda: None)
    monkeypatch.setattr(core, "python_runtime_ok", lambda: state["python"])
    monkeypatch.setattr(core, "node_runtime_ok", lambda: state["node"])
    monkeypatch.setattr(core, "winget_executable", lambda: "winget.exe")

    def fake_run_step(cmd, cwd, log, stop=None):
        commands.append(cmd)
        if "Python.Python.3.12" in cmd:
            state["python"] = True
        if "OpenJS.NodeJS.LTS" in cmd:
            state["node"] = True
        return 0

    monkeypatch.setattr(core, "run_step", fake_run_step)
    assert core.ensure_prerequisites(lambda message: None) == 0
    assert len(commands) == 2
    assert "Python.Python.3.12" in commands[0]
    assert "OpenJS.NodeJS.LTS" in commands[1]
    assert "--silent" in commands[0]
    assert "--accept-package-agreements" in commands[0]


def test_ensure_prerequisites_skips_existing_runtimes(monkeypatch):
    monkeypatch.setattr(core, "refresh_path", lambda: None)
    monkeypatch.setattr(core, "python_runtime_ok", lambda: True)
    monkeypatch.setattr(core, "node_runtime_ok", lambda: True)
    monkeypatch.setattr(core, "run_step", lambda *a, **k: pytest.fail("不应安装已存在的环境"))
    assert core.ensure_prerequisites(lambda message: None) == 0


def test_ensure_prerequisites_fails_clearly_without_winget(monkeypatch):
    messages = []
    monkeypatch.setattr(core, "refresh_path", lambda: None)
    monkeypatch.setattr(core, "python_runtime_ok", lambda: False)
    monkeypatch.setattr(core, "node_runtime_ok", lambda: False)
    monkeypatch.setattr(core, "winget_executable", lambda: None)
    monkeypatch.setattr(core, "run_step", lambda *a, **k: pytest.fail("没有 winget 不应启动安装"))
    assert core.ensure_prerequisites(messages.append) == -1
    assert any("winget" in message for message in messages)
    assert any("python.org" in message for message in messages)
    assert any("nodejs.org" in message for message in messages)


def test_create_venv_uses_detected_python_command(monkeypatch):
    captured = {}
    monkeypatch.setattr(core, "python_command", lambda: ["py", "-3.12"])

    def fake_run_step(cmd, cwd, log, stop=None):
        captured["cmd"] = cmd
        return 0

    monkeypatch.setattr(core, "run_step", fake_run_step)
    assert core.create_venv(core.Path("."), lambda message: None) == 0
    assert captured["cmd"] == ["py", "-3.12", "-m", "venv", ".venv"]


def test_detect_reports_prerequisite_fields(tmp_path, monkeypatch):
    root = tmp_path
    monkeypatch.setattr(core, "python_runtime_ok", lambda: True)
    monkeypatch.setattr(core, "node_runtime_ok", lambda: False)
    monkeypatch.setattr(core, "winget_executable", lambda: "winget.exe")
    monkeypatch.setattr(core, "npm_executable", lambda: None)
    status = core.detect(root)
    assert status.python_ok is True
    assert status.node_ok is False
    assert status.winget_ok is True
