"""nine-quarter 桌面启动器界面：首次引导 + 运行控制台。

设计目标：双击即用；首次自动引导（环境 → 数据 → AI → 启动），
之后直接进控制台，可起停前后端、看状态与日志。
"""
from __future__ import annotations

import queue
import threading
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import messagebox

from . import core
from .background import AnimatedBackground

BG = "#0e1520"
CARD = "#16202e"
CARD_ALT = "#1b2738"
LINE = "#243349"
TEXT = "#e7eef7"
SUB = "#93a4bb"
ACCENT = "#3b82f6"
OK = "#22c55e"
WARN = "#f59e0b"
BAD = "#ef4444"
FONT = "Microsoft YaHei UI"
LOG_FONT = FONT  # Consolas lacks CJK glyphs and renders Chinese log lines as boxes.


class App(tk.Tk):
    def __init__(self, root_dir: Path):
        super().__init__()
        self.root_dir = Path(root_dir)
        self.title("nine-quarter 启动器")
        self.minsize(860, 560)
        self.configure(bg=BG)
        self._background = AnimatedBackground(self, takefocus=False)
        self._background.place(x=0, y=0, relwidth=1, relheight=1)
        self._log_q: queue.Queue = queue.Queue()
        self._busy = False
        self._stop = threading.Event()
        self._backend = None
        self._frontend = None
        self._starting = False
        self._service_watch_stop = threading.Event()
        self._status: core.Status | None = None
        self._step = 0
        self._build()
        self._fit_window()
        self.after(80, self._pump)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.refresh_status(initial=True)

    # ---------- 基础组件 ----------

    def _card(self, parent, **kw):
        return tk.Frame(parent, bg=CARD, highlightbackground=LINE,
                        highlightthickness=1, **kw)

    def _label(self, parent, text, size=10, color=TEXT, bold=False, **kw):
        return tk.Label(parent, text=text, bg=parent["bg"], fg=color,
                        font=(FONT, size, "bold" if bold else "normal"), **kw)

    def _button(self, parent, text, command, primary=False, width=None):
        options = dict(
            text=text, command=command, bg=ACCENT if primary else CARD_ALT,
            fg="#ffffff" if primary else TEXT,
            activebackground="#2f6fd0" if primary else LINE,
            activeforeground="#ffffff", relief="flat", bd=0,
            font=(FONT, 10), padx=12, pady=7, cursor="hand2",
            disabledforeground=SUB)
        if width is not None:
            options["width"] = width
        return tk.Button(parent, **options)

    def _fit_left_panel(self, event):
        # 高 DPI 下内容可能比可视宽度更宽；保留内容宽度并允许横向滚动，
        # 避免按钮被直接裁掉。
        width = max(event.width, self.panel.winfo_reqwidth())
        self._left_canvas.itemconfigure(self._left_window, width=width)
        self._sync_left_scroll()

    def _sync_left_scroll(self, _event=None):
        """内容超出可视高度/宽度时显示滚动条，否则隐藏。"""
        try:
            bbox = self._left_canvas.bbox("all")
            if not bbox:
                return
            self._left_canvas.configure(scrollregion=bbox)
            need_v = bbox[3] > self._left_canvas.winfo_height() + 1
            need_h = bbox[2] > self._left_canvas.winfo_width() + 1
            shown_v = bool(self._left_scroll.winfo_manager())
            shown_h = bool(self._left_hscroll.winfo_manager())
            if need_v and not shown_v:
                self._left_scroll.grid(row=0, column=1, sticky="ns")
            elif not need_v and shown_v:
                self._left_scroll.grid_remove()
            if need_h and not shown_h:
                self._left_hscroll.grid(row=1, column=0, columnspan=2, sticky="ew")
            elif not need_h and shown_h:
                self._left_hscroll.grid_remove()
        except tk.TclError:
            pass

    def _on_left_wheel(self, event):
        try:
            bbox = self._left_canvas.bbox("all")
            if not bbox or bbox[3] <= self._left_canvas.winfo_height():
                return None
        except tk.TclError:
            return None
        delta = int(getattr(event, "delta", 0))
        if delta == 0:
            return None
        steps = max(1, abs(delta) // 120) * (-1 if delta > 0 else 1)
        self._left_canvas.yview_scroll(steps, "units")
        return "break"

    def _bind_left_wheel(self, widget=None):
        """Tk 的滚轮只发给指针下的控件，需要给左栏全部子控件补绑定。"""
        widget = widget if widget is not None else self.panel
        widget.bind("<MouseWheel>", self._on_left_wheel)
        for child in widget.winfo_children():
            self._bind_left_wheel(child)
        if widget is self.panel:
            try:
                self.after_idle(self._sync_left_scroll)
            except tk.TclError:
                pass

    def _build(self):
        head = tk.Frame(self, bg=BG)
        head.pack(fill="x", padx=22, pady=(18, 10))
        self._label(head, "●", size=15, color=ACCENT).pack(side="left")
        self._label(head, " nine-quarter", size=19, bold=True, color=ACCENT).pack(side="left")
        self._label(head, "  AI 股票筛选与模拟投资 · 个人研究 · 非实盘",
                    size=10, color=SUB).pack(side="left", pady=(8, 0))
        self._mode_label = self._label(head, "", size=10, color=SUB)
        self._mode_label.pack(side="right")

        body = tk.Frame(self, bg=BG)
        body.pack(fill="both", expand=True, padx=22)
        self.left = tk.Frame(body, bg=BG, width=446)
        self.left.pack(side="left", fill="both", expand=False)
        self.left.pack_propagate(False)
        self.left.grid_rowconfigure(0, weight=1)
        self.left.grid_columnconfigure(0, weight=1)

        self._left_canvas = tk.Canvas(self.left, bg=BG, bd=0,
                                      highlightthickness=0)
        self._left_scroll = tk.Scrollbar(
            self.left, orient="vertical", command=self._left_canvas.yview,
            width=10, bg=CARD_ALT, troughcolor=BG, activebackground=ACCENT,
            highlightthickness=0, bd=0, relief="flat")
        self._left_hscroll = tk.Scrollbar(
            self.left, orient="horizontal", command=self._left_canvas.xview,
            width=10, bg=CARD_ALT, troughcolor=BG, activebackground=ACCENT,
            highlightthickness=0, bd=0, relief="flat")
        self._left_canvas.configure(yscrollcommand=self._left_scroll.set,
                                    xscrollcommand=self._left_hscroll.set)
        self._left_canvas.grid(row=0, column=0, sticky="nsew")
        self._left_scroll.grid(row=0, column=1, sticky="ns")
        self.panel = tk.Frame(self._left_canvas, bg=BG)
        self._left_window = self._left_canvas.create_window(
            (0, 0), window=self.panel, anchor="nw")
        self.panel.bind("<Configure>", self._sync_left_scroll)
        self._left_canvas.bind("<Configure>", self._fit_left_panel)
        self._left_canvas.bind("<MouseWheel>", self._on_left_wheel)

        right = tk.Frame(body, bg=BG)
        right.pack(side="left", fill="both", expand=True, padx=(16, 0))

        logcard = self._card(right)
        logcard.pack(fill="both", expand=True)
        bar = tk.Frame(logcard, bg=CARD)
        bar.pack(fill="x", padx=14, pady=(12, 6))
        self._label(bar, "运行日志", size=11, bold=True).pack(side="left")
        self._button(bar, "清空", lambda: self.log_text.delete("1.0", "end"),
                     width=6).pack(side="right")
        logbody = tk.Frame(logcard, bg=CARD)
        logbody.pack(fill="both", expand=True, padx=(12, 10), pady=(0, 12))
        self.log_text = tk.Text(logbody, bg="#0b121c", fg="#c9d6e6", bd=0,
                                font=(LOG_FONT, 9), wrap="word", height=10,
                                insertbackground=TEXT, padx=12, pady=10)
        self.log_scroll = tk.Scrollbar(
            logbody, orient="vertical", command=self.log_text.yview,
            width=10, bg=CARD_ALT, troughcolor="#0b121c",
            activebackground=ACCENT, highlightthickness=0, bd=0, relief="flat")
        self.log_text.configure(yscrollcommand=self.log_scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        self.log_scroll.pack(side="right", fill="y", padx=(6, 0))
        self.log_text.configure(state="disabled")

        foot = tk.Frame(self, bg=BG)
        foot.pack(fill="x", padx=22, pady=12)
        self._label(foot, "后端 8000 · 前端 3100 · 关闭窗口时会询问是否停止服务",
                    size=9, color=SUB).pack(side="left")
        self._button(foot, "刷新状态", self.refresh_status, width=10).pack(side="right")

    def _fit_window(self):
        """按当前 DPI 下的实际内容宽度开窗，避免高缩放下右侧控件被截掉。"""
        self.update_idletasks()
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        width = max(1040, self.winfo_reqwidth() + 24)
        height = max(700, self.winfo_reqheight() + 24)
        width = max(860, min(width, screen_w - 80))
        height = max(560, min(height, screen_h - 100))
        x = max(0, (screen_w - width) // 2)
        y = max(0, (screen_h - height) // 2)
        self.geometry(f"{width}x{height}+{x}+{y}")

    # ---------- 日志 ----------

    def log(self, message: str):
        self._log_q.put(str(message))

    def _ui_call(self, fn):
        """从工作线程调度到 UI 线程；窗口已销毁时静默忽略。"""
        try:
            self.after(0, fn)
        except (tk.TclError, RuntimeError):
            pass

    def _pump(self):
        try:
            while True:
                msg = self._log_q.get_nowait()
                self.log_text.configure(state="normal")
                self.log_text.insert("end", msg + "\n")
                if int(self.log_text.index("end-1c").split(".")[0]) > 2000:
                    self.log_text.delete("1.0", "500.0")
                self.log_text.see("end")
                self.log_text.configure(state="disabled")
        except queue.Empty:
            pass
        except tk.TclError:
            return
        try:
            self.after(80, self._pump)
        except tk.TclError:
            pass

    # ---------- 状态 ----------

    def refresh_status(self, initial=False):
        def work():
            st = core.detect(self.root_dir)
            self._ui_call(lambda: self._apply_status(st, initial))
        threading.Thread(target=work, daemon=True).start()

    def _apply_status(self, st: core.Status, initial=False):
        self._status = st
        try:
            if initial:
                self.log(f"项目目录：{st.root}")
                if st.needs_setup:
                    self._step = self._first_incomplete(st)
                    self.log("检测到尚未完成初始化，进入首次引导。")
                else:
                    self.log("环境已就绪。")
            self._render()
        except tk.TclError:
            pass

    @staticmethod
    def _first_incomplete(st: core.Status) -> int:
        """引导直接停在第一个未完成的步骤，已完成的不再重复点。"""
        if not (st.python_ok and st.node_ok and st.venv_python and st.python_deps
                and st.node_modules and st.npm_ok and st.frontend_build):
            return 0
        if not st.data_ready:
            return 1
        if not st.ai.get("configured"):
            return 2
        return 3

    def _pill(self, parent, name, ok, detail=""):
        row = tk.Frame(parent, bg=CARD)
        row.pack(fill="x", pady=3)
        dot = tk.Label(row, text="●", bg=CARD, fg=OK if ok else BAD, font=(FONT, 11))
        dot.pack(side="left")
        self._label(row, f" {name}", size=10).pack(side="left")
        self._label(row, detail, size=9, color=SUB).pack(side="right")

    def _render(self):
        for w in self.panel.winfo_children():
            w.destroy()
        st = self._status
        if st is None:
            self._label(self.panel, "正在检测环境…", color=SUB).pack(anchor="w")
            return
        if st.needs_setup:
            self._mode_label.configure(text="首次引导")
            self._render_wizard(st)
        else:
            self._mode_label.configure(text="控制台")
            self._render_console(st)
        self._bind_left_wheel()

    # ---------- 首次引导 ----------

    def _render_wizard(self, st: core.Status):
        titles = ["1 环境准备", "2 行情数据", "3 AI 配置", "4 启动"]
        self._step_rows = []
        nav = self._card(self.panel)
        nav.pack(fill="x", pady=(0, 12))
        inner = tk.Frame(nav, bg=CARD)
        inner.pack(fill="x", padx=14, pady=12)
        for i, t in enumerate(titles):
            active = i == self._step
            row_bg = CARD_ALT if active else CARD
            row = tk.Frame(inner, bg=row_bg, highlightthickness=1,
                           highlightbackground=ACCENT if active else LINE)
            row.pack(fill="x", pady=3)
            self._step_rows.append(row)
            accent = tk.Frame(row, width=3, bg=ACCENT if active else (OK if i < self._step else LINE))
            accent.pack(side="left", fill="y")
            self._label(row, f"  {t}", size=10,
                        color=ACCENT if active else (OK if i < self._step else SUB),
                        bold=active).pack(anchor="w", pady=5)

        card = self._card(self.panel)
        card.pack(fill="both", expand=True)
        box = tk.Frame(card, bg=CARD)
        box.pack(fill="both", expand=True, padx=16, pady=14)

        if self._step == 0:
            self._label(box, "环境准备", size=13, bold=True).pack(anchor="w")
            self._label(box, "检查并自动安装 Python、Node.js，再准备项目依赖。",
                        size=9, color=SUB).pack(anchor="w", pady=(2, 10))
            self._pill(box, "Python 3.12+", st.python_ok)
            self._pill(box, "Node.js 20+", st.node_ok)
            self._pill(box, "winget 自动安装", st.winget_ok)
            self._pill(box, "虚拟环境 .venv", st.venv_python is not None)
            self._pill(box, "后端依赖", st.python_deps)
            self._pill(box, "Node.js / npm", st.npm_ok)
            self._pill(box, "前端依赖 node_modules", st.node_modules)
            self._pill(box, "前端生产构建", st.frontend_build)
            if not st.winget_ok and not (st.python_ok and st.node_ok):
                self._label(box, "未检测到 winget：请安装 Microsoft 应用安装器，或手动访问 "
                                 "python.org / nodejs.org 安装后点「刷新状态」。",
                            size=9, color=WARN).pack(anchor="w", pady=(8, 0))
            btns = tk.Frame(box, bg=CARD)
            btns.pack(fill="x", pady=(14, 0))
            self._button(btns, "一键安装并准备环境", self._task_env, primary=True).pack(side="left")
            self._button(btns, "下一步", lambda: self._goto(1), width=10).pack(side="left", padx=8)
        elif self._step == 1:
            self._label(box, "行情数据", size=13, bold=True).pack(anchor="w")
            self._label(box, "首次回填约 15～20 分钟，可中断，重跑会续传。",
                        size=9, color=SUB).pack(anchor="w", pady=(2, 10))
            self._pill(box, "数据库", st.db_exists)
            self._pill(box, "日线数据", st.data_ready, f"{st.bars} 条 / {st.stocks} 只")
            self._label(box, st.data_detail, size=9,
                        color=OK if st.data_ready else WARN).pack(anchor="w", pady=(4, 0))
            btns = tk.Frame(box, bg=CARD)
            btns.pack(fill="x", pady=(14, 0))
            self._button(btns, "初始化并回填", self._task_data, primary=True).pack(side="left")
            self._button(btns, "中止", self._request_stop, width=8).pack(side="left", padx=8)
        elif self._step == 2:
            self._label(box, "AI 配置", size=13, bold=True).pack(anchor="w")
            self._label(box, "未配置也能运行，但不会产生 AI 选股与订单。",
                        size=9, color=SUB).pack(anchor="w", pady=(2, 10))
            ai = st.ai
            self.ai_base = self._entry(box, "接口地址", ai["base_url"] or core.ARK_BASE_URL)
            self.ai_model = self._entry(box, "模型 / 接入点", ai["model"])
            self.ai_key = self._entry(box, "API Key",
                                      "", show="*",
                                      hint=(f"已配置 {ai['key_masked']}，留空保持不变"
                                            if ai["key_configured"] else "填写 API Key"))
            btns = tk.Frame(box, bg=CARD)
            btns.pack(fill="x", pady=(14, 0))
            self._button(btns, "测试连接", self._task_ai_test, width=10).pack(side="left")
            self._button(btns, "保存并继续", self._task_ai_save, primary=True).pack(side="left", padx=8)
            self._button(btns, "暂不配置", lambda: self._goto(3), width=10).pack(side="left")
        else:
            self._label(box, "准备完成", size=13, bold=True).pack(anchor="w")
            self._label(box, "启动后端与前端，并自动打开浏览器。",
                        size=9, color=SUB).pack(anchor="w", pady=(2, 10))
            self._pill(box, "后端依赖", st.python_deps)
            self._pill(box, "前端依赖", st.node_modules)
            self._pill(box, "前端生产构建", st.frontend_build)
            self._pill(box, "行情数据", st.data_ready, f"{st.bars} 条")
            self._pill(box, "AI 配置", bool(st.ai.get("configured")),
                       st.ai.get("model") or "未配置")
            btns = tk.Frame(box, bg=CARD)
            btns.pack(fill="x", pady=(14, 0))
            self._button(btns, "启动并打开页面", self._start_all, primary=True).pack(side="left")
            self._button(btns, "返回修改", lambda: self._goto(0), width=10).pack(side="left", padx=8)

    def _entry(self, parent, label, value, show=None, hint=""):
        wrap = tk.Frame(parent, bg=CARD)
        wrap.pack(fill="x", pady=5)
        self._label(wrap, label, size=9, color=SUB).pack(anchor="w")
        e = tk.Entry(wrap, bg="#0b121c", fg=TEXT, insertbackground=TEXT,
                     relief="flat", font=(FONT, 10), show=show or "")
        e.pack(fill="x", ipady=6, pady=(3, 0))
        e.insert(0, value)
        if hint:
            self._label(wrap, hint, size=8, color=SUB).pack(anchor="w", pady=(2, 0))
        return e

    def _goto(self, step: int):
        self._step = step
        self._render()

    # ---------- 控制台 ----------

    def _render_console(self, st: core.Status):
        card = self._card(self.panel)
        card.pack(fill="x")
        box = tk.Frame(card, bg=CARD)
        box.pack(fill="x", padx=16, pady=14)
        self._label(box, "运行状态", size=13, bold=True).pack(anchor="w", pady=(0, 8))
        self._pill(box, f"后端 :{core.BACKEND_PORT}", st.backend_ready,
                   "已就绪" if st.backend_ready else ("端口被占用" if st.backend_open else "未启动"))
        self._pill(box, f"前端 :{core.FRONTEND_PORT}", st.frontend_ready,
                   "已就绪" if st.frontend_ready else ("端口被占用" if st.frontend_open else "未启动"))
        self._pill(box, "AI 配置", bool(st.ai.get("configured")),
                   st.ai.get("model") or "未配置")
        self._pill(box, "行情数据", st.bars > 0, f"{st.bars} 条日线 / {st.stocks} 只")

        actions = self._card(self.panel)
        actions.pack(fill="x", pady=(12, 0))
        ab = tk.Frame(actions, bg=CARD)
        ab.pack(fill="x", padx=16, pady=14)
        self._label(ab, "操作", size=13, bold=True).pack(anchor="w", pady=(0, 10))
        grid = tk.Frame(ab, bg=CARD)
        grid.pack(fill="x")
        self._actions_grid = grid
        grid.grid_columnconfigure(0, weight=1, uniform="actions")
        grid.grid_columnconfigure(1, weight=1, uniform="actions")
        buttons = [
            ("启动服务", self._start_all, True),
            ("停止服务", self._stop_all, False),
            ("打开页面", self._open_page, False),
            ("AI 设置", self._open_settings, False),
            ("盘中快照执行", self._task_intraday, False),
            ("盘后完整流程", self._task_daily, False),
            ("中止任务", self._request_stop, False),
            ("重跑首次引导", lambda: self._goto_wizard(), False),
            ("补充行业/市值", self._task_info, False),
            ("数据缺口审计", self._task_gaps, False),
        ]
        for index, (text, command, primary) in enumerate(buttons):
            button = self._button(grid, text, command, primary=primary)
            button.grid(row=index // 2, column=index % 2, sticky="ew",
                        padx=(0, 6) if index % 2 == 0 else (6, 0),
                        pady=(0, 8))

    def _goto_wizard(self):
        self._step = 0
        st = self._status
        if st:
            self._mode_label.configure(text="首次引导")
            for w in self.panel.winfo_children():
                w.destroy()
            self._render_wizard(st)
            self._bind_left_wheel()

    # ---------- 任务 ----------

    def _run(self, name, fn, on_done=None):
        if self._busy:
            self.log("已有任务在执行，请先等待或中止。")
            return
        self._busy = True
        self._stop = threading.Event()
        self.log(f"—— {name} ——")

        def work():
            try:
                rc = fn(self.log, self._stop)
            except Exception as e:  # noqa: BLE001 - 界面需要显示任何失败
                rc = -1
                self.log(f"出错：{e}")
            self._ui_call(lambda: self._done(name, rc, on_done))

        threading.Thread(target=work, daemon=True).start()

    def _done(self, name, rc, on_done):
        self._busy = False
        self.log(f"—— {name} {'完成' if rc == 0 else f'结束（code={rc}）'} ——")
        if on_done:
            on_done(rc)
        self.refresh_status()

    def _request_stop(self):
        self._stop.set()
        self.log("已请求中止…")

    def _task_env(self):
        self._run("环境准备",
                  lambda log, stop: core.prepare_environment(self.root_dir, log, stop),
                  self._after_env)

    def _after_env(self, rc):
        if rc != 0:
            return

        def work():
            st = core.detect(self.root_dir)

            def apply():
                self._status = st
                self._goto(self._first_incomplete(st))
            self._ui_call(apply)
        threading.Thread(target=work, daemon=True).start()

    def _task_data(self):
        def job(log, stop):
            if core.init_database(self.root_dir, log, stop) != 0:
                return -1
            log("开始回填行情（可中断，重跑续传）…")
            return core.backfill_data(self.root_dir, log, stop)
        self._run("行情初始化与回填", job, lambda rc: self._goto(2) if rc == 0 else None)

    def _task_info(self):
        self._run("补充行业/市值", lambda log, stop: core.refresh_stock_info(
            self.root_dir, log, stop))

    def _task_gaps(self):
        self._run("数据缺口审计", lambda log, stop: core.run_gap_audit(
            self.root_dir, log, stop))

    def _task_daily(self):
        self._run("盘后完整流程", lambda log, stop: core.run_daily(self.root_dir, log, stop))

    def _task_intraday(self):
        self._run("盘中快照执行", lambda log, stop: core.run_intraday(
            self.root_dir, log, stop))

    def _ai_form_values(self):
        return (self.ai_base.get().strip(), self.ai_model.get().strip(),
                self.ai_key.get().strip())

    def _task_ai_test(self):
        base, model, key = self._ai_form_values()
        key = key or self._stored_key()

        def job(log, stop):
            ok, msg = core.probe_ai(base, key, model)
            log(("连接成功：" if ok else "连接失败：") + msg)
            return 0 if ok else -1
        self._run("测试 AI 连接", job)

    def _stored_key(self) -> str:
        import sqlite3
        db = core.db_path(self.root_dir)
        if not db.exists():
            return (core.env_value(self.root_dir, "AI_API_KEY")
                    or core.env_value(self.root_dir, "ARK_API_KEY"))
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key='ai_api_key'").fetchone()
            conn.close()
            if row:
                return row[0]
        except sqlite3.Error:
            pass
        return (core.env_value(self.root_dir, "AI_API_KEY")
                or core.env_value(self.root_dir, "ARK_API_KEY"))

    def _task_ai_save(self):
        base, model, key = self._ai_form_values()
        if not base or not model:
            messagebox.showwarning("缺少信息", "接口地址与模型名必填。")
            return
        if not key and not self._stored_key():
            messagebox.showwarning("缺少信息", "请填写 API Key。")
            return

        def job(log, stop):
            core.save_ai_config(self.root_dir, base, model, key)
            log("已保存到本机数据库，后端启动后自动生效。")
            return 0
        self._run("保存 AI 配置", job, lambda rc: self._goto(3) if rc == 0 else None)

    # ---------- 服务起停 ----------

    def _start_all(self):
        if self._starting:
            self.log("启动流程正在进行中，请稍候…")
            return
        self._starting = True
        st = self._status
        started = []
        self._service_watch_stop.set()
        self._service_watch_stop = threading.Event()
        try:
            if st and st.backend_ready:
                self.log("后端已就绪，跳过启动。")
            elif st and st.backend_open:
                self.log("后端端口已占用，等待应用级健康校验。")
            else:
                self._backend = core.start_backend(
                    self.root_dir, self.root_dir / "logs" / "launcher-backend.log")
                started.append(self._backend)
                self.log(f"后端已启动（PID {self._backend.pid}），日志 logs/launcher-backend.log")
            if st and st.frontend_ready:
                self.log("前端已就绪，跳过启动。")
            elif st and st.frontend_open:
                self.log("前端端口已占用，等待页面健康校验。")
            else:
                self._frontend = core.start_frontend(
                    self.root_dir, self.root_dir / "logs" / "launcher-frontend.log")
                started.append(self._frontend)
                self.log(f"前端已启动（PID {self._frontend.pid}），日志 logs/launcher-frontend.log")
        except Exception as e:  # noqa: BLE001
            for proc in started:
                core.stop_process(proc)
            self._backend = self._frontend = None
            self._starting = False
            messagebox.showerror("启动失败", str(e))
            return

        self.log("等待后端健康检查与前端页面就绪…")
        self.after(1500, self.refresh_status)
        backend_proc, frontend_proc = self._backend, self._frontend

        def wait_ready():
            ok, message = core.wait_until_ready(
                self.root_dir, backend_proc, frontend_proc, timeout=60)
            if ok:
                self._ui_call(self._ready_opened)
            else:
                self._ui_call(lambda: self._service_failed(message))

        threading.Thread(target=wait_ready, daemon=True).start()
        self._watch_services()

    def _ready_opened(self):
        self._starting = False
        if self._service_watch_stop.is_set():
            return
        self.log("服务已就绪，打开页面。")
        self.refresh_status()
        self._open_page()

    def _service_failed(self, message):
        self._starting = False
        self.log(f"服务未就绪：{message}")
        messagebox.showerror("服务未就绪", message)
        self.refresh_status()

    def _watch_services(self):
        backend_proc, frontend_proc = self._backend, self._frontend
        if backend_proc is None and frontend_proc is None:
            return
        stop = self._service_watch_stop

        def watch():
            while not stop.wait(2):
                exited = []
                if backend_proc is not None and backend_proc.poll() is not None:
                    exited.append("后端")
                if frontend_proc is not None and frontend_proc.poll() is not None:
                    exited.append("前端")
                if exited:
                    message = f"{'、'.join(exited)}提前退出，请查看 logs/launcher-*.log"
                    self._ui_call(lambda: self._service_exited(message))
                    return

        threading.Thread(target=watch, daemon=True).start()

    def _service_exited(self, message):
        self.log(message)
        self.refresh_status()

    def _stop_all(self):
        self._starting = False
        self._service_watch_stop.set()
        stopped = []
        if self._backend is not None:
            core.stop_process(self._backend)
            stopped.append("后端")
        if self._frontend is not None:
            core.stop_process(self._frontend)
            stopped.append("前端")
        self._backend = self._frontend = None
        if stopped:
            self.log(f"已停止由启动器拉起的服务（{'、'.join(stopped)}）。")
        else:
            self.log("没有由启动器拉起的服务；外部或此前保留的服务不会被停止。")
        self.after(1200, self.refresh_status)

    def _open_page(self):
        webbrowser.open(f"http://127.0.0.1:{core.FRONTEND_PORT}/")

    def _open_settings(self):
        webbrowser.open(f"http://127.0.0.1:{core.FRONTEND_PORT}/settings")

    def destroy(self):
        if hasattr(self, "_background"):
            self._background.stop()
        super().destroy()

    def _on_close(self):
        running = (self._backend and self._backend.poll() is None) or \
                  (self._frontend and self._frontend.poll() is None)
        if running:
            stop = messagebox.askyesnocancel(
                "退出", "服务仍在运行。\n\n是：停止服务并退出\n否：保留服务，仅关闭启动器")
            if stop is None:
                return
            if stop:
                self._stop_all()
        self.destroy()


def main(root_dir: Path | None = None):
    app = App(core.project_root(root_dir))
    app.mainloop()
