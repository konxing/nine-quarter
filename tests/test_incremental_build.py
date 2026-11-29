"""增量构建协调器测试：只使用临时文件与假命令，不执行真实构建。"""
from __future__ import annotations

import builtins
import importlib.util
import json
import os
import shutil
import struct
import subprocess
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
        "frontend_deps": True,
        "build_id": True,
        "exe": True,
        "pyinstaller": True,
        "npm": True,
    }


def test_unchanged_inputs_skip_all_steps(tmp_path):
    state = {"python_deps": "a", "tests": "b", "frontend_deps": "c",
             "frontend_build": "d", "package": "e"}
    hashes = dict(state)
    artifacts = {"venv": True, "frontend_deps": True, "build_id": True, "exe": True}
    assert build.plan_steps(state, hashes, artifacts) == []


def test_changed_frontend_source_only_rebuilds_frontend_and_exe(tmp_path):
    state = {"python_deps": "a", "tests": "b", "frontend_deps": "c",
             "frontend_build": "old", "package": "e"}
    hashes = dict(state, frontend_build="new", package="new")
    artifacts = {"venv": True, "frontend_deps": True, "build_id": True, "exe": True}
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
        ("frontend_deps", ["frontend_deps", "frontend_build", "package"]),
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


def test_fingerprint_is_deterministic_and_uses_relative_identity(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    first = source / "a.txt"
    second = source / "b.txt"
    first.write_bytes(b"alpha")
    second.write_bytes(b"beta")
    monkeypatch.chdir(tmp_path)

    expected = build.fingerprint([source])
    assert build.fingerprint([second, first]) == expected
    assert build.fingerprint([Path("source")]) == expected

    second.write_bytes(b"changed")
    assert build.fingerprint([source]) != expected


def test_fingerprint_detects_rename_without_content_change(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    original = source / "page.tsx"
    original.write_bytes(b"same bytes")
    before = build.fingerprint([source])

    original.rename(source / "renamed.tsx")

    assert build.fingerprint([source]) != before


@pytest.mark.parametrize("empty_exists", [True, False])
def test_fingerprint_detects_empty_file_addition_and_removal(tmp_path, empty_exists):
    source = tmp_path / "source"
    source.mkdir()
    (source / "existing.ts").write_bytes(b"existing")
    empty = source / "empty.ts"
    if empty_exists:
        empty.touch()
    before = build.fingerprint([source])

    if empty_exists:
        empty.unlink()
    else:
        empty.touch()

    assert build.fingerprint([source]) != before


def test_fingerprint_detects_byte_redistribution_across_files(tmp_path):
    first = tmp_path / "a.txt"
    second = tmp_path / "b.txt"
    first.write_bytes(b"ab")
    second.write_bytes(b"c")
    before = build.fingerprint([first, second])

    first.write_bytes(b"a")
    second.write_bytes(b"bc")

    assert build.fingerprint([first, second]) != before


def test_fingerprint_distinguishes_file_and_empty_directory_types(tmp_path):
    entry = tmp_path / "entry"
    entry.touch()
    file_hash = build.fingerprint([entry])
    entry.unlink()
    entry.mkdir()

    assert build.fingerprint([entry]) != file_hash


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
        "frontend/package.json": json.dumps({
            "scripts": {"build": "next build"},
            "dependencies": {"next": "^15.5.4", "react": "^19.1.0", "react-dom": "^19.1.0"},
            "devDependencies": {"typescript": "^5.6.0"},
        }) + "\n",
        "frontend/package-lock.json": json.dumps({
            "lockfileVersion": 3,
            "packages": {
                "": {
                    "dependencies": {"next": "^15.5.4", "react": "^19.1.0", "react-dom": "^19.1.0"},
                    "devDependencies": {"typescript": "^5.6.0"},
                },
                "node_modules/next": {"version": "15.5.4"},
                "node_modules/react": {"version": "19.1.0"},
                "node_modules/react-dom": {"version": "19.1.0"},
                "node_modules/typescript": {"version": "5.6.0"},
            },
        }) + "\n",
        "frontend/next.config.mjs": "export default {}\n",
        "frontend/app/page.tsx": "export default function Page() { return null }\n",
        "frontend/app/icon.ico": "ICON-A",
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


def test_only_generated_launcher_icon_is_excluded(tmp_path):
    _make_project(tmp_path)
    before = build._input_hashes(tmp_path)
    generated = tmp_path / "launcher" / "icon.ico"
    generated.write_bytes(b"generated icon")

    assert build._input_hashes(tmp_path) == before


def test_frontend_app_icon_change_invalidates_frontend_and_package(tmp_path):
    _make_project(tmp_path)
    before = build._input_hashes(tmp_path)
    icon = tmp_path / "frontend" / "app" / "icon.ico"
    icon.write_bytes(b"ICON-B")
    after = build._input_hashes(tmp_path)

    assert before["frontend_build"] != after["frontend_build"]
    assert build.plan_steps(before, after, _artifacts()) == ["frontend_build", "package"]


def _site_packages(root: Path) -> Path:
    return root / ".venv" / "Lib" / "site-packages"


def _install_distribution(
    root: Path,
    name: str,
    version: str = "1.0",
    *,
    module: str | None = None,
    with_module: bool = True,
) -> Path:
    site = _site_packages(root)
    normalized = name.replace("-", "_")
    dist_info = site / f"{normalized}-{version}.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        encoding="utf-8",
    )
    (dist_info / "top_level.txt").write_text(f"{module or normalized}\n", encoding="utf-8")
    module_file = site / (module or normalized) / "__init__.py"
    if with_module:
        module_file.parent.mkdir(parents=True, exist_ok=True)
        module_file.write_text("VALUE = 1\n", encoding="utf-8")
        (dist_info / "RECORD").write_text(
            f"{module_file.relative_to(site).as_posix()},,\n"
            f"{dist_info.name}/METADATA,,\n"
            f"{dist_info.name}/top_level.txt,,\n"
            f"{dist_info.name}/RECORD,,\n",
            encoding="utf-8",
        )
    return module_file


def _install_distributions(root: Path, *names: str) -> None:
    versions = {"pytest": "8.0", "fastapi": "0.110"}
    for name in names:
        module = "dotenv" if name == "python-dotenv" else None
        _install_distribution(root, name, versions.get(name, "1.0"), module=module)


def test_python_dependencies_require_usable_modules_and_satisfied_versions(tmp_path):
    _make_project(tmp_path)
    python = _venv_python(tmp_path)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_bytes(b"fake python")
    _install_distributions(tmp_path, "pytest", "fastapi")

    assert build._artifacts(tmp_path)["python_deps"] is True

    fastapi_module = _site_packages(tmp_path) / "fastapi" / "__init__.py"
    fastapi_module.unlink()
    assert build._artifacts(tmp_path)["python_deps"] is False


def test_python_dependency_rejects_missing_recorded_package_payload(tmp_path):
    _make_project(tmp_path)
    python = _venv_python(tmp_path)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_bytes(b"fake python")
    _install_distributions(tmp_path, "pytest", "fastapi")
    site = _site_packages(tmp_path)
    remaining = site / "fastapi" / "remaining.py"
    remaining.write_text("VALUE = 2\n", encoding="utf-8")
    record = site / "fastapi-0.110.dist-info" / "RECORD"
    record.write_text(
        record.read_text(encoding="utf-8")
        + "fastapi/remaining.py,,\n",
        encoding="utf-8",
    )
    (site / "fastapi" / "__init__.py").unlink()

    assert build._python_dependencies_ready(tmp_path) is False


def test_python_dependency_rejects_any_missing_recorded_module(tmp_path):
    _make_project(tmp_path)
    python = _venv_python(tmp_path)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_bytes(b"fake python")
    _install_distributions(tmp_path, "pytest", "fastapi")
    site = _site_packages(tmp_path)
    remaining = site / "fastapi" / "remaining.py"
    remaining.write_text("VALUE = 2\n", encoding="utf-8")
    record = site / "fastapi-0.110.dist-info" / "RECORD"
    record.write_text(
        record.read_text(encoding="utf-8")
        + "fastapi/remaining.py,,\n",
        encoding="utf-8",
    )
    remaining.unlink()

    assert build._python_dependencies_ready(tmp_path) is False


def test_coordinator_imports_without_packaging_or_pip(tmp_path, monkeypatch):
    source = Path(build.__file__)
    real_import = builtins.__import__

    def without_packaging(name, *args, **kwargs):
        if name == "packaging" or name.startswith("packaging.") or name == "pip" or name.startswith("pip."):
            raise ImportError("blocked packaging and pip")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_packaging)
    spec = importlib.util.spec_from_file_location("isolated_incremental_build", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _make_project(tmp_path)
    python = module._venv_python(tmp_path)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_bytes(b"fake python")

    assert module._requirements(tmp_path) is None
    assert module._artifacts(tmp_path)["python_deps"] is False
    assert "python_deps" in module.plan_steps({}, module._input_hashes(tmp_path), module._artifacts(tmp_path))


def test_missing_pip_is_repaired_before_dependency_install(fake_build, monkeypatch):
    root, commands = fake_build
    assert build.run_build(root) == 0
    commands.clear()
    pip_init = _site_packages(root) / "pip" / "__init__.py"
    pip_init.unlink()
    (root / "requirements.txt").write_text("pytest>=8.0\nfastapi>=0.110\n# changed\n", encoding="utf-8")
    real_runner = build._run_command

    def repair_pip(command, cwd):
        commands.append(([str(part) for part in command], Path(cwd)))
        if command[1:3] == ["-m", "ensurepip"]:
            pip_init.parent.mkdir(parents=True, exist_ok=True)
            pip_init.write_text("VALUE = 1\n", encoding="utf-8")
            return 0
        return real_runner(command, cwd)

    monkeypatch.setattr(build, "_run_command", repair_pip)

    assert build.run_build(root) == 0
    assert commands[0][0][1:3] == ["-m", "ensurepip"]
    assert commands[1][0][1:3] == ["-m", "pip"]


def test_python_dependency_data_files_do_not_count_as_modules(tmp_path):
    _make_project(tmp_path)
    python = _venv_python(tmp_path)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_bytes(b"fake python")
    _install_distribution(tmp_path, "pytest", "8.0", with_module=False)
    _install_distribution(tmp_path, "fastapi", "0.110")
    site = _site_packages(tmp_path)
    data = site / "pytest" / "data.json"
    data.parent.mkdir(parents=True, exist_ok=True)
    data.write_text("{}", encoding="utf-8")
    record = site / "pytest-8.0.dist-info" / "RECORD"
    record.write_text("pytest/data.json,,\n", encoding="utf-8")

    assert build._artifacts(tmp_path)["python_deps"] is False


def test_python_dependency_unsatisfied_version_is_unhealthy(tmp_path):
    _make_project(tmp_path)
    python = _venv_python(tmp_path)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_bytes(b"fake python")
    _install_distribution(tmp_path, "pytest", "7.0")
    _install_distribution(tmp_path, "fastapi", "0.110")

    assert build._artifacts(tmp_path)["python_deps"] is False


def test_python_dependency_metadata_without_module_is_unhealthy(tmp_path):
    _make_project(tmp_path)
    python = _venv_python(tmp_path)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_bytes(b"fake python")
    _install_distribution(tmp_path, "pytest", "8.0", with_module=False)
    _install_distribution(tmp_path, "fastapi", "0.110")

    assert build._artifacts(tmp_path)["python_deps"] is False


@pytest.mark.parametrize("module_content", [None, b""])
def test_pyinstaller_requires_nonempty_module_file(tmp_path, module_content):
    python = _venv_python(tmp_path)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_bytes(b"fake python")
    module = _install_distribution(tmp_path, "pyinstaller", with_module=False)
    if module_content is not None:
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_bytes(module_content)

    assert build._pyinstaller_installed(tmp_path) is False


def test_pyinstaller_rejects_missing_recorded_module_payload(tmp_path):
    python = _venv_python(tmp_path)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_bytes(b"fake python")
    _install_distribution(tmp_path, "pyinstaller", "6.0")
    site = _site_packages(tmp_path)
    remaining = site / "PyInstaller" / "remaining.py"
    remaining.write_text("VALUE = 2\n", encoding="utf-8")
    record = site / "pyinstaller-6.0.dist-info" / "RECORD"
    record.write_text(
        record.read_text(encoding="utf-8") + "PyInstaller/remaining.py,,\n",
        encoding="utf-8",
    )
    remaining.unlink()

    assert build._pyinstaller_installed(tmp_path) is False


def test_pyinstaller_usable_module_is_healthy(tmp_path):
    python = _venv_python(tmp_path)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_bytes(b"fake python")
    _install_distribution(tmp_path, "pyinstaller", "6.0")

    assert build._pyinstaller_installed(tmp_path) is True


def _venv_python(root: Path) -> Path:
    return root / ".venv" / "Scripts" / "python.exe"


def _mock_frontend_probe(monkeypatch, payload, returncode: int = 0):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        stdout = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.CompletedProcess(command, returncode, stdout=stdout, stderr="")

    monkeypatch.setattr(build.shutil, "which", lambda name: "npm.cmd")
    monkeypatch.setattr(build.subprocess, "run", run)
    return calls


def _frontend_artifacts(root: Path) -> dict[str, bool]:
    artifacts = _artifacts()
    observed = build._artifacts(root)
    artifacts["frontend_deps"] = observed["frontend_deps"]
    return artifacts


def test_partial_frontend_tree_invalidates_dependencies_build_and_package(tmp_path, monkeypatch):
    _make_project(tmp_path)
    (tmp_path / "frontend" / "node_modules" / "next").mkdir(parents=True)
    payload = {"dependencies": {"next": {"version": "15.5.4"}}, "problems": ["react missing"]}
    _mock_frontend_probe(monkeypatch, payload, returncode=1)

    artifacts = _frontend_artifacts(tmp_path)

    assert artifacts["frontend_deps"] is False
    assert build.plan_steps(_state(), _state(), artifacts) == [
        "frontend_deps", "frontend_build", "package",
    ]


def test_frontend_health_probe_is_offline_and_checks_direct_dependencies(tmp_path, monkeypatch):
    _make_project(tmp_path)
    (tmp_path / "frontend" / "node_modules" / "next").mkdir(parents=True)
    payload = {"dependencies": {
        "next": {"version": "15.5.4"},
        "react": {"version": "19.1.0"},
        "react-dom": {"version": "19.1.0"},
        "typescript": {"version": "5.6.0"},
    }}
    calls = _mock_frontend_probe(monkeypatch, payload)

    assert _frontend_artifacts(tmp_path)["frontend_deps"] is True
    assert len(calls) == 1
    command, kwargs = calls[0]
    assert command[1:4] == ["ls", "--depth=0", "--json"]
    assert "--offline" in command and "--ignore-scripts" in command
    assert kwargs["capture_output"] is True and kwargs["check"] is False
    assert kwargs["env"]["npm_config_offline"] == "true"


def test_frontend_health_probe_uses_distinct_isolated_configs(tmp_path, monkeypatch):
    _make_project(tmp_path)
    (tmp_path / "frontend" / "node_modules" / "next").mkdir(parents=True)
    payload = {"dependencies": {
        "next": {"version": "15.5.4"},
        "react": {"version": "19.1.0"},
        "react-dom": {"version": "19.1.0"},
        "typescript": {"version": "5.6.0"},
    }}
    calls = _mock_frontend_probe(monkeypatch, payload)

    assert _frontend_artifacts(tmp_path)["frontend_deps"] is True
    environment = calls[0][1]["env"]
    user_config = environment["npm_config_userconfig"]
    global_config = environment["npm_config_globalconfig"]
    assert user_config != global_config
    assert user_config != os.devnull and global_config != os.devnull
    assert Path(user_config).name == "user.npmrc"
    assert Path(global_config).name == "global.npmrc"


def test_frontend_health_rejects_installed_version_different_from_lock(tmp_path, monkeypatch):
    _make_project(tmp_path)
    (tmp_path / "frontend" / "node_modules" / "next").mkdir(parents=True)
    payload = {"dependencies": {
        "next": {"version": "15.5.4"},
        "react": {"version": "19.2.0"},
        "react-dom": {"version": "19.1.0"},
        "typescript": {"version": "5.6.0"},
    }}
    _mock_frontend_probe(monkeypatch, payload)

    assert _frontend_artifacts(tmp_path)["frontend_deps"] is False


def test_real_offline_npm_ls_probe_accepts_complete_temp_tree(tmp_path):
    npm = shutil.which(build._npm_name())
    if os.name != "nt" or npm is None:
        pytest.skip("real offline npm regression requires Windows and npm")
    _make_project(tmp_path)
    frontend = tmp_path / "frontend"
    for name, version in {
        "next": "15.5.4", "react": "19.1.0", "react-dom": "19.1.0", "typescript": "5.6.0",
    }.items():
        package = frontend / "node_modules" / name / "package.json"
        package.parent.mkdir(parents=True, exist_ok=True)
        package.write_text(json.dumps({"name": name, "version": version}), encoding="utf-8")

    assert build._frontend_dependencies_installed(frontend) is True


def test_real_offline_npm_ls_probe_rejects_lock_version_mismatch(tmp_path):
    npm = shutil.which(build._npm_name())
    if os.name != "nt" or npm is None:
        pytest.skip("real offline npm regression requires Windows and npm")
    _make_project(tmp_path)
    frontend = tmp_path / "frontend"
    for name, version in {
        "next": "15.5.4", "react": "19.1.0", "react-dom": "19.1.0", "typescript": "5.6.0",
    }.items():
        package = frontend / "node_modules" / name / "package.json"
        package.parent.mkdir(parents=True, exist_ok=True)
        package.write_text(json.dumps({"name": name, "version": version}), encoding="utf-8")
    lock_path = frontend / "package-lock.json"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock["packages"]["node_modules/react"]["version"] = "19.2.0"
    lock_path.write_text(json.dumps(lock), encoding="utf-8")

    assert build._frontend_dependencies_installed(frontend) is False


@pytest.mark.parametrize(
    ("payload", "returncode"),
    [
        ("not json", 0),
        ({"dependencies": {"next": {"version": "15.5.4"}}}, 0),
        ({"dependencies": {
            "next": {"version": "15.5.4"}, "react": {"version": "19.1.0"},
            "react-dom": {"version": "19.1.0"}, "typescript": {"version": "5.6.0"},
        }}, 1),
    ],
)
def test_invalid_frontend_probe_is_unhealthy(tmp_path, monkeypatch, payload, returncode):
    _make_project(tmp_path)
    (tmp_path / "frontend" / "node_modules" / "next").mkdir(parents=True)
    _mock_frontend_probe(monkeypatch, payload, returncode)

    assert _frontend_artifacts(tmp_path)["frontend_deps"] is False


def _install_frontend_dependencies(root: Path) -> None:
    lock = json.loads((root / "frontend" / "package-lock.json").read_text(encoding="utf-8"))
    for name in ("next", "react", "react-dom", "typescript"):
        version = lock["packages"][f"node_modules/{name}"]["version"]
        package = root / "frontend" / "node_modules" / name / "package.json"
        package.parent.mkdir(parents=True, exist_ok=True)
        package.write_text(json.dumps({"name": name, "version": version}), encoding="utf-8")


def _write_fake_exe(root: Path) -> None:
    image = bytearray(1024)
    image[:2] = b"MZ"
    image[0x3C:0x40] = (64).to_bytes(4, "little")
    image[64:68] = b"PE\0\0"
    image[68:70] = (0x8664).to_bytes(2, "little")
    image[70:72] = (1).to_bytes(2, "little")
    struct.pack_into("<H", image, 86, 2)  # executable image
    image[84:86] = (0xE0).to_bytes(2, "little")
    image[88:90] = (0x20B).to_bytes(2, "little")
    struct.pack_into("<I", image, 104, 0x1000)  # entry point RVA
    struct.pack_into("<I", image, 120, 0x1000)  # section alignment
    struct.pack_into("<I", image, 124, 0x200)  # file alignment
    struct.pack_into("<I", image, 144, 0x2000)  # image size
    struct.pack_into("<I", image, 148, 0x200)  # headers size
    struct.pack_into("<H", image, 156, 2)  # Windows GUI subsystem
    section = 64 + 24 + 0xE0
    image[section:section + 8] = b".text\0\0\0"
    struct.pack_into("<IIII", image, section + 8, 512, 0x1000, 512, 512)
    struct.pack_into("<I", image, section + 36, 0x60000020)
    image[512:516] = b"\xC3\x90\x90\x90"
    (root / "nine-quarter.exe").write_bytes(image)


def _write_header_only_exe(root: Path) -> None:
    image = bytearray(512)
    image[:2] = b"MZ"
    image[0x3C:0x40] = (64).to_bytes(4, "little")
    image[64:68] = b"PE\0\0"
    image[68:70] = (0x8664).to_bytes(2, "little")
    image[70:72] = (1).to_bytes(2, "little")
    struct.pack_into("<H", image, 86, 2)  # executable image
    image[84:86] = (0xE0).to_bytes(2, "little")
    image[88:90] = (0x20B).to_bytes(2, "little")
    (root / "nine-quarter.exe").write_bytes(image)


@pytest.mark.parametrize(
    ("offset", "format", "value"),
    [
        (104, "<I", 0),  # no entry point
        (144, "<I", 0),  # no image size
        (156, "<H", 0),  # unknown subsystem
        (312 + 16, "<I", 0),  # no executable section payload
        (312 + 36, "<I", 0x40000000),  # initialized data, not executable
        (312 + 8, "<I", 0),  # no virtual section payload
    ],
)
def test_non_loadable_pe_fixture_is_rejected(tmp_path, offset, format, value):
    _write_fake_exe(tmp_path)
    executable = tmp_path / "nine-quarter.exe"
    image = bytearray(executable.read_bytes())
    struct.pack_into(format, image, offset, value)
    executable.write_bytes(image)

    assert build._valid_executable(executable) is False


def test_loadable_pe_with_multiple_sections_is_accepted(tmp_path):
    _write_fake_exe(tmp_path)
    executable = tmp_path / "nine-quarter.exe"
    image = bytearray(executable.read_bytes())
    struct.pack_into("<H", image, 70, 2)
    image[352:392] = image[312:352]
    struct.pack_into("<I", image, 144, 0x4000)
    struct.pack_into("<I", image, 352 + 12, 0x3000)
    executable.write_bytes(image)

    assert build._valid_executable(executable) is True


def test_pe_rejects_invalid_bounds_in_later_section(tmp_path):
    _write_fake_exe(tmp_path)
    executable = tmp_path / "nine-quarter.exe"
    image = bytearray(executable.read_bytes())
    struct.pack_into("<H", image, 70, 2)
    image[352:392] = image[312:352]
    struct.pack_into("<I", image, 352 + 16, len(image) + 1)
    executable.write_bytes(image)

    assert build._valid_executable(executable) is False


def test_header_only_pe_fixture_is_rejected(tmp_path):
    _write_header_only_exe(tmp_path)

    assert build._valid_executable(tmp_path / "nine-quarter.exe") is False


def test_structurally_loadable_pe_fixture_is_accepted(tmp_path):
    _write_fake_exe(tmp_path)

    assert build._valid_executable(tmp_path / "nine-quarter.exe") is True


def _fake_command_runner(commands: list[tuple[list[str], Path]], root: Path):
    def run(command: list[str], cwd: Path) -> int:
        command = [str(part) for part in command]
        commands.append((command, Path(cwd)))
        if "venv" in command:
            python = _venv_python(root)
            python.parent.mkdir(parents=True, exist_ok=True)
            python.write_bytes(b"fake python")
            pip_init = _site_packages(root) / "pip" / "__init__.py"
            pip_init.parent.mkdir(parents=True, exist_ok=True)
            pip_init.write_text("VALUE = 1\n", encoding="utf-8")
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
            _install_frontend_dependencies(root)
        elif command[1:] == ["run", "build"]:
            output = root / "frontend" / ".next"
            output.mkdir(parents=True, exist_ok=True)
            (output / "BUILD_ID").write_text("test-build\n", encoding="utf-8")
        elif command[1:] == ["build_exe.py"]:
            (root / "launcher" / "icon.ico").write_bytes(b"generated icon")
            _write_fake_exe(root)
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

    def probe_frontend(command, **kwargs):
        assert command[1:4] == ["ls", "--depth=0", "--json"]
        manifest = json.loads((tmp_path / "frontend" / "package.json").read_text(encoding="utf-8"))
        dependencies = {}
        missing = False
        for section in ("dependencies", "devDependencies"):
            for name in manifest.get(section, {}):
                package = tmp_path / "frontend" / "node_modules" / name / "package.json"
                if package.is_file():
                    dependencies[name] = json.loads(package.read_text(encoding="utf-8"))
                else:
                    missing = True
        payload = {"dependencies": dependencies}
        if missing:
            payload["problems"] = ["missing direct dependency"]
        return subprocess.CompletedProcess(
            command, 1 if missing else 0, stdout=json.dumps(payload), stderr="",
        )

    monkeypatch.setattr(build.subprocess, "run", probe_frontend)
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


def _valid_state_payload() -> dict:
    return {
        "version": 1,
        "steps": {
            "tests": {"sha256": "a" * 64, "success_at": "2026-11-29T12:00:00+00:00"},
        },
    }


@pytest.mark.parametrize(
    "payload",
    [
        {"version": 2, "steps": {}},
        {"version": True, "steps": {}},
        {"version": 1, "steps": {}, "extra": True},
        {"version": 1, "steps": []},
        {"version": 1, "steps": {"unknown": {"sha256": "a" * 64, "success_at": "2026-11-29T12:00:00Z"}}},
        {"version": 1, "steps": {"tests": []}},
        {"version": 1, "steps": {"tests": {"sha256": "abc", "success_at": "2026-11-29T12:00:00Z"}}},
        {"version": 1, "steps": {"tests": {"sha256": "g" * 64, "success_at": "2026-11-29T12:00:00Z"}}},
        {"version": 1, "steps": {"tests": {"sha256": 1, "success_at": "2026-11-29T12:00:00Z"}}},
        {"version": 1, "steps": {"tests": {"sha256": "a" * 64, "success_at": "not-a-timestamp"}}},
        {"version": 1, "steps": {"tests": {"sha256": "a" * 64, "success_at": "2026-11-29T12:00:00"}}},
        {"version": 1, "steps": {"tests": {"sha256": "a" * 64, "success_at": ""}}},
        {"version": 1, "steps": {"tests": {"sha256": "a" * 64, "success_at": 1}}},
        {"version": 1, "steps": {"tests": {"sha256": "a" * 64}}},
        {"version": 1, "steps": {"tests": {"sha256": "a" * 64, "success_at": "2026-11-29T12:00:00Z", "extra": True}}},
    ],
)
def test_structurally_corrupt_state_is_rejected(tmp_path, payload):
    (tmp_path / build.STATE_FILE).write_text(json.dumps(payload), encoding="utf-8")

    state, hashes, valid = build._load_state(tmp_path)

    assert valid is False
    assert state == build._empty_state()
    assert hashes == {}


@pytest.mark.parametrize("timestamp", ["2026-11-29T12:00:00Z", "2026-11-29T20:00:00+08:00"])
def test_valid_state_accepts_timezone_aware_timestamps(tmp_path, timestamp):
    payload = _valid_state_payload()
    payload["steps"]["tests"]["success_at"] = timestamp
    (tmp_path / build.STATE_FILE).write_text(json.dumps(payload), encoding="utf-8")

    state, hashes, valid = build._load_state(tmp_path)

    assert valid is True
    assert state == payload
    assert hashes == {"tests": "a" * 64}


def test_invalid_success_timestamp_forces_full_rebuild(fake_build, capsys):
    root, commands = fake_build
    assert build.run_build(root) == 0
    commands.clear()
    state_path = root / build.STATE_FILE
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    payload["steps"]["tests"]["success_at"] = "not-a-timestamp"
    state_path.write_text(json.dumps(payload), encoding="utf-8")

    assert build.run_build(root) == 0
    assert "state" in capsys.readouterr().err.lower()
    assert len(commands) == 5
    assert commands[0][0][1:] == ["-m", "pip", "install", "-r", "requirements.txt"]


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


@pytest.mark.parametrize("content", [b"", b" \n\t"])
def test_empty_build_id_is_rebuilt_before_execution(fake_build, content):
    root, commands = fake_build
    assert build.run_build(root) == 0
    commands.clear()
    (root / "frontend" / ".next" / "BUILD_ID").write_bytes(content)

    assert build.run_build(root) == 0
    assert [command[1:] for command, _ in commands] == [
        ["run", "build"], ["build_exe.py"],
    ]


@pytest.mark.parametrize("content", [b"", b"MZ", b"MZ" + b"\0" * 60])
def test_empty_or_truncated_exe_is_rebuilt_before_execution(fake_build, content):
    root, commands = fake_build
    assert build.run_build(root) == 0
    commands.clear()
    (root / "nine-quarter.exe").write_bytes(content)

    assert build.run_build(root) == 0
    assert [command[1:] for command, _ in commands] == [["build_exe.py"]]


def test_zero_exit_python_install_without_modules_is_not_success(fake_build, monkeypatch, capsys):
    root, commands = fake_build
    python = _venv_python(root)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_bytes(b"fake python")
    pip_init = _site_packages(root) / "pip" / "__init__.py"
    pip_init.parent.mkdir(parents=True, exist_ok=True)
    pip_init.write_text("VALUE = 1\n", encoding="utf-8")
    real_runner = build._run_command

    def no_output(command, cwd):
        commands.append(([str(part) for part in command], Path(cwd)))
        if command[1:3] == ["-m", "pip"] and "-r" in command:
            return 0
        return real_runner(command, cwd)

    monkeypatch.setattr(build, "_run_command", no_output)

    assert build.run_build(root) != 0
    assert len(commands) == 1
    assert not (root / build.STATE_FILE).exists()
    assert "completed successfully" not in capsys.readouterr().out.lower()


def test_zero_exit_npm_ci_with_incomplete_tree_is_not_success(fake_build, monkeypatch):
    root, commands = fake_build
    assert build.run_build(root) == 0
    commands.clear()
    (root / "frontend" / "node_modules" / "react" / "package.json").unlink()
    real_runner = build._run_command

    def no_install(command, cwd):
        commands.append(([str(part) for part in command], Path(cwd)))
        if command[1:] == ["ci"]:
            return 0
        return real_runner(command, cwd)

    monkeypatch.setattr(build, "_run_command", no_install)

    assert build.run_build(root) != 0
    assert len(commands) == 1
    state = json.loads((root / build.STATE_FILE).read_text(encoding="utf-8"))
    assert not {"frontend_deps", "frontend_build", "package"} & set(state["steps"])


@pytest.mark.parametrize("content", [None, b"", b" \n"])
def test_zero_exit_frontend_build_without_valid_build_id_is_not_success(
    fake_build, monkeypatch, content,
):
    root, commands = fake_build
    assert build.run_build(root) == 0
    commands.clear()
    build_id = root / "frontend" / ".next" / "BUILD_ID"
    build_id.unlink()
    real_runner = build._run_command

    def no_output(command, cwd):
        commands.append(([str(part) for part in command], Path(cwd)))
        if command[1:] == ["run", "build"]:
            if content is not None:
                build_id.parent.mkdir(parents=True, exist_ok=True)
                build_id.write_bytes(content)
            return 0
        return real_runner(command, cwd)

    monkeypatch.setattr(build, "_run_command", no_output)

    assert build.run_build(root) != 0
    assert len(commands) == 1
    state = json.loads((root / build.STATE_FILE).read_text(encoding="utf-8"))
    assert "frontend_build" not in state["steps"]
    assert "package" not in state["steps"]


def test_changed_frontend_no_op_build_cannot_cache_stale_artifact(fake_build, monkeypatch):
    root, commands = fake_build
    assert build.run_build(root) == 0
    commands.clear()
    page = root / "frontend" / "app" / "page.tsx"
    page.write_text("export default function Page() { return <main>changed</main> }\n", encoding="utf-8")
    build_id = root / "frontend" / ".next" / "BUILD_ID"
    old_artifact = build_id.read_bytes()
    real_runner = build._run_command

    def no_frontend_output(command, cwd):
        commands.append(([str(part) for part in command], Path(cwd)))
        if command[1:] == ["run", "build"]:
            return 0
        return real_runner(command, cwd)

    monkeypatch.setattr(build, "_run_command", no_frontend_output)

    assert build.run_build(root) != 0
    assert [command[1:] for command, _ in commands] == [["run", "build"]]
    assert not build_id.exists()
    state = json.loads((root / build.STATE_FILE).read_text(encoding="utf-8"))
    assert not {"frontend_build", "package"} & set(state["steps"])
    assert old_artifact == b"test-build\r\n"


def test_changed_package_no_op_build_cannot_cache_stale_exe(fake_build, monkeypatch):
    root, commands = fake_build
    assert build.run_build(root) == 0
    commands.clear()
    (root / "build_exe.py").write_text("print('changed package')\n", encoding="utf-8")
    executable = root / "nine-quarter.exe"
    old_artifact = executable.read_bytes()

    def no_package_output(command, cwd):
        commands.append(([str(part) for part in command], Path(cwd)))
        return 0

    monkeypatch.setattr(build, "_run_command", no_package_output)

    assert build.run_build(root) != 0
    assert [command[1:] for command, _ in commands] == [["build_exe.py"]]
    assert not executable.exists()
    state = json.loads((root / build.STATE_FILE).read_text(encoding="utf-8"))
    assert "package" not in state["steps"]
    assert old_artifact != b""


def test_zero_exit_npm_ci_cannot_cache_lock_mismatch(fake_build, monkeypatch):
    root, commands = fake_build
    assert build.run_build(root) == 0
    commands.clear()
    lock_path = root / "frontend" / "package-lock.json"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock["packages"]["node_modules/react"]["version"] = "19.2.0"
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    real_runner = build._run_command

    def no_install(command, cwd):
        commands.append(([str(part) for part in command], Path(cwd)))
        if command[1:] == ["ci"]:
            return 0
        return real_runner(command, cwd)

    monkeypatch.setattr(build, "_run_command", no_install)

    assert build.run_build(root) != 0
    assert [command[1:] for command, _ in commands] == [["ci"]]
    state = json.loads((root / build.STATE_FILE).read_text(encoding="utf-8"))
    assert not {"frontend_deps", "frontend_build", "package"} & set(state["steps"])


def test_zero_exit_pyinstaller_install_without_module_is_not_success(fake_build, monkeypatch):
    root, commands = fake_build
    assert build.run_build(root) == 0
    commands.clear()
    (_site_packages(root) / "PyInstaller" / "__init__.py").unlink()
    (root / "nine-quarter.exe").unlink()
    real_runner = build._run_command

    def no_install(command, cwd):
        commands.append(([str(part) for part in command], Path(cwd)))
        if command[1:3] == ["-m", "pip"] and "pyinstaller" in command:
            return 0
        return real_runner(command, cwd)

    monkeypatch.setattr(build, "_run_command", no_install)

    assert build.run_build(root) != 0
    assert len(commands) == 1
    state = json.loads((root / build.STATE_FILE).read_text(encoding="utf-8"))
    assert "package" not in state["steps"]


def test_zero_exit_package_without_exe_is_not_success(fake_build, monkeypatch, capsys):
    root, commands = fake_build
    assert build.run_build(root) == 0
    capsys.readouterr()
    commands.clear()
    (root / "nine-quarter.exe").unlink()

    def no_output(command, cwd):
        commands.append(([str(part) for part in command], Path(cwd)))
        return 0

    monkeypatch.setattr(build, "_run_command", no_output)

    assert build.run_build(root) != 0
    assert len(commands) == 1
    state = json.loads((root / build.STATE_FILE).read_text(encoding="utf-8"))
    assert "package" not in state["steps"]
    assert "completed successfully" not in capsys.readouterr().out.lower()


def test_zero_exit_venv_creation_with_empty_python_is_not_success(tmp_path, monkeypatch):
    def create_empty(command, cwd):
        python = _venv_python(tmp_path)
        python.parent.mkdir(parents=True, exist_ok=True)
        python.write_bytes(b"")
        return 0

    monkeypatch.setattr(build, "_run_command", create_empty)

    assert build._ensure_venv(tmp_path) != 0


def test_state_write_failure_returns_error_without_success_state(fake_build, monkeypatch):
    root, commands = fake_build
    python = _venv_python(root)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_bytes(b"fake python")

    def fail_replace(source, destination):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(build.os, "replace", fail_replace)
    assert build.run_build(root) == 1
    assert len(commands) == 1
    assert not (root / ".build-state.json").exists()
    assert not list(root.glob(".build-state.json.*.tmp"))
