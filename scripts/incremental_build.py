"""Incremental build coordinator for the Windows two-step startup.

build.bat keeps the prerequisite bootstrap and virtual-environment setup, then
runs this module with the project's Python.  Only changed or incomplete steps
are executed; successful step hashes and timestamps are stored atomically in
.build-state.json.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


STEPS = ["python_deps", "tests", "frontend_deps", "frontend_build", "package"]
STATE_FILE = ".build-state.json"
STATE_VERSION = 1
_GENERATED_DIRS = {"__pycache__", ".pytest_cache", "node_modules", ".next"}
_GENERATED_FILES = {"icon.ico"}
_REQUIREMENT_NAME = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")


def fingerprint(paths: list[Path]) -> str:
    """Return SHA-256 over file contents in deterministic path order.

    Directories are recursive. Missing inputs and empty directories get
    explicit markers so creating or removing an input cannot look unchanged.
    Generated Python caches and the generated launcher icon are excluded.
    """
    digest = hashlib.sha256()
    entries: list[tuple[Path, bool]] = []
    for raw_path in paths:
        path = Path(raw_path)
        if path.is_file():
            entries.append((path, True))
        elif path.is_dir():
            files = [
                candidate
                for candidate in path.rglob("*")
                if candidate.is_file()
                and not any(part in _GENERATED_DIRS for part in candidate.relative_to(path).parts)
                and candidate.suffix not in {".pyc", ".pyo"}
                and candidate.name not in _GENERATED_FILES
            ]
            if files:
                entries.extend((candidate, True) for candidate in files)
            else:
                entries.append((path, False))
        else:
            entries.append((path, False))

    for path, exists in sorted(entries, key=lambda item: str(item[0]).casefold()):
        if not exists:
            digest.update(b"\0MISSING_OR_EMPTY\0")
            digest.update(str(path).encode("utf-8"))
            continue
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()


def _input_hashes(root: Path) -> dict[str, str]:
    """Define the input groups exactly as design section 4 requires."""
    return {
        "python_deps": fingerprint([root / "requirements.txt"]),
        "tests": fingerprint([
            root / "backend",
            root / "launcher",
            root / "tests",
            root / "requirements.txt",
            root / "VERSION",
        ]),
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
            root / "launcher",
            root / "launcher_entry.py",
            root / "build_exe.py",
            root / "VERSION",
        ]),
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
    if not artifacts.get("next", False) or not artifacts.get("npm", True):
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
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement_names(root: Path) -> list[str]:
    path = root / "requirements.txt"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    names: list[str] = []
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        match = _REQUIREMENT_NAME.match(line)
        if match:
            names.append(_normalize_name(match.group(1)))
    return names


def _venv_python(root: Path) -> Path:
    if os.name == "nt":
        return root / ".venv" / "Scripts" / "python.exe"
    return root / ".venv" / "bin" / "python"


def _site_packages(root: Path) -> list[Path]:
    venv = root / ".venv"
    if os.name == "nt":
        return [venv / "Lib" / "site-packages"]
    return sorted((venv / "lib").glob("python*/site-packages"), reverse=True)


def _installed_distributions(root: Path) -> set[str]:
    installed: set[str] = set()
    for site in _site_packages(root):
        try:
            distributions = importlib.metadata.distributions(path=[str(site)])
            for distribution in distributions:
                name = distribution.metadata.get("Name")
                if name:
                    installed.add(_normalize_name(name))
        except (OSError, ValueError):
            continue
    return installed


def _pyinstaller_installed(root: Path) -> bool:
    if "pyinstaller" in _installed_distributions(root):
        return True
    return any((site / "PyInstaller" / "__init__.py").is_file() for site in _site_packages(root))


def _npm_name() -> str:
    return "npm.cmd" if os.name == "nt" else "npm"


def _artifacts(root: Path) -> dict[str, bool]:
    venv_python = _venv_python(root)
    venv_ready = venv_python.is_file()
    installed = _installed_distributions(root)
    requirements = _requirement_names(root)
    return {
        "venv": venv_ready,
        "python_deps": venv_ready and all(name in installed for name in requirements),
        "next": (root / "frontend" / "node_modules" / "next").is_dir(),
        "build_id": (root / "frontend" / ".next" / "BUILD_ID").is_file(),
        "exe": (root / "nine-quarter.exe").is_file(),
        "pyinstaller": venv_ready and _pyinstaller_installed(root),
        "npm": shutil.which(_npm_name()) is not None,
    }


def _base_python_command() -> list[str]:
    launcher = shutil.which("py") if os.name == "nt" else None
    if launcher:
        return [launcher, "-3.12", "-m", "venv", ".venv"]
    return [sys.executable, "-m", "venv", ".venv"]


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
    if _venv_python(root).is_file():
        return 0
    print("[venv] Creating .venv", flush=True)
    command = _base_python_command()
    result = _run_command(command, root)
    if result != 0 or not _venv_python(root).is_file():
        if command[0] != sys.executable:
            print("[venv] Retrying with the current Python interpreter", flush=True)
            result = _run_command([sys.executable, "-m", "venv", ".venv"], root)
    if result != 0:
        return result
    if not _venv_python(root).is_file():
        print("ERROR: virtual environment Python is still missing.", file=sys.stderr, flush=True)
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
        if not isinstance(payload, dict) or payload.get("version") != STATE_VERSION:
            raise ValueError("unsupported state format")
        steps = payload.get("steps")
        if not isinstance(steps, dict):
            raise ValueError("missing steps object")
        hashes: dict[str, str] = {}
        for step, entry in steps.items():
            if step not in STEPS or not isinstance(entry, dict):
                raise ValueError("invalid step entry")
            digest = entry.get("sha256")
            succeeded_at = entry.get("success_at")
            if not isinstance(digest, str) or not isinstance(succeeded_at, str) or not succeeded_at:
                raise ValueError("incomplete step entry")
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
        "frontend_deps": ("next", "npm"),
        "frontend_build": ("next", "build_id"),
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
        if step == "python_deps":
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
                install = [str(python), "-m", "pip", "install", "pyinstaller"]
                result = _run_command(install, root)
                if result != 0:
                    print(f"ERROR: {step} failed while installing PyInstaller (exit {result}).", file=sys.stderr, flush=True)
                    return result
            command = [str(python), "build_exe.py"]
            cwd = root

        result = _run_command(command, cwd)
        if result != 0:
            print(f"ERROR: {step} failed with exit code {result}.", file=sys.stderr, flush=True)
            return result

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
