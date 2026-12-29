"""Modern CustomTkinter desktop front-end (v4.0 · 全自动多作业).

Key improvements over v2.0:
- Stronger Edge/Playwright load stability: no_viewport when maximized, retry and
  network/proxy diagnostics, safe cache cleanup, Sessions_Encrypted cleanup, and
  one-click recovery on blank/error pages.
- Clearer task-specification workflow: live non-blocking browser state sync,
  auto-detected course dropdown + recent courses, plain-language/number/range
  task input with explicit match feedback, row-click checkboxes, quick filters,
  and an optional .txt/.json import button (no longer required).
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable

import tkinter as tk
from tkinter import filedialog, messagebox

import customtkinter as ctk
from playwright.sync_api import sync_playwright
from tkinterdnd2 import DND_FILES, TkinterDnD

import core
import ai_engine

BG = "#F3F6FB"
CARD = "#FFFFFF"
INK = "#0F172A"
MUTED = "#64748B"
FAINT = "#94A3B8"
PRIMARY = "#2563EB"
PRIMARY_HOVER = "#1D4ED8"
BLUE_SOFT = "#E0EAFF"
BLUE_ROW = "#EFF6FF"
GREEN = "#15803D"
GREEN_HOVER = "#166534"
GREEN_SOFT = "#DCFCE7"
AMBER = "#B45309"
AMBER_SOFT = "#FEF3C7"
RED = "#DC2626"
RED_SOFT = "#FEE2E2"
SLATE_SOFT = "#EEF2F7"
BORDER = "#E2E8F0"
LOG_BG = "#0F172A"
LOG_FG = "#DDE6F3"
ROW_BG = "#F8FAFC"
FONT_FAMILY = "Microsoft YaHei UI"
MAX_RECENT_COURSES = 8
POLL_INTERVAL_MS = 2000
ANSWER_MODE_FEEDBACK = "feedback"
ANSWER_MODE_DEEPSEEK = "deepseek"
MODE_LABELS = {
    ANSWER_MODE_FEEDBACK: "标准答案回显重做（全自动·默认）",
    ANSWER_MODE_DEEPSEEK: "DeepSeek AI 首轮 + 自动订正",
}


def font(size: int, weight: str = "normal") -> ctk.CTkFont:
    return ctk.CTkFont(family=FONT_FAMILY, size=size, weight=weight)


def app_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def resource_path(rel: str) -> Path | None:
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / rel)
    candidates.extend(
        [app_root() / rel, app_root().parent / rel, app_root().parent.parent / rel]
    )
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def local_data_dir() -> Path:
    candidates = [
        app_root() / "data",
        Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        / "XuexitongHelper",
    ]
    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            probe = candidate / ".write-test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return candidate
        except OSError:
            continue
    return candidates[0]


def make_temp_dir() -> Path:
    p = local_data_dir() / "temp"
    p.mkdir(parents=True, exist_ok=True)
    os.environ["TEMP"] = str(p)
    os.environ["TMP"] = str(p)
    return p


def parse_task_file(path: str | Path) -> list[str]:
    p = Path(path)
    raw = p.read_text(encoding="utf-8-sig")
    if p.suffix.lower() == ".json":
        data = json.loads(raw)
        if isinstance(data, str):
            data = [data]
        elif isinstance(data, dict):
            data = data.get("tasks") or data.get("作业清单") or data.get("作业") or []
        if not isinstance(data, list):
            raise ValueError('JSON 必须是字符串数组，或 {"tasks": ["第一章", ...]}')
        names: list[str] = []
        for x in data:
            if isinstance(x, str):
                names.append(x)
            elif isinstance(x, dict):
                names.append(str(x.get("title") or x.get("name") or x.get("标题") or ""))
        return core.split_task_queries("\n".join(names))
    return core.split_task_queries(raw)


def _page_kind_badge(kind: str) -> tuple[str, str, str]:
    return {
        "login": ("等待登录", AMBER_SOFT, AMBER),
        "personal_space": ("个人空间", BLUE_SOFT, PRIMARY),
        "course": ("课程首页", BLUE_SOFT, PRIMARY),
        "work_list": ("作业列表", GREEN_SOFT, GREEN),
        "work_detail": ("查看/记录页", AMBER_SOFT, AMBER),
        "attempt": ("作答页", AMBER_SOFT, AMBER),
        "new_ui": ("新版界面 mooc2", RED_SOFT, RED),
        "error": ("加载失败", RED_SOFT, RED),
        "empty": ("空白页", AMBER_SOFT, AMBER),
    }.get(kind, ("其他页面", SLATE_SOFT, MUTED))


class BrowserWorker:
    """Single-thread Playwright owner so sync_playwright never blocks Tkinter."""

    def __init__(
        self, profile_dir: Path, ui_dispatch: Callable[[Callable[[], None]], None]
    ) -> None:
        self.profile_dir = profile_dir
        self.ui_dispatch = ui_dispatch
        self._queue: queue.Queue[tuple[Any, Any, Any]] = queue.Queue()
        self.pw = None
        self.context = None
        self.page = None
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="PlaywrightWorker"
        )
        self._thread.start()

    def _loop(self) -> None:
        while True:
            item = self._queue.get()
            fn, on_ok, on_err = item
            if fn is None:
                self._close_browser()
                if on_ok is not None:
                    on_ok()
                break
            try:
                res = fn(self)
            except Exception as exc:
                if on_err is not None:
                    self.ui_dispatch(lambda e=exc: on_err(e))
            else:
                if on_ok is not None:
                    self.ui_dispatch(lambda r=res: on_ok(r))

    def submit(
        self,
        fn: Callable[[BrowserWorker], Any],
        on_ok: Callable[[Any], None] | None = None,
        on_err: Callable[[Exception], None] | None = None,
    ) -> None:
        self._queue.put((fn, on_ok, on_err))

    def is_idle(self) -> bool:
        return self._queue.empty()

    def shutdown(self) -> None:
        done = threading.Event()
        self._queue.put((None, done.set, None))
        done.wait(timeout=3.0)

    def _is_context_alive(self) -> bool:
        if self.context is None:
            return False
        try:
            _ = list(self.context.pages)
            return True
        except Exception:
            return False

    def is_browser_open(self) -> bool:
        return self._is_context_alive()

    def _close_browser(self) -> None:
        try:
            if self.context is not None:
                self.context.close()
        except Exception:
            pass
        try:
            if self.pw is not None:
                self.pw.stop()
        except Exception:
            pass
        self.context = None
        self.page = None
        self.pw = None

    def ensure_browser(self):
        if self._is_context_alive():
            self.page = core.pick_primary_page(self.context, close_blanks=False)
            return self.context
        if self.context is not None or self.pw is not None:
            self._close_browser()
        self.pw = sync_playwright().start()
        self.context, self.page = core.launch_edge_context(
            self.pw,
            self.profile_dir,
            headless=False,
            extra_args=["--start-maximized"],
        )
        return self.context

    def active_live_pages(self):
        if not self._is_context_alive():
            self._close_browser()
            raise core.WorkflowError(
                "还没有打开学习通（或浏览器已被关闭），请先点左侧“打开学习通并登录”。"
            )
        return [pg for pg in list(self.context.pages) if not pg.is_closed()]


class DnDCTk(ctk.CTk, TkinterDnD.DnDWrapper):
    def __init__(self, *args, **kwargs):
        ctk.CTk.__init__(self, *args, **kwargs)
        self.TkdndVersion = TkinterDnD._require(self)


class AssistantApp:
    def __init__(self, root: ctk.CTk) -> None:
        self.root = root
        self.root.title("学习通作业助手 v4.0")
        self.root.geometry("1260x860")
        self.root.minsize(1120, 740)
        self.root.configure(fg_color=BG)

        self.data_dir = local_data_dir()
        self.profile_dir = self.data_dir / "profile"
        self.result_dir = app_root() / "results"
        self.result_dir.mkdir(parents=True, exist_ok=True)
        make_temp_dir()

        self.settings_file = self.data_dir / "settings.json"
        self.list_url: str | None = None
        self.recent_courses: list[dict[str, str]] = []
        self.ai_api_key: str = ""
        self.ai_base_url: str = ai_engine.DEFAULT_BASE_URL
        self.ai_model: str = ai_engine.DEFAULT_MODEL
        self.ai_thinking: bool = False
        self.ai_auto_submit: bool = True
        self.answer_mode: str = ANSWER_MODE_FEEDBACK
        self.ai_key_file = self.data_dir / "ai_key.dat"
        self._load_settings()
        self._load_ai_key()

        self.worker = BrowserWorker(
            self.profile_dir, lambda fn: self.root.after(0, fn)
        )

        # Browser & course state
        self.browser_open = False
        self.current_snapshot: core.PageSnapshot | None = None
        self.current_course_name: str = ""
        self.current_course_url: str | None = None
        self.detected_courses: list[core.CourseItem] = []
        self._course_map: dict[str, str] = {}
        self._sync_action_fn: Callable[[], None] | None = None
        self._last_auto_work_url: str | None = None
        self._last_auto_space_url: str | None = None
        self._space_retry_count = 0
        self._last_seen_error_event: str | None = None

        # Task list & selection state
        self.all_items: list[core.WorkItem] = []
        self.selected_titles: set[str] = set()
        self.task_checks: list[tuple[tk.BooleanVar, ctk.CTkCheckBox, core.WorkItem, ctk.CTkFrame]] = []
        self.task_row_frames: list[ctk.CTkFrame] = []
        self.pending_queries: list[str] = []
        self.append_mode_var = tk.BooleanVar(value=False)
        self.show_skipped_var = tk.BooleanVar(value=False)
        self.filter_var = tk.StringVar(value="")

        self.busy = False
        self._polling = False
        self._closing = False
        self._poll_job: str | None = None
        self._ai_dialog = None

        self._build_ui()
        self._refresh_course_dropdown()
        self._refresh_run_preview()
        self._refresh_ai_status()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        ico = resource_path("assets/app.ico")
        if ico:
            try:
                self.root.iconbitmap(str(ico))
            except Exception:
                pass
        try:
            self.root.drop_target_register(DND_FILES)
            self.root.dnd_bind("<<Drop>>", self._on_drop_files)
        except Exception:
            pass

        proxy = core.detect_proxy_summary()
        if proxy:
            self.log(f"检测到系统代理已启用：{proxy}（若加载超时请检查代理状态）")
        self._schedule_poll()

    # ------------------------------------------------------------ settings
    def _load_settings(self) -> None:
        try:
            saved = json.loads(self.settings_file.read_text(encoding="utf-8"))
        except Exception:
            return
        candidate = str(saved.get("list_url") or "").strip()
        if core.is_http_url(candidate):
            self.list_url = candidate
        recent = saved.get("recent_courses")
        if isinstance(recent, list):
            for entry in recent:
                if not isinstance(entry, dict):
                    continue
                title = str(entry.get("title") or "").strip()
                url = str(entry.get("list_url") or "").strip()
                if title and core.is_http_url(url):
                    self.recent_courses.append({"title": title, "list_url": url})
            self.recent_courses = self.recent_courses[:MAX_RECENT_COURSES]
        ai = saved.get("ai") if isinstance(saved.get("ai"), dict) else {}
        self.ai_base_url = str(ai.get("base_url") or ai_engine.DEFAULT_BASE_URL).strip()
        self.ai_model = str(ai.get("model") or ai_engine.DEFAULT_MODEL).strip()
        self.ai_thinking = bool(ai.get("thinking", False))
        self.ai_auto_submit = bool(ai.get("auto_submit", True))
        self.answer_mode = str(ai.get("answer_mode") or ANSWER_MODE_FEEDBACK)
        if self.answer_mode not in (ANSWER_MODE_FEEDBACK, ANSWER_MODE_DEEPSEEK):
            self.answer_mode = ANSWER_MODE_FEEDBACK

    def _load_ai_key(self) -> None:
        self.ai_api_key = ""
        try:
            if self.ai_key_file.exists():
                stored = self.ai_key_file.read_text(encoding="utf-8").strip()
                self.ai_api_key = ai_engine.unprotect_secret(stored)
        except Exception:
            self.ai_api_key = ""

    def _save_settings(self) -> None:
        try:
            self.settings_file.write_text(
                json.dumps(
                    {
                        "list_url": self.list_url,
                        "recent_courses": self.recent_courses[:MAX_RECENT_COURSES],
                        "ai": {
                            "base_url": self.ai_base_url,
                            "model": self.ai_model,
                            "thinking": self.ai_thinking,
                            "auto_submit": self.ai_auto_submit,
                            "answer_mode": self.answer_mode,
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception:
            pass

    def _remember_recent_course(self, title: str, list_url: str) -> None:
        clean_title = core.normalize_space(title)
        if not clean_title or not core.is_http_url(list_url):
            return
        self.recent_courses = [
            c
            for c in self.recent_courses
            if c.get("title") != clean_title and c.get("list_url") != list_url
        ]
        self.recent_courses.insert(0, {"title": clean_title, "list_url": list_url})
        self.recent_courses = self.recent_courses[:MAX_RECENT_COURSES]
        self._save_settings()
        self._refresh_course_dropdown()

    # -------------------------------------------------------------- DeepSeek
    def _refresh_ai_status(self) -> None:
        label = getattr(self, "ai_status_label", None)
        if label is None:
            return
        if self.answer_mode == ANSWER_MODE_FEEDBACK:
            label.configure(
                text="答题模式：标准答案回显重做 · 全自动 · 无需 DeepSeek Key",
                text_color=GREEN,
            )
            return
        if self.ai_api_key:
            mode = "自动提交" if self.ai_auto_submit else "只填不提交"
            think = "思考模式" if self.ai_thinking else "非思考模式"
            label.configure(
                text=f"AI：DeepSeek · {self.ai_model} · {think} · {mode} · Key 已配置",
                text_color=GREEN,
            )
        else:
            label.configure(
                text="AI：未配置 — 点右上角“答题设置”填写 DeepSeek API Key，或切回全自动回显模式",
                text_color=RED,
            )

    def _make_ai_client(self) -> ai_engine.DeepSeekClient:
        return ai_engine.DeepSeekClient(
            api_key=self.ai_api_key,
            base_url=self.ai_base_url,
            model=self.ai_model,
            thinking=self.ai_thinking,
        )

    def _save_ai_settings(self, win, key: str, base_url: str, model: str, thinking: bool, auto_submit: bool, answer_mode: str = ANSWER_MODE_FEEDBACK) -> None:
        key = (key or "").strip()
        base_url = (base_url or "").strip() or ai_engine.DEFAULT_BASE_URL
        model = (model or "").strip() or ai_engine.DEFAULT_MODEL
        if answer_mode not in (ANSWER_MODE_FEEDBACK, ANSWER_MODE_DEEPSEEK):
            answer_mode = ANSWER_MODE_FEEDBACK
        if answer_mode == ANSWER_MODE_DEEPSEEK and not key:
            messagebox.showwarning("缺少 API Key", "请填写 DeepSeek 开放平台创建的 API Key。", parent=win)
            return
        if not core.is_http_url(base_url):
            messagebox.showwarning("接口地址不正确", "接口地址应以 https:// 开头，例如 https://api.deepseek.com", parent=win)
            return
        if key:
            try:
                encrypted = ai_engine.protect_secret(key)
                self.ai_key_file.parent.mkdir(parents=True, exist_ok=True)
                self.ai_key_file.write_text(encrypted, encoding="utf-8")
            except Exception as exc:
                messagebox.showerror("保存密钥失败", f"无法用 Windows DPAPI 保存密钥：{exc}", parent=win)
                return
            self.ai_api_key = key
        self.ai_base_url = base_url.rstrip("/")
        self.ai_model = model
        self.ai_thinking = bool(thinking)
        self.ai_auto_submit = bool(auto_submit)
        self.answer_mode = answer_mode
        self._save_settings()
        self._refresh_ai_status()
        if self.answer_mode == ANSWER_MODE_FEEDBACK:
            self.log("答题设置已保存：标准答案回显重做（全自动）——乱选提交→读取平台正确答案→重做修正→100分；不调用 DeepSeek，无需 Key。")
        else:
            self.log(f"答题设置已保存：DeepSeek / {self.ai_model} / {'思考' if self.ai_thinking else '非思考'} / {'自动提交' if self.ai_auto_submit else '只填不提交'}。")
        try:
            win.grab_release()
            win.destroy()
        except Exception:
            pass
        self._ai_dialog = None

    def _test_ai_settings(self, win, btn, key: str, base_url: str, model: str, thinking: bool) -> None:
        key = (key or "").strip()
        if not key:
            messagebox.showwarning("缺少 API Key", "请先填写 DeepSeek API Key。", parent=win)
            return
        client = ai_engine.DeepSeekClient(
            api_key=key,
            base_url=(base_url or "").strip() or ai_engine.DEFAULT_BASE_URL,
            model=(model or "").strip() or ai_engine.DEFAULT_MODEL,
            thinking=bool(thinking),
            timeout=30,
        )
        btn.configure(state="disabled", text="正在测试…")

        def work():
            ok, msg = client.ping()

            def finish():
                try:
                    btn.configure(state="normal", text="测试连接")
                except Exception:
                    pass
                if ok:
                    messagebox.showinfo("DeepSeek 连接成功", msg + "\n\n请点“保存设置”保存本次配置。", parent=win)
                else:
                    messagebox.showerror("DeepSeek 连接失败", msg, parent=win)

            try:
                self.root.after(0, finish)
            except Exception:
                pass

        threading.Thread(target=work, daemon=True).start()

    def open_ai_settings(self) -> None:
        try:
            if self._ai_dialog is not None and self._ai_dialog.winfo_exists():
                self._ai_dialog.lift()
                self._ai_dialog.focus_force()
                return
        except Exception:
            self._ai_dialog = None
        win = ctk.CTkToplevel(self.root)
        self._ai_dialog = win
        win.title("答题设置")
        win.geometry("620x900")
        win.minsize(580, 860)
        win.configure(fg_color=BG)
        try:
            win.transient(self.root)
            win.grab_set()
        except Exception:
            pass

        card = ctk.CTkFrame(win, fg_color=CARD, corner_radius=16)
        card.pack(fill="both", expand=True, padx=18, pady=16)
        inner = ctk.CTkFrame(card, fg_color="transparent")
        inner.pack(fill="both", expand=True, padx=20, pady=16)
        ctk.CTkLabel(inner, text="答题设置", font=font(19, "bold"), text_color=INK, anchor="w").pack(fill="x")
        ctk.CTkLabel(
            inner,
            text="默认“标准答案回显重做”：每份作业先盲填并提交，再读取平台标准答案重做修正到100分，全程自动，不需要 DeepSeek Key。\n如需改用 DeepSeek 首轮答题：到 https://platform.deepseek.com 创建 Key 并选择下方 DeepSeek 模式。",
            font=font(11),
            text_color=MUTED,
            justify="left",
            anchor="w",
            wraplength=540,
        ).pack(fill="x", pady=(4, 12))

        ctk.CTkLabel(inner, text="答题方式（选择后点保存设置生效）", font=font(12, "bold"), text_color=INK, anchor="w").pack(fill="x", pady=(2, 3))
        mode_var = tk.StringVar(value=MODE_LABELS.get(self.answer_mode, MODE_LABELS[ANSWER_MODE_FEEDBACK]))
        ctk.CTkOptionMenu(
            inner,
            variable=mode_var,
            values=[MODE_LABELS[ANSWER_MODE_FEEDBACK], MODE_LABELS[ANSWER_MODE_DEEPSEEK]],
            height=36,
            corner_radius=9,
            fg_color=BLUE_SOFT,
            button_color="#BFDBFE",
            button_hover_color="#93C5FD",
            text_color=INK,
            font=font(12, "bold"),
            dropdown_font=font(12),
        ).pack(fill="x", pady=(0, 6))

        def field(label: str, initial: str, *, secret: bool = False, hint: str = ""):
            ctk.CTkLabel(inner, text=label, font=font(12, "bold"), text_color=INK, anchor="w").pack(fill="x", pady=(6, 2))
            var = tk.StringVar(value=initial)
            entry = ctk.CTkEntry(
                inner, textvariable=var, height=36, corner_radius=9, fg_color="#F8FBFF",
                border_color="#BFDBFE", text_color=INK, font=font(12),
                show="•" if secret else "",
            )
            entry.pack(fill="x")
            if hint:
                ctk.CTkLabel(inner, text=hint, font=font(10), text_color=MUTED, anchor="w", justify="left", wraplength=540).pack(fill="x", pady=(1, 0))
            return var

        key_var = field("DeepSeek API Key（仅 DeepSeek 模式需要）", self.ai_api_key, secret=True, hint="形如 sk-…；默认回显重做模式可留空。")
        base_var = field("接口地址 Base URL", self.ai_base_url, hint="官方默认 https://api.deepseek.com（OpenAI 兼容格式）。")
        model_var = field("模型名称", self.ai_model, hint="官方当前模型：deepseek-flash；也可手动填写其它可用模型名。")

        opts = ctk.CTkFrame(inner, fg_color="transparent")
        opts.pack(fill="x", pady=(10, 4))
        think_var = tk.BooleanVar(value=self.ai_thinking)
        ctk.CTkCheckBox(
            opts, text="启用思考模式（更慢、消耗更多 token，复杂计算题可开）", variable=think_var,
            checkbox_width=18, checkbox_height=18, font=font(11), text_color=INK,
        ).pack(anchor="w")
        auto_var = tk.BooleanVar(value=self.ai_auto_submit)
        ctk.CTkCheckBox(
            opts, text="AI 填完后自动提交（关闭则只填不提交，保留在作答页供人工检查）", variable=auto_var,
            checkbox_width=18, checkbox_height=18, font=font(11), text_color=INK,
        ).pack(anchor="w", pady=(6, 0))
        ctk.CTkLabel(
            inner,
            text="费用：按 DeepSeek 实际 token 用量从你的开放平台余额扣费，本软件不代收。\n只支持单选 / 多选 / 判断客观题；填空、简答、上传附件、考试不处理。",
            font=font(10), text_color=MUTED, anchor="w", justify="left", wraplength=540,
        ).pack(fill="x", pady=(8, 0))

        btns = ctk.CTkFrame(inner, fg_color="transparent")
        btns.pack(fill="x", side="bottom", pady=(12, 0))
        test_btn = ctk.CTkButton(
            btns, text="测试连接", width=110, height=38, corner_radius=10,
            fg_color=BLUE_SOFT, text_color=PRIMARY, hover_color="#CBDDFF", font=font(12, "bold"),
            command=lambda: self._test_ai_settings(win, test_btn, key_var.get(), base_var.get(), model_var.get(), think_var.get()),
        )
        test_btn.pack(side="left")
        ctk.CTkButton(
            btns, text="保存设置", width=120, height=38, corner_radius=10,
            fg_color=PRIMARY, hover_color=PRIMARY_HOVER, text_color="#FFFFFF", font=font(12, "bold"),
            command=lambda: self._save_ai_settings(
                win, key_var.get(), base_var.get(), model_var.get(), think_var.get(), auto_var.get(),
                ANSWER_MODE_DEEPSEEK if mode_var.get() == MODE_LABELS[ANSWER_MODE_DEEPSEEK] else ANSWER_MODE_FEEDBACK,
            ),
        ).pack(side="right")
        ctk.CTkButton(
            btns, text="取消", width=84, height=38, corner_radius=10,
            fg_color=SLATE_SOFT, text_color=INK, hover_color=BORDER, font=font(12),
            command=lambda: (setattr(self, "_ai_dialog", None), win.grab_release(), win.destroy()),
        ).pack(side="right", padx=(0, 8))

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        outer = ctk.CTkFrame(self.root, fg_color="transparent")
        outer.pack(fill="both", expand=True, padx=20, pady=14)

        header = ctk.CTkFrame(outer, fg_color="transparent")
        header.pack(fill="x")
        ctk.CTkLabel(
            header,
            text="学",
            width=52,
            height=52,
            corner_radius=15,
            fg_color=PRIMARY,
            text_color="#FFFFFF",
            font=font(26, "bold"),
        ).pack(side="left")
        tb = ctk.CTkFrame(header, fg_color="transparent")
        tb.pack(side="left", padx=(12, 0))
        ctk.CTkLabel(
        tb, text="学习通作业助手 v4.0", font=font(22, "bold"), text_color=INK
        ).pack(anchor="w")
        ctk.CTkLabel(
            tb,
            text="自动跟随当前网页 · 多作业逐项完成 · 盲填→平台答案→重做订正→100分全自动",
            font=font(11),
            text_color=MUTED,
        ).pack(anchor="w")

        right_buttons = ctk.CTkFrame(header, fg_color="transparent")
        right_buttons.pack(side="right")
        ctk.CTkButton(
            right_buttons,
            text="答题设置",
            width=84,
            height=32,
            corner_radius=10,
            fg_color=PRIMARY,
            hover_color=PRIMARY_HOVER,
            text_color="#FFFFFF",
            font=font(12, "bold"),
            command=self.open_ai_settings,
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            right_buttons,
            text="使用说明",
            width=84,
            height=32,
            corner_radius=10,
            fg_color=SLATE_SOFT,
            text_color=INK,
            hover_color=BORDER,
            font=font(12),
            command=self.open_readme,
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            right_buttons,
            text="打开结果文件夹",
            width=116,
            height=32,
            corner_radius=10,
            fg_color=SLATE_SOFT,
            text_color=INK,
            hover_color=BORDER,
            font=font(12),
            command=self.open_result_dir,
        ).pack(side="left")

        body = ctk.CTkFrame(outer, fg_color="transparent")
        body.pack(fill="both", expand=True, pady=(12, 0))
        body.grid_rowconfigure(0, weight=1)
        body.grid_columnconfigure(0, weight=0, minsize=404)
        body.grid_columnconfigure(1, weight=1)

        left = ctk.CTkFrame(body, fg_color="transparent", width=404)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 16))
        left.grid_propagate(False)
        right = ctk.CTkFrame(body, fg_color="transparent")
        right.grid(row=0, column=1, sticky="nsew")

        self._build_account_card(left)
        self._build_query_card(left)
        self._build_sync_bar(right)
        self._build_tasks_card(right)
        self._build_exec_card(right)

    def _step_badge(self, parent, number: str, title: str):
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x")
        ctk.CTkLabel(
            row,
            text=number,
            width=34,
            height=24,
            corner_radius=7,
            fg_color=BLUE_SOFT,
            text_color=PRIMARY,
            font=font(12, "bold"),
        ).pack(side="left")
        ctk.CTkLabel(row, text=title, font=font(15, "bold"), text_color=INK).pack(
            side="left", padx=(8, 0)
        )
        return row

    def _build_account_card(self, parent) -> None:
        card = ctk.CTkFrame(parent, fg_color=CARD, corner_radius=16)
        card.pack(fill="x")
        inner = ctk.CTkFrame(card, fg_color="transparent")
        inner.pack(fill="x", padx=18, pady=14)
        row = self._step_badge(inner, "01", "账号与选课")
        self.account_pill = ctk.CTkLabel(
            row,
            text="● 未连接",
            fg_color=SLATE_SOFT,
            text_color=RED,
            corner_radius=10,
            width=96,
            height=24,
            font=font(11, "bold"),
        )
        self.account_pill.pack(side="right")

        ctk.CTkLabel(
            inner,
            text="点下方按钮在专用 Edge 中手动登录；登录后助手会自动识别你的课程，并跟随你在网页里打开的作业列表。",
            font=font(11),
            text_color=MUTED,
            justify="left",
            anchor="w",
            wraplength=360,
        ).pack(fill="x", pady=(8, 8))

        self.btn_open = ctk.CTkButton(
            inner,
            text="打开学习通并登录",
            height=40,
            corner_radius=11,
            fg_color=PRIMARY,
            hover_color=PRIMARY_HOVER,
            font=font(14, "bold"),
            command=self.open_browser,
        )
        self.btn_open.pack(fill="x")

        util_row = ctk.CTkFrame(inner, fg_color="transparent")
        util_row.pack(fill="x", pady=(8, 0))
        self.btn_reopen_home = ctk.CTkButton(
            util_row,
            text="回到个人空间",
            height=30,
            corner_radius=8,
            fg_color=SLATE_SOFT,
            text_color=INK,
            hover_color=BORDER,
            font=font(11),
            command=self.go_home,
        )
        self.btn_reopen_home.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.btn_clear_cache = ctk.CTkButton(
            util_row,
            text="清缓存（保留登录）",
            height=30,
            corner_radius=8,
            fg_color=SLATE_SOFT,
            text_color=INK,
            hover_color=BORDER,
            font=font(11),
            command=self.clear_browser_cache,
        )
        self.btn_clear_cache.pack(side="left", fill="x", expand=True)

        # Course picker dropdown
        course_sep = ctk.CTkFrame(inner, fg_color=BORDER, height=1)
        course_sep.pack(fill="x", pady=(12, 10))
        ctk.CTkLabel(
            inner,
            text="快速进课（自动读取当前课程或最近课程）",
            font=font(11, "bold"),
            text_color=INK,
            anchor="w",
        ).pack(fill="x")
        picker_row = ctk.CTkFrame(inner, fg_color="transparent")
        picker_row.pack(fill="x", pady=(6, 0))
        self.course_var = tk.StringVar(value="请先登录学习通")
        self.course_menu = ctk.CTkOptionMenu(
            picker_row,
            variable=self.course_var,
            values=["请先登录学习通"],
            height=32,
            corner_radius=8,
            fg_color=SLATE_SOFT,
            button_color=BLUE_SOFT,
            button_hover_color="#CBDDFF",
            text_color=INK,
            font=font(12),
            dropdown_font=font(12),
        )
        self.course_menu.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.btn_enter_course = ctk.CTkButton(
            picker_row,
            text="进入作业",
            width=82,
            height=32,
            corner_radius=8,
            fg_color=BLUE_SOFT,
            text_color=PRIMARY,
            hover_color="#CBDDFF",
            font=font(12, "bold"),
            command=self.enter_dropdown_course,
        )
        self.btn_enter_course.pack(side="right")

    def _build_query_card(self, parent) -> None:
        card = ctk.CTkFrame(parent, fg_color=CARD, corner_radius=16)
        card.pack(fill="both", expand=True, pady=(12, 0))
        inner = ctk.CTkFrame(card, fg_color="transparent")
        inner.pack(fill="both", expand=True, padx=18, pady=14)
        self._step_badge(inner, "02", "指定要做哪些作业")

        ctk.CTkLabel(
            inner,
            text="直接说清楚要做的章节，或直接在右侧列表点击勾选。\n支持：第二章、3-5、导论、待做、未满分、全部（用逗号/顿号/换行分隔）",
            font=font(11),
            text_color=MUTED,
            anchor="w",
            justify="left",
            wraplength=360,
        ).pack(fill="x", pady=(6, 8))

        self.query_box = ctk.CTkTextbox(
            inner,
            height=104,
            corner_radius=10,
            fg_color="#F8FBFF",
            border_width=1,
            border_color="#BFDBFE",
            text_color=INK,
            font=font(13),
            wrap="word",
        )
        self.query_box.pack(fill="x")
        self.query_box.bind("<Control-Return>", lambda _e: self.apply_query_text())

        opt_row = ctk.CTkFrame(inner, fg_color="transparent")
        opt_row.pack(fill="x", pady=(8, 6))
        self.btn_apply_query = ctk.CTkButton(
            opt_row,
            text="识别并勾选",
            height=36,
            corner_radius=10,
            fg_color=PRIMARY,
            hover_color=PRIMARY_HOVER,
            font=font(13, "bold"),
            command=self.apply_query_text,
        )
        self.btn_apply_query.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ctk.CTkCheckBox(
            opt_row,
            text="追加到已选",
            variable=self.append_mode_var,
            width=96,
            checkbox_width=18,
            checkbox_height=18,
            font=font(11),
            text_color=MUTED,
        ).pack(side="right")

        self.match_feedback = ctk.CTkTextbox(
            inner,
            height=96,
            corner_radius=10,
            fg_color=ROW_BG,
            border_width=1,
            border_color=BORDER,
            text_color=MUTED,
            font=font(11),
            wrap="word",
        )
        self.match_feedback.pack(fill="both", expand=True, pady=(2, 8))
        self._set_match_feedback(
            "助手理解结果会显示在这里。\n例如输入“第二章、3-4”后，会明确告诉你匹配到了哪些作业、哪些没匹配到。"
        )

        # Optional secondary import (kept for compatibility, no longer primary)
        sub_row = ctk.CTkFrame(inner, fg_color="transparent")
        sub_row.pack(fill="x")
        self.btn_choose = ctk.CTkButton(
            sub_row,
            text="导入 .txt / .json（可选）",
            height=28,
            corner_radius=8,
            fg_color=SLATE_SOFT,
            text_color=MUTED,
            hover_color=BORDER,
            font=font(11),
            command=self.choose_task_file,
        )
        self.btn_choose.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.btn_clear_query = ctk.CTkButton(
            sub_row,
            text="清空输入",
            width=76,
            height=28,
            corner_radius=8,
            fg_color=SLATE_SOFT,
            text_color=MUTED,
            hover_color=BORDER,
            font=font(11),
            command=self.clear_query_input,
        )
        self.btn_clear_query.pack(side="right")

    def _build_sync_bar(self, parent) -> None:
        bar = ctk.CTkFrame(parent, fg_color=CARD, corner_radius=14)
        bar.pack(fill="x", pady=(0, 12))
        inner = ctk.CTkFrame(bar, fg_color="transparent")
        inner.pack(fill="x", padx=14, pady=10)

        self.sync_badge = ctk.CTkLabel(
            inner,
            text="未打开",
            fg_color=SLATE_SOFT,
            text_color=MUTED,
            corner_radius=8,
            width=102,
            height=26,
            font=font(11, "bold"),
        )
        self.sync_badge.pack(side="left")
        self.sync_text = ctk.CTkLabel(
            inner,
            text="浏览器未启动；打开并登录学习通后会自动同步当前页面与课程。",
            font=font(12),
            text_color=INK,
            anchor="w",
        )
        self.sync_text.pack(side="left", fill="x", expand=True, padx=(10, 10))

        self.btn_sync_action = ctk.CTkButton(
            inner,
            text="读取当前页",
            width=108,
            height=28,
            corner_radius=8,
            fg_color=BLUE_SOFT,
            text_color=PRIMARY,
            hover_color="#CBDDFF",
            font=font(11, "bold"),
            command=self._invoke_sync_action,
        )
        self.btn_sync_action.pack(side="right")

    def _build_tasks_card(self, parent) -> None:
        card = ctk.CTkFrame(parent, fg_color=CARD, corner_radius=16)
        card.pack(fill="both", expand=True)
        inner = ctk.CTkFrame(card, fg_color="transparent")
        inner.pack(fill="both", expand=True, padx=18, pady=14)

        row = self._step_badge(inner, "03", "核对并勾选作业")
        self.course_pill = ctk.CTkLabel(
            row,
            text="当前课程：未读取",
            fg_color=SLATE_SOFT,
            text_color=MUTED,
            corner_radius=8,
            height=24,
            font=font(11, "bold"),
            padx=10,
        )
        self.course_pill.pack(side="left", padx=(10, 0))
        self.btn_read = ctk.CTkButton(
            row,
            text="读取/刷新列表",
            width=116,
            height=30,
            corner_radius=9,
            fg_color=BLUE_SOFT,
            text_color=PRIMARY,
            hover_color="#CBDDFF",
            font=font(12, "bold"),
            command=self.read_tasks,
        )
        self.btn_read.pack(side="right")

        # Quick select & filter toolbar
        toolbar = ctk.CTkFrame(inner, fg_color="transparent")
        toolbar.pack(fill="x", pady=(10, 6))
        self.btn_quick_todo = ctk.CTkButton(
            toolbar,
            text="全选待做",
            width=74,
            height=26,
            corner_radius=7,
            fg_color=AMBER_SOFT,
            text_color=AMBER,
            hover_color="#FDE68A",
            font=font(11, "bold"),
            command=self.select_todo,
        )
        self.btn_quick_todo.pack(side="left", padx=(0, 6))
        self.btn_quick_not100 = ctk.CTkButton(
            toolbar,
            text="全选未满分",
            width=84,
            height=26,
            corner_radius=7,
            fg_color=BLUE_SOFT,
            text_color=PRIMARY,
            hover_color="#CBDDFF",
            font=font(11, "bold"),
            command=self.select_not_hundred,
        )
        self.btn_quick_not100.pack(side="left", padx=(0, 6))
        self.btn_quick_all = ctk.CTkButton(
            toolbar,
            text="全选显示",
            width=72,
            height=26,
            corner_radius=7,
            fg_color=SLATE_SOFT,
            text_color=INK,
            hover_color=BORDER,
            font=font(11),
            command=self.select_visible,
        )
        self.btn_quick_all.pack(side="left", padx=(0, 6))
        self.btn_quick_clear = ctk.CTkButton(
            toolbar,
            text="清空",
            width=52,
            height=26,
            corner_radius=7,
            fg_color=SLATE_SOFT,
            text_color=MUTED,
            hover_color=BORDER,
            font=font(11),
            command=self.clear_selection,
        )
        self.btn_quick_clear.pack(side="left")

        self.chk_show_skipped = ctk.CTkCheckBox(
            toolbar,
            text="显示实验/不可操作",
            variable=self.show_skipped_var,
            checkbox_width=16,
            checkbox_height=16,
            font=font(11),
            text_color=MUTED,
            command=self._render_tasks,
        )
        self.chk_show_skipped.pack(side="right", padx=(8, 0))
        self.filter_entry = ctk.CTkEntry(
            toolbar,
            textvariable=self.filter_var,
            placeholder_text="搜索作业...",
            width=140,
            height=26,
            corner_radius=7,
            font=font(11),
        )
        self.filter_entry.pack(side="right")
        self.filter_var.trace_add("write", lambda *_a: self._render_tasks())

        self.task_summary = ctk.CTkLabel(
            inner,
            text="登录后直接选课或点开某门课的“我的作业”，列表会自动出现在这里。",
            font=font(11),
            text_color=MUTED,
            anchor="w",
            justify="left",
        )
        self.task_summary.pack(fill="x", pady=(0, 4))

        self.task_scroll = ctk.CTkScrollableFrame(
            inner, fg_color="transparent", corner_radius=0
        )
        self.task_scroll.pack(fill="both", expand=True, pady=(2, 0))
        self.empty_label = ctk.CTkLabel(
            self.task_scroll,
            text="还没有作业列表\n\n① 点左侧“打开学习通并登录”\n② 登录后在左侧“快速进课”下拉框选课，或在浏览器里直接打开“作业”页\n③ 助手会自动读取作业，然后直接勾选或用文字指定要做哪几章",
            font=font(13),
            text_color=FAINT,
            justify="center",
        )
        self.empty_label.pack(pady=64)

        bottom = ctk.CTkFrame(inner, fg_color="transparent")
        bottom.pack(fill="x", pady=(6, 0))
        self.selection_label = ctk.CTkLabel(
            bottom, text="已选 0 项", font=font(12, "bold"), text_color=MUTED
        )
        self.selection_label.pack(side="left")

    def _build_exec_card(self, parent) -> None:
        card = ctk.CTkFrame(parent, fg_color=CARD, corner_radius=16)
        card.pack(fill="x", pady=(12, 0))
        inner = ctk.CTkFrame(card, fg_color="transparent")
        inner.pack(fill="x", padx=18, pady=12)
        row = self._step_badge(inner, "04", "确认并执行")
        self.run_status = ctk.CTkLabel(row, text="就绪", font=font(12), text_color=MUTED)
        self.run_status.pack(side="right")

        self.run_preview = ctk.CTkLabel(
            inner,
            text="尚未指定作业 — 请在左侧输入章节或在上方列表中勾选。",
            font=font(12),
            text_color=MUTED,
            anchor="w",
            justify="left",
            wraplength=760,
        )
        self.run_preview.pack(fill="x", pady=(6, 6))

        self.ai_status_label = ctk.CTkLabel(
            inner,
            text="AI：未配置",
            font=font(11, "bold"),
            text_color=MUTED,
            anchor="w",
            justify="left",
        )
        self.ai_status_label.pack(fill="x", pady=(0, 6))

        self.btn_run = ctk.CTkButton(
            inner,
            text="开始执行选中的作业",
            height=44,
            corner_radius=12,
            fg_color=GREEN,
            hover_color=GREEN_HOVER,
            font=font(15, "bold"),
            state="disabled",
            command=self.run_selected,
        )
        self.btn_run.pack(fill="x", pady=(0, 8))
        self.progress = ctk.CTkProgressBar(
            inner, height=7, corner_radius=4, fg_color="#E2E8F0", progress_color=PRIMARY
        )
        self.progress.pack(fill="x", pady=(0, 8))
        self.progress.set(0)
        self.log_text = ctk.CTkTextbox(
            inner,
            height=118,
            corner_radius=10,
            fg_color=LOG_BG,
            text_color=LOG_FG,
            font=ctk.CTkFont(family="Consolas", size=11),
            wrap="word",
        )
        self.log_text.pack(fill="both", expand=True)
        self.log_text.insert("end", "就绪。\n")
        self.log_text.configure(state="disabled")

    # ------------------------------------------------------------- helpers
    def log(self, message: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{stamp}] {message}\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def thread_log(self, message: str) -> None:
        self.root.after(0, lambda m=message: self.log(m))

    def _set_pill(self, label: ctk.CTkLabel, text: str, fg: str, color: str) -> None:
        label.configure(text=text, fg_color=fg, text_color=color)

    def _set_match_feedback(self, text: str) -> None:
        self.match_feedback.configure(state="normal")
        self.match_feedback.delete("1.0", "end")
        self.match_feedback.insert("end", text)
        self.match_feedback.configure(state="disabled")

    def _is_actionable(self, item: core.WorkItem) -> bool:
        if not item.can_open:
            return False
        # “实验”类默认跳过；但如果该行确实存在可直接作答的入口（做作业/重做等），
        # 说明它也是可提交的客观题作业，不再因为标题前缀被误杀。
        if item.title.startswith("实验") and not getattr(item, "do_entry", False):
            return False
        return True

    def _selected_items(self) -> list[core.WorkItem]:
        return [
            it
            for it in self.all_items
            if it.title in self.selected_titles and self._is_actionable(it)
        ]

    def _refresh_course_dropdown(self) -> None:
        self._course_map = {}
        labels: list[str] = []
        for c in self.detected_courses:
            label = c.title
            if label in self._course_map:
                label = f"{c.title} ({len(self._course_map) + 1})"
            self._course_map[label] = c.href
            labels.append(label)
        for rc in self.recent_courses:
            title = rc["title"]
            url = rc["list_url"]
            if any(c.title == title for c in self.detected_courses):
                continue
            label = f"[最近] {title}"
            if label not in self._course_map:
                self._course_map[label] = url
                labels.append(label)
        if not labels:
            labels = ["请先登录学习通"]
        self.course_menu.configure(values=labels)
        current = self.course_var.get()
        if current not in self._course_map:
            self.course_var.set(labels[0])

    def _refresh_run_preview(self) -> None:
        selected = self._selected_items()
        n = len(selected)
        self.selection_label.configure(text=f"已选 {n} 项")
        if not self.busy:
            self.btn_run.configure(state="normal" if n else "disabled")
        if n == 0:
            self.run_preview.configure(
                text="尚未指定作业 — 请在左侧输入章节或在上方列表中勾选。",
                text_color=MUTED,
            )
            return
        names = "、".join(it.title for it in selected[:8])
        if n > 8:
            names += f" 等共 {n} 项"
        zero = [
            it.title
            for it in selected
            if it.status == "已完成" and it.redo_times is not None and it.redo_times <= 0
        ]
        if zero:
            self.run_preview.configure(
                text=f"即将执行（{n} 项）：{names}  ⚠ 其中 {'、'.join(zero)} 剩余重做次数为 0",
                text_color=RED,
            )
        else:
            course_prefix = f"【{self.current_course_name}】" if self.current_course_name else ""
            self.run_preview.configure(
                text=f"即将执行 {course_prefix}（{n} 项）：{names}",
                text_color=GREEN,
            )

    def set_busy(self, busy: bool, status_text: str | None = None) -> None:
        self.busy = busy
        state = "disabled" if busy else "normal"
        for btn in (
            self.btn_open,
            self.btn_reopen_home,
            self.btn_clear_cache,
            self.btn_enter_course,
            self.btn_apply_query,
            self.btn_choose,
            self.btn_clear_query,
            self.btn_read,
            self.btn_sync_action,
            self.btn_quick_todo,
            self.btn_quick_not100,
            self.btn_quick_all,
            self.btn_quick_clear,
            self.course_menu,
        ):
            btn.configure(state=state)
        for _var, cb, it, _frame in self.task_checks:
            cb.configure(state="normal" if (not busy and self._is_actionable(it)) else "disabled")
        if busy:
            self.btn_run.configure(state="disabled")
            self.run_status.configure(text=status_text or "正在运行，请勿关闭窗口……")
        else:
            self._refresh_run_preview()
            if status_text is not None:
                self.run_status.configure(text=status_text)
            elif self.run_status.cget("text").startswith("正在"):
                self.run_status.configure(text="就绪")

    # ------------------------------------------------------- live page sync
    def _schedule_poll(self) -> None:
        if self._closing:
            return
        self._poll_job = self.root.after(POLL_INTERVAL_MS, self._poll_tick)

    def _poll_tick(self) -> None:
        if self._closing:
            return
        if (
            self.browser_open
            and not self.busy
            and not self._polling
            and self.worker.is_idle()
        ):
            self._polling = True
            self.worker.submit(
                self._poll_browser_job, self._on_poll_ok, self._on_poll_err
            )
        self._schedule_poll()

    def _poll_browser_job(self, w: BrowserWorker):
        if not w.is_browser_open():
            return ("closed", None, None)
        pages = w.active_live_pages()
        if not pages:
            return ("closed", None, None)
        pg = core.pick_primary_page(w.context, close_blanks=False)
        w.page = pg
        closed_blanks = core.close_stray_blank_pages(
            w.context, pg, min_age_seconds=3.5
        )
        snap = core.snapshot_page(pg, w.context)
        extra_payload = None
        if snap.kind == "personal_space":
            if (
                snap.url != self._last_auto_space_url
                or (not self.detected_courses and self._space_retry_count < 3)
            ):
                courses = core.read_courses(pg, wait_seconds=0.8)
                extra_payload = ("courses", courses)
        elif snap.kind == "work_list" and snap.url != self._last_auto_work_url:
            items = core.read_work_list(pg, wait_seconds=0.8)
            extra_payload = ("works", items)
        return ("alive", (snap, closed_blanks), extra_payload)

    def _on_poll_ok(self, res) -> None:
        self._polling = False
        if self._closing or self.busy:
            return
        status, meta, extra = res
        if status == "closed":
            self.browser_open = False
            self.current_snapshot = None
            self._set_pill(self.account_pill, "● 已关闭", SLATE_SOFT, RED)
            self._set_pill(self.sync_badge, "未打开", SLATE_SOFT, MUTED)
            self.sync_text.configure(text="浏览器已关闭，可点左侧“打开学习通并登录”重新打开。")
            self.btn_sync_action.configure(text="打开学习通")
            self._sync_action_fn = self.open_browser
            return

        snap, closed_blanks = meta
        self.current_snapshot = snap
        if closed_blanks:
            self.log(f"已自动清理 {closed_blanks} 个卡住的 about:blank 空白标签页。")
        if snap.recent_errors:
            newest = snap.recent_errors[-1]
            if newest != self._last_seen_error_event:
                self._last_seen_error_event = newest
                self.log(f"浏览器网络诊断：{newest}")

        self._update_sync_banner(snap)

        if extra is not None:
            ekind, epayload = extra
            if ekind == "courses":
                self._last_auto_space_url = snap.url
                if epayload:
                    self._space_retry_count = 0
                    self.detected_courses = epayload
                    self._refresh_course_dropdown()
                    self.log(f"已自动识别 {len(epayload)} 门课程，可在左侧“快速进课”直接选择。")
                else:
                    self._space_retry_count += 1
            elif ekind == "works":
                self._last_auto_work_url = snap.url
                self._apply_work_list(snap.url, epayload, snap.course_name)

    def _on_poll_err(self, _exc: Exception) -> None:
        self._polling = False

    def _update_sync_banner(self, snap: core.PageSnapshot) -> None:
        badge_text, fg, color = _page_kind_badge(snap.kind)
        self._set_pill(self.sync_badge, badge_text, fg, color)

        if snap.kind == "login":
            self._set_pill(self.account_pill, "● 请登录", AMBER_SOFT, AMBER)
            self.sync_text.configure(text="请在 Edge 窗口扫码/登录，登录后自动识别课程。")
            self.btn_sync_action.configure(text="重新加载")
            self._sync_action_fn = self.reload_current_page
        elif snap.kind == "personal_space":
            self._set_pill(self.account_pill, "● 已登录", GREEN_SOFT, GREEN)
            cnt = len(self.detected_courses)
            self.sync_text.configure(
                text=f"个人空间（已识别 {cnt} 门课）— 在左侧下拉框选课或直接在网页点击课程。"
                if cnt
                else "个人空间 — 正在等待课程 iframe 加载，也可点右侧按钮重试读取。"
            )
            self.btn_sync_action.configure(text="刷新课程")
            self._sync_action_fn = self.read_tasks
        elif snap.kind == "course":
            self._set_pill(self.account_pill, "● 已登录", GREEN_SOFT, GREEN)
            self.current_course_url = snap.url
            cname = snap.course_name or "当前课程"
            self.sync_text.configure(text=f"课程首页：{cname} — 点右侧按钮直接进入该课程作业列表。")
            self.btn_sync_action.configure(text="进入作业列表")
            self._sync_action_fn = self.read_tasks
        elif snap.kind == "work_list":
            self._set_pill(self.account_pill, "● 已连接", GREEN_SOFT, GREEN)
            cname = snap.course_name or self.current_course_name or "当前课程"
            self.sync_text.configure(
                text=f"作业列表：{cname} — 已同步 {len(self.all_items)} 项。"
            )
            self.btn_sync_action.configure(text="刷新列表")
            self._sync_action_fn = self.read_tasks
        elif snap.kind == "work_detail":
            self._set_pill(self.account_pill, "● 已连接", GREEN_SOFT, GREEN)
            self.sync_text.configure(
                text="当前在作业“查看/作答记录”页，点右侧按钮回到该课程作业列表。"
            )
            self.btn_sync_action.configure(text="回作业列表")
            self._sync_action_fn = self.return_to_work_list
        elif snap.kind == "attempt":
            self._set_pill(self.account_pill, "● 已连接", GREEN_SOFT, GREEN)
            self.sync_text.configure(text="当前在作答页；如需切换作业请回到作业列表。")
            self.btn_sync_action.configure(text="回作业列表")
            self._sync_action_fn = self.return_to_work_list
        elif snap.kind == "new_ui":
            self._set_pill(self.account_pill, "● 需切旧版", RED_SOFT, RED)
            self.sync_text.configure(text="检测到新版界面（mooc2），请先在网页右上角切回旧版。")
            self.btn_sync_action.configure(text="重新检查")
            self._sync_action_fn = self.read_tasks
        elif snap.kind in ("error", "empty"):
            self._set_pill(self.account_pill, "● 加载异常", RED_SOFT, RED)
            err_hint = f"（{snap.recent_errors[-1]}）" if snap.recent_errors else ""
            self.sync_text.configure(text=f"网页加载失败或停在空白页{err_hint}")
            self.btn_sync_action.configure(text="重新加载")
            self._sync_action_fn = self.reload_current_page
        else:
            self._set_pill(self.account_pill, "● 已打开", AMBER_SOFT, AMBER)
            short = snap.title[:28] if snap.title else snap.url[:40]
            self.sync_text.configure(text=f"当前页：{short}")
            self.btn_sync_action.configure(text="读取当前页")
            self._sync_action_fn = self.read_tasks

    def _invoke_sync_action(self) -> None:
        if self._sync_action_fn is not None:
            self._sync_action_fn()
        else:
            self.read_tasks()

    # --------------------------------------------------------------- actions
    def open_browser(self) -> None:
        if self.busy:
            return
        self.set_busy(True, "正在启动 Edge……")
        self._last_auto_work_url = None
        self._last_auto_space_url = None
        self._space_retry_count = 0

        def job(w: BrowserWorker):
            w.ensure_browser()
            core.navigate_and_focus(w.page, core.CHAOXING_HOME_URL, timeout=45000)
            core.close_stray_blank_pages(w.context, w.page, min_age_seconds=1.0)
            return core.snapshot_page(w.page, w.context)

        def ok(snap: core.PageSnapshot) -> None:
            self.browser_open = True
            self.current_snapshot = snap
            self.set_busy(False, "请在浏览器中完成登录")
            self._update_sync_banner(snap)
            if snap.kind == "login":
                self.log("已打开独立学习通窗口，请自行扫码/登录；登录后会自动读取课程。")
            else:
                self.log(f"已打开学习通：{snap.url}")
            self.root.lift()

        def err(exc: Exception) -> None:
            self.set_busy(False, "打开失败")
            msg = core.diagnose_browser_error(exc)
            self.log("打开浏览器失败：" + msg)
            messagebox.showerror("打开失败", msg)

        self.worker.submit(job, ok, err)

    def go_home(self) -> None:
        if self.busy:
            return
        self.set_busy(True, "正在回到个人空间……")
        self._last_auto_space_url = None
        self._space_retry_count = 0

        def job(w: BrowserWorker):
            w.ensure_browser()
            core.navigate_and_focus(w.page, core.CHAOXING_HOME_URL, timeout=45000)
            core.close_stray_blank_pages(w.context, w.page, min_age_seconds=0.5)
            snap = core.snapshot_page(w.page, w.context)
            courses = (
                core.read_courses(w.page, wait_seconds=5.0)
                if snap.kind == "personal_space"
                else []
            )
            return snap, courses

        def ok(res) -> None:
            snap, courses = res
            self.browser_open = True
            self.set_busy(False, "就绪")
            if courses:
                self.detected_courses = courses
                self._refresh_course_dropdown()
                self.log(f"已回到个人空间，识别到 {len(courses)} 门课程。")
            else:
                self.log(f"已跳转到：{snap.url}")
            self._update_sync_banner(snap)

        def err(exc: Exception) -> None:
            self.set_busy(False, "跳转失败")
            self.log("返回个人空间失败：" + str(exc))
            messagebox.showerror("跳转失败", str(exc))

        self.worker.submit(job, ok, err)

    def reload_current_page(self) -> None:
        if self.busy:
            return
        self.set_busy(True, "正在重新加载……")

        def job(w: BrowserWorker):
            w.active_live_pages()
            pg = core.pick_primary_page(w.context)
            w.page = pg
            target = (pg.url or "").strip()
            if not core.is_http_url(target) or core.is_error_page(target):
                target = core.CHAOXING_HOME_URL
            core.navigate_and_focus(pg, target, timeout=45000, retries=1)
            return core.snapshot_page(pg, w.context)

        def ok(snap: core.PageSnapshot) -> None:
            self.set_busy(False, "已重新加载")
            self._last_auto_work_url = None
            self._last_auto_space_url = None
            self._update_sync_banner(snap)
            self.log(f"重新加载成功：{snap.url}")

        def err(exc: Exception) -> None:
            self.set_busy(False, "重新加载失败")
            self.log("重新加载失败：" + str(exc))
            messagebox.showerror("重新加载失败", str(exc))

        self.worker.submit(job, ok, err)

    def return_to_work_list(self) -> None:
        if self.busy:
            return
        target = self.list_url
        if not target:
            self.read_tasks()
            return
        self.set_busy(True, "正在返回作业列表……")

        def job(w: BrowserWorker):
            w.active_live_pages()
            pg = core.pick_primary_page(w.context)
            w.page = pg
            core.navigate_and_focus(pg, target, timeout=45000)
            if core.is_login_page(pg.url):
                return ("login", core.snapshot_page(pg, w.context), [])
            items = core.read_work_list(pg, wait_seconds=6.0)
            return ("works", core.snapshot_page(pg, w.context), items)

        def ok(res) -> None:
            kind, snap, items = res
            self.set_busy(False, "就绪")
            self._update_sync_banner(snap)
            if kind == "works":
                self._last_auto_work_url = snap.url
                self._apply_work_list(snap.url, items, snap.course_name)
            else:
                self.log("会话已过期，请先重新登录。")

        def err(exc: Exception) -> None:
            self.set_busy(False, "返回失败")
            self.log("返回作业列表失败：" + str(exc))
            messagebox.showerror("返回失败", str(exc))

        self.worker.submit(job, ok, err)

    def clear_browser_cache(self) -> None:
        if self.busy:
            return
        if self.browser_open:
            messagebox.showinfo(
                "请先关闭浏览器",
                "为避免缓存文件被占用，请先关闭 Edge 窗口后再点“清缓存”。",
            )
            return
        removed = core.clear_edge_cache(self.profile_dir)
        self.log(f"已清理 {removed} 个缓存目录（Cookies 与登录态已保留）。")
        messagebox.showinfo("清理完成", f"已清理 {removed} 个浏览器缓存目录（已保留登录状态）。")

    def enter_dropdown_course(self) -> None:
        if self.busy:
            return
        label = self.course_var.get()
        href = self._course_map.get(label)
        if not href:
            messagebox.showinfo("还没有课程", "请先打开学习通并登录，等待助手识别课程。")
            return
        course_title = label.replace("[最近] ", "").strip()
        self.set_busy(True, f"正在进入：{course_title}……")
        self.log(f"正在同标签进入课程：{course_title}")

        def job(w: BrowserWorker):
            w.ensure_browser()
            pg = core.pick_primary_page(w.context)
            w.page = pg
            if core.is_work_list_page(href):
                core.navigate_and_focus(pg, href, timeout=45000)
                if core.is_login_page(pg.url):
                    return ("login", core.snapshot_page(pg, w.context), [])
                items = core.read_work_list(pg, wait_seconds=8.0)
                return ("works", core.snapshot_page(pg, w.context), items)
            core.enter_course_same_tab(pg, href, self.thread_log)
            core.enter_work_list_from_course(pg, self.thread_log, wait_seconds=12.0)
            items = core.read_work_list(pg, wait_seconds=8.0)
            return ("works", core.snapshot_page(pg, w.context), items)

        def ok(res) -> None:
            kind, snap, items = res
            self.browser_open = True
            self.set_busy(False, "就绪")
            self._update_sync_banner(snap)
            if kind == "login":
                self.log("该课程链接需要先登录，请在浏览器中完成登录后重试。")
                return
            self._last_auto_work_url = snap.url
            self._apply_work_list(snap.url, items, snap.course_name or course_title)

        def err(exc: Exception) -> None:
            self.set_busy(False, "进入课程失败")
            self.log("进入课程失败：" + str(exc))
            messagebox.showerror("进入课程失败", str(exc))

        self.worker.submit(job, ok, err)

    def read_tasks(self) -> None:
        if self.busy:
            return
        self.set_busy(True, "正在读取页面……")

        def job(w: BrowserWorker):
            pages = w.active_live_pages()
            # 1. Prefer existing getAllWork page
            for pg in reversed(pages):
                if core.is_work_list_page(pg.url):
                    core.close_stray_blank_pages(w.context, pg, min_age_seconds=1.0)
                    w.page = pg
                    items = core.read_work_list(pg, wait_seconds=6.0)
                    return ("works", core.snapshot_page(pg, w.context), items)

            # 2. Check for new UI
            for pg in reversed(pages):
                if core.is_new_ui_page(pg.url):
                    raise core.WorkflowError(
                        "检测到“体验新版”页面（mooc2）。请先在学习通右上角切回旧版，再点“读取/刷新列表”。"
                    )

            # 3. Existing course page -> jump to getAllWork in same tab
            for pg in reversed(pages):
                if core.is_course_page(pg.url):
                    core.close_stray_blank_pages(w.context, pg, min_age_seconds=1.0)
                    w.page = pg
                    core.enter_work_list_from_course(pg, self.thread_log, wait_seconds=12.0)
                    items = core.read_work_list(pg, wait_seconds=8.0)
                    return ("works", core.snapshot_page(pg, w.context), items)

            # 4. Personal space -> read courses (wait for iframe)
            for pg in reversed(pages):
                if core.is_personal_space(pg.url):
                    core.close_stray_blank_pages(w.context, pg, min_age_seconds=1.0)
                    w.page = pg
                    courses = core.read_courses(pg, wait_seconds=8.0)
                    if not courses:
                        raise core.WorkflowError(
                            "个人空间里未读取到“我学的课”课程链接，请确认页面已加载完成。"
                        )
                    if len(courses) == 1:
                        core.enter_course_same_tab(pg, courses[0].href, self.thread_log)
                        core.enter_work_list_from_course(pg, self.thread_log, wait_seconds=12.0)
                        items = core.read_work_list(pg, wait_seconds=8.0)
                        return ("works", core.snapshot_page(pg, w.context), items)
                    return ("courses", core.snapshot_page(pg, w.context), courses)

            # 5. Login page
            for pg in reversed(pages):
                if core.is_login_page(pg.url):
                    return ("login", core.snapshot_page(pg, w.context), None)

            # 6. Error page
            for pg in reversed(pages):
                if core.is_error_page(pg.url):
                    diag = core.get_diagnostics(w.context)
                    raise core.WorkflowError(
                        core.diagnose_browser_error(
                            "当前停留在错误页", pg.url, diag.recent() if diag else []
                        )
                    )

            # 7. Fallback to saved list_url in same tab
            if self.list_url and core.is_http_url(self.list_url):
                pg = core.pick_primary_page(w.context)
                w.page = pg
                core.navigate_and_focus(pg, self.list_url, timeout=45000)
                if core.is_login_page(pg.url):
                    return ("login", core.snapshot_page(pg, w.context), None)
                items = core.read_work_list(pg, wait_seconds=6.0)
                return ("works", core.snapshot_page(pg, w.context), items)

            raise core.WorkflowError(
                "没有找到课程或“作业列表”页面。请先登录后停在个人空间或课程页，再点“读取/刷新列表”。"
            )

        def ok(result) -> None:
            kind, snap, payload = result
            self.set_busy(False, "就绪")
            self._update_sync_banner(snap)
            if kind == "login":
                self.log("页面仍停留在登录页，未读取到作业。")
                return
            if kind == "courses":
                self._last_auto_space_url = snap.url
                self.detected_courses = payload
                self._refresh_course_dropdown()
                self.log(
                    f"已读取到 {len(payload)} 门课程！请在左侧“快速进课”下拉框选课并点“进入作业”。"
                )
                return
            self._last_auto_work_url = snap.url
            self._apply_work_list(snap.url, payload, snap.course_name)

        def err(exc: Exception) -> None:
            self.set_busy(False, "读取失败")
            if "还没有打开学习通" in str(exc):
                self.browser_open = False
                self._set_pill(self.account_pill, "● 未连接", SLATE_SOFT, RED)
            self.log("读取失败：" + str(exc))
            messagebox.showerror("读取失败", str(exc))

        self.worker.submit(job, ok, err)

    def _apply_work_list(
        self, url: str, items: list[core.WorkItem], course_name: str = ""
    ) -> None:
        self.all_items = list(items)
        if course_name:
            self.current_course_name = course_name
        self.course_pill.configure(
            text=f"当前课程：{self.current_course_name or '已读取'}",
            fg_color=BLUE_SOFT,
            text_color=PRIMARY,
        )
        if core.is_http_url(url) and core.is_work_list_page(url):
            switched_course = bool(self.list_url and self.list_url != url)
            self.list_url = url
            self._save_settings()
            if self.current_course_name:
                self._remember_recent_course(self.current_course_name, url)
        else:
            switched_course = False

        actionable = [it for it in self.all_items if self._is_actionable(it)]
        skipped = len(self.all_items) - len(actionable)
        valid_titles = {it.title for it in actionable}
        if switched_course:
            self.selected_titles.clear()
        else:
            self.selected_titles &= valid_titles

        if self.pending_queries:
            self._run_match_and_select(self.pending_queries, append=False)
            self.pending_queries = []
        elif not self.selected_titles:
            self.selected_titles = {it.title for it in actionable if it.status == "待做"}

        self._render_tasks()
        self.log(
            f"已读取作业列表（{self.current_course_name or '当前课程'}）："
            f"可操作 {len(actionable)} 项，实验/不可操作 {skipped} 项。"
        )
        if skipped:
            skipped_items = [it for it in self.all_items if not self._is_actionable(it)]
            detail = "、".join(
                f"{it.title}[{it.status}{'' if it.can_open else '/无入口'}]"
                for it in skipped_items[:12]
            )
            self.log(f"已跳过（不参与作答）：{detail}")

    def _render_tasks(self) -> None:
        for frame in self.task_row_frames:
            frame.destroy()
        self.task_row_frames = []
        self.task_checks = []
        try:
            self.empty_label.pack_forget()
        except Exception:
            pass

        show_skipped = self.show_skipped_var.get()
        keyword = self.filter_var.get().strip().lower()
        keyword_norm = core.normalize_for_match(keyword) if keyword else ""

        actionable_total = sum(1 for it in self.all_items if self._is_actionable(it))
        skipped_total = len(self.all_items) - actionable_total
        todo_total = sum(
            1 for it in self.all_items if self._is_actionable(it) and it.status == "待做"
        )

        visible_items: list[core.WorkItem] = []
        for it in self.all_items:
            if not show_skipped and not self._is_actionable(it):
                continue
            if keyword_norm and keyword_norm not in core.normalize_for_match(it.title):
                continue
            visible_items.append(it)

        if not self.all_items:
            self.empty_label.pack(pady=64)
            self.task_summary.configure(
                text="还没有读取到作业列表；请先登录并进入课程“我的作业”。"
            )
            self._refresh_run_preview()
            return

        skip_note = f"（已隐藏实验/不可操作 {skipped_total} 项）" if (skipped_total and not show_skipped) else ""
        self.task_summary.configure(
            text=f"共 {actionable_total} 项可操作（待做 {todo_total} 项），当前显示 {len(visible_items)} 项{skip_note}。"
        )

        for it in visible_items:
            actionable = self._is_actionable(it)
            checked = actionable and (it.title in self.selected_titles)
            row = ctk.CTkFrame(
                self.task_scroll,
                fg_color=BLUE_ROW if checked else ROW_BG,
                corner_radius=11,
                border_width=2 if checked else 1,
                border_color=PRIMARY if checked else BORDER,
            )
            row.pack(fill="x", padx=2, pady=4)
            self.task_row_frames.append(row)

            var = tk.BooleanVar(value=checked)
            cb = ctk.CTkCheckBox(
                row,
                text="",
                variable=var,
                width=24,
                checkbox_width=20,
                checkbox_height=20,
                corner_radius=6,
                border_width=2,
                border_color="#94A3B8",
                fg_color=PRIMARY,
                hover_color=PRIMARY_HOVER,
                state="normal" if (actionable and not self.busy) else "disabled",
                command=lambda item=it, v=var, r=row: self._on_toggle_item(item, v, r),
            )
            cb.pack(side="left", padx=(12, 4), pady=8)

            info = ctk.CTkFrame(row, fg_color="transparent")
            info.pack(side="left", fill="x", expand=True)
            title_lbl = ctk.CTkLabel(
                info,
                text=it.title,
                font=font(14, "bold"),
                text_color=INK if actionable else FAINT,
                anchor="w",
            )
            title_lbl.pack(anchor="w", pady=(7, 0))

            meta_parts: list[str] = []
            if not actionable:
                meta_parts.append(
                    "实验/未找到作答入口（默认跳过）"
                    if it.can_open is False
                    else "实验类（默认跳过）"
                )
            elif it.redo_times is not None:
                meta_parts.append(f"可重做 {it.redo_times} 次")
            if it.status == "已完成" and it.score:
                meta_parts.append("已有成绩")
            meta = " · ".join(meta_parts) or ("等待作答" if it.status == "待做" else "可操作")
            meta_color = (
                RED
                if (actionable and it.status == "已完成" and it.redo_times == 0)
                else MUTED
            )
            meta_lbl = ctk.CTkLabel(
                info, text=meta, font=font(11), text_color=meta_color, anchor="w"
            )
            meta_lbl.pack(anchor="w", pady=(0, 7))

            if it.status == "待做":
                st_text, st_bg, st_fg = "待做", AMBER_SOFT, AMBER
            elif it.status == "已完成":
                st_text, st_bg, st_fg = "已完成", GREEN_SOFT, GREEN
            else:
                st_text, st_bg, st_fg = it.status, SLATE_SOFT, MUTED
            st_lbl = ctk.CTkLabel(
                row,
                text=st_text,
                fg_color=st_bg,
                text_color=st_fg,
                corner_radius=8,
                width=60,
                height=24,
                font=font(11, "bold"),
            )
            st_lbl.pack(side="right", padx=(4, 10))
            if it.score:
                sc_lbl = ctk.CTkLabel(
                    row,
                    text=f"{it.score} 分",
                    text_color=GREEN if it.score == "100" else INK,
                    font=font(13, "bold"),
                    width=54,
                )
                sc_lbl.pack(side="right", padx=(0, 2))
            else:
                sc_lbl = None

            if actionable:
                def _row_click(_e, item=it, v=var, r=row):
                    if self.busy:
                        return
                    v.set(not v.get())
                    self._on_toggle_item(item, v, r)

                for w in (row, info, title_lbl, meta_lbl, st_lbl):
                    w.bind("<Button-1>", _row_click)
                if sc_lbl is not None:
                    sc_lbl.bind("<Button-1>", _row_click)

            self.task_checks.append((var, cb, it, row))

        self._refresh_run_preview()

    def _on_toggle_item(
        self, item: core.WorkItem, var: tk.BooleanVar, row: ctk.CTkFrame
    ) -> None:
        checked = bool(var.get()) and self._is_actionable(item)
        if checked:
            self.selected_titles.add(item.title)
        else:
            self.selected_titles.discard(item.title)
        row.configure(
            fg_color=BLUE_ROW if checked else ROW_BG,
            border_width=2 if checked else 1,
            border_color=PRIMARY if checked else BORDER,
        )
        self._refresh_run_preview()

    # --------------------------------------------------- task specification
    def apply_query_text(self) -> None:
        raw = self.query_box.get("1.0", "end").strip()
        queries = core.split_task_queries(raw)
        if not queries:
            self._set_match_feedback("请先输入要做的作业，例如：第二章、3-5、待做、未满分。")
            return
        if not self.all_items:
            self.pending_queries = queries
            self._set_match_feedback(
                "已记住你的要求：\n• "
                + "、".join(queries)
                + "\n\n读取到作业列表后会自动匹配并勾选！"
            )
            self.log("已暂存任务要求：" + "、".join(queries))
            return
        self._run_match_and_select(queries, append=self.append_mode_var.get())

    def _run_match_and_select(self, queries: list[str], *, append: bool) -> None:
        actionable = [it for it in self.all_items if self._is_actionable(it)]
        skipped = [it for it in self.all_items if not self._is_actionable(it)]
        res = core.match_task_queries(queries, actionable)
        skipped_res = core.match_task_queries(res.unmatched, skipped) if res.unmatched else core.MatchResult([], [])

        if append:
            self.selected_titles |= set(res.matched_titles)
        else:
            self.selected_titles = set(res.matched_titles)

        lines: list[str] = []
        if res.details:
            lines.append(f"已识别并勾选 {len(res.matched_titles)} 项（当前共选 {len(self.selected_titles)} 项）：")
            for q, hits in res.details:
                lines.append(f"  ✓ 「{q}」→ {'、'.join(hits)}")
        else:
            lines.append("没有匹配到可操作的章节作业。")

        skipped_set = set(skipped_res.matched_titles)
        really_unmatched = [
            q
            for q in res.unmatched
            if q not in {qd[0] for qd in skipped_res.details}
        ]
        if skipped_set:
            lines.append("⚠ 匹配到但已跳过（实验/不可操作）：" + "、".join(sorted(skipped_set)))
        if really_unmatched:
            lines.append("✗ 未匹配到：" + "、".join(really_unmatched))

        self._set_match_feedback("\n".join(lines))
        self.log(
            f"按输入匹配：选中 {len(res.matched_titles)} 项"
            + (f"，未匹配 {len(really_unmatched)} 项" if really_unmatched else "")
            + "。"
        )
        self._render_tasks()

    def clear_query_input(self) -> None:
        self.query_box.delete("1.0", "end")
        self.pending_queries = []
        self._set_match_feedback("已清空输入。可以直接输入章节名、数字范围或直接在右侧勾选。")

    def select_todo(self) -> None:
        self.selected_titles = {
            it.title for it in self.all_items if self._is_actionable(it) and it.status == "待做"
        }
        self._set_match_feedback(f"快捷选择“待做”：已勾选 {len(self.selected_titles)} 项。")
        self._render_tasks()

    def select_not_hundred(self) -> None:
        self.selected_titles = {
            it.title
            for it in self.all_items
            if self._is_actionable(it)
            and (it.status == "待做" or (it.status == "已完成" and it.score != "100"))
        }
        self._set_match_feedback(f"快捷选择“未满分”：已勾选 {len(self.selected_titles)} 项。")
        self._render_tasks()

    def select_visible(self) -> None:
        for _var, _cb, it, _row in self.task_checks:
            if self._is_actionable(it):
                self.selected_titles.add(it.title)
        self._render_tasks()

    def clear_selection(self) -> None:
        self.selected_titles.clear()
        self._render_tasks()

    def choose_task_file(self) -> None:
        if self.busy:
            return
        path = filedialog.askopenfilename(
            title="选择任务清单（.txt / .json）",
            filetypes=[
                ("任务清单", "*.txt *.json"),
                ("文本文件", "*.txt"),
                ("JSON", "*.json"),
                ("所有文件", "*.*"),
            ],
        )
        if path:
            self._apply_task_file(path)

    def _on_drop_files(self, event):
        try:
            paths = list(self.root.tk.splitlist(event.data))
        except Exception:
            paths = [getattr(event, "data", "")]
        for p in paths:
            if p and Path(p).is_file():
                self._apply_task_file(p)
                break
        return getattr(event, "action", "copy")

    def _apply_task_file(self, path: str) -> None:
        try:
            queries = parse_task_file(path)
            if not queries:
                raise ValueError("任务清单里没有可识别的作业标题。")
        except Exception as exc:
            self.log("导入清单失败：" + str(exc))
            messagebox.showerror("导入失败", str(exc))
            return
        self.query_box.delete("1.0", "end")
        self.query_box.insert("1.0", "\n".join(queries))
        self.log(f"已从 {Path(path).name} 导入 {len(queries)} 条任务要求。")
        self.apply_query_text()

    # ------------------------------------------------------------ execution
    def run_selected(self) -> None:
        if self.busy:
            return
        selected_items = self._selected_items()
        if not selected_items:
            messagebox.showinfo("未选作业", "请先输入章节并点“识别并勾选”，或直接在右侧勾选。")
            return
        if not self.list_url:
            messagebox.showinfo("请先读取作业", "请先登录学习通并进入课程的作业列表。")
            return
        use_feedback = self.answer_mode == ANSWER_MODE_FEEDBACK
        if not use_feedback and not self.ai_api_key:
            messagebox.showerror(
                "还没有配置 DeepSeek",
                "当前是 DeepSeek 模式，请先点右上角“答题设置”填写 API Key 并保存；\n或者把答题方式切回“标准答案回显重做（全自动·默认）”。",
            )
            self.open_ai_settings()
            return
        if not use_feedback and not self.ai_auto_submit and len(selected_items) > 1:
            messagebox.showinfo(
                "只填不提交模式",
                "当前关闭了自动提交，一次只能处理 1 项作业，请只勾选一项；\n"
                "或到“AI 设置”打开自动提交后再批量执行。",
            )
            return

        zero_redo = [
            it.title
            for it in selected_items
            if it.status == "已完成" and it.redo_times is not None and it.redo_times <= 0
        ]
        if zero_redo:
            messagebox.showerror(
                "剩余重做次数不足",
                "以下章节剩余重做次数为 0，无法执行：\n" + "、".join(zero_redo),
            )
            return

        lines = []
        for it in selected_items:
            redo_txt = f"可重做 {it.redo_times} 次" if it.redo_times is not None else "次数未知"
            score_txt = f"当前 {it.score}分" if it.score else it.status
            lines.append(f"• {it.title}（{score_txt}，{redo_txt}）")

        course_line = f"课程：{self.current_course_name}\n\n" if self.current_course_name else ""
        if use_feedback:
            flow_line = (
                "答题方式：标准答案回显重做（全自动）\n"
                "每份作业独立按以下流程完成，全部自动提交，无需你动手：\n"
                "① 先固定盲填并提交 → ② 读取学习通显示的标准答案 → ③ 按标准答案修正/重做并再次提交 → ④ 核验100分后才进入下一份。\n"
                "不会调用 DeepSeek，不产生 API 费用；会消耗平台作答/重做次数。"
            )
        elif self.ai_auto_submit:
            flow_line = (
                f"答题引擎：DeepSeek（{self.ai_model}，{'思考模式' if self.ai_thinking else '非思考模式'}）\n"
                "流程：逐题读取题目 → DeepSeek 作答 → 自动填写 → 提交 → 未满100自动订正到100。\n"
                "提交会消耗平台作答/重做次数，并按实际 token 用量从你的 DeepSeek 账户扣费。"
            )
        else:
            flow_line = (
                f"答题引擎：DeepSeek（{self.ai_model}，{'思考模式' if self.ai_thinking else '非思考模式'}）\n"
                "流程：逐题读取题目 → DeepSeek 作答 → 自动填写 → 停在作答页，不提交，供你人工检查后手动提交。"
            )
        confirmed = messagebox.askyesno(
            "确认开始执行",
            course_line
            + "即将处理以下章节作业：\n\n"
            + "\n".join(lines)
            + "\n\n"
            + flow_line,
        )
        if not confirmed:
            return

        tasks = [it.title for it in selected_items]
        list_url = self.list_url
        auto_submit = self.ai_auto_submit
        fill_only = (not use_feedback) and (not auto_submit)
        client = None if use_feedback else self._make_ai_client()
        self.set_busy(True, "全自动逐项处理中……" if use_feedback else "DeepSeek 正在答题……")
        self.progress.set(0)
        if use_feedback:
            self.log("开始全自动执行（标准答案回显重做：盲填→读答案→重做→100分）：" + "、".join(tasks))
        else:
            self.log(
                "开始执行（DeepSeek "
                + self.ai_model
                + ("，自动提交）：" if auto_submit else "，只填不提交）：")
                + "、".join(tasks)
            )

        def job(w: BrowserWorker):
            pages = w.active_live_pages()
            page = next((pg for pg in reversed(pages) if core.is_work_list_page(pg.url)), None)
            if page is None:
                page = core.pick_primary_page(w.context)
            w.page = page
            summary: list[str] = []
            total = len(tasks)
            for idx, task in enumerate(tasks, 1):
                self.root.after(
                    0,
                    lambda i=idx, n=total, t=task: self.run_status.configure(
                        text=(f"全自动处理 {i}/{n}：{t}" if use_feedback else f"DeepSeek 正在作答 {i}/{n}：{t}")
                    ),
                )
                self.thread_log(f"=== 开始：{task} ===")
                core.navigate_and_focus(page, list_url, timeout=45000)
                core.ensure_old_ui_and_logged_in(page)
                page = core.open_work_from_list(page, task, self.thread_log)
                w.page = page
                if use_feedback:
                    metrics = core.run_current_attempt(
                        page,
                        task,
                        self.result_dir,
                        log=self.thread_log,
                        already_open=True,
                        list_url=list_url,
                    )
                else:
                    metrics = core.run_ai_attempt(
                        page,
                        task,
                        self.result_dir,
                        client,
                        log=self.thread_log,
                        fill_only=fill_only,
                    )
                self.root.after(0, lambda p=idx / total: self.progress.set(p))
                if use_feedback:
                    fp = metrics.get("first_pass") or {}
                    score_txt = f"{metrics.get('final_score') or '-'} 分（{metrics.get('final_status')}）"
                    summary.append(f"{task}：{score_txt}")
                    self.thread_log(
                        f"{task} 全自动完成：盲填首轮命中 {fp.get('fully_correct', '-')}/{fp.get('total', metrics.get('total', '-'))}，"
                        f"已按平台标准答案自动重做订正，最终 {score_txt}，用时 {metrics.get('duration_seconds')} 秒。"
                    )
                elif metrics.get("submitted"):
                    score_txt = f"{metrics.get('final_score') or '-'} 分（{metrics.get('final_status')}）"
                    summary.append(f"{task}：{score_txt}")
                    self.thread_log(
                        f"{task} 完成：{score_txt}，AI 调用 {metrics.get('ai_calls')} 次，"
                        f"tokens {metrics.get('ai_usage', {}).get('total_tokens', 0)}，"
                        f"估算费用 ¥{metrics.get('ai_cost_cny', 0):.4f}，用时 {metrics.get('duration_seconds')} 秒。"
                    )
                else:
                    summary.append(f"{task}：AI 已填写，待人工检查提交")
                    self.thread_log(
                        f"{task}：AI 已填写全部 {metrics.get('total')} 题，耗时 {metrics.get('duration_seconds')} 秒，"
                        f"估算费用 ¥{metrics.get('ai_cost_cny', 0):.4f}。"
                    )
                try:
                    suffix = ("完成状态" if use_feedback else ("AI已填待提交" if fill_only else "AI完成状态"))
                    page.screenshot(
                        path=str(
                            self.result_dir / f"{core.safe_filename(task)}-{suffix}.png"
                        ),
                        full_page=True,
                    )
                except Exception:
                    pass
                if fill_only:
                    return core.snapshot_page(page, w.context), None, summary

            core.navigate_and_focus(page, list_url, timeout=45000)
            return core.snapshot_page(page, w.context), core.read_work_list(page, wait_seconds=6.0), summary

        def ok(res) -> None:
            snap, items, summary = res
            self.progress.set(1)
            self.set_busy(False, "AI 已填写 · 待人工提交" if fill_only else "全部完成 · 已更新列表")
            self._update_sync_banner(snap)
            self._last_auto_work_url = snap.url
            if items is None:
                self.log("AI 已填写完成，未提交。请到 Edge 作答页人工检查后手动点击提交。")
                messagebox.showinfo(
                    "AI 已填写完成（未提交）",
                    "答案已填写到作答页，当前没有提交。\n请在 Edge 中人工检查后自行点击提交。\n\n"
                    + "\n".join(summary),
                )
                return
            self._apply_work_list(snap.url, items, snap.course_name)
            self.log("全部完成。" + "；".join(summary))
            if use_feedback:
                messagebox.showinfo(
                    "全自动执行完成",
                    "已逐项全自动完成所选作业（盲填提交 → 读取平台标准答案 → 自动重做订正 → 核验100分），全部由软件自动提交，无需人工操作：\n\n"
                    + "\n".join(summary)
                    + "\n\n每份作业的详细报告和完成截图见 results 文件夹。",
                )
            else:
                messagebox.showinfo(
                    "执行完成",
                    "已使用 DeepSeek 完成所选作业：\n\n"
                    + "\n".join(summary)
                    + "\n\n逐题答案、token 用量与估算费用见 results 文件夹中的 *-AI-report.json。",
                )

        def err(exc: Exception) -> None:
            self.set_busy(False, "执行中断")
            self.log("执行中断：" + str(exc))
            self.log(traceback.format_exc())
            messagebox.showerror("执行中断", str(exc))

        self.worker.submit(job, ok, err)

    def open_result_dir(self) -> None:
        try:
            os.startfile(self.result_dir)  # type: ignore[attr-defined]
        except Exception as exc:
            messagebox.showerror("打不开结果文件夹", str(exc))

    def open_readme(self) -> None:
        target = resource_path("README.md")
        if target is None:
            messagebox.showinfo("使用说明", "没有找到 README.md，请查看程序目录。")
            return
        try:
            os.startfile(target)  # type: ignore[attr-defined]
        except Exception as exc:
            messagebox.showerror("打不开使用说明", str(exc))

    def on_close(self) -> None:
        self._closing = True
        if self._poll_job is not None:
            try:
                self.root.after_cancel(self._poll_job)
            except Exception:
                pass
            self._poll_job = None
        self.worker.shutdown()
        self.root.destroy()


def launch_gui() -> None:
    ctk.set_appearance_mode("light")
    ctk.set_default_color_theme("blue")
    root = DnDCTk()
    AssistantApp(root)
    root.mainloop()


if __name__ == "__main__":
    launch_gui()
