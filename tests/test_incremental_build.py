"""增量构建协调器测试：只使用临时文件与假命令，不执行真实构建。"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

from scripts import incremental_build as build


STEPS = ["python_deps", "tests", "frontend_deps", "frontend_build", "package"]


def _state() -> dict[str, str]:
    return {step: f"old-{step}" for step in STEPS}


def _artifacts() -> dict[str, bool]:
    return {
        "venv": True,
        "python_deps": True,
        "next": True,
        "build_id": True,
        "exe": True,
        "pyinstaller": True,
        "npm": True,
    }


def test_unchanged_inputs_skip_all_steps(tmp_path):
    state = {"python_deps": "a", "tests": "b", "frontend_deps": "c",
             "frontend_build": "d", "package": "e"}
    hashes = dict(state)
    artifacts = {"venv": True, "next": True, "build_id": True, "exe": True}
    assert build.plan_steps(state, hashes, artifacts) == []


def test_changed_frontend_source_only_rebuilds_frontend_and_exe(tmp_path):
    state = {"python_deps": "a", "tests": "b", "frontend_deps": "c",
             "frontend_build": "old", "package": "e"}
    hashes = dict(state, frontend_build="new", package="new")
    artifacts = {"venv": True, "next": True, "build_id": True, "exe": True}
    assert build.plan_steps(state, hashes, artifacts) == ["frontend_build", "package"]


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        ("python_deps", ["python_deps", "tests", "package"]),
        ("tests", ["tests", "package"]),
        ("frontend_deps", ["frontend_deps", "frontend_build", "package"]),
        ("frontend_build", ["frontend_build", "package"]),
        ("package", ["package"]),
    ],
)
def test_changed_hash_invalidates_only_its_dependents(changed, expected):
    state = _state()
    hashes = dict(state)
    hashes[changed] = "new"
    assert build.plan_steps(state, hashes, _artifacts()) == expected


@pytest.mark.parametrize(
    ("missing", "expected"),
    [
        ("venv", ["python_deps", "tests", "package"]),
        ("python_deps", ["python_deps", "tests", "package"]),
        ("next", ["frontend_deps", "frontend_build", "package"]),
        ("npm", ["frontend_deps", "frontend_build", "package"]),
        ("build_id", ["frontend_build", "package"]),
        ("exe", ["package"]),
        ("pyinstaller", ["package"]),
    ],
)
def test_missing_artifact_or_dependency_reruns_required_steps(missing, expected):
    artifacts = _artifacts()
    artifacts[missing] = False
    assert build.plan_steps(_state(), _state(), artifacts) == expected


def test_force_reruns_all_steps_in_dependency_order():
    assert build.plan_steps(_state(), _state(), _artifacts(), force=True) == STEPS


def test_missing_success_state_never_counts_as_unchanged():
    assert build.plan_steps({}, _state(), _artifacts()) == STEPS


def test_fingerprint_hashes_sorted_file_contents(tmp_path):
    first = tmp_path / "a.txt"
    second = tmp_path / "b.txt"
    first.write_bytes(b"alpha")
    second.write_bytes(b"beta")

    expected = hashlib.sha256(b"alphabeta").hexdigest()
    assert build.fingerprint([second, first]) == expected
    assert build.fingerprint([first, second]) == expected

    second.write_bytes(b"changed")
    assert build.fingerprint([first, second]) != expected


def test_fingerprint_recurses_and_ignores_python_caches(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "app.py").write_text("print('app')\n", encoding="utf-8")
    before = build.fingerprint([source])

    cache = source / "__pycache__"
    cache.mkdir()
    (cache / "app.pyc").write_bytes(b"generated")
    (source / "app.pyc").write_bytes(b"generated")

    assert build.fingerprint([source]) == before


def _make_project(root: Path) -> None:
    files = {
        "requirements.txt": "pytest>=8.0\nfastapi>=0.110\n",
        "VERSION": "3.1.0\n",
        "backend/app.py": "VALUE = 1\n",
        "launcher/__init__.py": "",
        "launcher/main.py": "VALUE = 1\n",
        "launcher_entry.py": "from launcher.main import main\n",
        "build_exe.py": "print('package')\n",
        "tests/test_app.py": "def test_ok():\n    assert True\n",
        "frontend/package.json": '{"scripts": {"build": "next build"}}\n',
        "frontend/package-lock.json": '{"lockfileVersion": 3}\n',
        "frontend/next.config.mjs": "export default {}\n",
        "frontend/app/page.tsx": "export default function Page() { return null }\n",
        "frontend/components/card.tsx": "export function Card() { return null }\n",
        "frontend/lib/value.ts": "export const value = 1\n",
    }
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


@pytest.mark.parametrize(
    ("changed", "invalidated"),
    [
        ("requirements.txt", {"python_deps", "tests"}),
        ("VERSION", {"tests", "frontend_build", "package"}),
        ("backend/app.py", {"tests"}),
        ("launcher/main.py", {"tests", "package"}),
        ("launcher_entry.py", {"package"}),
        ("build_exe.py", {"package"}),
        ("frontend/package.json", {"frontend_deps"}),
        ("frontend/package-lock.json", {"frontend_deps", "frontend_build"}),
        ("frontend/next.config.mjs", {"frontend_build"}),
        ("frontend/app/page.tsx", {"frontend_build"}),
        ("frontend/components/card.tsx", {"frontend_build"}),
        ("frontend/lib/value.ts", {"frontend_build"}),
    ],
)
def test_input_groups_match_design(tmp_path, changed, invalidated):
    _make_project(tmp_path)
    before = build._input_hashes(tmp_path)
    path = tmp_path / changed
    path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    after = build._input_hashes(tmp_path)

    assert {step for step in STEPS if before[step] != after[step]} == invalidated


def _site_packages(root: Path) -> Path:
    return root / ".venv" / "Lib" / "site-packages"


def _install_distributions(root: Path, *names: str) -> None:
    site = _site_packages(root)
    for name in names:
        normalized = name.replace("-", "_")
        dist_info = site / f"{normalized}-1.0.dist-info"
        dist_info.mkdir(parents=True, exist_ok=True)
        (dist_info / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n",
            encoding="utf-8",
        )


def _venv_python(root: Path) -> Path:
    return root / ".venv" / "Scripts" / "python.exe"


def _fake_command_runner(commands: list[tuple[list[str], Path]], root: Path):
    def run(command: list[str], cwd: Path) -> int:
        command = [str(part) for part in command]
        commands.append((command, Path(cwd)))
        if "venv" in command:
            python = _venv_python(root)
            python.parent.mkdir(parents=True, exist_ok=True)
            python.write_bytes(b"")
        elif command[1:3] == ["-m", "pip"]:
            if "-r" in command:
                _install_distributions(root, "pytest", "fastapi")
            elif "pyinstaller" in command:
                _install_distributions(root, "pyinstaller")
        elif "pytest" in command:
            cache = root / "backend" / "__pycache__"
            cache.mkdir(parents=True, exist_ok=True)
            (cache / "app.pyc").write_bytes(b"generated by tests")
        elif command[1:] == ["ci"]:
            (root / "frontend" / "node_modules" / "next").mkdir(parents=True, exist_ok=True)
        elif command[1:] == ["run", "build"]:
            output = root / "frontend" / ".next"
            output.mkdir(parents=True, exist_ok=True)
            (output / "BUILD_ID").write_text("test-build\n", encoding="utf-8")
        elif command[1:] == ["build_exe.py"]:
            (root / "launcher" / "icon.ico").write_bytes(b"generated icon")
            (root / "nine-quarter.exe").write_bytes(b"test exe")
        return 0

    return run


@pytest.fixture
def fake_build(tmp_path, monkeypatch):
    _make_project(tmp_path)
    commands: list[tuple[list[str], Path]] = []
    monkeypatch.setattr(
        build.shutil,
        "which",
        lambda name: "npm.cmd" if name == "npm.cmd" else None,
    )
    monkeypatch.setattr(build, "_run_command", _fake_command_runner(commands, tmp_path))
    return tmp_path, commands


def test_two_consecutive_builds_execute_once_then_skip(fake_build):
    root, commands = fake_build

    assert build.run_build(root) == 0
    assert len(commands) == 7
    assert "venv" in commands[0][0]
    assert commands[1][0][1:] == ["-m", "pip", "install", "-r", "requirements.txt"]
    assert commands[2][0][1:] == ["-m", "pytest", "tests/", "-q"]
    assert commands[3][0][0] == "npm.cmd" and commands[3][0][1:] == ["ci"]
    assert commands[4][0][0] == "npm.cmd" and commands[4][0][1:] == ["run", "build"]
    assert commands[5][0][1:] == ["-m", "pip", "install", "pyinstaller"]
    assert commands[6][0][1:] == ["build_exe.py"]
    assert commands[-1][0][0] == str(_venv_python(root))

    state = json.loads((root / ".build-state.json").read_text(encoding="utf-8"))
    assert set(state["steps"]) == set(STEPS)
    assert all(entry["success_at"] for entry in state["steps"].values())

    commands.clear()
    assert build.run_build(root) == 0
    assert commands == []


def test_failed_test_does_not_record_success_and_is_retried(fake_build, monkeypatch):
    root, commands = fake_build
    assert build.run_build(root) == 0
    commands.clear()

    backend = root / "backend" / "app.py"
    backend.write_text("VALUE = 2\n", encoding="utf-8")
    real_runner = build._run_command
    should_fail = True

    def fail_once(command, cwd):
        if should_fail and "pytest" in command:
            commands.append(([str(part) for part in command], Path(cwd)))
            return 9
        return real_runner(command, cwd)

    monkeypatch.setattr(build, "_run_command", fail_once)
    assert build.run_build(root) == 9
    state = json.loads((root / ".build-state.json").read_text(encoding="utf-8"))
    assert "tests" not in state["steps"]
    assert "package" not in state["steps"]
    assert "python_deps" in state["steps"]

    commands.clear()
    should_fail = False
    assert build.run_build(root) == 0
    assert len(commands) == 2
    assert "pytest" in commands[0][0]
    assert commands[1][0][1:] == ["build_exe.py"]


def test_missing_frontend_artifact_rebuilds_frontend_and_exe_only(fake_build):
    root, commands = fake_build
    assert build.run_build(root) == 0
    commands.clear()
    (root / "frontend" / ".next" / "BUILD_ID").unlink()

    assert build.run_build(root) == 0
    assert len(commands) == 2
    assert commands[0][0][0] == "npm.cmd" and commands[0][0][1:] == ["run", "build"]
    assert commands[1][0][1:] == ["build_exe.py"]


def test_force_reruns_steps_but_not_missing_pyinstaller_install(fake_build):
    root, commands = fake_build
    assert build.run_build(root) == 0
    commands.clear()

    assert build.run_build(root, force=True) == 0
    assert len(commands) == 5
    assert commands[0][0][1:] == ["-m", "pip", "install", "-r", "requirements.txt"]
    assert commands[1][0][1:] == ["-m", "pytest", "tests/", "-q"]
    assert commands[2][0][0] == "npm.cmd" and commands[2][0][1:] == ["ci"]
    assert commands[3][0][0] == "npm.cmd" and commands[3][0][1:] == ["run", "build"]
    assert commands[4][0][1:] == ["build_exe.py"]


def test_corrupt_state_triggers_full_rebuild(fake_build, capsys):
    root, commands = fake_build
    assert build.run_build(root) == 0
    commands.clear()
    (root / ".build-state.json").write_text("{broken", encoding="utf-8")

    assert build.run_build(root) == 0
    assert "state" in capsys.readouterr().err.lower()
    assert len(commands) == 5
    assert commands[0][0][1:] == ["-m", "pip", "install", "-r", "requirements.txt"]
    state = json.loads((root / ".build-state.json").read_text(encoding="utf-8"))
    assert set(state["steps"]) == set(STEPS)


def test_state_write_failure_returns_error_without_success_state(fake_build, monkeypatch):
    root, commands = fake_build
    python = _venv_python(root)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_bytes(b"")

    def fail_replace(source, destination):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(build.os, "replace", fail_replace)
    assert build.run_build(root) == 1
    assert len(commands) == 1
    assert not (root / ".build-state.json").exists()
    assert not list(root.glob(".build-state.json.*.tmp"))
