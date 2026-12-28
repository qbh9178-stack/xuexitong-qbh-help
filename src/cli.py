"""CLI entry point for the refactored Chaoxing / Xuexitong homework assistant."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

import core


def app_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def default_out_dir() -> Path:
    p = app_root() / "results"
    p.mkdir(parents=True, exist_ok=True)
    return p


def app_data_dir() -> Path:
    p = app_root() / "data"
    p.mkdir(parents=True, exist_ok=True)
    return p


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="学习通作业助手",
        description="学习通章节作业助手 CLI（同标签导航 + 首轮盲填回显修正 + 100分验证）",
    )
    p.add_argument("--task", action="append", default=[], help="作业标题，可重复")
    p.add_argument("--list-url", help="课程“我的作业”页面网址（getAllWork）")
    p.add_argument("--attempt-url", help="直接打开一个正在作答/重做的页面（doHomeWorkNew）")
    p.add_argument("--course", help="可选：当未提供 list-url 时，从个人空间按课程名同标签进入")
    p.add_argument(
        "--profile-dir",
        default=str(app_data_dir() / "profile"),
        help="专用 Edge profile 目录（默认复用同目录 data/profile）",
    )
    p.add_argument("--cookies", help="仅测试用：Playwright cookies JSON 文件")
    p.add_argument("--out", default=str(default_out_dir()), help="结果输出目录")
    p.add_argument("--headless", action="store_true", help="无头模式（仅测试）")
    return p


def _resolve_list_url(args: argparse.Namespace) -> None:
    if args.list_url or args.attempt_url:
        return
    settings_file = app_data_dir() / "settings.json"
    if settings_file.exists():
        try:
            saved = json.loads(settings_file.read_text(encoding="utf-8"))
            candidate = str(saved.get("list_url") or "").strip()
            if core.is_http_url(candidate):
                args.list_url = candidate
        except Exception:
            pass


def _enter_work_list_via_course(page, course_name: str, log: core.LogFn) -> str:
    core.navigate_and_focus(page, core.CHAOXING_HOME_URL, timeout=45000)
    core.ensure_old_ui_and_logged_in(page)
    courses = core.read_courses(page)
    target = core.normalize_space(course_name)
    matched = [c for c in courses if core.normalize_space(c.title) == target]
    if not matched:
        matched = [c for c in courses if target in core.normalize_space(c.title)]
    if not matched:
        names = ", ".join(c.title for c in courses[:8])
        raise core.WorkflowError(f"个人空间没有找到课程：{course_name}（可用：{names}）")
    core.enter_course_same_tab(page, matched[0].href, log)
    core.enter_work_list_from_course(page, log)
    return page.url


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    args = build_parser().parse_args(argv)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    logs: list[str] = []

    def log(message: str) -> None:
        print(message, flush=True)
        logs.append(message)

    if not args.task:
        print("请至少给一个 --task 作业标题", file=sys.stderr)
        return 2

    _resolve_list_url(args)
    if not args.list_url and not args.attempt_url and not args.course:
        print(
            "需要 --list-url、--attempt-url 或 --course（也可先在 GUI 里读取一次作业列表）。",
            file=sys.stderr,
        )
        return 2

    started = time.time()
    results = []
    exit_code = 0
    with sync_playwright() as p:
        if args.cookies:
            browser = p.chromium.launch(channel="msedge", headless=args.headless)
            context = browser.new_context(viewport={"width": 1600, "height": 1000})
            context.add_init_script(core.SAME_TAB_INIT_SCRIPT)
            page = context.new_page()
            context.add_cookies(
                json.loads(Path(args.cookies).read_text(encoding="utf-8"))
            )
        else:
            browser = None
            context, page = core.launch_edge_context(
                p, Path(args.profile_dir), headless=args.headless
            )

        try:
            if args.attempt_url:
                core.navigate_and_focus(page, args.attempt_url, timeout=45000)
                title = args.task[0]
                metrics = core.run_current_attempt(
                    page, title, out_dir, log=log, already_open=True
                )
                results.append(metrics)
                print("RESULT", json.dumps(metrics, ensure_ascii=False))
            else:
                if not args.list_url and args.course:
                    args.list_url = _enter_work_list_via_course(page, args.course, log)
                core.navigate_and_focus(page, args.list_url, timeout=45000)
                core.ensure_old_ui_and_logged_in(page)
                for title in args.task:
                    log(f"=== 开始：{title} ===")
                    item = core.find_work_item(page, title)
                    if item.redo_times is not None:
                        log(f"章节 {title} 当前状态：{item.status}，可重做 {item.redo_times} 次")
                    core.open_work_from_list(page, title, log)
                    metrics = core.run_current_attempt(
                        page,
                        title,
                        out_dir,
                        log=log,
                        already_open=True,
                        list_url=args.list_url,
                    )
                    results.append(metrics)
                    print("RESULT", json.dumps(metrics, ensure_ascii=False))
                    core.navigate_and_focus(page, args.list_url, timeout=45000)

            try:
                page.screenshot(path=str(out_dir / "last-list.png"), full_page=True)
            except Exception:
                pass
        except Exception as exc:
            exit_code = 1
            log(f"执行中止：{exc}")
        finally:
            (out_dir / "last-run.log").write_text("\n".join(logs), encoding="utf-8")
            if browser is not None:
                browser.close()
            else:
                context.close()

    summary = {
        "runs": results,
        "elapsed_seconds": round(time.time() - started, 1),
        "all_success": bool(results) and all(x.get("success") for x in results) and exit_code == 0,
    }
    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        "SUMMARY",
        json.dumps(
            {
                "tasks": [r.get("task") for r in results],
                "all_success": summary["all_success"],
                "elapsed_seconds": summary["elapsed_seconds"],
            },
            ensure_ascii=False,
        ),
    )
    return 0 if summary["all_success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
