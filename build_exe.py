"""打包启动器为根目录 nine-quarter.exe。

用法：.venv\\Scripts\\python.exe build_exe.py
需要 .venv 中已安装 pyinstaller。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PY = ROOT / ".venv" / "Scripts" / "python.exe"


def _tcl_environment(base_prefix: Path, source: dict | None = None) -> dict:
    """Use the target Python's Tcl/Tk, never a parent app's injected library."""
    env = dict(os.environ if source is None else source)
    tcl = Path(base_prefix) / "tcl" / "tcl8.6"
    tk = Path(base_prefix) / "tcl" / "tk8.6"
    if (tcl / "init.tcl").is_file():
        env["TCL_LIBRARY"] = str(tcl)
        env["TK_LIBRARY"] = str(tk)
    else:
        env.pop("TCL_LIBRARY", None)
        env.pop("TK_LIBRARY", None)
    return env


def _base_prefix(python: str) -> Path:
    """Read the target's install path with UTF-8 output on Windows."""
    result = subprocess.run(
        [python, "-E", "-X", "utf8", "-c", "import sys;print(sys.base_prefix)"],
        capture_output=True, text=True, encoding="utf-8", check=True)
    return Path(result.stdout.strip())


def main() -> int:
    python = str(PY if PY.exists() else Path(sys.executable))
    env = _tcl_environment(_base_prefix(python))
    subprocess.run([python, "-m", "launcher.make_icon"], cwd=ROOT, check=True,
                   env=env)
    cmd = [
        python, "-m", "PyInstaller", "--noconfirm", "--clean",
        "--onefile", "--windowed",
        "--name", "nine-quarter",
        "--icon", str(ROOT / "launcher" / "icon.ico"),
        "--distpath", str(ROOT),
        "--workpath", str(ROOT / "build" / "launcher"),
        "--specpath", str(ROOT / "build"),
        str(ROOT / "launcher_entry.py"),
    ]
    subprocess.run(cmd, cwd=ROOT, check=True, env=env)
    exe = ROOT / "nine-quarter.exe"
    print(f"完成: {exe} ({exe.stat().st_size / 1024 / 1024:.1f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
