"""Core browser, navigation, and homework workflow for Chaoxing / Xuexitong.

Design principles (per workflow specification):
1. Use only a dedicated Edge user_data_dir so the user logs in manually; never
   read external browser cookie DBs, passwords, or log sensitive info.
2. Never rely on `target="_blank"` new-tab navigation (which can stall on
   `about:blank` in Playwright + Edge). Always navigate courses and work lists
   in the same tab.
3. Never guess answers with AI: run fixed baseline fill -> submit -> read
   platform "正确答案" feedback -> apply -> submit -> verify "已完成 100分".
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import time
import weakref
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import Page

import ai_engine

LogFn = Callable[[str], None]

CHAOXING_HOME_URL = "https://i.chaoxing.com/"

# Injected into every frame so clicking Chaoxing links with target=_blank / _new
# (or inherited <base target="_blank">) navigates the top-level current tab
# instead of opening a stuck about:blank tab. Named iframe targets (e.g.
# frame_content) and external third-party URLs are left untouched.
SAME_TAB_INIT_SCRIPT = r"""
(() => {
  if (window.__xxtSameTabPatched) return;
  window.__xxtSameTabPatched = true;

  const isChaoxingHost = (host) => {
    const h = (host || '').toLowerCase();
    return h === 'chaoxing.com' || h.endsWith('.chaoxing.com') || h === '127.0.0.1' || h === 'localhost';
  };

  const isChaoxingContext = () => {
    return isChaoxingHost(window.location && window.location.hostname);
  };

  const isBlankTarget = (raw) => {
    const t = (raw || '').trim().toLowerCase();
    return t === '_blank' || t === '_new';
  };

  const getBaseTarget = () => {
    const base = document.querySelector('base[target]');
    return base ? (base.getAttribute('target') || '').trim() : '';
  };

  const resolveHttpUrl = (rawHref) => {
    if (!rawHref) return '';
    const trimmed = rawHref.trim();
    if (!trimmed || trimmed.startsWith('#') || trimmed.toLowerCase().startsWith('javascript:')) return '';
    try {
      const parsed = new URL(trimmed, window.location.href);
      if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return '';
      if (!isChaoxingHost(parsed.hostname)) return '';
      return parsed.href;
    } catch (_) {
      return '';
    }
  };

  const navTop = (url) => {
    try {
      window.top.location.href = url;
    } catch (_) {
      window.location.href = url;
    }
  };

  document.addEventListener('click', (ev) => {
    if (!isChaoxingContext()) return;
    if (ev.defaultPrevented || ev.button !== 0 || ev.ctrlKey || ev.metaKey || ev.shiftKey || ev.altKey) return;
    const target = ev.target;
    if (!target || !target.closest) return;
    const anchor = target.closest('a[href]');
    if (!anchor) return;
    const explicitTarget = anchor.getAttribute('target');
    const effectiveTarget = (explicitTarget !== null && explicitTarget !== '') ? explicitTarget : getBaseTarget();
    if (!isBlankTarget(effectiveTarget)) return;
    const href = resolveHttpUrl(anchor.getAttribute('href') || anchor.href || '');
    if (!href) return;
    ev.preventDefault();
    ev.stopPropagation();
    navTop(href);
  }, true);

  document.addEventListener('submit', (ev) => {
    if (!isChaoxingContext()) return;
    const form = ev.target;
    if (!form || form.tagName !== 'FORM') return;
    const explicitTarget = form.getAttribute('target');
    const effectiveTarget = (explicitTarget !== null && explicitTarget !== '') ? explicitTarget : getBaseTarget();
    if (isBlankTarget(effectiveTarget)) {
      form.setAttribute('target', '_top');
    }
  }, true);

  const origOpen = window.open;
  window.open = function(url, name, specs) {
    if (isChaoxingContext() && typeof url === 'string') {
      const href = resolveHttpUrl(url);
      if (href) {
        navTop(href);
        return window.top;
      }
    }
    return origOpen ? origOpen.apply(window, arguments) : null;
  };
})();
"""


class WorkflowError(RuntimeError):
    """Explicit stop error with user-facing diagnostic message."""


@dataclass
class CourseItem:
    title: str
    href: str


@dataclass
class WorkItem:
    index: int
    title: str
    status: str
    score: Optional[str]
    redo_times: Optional[int]
    can_open: bool
    text: str
    entry_hint: str = ""
    do_entry: bool = False


@dataclass
class ReviewItem:
    index: int
    qtype: str
    correct: str
    mine: str


@dataclass
class MatchResult:
    matched_titles: list[str]
    unmatched: list[str]
    details: list[tuple[str, list[str]]] = field(default_factory=list)


@dataclass
class PageSnapshot:
    kind: str
    url: str
    title: str
    course_name: str
    blank_tab_count: int = 0
    recent_errors: list[str] = field(default_factory=list)


class BrowserDiagnostics:
    """Lightweight ring buffer capturing load failures and page lifetimes."""

    def __init__(self, maxlen: int = 20) -> None:
        self.events: deque[str] = deque(maxlen=maxlen)
        self.page_created_at: dict[int, float] = {}
        self._attached_pages: set[int] = set()

    def record(self, message: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.events.append(f"[{stamp}] {message}")

    def recent(self, limit: int = 6) -> list[str]:
        return list(self.events)[-limit:]

    def attach_page(self, page: Page) -> None:
        pid = id(page)
        if pid not in self.page_created_at:
            self.page_created_at[pid] = time.time()
        if pid in self._attached_pages:
            return
        self._attached_pages.add(pid)

        def _on_request_failed(req) -> None:
            try:
                failure = req.failure
                err_text = (
                    failure.get("errorText")
                    if isinstance(failure, dict)
                    else str(failure or "")
                )
                if not err_text:
                    err_text = "failed"
                if "ERR_ABORTED" in err_text and req.resource_type not in ("document",):
                    return
                if req.resource_type in ("document", "sub_frame", "xhr", "fetch"):
                    u = urlsplit(req.url or "")
                    short_url = f"{u.netloc}{u.path}" if u.netloc else (req.url or "")
                    self.record(f"请求失败 ({req.resource_type}): {err_text} @ {short_url}")
            except Exception:
                pass

        def _on_response(resp) -> None:
            try:
                if resp.status >= 400 and resp.request.resource_type == "document":
                    u = urlsplit(resp.url or "")
                    short_url = f"{u.netloc}{u.path}" if u.netloc else (resp.url or "")
                    self.record(f"HTTP {resp.status} @ {short_url}")
            except Exception:
                pass

        def _on_crash() -> None:
            self.record("浏览器标签页渲染进程崩溃（crash）")

        def _on_close() -> None:
            self.page_created_at.pop(pid, None)
            self._attached_pages.discard(pid)

        try:
            page.on("requestfailed", _on_request_failed)
            page.on("response", _on_response)
            page.on("crash", _on_crash)
            page.on("close", _on_close)
        except Exception:
            pass

    def page_age(self, page: Page) -> float:
        created = self.page_created_at.get(id(page))
        if created is None:
            return 999.0
        return max(0.0, time.time() - created)


_CONTEXT_DIAGNOSTICS: "weakref.WeakKeyDictionary[object, BrowserDiagnostics]" = (
    weakref.WeakKeyDictionary()
)


def get_diagnostics(context) -> Optional[BrowserDiagnostics]:
    if context is None:
        return None
    try:
        return _CONTEXT_DIAGNOSTICS.get(context)
    except TypeError:
        return None


LIST_JS = r"""
(els) => els.map((li, index) => {
  const titleEl =
    li.querySelector('.titTxt a[title]') ||
    li.querySelector('.titTxt a') ||
    li.querySelector('a[title]') ||
    li.querySelector('.titTxt');
  const inspect = li.querySelector('a.inspectTask');
  const text = (li.innerText || '').replace(/\s+/g, ' ').trim();
  const scoreMatch = text.match(/(\d+(?:\.\d+)?)\s*分/);
  let status = '其他';
  if (text.includes('已完成')) status = '已完成';
  else if (text.includes('待做')) status = '待做';
  else if (text.includes('待批阅')) status = '待批阅';
  else if (text.includes('未开始')) status = '未开始';
  const rawTitle = titleEl
    ? ((titleEl.getAttribute && titleEl.getAttribute('title')) || titleEl.innerText || '').trim()
    : '';

  // ---- 作答入口识别（兼容不同账号 / 不同作业状态下按钮模板不一致）----
  const norm = (s) => (s || '').replace(/\s+/g, '');
  const DO_TEXT = /做作业|开始做|去做作业|去作答|开始作答|立即作答|继续做|继续作答|继续作业|重做|重新做|再次作答|去完成|开始作业|进入作业/;
  const VIEW_TEXT = /查看|详情|解析|答案|打印|下载|举报|删除|讨论|批阅|成绩|已完成/;
  const DO_SIGNAL = /doHomeWork|goHomeWork|homework\/do|workBtn|redoTask|doWork\b|startWork|answerWork/i;
  const VIEW_SIGNAL = /viewWork|workDetail|viewHomework|checkWork|lookWork/i;

  const inspectText = inspect ? norm(inspect.innerText || inspect.textContent) : '';
  let entry = null;
  let entryHint = '';
  let doEntry = false;

  if (inspect) {
    entry = inspect;
    entryHint = 'inspectTask:' + inspectText;
    // inspectTask 的文案若是“做作业/重做”等，说明它是可直接作答的入口；
    // 若只是“查看”，仍保留旧行为可点，但不把它当作绕过“实验”过滤的依据。
    doEntry = !!inspectText && !VIEW_TEXT.test(inspectText);
  }

  if (!entry) {
    const anchors = Array.from(li.querySelectorAll('a, button, [role="button"]'));
    // 第一优先：文案明确是作答动作的按钮
    for (const a of anchors) {
      const txt = norm(a.innerText || a.textContent);
      if (!txt || !DO_TEXT.test(txt) || VIEW_TEXT.test(txt)) continue;
      entry = a;
      entryHint = 'text:' + txt.slice(0, 24) + '|' + String(a.className || '').slice(0, 60);
      doEntry = true;
      break;
    }
    // 第二优先：文案不典型（图标/英文/无文字），但 href/onclick/class 明确指向作答
    if (!entry) {
      for (const a of anchors) {
        const txt = norm(a.innerText || a.textContent);
        const sig = [
          a.className || '',
          a.getAttribute('href') || '',
          a.getAttribute('onclick') || '',
          a.getAttribute('data') || '',
          a.getAttribute('data-url') || '',
          a.getAttribute('data-href') || ''
        ].join(' ');
        if (VIEW_TEXT.test(txt) || VIEW_SIGNAL.test(sig)) continue;
        if (!DO_SIGNAL.test(sig)) continue;
        entry = a;
        entryHint = 'signal:' + txt.slice(0, 16) + '|' + sig.replace(/\s+/g, ' ').slice(0, 120);
        doEntry = true;
        break;
      }
    }
  }

  return {
    index,
    title: rawTitle.replace(/\s+/g, ' '),
    status,
    score: scoreMatch ? scoreMatch[1] : null,
    redo_times: inspect ? Number(inspect.getAttribute('data4') || 0) : null,
    can_open: !!entry,
    text,
    entry_hint: entryHint,
    do_entry: doEntry
  };
})
"""

# v2.3: 从“可见的作答按钮”反向定位作业卡片。
# 学习通不同账号/不同批次会下发不同的列表模板：老模板是 li.lookLi + a.inspectTask，
# 新模板是 div 卡片 + 绿色“做作业/查看”按钮，按钮甚至可能是 <input> 或 <span>。
# 这里不依赖 li.lookLi 与 a.inspectTask，只依赖页面上用户真实看得见的按钮文字，
# 再向上找到同时包含标题和“作业状态/开始时间/截止时间”的最近容器作为一张作业卡片。
VISIBLE_LIST_JS = r"""
() => {
  const norm = (s) => (s || '').replace(/[\s\u00a0]+/g, ' ').trim();
  const sq = (s) => (s || '').replace(/[\s\u00a0]+/g, '');
  const cleanAction = (s) => sq(s).replace(/[\[\]【】()（）「」『』<>《》]/g, '');
  const DO_WORDS = '做作业|开始做作业|开始做|去做作业|去完成|去作答|开始作答|立即作答|继续做作业|继续做|继续作答|重做作业|重做|重新做|申请重做|申请重做作业|重新作答|再次作答|再次做|再做一次|进入作业';
  const ACTION_RE = new RegExp('^(?:' + DO_WORDS + '|查看|查看详情|查看作业|查看答案|查看解析)$');
  const DO_RE = new RegExp('^(?:' + DO_WORDS + ')$');
  const META_RE = /^(?:作业状态|开始时间|截止时间|创建时间|发布时间|结束时间|作业类型|作业名称)/;
  const STATUS_WORD_RE = /(已完成|待做|待批阅|未开始|已过期|待重做|待提交|未提交|已提交|已截止|进行中)/;

  const visible = (el) => {
    if (!el || !el.getBoundingClientRect) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = window.getComputedStyle(el);
    return cs.display !== 'none' && cs.visibility !== 'hidden' && cs.opacity !== '0';
  };
  const labelOf = (el) => {
    if (!el) return '';
    if (el.tagName === 'INPUT') return norm(el.value || '');
    return norm(el.innerText || el.textContent || '');
  };
  const clickableOf = (el) =>
    el.closest('a,button,[role="button"],[onclick],input[type="button"],input[type="submit"]') || el;
  const textOf = (el) => norm(el.innerText || el.textContent || '');

  // 1) 收集所有可见的作答/查看按钮（同一条件的内层 span 与外层 a 只取一次）
  const matched = [];
  const nodes = Array.from(document.querySelectorAll(
    'a,button,input[type="button"],input[type="submit"],[role="button"],[onclick],span,div,strong'
  ));
  for (const el of nodes) {
    const raw = labelOf(el);
    if (!raw || raw.length > 16) continue;
    const txt = cleanAction(raw);
    if (!ACTION_RE.test(txt)) continue;
    if (!visible(el)) continue;
    let clickable = clickableOf(el);
    // v3.2: 真实页面里 <div class="titOper"><p><a class="Btn_red_1 inspectTask"><span>做作业</span></a></p></div>
    // 外层 div 的文字同样是“做作业”，但真正可点击的是右侧的小 <a>。若选中外层 div，
    // Playwright 会点在 div 正中间而错过右侧按钮，所以必须优先落到内部的交互控件。
    if (clickable === el && !['A', 'BUTTON', 'INPUT'].includes(String(el.tagName || '').toUpperCase())) {
      const inner = el.querySelector('a,button,input[type="button"],input[type="submit"],[role="button"],[onclick]');
      if (inner && ACTION_RE.test(cleanAction(labelOf(inner)))) clickable = inner;
    }
    if (!visible(clickable)) continue;
    let label = labelOf(clickable);
    let actionText = cleanAction(label);
    if (!ACTION_RE.test(actionText)) { label = raw; actionText = txt; }
    // 顶部导航里的“查看”不是作业按钮
    if (/^查看/.test(actionText) && clickable.closest('nav,header')) continue;
    if (matched.some((m) => m.clickable === clickable)) continue;
    matched.push({ clickable, label, actionText, doEntry: DO_RE.test(actionText) });
  }

  // 2) 在容器内找标题
  const extractTitle = (box, clickable) => {
    const sels = [
      '.titTxt a[title]', '.titTxt', '.overHidden2', 'a[title]',
      '[class*="title" i]', '[class*="tit"]', '[class*="name" i]',
      'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'strong', 'p'
    ];
    for (const sel of sels) {
      let cands = [];
      try { cands = Array.from(box.querySelectorAll(sel)); } catch (_) { continue; }
      for (const cand of cands) {
        if (!visible(cand)) continue;
        if (cand === clickable || cand.contains(clickable) || clickable.contains(cand)) continue;
        let t = norm(cand.getAttribute('title') || '') || norm(cand.innerText || cand.textContent || '');
        if (!t || t.length < 2 || t.length > 100) continue;
        if (META_RE.test(t)) continue;
      if (ACTION_RE.test(cleanAction(t))) continue;
        if (/作业状态[：:]|开始时间[：:]|截止时间[：:]|\d{4}-\d{2}-\d{2}\s+\d{1,2}:\d{2}/.test(t)) continue;
        if (/^(待做|已完成|待批阅|未开始|已过期|待重做)$/.test(t)) continue;
        return t;
      }
    }
    return '';
  };

  // 3) 每个按钮向上找“最像一张作业卡片”的容器
  const cards = [];
  for (const m of matched) {
    let box = m.clickable.parentElement;
    let depth = 0;
    let best = null;
    while (box && box !== document.documentElement && box !== document.body && depth < 10) {
      const t = textOf(box);
      if (t.length > 3000) break;
      const title = extractTitle(box, m.clickable);
      const hasStatusLabel = /作业状态/.test(t);
      const hasStatusWord = STATUS_WORD_RE.test(t);
      const hasTime = /(开始时间|截止时间|创建时间|发布时间|结束时间)/.test(t);
      const innerActions = matched.filter((x) => box.contains(x.clickable)).length;
      let score = 0;
      if (title) score += 3;
      if (hasStatusLabel) score += 2.5;
      else if (hasStatusWord) score += 1;
      if (hasTime) score += 1;
      if (box.tagName === 'LI') score += 1;
      if (/(work|homework|task|item|card|list)/i.test(String(box.className || ''))) score += 0.5;
      if (innerActions > 1) score -= 2;
      score -= depth * 0.1;
      if (title && (hasStatusLabel || hasStatusWord || hasTime || box.tagName === 'LI')) {
        if (!best || score > best.score) best = { box, title, text: t, score };
      }
      box = box.parentElement;
      depth += 1;
    }
    if (best) {
      m._title = best.title;
      let groupKey = best.box;
      try { groupKey = best.box.closest('li.lookLi') || best.box; } catch (_) {}
      cards.push({ box: best.box, groupKey, title: best.title, text: best.text, matched: m });
    }
  }

  // v3.4: 额外给每个可见动作打上 data-xxt-action，供“查看答案/重做”流程精确定位同一张卡片的按钮
  const actionRegistry = [];
  for (const m of matched) {
    if (!m._title) continue;
    const ai = actionRegistry.length;
    try { m.clickable.setAttribute('data-xxt-action', String(ai)); } catch (_) {}
    actionRegistry.push({ i: ai, title: m._title, label: m.label, actionText: m.actionText, doEntry: m.doEntry });
  }
  try { window.__xxtWorkActions = actionRegistry; } catch (_) {}

  // 4) 同一张卡片可能同时有“做作业”和“查看”，优先保留作答按钮
  const grouped = [];
  for (const c of cards) {
    const old = grouped.find((g) => g.groupKey === c.groupKey);
    if (!old) { grouped.push(c); continue; }
    if (c.matched.doEntry && !old.matched.doEntry) grouped[grouped.indexOf(old)] = c;
  }

  const rows = [];
  const registry = [];
  grouped.forEach((c) => {
    const text = c.text;
    let status = '其他';
    const sm = text.match(/作业状态\s*[：:]\s*([^\s，,。；;|]{1,12})/);
    if (sm) status = sm[1];
    else {
      const sw = text.match(STATUS_WORD_RE);
      if (sw) status = sw[1];
    }
    if (status.includes('已完成')) status = '已完成';
    else if (status.includes('待做') || status.includes('未开始') || status.includes('进行中')) status = '待做';
    else if (status.includes('待批阅')) status = '待批阅';
    else if (status.includes('过期') || status.includes('截止') && !status.includes('未')) status = '已过期';
    const scoreMatch = text.match(/(\d+(?:\.\d+)?)\s*分/);
    let redo = null;
    try {
      const d4 = c.matched.clickable.getAttribute('data4');
      const d4b = d4 === null ? c.box.querySelector('[data4]') : null;
      const raw4 = d4 !== null ? d4 : (d4b ? d4b.getAttribute('data4') : null);
      if (raw4 !== null && raw4 !== undefined) redo = Number(raw4 || 0);
    } catch (_) {}
    const index = rows.length;
    try { c.matched.clickable.setAttribute('data-xxt-entry', String(index)); } catch (_) {}
    registry.push({ clickable: c.matched.clickable, label: c.matched.label, title: c.title });
    rows.push({
      index,
      title: c.title,
      status,
      score: scoreMatch ? scoreMatch[1] : null,
      redo_times: Number.isFinite(redo) ? redo : null,
      can_open: !!c.matched.doEntry,
      text: text.slice(0, 400),
      entry_hint: 'visible:' + c.matched.label + '|' + c.matched.clickable.tagName + '.' + String(c.matched.clickable.className || '').slice(0, 50),
      do_entry: !!c.matched.doEntry
    });
  });
  try { window.__xxtWorkEntries = registry; } catch (_) {}
  return rows;
}
"""


COURSES_JS = r"""
() => {
  const selectors = [
    'a.courseName[href]',
    '.course-name a[href]',
    '.course-info a[href*="stucoursemiddle"]',
    'a[href*="stucoursemiddle"]',
    'a[href*="studentcourse"]',
  ];
  const byHref = new Map();
  for (const sel of selectors) {
    for (const a of document.querySelectorAll(sel)) {
      let href = (a.href || a.getAttribute('href') || '').trim();
      if (!href) continue;
      if (href.startsWith('/')) {
        try { href = new URL(href, window.location.href).href; } catch (_) {}
      }
      if (!href.startsWith('http')) continue;
      const rawTitle = (
        a.getAttribute('title') ||
        a.innerText ||
        ''
      ).replace(/\s+/g, ' ').trim();
      if (!rawTitle) continue;
      const existing = byHref.get(href);
      // Prefer a cleaner/longer non-empty title if the same href appears twice
      // (e.g. cover image link followed by actual course name link).
      if (!existing || (rawTitle.length > existing.length && rawTitle.length <= 80)) {
        byHref.set(href, rawTitle);
      }
    }
  }
  return Array.from(byHref.entries()).map(([href, title]) => ({ title, href }));
}
"""


def default_log(message: str) -> None:
    print(message, flush=True)


def normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", value.replace("\u3000", " ")).strip()


def safe_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", name).strip() or "task"


def is_http_url(url: Optional[str]) -> bool:
    return bool(url and url.strip().startswith(("http://", "https://")))


def is_error_page(url: Optional[str]) -> bool:
    low = (url or "").lower()
    return low.startswith(("chrome-error://", "edge-error://", "about:neterror"))


def is_login_page(url: Optional[str]) -> bool:
    low = (url or "").lower()
    return "passport" in low or "/login" in low


def is_new_ui_page(url: Optional[str]) -> bool:
    low = (url or "").lower()
    if is_attempt_page(url):
        return False
    return "mooc2-ans" in low or "mooc2/work/list" in low


def is_personal_space(url: Optional[str]) -> bool:
    raw = (url or "").strip()
    if not raw or is_login_page(raw):
        return False
    low = raw.lower()
    if "i.chaoxing.com/base" in low:
        return True
    try:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").rstrip("/")
        if host == "i.chaoxing.com" and path in ("", "/base"):
            return True
        if host.endswith(".chaoxing.com") and path == "/base":
            return True
    except Exception:
        pass
    return False


def is_course_page(url: Optional[str]) -> bool:
    low = (url or "").lower()
    return "studentcourse" in low or "stucoursemiddle" in low


def is_work_list_page(url: Optional[str]) -> bool:
    return "getallwork" in (url or "").lower()


def is_attempt_page(url: Optional[str]) -> bool:
    low = (url or "").lower()
    if not low or is_work_list_page(url) or is_login_page(url):
        return False
    return any(
        token in low
        for token in (
            "dohomeworknew",
            "dohomework",
            "/dowork",
            "dowork?",
            "/work/do",
            "work/dowork",
            "homework/do",
            "work/dodework",
            "work/startwork",
        )
    )


def is_work_detail_or_record_page(url: Optional[str]) -> bool:
    low = (url or "").lower()
    return any(
        token in low for token in ("selectworkquestionyipiyue", "record-list", "viewwork")
    )


def classify_page(url: Optional[str]) -> str:
    raw = (url or "").strip()
    if not raw or raw == "about:blank":
        return "empty"
    if is_error_page(raw):
        return "error"
    if is_login_page(raw):
        return "login"
    if is_new_ui_page(raw):
        return "new_ui"
    if is_work_list_page(raw):
        return "work_list"
    if is_attempt_page(raw):
        return "attempt"
    if is_work_detail_or_record_page(raw):
        return "work_detail"
    if is_course_page(raw):
        return "course"
    if is_personal_space(raw):
        return "personal_space"
    return "other"


def extract_course_name(page_title: str, fallback: str = "") -> str:
    cleaned = normalize_space(page_title or "")
    for suffix in ("-作业", "-首页", "-章节", "-资料", "-通知", "-讨论", "-统计", "-考试"):
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)].strip()
            break
    if cleaned in ("个人空间", "用户登录", "作答页", "我的作业", "作答记录", ""):
        return fallback
    return cleaned


def detect_proxy_summary() -> Optional[str]:
    """Read-only check of Windows system proxy settings for load-failure diagnostics."""
    if sys.platform != "win32":
        return None
    try:
        import winreg

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if not enabled:
                return None
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
            server_str = str(server).strip()
            return server_str or "已启用"
    except Exception:
        return None


def diagnose_browser_error(
    exc: Exception | str,
    page_url: str = "",
    net_errors: Optional[list[str]] = None,
) -> str:
    """Turn raw Playwright/Chromium network errors into clear Chinese guidance."""
    raw = str(exc)
    detail_blob = raw + "\n" + "\n".join(net_errors or [])
    upper = detail_blob.upper()
    proxy = detect_proxy_summary()

    if "PROCESSSINGLETON" in upper or "PROFILE" in upper and "IN USE" in upper:
        return (
            "专用 Edge 登录目录正被另一个窗口占用。"
            "请先关闭之前的学习通作业助手或残留的 Edge 进程，再重试。"
        )
    if "CHANNEL 'MSEDGE'" in upper or "MSEDGE" in upper and "NOT FOUND" in upper:
        return "未找到 Microsoft Edge 浏览器，请确认系统已安装 Edge。"
    if "ERR_PROXY_CONNECTION_FAILED" in upper or "ERR_TUNNEL_CONNECTION_FAILED" in upper:
        proxy_tip = f"（当前系统代理：{proxy}）" if proxy else ""
        return (
            f"代理连接失败，网页无法加载{proxy_tip}。"
            "请检查本机代理软件是否已启动或配置是否正确。"
        )
    if "ERR_NAME_NOT_RESOLVED" in upper:
        return "域名解析失败（ERR_NAME_NOT_RESOLVED），请检查网络连接或 DNS 设置。"
    if "ERR_NETWORK_CHANGED" in upper:
        proxy_tip = f"（当前系统代理：{proxy}）" if proxy else ""
        return (
            f"网络连接发生变更导致加载中断（ERR_NETWORK_CHANGED）{proxy_tip}。"
            "常见于代理切换节点、TUN/VPN 变动或网络重连；请确认网络稳定后重试。"
        )
    if "ERR_CONNECTION_TIMED_OUT" in upper or "ERR_TIMED_OUT" in upper:
        proxy_tip = f" 若使用了系统代理（{proxy}），请一并检查代理状态。" if proxy else ""
        return f"连接学习通超时，网页加载不出来。请检查网络后点击“重新加载”。{proxy_tip}"
    if "ERR_CONNECTION_REFUSED" in upper or "ERR_CONNECTION_RESET" in upper:
        proxy_tip = f"（当前系统代理：{proxy}）" if proxy else ""
        return f"连接被拒绝或中断{proxy_tip}，请检查网络或代理后重试。"
    if "ERR_SSL" in upper or "ERR_CERT" in upper:
        return "TLS/证书校验失败，请检查系统时间是否正确或网络/代理是否拦截了 HTTPS。"
    if "TIMEOUT" in upper:
        proxy_tip = f"（当前检测到系统代理：{proxy}）" if proxy else ""
        return f"网页加载超时{proxy_tip}。可点击“重新加载”再试，或先检查网络是否能打开学习通。"
    if "ERR_INTERNET_DISCONNECTED" in upper:
        return "当前电脑似乎已断开网络，请联网后再打开学习通。"
    if "TARGET CLOSED" in upper or "BROWSER HAS BEEN CLOSED" in upper:
        return "浏览器窗口已关闭，请点击左侧“打开学习通并登录”重新打开。"
    if net_errors:
        return f"{raw}（最近网络事件：{net_errors[-1]}）"
    return raw


def sanitize_edge_profile(profile_dir: Path) -> None:
    """Clear crashed-session markers so Edge will not restore stale/blank tabs."""
    default_dir = profile_dir / "Default"
    pref_file = default_dir / "Preferences"
    if not pref_file.exists():
        return
    try:
        data = json.loads(pref_file.read_text(encoding="utf-8"))
    except Exception:
        return

    profile_cfg = data.get("profile")
    if not isinstance(profile_cfg, dict):
        profile_cfg = {}
        data["profile"] = profile_cfg

    exit_type = profile_cfg.get("exit_type")
    was_unclean = (
        exit_type not in (None, "Normal")
        or profile_cfg.get("exited_cleanly") is False
    )
    if was_unclean:
        profile_cfg["exit_type"] = "Normal"
        profile_cfg["exited_cleanly"] = True
        try:
            pref_file.write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8"
            )
        except Exception:
            pass
        for folder_name in ("Sessions", "Sessions_Encrypted"):
            sessions_dir = default_dir / folder_name
            if sessions_dir.is_dir():
                for pattern in ("Session_*", "Tabs_*"):
                    for f in sessions_dir.glob(pattern):
                        try:
                            f.unlink()
                        except Exception:
                            pass


def clear_edge_cache(profile_dir: Path) -> int:
    """Remove Edge HTTP/code/GPU caches while keeping Cookies and login state."""
    default_dir = profile_dir / "Default"
    removed = 0
    for rel in (
        "Cache",
        "Code Cache",
        "GPUCache",
        "Service Worker/CacheStorage",
        "Service Worker/ScriptCache",
    ):
        target = default_dir / rel
        if target.exists():
            try:
                shutil.rmtree(target)
                removed += 1
            except Exception:
                pass
    return removed


def _page_priority(page: Page) -> int:
    kind = classify_page(page.url)
    return {
        "work_list": 100,
        "attempt": 90,
        "course": 80,
        "personal_space": 70,
        "work_detail": 60,
        "other": 40,
        "login": 35,
        "new_ui": 30,
        "error": 15,
        "empty": 0,
    }.get(kind, 10)


def pick_primary_page(
    context, *, diag: Optional[BrowserDiagnostics] = None, close_blanks: bool = True
) -> Page:
    """Return the most relevant live page and close extra stuck about:blank tabs."""
    if diag is None:
        diag = get_diagnostics(context)
    live = [pg for pg in list(context.pages) if not pg.is_closed()]
    if not live:
        page = context.new_page()
        if diag is not None:
            diag.attach_page(page)
    else:
        for pg in live:
            if diag is not None:
                diag.attach_page(pg)
        # Prefer highest semantic priority; break ties by most recently opened tab.
        page = max(enumerate(live), key=lambda pair: (_page_priority(pair[1]), pair[0]))[1]
        if close_blanks:
            close_stray_blank_pages(context, page, diag=diag, min_age_seconds=0.0)
    try:
        page.bring_to_front()
    except Exception:
        pass
    return page


def launch_edge_context(
    pw,
    profile_dir: Path,
    *,
    headless: bool = False,
    extra_args: Optional[list[str]] = None,
):
    """Launch a persistent Edge context with same-tab patches and diagnostics."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    sanitize_edge_profile(profile_dir)
    args = [
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-session-crashed-bubble",
        "--hide-crash-restore-bubble",
    ]
    if extra_args:
        for arg in extra_args:
            if arg not in args:
                args.append(arg)

    kwargs: dict = {
        "user_data_dir": str(profile_dir),
        "channel": "msedge",
        "headless": headless,
        "args": args,
    }
    if "--start-maximized" in args and not headless:
        kwargs["no_viewport"] = True
    else:
        kwargs["viewport"] = {"width": 1600, "height": 1000}

    try:
        context = pw.chromium.launch_persistent_context(**kwargs)
    except Exception as exc:
        raise WorkflowError(diagnose_browser_error(exc)) from exc

    diag = BrowserDiagnostics()
    try:
        _CONTEXT_DIAGNOSTICS[context] = diag
    except TypeError:
        pass

    def _on_new_page(new_pg: Page) -> None:
        diag.attach_page(new_pg)

    try:
        context.on("page", _on_new_page)
    except Exception:
        pass

    context.add_init_script(SAME_TAB_INIT_SCRIPT)
    page = pick_primary_page(context, diag=diag)
    return context, page


def close_stray_blank_pages(
    context,
    keep: Page,
    *,
    diag: Optional[BrowserDiagnostics] = None,
    min_age_seconds: float = 2.5,
) -> int:
    """Close stuck about:blank popup tabs other than `keep` after a grace period."""
    if diag is None:
        diag = get_diagnostics(context)
    closed = 0
    for pg in list(context.pages):
        if pg is keep or pg.is_closed():
            continue
        url = (pg.url or "").strip()
        if url in ("", "about:blank"):
            age = diag.page_age(pg) if diag is not None else 999.0
            if age >= min_age_seconds:
                try:
                    pg.close()
                    closed += 1
                except Exception:
                    pass
    return closed


def navigate_and_focus(
    page: Page, url: str, *, timeout: int = 45000, retries: int = 1
) -> Page:
    """Navigate in the same tab with retry and clear network diagnostics."""
    diag = get_diagnostics(getattr(page, "context", None))
    last_exc: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            page.wait_for_timeout(600)
            try:
                page.wait_for_function(
                    "() => document.readyState !== 'loading'", timeout=5000
                )
            except Exception:
                pass
            last_exc = None
            break
        except Exception as exc:
            last_exc = exc
            msg = str(exc).upper()
            current_url = (page.url or "").strip()
            # Chaoxing SSO / http->https redirects can abort the original goto even
            # though the browser successfully landed on the destination page.
            if (
                "ERR_ABORTED" in msg
                and is_http_url(current_url)
                and not is_error_page(current_url)
            ):
                page.wait_for_timeout(600)
                last_exc = None
                break
            transient = any(
                k in msg
                for k in (
                    "ERR_ABORTED",
                    "ERR_NETWORK_CHANGED",
                    "ERR_CONNECTION_RESET",
                    "TIMEOUT",
                )
            )
            if attempt < retries and transient:
                page.wait_for_timeout(800)
                continue
            break

    if last_exc is not None:
        errors = diag.recent() if diag is not None else []
        raise WorkflowError(diagnose_browser_error(last_exc, page.url or "", errors)) from last_exc

    try:
        page.bring_to_front()
    except Exception:
        pass

    current_url = (page.url or "").strip()
    if is_error_page(current_url):
        errors = diag.recent() if diag is not None else []
        raise WorkflowError(
            diagnose_browser_error("网页返回错误页", current_url, errors)
        )
    if url != "about:blank" and current_url in ("", "about:blank"):
        errors = diag.recent() if diag is not None else []
        tip = f"（最近事件：{errors[-1]}）" if errors else ""
        raise WorkflowError(f"页面未能跳转，仍停留在 about:blank（目标：{url}）。{tip}")
    return page


def ensure_old_ui_and_logged_in(page: Page) -> None:
    """Raise a clear error if redirected to login or '体验新版' UI."""
    url = page.url or ""
    if is_error_page(url):
        diag = get_diagnostics(getattr(page, "context", None))
        errors = diag.recent() if diag is not None else []
        raise WorkflowError(diagnose_browser_error("当前停留在错误页", url, errors))
    if is_login_page(url):
        raise WorkflowError("当前停留在登录页，请先在浏览器中手动完成登录。")
    if is_new_ui_page(url):
        raise WorkflowError(
            "检测到“体验新版”页面（mooc2）。请先在学习通右上角切回旧版，本工具选择器仅适配旧版界面。"
        )


def read_courses(page: Page, *, wait_seconds: float = 0.0) -> list[CourseItem]:
    """Scan all frames (main + iframes) on personal space for course links."""
    ensure_old_ui_and_logged_in(page)
    deadline = time.time() + max(0.0, wait_seconds)
    while True:
        found: list[CourseItem] = []
        seen_hrefs: set[str] = set()
        for frame in list(page.frames):
            try:
                rows = frame.evaluate(COURSES_JS)
            except Exception:
                continue
            for row in rows:
                href = (row.get("href") or "").strip()
                title = normalize_space(row.get("title") or "")
                if href and title and href not in seen_hrefs:
                    seen_hrefs.add(href)
                    found.append(CourseItem(title=title, href=href))
        if found or time.time() >= deadline:
            return found
        page.wait_for_timeout(400)


def enter_course_same_tab(
    page: Page, course_href: str, log: LogFn = default_log
) -> Page:
    """Navigate to a course URL in the same tab (no target=_blank new tab)."""
    if not is_http_url(course_href):
        raise WorkflowError(f"无效的课程链接：{course_href}")
    log("正在同一标签页进入课程……")
    navigate_and_focus(page, course_href, timeout=45000)
    ensure_old_ui_and_logged_in(page)
    return page


def _find_work_entry(page: Page):
    """Locate the course '作业' entry across main page and all iframes."""
    for frame in list(page.frames):
        try:
            loc = frame.locator('a[title="作业"]').first
            if loc.count() > 0:
                return frame, loc
        except Exception:
            continue
    for frame in list(page.frames):
        try:
            loc = frame.locator('a[data*="getAllWork" i], a[href*="getAllWork" i]').first
            if loc.count() > 0:
                return frame, loc
        except Exception:
            continue
    for frame in list(page.frames):
        try:
            loc = frame.locator("a", has_text=re.compile(r"^\s*作业\s*$")).first
            if loc.count() > 0:
                return frame, loc
        except Exception:
            continue
    return None, None


def enter_work_list_from_course(
    page: Page, log: LogFn = default_log, *, wait_seconds: float = 12.0
) -> Page:
    """From a course page, enter '作业' (getAllWork) in the same tab."""
    ensure_old_ui_and_logged_in(page)
    if is_work_list_page(page.url):
        return page

    deadline = time.time() + max(0.0, wait_seconds)
    work_frame = None
    work_loc = None
    while True:
        work_frame, work_loc = _find_work_entry(page)
        if work_loc is not None or time.time() >= deadline:
            break
        page.wait_for_timeout(400)

    if work_loc is None or work_frame is None:
        raise WorkflowError(
            "当前课程页没有找到“作业”入口（a[title=\"作业\"]）。请确认页面已加载完成且处于旧版课程页。"
        )

    data_path = work_loc.get_attribute("data") or ""
    href_attr = work_loc.get_attribute("href") or ""
    base_url = work_frame.url if is_http_url(work_frame.url) else page.url
    log("正在同一标签页进入“我的作业”列表……")
    if is_http_url(href_attr):
        navigate_and_focus(page, href_attr, timeout=45000)
    elif data_path and "getallwork" in data_path.lower():
        target = urljoin(base_url, data_path)
        navigate_and_focus(page, target, timeout=45000)
    elif href_attr and "getallwork" in href_attr.lower():
        target = urljoin(base_url, href_attr)
        navigate_and_focus(page, target, timeout=45000)
    else:
        work_loc.click()
        click_deadline = time.time() + 20
        while time.time() < click_deadline:
            if is_work_list_page(page.url):
                break
            if is_new_ui_page(page.url) or is_error_page(page.url):
                break
            page.wait_for_timeout(250)

    ensure_old_ui_and_logged_in(page)
    if not is_work_list_page(page.url):
        raise WorkflowError(f"未能进入作业列表（getAllWork）。当前页面：{page.url}")
    page.wait_for_timeout(500)
    return page


def read_work_list(page: Page, *, wait_seconds: float = 0.0) -> list[WorkItem]:
    """Read the course work list from the current getAllWork page."""
    ensure_old_ui_and_logged_in(page)
    if not is_work_list_page(page.url):
        raise WorkflowError("当前页面不是旧版作业列表（getAllWork）。")
    deadline = time.time() + max(0.0, wait_seconds)
    while True:
        # v2.3: 优先按“页面上真实可见的作答按钮”识别作业卡片，兼容新旧列表模板；
        # 页面没有任何可见作答/查看按钮时，再回退到旧的 li.lookLi / a.inspectTask 解析。
        rows = []
        try:
            rows = page.evaluate(VISIBLE_LIST_JS) or []
        except Exception:
            rows = []
        if not rows:
            rows = page.locator("li.lookLi").evaluate_all(LIST_JS)
        if rows or time.time() >= deadline:
            return [WorkItem(**row) for row in rows]
        try:
            body_text = page.locator("body").inner_text(timeout=1500)
            if any(k in body_text for k in ("暂无作业", "没有作业", "暂无数据")):
                return []
        except Exception:
            pass
        page.wait_for_timeout(350)


def snapshot_page(
    page: Page, context=None, diag: Optional[BrowserDiagnostics] = None
) -> PageSnapshot:
    """Fast non-destructive snapshot of the active browser page for GUI sync."""
    url = (page.url or "").strip()
    kind = classify_page(url)
    title = ""
    if kind not in ("empty", "error"):
        try:
            title = normalize_space(page.title())
        except Exception:
            title = ""
    if diag is None and context is not None:
        diag = get_diagnostics(context)
    blanks = 0
    if context is not None:
        for pg in list(context.pages):
            if pg is not page and not pg.is_closed():
                if (pg.url or "").strip() in ("", "about:blank"):
                    blanks += 1
    return PageSnapshot(
        kind=kind,
        url=url,
        title=title,
        course_name=extract_course_name(title),
        blank_tab_count=blanks,
        recent_errors=diag.recent(3) if diag is not None else [],
    )


_CN_DIGITS = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}


def chinese_to_int(text: str) -> Optional[int]:
    """Convert Arabic or simple Chinese numerals (e.g. '二', '十二', '20') to int."""
    s = text.strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    total = 0
    current = 0
    has_any = False
    for ch in s:
        if ch in _CN_DIGITS:
            current = _CN_DIGITS[ch]
            has_any = True
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            if current == 0:
                current = 1
            total += current * unit
            current = 0
            has_any = True
        else:
            return None
    return total + current if has_any else None


def extract_chapter_number(title: str) -> Optional[int]:
    """Extract primary chapter/unit number from a work title when present."""
    norm = normalize_space(title)
    m = re.search(r"第\s*([0-9零〇一二两三四五六七八九十百]+)\s*[章单元讲课节]", norm)
    if m:
        return chinese_to_int(m.group(1))
    m = re.match(r"^(?:chapter|ch)?\s*(\d{1,3})(?:\s|[.、\-_：:]|$)", norm, re.I)
    if m:
        return int(m.group(1))
    return None


def normalize_for_match(text: str) -> str:
    """Normalize whitespace, case, and '第X章' Chinese numerals for fuzzy matching."""
    s = normalize_space(text).lower()

    def _repl(m: re.Match[str]) -> str:
        num = chinese_to_int(m.group(1))
        if num is None:
            return m.group(0)
        return f"第{num}{m.group(2)}"

    return re.sub(
        r"第\s*([0-9零〇一二两三四五六七八九十百]+)\s*([章单元讲课节])", _repl, s
    )


def split_task_queries(raw_text: str) -> list[str]:
    """Split free-form user input into deduplicated task query tokens."""
    out: list[str] = []
    seen: set[str] = set()
    for line in (raw_text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        s = re.sub(r"^[-*•]\s*", "", s)
        # Only strip numbered list prefixes like "1. 第一章", not bare "2-4" or "2".
        s = re.sub(r"^\d+\s*[.、)）]\s+(?=\S)", "", s)
        for part in re.split(r"[,，;；、]", s):
            token = part.strip().strip('"\'“”')
            if token and token not in seen:
                seen.add(token)
                out.append(token)
    return out


def match_task_queries(queries: list[str], items: list[WorkItem]) -> MatchResult:
    """Match free-form queries (titles, keywords, numerals, ranges, shortcuts) to items."""
    matched_order: list[str] = []
    matched_set: set[str] = set()
    unmatched: list[str] = []
    details: list[tuple[str, list[str]]] = []

    item_chapters = [(it, extract_chapter_number(it.title)) for it in items]
    item_norms = [(it, normalize_for_match(it.title)) for it in items]

    def _add(query: str, hits: list[WorkItem]) -> None:
        titles = [h.title for h in hits]
        details.append((query, titles))
        for t in titles:
            if t not in matched_set:
                matched_set.add(t)
                matched_order.append(t)

    num_pat = r"([0-9零〇一二两三四五六七八九十百]+)"
    range_re = re.compile(
        rf"^(?:第\s*)?{num_pat}\s*(?:[章单元讲课节])?\s*(?:[-~～—–]|到|至)\s*(?:第\s*)?{num_pat}\s*(?:[章单元讲课节])?$"
    )
    single_ch_re = re.compile(rf"^(?:第\s*)?{num_pat}\s*(?:[章单元讲课节])?$")

    for raw_q in queries:
        q = normalize_space(raw_q)
        if not q:
            continue
        q_low = q.lower()

        # 1. Quick directives
        if q_low in ("待做", "全部待做", "所有待做", "未做", "全部未做"):
            hits = [it for it in items if it.status == "待做"]
            if hits:
                _add(q, hits)
            else:
                unmatched.append(q)
            continue
        if q_low in ("未满分", "非满分", "重做", "未到100", "未达100", "全部未满分"):
            hits = [
                it
                for it in items
                if it.status == "待做" or (it.status == "已完成" and it.score != "100")
            ]
            if hits:
                _add(q, hits)
            else:
                unmatched.append(q)
            continue
        if q_low in ("全部", "全选", "所有", "all"):
            if items:
                _add(q, list(items))
            else:
                unmatched.append(q)
            continue

        # 2. Exact title match (normalized)
        q_norm = normalize_for_match(q)
        exact = [it for it, norm in item_norms if norm == q_norm]
        if exact:
            _add(q, exact)
            continue

        # 3. Chapter range (e.g. "2-4", "第2-4章", "第二章到第四章")
        rm = range_re.match(q)
        if rm:
            start = chinese_to_int(rm.group(1))
            end = chinese_to_int(rm.group(2))
            if start is not None and end is not None:
                lo, hi = (start, end) if start <= end else (end, start)
                hits = [
                    it
                    for it, ch in item_chapters
                    if ch is not None and lo <= ch <= hi
                ]
                if hits:
                    _add(q, hits)
                else:
                    unmatched.append(q)
                continue

        # 4. Single chapter numeral (e.g. "2", "二", "第二章", "第2章")
        sm = single_ch_re.match(q)
        if sm:
            num = chinese_to_int(sm.group(1))
            if num is not None:
                hits = [it for it, ch in item_chapters if ch == num]
                if hits:
                    _add(q, hits)
                    continue

        # 5. Substring match on normalized title (handles "导论", "第二章", etc.)
        sub_hits = [it for it, norm in item_norms if q_norm and q_norm in norm]
        if sub_hits:
            _add(q, sub_hits)
        else:
            unmatched.append(q)

    return MatchResult(matched_titles=matched_order, unmatched=unmatched, details=details)


def find_work_item(page: Page, title: str) -> WorkItem:
    target = normalize_space(title)
    items = read_work_list(page)
    for item in items:
        if normalize_space(item.title) == target:
            return item
    available = [it.title for it in items if it.title][:10]
    hint = f"（当前可用：{', '.join(available)}）" if available else ""
    raise WorkflowError(f"作业列表中没有找到：{title}{hint}")


_ENTRY_DO_TEXT = re.compile(
    r"做作业|开始做|去做作业|去作答|开始作答|立即作答|继续做|继续作答|继续作业|重做|重新做|再次作答|去完成|开始作业|进入作业"
)
_ENTRY_VIEW_TEXT = re.compile(r"查看|详情|解析|答案|打印|下载|举报|删除|讨论|批阅|成绩|已完成")
_ENTRY_DO_SIGNAL = re.compile(
    r"doHomeWork|goHomeWork|homework/do|workBtn|redoTask|doWork\b|startWork|answerWork", re.I
)
_ENTRY_VIEW_SIGNAL = re.compile(r"viewWork|workDetail|viewHomework|checkWork|lookWork", re.I)


def _pick_work_entry(li, item: Optional[WorkItem] = None):
    """Return the clickable answer/redo entry inside one list row, or None.

    Older builds only knew ``a.inspectTask``. Real lists for a freshly
    answered account may render the entry as a plain link/button with
    different class names or wording, so inspect the row's anchors too.
    """
    inspect = li.locator("a.inspectTask").first
    inspect_loc = inspect if inspect.count() else None
    inspect_text = ""
    if inspect_loc is not None:
        try:
            inspect_text = normalize_space(inspect_loc.inner_text())
        except Exception:
            inspect_text = ""
        if inspect_text and _ENTRY_DO_TEXT.search(inspect_text) and not _ENTRY_VIEW_TEXT.search(inspect_text):
            return inspect_loc

    candidates = li.locator("a, button, [role='button']")
    try:
        total = candidates.count()
    except Exception:
        total = 0
    rows = []
    for j in range(total):
        node = candidates.nth(j)
        try:
            text = normalize_space(node.inner_text())
        except Exception:
            text = ""
        try:
            attrs = " ".join(
                filter(
                    None,
                    [
                        node.get_attribute("class") or "",
                        node.get_attribute("href") or "",
                        node.get_attribute("onclick") or "",
                        node.get_attribute("data") or "",
                        node.get_attribute("data-url") or "",
                        node.get_attribute("data-href") or "",
                    ],
                )
            )
        except Exception:
            attrs = ""
        rows.append((node, text, attrs))

    # 1) explicit answer wording
    for node, text, attrs in rows:
        if text and _ENTRY_DO_TEXT.search(text) and not _ENTRY_VIEW_TEXT.search(text):
            return node
    # 2) legacy inspectTask entry (even if its wording is unusual)
    if inspect_loc is not None:
        return inspect_loc
    # 3) icon / wordless entry carrying an answer action in href/onclick/class
    for node, text, attrs in rows:
        if _ENTRY_VIEW_TEXT.search(text) or _ENTRY_VIEW_SIGNAL.search(attrs):
            continue
        if _ENTRY_DO_SIGNAL.search(attrs):
            return node
    return None


def _page_has_questions(page: Page) -> bool:
    try:
        if page.is_closed():
            return False
        return page.locator(".TiMu, .questionLi").count() > 0
    except Exception:
        return False


def _diagnostics_dir() -> Path:
    base = Path(os.environ.get("TEMP") or tempfile.gettempdir()) / "xxt-diagnostics"
    try:
        base.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return base


def _dump_click_diagnostics(page: Page, title: str, extra: dict) -> Optional[str]:
    """把点击失败时的现场写到 data/temp/xxt-diagnostics/latest.*，便于离线适配真实 DOM。"""
    out = _diagnostics_dir()
    try:
        pages_info = []
        for i, p in enumerate(page.context.pages):
            try:
                if p.is_closed():
                    continue
                pages_info.append({"i": i, "url": p.url, "title": p.title()})
            except Exception:
                continue
        data: dict = {"title": title, "time": time.strftime("%Y-%m-%d %H:%M:%S"), "pages": pages_info}
        data.update(extra)
        target = page
        for p in page.context.pages:
            try:
                if not p.is_closed() and p is not page:
                    target_for_entries = p
            except Exception:
                pass
        for p in [page] + [x for x in page.context.pages if x is not page]:
            try:
                if p.is_closed():
                    continue
                entries = p.evaluate(
                    """() => (window.__xxtWorkEntries || []).map((e, i) => {
                        const el = e.clickable || {};
                        const par = el.parentElement;
                        const r = el.getBoundingClientRect ? el.getBoundingClientRect() : {};
                        return {
                          i, title: e.title || '', label: e.label || '',
                          tag: el.tagName || '', cls: String(el.className || ''), id: el.id || '',
                          rect: {x: r.x, y: r.y, w: r.width, h: r.height},
                          text: (el.innerText || '').slice(0, 300),
                          outer: (el.outerHTML || '').slice(0, 3000),
                          parentOuter: par ? String(par.outerHTML || '').slice(0, 5000) : ''
                        };
                    })"""
                )
                data[f"entries_page_{p.url[:60]}"] = entries
                try:
                    data[f"visible_text_page_{p.url[:60]}"] = p.locator("body").inner_text()[:4000]
                except Exception:
                    pass
            except Exception as exc:
                data.setdefault("entry_errors", []).append(str(exc))
        (out / "latest.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            (out / "latest.html").write_text(page.content(), encoding="utf-8")
        except Exception:
            pass
        try:
            page.screenshot(path=str(out / "latest.png"), full_page=True)
        except Exception:
            pass
        return str(out / "latest.json")
    except Exception as exc:
        return f"(写入诊断失败: {exc})"


_TRANSIENT_ERROR_PAGE_CODES = (
    "ERR_NETWORK_CHANGED",
    "ERR_CONNECTION_RESET",
    "ERR_CONNECTION_TIMED_OUT",
    "ERR_TIMED_OUT",
    "ERR_ABORTED",
)


def _read_error_page_text(page: Page) -> str:
    try:
        text = page.locator("body").inner_text(timeout=1500) or ""
    except Exception:
        text = ""
    if not text.strip():
        try:
            page.wait_for_timeout(300)
            text = page.locator("body").inner_text(timeout=1500) or ""
        except Exception:
            text = ""
    return text


def _wait_for_attempt_after_click(
    page: Page,
    title: str,
    log: LogFn = default_log,
    seconds: int = 30,
    dialogs: Optional[list[str]] = None,
    max_error_reloads: int = 2,
) -> Page:
    """点击“做作业/重做”后等待真正进入作答页；兼容同页跳转、新标签页、不同 URL 模板与瞬时网络错误页重试。"""
    context = page.context
    accepted_redo = False
    error_reloads = 0
    error_page_info: Optional[tuple[str, str]] = None
    deadline = time.time() + seconds
    attempt_page = None
    while time.time() < deadline:
        candidates = [page]
        try:
            candidates += [p for p in context.pages if p is not page]
        except Exception:
            pass
        error_candidate = None
        for p in reversed(candidates):
            try:
                if p.is_closed():
                    continue
            except Exception:
                continue
            try:
                if is_attempt_page(p.url) or _page_has_questions(p):
                    attempt_page = p
                    break
                if error_candidate is None and is_error_page(p.url):
                    error_candidate = p
            except Exception:
                continue
        if attempt_page is not None:
            break

        if error_candidate is not None:
            err_url = error_candidate.url or ""
            err_body = _read_error_page_text(error_candidate)
            err_upper = err_body.upper()
            match_code = re.search(r"ERR_[A-Z0-9_]+", err_upper)
            err_code = match_code.group(0) if match_code else "chrome-error"
            error_page_info = (err_url, err_body)
            is_transient = any(code in err_upper for code in _TRANSIENT_ERROR_PAGE_CODES)
            if is_transient and error_reloads < max_error_reloads:
                error_reloads += 1
                log(
                    f"[网络恢复] 进入作答页时遇到错误页（{err_code}），"
                    f"正在自动刷新重试（{error_reloads}/{max_error_reloads}）……"
                )
                try:
                    error_candidate.wait_for_timeout(800 * error_reloads)
                except Exception:
                    pass
                try:
                    error_candidate.reload(wait_until="domcontentloaded", timeout=15000)
                except Exception:
                    pass
                error_page_info = None
                deadline = max(deadline, time.time() + 10)
                continue
            break

        if not page.is_closed():
            try:
                redo_modal = page.locator("#reWork")
                if redo_modal.count() and redo_modal.is_visible():
                    modal_text = normalize_space(redo_modal.inner_text())
                    log(f"[重做确认] {modal_text[:200]}")
                    page.locator("#reWorkBtn").click()
                    accepted_redo = True
                    page.wait_for_timeout(500)
                    continue
                tip = page.locator("#tipUnfinish")
                if tip.count() and tip.is_visible():
                    tip_text = normalize_space(tip.inner_text())
                    raise WorkflowError(f"平台暂不允许作答：{tip_text[:200]}")
            except WorkflowError:
                raise
            except Exception:
                pass
        page.wait_for_timeout(250)

    if attempt_page is None:
        urls = []
        try:
            urls = [f"{p.url[:160]}(题目数 {p.locator('.TiMu, .questionLi').count()})" for p in context.pages if not p.is_closed()]
        except Exception:
            pass
        body_text = (page.locator("body").inner_text() or "")[:4000] if not page.is_closed() else ""
        diag_path = _dump_click_diagnostics(
            page,
            title,
            {
                "dialogs": list(dialogs or []),
                "current_url": page.url,
                "body_text": body_text,
                "error_reloads": error_reloads,
            },
        )
        if error_page_info is not None:
            err_url, err_body = error_page_info
            diag = get_diagnostics(context)
            recent_errors = diag.recent() if diag is not None else []
            reason = diagnose_browser_error(err_body or err_url, err_url, recent_errors)
            retry_note = f"（已自动刷新重试 {error_reloads} 次）" if error_reloads else ""
            raise WorkflowError(
                f"点击“做作业”后浏览器进入错误页{retry_note}：{reason}"
                f" 当前地址：{err_url[:180]}；诊断文件：{diag_path}。"
            )
        raise WorkflowError(
            f"点击“做作业”后没有进入可识别的作答页。当前地址：{page.url[:180]}；"
            f"标签页：{' | '.join(urls) or '无'}。"
            f"弹窗：{' / '.join(dialogs or []) or '无'}。"
            f"诊断文件：{diag_path}。"
            "请确认该作业是否已截止/没有重做次数，或把诊断文件反馈给开发者适配。"
        )
    _wait_until_attempt_loaded(attempt_page, seconds=15)
    log(f"[作答页] {title}：已进入 {attempt_page.url[:180]}")
    if accepted_redo:
        log("已确认重做并进入新一轮作答。")
    return attempt_page


def open_work_from_list(page: Page, title: str, log: LogFn = default_log) -> Page:
    """Click the entry for one work item from the current getAllWork list page.

    Returns the page that actually shows the attempt (may be a newly opened tab).
    """
    item = find_work_item(page, title)
    if not item.can_open:
        raise WorkflowError(f"{title} 当前不可操作（状态：{item.status}，无作答/重做入口）。")
    if item.status == "已完成" and item.redo_times is not None and item.redo_times <= 0:
        raise WorkflowError(f"{title} 剩余重做次数为 0，已停止。")

    target_norm = normalize_space(title)
    clicked_visible = False
    dialogs: list[str] = []

    def on_dialog(dialog) -> None:
        """学习通“做作业/重做”可能弹原生 confirm。Playwright 默认会自动取消，必须改为接受。"""
        try:
            message = dialog.message or ""
            dialogs.append(f"{dialog.type}:{message[:300]}")
            log(f"[网页弹窗/{dialog.type}] {normalize_space(message)[:240]}")
            dialog.accept()
            log("已确认网页弹窗，继续进入作答页。")
        except Exception:
            pass

    def attach_dialog_listener(pg) -> None:
        try:
            pg.on("dialog", on_dialog)
        except Exception:
            pass

    try:
        visible_rows = page.evaluate(VISIBLE_LIST_JS) or []
    except Exception:
        visible_rows = []
    context = page.context
    for pg in list(context.pages):
        attach_dialog_listener(pg)
    try:
        context.on("page", attach_dialog_listener)
    except Exception:
        pass
    try:
        hit = next(
            (
                r
                for r in visible_rows
                if normalize_space(str(r.get("title") or "")) == target_norm and r.get("do_entry")
            ),
            None,
        )
        if hit is not None:
            idx = int(hit["index"])
            # 优先用 Playwright 的真实鼠标点击（会触发 pointer/mouse 监听），失败再退回 DOM click。
            click_error = ""
            try:
                target = page.locator(f'[data-xxt-entry="{idx}"]').first
                target.click(timeout=8000)
                clicked_visible = True
            except Exception as exc:
                click_error = str(exc)
            if not clicked_visible:
                if click_error:
                    log(f"[作答入口] 真实鼠标点击失败，改用 DOM click：{click_error[:160]}")
                clicked_visible = bool(
                    page.evaluate(
                        """(idx) => {
                            const e = (window.__xxtWorkEntries || [])[idx];
                            if (!e || !e.clickable) return false;
                            try { e.clickable.scrollIntoView({block: 'center'}); } catch (_) {}
                            e.clickable.click();
                            return true;
                        }""",
                        idx,
                    )
                )
            if clicked_visible:
                log(f"[作答入口] {title}：{hit.get('entry_hint') or '页面可见按钮'}")
        else:
            _click_legacy_work_entry(page, title, item, log)
        return _wait_for_attempt_after_click(page, title, log, dialogs=dialogs)
    finally:
        try:
            context.remove_listener("page", attach_dialog_listener)
        except Exception:
            pass
        for pg in list(context.pages):
            try:
                pg.remove_listener("dialog", on_dialog)
            except Exception:
                pass


def _click_legacy_work_entry(page: Page, title: str, item: WorkItem, log: LogFn) -> None:
    """Fallback for the legacy li.lookLi / a.inspectTask template."""
    li = page.locator("li.lookLi").nth(item.index)
    link = _pick_work_entry(li, item)
    if link is None:
        raise WorkflowError(
            f"{title} 没有可点击的做作业/重做入口（状态：{item.status}，入口提示：{item.entry_hint or '无'}）。"
        )

    try:
        link.scroll_into_view_if_needed(timeout=3000)
    except Exception:
        pass
    log(f"[作答入口] {title}：{item.entry_hint or 'inspectTask'}")
    link.click()


def _wait_until_attempt_loaded(page: Page, seconds: int = 25) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        # 只要页面真的出现了题目（旧版 .TiMu 或新版 .questionLi）就认为已进入作答页；
        # URL 可能随学习通版本变化，不再写死 doHomeWorkNew。
        if _page_has_questions(page):
            return
        page.wait_for_timeout(250)
    raise WorkflowError(f"没有进入到作答页：当前 {page.url[:200]} 未发现 .TiMu/.questionLi 题目。")


def question_types(page: Page) -> tuple[int, dict[str, int]]:
    rows = page.locator(".TiMu").evaluate_all(
        """els => els.map(el => {
            const t = el.querySelector('input[name^="answertype"]');
            return t ? t.value : 'missing';
        })"""
    )
    counts: dict[str, int] = {}
    for typ in rows:
        counts[typ] = counts.get(typ, 0) + 1
    return len(rows), counts


def has_feedback(page: Page) -> bool:
    """Whether the current page is showing the platform standard answers."""
    text = page.locator("body").inner_text()
    return bool(re.search(r"正确答案\s*[：:]\s*(?:[A-Ha-h]|[√✓×✗对错])", text))


def fill_baseline(page: Page, log: LogFn = default_log) -> None:
    """Fill every question with fixed baseline choices to trigger answer feedback."""
    count, counts = question_types(page)
    if count == 0:
        raise WorkflowError("当前页面没有找到题目。")
    log(f"检测到 {count} 道题，题型分布：{counts}")
    for i in range(count):
        q = page.locator(".TiMu").nth(i)
        typ_loc = q.locator('input[name^="answertype"]').first
        typ = typ_loc.input_value() if typ_loc.count() else "missing"
        if typ in {"0", "3"}:
            q.locator('input[type="radio"]').first.check(timeout=5000)
        elif typ == "1":
            boxes = q.locator('input[type="checkbox"]')
            for j in range(boxes.count()):
                boxes.nth(j).check(timeout=5000)
        else:
            raise WorkflowError(f"第 {i + 1} 题是暂不支持的题型：{typ}")
        if (i + 1) % 25 == 0:
            log(f"已填 {i + 1}/{count} 题")
    page.wait_for_timeout(400)


def _first_visible_action(page: Page, text: str):
    loc = page.get_by_text(text, exact=True)
    for i in range(loc.count()):
        node = loc.nth(i)
        if node.is_visible():
            return node
    return None


def submit_and_wait(page: Page, log: LogFn = default_log) -> str:
    """Click 提交作业, confirm dialogs, and return 'failed' or 'list'."""
    submit = _first_visible_action(page, "提交作业")
    if submit is None:
        raise WorkflowError("没有找到“提交作业”按钮。")
    submit.click()
    page.wait_for_timeout(700)

    deadline = time.time() + 30
    while time.time() < deadline:
        text = page.locator("body").inner_text()
        if "很遗憾，未达到及格线" in text:
            return "failed"
        if is_work_list_page(page.url):
            return "list"
        if "提交失败" in text or "作答异常" in text:
            raise WorkflowError("平台返回提交失败/作答异常。")

        confirm = _first_visible_action(page, "确认提交？")
        if confirm is not None:
            ok = _first_visible_action(page, "确定")
            if ok is None:
                raise WorkflowError("提交确认框里没有“确定”。")
            ok.click()
            log("已确认提交。")
            page.wait_for_timeout(700)
            continue

        incomplete = page.get_by_text("确认提交吗？", exact=False)
        any_incomplete = any(
            incomplete.nth(i).is_visible() for i in range(incomplete.count())
        )
        if any_incomplete:
            ok = _first_visible_action(page, "确定")
            if ok is not None:
                log("页面提示有未作答题目，按当前答案继续提交。")
                ok.click()
                page.wait_for_timeout(700)
                continue

        page.wait_for_timeout(300)

    raise WorkflowError("提交后 30 秒内没有出现评分结果或返回作业列表。")


def accept_failure_to_review(page: Page, log: LogFn = default_log) -> None:
    """From the failing-score prompt, click 确定 and wait for answer feedback."""
    btn = page.locator("#submitBackOk")
    if btn.count() and btn.is_visible():
        btn.click()
    else:
        ok = _first_visible_action(page, "确定")
        if ok is None:
            raise WorkflowError("未及格提示框里没有“确定”。")
        ok.click()
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            if has_feedback(page):
                break
        except Exception:
            pass
        page.wait_for_timeout(300)
    page.wait_for_timeout(400)
    if not has_feedback(page):
        raise WorkflowError("未能进入标准答案回显页（未得到正确答案）。")
    log("已进入标准答案回显页。")


def _extract_line_value(text: str, label: str) -> Optional[str]:
    m = re.search(label + r"\s*[：:]\s*([^\n]+)", text)
    return m.group(1).strip() if m else None


def normalize_answer_text(value: Optional[str], typ: str) -> str:
    if value is None:
        return ""
    if typ == "3":
        if any(x in value for x in ("√", "✓", "对", "正确")):
            return "√"
        if any(x in value for x in ("×", "✗", "错", "错误")):
            return "×"
        return value.strip()
    return "".join(re.findall(r"[A-Ha-h]", value)).upper()


def parse_review_text(text: str, typ: str) -> tuple[str, str]:
    """Parse (correct, mine) normalized strings from one .TiMu block text."""
    correct_raw = _extract_line_value(text, "正确答案")
    mine_raw = _extract_line_value(text, "我的答案")
    if correct_raw:
        correct_raw = re.split(r"\s*(?:我的答案|得分)\s*[：:]", correct_raw)[0]
    if mine_raw:
        mine_raw = re.split(r"\s*(?:得分|正确答案)\s*[：:]", mine_raw)[0]
    return normalize_answer_text(correct_raw, typ), normalize_answer_text(mine_raw, typ)


def read_review(page: Page) -> list[ReviewItem]:
    """Read standard answers + my previous answers from a feedback page."""
    qs = page.locator(".TiMu")
    count = qs.count()
    if count == 0:
        raise WorkflowError("答案回显页没有 .TiMu 题目。")
    items: list[ReviewItem] = []
    for i in range(count):
        q = qs.nth(i)
        typ_loc = q.locator('input[name^="answertype"]').first
        typ = typ_loc.input_value() if typ_loc.count() else "missing"
        correct, mine = parse_review_text(q.inner_text(), typ)
        items.append(ReviewItem(i, typ, correct, mine))
    if not any(x.correct for x in items):
        raise WorkflowError("未得到正确答案。")
    return items


def first_pass_accuracy(items: list[ReviewItem]) -> dict:
    total = len(items)
    exact = sum(1 for x in items if x.correct and x.mine == x.correct)
    nonempty = sum(1 for x in items if x.mine)
    return {
        "total": total,
        "fully_correct": exact,
        "answered": nonempty,
        "accuracy_by_question": round(exact / total, 4) if total else 0,
    }


def apply_review(page: Page, items: list[ReviewItem]) -> None:
    qs = page.locator(".TiMu")
    for item in items:
        q = qs.nth(item.index)
        if item.qtype == "0":
            value = item.correct[:1]
            if not value:
                raise WorkflowError(f"第 {item.index + 1} 题没有标准答案。")
            q.locator(f'input[type="radio"][value="{value}"]').check(timeout=5000)
        elif item.qtype == "3":
            value = "true" if item.correct == "√" else "false"
            q.locator(f'input[type="radio"][value="{value}"]').check(timeout=5000)
        elif item.qtype == "1":
            boxes = q.locator('input[type="checkbox"]')
            wanted = set(item.correct)
            if not wanted:
                raise WorkflowError(f"第 {item.index + 1} 题没有标准答案。")
            for j in range(boxes.count()):
                box = boxes.nth(j)
                letter = box.get_attribute("value") or ""
                if letter in wanted:
                    box.check(timeout=5000)
                else:
                    box.uncheck(timeout=5000)
        else:
            raise WorkflowError(f"第 {item.index + 1} 题题型不受支持：{item.qtype}")
    page.wait_for_timeout(300)


def write_attempt_report(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_answers_from_view_and_reenter(
    page: Page,
    task_title: str,
    list_url: Optional[str],
    log: LogFn,
) -> tuple[list[ReviewItem], dict]:
    """Handle the rare branch where baseline passed (<100) and returned to list."""
    item = find_work_item(page, task_title)
    li = page.locator("li.lookLi").nth(item.index)
    view = li.locator("a", has_text="查看").first
    if view.count() == 0:
        raise WorkflowError("首轮已及格但非满分，且列表中没有找到“查看”入口。")

    log("首轮已及格但非满分，进入“查看”页读取标准答案。")
    view.click()
    deadline = time.time() + 20
    while time.time() < deadline:
        if has_feedback(page):
            break
        page.wait_for_timeout(300)
    if not has_feedback(page):
        raise WorkflowError("“查看”页没有出现正确答案回显。")

    review_items = read_review(page)
    first_pass = first_pass_accuracy(review_items)
    log(f"首轮命中：{first_pass}")

    if is_http_url(list_url):
        navigate_and_focus(page, list_url, timeout=45000)
    else:
        page.go_back(wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(800)

    if not is_work_list_page(page.url):
        raise WorkflowError("读取查看页答案后未能返回作业列表。")

    open_work_from_list(page, task_title, log)
    return review_items, first_pass


def _score_is_perfect(score: Optional[str]) -> bool:
    if score is None:
        return False
    m = re.search(r"\d+(?:\.\d+)?", str(score))
    if not m:
        return False
    try:
        return abs(float(m.group(0)) - 100.0) < 0.01
    except Exception:
        return False


def _click_card_action(page: Page, title: str, predicate, log: LogFn = default_log) -> bool:
    """在当前作业列表里按卡片标题和动作类型精确点击一个按钮（用于查看答案 / 重做）。"""
    try:
        page.evaluate(VISIBLE_LIST_JS)
        actions = page.evaluate("() => window.__xxtWorkActions || []") or []
    except Exception:
        actions = []
    target = normalize_space(title)
    hit = next(
        (
            a for a in actions
            if normalize_space(str(a.get("title") or "")) == target and predicate(str(a.get("actionText") or ""))
        ),
        None,
    )
    if hit is None:
        return False
    idx = int(hit["i"])
    try:
        loc = page.locator(f'[data-xxt-action="{idx}"]').first
        loc.click(timeout=8000)
        return True
    except Exception:
        return bool(
            page.evaluate(
                """(i) => {
                    const el = document.querySelector('[data-xxt-action="' + i + '"]');
                    if (!el) return false;
                    try { el.scrollIntoView({block: 'center'}); } catch (_) {}
                    el.click();
                    return true;
                }""",
                idx,
            )
        )


def _read_review_and_reenter_visible(
    page: Page, task_title: str, list_url: str, log: LogFn = default_log
) -> tuple[list[ReviewItem], Page]:
    """已完成但未满100时：点“查看”读取平台标准答案，再返回列表点“重做”进入新一轮。"""
    log(f"[纠错] {task_title} 未满100分，打开“查看”页读取平台标准答案…")
    clicked = _click_card_action(page, task_title, lambda t: t.startswith("查看"), log)
    if not clicked:
        raise WorkflowError("列表中找不到该作业可见的“查看”入口。")

    feedback_page = None
    deadline = time.time() + 20
    while time.time() < deadline:
        candidates = [page]
        try:
            candidates += [p for p in page.context.pages if p is not page and not p.is_closed()]
        except Exception:
            pass
        for p in candidates:
            try:
                if p.is_closed():
                    continue
                if has_feedback(p):
                    feedback_page = p
                    break
            except Exception:
                continue
        if feedback_page is not None:
            break
        page.wait_for_timeout(300)
    if feedback_page is None:
        raise WorkflowError("“查看”页没有出现“正确答案/我的答案”回显，无法读取平台标准答案。")

    review_items = read_review(feedback_page)
    log(f"[纠错] 已从平台查看页读取 {len(review_items)} 题标准答案。")

    navigate_and_focus(feedback_page, list_url, timeout=45000)
    if is_login_page(feedback_page.url) or not is_work_list_page(feedback_page.url):
        raise WorkflowError(f"读取查看页答案后未能返回作业列表，当前地址：{feedback_page.url[:160]}")
    attempt_page = open_work_from_list(feedback_page, task_title, log)
    _wait_until_attempt_loaded(attempt_page)
    return review_items, attempt_page


def _verify_final_hundred(page: Page, task_title: str, log: LogFn) -> WorkItem:
    final_item = None
    for _ in range(20):
        page.wait_for_timeout(500)
        try:
            final_item = find_work_item(page, task_title)
            if final_item.status == "已完成" and _score_is_perfect(final_item.score):
                break
        except WorkflowError:
            continue
    if final_item is None:
        raise WorkflowError("提交后作业列表中找不到该作业。")
    log(f"最终状态：{final_item.status} {final_item.score}分")
    return final_item


def run_current_attempt(
    page: Page,
    task_title: str,
    out_dir: Path,
    log: LogFn = default_log,
    already_open: bool = True,
    list_url: Optional[str] = None,
) -> dict:
    """Run the full baseline -> feedback -> apply -> verify-100 workflow."""
    started = time.time()
    out_dir.mkdir(parents=True, exist_ok=True)
    saved_list_url = list_url or (page.url if is_work_list_page(page.url) else None)

    if not already_open:
        open_work_from_list(page, task_title, log)

    _wait_until_attempt_loaded(page)
    count, counts = question_types(page)
    log(f"当前作答页：{count} 题，题型分布 {counts}")

    metrics: dict = {"task": task_title, "question_counts": counts, "total": count}
    review_items: list[ReviewItem]
    already_verified_100 = False

    if has_feedback(page):
        log("当前页已有“正确答案”回显，直接读取。")
        review_items = read_review(page)
        metrics["first_pass"] = None
    else:
        fill_baseline(page, log)
        result = submit_and_wait(page, log)
        if result == "failed":
            log("首轮未达到及格线，进入系统重做页读取标准答案。")
            accept_failure_to_review(page, log)
            review_items = read_review(page)
            metrics["first_pass"] = first_pass_accuracy(review_items)
            log(f"首轮命中：{metrics['first_pass']}")
        else:
            current_item = find_work_item(page, task_title)
            if current_item.status == "已完成" and _score_is_perfect(current_item.score):
                log("首轮即已达到 100 分。")
                metrics["first_pass"] = {
                    "total": count,
                    "fully_correct": count,
                    "answered": count,
                    "accuracy_by_question": 1.0,
                }
                already_verified_100 = True
                review_items = []
            else:
                log(f"首轮盲填得分 {current_item.score or '未知'}，未满100分；自动查看平台标准答案并重做。")
                review_list_url = saved_list_url or page.url
                review_items, page = _read_review_and_reenter_visible(
                    page, task_title, review_list_url, log
                )
                metrics["first_pass"] = first_pass_accuracy(review_items)

    if not already_verified_100:
        apply_review(page, review_items)
        log("已按系统标准答案修正全部作答。")
        result2 = submit_and_wait(page, log)
        if result2 == "failed":
            accept_failure_to_review(page, log)
            review_items = read_review(page)
            apply_review(page, review_items)
            result2 = submit_and_wait(page, log)
        if result2 != "list":
            raise WorkflowError("第二次提交后没有回到作业列表。")

    final_item = _verify_final_hundred(page, task_title, log)
    metrics["final_score"] = final_item.score
    metrics["final_status"] = final_item.status
    metrics["success"] = final_item.status == "已完成" and _score_is_perfect(final_item.score)
    metrics["duration_seconds"] = round(time.time() - started, 1)
    write_attempt_report(out_dir / f"{safe_filename(task_title)}-report.json", metrics)
    if not metrics["success"]:
        raise WorkflowError(
            f"{task_title} 未达到 100 分（当前：{final_item.status} {final_item.score}分）。"
        )
    return metrics


def _wait_for_work_item_settled(page: Page, title: str, log: LogFn = default_log) -> WorkItem:
    last: Optional[WorkItem] = None
    last_err: Optional[Exception] = None
    for _ in range(24):
        page.wait_for_timeout(500)
        try:
            last = find_work_item(page, title)
            if last.status != "待做":
                return last
        except Exception as exc:
            last_err = exc
    if last is not None:
        return last
    raise WorkflowError(f"提交后在作业列表中找不到“{title}”：{last_err}")


def run_ai_attempt(
    page: Page,
    task_title: str,
    out_dir: Path,
    client,
    log: LogFn = default_log,
    *,
    fill_only: bool = False,
) -> dict:
    """v3.0：DeepSeek 读题作答 → 填答校验 → 提交（或只填不交）→ 读取成绩。

    client 为 ai_engine.DeepSeekClient。旧版平台答案回显只作为提交后未及格时的纠错兜底，
    主答案来自 DeepSeek。
    """
    started = time.time()
    out_dir.mkdir(parents=True, exist_ok=True)
    _wait_until_attempt_loaded(page)
    frame, questions = ai_engine.extract_questions(page)
    if not questions:
        raise WorkflowError(
            f"作答页没有识别到可作答的客观题（当前地址：{page.url[:180]}）。"
            "如果页面是新版题型/含主观题，请截图或把页面地址反馈给开发者继续适配。"
        )
    counts: dict[str, int] = {}
    for q in questions:
        counts[q["type"]] = counts.get(q["type"], 0) + 1
    mode_txt = "思考模式" if getattr(client, "thinking", False) else "非思考模式"
    log(f"[AI] 识别到 {len(questions)} 道题（{counts}），模型 {client.model}，{mode_txt}。")
    unsupported = [q["index"] for q in questions if q["type"] not in ("single", "multi", "judge")]
    if unsupported:
        raise WorkflowError(
            f"第 {unsupported[:6]} 题不是单选/多选/判断题（可能是填空、简答或页面题型标记异常），"
            "当前 DeepSeek 自动答题只处理客观选择题，已停止以免误填。"
        )

    usage_before = dict(getattr(client, "total_usage", {}) or {})
    calls_before = int(getattr(client, "calls", 0) or 0)
    cost_before = float(getattr(client, "total_cost", 0.0) or 0.0)
    answers: dict[int, list[str]] = {}

    def _fingerprint(q: dict) -> str:
        import hashlib
        payload = json.dumps(
            [q.get("type"), q.get("ui"), q.get("stem"), q.get("options")],
            ensure_ascii=False, sort_keys=True,
        )
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()

    checkpoint_file = out_dir / f"{safe_filename(task_title)}-AI-progress.json"
    progress: dict = {"task": task_title, "total": len(questions), "items": {}}
    try:
        old = json.loads(checkpoint_file.read_text(encoding="utf-8"))
        if isinstance(old, dict) and isinstance(old.get("items"), dict) and int(old.get("total") or 0) == len(questions):
            progress["items"] = old["items"]
    except Exception:
        progress["items"] = {}
    reused = 0
    for q in questions:
        idx = q["index"]
        ent = progress["items"].get(str(idx))
        valid = {o["key"] for o in q["options"]}
        if isinstance(ent, dict) and ent.get("fingerprint") == _fingerprint(q):
            keys = [str(k).upper() for k in (ent.get("answer") or [])]
            if keys and all(k in valid for k in keys):
                answers[idx] = keys
                reused += 1
    if reused:
        log(f"[AI] 检测到断点进度：复用已保存的 {reused}/{len(questions)} 题答案，只需继续请求第 {max(answers) + 1} 题及之后（若题号连续）。")

    failed: Optional[dict] = None
    for q in questions:
        idx = q["index"]
        if idx in answers:
            log(f"[AI] 第 {idx}/{len(questions)} 题（断点复用）→ {'、'.join(answers[idx])}")
            continue
        if q.get("img_count"):
            log(f"[AI] 第 {idx} 题含 {q['img_count']} 张图片，纯文本模型可能影响正确率。")
        log(f"[AI] 第 {idx}/{len(questions)} 题（{q['type']}）请求 DeepSeek…")
        try:
            keys = client.solve_question(q)
        except ai_engine.AIError as exc:
            log(f"[AI] 第 {idx} 题在自动重试后仍无法解析，保留已完成进度并准备填写已有答案。")
            failed = {"index": idx, "error": str(exc)}
            break
        valid = {o["key"] for o in q["options"]}
        if not keys or any(k not in valid for k in keys):
            failed = {"index": idx, "error": f"AI 返回的答案 {keys} 不在选项 {sorted(valid)} 中。"}
            break
        answers[idx] = keys
        progress["items"][str(idx)] = {"fingerprint": _fingerprint(q), "answer": keys, "type": q.get("type")}
        try:
            write_attempt_report(checkpoint_file, progress)
        except Exception:
            pass
        log(f"[AI] 第 {idx} 题 → {'、'.join(keys)}")

    answered_questions = [q for q in questions if q["index"] in answers]
    if answered_questions:
        log(f"[AI] 正在把已得到的 {len(answered_questions)}/{len(questions)} 题答案写入作答页…")
        ai_engine.fill_answers(frame, answered_questions, answers, log)
        bad = ai_engine.verify_answers(frame, answered_questions, answers)
        if bad:
            log(f"[AI] 第 {bad[:8]} 题填写校验未通过，重试一次…")
            ai_engine.fill_answers(frame, answered_questions, answers, log)
            bad = ai_engine.verify_answers(frame, answered_questions, answers)
        if bad:
            raise WorkflowError(f"以下题目答案未能成功勾选：{bad[:10]}，已停止，请在页面上人工检查。答案进度已保存在 {checkpoint_file.name}。")
    if failed is not None:
        raised = len(answers)
        raise WorkflowError(
            f"第 {failed['index']} 题 AI 回复连续重试后仍无法解析：{failed['error']}\n"
            f"已自动保存断点进度（{raised}/{len(questions)} 题），并把已得到的答案填入页面。"
            "请直接再次点击“开始执行选中的作业”：新版会从断点继续，不会重复请求已完成的题目；"
            "若同一题再次失败，请把本段报错（含模型原始回复）截图反馈。"
        )
    log("[AI] 全部答案已填写并通过本地勾选校验。")

    usage_after = dict(getattr(client, "total_usage", {}) or {})
    delta_usage = {k: int(usage_after.get(k, 0) or 0) - int(usage_before.get(k, 0) or 0) for k in set(usage_after) | set(usage_before)}
    cost_delta = round(float(getattr(client, "total_cost", 0.0) or 0.0) - cost_before, 6)
    calls_delta = int(getattr(client, "calls", 0) or 0) - calls_before
    metrics: dict = {
        "mode": "deepseek",
        "task": task_title,
        "model": client.model,
        "thinking": bool(getattr(client, "thinking", False)),
        "ui": questions[0].get("ui"),
        "total": len(questions),
        "question_counts": counts,
        "answers": {str(k): v for k, v in answers.items()},
        "ai_calls": calls_delta,
        "ai_usage": delta_usage,
        "ai_cost_cny": cost_delta if cost_delta > 0 else 0.0,
        "reused_answers": reused,
    }

    if fill_only:
        metrics.update(
            {
                "submitted": False,
                "success": True,
                "final_score": None,
                "final_status": "已填写待提交",
                "duration_seconds": round(time.time() - started, 1),
            }
        )
        write_attempt_report(out_dir / f"{safe_filename(task_title)}-AI-report.json", metrics)
        log(f"[AI] 只填不提交模式：已保留在作答页，请人工检查后点击提交。本题用时 {metrics['duration_seconds']} 秒。")
        return metrics

    log("[AI] 全部答案填写完成，正在提交作业…")
    max_correction_rounds = 3
    correction_rounds = 0
    initial_ai_score: Optional[str] = None
    final_item: Optional[WorkItem] = None
    while True:
        result = submit_and_wait(page, log)
        if result == "failed":
            # 低于及格线时平台会直接回显“正确答案/我的答案”，读取后按标准答案修正再交。
            if correction_rounds >= max_correction_rounds:
                raise WorkflowError(f"{task_title} 连续自动订正 {max_correction_rounds} 轮后仍低于及格线，已停止。")
            log(f"[纠错] DeepSeek 首轮/上一轮低于及格线，读取平台反馈的标准答案并修正（已用纠错轮次 {correction_rounds + 1}/{max_correction_rounds}）。")
            accept_failure_to_review(page, log)
            review_items = read_review(page)
            apply_review(page, review_items)
            correction_rounds += 1
            log("已按平台回显的标准答案修正全部作答，准备再次提交。")
            continue
        if result != "list":
            raise WorkflowError("AI 提交后没有回到作业列表，无法核验成绩。")
        list_url_now = page.url if is_work_list_page(page.url) else ""
        final_item = _wait_for_work_item_settled(page, task_title, log)
        if initial_ai_score is None:
            initial_ai_score = final_item.score
        log(f"[AI] 第 {correction_rounds + 1} 次提交后：{final_item.status} {final_item.score or '-'}分。")
        if final_item.status == "已完成" and _score_is_perfect(final_item.score):
            break
        if final_item.status == "已完成" and correction_rounds < max_correction_rounds:
            log(
                f"[纠错] DeepSeek 首轮/上一轮得分 {final_item.score or '未知'}，未满100分；"
                "不重新调用 DeepSeek，改用“查看”页的平台标准答案自动重做订正。"
            )
            if not list_url_now:
                raise WorkflowError("当前不在作业列表页，无法自动进入查看/重做。")
            try:
                review_items, page = _read_review_and_reenter_visible(page, task_title, list_url_now, log)
            except Exception as exc:
                log(f"[纠错] 自动读取标准答案或重做失败：{exc}")
                break
            _wait_until_attempt_loaded(page)
            apply_review(page, review_items)
            correction_rounds += 1
            log(f"[纠错] 已把 {len(review_items)} 题平台标准答案填入重做页（纠错轮次 {correction_rounds}/{max_correction_rounds}），准备提交。")
            continue
        break

    assert final_item is not None
    perfect = final_item.status == "已完成" and _score_is_perfect(final_item.score)
    success = perfect or final_item.status == "待批阅"
    log(f"[AI] 最终状态：{final_item.status} {final_item.score or '-'}分；首轮AI得分：{initial_ai_score or '-'}；自动订正轮次：{correction_rounds}。")
    metrics.update(
        {
            "submitted": True,
            "initial_ai_score": initial_ai_score,
            "correction_rounds": correction_rounds,
            "final_score": final_item.score,
            "final_status": final_item.status,
            "success": success,
            "duration_seconds": round(time.time() - started, 1),
        }
    )
    write_attempt_report(out_dir / f"{safe_filename(task_title)}-AI-report.json", metrics)
    if not metrics["success"]:
        raise WorkflowError(
            f"{task_title} 已提交但未达到100分（当前：{final_item.status} {final_item.score or '-'}分，"
            f"首轮AI得分 {initial_ai_score or '-'}，自动订正 {correction_rounds} 轮）。"
            "可能该作业已用完重做次数、平台未提供标准答案回显或未找到“重做/查看”入口；"
            f"详情已写入 {safe_filename(task_title)}-AI-report.json。"
        )
    try:
        checkpoint_file.unlink()
    except Exception:
        pass
    return metrics
