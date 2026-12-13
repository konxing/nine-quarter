"""启动器核心：环境检测、依赖安装、数据初始化、AI 配置、子进程起停。

只用标准库，保证打包成 EXE 后即使 .venv 尚未创建也能运行。
所有长任务通过 run_step 流式输出日志，并支持中止。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import locale
import os
import queue
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

BACKEND_PORT = 8000
FRONTEND_PORT = 3100
ARK_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
FRONTEND_TITLE = "Nine Quarter"
MIN_DATA_COVERAGE = 0.90
INDEX_CODES = ("sh.000001", "sh.000300", "sz.399006")
_REQUIRED_MODULES = ("fastapi", "uvicorn", "baostock", "akshare", "apscheduler",
                     "httpx", "pandas", "dotenv")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def project_root(explicit: str | Path | None = None) -> Path:
    """EXE 放在项目根目录；源码运行时取 launcher 的上一级。"""
    if explicit:
        return Path(explicit).resolve()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def venv_python(root: Path) -> Path | None:
    p = Path(root) / ".venv" / "Scripts" / "python.exe"
    return p if p.exists() else None


def npm_executable() -> str | None:
    return shutil.which("npm.cmd") or shutil.which("npm")


def winget_executable() -> str | None:
    return shutil.which("winget.exe") or shutil.which("winget")


def _run_text(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=15, creationflags=_NO_WINDOW)


def python_command() -> list[str] | None:
    """Find a working Python 3.12+ command, including the py launcher."""
    candidates: list[list[str]] = []
    py = shutil.which("py")
    if py:
        candidates.append([py, "-3.12"])
    for name in ("python", "python3"):
        found = shutil.which(name)
        if found:
            candidates.append([found])

    known: list[Path] = []
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        known.extend(sorted(Path(local).glob("Programs/Python/Python3*/python.exe"),
                            reverse=True))
    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    known.extend(sorted(Path(program_files).glob("Python3*/python.exe"), reverse=True))
    candidates.extend([[str(path)] for path in known if path.is_file()])

    for cmd in candidates:
        try:
            result = _run_text(cmd + ["-c", "import sys;print('%d.%d'%sys.version_info[:2])"])
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode != 0:
            continue
        try:
            major, minor = (int(part) for part in result.stdout.strip().split(".")[:2])
        except ValueError:
            continue
        if major == 3 and minor >= 12:
            return cmd
    return None


def python_runtime_ok() -> bool:
    return python_command() is not None


def node_executable() -> str | None:
    found = shutil.which("node.exe") or shutil.which("node")
    if found:
        return found
    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    candidate = Path(program_files) / "nodejs" / "node.exe"
    return str(candidate) if candidate.is_file() else None


def node_runtime_ok() -> bool:
    node = node_executable()
    if not node:
        return False
    try:
        result = _run_text([node, "--version"])
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0 or not result.stdout.strip().startswith("v"):
        return False
    try:
        return int(result.stdout.strip().lstrip("v").split(".")[0]) >= 20
    except ValueError:
        return False


def merge_path(current: str, *prefixes: str) -> str:
    """Put refreshed prefixes first while preserving order and removing duplicates."""
    parts = [part.strip().strip('"') for part in ";".join(prefixes).split(";") if part.strip()]
    parts.extend(part.strip().strip('"') for part in current.split(";") if part.strip())
    seen: set[str] = set()
    ordered: list[str] = []
    for part in parts:
        key = part.casefold()
        if key not in seen:
            seen.add(key)
            ordered.append(part)
    return ";".join(ordered)


def refresh_path() -> None:
    """Refresh this process PATH after winget updates machine/user environment."""
    if os.name != "nt":
        return
    paths: list[str] = []
    try:
        import winreg

        for hive, name in (
            (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
            (winreg.HKEY_CURRENT_USER, r"Environment"),
        ):
            try:
                with winreg.OpenKey(hive, name) as key:
                    value, _ = winreg.QueryValueEx(key, "Path")
                    paths.append(str(value))
            except OSError:
                pass
    except ImportError:
        pass
    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    paths.append(str(Path(program_files) / "nodejs"))
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        paths.extend(str(path) for path in sorted(
            Path(local).glob("Programs/Python/Python3*"), reverse=True))
        paths.extend(str(path / "Scripts") for path in sorted(
            Path(local).glob("Programs/Python/Python3*"), reverse=True))
    os.environ["Path"] = merge_path(os.environ.get("Path", ""), *paths)


def _install_package(package_id: str, label: str, verify, log, stop) -> int:
    winget = winget_executable()
    if not winget:
        log("未检测到 winget，无法自动安装前置环境。")
        log("请安装 Microsoft 应用安装器，或手动访问 python.org / nodejs.org。")
        return -1
    log(f"开始安装 {label}（winget：{package_id}）…")
    rc = run_step([
        winget, "install", "--id", package_id, "--exact", "--source", "winget",
        "--silent", "--accept-package-agreements", "--accept-source-agreements",
        "--no-upgrade", "--disable-interactivity",
    ], Path.home(), log, stop)
    refresh_path()
    if rc != 0:
        log(f"{label} 安装失败（退出码 {rc}）。")
        return -1
    if not verify():
        log(f"{label} 安装后仍未通过版本检测，请重启启动器后重试。")
        return -1
    log(f"{label} 已安装并通过检测。")
    return 0


def ensure_prerequisites(log, stop=None) -> int:
    """Install missing Python/Node through winget, then verify in this process."""
    refresh_path()
    if not python_runtime_ok():
        rc = _install_package("Python.Python.3.12", "Python 3.12", python_runtime_ok, log, stop)
        if rc != 0:
            return rc
    if not node_runtime_ok():
        rc = _install_package("OpenJS.NodeJS.LTS", "Node.js LTS", node_runtime_ok, log, stop)
        if rc != 0:
            return rc
    return 0



def port_open(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex((host, port)) == 0


def release_version(root: Path) -> str:
    path = Path(root) / "VERSION"
    try:
        return path.read_text(encoding="utf-8").strip() or "unknown"
    except OSError:
        return "unknown"


_FRONTEND_SOURCE_GLOBS = (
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
_FRONTEND_SOURCE_STAMP = Path(".next") / "nine-quarter-source.sha256"


def frontend_source_fingerprint(root: Path) -> str:
    frontend = Path(root) / "frontend"
    files: list[Path] = []
    for pattern in _FRONTEND_SOURCE_GLOBS:
        files.extend(path for path in frontend.glob(pattern) if path.is_file())
    digest = hashlib.sha256()
    for path in sorted(set(files), key=lambda item: item.relative_to(frontend).as_posix()):
        digest.update(path.relative_to(frontend).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    # 版本号参与构建指纹：VERSION 变化时必须重建，否则页面会一直显示旧版本。
    version = Path(root) / "VERSION"
    if version.is_file():
        digest.update(b"../VERSION\0")
        digest.update(version.read_bytes())
    return digest.hexdigest()


def write_frontend_build_stamp(root: Path) -> None:
    stamp = Path(root) / "frontend" / _FRONTEND_SOURCE_STAMP
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(frontend_source_fingerprint(root), encoding="utf-8")


def frontend_built(root: Path) -> bool:
    frontend = Path(root) / "frontend"
    if not (frontend / ".next" / "BUILD_ID").is_file():
        return False
    stamp = frontend / _FRONTEND_SOURCE_STAMP
    try:
        return stamp.read_text(encoding="utf-8").strip() == frontend_source_fingerprint(root)
    except OSError:
        return False


def http_json(url: str, timeout: float = 2) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def url_ok(url: str, timeout: float = 2, contains: str = "") -> bool:
    """端口可访问即返回 True；给出 contains 时还要求页面包含该标记。"""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if not 200 <= resp.status < 400:
                return False
            if not contains:
                return True
            body = resp.read(300_000).decode("utf-8", errors="replace")
            return contains in body
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def wait_until_ready(root: Path, backend_proc=None, frontend_proc=None,
                     timeout: float = 60) -> tuple[bool, str]:
    """Wait for application-level health, not merely open TCP ports."""
    deadline = time.monotonic() + timeout
    last = "服务尚未响应"
    backend_url = f"http://127.0.0.1:{BACKEND_PORT}/api/health"
    frontend_url = f"http://127.0.0.1:{FRONTEND_PORT}/"
    while True:
        if backend_proc is not None and backend_proc.poll() is not None:
            return False, "后端提前退出，请查看 logs/launcher-backend.log"
        if frontend_proc is not None and frontend_proc.poll() is not None:
            return False, "前端提前退出，请查看 logs/launcher-frontend.log"
        try:
            health = http_json(backend_url)
            if health.get("name") != "nine-quarter":
                return False, f"{BACKEND_PORT} 端口被非 nine-quarter 服务占用"
            if not health.get("ready"):
                last = "后端已连接但尚未就绪"
            elif url_ok(frontend_url, contains=FRONTEND_TITLE):
                return True, "服务已就绪"
            else:
                last = "后端已就绪，前端页面未确认（端口可能被其他程序占用）"
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            last = f"等待服务响应：{e}"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, f"等待服务就绪超时：{last}"
        time.sleep(min(1.0, remaining))


def mask_key(key: str) -> str:
    if not key:
        return ""
    return "****" + key[-4:] if len(key) > 8 else "****"


_DOTENV_CACHE: dict[Path, tuple[float, dict[str, str]]] = {}


def _dotenv(root: Path) -> dict[str, str]:
    """读取项目 .env（只解析 KEY=VALUE，不依赖第三方库）。"""
    path = Path(root) / ".env"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}
    cached = _DOTENV_CACHE.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    _DOTENV_CACHE[path] = (mtime, values)
    return values


def env_value(root: Path, key: str, default: str = "") -> str:
    """进程环境优先于 .env，与 backend/config.py 的加载顺序一致。"""
    return os.environ.get(key) or _dotenv(Path(root)).get(key, default)


def _db_path(root: Path) -> Path:
    custom = env_value(Path(root), "DB_PATH")
    return Path(custom) if custom else Path(root) / "data" / "nine-quarter.db"


def db_path(root: Path) -> Path:
    return _db_path(Path(root))


def _coverage_threshold(root: Path) -> float:
    try:
        value = float(env_value(Path(root), "MIN_DATA_COVERAGE", "0.9"))
    except ValueError:
        return MIN_DATA_COVERAGE
    return max(0.0, min(1.0, value))


def _read_settings(db: Path) -> dict[str, str]:
    if not db.exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except sqlite3.Error:
        return {}
    try:
        rows = conn.execute(
            "SELECT key,value FROM app_settings "
            "WHERE key IN ('ai_base_url','ai_api_key','ai_model')").fetchall()
        return {k: v for k, v in rows}
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def read_ai_config(root: Path) -> dict:
    """页面保存的值优先于环境变量；Key 只回传掩码。"""
    stored = _read_settings(_db_path(Path(root)))
    env_key = env_value(Path(root), "AI_API_KEY") or env_value(Path(root), "ARK_API_KEY")
    env_base = env_value(Path(root), "AI_BASE_URL") or (ARK_BASE_URL if env_key else "")
    base = stored.get("ai_base_url") or env_base
    key = stored.get("ai_api_key") or env_key
    model = stored.get("ai_model") or env_value(Path(root), "AI_MODEL")
    configured = bool(base and key and model)
    return {
        "base_url": base, "model": model,
        "key_configured": bool(key), "key_masked": mask_key(key),
        "configured": configured,
        "source": "db" if stored else ("env" if configured else "none"),
    }


def save_ai_config(root: Path, base_url: str, model: str, api_key: str = "") -> None:
    db = _db_path(Path(root))
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS app_settings "
                     "(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)")
        values = {"ai_base_url": base_url.strip().rstrip("/"), "ai_model": model.strip()}
        if api_key and api_key.strip():
            values["ai_api_key"] = api_key.strip()
        for k, v in values.items():
            conn.execute(
                "INSERT INTO app_settings(key,value,updated_at) VALUES (?,?,datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "updated_at=excluded.updated_at", (k, v))
        conn.commit()
    finally:
        conn.close()


def probe_ai(base_url: str, api_key: str, model: str,
             timeout: float = 20) -> tuple[bool, str]:
    """极小请求验证地址/模型/Key；不落库、不打印 Key。"""
    if not (base_url and api_key and model):
        return False, "地址、模型、Key 均不能为空"
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 16,
    }).encode("utf-8")
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions", data=payload,
        headers={"Authorization": f"Bearer {api_key}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        text = data["choices"][0]["message"]["content"]
        return True, str(text)[:80]
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:160]
        except Exception:
            pass
        return False, f"HTTP {e.code}：{body or e.reason}"
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return False, f"连接失败：{e}"
    except (KeyError, IndexError, ValueError) as e:
        return False, f"响应结构异常：{e}"


def python_deps_ok(py: Path) -> bool:
    code = ("import importlib.util as u,sys;"
            f"sys.exit(0 if all(u.find_spec(m) for m in {_REQUIRED_MODULES!r}) else 1)")
    try:
        r = subprocess.run([str(py), "-c", code], capture_output=True,
                           timeout=60, creationflags=_NO_WINDOW)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def data_readiness(db_path: Path | str, now: dt.datetime | None = None,
                   min_coverage: float = MIN_DATA_COVERAGE) -> dict:
    """Read-only completion gate: latest completed-day coverage plus every index.

    当天即使已经收盘，也可能还没发布或尚未调度更新；初始化门槛只要求
    北京时间前一天及更早的最近一个交易日，避免凌晨/盘前把“今天”误判为
    必须有数据而永远无法通过。
    """
    db_path = Path(db_path)
    state = {
        "ready": False, "active": 0, "have": 0, "coverage": 0.0,
        "latest_date": None, "missing_indices": list(INDEX_CODES),
        "expected_date": None, "detail": "数据库不存在",
    }
    if not db_path.is_file():
        return state
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            active = conn.execute(
                "SELECT COUNT(*) FROM stocks WHERE type='1' AND status='1'").fetchone()[0]
            current = now or dt.datetime.now(ZoneInfo("Asia/Shanghai"))
            cutoff = (current.date() - dt.timedelta(days=1)).isoformat()
            latest = conn.execute(
                "SELECT MAX(date) FROM daily_bars WHERE date<=?", (cutoff,)).fetchone()[0]
            state["active"] = active
            state["latest_date"] = latest
            if not active or not latest:
                state["detail"] = "股票池或日线数据为空"
                return state
            expected = conn.execute(
                "SELECT MAX(date) FROM trade_calendar "
                "WHERE is_trading_day=1 AND date<=?", (cutoff,)).fetchone()[0]
            state["expected_date"] = expected
            if not expected:
                state["detail"] = "交易日历缺失，无法确认数据新鲜度"
                return state
            if latest != expected:
                state["detail"] = (
                    f"数据不是最近已完成交易日：应为 {expected}，实际 {latest}")
                return state
            have = conn.execute(
                "SELECT COUNT(DISTINCT b.code) FROM daily_bars b "
                "JOIN stocks s ON s.code=b.code "
                "WHERE b.date=? AND b.close IS NOT NULL "
                "AND s.type='1' AND s.status='1'", (latest,)).fetchone()[0]
            coverage = have / active
            missing = []
            for code in INDEX_CODES:
                row = conn.execute(
                    "SELECT 1 FROM index_bars WHERE code=? AND date=? AND close IS NOT NULL",
                    (code, latest)).fetchone()
                if row is None:
                    missing.append(code)
            state.update(have=have, coverage=coverage, missing_indices=missing)
            state["ready"] = coverage >= min_coverage and not missing
            detail = f"{latest} 覆盖率 {have}/{active} = {coverage:.1%}"
            if missing:
                detail += f"；指数缺失：{', '.join(missing)}"
            elif coverage < min_coverage:
                detail += f"；要求至少 {min_coverage:.0%}"
            state["detail"] = detail
            return state
        finally:
            conn.close()
    except sqlite3.Error as exc:
        state["detail"] = f"数据校验失败：{exc}"
        return state


@dataclass
class Status:
    root: Path
    python_ok: bool = False
    node_ok: bool = False
    winget_ok: bool = False
    venv_python: Path | None = None
    python_deps: bool = False
    node_modules: bool = False
    npm_ok: bool = False
    frontend_build: bool = False
    db_exists: bool = False
    schema_version: int = 0
    version: str = "unknown"
    bars: int = 0
    stocks: int = 0
    data_ready: bool = False
    data_coverage: float = 0.0
    data_detail: str = "尚未校验"
    ai: dict = field(default_factory=dict)
    backend_open: bool = False
    frontend_open: bool = False
    backend_ready: bool = False
    frontend_ready: bool = False

    @property
    def needs_setup(self) -> bool:
        """AI 未配置不阻塞进入控制台；页面内可随时补配。"""
        return not (self.python_ok and self.node_ok and self.python_deps
                    and self.node_modules and self.npm_ok
                    and self.frontend_build and self.data_ready)


def detect(root: Path) -> Status:
    root = Path(root)
    py = venv_python(root)
    db = _db_path(root)
    bars = stocks = schema_version = 0
    db_exists = db.exists()
    if db_exists:
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                bars = conn.execute("SELECT COUNT(*) FROM daily_bars").fetchone()[0]
                stocks = conn.execute("SELECT COUNT(*) FROM stocks").fetchone()[0]
                schema_version = conn.execute("PRAGMA user_version").fetchone()[0]
            finally:
                conn.close()
        except sqlite3.Error:
            bars = stocks = schema_version = 0
    backend_open = port_open(BACKEND_PORT)
    frontend_open = port_open(FRONTEND_PORT)
    backend_ready = False
    if backend_open:
        try:
            health = http_json(f"http://127.0.0.1:{BACKEND_PORT}/api/health")
            backend_ready = health.get("name") == "nine-quarter" and bool(health.get("ready"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            backend_ready = False
    python_ok = python_runtime_ok()
    node_ok = node_runtime_ok()
    data_state = data_readiness(
        db, min_coverage=_coverage_threshold(root))
    return Status(
        root=root, python_ok=python_ok, node_ok=node_ok,
        winget_ok=winget_executable() is not None, venv_python=py,
        python_deps=python_deps_ok(py) if py else False,
        node_modules=(root / "frontend" / "node_modules" / "next").exists(),
        npm_ok=npm_executable() is not None and node_ok,
        frontend_build=frontend_built(root),
        db_exists=db_exists, schema_version=schema_version,
        version=release_version(root), bars=bars, stocks=stocks,
        data_ready=data_state["ready"], data_coverage=data_state["coverage"],
        data_detail=data_state["detail"],
        ai=read_ai_config(root),
        backend_open=backend_open, frontend_open=frontend_open,
        backend_ready=backend_ready,
        frontend_ready=url_ok(
            f"http://127.0.0.1:{FRONTEND_PORT}/", contains=FRONTEND_TITLE
        ) if frontend_open else False,
    )


def _kill_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, creationflags=_NO_WINDOW)
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def decode_child_output(data: bytes) -> str:
    """优先 UTF-8，兼容传统 Windows GBK 输出，也支持 UTF-8 运行器测试。"""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        preferred = locale.getpreferredencoding(False) or "gbk"
        # 有些终端默认 UTF-8，却会运行以 GBK 编码输出的 Windows 子进程。
        # 必须先用严格解码判断，不能一开始 errors=replace 造成中文乱码。
        for encoding in dict.fromkeys((preferred, "gbk", "cp936")):
            try:
                return data.decode(encoding)
            except (UnicodeDecodeError, LookupError):
                continue
        return data.decode(preferred, errors="replace")


def run_step(cmd: list[str], cwd: Path, log, stop: threading.Event | None = None,
             env: dict | None = None) -> int:
    """执行命令并把输出逐行回调；stop 置位时终止整棵进程树。返回退出码。"""
    child_env = dict(os.environ)
    if env:
        child_env.update(env)
    child_env.setdefault("PYTHONIOENCODING", "utf-8")
    child_env.setdefault("PYTHONUTF8", "1")
    try:
        proc = subprocess.Popen(
            [str(c) for c in cmd], cwd=str(cwd), env=child_env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            bufsize=0, creationflags=_NO_WINDOW)
    except OSError as e:
        log(f"无法启动命令：{e}")
        return -1

    q: queue.Queue = queue.Queue()

    def _reader():
        try:
            for raw_line in proc.stdout:
                q.put(decode_child_output(raw_line.rstrip(b"\r\n")))
        finally:
            q.put(None)

    threading.Thread(target=_reader, daemon=True).start()
    while True:
        if stop is not None and stop.is_set():
            log("已中止。")
            _kill_tree(proc.pid)
            proc.wait(timeout=10)
            return -1
        try:
            item = q.get(timeout=0.2)
        except queue.Empty:
            if proc.poll() is not None and q.empty():
                break
            continue
        if item is None:
            break
        log(item)
    return proc.wait()


def create_venv(root: Path, log, stop=None) -> int:
    command = python_command()
    if not command:
        log("未找到可用的 Python 3.12+，请先完成前置环境安装。")
        return -1
    return run_step(command + ["-m", "venv", ".venv"], Path(root), log, stop)


def install_python_deps(root: Path, log, stop=None) -> int:
    py = venv_python(Path(root))
    if py is None:
        log("虚拟环境不存在。")
        return -1
    return run_step([str(py), "-m", "pip", "install", "-r", "requirements.txt"],
                    Path(root), log, stop)


def install_node_deps(root: Path, log, stop=None) -> int:
    npm = npm_executable()
    if not npm:
        log("未找到 npm，请先安装 Node.js。")
        return -1
    return run_step([npm, "ci"], Path(root) / "frontend", log, stop)


def build_frontend(root: Path, log, stop=None) -> int:
    npm = npm_executable()
    if npm is None:
        log("未找到 npm，请先安装 Node.js。")
        return -1
    rc = run_step([npm, "run", "build"], Path(root) / "frontend", log, stop)
    if rc != 0:
        return rc
    try:
        write_frontend_build_stamp(root)
    except OSError as exc:
        log(f"前端构建完成，但写入构建标记失败：{exc}")
        return -1
    return 0


def prepare_environment(root: Path, log, stop=None) -> int:
    """按需准备环境：已安装的依赖和仍然有效的构建都不重复执行。"""
    root = Path(root)
    log("检查前置环境（已安装的组件会跳过）…")
    if ensure_prerequisites(log, stop) != 0:
        return -1
    if venv_python(root) is None:
        log("创建虚拟环境 .venv …")
        if create_venv(root, log, stop) != 0:
            return -1
    py = venv_python(root)
    if py is None:
        log("虚拟环境创建失败。")
        return -1
    if python_deps_ok(py):
        log("后端依赖已就绪，跳过安装。")
    else:
        log("安装后端依赖（pip install -r requirements.txt）…")
        if install_python_deps(root, log, stop) != 0:
            return -1
    if (root / "frontend" / "node_modules" / "next").exists():
        log("前端依赖已就绪，跳过安装。")
    else:
        log("安装前端依赖（npm ci）…")
        if install_node_deps(root, log, stop) != 0:
            return -1
    if frontend_built(root):
        log("前端构建已是最新，跳过构建。")
        return 0
    log("构建前端生产版本（npm run build）…")
    return build_frontend(root, log, stop)


def init_database(root: Path, log, stop=None) -> int:
    py = venv_python(Path(root))
    if py is None:
        return -1
    return run_step([str(py), "-m", "backend.cli", "init"], Path(root), log, stop)


def backfill_data(root: Path, log, stop=None) -> int:
    py = venv_python(Path(root))
    if py is None:
        return -1
    rc = run_step([str(py), "-m", "backend.cli", "backfill"], Path(root), log, stop)
    if rc != 0:
        return rc
    state = data_readiness(_db_path(Path(root)))
    log(f"数据校验：{state['detail']}")
    if not state["ready"]:
        log("数据未完整，暂不能进入 AI 配置；请重跑回填补齐缺失数据。")
        return -1
    log("数据校验通过，可以进入 AI 配置。")
    return 0


def refresh_stock_info(root: Path, log, stop=None) -> int:
    py = venv_python(Path(root))
    if py is None:
        return -1
    return run_step([str(py), "-m", "backend.cli", "info"], Path(root), log, stop)


def run_daily(root: Path, log, stop=None) -> int:
    py = venv_python(Path(root))
    if py is None:
        return -1
    return run_step([str(py), "-m", "backend.cli", "daily"], Path(root), log, stop)


def run_intraday(root: Path, log, stop=None) -> int:
    py = venv_python(Path(root))
    if py is None:
        return -1
    return run_step([str(py), "-m", "backend.cli", "intraday"], Path(root), log, stop)


def run_gap_audit(root: Path, log, stop=None) -> int:
    """只读缺口审计：输出最近 60 个交易日的缺失/异常/停牌统计。"""
    py = venv_python(Path(root))
    if py is None:
        return -1
    return run_step([str(py), "-m", "backend.cli", "gaps", "--days", "60"],
                    Path(root), log, stop)


def _spawn(cmd: list[str], cwd: Path, log_path: Path):
    log_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(log_path, "a", encoding="utf-8")
    return subprocess.Popen(
        [str(c) for c in cmd], cwd=str(cwd), stdout=fh, stderr=subprocess.STDOUT,
        creationflags=_NO_WINDOW)


def start_backend(root: Path, log_path: Path):
    py = venv_python(Path(root))
    if py is None:
        raise RuntimeError("虚拟环境不存在，请先完成环境准备")
    return _spawn([str(py), "-m", "backend.cli", "serve", "--port", str(BACKEND_PORT)],
                  Path(root), log_path)


def start_frontend(root: Path, log_path: Path):
    if not frontend_built(root):
        if (Path(root) / "frontend" / ".next" / "BUILD_ID").is_file():
            raise RuntimeError("前端源码已更新，现有生产构建已过期，请重新完成环境准备")
        raise RuntimeError("缺少前端生产构建 .next/BUILD_ID，请先完成环境准备")
    npm = npm_executable()
    if not npm:
        raise RuntimeError("未找到 npm，请先安装 Node.js")
    return _spawn([npm, "run", "start"], Path(root) / "frontend", log_path)


def stop_process(proc) -> None:
    if proc is None or proc.poll() is not None:
        return
    _kill_tree(proc.pid)
