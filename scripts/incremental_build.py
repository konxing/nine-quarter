"""Incremental build coordinator for the Windows two-step startup.

build.bat keeps the prerequisite bootstrap and virtual-environment setup, then
runs this module with the project's Python.  Only changed or incomplete steps
are executed; successful step hashes and timestamps are stored atomically in
.build-state.json.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

def _packaging_api():
    """Load requirement/version helpers only when health probing needs them."""
    try:
        from packaging.requirements import InvalidRequirement, Requirement
        from packaging.utils import canonicalize_name
        from packaging.version import InvalidVersion, Version
    except ImportError:
        try:
            from pip._vendor.packaging.requirements import InvalidRequirement, Requirement
            from pip._vendor.packaging.utils import canonicalize_name
            from pip._vendor.packaging.version import InvalidVersion, Version
        except ImportError:
            return None
    return InvalidRequirement, Requirement, canonicalize_name, InvalidVersion, Version


STEPS = ["python_deps", "tests", "frontend_deps", "frontend_build", "package"]
STATE_FILE = ".build-state.json"
STATE_VERSION = 1
_GENERATED_DIRS = {"__pycache__", ".pytest_cache", "node_modules", ".next"}


def _absolute(path: Path) -> Path:
    return Path(os.path.abspath(path))


def _hash_field(digest, value: bytes) -> None:
    digest.update(struct.pack(">Q", len(value)))
    digest.update(value)


def fingerprint(paths: list[Path], *, excluded: set[Path] | None = None) -> str:
    """Hash canonical relative identity, entry type, length, and content records."""
    if not paths:
        return hashlib.sha256().hexdigest()
    absolute_paths = [_absolute(Path(path)) for path in paths]
    if len(absolute_paths) == 1:
        path = absolute_paths[0]
        base = path if path.is_dir() else path.parent
    else:
        base = Path(os.path.commonpath([str(path) for path in absolute_paths]))
        if base in absolute_paths and base.is_file():
            base = base.parent
    exclusions = {os.path.normcase(str(_absolute(path))) for path in excluded or set()}

    digest = hashlib.sha256()
    entries: list[tuple[Path, str]] = []
    for path in absolute_paths:
        if path.is_file():
            entries.append((path, "file"))
        elif path.is_dir():
            files = [
                candidate
                for candidate in path.rglob("*")
                if candidate.is_file()
                and not any(part in _GENERATED_DIRS for part in candidate.relative_to(path).parts)
                and candidate.suffix not in {".pyc", ".pyo"}
                and os.path.normcase(str(candidate)) not in exclusions
            ]
            if files:
                entries.extend((candidate, "file") for candidate in files)
            else:
                entries.append((path, "directory"))
        else:
            entries.append((path, "missing"))

    def identity(path: Path) -> str:
        return path.relative_to(base).as_posix()

    for path, kind in sorted(entries, key=lambda item: (identity(item[0]).casefold(), identity(item[0]))):
        _hash_field(digest, kind.encode("ascii"))
        _hash_field(digest, identity(path).encode("utf-8"))
        if kind == "file":
            _hash_field(digest, str(path.stat().st_size).encode("ascii"))
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
        digest.update(b"\0")
    return digest.hexdigest()


def _input_hashes(root: Path) -> dict[str, str]:
    """Define the input groups exactly as design section 4 requires."""
    launcher_inputs = [root / "launcher"]
    launcher_exclusions = {root / "launcher" / "icon.ico"}
    return {
        "python_deps": fingerprint([root / "requirements.txt"]),
        "tests": fingerprint([
            root / "backend",
            *launcher_inputs,
            root / "tests",
            root / "requirements.txt",
            root / "VERSION",
        ], excluded=launcher_exclusions),
        "frontend_deps": fingerprint([
            root / "frontend" / "package.json",
            root / "frontend" / "package-lock.json",
        ]),
        "frontend_build": fingerprint([
            root / "frontend" / "app",
            root / "frontend" / "components",
            root / "frontend" / "lib",
            root / "frontend" / "next.config.mjs",
            root / "frontend" / "package-lock.json",
            root / "VERSION",
        ]),
        "package": fingerprint([
            *launcher_inputs,
            root / "launcher_entry.py",
            root / "build_exe.py",
            root / "VERSION",
        ], excluded=launcher_exclusions),
    }


def plan_steps(
    state: dict,
    hashes: dict,
    artifacts: dict[str, bool],
    force: bool = False,
) -> list[str]:
    """Plan steps from successful hashes, artifacts, and dependency state."""
    planned: set[str] = set()
    for step in STEPS:
        if force or step not in state or step not in hashes or state[step] != hashes[step]:
            planned.add(step)

    if not artifacts.get("venv", False) or not artifacts.get("python_deps", True):
        planned.add("python_deps")
    if not artifacts.get("frontend_deps", False) or not artifacts.get("npm", True):
        planned.add("frontend_deps")
    if not artifacts.get("build_id", False):
        planned.add("frontend_build")
    if not artifacts.get("exe", False) or not artifacts.get("pyinstaller", True):
        planned.add("package")

    # Reinstalling dependencies invalidates consumers. The EXE is the final
    # aggregate artifact and is rebuilt after tests or the frontend succeed.
    if "python_deps" in planned:
        planned.add("tests")
    if "frontend_deps" in planned:
        planned.add("frontend_build")
    if "tests" in planned or "frontend_build" in planned:
        planned.add("package")

    return [step for step in STEPS if step in planned]


def _normalize_name(name: str) -> str:
    api = _packaging_api()
    if api is None:
        return re.sub(r"[-_.]+", "-", name).lower()
    return api[2](name)


def _requirements(root: Path):
    api = _packaging_api()
    if api is None:
        return None
    _, Requirement, _, InvalidRequirement, _ = api
    try:
        lines = (root / "requirements.txt").read_text(encoding="utf-8").splitlines()
        requirements = [
            Requirement(line.strip())
            for line in lines
            if line.strip() and not line.lstrip().startswith(("#", "-"))
        ]
        return requirements
    except (OSError, InvalidRequirement):
        return None


def _venv_python(root: Path) -> Path:
    if os.name == "nt":
        return root / ".venv" / "Scripts" / "python.exe"
    return root / ".venv" / "bin" / "python"


def _site_packages(root: Path) -> list[Path]:
    venv = root / ".venv"
    if os.name == "nt":
        return [venv / "Lib" / "site-packages"]
    return sorted((venv / "lib").glob("python*/site-packages"), reverse=True)


def _usable_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _valid_build_id(root: Path) -> bool:
    try:
        return bool((root / ".next" / "BUILD_ID").read_text(encoding="utf-8").strip())
    except (OSError, UnicodeError):
        return False


_LAUNCHER_FRONTEND_GLOBS = (
    "app/**/*",
    "components/**/*",
    "lib/**/*",
    "public/**/*",
    "package.json",
    "package-lock.json",
    "next.config.mjs",
    "next-env.d.ts",
    "tsconfig.json",
)


def _frontend_source_fingerprint(root: Path) -> str:
    frontend = root / "frontend"
    files: list[Path] = []
    for pattern in _LAUNCHER_FRONTEND_GLOBS:
        files.extend(path for path in frontend.glob(pattern) if path.is_file())
    digest = hashlib.sha256()
    for path in sorted(set(files), key=lambda item: item.relative_to(frontend).as_posix()):
        digest.update(path.relative_to(frontend).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _write_frontend_source_stamp(root: Path) -> None:
    stamp = root / "frontend" / ".next" / "nine-quarter-source.sha256"
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(_frontend_source_fingerprint(root), encoding="utf-8")


def _valid_executable(path: Path) -> bool:
    """Reject header-only images and require a bounded executable entry point."""
    try:
        with path.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            dos = stream.read(64)
            if len(dos) != 64 or dos[:2] != b"MZ":
                return False
            pe_offset = struct.unpack_from("<I", dos, 0x3C)[0]
            if pe_offset < 64 or pe_offset + 24 > size:
                return False
            stream.seek(pe_offset)
            if stream.read(4) != b"PE\0\0":
                return False
            coff = stream.read(20)
            if len(coff) != 20:
                return False
            machine, sections = struct.unpack_from("<HH", coff)
            characteristics = struct.unpack_from("<H", coff, 18)[0]
            optional_size = struct.unpack_from("<H", coff, 16)[0]
            if (
                machine not in {0x14C, 0x8664, 0xAA64}
                or not 0 < sections <= 96
                or not characteristics & 0x0002
                or optional_size < 70
            ):
                return False
            optional_offset = pe_offset + 24
            if optional_offset + optional_size > size:
                return False
            stream.seek(optional_offset)
            optional = stream.read(optional_size)
            magic = struct.unpack_from("<H", optional)[0]
            if magic not in {0x10B, 0x20B} or optional_size < (96 if magic == 0x10B else 112):
                return False
            entry_point = struct.unpack_from("<I", optional, 16)[0]
            section_alignment = struct.unpack_from("<I", optional, 32)[0]
            size_of_image = struct.unpack_from("<I", optional, 56)[0]
            size_of_headers = struct.unpack_from("<I", optional, 60)[0]
            subsystem = struct.unpack_from("<H", optional, 68)[0]
            if (
                not entry_point
                or entry_point >= size_of_image
                or size_of_image <= size_of_headers
                or not size_of_headers
                or size_of_headers > size
                or subsystem not in {1, 2, 3}
                or not section_alignment
                or section_alignment & (section_alignment - 1)
            ):
                return False
            section_offset = optional_offset + optional_size
            if section_offset + sections * 40 > size:
                return False
            stream.seek(section_offset)
            executable_entry = False
            for index in range(sections):
                stream.seek(section_offset + index * 40)
                section = stream.read(40)
                if len(section) != 40:
                    return False
                virtual_size, virtual_address, raw_size, raw_offset = struct.unpack_from("<IIII", section, 8)
                section_characteristics = struct.unpack_from("<I", section, 36)[0]
                span = max(virtual_size, raw_size)
                if virtual_address + span > size_of_image:
                    return False
                if raw_size and (raw_offset < size_of_headers or raw_offset > size or raw_size > size - raw_offset):
                    return False
                if section_characteristics & 0x20000000:
                    if not raw_size or not virtual_size:
                        return False
                    stream.seek(raw_offset)
                    if not any(stream.read(min(raw_size, 64))):
                        return False
                    if virtual_address <= entry_point < virtual_address + span:
                        executable_entry = True
            return executable_entry
    except (OSError, struct.error):
        return False


def _distribution(root: Path, name: str):
    for site in _site_packages(root):
        try:
            for distribution in importlib.metadata.distributions(path=[str(site)]):
                if _normalize_name(distribution.metadata.get("Name", "")) == _normalize_name(name):
                    return distribution
        except (OSError, ValueError):
            continue
    return None


def _distribution_has_module(distribution) -> bool:
    """Require the complete recorded code payload, not any surviving module."""
    try:
        files = distribution.files or []
        record = distribution.read_text("RECORD")
        if record is not None:
            # importlib.metadata.files omits missing RECORD entries on some
            # Python versions, which would hide exactly the corruption we need
            # to detect. Parse the recorded paths ourselves instead.
            files = [Path(row[0]) for row in csv.reader(record.splitlines()) if row and row[0]]
        modules = []
        for entry in files:
            parts = entry.parts
            if not parts or parts[0].endswith((".dist-info", ".egg-info", ".data")):
                continue
            if entry.suffix in {".py", ".so", ".pyd"} and "__pycache__" not in parts:
                modules.append(entry)
        if not modules or any(not _usable_file(distribution.locate_file(entry)) for entry in modules):
            return False
        top_level = distribution.read_text("top_level.txt") or ""
        parent = distribution.locate_file("")
        for name in top_level.splitlines():
            if not re.fullmatch(r"[A-Za-z_]\w*", name):
                continue
            if _usable_file(parent / name / "__init__.py") or _usable_file(parent / f"{name}.py"):
                continue
            # Namespace packages have no initializer, but must still have a
            # recorded nonempty module beneath the expected top-level name.
            prefix = name + "/"
            if not any(
                entry.suffix in {".py", ".so", ".pyd"}
                and entry.as_posix().startswith(prefix)
                for entry in modules
            ):
                return False
        return True
    except (OSError, ValueError):
        return False


def _python_dependencies_ready(root: Path) -> bool:
    if not _usable_file(_venv_python(root)):
        return False
    requirements = _requirements(root)
    if requirements is None:
        return False
    for requirement in requirements:
        if requirement.marker is not None and not requirement.marker.evaluate():
            continue
        distribution = _distribution(root, requirement.name)
        if distribution is None or not _distribution_has_module(distribution):
            return False
        try:
            api = _packaging_api()
            if api is None:
                return False
            if not requirement.specifier.contains(api[4](distribution.version), prereleases=True):
                return False
        except (api[3], ImportError):
            return False
    return True


def _pyinstaller_installed(root: Path) -> bool:
    if not _usable_file(_venv_python(root)):
        return False
    distribution = _distribution(root, "pyinstaller")
    return (
        distribution is not None
        and _distribution_has_module(distribution)
        and any(
            _usable_file(site / "PyInstaller" / "__init__.py") for site in _site_packages(root)
        )
    )


def _npm_name() -> str:
    return "npm.cmd" if os.name == "nt" else "npm"


def _frontend_direct_dependencies(root: Path) -> dict[str, str] | None:
    """Return direct dependency names mapped to their exact lockfile versions."""
    try:
        manifest = json.loads((root / "package.json").read_text(encoding="utf-8"))
        lock = json.loads((root / "package-lock.json").read_text(encoding="utf-8"))
        manifest_deps = {}
        lock_deps = {}
        for section in ("dependencies", "devDependencies", "optionalDependencies"):
            value = manifest.get(section, {})
            if not isinstance(value, dict):
                return None
            manifest_deps.update(value)
        packages = lock.get("packages")
        modern_lock = isinstance(packages, dict) and isinstance(packages.get(""), dict)
        if modern_lock:
            for section in ("dependencies", "devDependencies", "optionalDependencies"):
                value = packages[""].get(section, {})
                if not isinstance(value, dict):
                    return None
                lock_deps.update(value)
            records = packages
        else:
            lock_deps = lock.get("dependencies", {})
            if not isinstance(lock_deps, dict):
                return None
            records = lock_deps
        expected: dict[str, str] = {}
        for name in {str(name) for name in manifest_deps} | {str(name) for name in lock_deps}:
            record = records.get(f"node_modules/{name}") if modern_lock else records.get(name)
            if not isinstance(record, dict) or not isinstance(record.get("version"), str) or not record["version"]:
                return None
            expected[name] = record["version"]
        return expected
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _frontend_dependencies_installed(root: Path) -> bool:
    expected = _frontend_direct_dependencies(root)
    if expected is None or not (root / "node_modules").is_dir():
        return False
    environment = os.environ.copy()
    environment.update({
        "npm_config_offline": "true",
        "npm_config_ignore_scripts": "true",
        "npm_config_audit": "false",
        "npm_config_fund": "false",
        "npm_config_update_notifier": "false",
        "npm_config_progress": "false",
    })
    command = [
        _npm_name(), "ls", "--depth=0", "--json", "--offline", "--ignore-scripts",
    ]
    try:
        with tempfile.TemporaryDirectory(prefix="nq-npm-probe-") as cache:
            probe_dir = Path(cache)
            user_config = probe_dir / "user.npmrc"
            global_config = probe_dir / "global.npmrc"
            user_config.touch()
            global_config.touch()
            environment["npm_config_cache"] = str(probe_dir / "cache")
            environment["npm_config_userconfig"] = str(user_config)
            environment["npm_config_globalconfig"] = str(global_config)
            completed = subprocess.run(
                command,
                cwd=str(root),
                env=environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
        if completed.returncode != 0:
            return False
        payload = json.loads(completed.stdout)
        if not isinstance(payload, dict) or payload.get("problems"):
            return False
        installed = payload.get("dependencies", {})
        if not isinstance(installed, dict):
            return False
        return all(
            isinstance(installed.get(name), dict)
            and installed[name].get("version") == version
            for name, version in expected.items()
        )
    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
        return False


def _artifacts(root: Path) -> dict[str, bool]:
    venv_python = _venv_python(root)
    venv_ready = _usable_file(venv_python)
    npm_ready = shutil.which(_npm_name()) is not None
    frontend_deps = (
        npm_ready
        and (root / "frontend" / "node_modules" / "next").is_dir()
        and _frontend_dependencies_installed(root / "frontend")
    )
    return {
        "venv": venv_ready,
        "python_deps": _python_dependencies_ready(root),
        "frontend_deps": frontend_deps,
        "build_id": _valid_build_id(root / "frontend"),
        "exe": _valid_executable(root / "nine-quarter.exe"),
        "pyinstaller": venv_ready and _pyinstaller_installed(root),
        "npm": npm_ready,
    }


def _base_python_command() -> list[str]:
    launcher = shutil.which("py") if os.name == "nt" else None
    if launcher:
        return [launcher, "-3.12", "-m", "venv", ".venv"]
    return [sys.executable, "-m", "venv", ".venv"]


def _pip_installed(root: Path) -> bool:
    return _usable_file(_venv_python(root)) and any(
        _usable_file(site / "pip" / "__init__.py") for site in _site_packages(root)
    )


def _ensure_pip(root: Path, python: Path) -> int:
    if _pip_installed(root):
        return 0
    print("[venv] Restoring pip with ensurepip", flush=True)
    result = _run_command([str(python), "-m", "ensurepip", "--upgrade"], root)
    if result != 0:
        return result
    if not _pip_installed(root):
        print("ERROR: ensurepip exited zero but pip is still missing or empty.", file=sys.stderr, flush=True)
        return 1
    return 0


def _run_command(command: list[str], cwd: Path) -> int:
    printable = subprocess.list2cmdline([str(part) for part in command])
    print(f"$ {printable}", flush=True)
    try:
        completed = subprocess.run(
            [str(part) for part in command],
            cwd=str(cwd),
            check=False,
        )
    except OSError as exc:
        print(f"ERROR: could not start command: {exc}", file=sys.stderr, flush=True)
        return 1
    return completed.returncode


def _ensure_venv(root: Path) -> int:
    if _usable_file(_venv_python(root)):
        return 0
    print("[venv] Creating .venv", flush=True)
    command = _base_python_command()
    result = _run_command(command, root)
    if result != 0 or not _usable_file(_venv_python(root)):
        if command[0] != sys.executable:
            print("[venv] Retrying with the current Python interpreter", flush=True)
            result = _run_command([sys.executable, "-m", "venv", ".venv"], root)
    if result != 0:
        return result
    if not _usable_file(_venv_python(root)):
        print("ERROR: virtual environment Python is still missing or empty.", file=sys.stderr, flush=True)
        return 1
    return 0


def _empty_state() -> dict:
    return {"version": STATE_VERSION, "steps": {}}


def _load_state(root: Path) -> tuple[dict, dict[str, str], bool]:
    path = root / STATE_FILE
    if not path.exists():
        return _empty_state(), {}, True
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or set(payload) != {"version", "steps"}:
            raise ValueError("unsupported state schema")
        if type(payload["version"]) is not int or payload["version"] != STATE_VERSION:
            raise ValueError("unsupported state version")
        steps = payload["steps"]
        if not isinstance(steps, dict):
            raise ValueError("missing steps object")
        hashes: dict[str, str] = {}
        for step, entry in steps.items():
            if step not in STEPS or not isinstance(entry, dict) or set(entry) != {"sha256", "success_at"}:
                raise ValueError("invalid step entry")
            digest = entry["sha256"]
            succeeded_at = entry["success_at"]
            if not isinstance(digest, str) or re.fullmatch(r"[0-9a-fA-F]{64}", digest) is None:
                raise ValueError("invalid SHA-256 digest")
            if not isinstance(succeeded_at, str) or not succeeded_at:
                raise ValueError("invalid success timestamp")
            timestamp = datetime.fromisoformat(succeeded_at.replace("Z", "+00:00"))
            if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                raise ValueError("success timestamp must include a timezone")
            hashes[step] = digest
        return payload, hashes, True
    except (OSError, ValueError, TypeError) as exc:
        print(f"WARNING: build state is unreadable ({exc}); rebuilding all steps.", file=sys.stderr, flush=True)
        return _empty_state(), {}, False


def _save_state(root: Path, state: dict) -> None:
    destination = root / STATE_FILE
    temporary = root / f"{STATE_FILE}.{os.getpid()}.tmp"
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump(state, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def _invalidate_steps(root: Path, state: dict, planned: list[str], state_valid: bool) -> None:
    if not state_valid:
        return
    steps = state["steps"]
    changed = False
    for step in planned:
        if step in steps:
            del steps[step]
            changed = True
    if changed:
        _save_state(root, state)


def _step_reason(
    step: str,
    state: dict[str, str],
    hashes: dict[str, str],
    artifacts: dict[str, bool],
    planned: list[str],
    force: bool,
) -> str:
    if step not in planned:
        return "inputs unchanged; artifacts present"
    reasons: list[str] = []
    if force:
        reasons.append("--force")
    if step not in state:
        reasons.append("no successful state")
    elif step not in hashes or state[step] != hashes[step]:
        reasons.append("inputs changed")
    artifact_names = {
        "python_deps": ("venv", "python_deps"),
        "tests": ("venv", "python_deps"),
        "frontend_deps": ("frontend_deps", "npm"),
        "frontend_build": ("frontend_deps", "build_id"),
        "package": ("exe", "pyinstaller"),
    }
    missing = [name for name in artifact_names[step] if not artifacts.get(name, True)]
    if missing:
        reasons.append("missing " + ", ".join(missing))
    if step == "tests" and "python_deps" in planned:
        reasons.append("Python dependencies will be installed")
    if step == "frontend_build" and "frontend_deps" in planned:
        reasons.append("frontend dependencies will be installed")
    if step == "package" and ("tests" in planned or "frontend_build" in planned):
        reasons.append("upstream build steps will run")
    return "; ".join(reasons) or "rebuild required"


def _print_plan(
    state: dict[str, str],
    hashes: dict[str, str],
    artifacts: dict[str, bool],
    planned: list[str],
    force: bool,
) -> None:
    for step in STEPS:
        action = "RUN " if step in planned else "SKIP"
        reason = _step_reason(step, state, hashes, artifacts, planned, force)
        print(f"{action} {step}: {reason}", flush=True)


def _python_for_build(root: Path) -> Path:
    current = Path(sys.executable)
    venv_python = _venv_python(root)
    if current.is_file() and current.resolve() == venv_python.resolve():
        return current
    return venv_python


def _step_postcondition(step: str, root: Path) -> bool:
    if step == "python_deps":
        return _python_dependencies_ready(root)
    if step == "frontend_deps":
        return _frontend_dependencies_installed(root / "frontend")
    if step == "frontend_build":
        return _valid_build_id(root / "frontend")
    if step == "package":
        return _pyinstaller_installed(root) and _valid_executable(root / "nine-quarter.exe")
    return True


def _invalidate_step_outputs(step: str, root: Path) -> None:
    """Remove old expected artifacts so a zero-exit no-op cannot look fresh."""
    if step == "frontend_build":
        output = root / "frontend" / ".next"
        if output.is_dir():
            shutil.rmtree(output)
        else:
            output.unlink(missing_ok=True)
    elif step == "package":
        (root / "nine-quarter.exe").unlink(missing_ok=True)


def run_build(root: Path, force: bool = False) -> int:
    """Run required build steps and return the first nonzero command status."""
    root = Path(root).resolve()
    venv_result = _ensure_venv(root)
    if venv_result != 0:
        return venv_result

    state, successful_hashes, state_valid = _load_state(root)
    hashes = _input_hashes(root)
    artifacts = _artifacts(root)
    planned = plan_steps(successful_hashes, hashes, artifacts, force=force)
    _print_plan(successful_hashes, hashes, artifacts, planned, force)
    if "frontend_build" not in planned and _valid_build_id(root / "frontend"):
        _write_frontend_source_stamp(root)
    if not planned:
        print("Build is up to date.", flush=True)
        return 0

    try:
        _invalidate_steps(root, state, planned, state_valid)
    except OSError as exc:
        print(f"ERROR: could not invalidate build state: {exc}", file=sys.stderr, flush=True)
        return 1

    python = _python_for_build(root)
    npm = _npm_name()
    frontend = root / "frontend"
    for step in planned:
        print(f"[build] {step}", flush=True)
        try:
            _invalidate_step_outputs(step, root)
        except OSError as exc:
            print(f"ERROR: could not invalidate old {step} output: {exc}", file=sys.stderr, flush=True)
            return 1
        if step == "python_deps":
            pip_result = _ensure_pip(root, python)
            if pip_result != 0:
                print(f"ERROR: {step} failed while restoring pip (exit {pip_result}).", file=sys.stderr, flush=True)
                return pip_result
            command = [str(python), "-m", "pip", "install", "-r", "requirements.txt"]
            cwd = root
        elif step == "tests":
            command = [str(python), "-m", "pytest", "tests/", "-q"]
            cwd = root
        elif step == "frontend_deps":
            command = [npm, "ci"]
            cwd = frontend
        elif step == "frontend_build":
            command = [npm, "run", "build"]
            cwd = frontend
        else:
            if not artifacts.get("pyinstaller", True):
                pip_result = _ensure_pip(root, python)
                if pip_result != 0:
                    print(f"ERROR: {step} failed while restoring pip (exit {pip_result}).", file=sys.stderr, flush=True)
                    return pip_result
                install = [str(python), "-m", "pip", "install", "pyinstaller"]
                result = _run_command(install, root)
                if result != 0:
                    print(f"ERROR: {step} failed while installing PyInstaller (exit {result}).", file=sys.stderr, flush=True)
                    return result
                artifacts["pyinstaller"] = _pyinstaller_installed(root)
                if not artifacts["pyinstaller"]:
                    print("ERROR: PyInstaller installation exited zero but its module is missing or empty.", file=sys.stderr, flush=True)
                    return 1
            command = [str(python), "build_exe.py"]
            cwd = root

        result = _run_command(command, cwd)
        if result != 0:
            print(f"ERROR: {step} failed with exit code {result}.", file=sys.stderr, flush=True)
            return result
        if not _step_postcondition(step, root):
            print(f"ERROR: {step} exited zero but its required output or dependency state is invalid.", file=sys.stderr, flush=True)
            return 1
        if step == "frontend_build":
            try:
                _write_frontend_source_stamp(root)
            except OSError as exc:
                print(f"ERROR: could not write frontend source stamp: {exc}", file=sys.stderr, flush=True)
                return 1

        state["steps"][step] = {
            "sha256": hashes[step],
            "success_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        try:
            _save_state(root, state)
        except OSError as exc:
            print(f"ERROR: {step} succeeded but its state could not be saved: {exc}", file=sys.stderr, flush=True)
            return 1

    print("Build completed successfully.", flush=True)
    return 0


def _dry_run(root: Path, force: bool = False) -> int:
    root = Path(root).resolve()
    _, successful_hashes, _ = _load_state(root)
    hashes = _input_hashes(root)
    artifacts = _artifacts(root)
    planned = plan_steps(successful_hashes, hashes, artifacts, force=force)
    _print_plan(successful_hashes, hashes, artifacts, planned, force)
    print("Dry run: no commands executed and no state written.", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the nine-quarter incremental build.")
    parser.add_argument("--force", action="store_true", help="rebuild every step")
    parser.add_argument("--dry-run", action="store_true", help="print the plan without executing commands")
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parent.parent
    if args.dry_run:
        return _dry_run(root, force=args.force)
    return run_build(root, force=args.force)


if __name__ == "__main__":
    raise SystemExit(main())
