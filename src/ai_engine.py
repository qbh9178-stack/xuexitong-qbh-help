# -*- coding: utf-8 -*-
"""DeepSeek 答题引擎 + 作答页读题/填答适配（v3.0）。

- 仅使用 Python 标准库访问 DeepSeek 官方 OpenAI 兼容接口；
- API Key 只保存在本机，Windows 下用 DPAPI 加密（绑定当前 Windows 用户）；
- 不记录、不打印 API Key；日志只显示模型、题号、token 与估算费用；
- 读题/填答同时兼容经典 `.TiMu` 页面与新 `.questionLi` 页面。
"""

from __future__ import annotations

import base64
import ctypes
import datetime as _dt
import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Optional

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_TIMEOUT = 75

LogFn = Callable[[str], None]


class AIError(RuntimeError):
    """DeepSeek 调用/解析失败的可见错误。"""


# ------------------------------------------------------------------ DPAPI


def _dpapi(encrypt: bool, data: bytes) -> bytes:
    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

    def make_blob(raw: bytes):
        buf = ctypes.create_string_buffer(raw, len(raw))
        return DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))), buf

    in_blob, _keep = make_blob(data)
    out = DATA_BLOB()
    crypt32 = ctypes.windll.crypt32
    if encrypt:
        ok = crypt32.CryptProtectData(
            ctypes.byref(in_blob), "xxt-assistant-ai-key", None, None, None, 0, ctypes.byref(out)
        )
    else:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out)
        )
    if not ok:
        raise OSError("Windows DPAPI 操作失败")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def protect_secret(text: str) -> str:
    """返回可写入文件的字符串；Windows 为 dpapi:base64，其他平台退化为 b64。"""
    if not text:
        return ""
    raw = text.encode("utf-8")
    if hasattr(ctypes, "windll"):
        return "dpapi:" + base64.b64encode(_dpapi(True, raw)).decode("ascii")
    return "b64:" + base64.b64encode(raw).decode("ascii")


def unprotect_secret(stored: str) -> str:
    stored = (stored or "").strip()
    if not stored:
        return ""
    try:
        if stored.startswith("dpapi:"):
            return _dpapi(False, base64.b64decode(stored[6:])).decode("utf-8")
        if stored.startswith("b64:"):
            return base64.b64decode(stored[4:]).decode("utf-8")
    except Exception:
        return ""
    return ""


# ------------------------------------------------------------------ usage/cost


def _is_peak(dt: Optional[_dt.datetime] = None) -> bool:
    now = dt or _dt.datetime.now()
    if now.weekday() >= 5:
        return False
    minute = now.hour * 60 + now.minute
    return 9 * 60 <= minute < 12 * 60 or 14 * 60 <= minute < 18 * 60


def estimate_cost_cny(usage: dict, model: str = DEFAULT_MODEL, at: Optional[_dt.datetime] = None) -> Optional[float]:
    """按 2026-12-26 官方 deepseek-flash 页面价估算；其他模型返回 None。"""
    if model != DEFAULT_MODEL:
        return None
    try:
        hit = int(usage.get("prompt_cache_hit_tokens") or 0)
        miss = int(usage.get("prompt_cache_miss_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        if not hit and not miss:
            miss = int(usage.get("prompt_tokens") or 0)
        peak = _is_peak(at)
        in_miss = 2.0 if peak else 1.0
        in_hit = 0.04 if peak else 0.02
        out_price = 8.0 if peak else 4.0
        yuan = (miss * in_miss + hit * in_hit + completion * out_price) / 1_000_000
        return round(yuan, 8)
    except Exception:
        return None


# ------------------------------------------------------------------ client


SYSTEM_PROMPT = (
    "你是一名严谨的课程练习解答助手。请根据题干和选项独立作答，不要假设答案位置。"
    "单选/判断题只返回一个选项字母；多选题返回全部正确选项字母，按字母升序。"
    "只输出一个 JSON 对象，格式为 {\"answers\": [\"A\"]}，不要输出解释、Markdown 或其它文字。"
)

_TYPE_WORD = {"single": "单选题", "multi": "多选题", "judge": "判断题"}


def format_question_prompt(q: dict) -> str:
    lines = [
        "请解答以下课程练习题。",
        f"题型：{_TYPE_WORD.get(q.get('type', ''), q.get('type', ''))}",
        f"题目：{q.get('stem', '').strip()}",
        "选项：",
    ]
    for opt in q.get("options", []):
        lines.append(f"{opt.get('key')}. {opt.get('text', '').strip()}")
    lines.append('只输出 JSON，例如 {"answers": ["A"]}。')
    return "\n".join(lines)


_ANSWER_KEYS = (
    "answers", "answer", "correct_answers", "correctAnswers", "correct", "result",
    "selection", "selected", "keys", "option", "options", "答案", "正确答案",
)


def _norm_text(s: str) -> str:
    return re.sub(r"[\s\u00a0]+", "", str(s or "")).strip().lower()


def _tokens_from_scalar(value, options: list[dict]) -> list[str]:
    """把模型答案中的单个值（字母/文本/序号/对象）转成选项 key；无法识别时返回空列表。"""
    valid_list = [str(o.get("key", "")).upper() for o in options]
    valid = set(valid_list)
    if isinstance(value, bool):
        return []
    if isinstance(value, (int, float)):
        # 数字序号：1 起始优先；若出现 0 则按 0 起始处理由外层统一决定，这里只做 1 起始。
        n = int(value)
        if 1 <= n <= len(valid_list):
            return [valid_list[n - 1]]
        return []
    if isinstance(value, dict):
        # 兼容 {"A": true, "B": false} / {"key":"A"} / {"answer":"A"}
        explicit = None
        for k in ("key", "option", "answer", "value", "label", "id"):
            if k in value and isinstance(value[k], (str, int)):
                explicit = value[k]
                break
        if explicit is not None:
            return _tokens_from_scalar(explicit, options)
        picked: list[str] = []
        for k, v in value.items():
            ku = str(k).strip().upper()
            truthy = v is True or (isinstance(v, (int, float)) and not isinstance(v, bool) and v == 1)
            if ku in valid and truthy:
                picked.append(ku)
        return picked
    if not isinstance(value, str):
        return []
    s = value.strip()
    if not s:
        return []
    # 1) 模型直接返回完整选项文本
    ns = _norm_text(s).rstrip(".。")
    for o in options:
        ot = _norm_text(str(o.get("text", ""))).rstrip(".。")
        if ot and (ns == ot or (len(ns) >= 2 and ns == _norm_text(str(o.get("key", ""))) + ot)):
            return [str(o.get("key", "")).upper()]
    # 2) 逗号/顿号/空格分隔的字母，或连续字母（如 "ACD"）
    compact = re.sub(r"[\s,，、;；/|&+和与及]+", "", s).upper().strip(".。")
    if compact and all(ch in valid for ch in compact):
        return list(compact)
    # 2.5) 形如 "A. 选项甲、C. 选项丙" 的带标号列表：提取后跟标点的独立字母
    labeled = re.findall(r"(?<![A-Za-z])([A-Z])\s*[.、:：)）]\s*", s.upper())
    if labeled and all(ch in valid for ch in labeled):
        return labeled
    # 3) 形如 "A. 选项内容" / "A、C 两项正确" 的前导选项字母序列
    m = re.match(r"^\s*([A-Za-z](?:\s*[,，、;；/|&+和与及]\s*[A-Za-z])*)", s)
    if m:
        letters = re.findall(r"[A-Za-z]", m.group(1).upper())
        if letters and all(ch in valid for ch in letters):
            return letters
    # 4) 纯数字字符串 "1, 2, 3"：交给外层按 0/1 起始判断；此处先按 1 起始
    if re.fullmatch(r"[\s\d,，、;；]+", s):
        nums = [int(x) for x in re.findall(r"\d+", s)]
        out: list[str] = []
        for n in nums:
            if 1 <= n <= len(valid_list):
                out.append(valid_list[n - 1])
            else:
                return []
        return out
    # 5) 混合文本兜底：提取独立的单个大写字母或 x. 形式，要求全部有效
    found = re.findall(r"(?<![A-Za-z])([A-Z])(?![A-Za-z])", s.upper())
    if found and all(ch in valid for ch in found):
        return found
    return []


def _extract_raw_answer(data: dict):
    for k in _ANSWER_KEYS:
        if k in data and data[k] is not None:
            return data[k]
    # 兼容中文/其它键名：值看起来像答案的字符串/列表
    for k, v in data.items():
        if isinstance(v, (str, list, dict)) and not isinstance(v, bool):
            return v
    return None


def parse_answer_json(content: str, question: dict) -> list[str]:
    """解析模型输出并校验选项 key；返回规范化、排序后的答案 key 列表。

    v3.3 起兼容：
    - 选项字母超过 H（按题目实际选项 A..Z 校验）；
    - {"answers":["A","C"]} / {"answer":"A,C"} / {"answers":"A、C、D"} / {"answers":"ACD"}；
    - {"answers":[1,3]}（1 起始序号）；{"answers":{"A":true,"C":true}}；
    - 模型返回选项全文或带选项文本的列表。
    """
    text = (content or "").strip()
    if not text:
        raise AIError("模型返回为空")
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    data = None
    try:
        data = json.loads(text)
    except Exception:
        m = re.search(r"\{[\s\S]*\}", text)
        if m:
            try:
                data = json.loads(m.group(0))
            except Exception:
                data = None
    options = question.get("options", []) or []
    valid_list = [str(o.get("key", "")).upper() for o in options if str(o.get("key", "")).strip()]
    valid = set(valid_list)
    if not valid:
        raise AIError("题目没有可用选项")
    if not isinstance(data, dict):
        # 非 JSON 回复兜底：只有明确出现答案字母序列时才接受
        m = re.search(r"(?:答案|正确选项|answer|answers)\s*[：:is]*\s*([A-Za-z][A-Za-z\s,，、;；/|&+和与及.]*)", text, flags=re.I)
        if m:
            toks = _tokens_from_scalar(m.group(1), options)
            if toks:
                data = {"answers": toks}
        if not isinstance(data, dict):
            raise AIError("模型输出不是 JSON 对象")
    raw = _extract_raw_answer(data)
    if raw is None:
        raise AIError("JSON 缺少 answers 字段")

    # 先把答案统一拆成候选列表
    candidates: list = []
    if isinstance(raw, str):
        try:
            nested = json.loads(raw)
            if isinstance(nested, (list, dict)):
                raw = nested
        except Exception:
            pass
    if isinstance(raw, (list, tuple)):
        # 若整组都是整数：有 0 则按 0 起始，否则按 1 起始
        if raw and all(isinstance(x, int) and not isinstance(x, bool) for x in raw):
            zero_based = any(x == 0 for x in raw)
            nums = [x + 1 if zero_based else x for x in raw]
            candidates = nums
        else:
            candidates = list(raw)
    else:
        candidates = [raw]

    tokens: list[str] = []
    unknown: list[str] = []
    for item in candidates:
        got = _tokens_from_scalar(item, options)
        if got:
            tokens.extend(got)
        elif str(item).strip():
            unknown.append(str(item)[:40])
    tokens = sorted(set(t.upper() for t in tokens if t.upper() in valid))
    if not tokens:
        snippet = (content or "").strip().replace("\n", " ")[:160]
        raise AIError(f"答案中没有有效选项字母（有效选项：{','.join(valid_list)}；原始回复：{snippet}）")
    if unknown:
        # 例如四个选项的题模型却答了不存在的 C：不能静默丢掉 C 后把剩下的 B 当成答案。
        raise AIError(f"答案中包含不存在或无法识别的选项：{'、'.join(unknown[:4])}（有效选项：{','.join(valid_list)}）")
    if question.get("type") in ("single", "judge"):
        if len(tokens) != 1:
            raise AIError(f"单选/判断题返回了多个选项（{','.join(tokens)}）")
    if len(valid) == 1 and len(tokens) > 1:
        raise AIError("选项数量与答案不匹配")
    return tokens


@dataclass
class DeepSeekClient:
    api_key: str = ""
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    thinking: bool = False
    timeout: float = DEFAULT_TIMEOUT
    format_retries: int = 2
    network_retries: int = 2
    total_usage: dict = field(default_factory=lambda: {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})
    total_cost: float = 0.0
    calls: int = 0

    def _endpoint(self) -> str:
        base = (self.base_url or DEFAULT_BASE_URL).strip().rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return base + "/chat/completions"

    def _accumulate(self, usage: dict) -> None:
        for k in ("prompt_tokens", "completion_tokens", "total_tokens", "prompt_cache_hit_tokens", "prompt_cache_miss_tokens"):
            if usage.get(k) is not None:
                self.total_usage[k] = int(self.total_usage.get(k, 0)) + int(usage.get(k) or 0)
        cost = estimate_cost_cny(usage, self.model)
        if cost is not None:
            self.total_cost += cost

    def _request_once(self, payload: dict) -> dict:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self._endpoint(),
            data=data,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            code = exc.code
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:800]
            except Exception:
                pass
            if code == 401:
                raise AIError("DeepSeek API Key 无效或已失效（HTTP 401），请在“AI 设置”重新填写。") from None
            if code == 402:
                raise AIError("DeepSeek 账户余额不足（HTTP 402），请到开放平台充值。") from None
            if code == 429:
                raise AIError("__RETRY__ DeepSeek 请求过于频繁（HTTP 429）") from None
            if code >= 500:
                raise AIError(f"__RETRY__ DeepSeek 服务暂时不可用（HTTP {code}）") from None
            if code == 400:
                # 参数错误：把可读 message 带出来（不包含密钥）
                msg = detail
                try:
                    msg = json.loads(detail).get("error", {}).get("message", detail)
                except Exception:
                    pass
                raise AIError(f"DeepSeek 返回 400：{str(msg)[:300]}") from None
            raise AIError(f"DeepSeek 接口错误 HTTP {code}：{detail[:300]}") from None
        except (TimeoutError, urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise AIError(f"__RETRY__ 无法连接 DeepSeek（{reason}）") from None
        try:
            obj = json.loads(raw)
            choice = obj["choices"][0]
            content = choice["message"].get("content") or ""
            usage = obj.get("usage") or {}
            self._accumulate(usage)
            self.calls += 1
            return {"content": content, "usage": usage, "finish_reason": choice.get("finish_reason")}
        except Exception:
            raise AIError("DeepSeek 返回格式异常，无法解析 choices/message。") from None

    def chat_json(self, question: dict, correction_hint: str = "") -> tuple[str, dict]:
        if not (self.api_key or "").strip():
            raise AIError("还没有配置 DeepSeek API Key。请点右上角“AI 设置”填写。")
        user_prompt = format_question_prompt(question)
        if correction_hint:
            user_prompt += "\n\n上一次输出格式不符合要求：" + correction_hint[:240]
        payload = {
            "model": self.model or DEFAULT_MODEL,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
            "thinking": {"type": "enabled" if self.thinking else "disabled"},
            "stream": False,
        }
        if not self.thinking:
            payload["temperature"] = 0.0
        last_err: Optional[AIError] = None
        for attempt in range(self.network_retries + 1):
            try:
                res = self._request_once(payload)
                return res["content"], res["usage"]
            except AIError as exc:
                last_err = exc
                if str(exc).startswith("__RETRY__") and attempt < self.network_retries:
                    time.sleep(min(1.5 * (attempt + 1), 4.0))
                    continue
                raise AIError(str(exc).replace("__RETRY__ ", "")) from None
        raise AIError(str(last_err or "DeepSeek 请求失败").replace("__RETRY__ ", ""))

    def solve_question(self, question: dict) -> list[str]:
        last: Optional[Exception] = None
        correction = ""
        raw_snippets: list[str] = []
        for attempt in range(self.format_retries + 1):
            content, _usage = self.chat_json(question, correction_hint=correction)
            try:
                return parse_answer_json(content, question)
            except AIError as exc:
                last = exc
                snip = re.sub(r"\s+", " ", str(content or "")).strip()[:300]
                raw_snippets.append(snip or "(空)")
                valid = "/".join(str(o.get("key", "")).upper() for o in question.get("options", []))
                correction = (
                    f"{exc}。有效的选项字母只有：{valid}。"
                    f"请只输出一个合法 JSON 对象，例如 {{\"answers\": [\"A\"]}}，"
                    "answers 必须是这些选项字母组成的数组，多选有几个就列几个字母。"
                )
        raw_info = " | ".join(raw_snippets[-2:])
        raise AIError(f"第 {question.get('index', '?')} 题 AI 回答连续 {self.format_retries + 1} 次无法解析（{last}）。模型原始回复：{raw_info}")

    def ping(self) -> tuple[bool, str]:
        q = {
            "index": 1,
            "type": "single",
            "stem": "测试连接：1 + 1 等于多少？",
            "options": [{"key": "A", "text": "1"}, {"key": "B", "text": "2"}],
        }
        try:
            keys = self.solve_question(q)
            return True, f"连接成功，模型 {self.model} 返回 {keys[0]}（1+1=2 对应 B）"
        except AIError as exc:
            return False, str(exc)


# ------------------------------------------------------------------ question extraction / filling

_LEGACY_QUESTIONS_JS = r"""
() => {
  const norm = (s) => (s || '').replace(/[\s\u00a0]+/g, ' ').trim();
  const cleanOption = (s) => norm(s).replace(/^[A-Ha-h]\s*[.、:：)）]\s*/, '');
  return Array.from(document.querySelectorAll('.TiMu')).map((q, i) => {
    const tInput = q.querySelector('input[name^="answertype"]');
    const rawType = tInput ? String(tInput.value || '') : '';
    const radios = Array.from(q.querySelectorAll('input[type="radio"]'));
    const checks = Array.from(q.querySelectorAll('input[type="checkbox"]'));
    let inputs = rawType === '1' ? checks : radios;
    if (!inputs.length) inputs = radios.length ? radios : checks;
    const type = rawType === '1' ? 'multi' : rawType === '3' ? 'judge' : 'single';
    const options = inputs.map((inp, j) => {
      let key = String(inp.value || '').trim();
      if (!/^[A-Ha-h]$/.test(key)) key = String.fromCharCode(65 + j);
      key = key.toUpperCase();
      const holder = inp.closest('li,label,.option,.answer-item');
      let text = '';
      if (holder) {
        text = holder.innerText || holder.textContent || '';
      } else {
        // 测试页/简化模板：input 后面紧跟该选项的文字节点；只取到下一个 input 之前
        let sib = inp.nextSibling;
        while (sib) {
          if (sib.nodeType === 3) text += sib.textContent || '';
          else if (sib.nodeType === 1) {
            if (String(sib.tagName).toUpperCase() === 'INPUT') break;
            text += sib.innerText || sib.textContent || '';
          }
          sib = sib.nextSibling;
        }
        text = text.split(/\n/)[0];
      }
      if (!text) text = inp.getAttribute('aria-label') || inp.getAttribute('title') || '';
      return { key, text: cleanOption(text).slice(0, 500) };
    });
    const stemCandidates = ['.Zy_TItle', '.mark_name', '.question-title', '.TiMu .fontLabel', '.clearfix .fontLabel', 'h3', '.timu-title'];
    let stem = '';
    for (const sel of stemCandidates) {
      const el = q.querySelector(sel);
      if (el && norm(el.innerText || el.textContent)) { stem = norm(el.innerText || el.textContent); break; }
    }
    if (!stem) {
      const clone = q.cloneNode(true);
      clone.querySelectorAll('ul,ol,li,label,input,button,.answerBg,.colorShallow').forEach(x => x.remove());
      stem = norm(clone.innerText || clone.textContent || '');
    }
    const imgCount = q.querySelectorAll('img').length;
    return {
      index: i + 1, ui: 'legacy', type, stem: stem.slice(0, 4000), options,
      raw_type: rawType, img_count: imgCount
    };
  });
}
"""

_MODERN_QUESTIONS_JS = r"""
() => {
  const norm = (s) => (s || '').replace(/[\s\u00a0]+/g, ' ').trim();
  return Array.from(document.querySelectorAll('.questionLi')).map((q, i) => {
    const typeName = norm(q.getAttribute('typename') || q.getAttribute('typeName') || (q.querySelector('.colorShallow') || {}).innerText || '');
    let type = 'unknown';
    if (/多选/.test(typeName)) type = 'multi';
    else if (/判断/.test(typeName)) type = 'judge';
    else if (/单选/.test(typeName)) type = 'single';
    let stem = '';
    const h3 = q.querySelector('h3');
    if (h3) {
      const clone = h3.cloneNode(true);
      clone.querySelectorAll('.colorShallow').forEach(x => x.remove());
      stem = norm(clone.innerText || clone.textContent || '');
    }
    const answerTypeEl = q.querySelector('input[id^="answertype"]');
    if (type === 'unknown' && answerTypeEl) {
      const v = String(answerTypeEl.value || '');
      type = v === '1' ? 'multi' : v === '3' ? 'judge' : v === '0' ? 'single' : 'unknown';
    }
    const options = [];
    q.querySelectorAll('.answerBg').forEach((o, j) => {
      const numEl = o.querySelector('.num_option') || o.querySelector('[class*="num_option"]');
      let key = '';
      if (numEl) key = String(numEl.getAttribute('data') || norm(numEl.innerText) || '').trim();
      if (!key) {
        const m = norm(o.getAttribute('aria-label') || '').match(/^([A-Za-z])\s*/);
        if (m) key = m[1];
      }
      if (!/^[A-Ha-h]$/.test(key)) {
        const m2 = norm(o.innerText || '').match(/^([A-Ha-h])\s*[.、:：)]?\s*/);
        key = m2 ? m2[1] : String.fromCharCode(65 + j);
      }
      key = key.toUpperCase();
      const p = o.querySelector('.answer_p') || o.querySelector('[class*="answer_p"]');
      let text = norm((p || o).innerText || (p || o).textContent || '');
      if (!p) text = text.replace(/^[A-Ha-h]\s*[.、:：)）]?\s*/, '');
      options.push({ key, text: text.slice(0, 500) });
    });
    const imgCount = q.querySelectorAll('img').length;
    return {
      index: i + 1, ui: 'modern', type, stem: stem.slice(0, 4000), options,
      raw_type: typeName, img_count: imgCount
    };
  });
}
"""


def find_question_frame(page):
    """返回实际包含题目的 frame（主页面或 iframe）。"""
    frames = list(page.frames)
    for fr in frames:
        try:
            if fr.locator(".TiMu").count() > 0:
                return fr, "legacy"
        except Exception:
            continue
    for fr in frames:
        try:
            if fr.locator(".questionLi").count() > 0:
                return fr, "modern"
        except Exception:
            continue
    return page, "none"


def extract_questions(page) -> tuple[object, list[dict]]:
    frame, kind = find_question_frame(page)
    if kind == "legacy":
        rows = frame.evaluate(_LEGACY_QUESTIONS_JS) or []
    elif kind == "modern":
        rows = frame.evaluate(_MODERN_QUESTIONS_JS) or []
    else:
        rows = []
    cleaned: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if not row.get("options"):
            raise AIError(f"第 {row.get('index', '?')} 题没有识别到选项，可能是主观题或页面结构尚未适配。")
        cleaned.append({
            "index": int(row.get("index") or len(cleaned) + 1),
            "ui": row.get("ui") or kind,
            "type": row.get("type") or "unknown",
            "stem": row.get("stem") or "",
            "options": [{"key": str(o.get("key", "")).upper(), "text": str(o.get("text", ""))} for o in row.get("options", [])],
            "raw_type": row.get("raw_type") or "",
            "img_count": int(row.get("img_count") or 0),
        })
    return frame, cleaned


def fill_answers(frame, questions: list[dict], answers: dict[int, list[str]], log: LogFn = lambda _m: None) -> None:
    """按题号填写单选/多选/判断。answers: {index: [选项key,...]}。"""
    for q in questions:
        idx = q["index"]
        keys = [str(k).upper() for k in answers.get(idx, [])]
        wanted = set(keys)
        if q["ui"] == "legacy":
            node = frame.locator(".TiMu").nth(idx - 1)
            if q["type"] == "multi":
                boxes = node.locator('input[type="checkbox"]')
                total = boxes.count()
                if total == 0:
                    raise AIError(f"第 {idx} 题没有找到多选复选框。")
                for j in range(total):
                    box = boxes.nth(j)
                    key = chr(65 + j)
                    raw = (box.get_attribute("value") or "").strip().upper()
                    if re.fullmatch(r"[A-H]", raw):
                        key = raw
                    if key in wanted:
                        box.check(timeout=5000)
                    else:
                        box.uncheck(timeout=5000)
            else:
                radios = node.locator('input[type="radio"]')
                total = radios.count()
                if total == 0:
                    raise AIError(f"第 {idx} 题没有找到单选/判断单选框。")
                # 选项 key 可能经过映射：以 extract 返回的顺序为准（第 j 个 input 对应 options[j]）
                target_j = None
                for j, opt in enumerate(q["options"]):
                    if opt["key"] in wanted:
                        target_j = j
                        break
                if target_j is None or target_j >= total:
                    raise AIError(f"第 {idx} 题答案 {keys} 找不到对应选项。")
                radios.nth(target_j).check(timeout=5000)
        elif q["ui"] == "modern":
            node = frame.locator(".questionLi").nth(idx - 1)
            total = node.locator(".answerBg").count()
            if total == 0:
                raise AIError(f"第 {idx} 题没有找到可点击选项。")
            for j, opt in enumerate(q["options"]):
                if j >= total or opt["key"] not in wanted:
                    continue
                node.locator(".answerBg").nth(j).click(timeout=5000)
                # 多选只点正确项；若页面是切换式且初始已选，后面 verify 会检查
        else:
            raise AIError(f"第 {idx} 题所在页面类型不受支持：{q['ui']}")
    log(f"[AI] 已填写 {len(questions)} 道题。")


def verify_answers(frame, questions: list[dict], answers: dict[int, list[str]]) -> list[int]:
    """校验填写结果；返回未通过校验的题号列表。"""
    bad: list[int] = []
    for q in questions:
        idx = q["index"]
        wanted = {str(k).upper() for k in answers.get(idx, [])}
        try:
            if q["ui"] == "legacy":
                node = frame.locator(".TiMu").nth(idx - 1)
                if q["type"] == "multi":
                    boxes = node.locator('input[type="checkbox"]')
                    actual = set()
                    for j in range(boxes.count()):
                        box = boxes.nth(j)
                        if box.is_checked():
                            raw = (box.get_attribute("value") or "").strip().upper()
                            key = raw if re.fullmatch(r"[A-H]", raw) else chr(65 + j)
                            actual.add(key)
                else:
                    radios = node.locator('input[type="radio"]')
                    actual = set()
                    for j in range(radios.count()):
                        if radios.nth(j).is_checked():
                            actual.add(q["options"][j]["key"] if j < len(q["options"]) else chr(65 + j))
                if actual != wanted:
                    bad.append(idx)
            else:
                # 新版页面：读取 aria-checked 或包含 check 的 class 作为已选状态
                node = frame.locator(".questionLi").nth(idx - 1)
                opts = node.locator(".answerBg")
                actual = set()
                for j in range(opts.count()):
                    o = opts.nth(j)
                    aria = (o.get_attribute("aria-checked") or "").lower()
                    cls = (o.get_attribute("class") or "")
                    if aria == "true" or re.search(r"(^|\s)(check|checked|selected|active)(\s|$)", cls, re.I):
                        actual.add(q["options"][j]["key"] if j < len(q["options"]) else chr(65 + j))
                if wanted and actual != wanted:
                    bad.append(idx)
        except Exception:
            bad.append(idx)
    return bad
