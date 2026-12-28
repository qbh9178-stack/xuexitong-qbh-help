"""Automated tests for core parsing, profile sanitization, and same-tab Edge workflow."""

from __future__ import annotations

import functools
import http.server
import json
import os
import socketserver
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))

import core  # noqa: E402
import gui  # noqa: E402
import ai_engine  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402


class MockChaoxingState:
    def __init__(self) -> None:
        self.mode = "fail_first"  # or "pass_80_first"
        self.attempt_num = 0
        self.last_answers: dict[str, str] = {}
        self.score: str | None = None
        self.status = "待做"
        self.redo_times = 3


class MockHandler(http.server.BaseHTTPRequestHandler):
    state: MockChaoxingState

    def log_message(self, fmt: str, *args) -> None:
        pass

    def _send_html(self, html: str, code: int = 200) -> None:
        body = html.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        p = parsed.path
        st = self.state

        if p == "/base":
            self._send_html(
                '<html><head><title>个人空间</title></head><body>'
                '<iframe src="/courses_frame" width="800" height="400"></iframe>'
                "</body></html>"
            )
            return

        if p == "/courses_frame":
            self._send_html(
                '<html><body>'
                '<a href="/visit/stucoursemiddle?courseid=1&clazzid=2" target="_blank"><img alt="cover" src=""></a>'
                '<a class="courseName" href="/visit/stucoursemiddle?courseid=1&clazzid=2" '
                'target="_BLANK" title="人工智能通识教育">人工智能通识教育</a>'
                "</body></html>"
            )
            return

        if p == "/base_target":
            self._send_html(
                '<html><head><base target="_blank"></head><body>'
                '<a id="baseBlankLink" href="/mooc-ans/work/getAllWork?courseId=1&classId=2">作业列表</a>'
                "</body></html>"
            )
            return

        if p == "/delayed_base":
            self._send_html(
                '<html><head><title>个人空间</title></head><body>'
                '<div id="holder">loading...</div>'
                '<script>setTimeout(() => {'
                '  document.getElementById("holder").innerHTML = '
                '    \'<a class="courseName" href="/visit/stucoursemiddle?courseid=1&clazzid=2" title="延迟课程">延迟课程</a>\';'
                '}, 700);</script>'
                "</body></html>"
            )
            return

        if p == "/visit/stucoursemiddle":
            self.send_response(302)
            self.send_header("Location", "/mooc-ans/mycourse/studentcourse?courseid=1&clazzid=2")
            self.end_headers()
            return

        if p == "/mooc-ans/mycourse/studentcourse":
            self._send_html(
                '<html><head><title>课程首页</title></head><body>'
                '<a href="javascript:;" data="/mooc-ans/work/getAllWork?courseId=1&classId=2" '
                'title="作业" onclick="location.href=this.getAttribute(\'data\')">作业</a>'
                '<a id="blankLink" href="/mooc-ans/work/getAllWork?courseId=1&classId=2" target="_blank">新窗口作业</a>'
                "</body></html>"
            )
            return

        if p == "/mooc-ans/work/getAllWork":
            view_link = '<a href="/mooc-ans/work/viewWork">查看</a>' if st.score else ""
            score_txt = f" {st.score}分" if st.score else ""
            self._send_html(
                f"""<html><head><title>我的作业</title></head><body>
                <ul>
                  <li class="lookLi">
                    <div class="titTxt"><a title="第二章">第二章</a></div>
                    <span>{st.status}{score_txt}</span>
                    <a class="inspectTask" data4="{st.redo_times}" href="/mooc-ans/work/doHomeWorkNew?workId=2">做作业</a>
                    {view_link}
                  </li>
                  <li class="lookLi">
                    <div class="titTxt"><a title="实验一">实验一</a></div>
                    <span>待批阅</span>
                    <a class="inspectTask" data4="0" href="/mooc-ans/work/doHomeWorkNew?workId=9">做作业</a>
                  </li>
                </ul>
                </body></html>"""
            )
            return

        if p == "/mooc-ans/work/doHomeWorkNew":
            qs = parse_qs(parsed.query)
            feedback = qs.get("feedback", ["0"])[0] == "1"
            fb1 = "<p>正确答案：B 我的答案：A</p>" if feedback else ""
            fb2 = "<p>正确答案：A C 我的答案：A B C</p>" if feedback else ""
            fb3 = "<p>正确答案：× 我的答案：√</p>" if feedback else ""
            self._send_html(
                f"""<html><head><title>作答页</title></head><body>
                <form id="workForm" method="POST" action="/mooc-ans/work/submitWork">
                  <div class="TiMu">
                    <input type="hidden" name="answertype1" value="0">
                    <input type="radio" name="q1" value="A">A
                    <input type="radio" name="q1" value="B">B
                    {fb1}
                  </div>
                  <div class="TiMu">
                    <input type="hidden" name="answertype2" value="1">
                    <input type="checkbox" name="q2" value="A">A
                    <input type="checkbox" name="q2" value="B">B
                    <input type="checkbox" name="q2" value="C">C
                    {fb2}
                  </div>
                  <div class="TiMu">
                    <input type="hidden" name="answertype3" value="3">
                    <input type="radio" name="q3" value="true">对
                    <input type="radio" name="q3" value="false">错
                    {fb3}
                  </div>
                  <a href="javascript:;" onclick="document.getElementById('confirmBox').style.display='block'">提交作业</a>
                  <div id="confirmBox" style="display:none">
                    <span>确认提交？</span>
                    <button type="submit">确定</button>
                  </div>
                </form>
                </body></html>"""
            )
            return

        if p == "/mooc-ans/work/viewWork":
            self._send_html(
                """<html><head><title>查看作业</title></head><body>
                <div class="TiMu"><input type="hidden" name="answertype1" value="0"><p>正确答案：B 我的答案：A</p></div>
                <div class="TiMu"><input type="hidden" name="answertype2" value="1"><p>正确答案：A C 我的答案：A B C</p></div>
                <div class="TiMu"><input type="hidden" name="answertype3" value="3"><p>正确答案：× 我的答案：√</p></div>
                </body></html>"""
            )
            return

        if p == "/mooc-ans/work/failResult":
            self._send_html(
                """<html><body>
                <p>很遗憾，未达到及格线，请重做</p>
                <a id="submitBackOk" href="/mooc-ans/work/doHomeWorkNew?workId=2&feedback=1">确定</a>
                </body></html>"""
            )
            return

        self._send_html("not found", 404)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        form = parse_qs(raw)
        st = self.state
        st.attempt_num += 1
        q1 = form.get("q1", [""])[0]
        q2 = "".join(sorted(form.get("q2", [])))
        q3 = form.get("q3", [""])[0]

        is_all_right = (q1 == "B" and q2 == "AC" and q3 == "false")
        if is_all_right:
            st.status = "已完成"
            st.score = "100"
            self.send_response(303)
            self.send_header("Location", "/mooc-ans/work/getAllWork?courseId=1&classId=2")
            self.end_headers()
            return

        if st.mode == "pass_80_first" and st.attempt_num == 1:
            st.status = "已完成"
            st.score = "80"
            self.send_response(303)
            self.send_header("Location", "/mooc-ans/work/getAllWork?courseId=1&classId=2")
            self.end_headers()
            return

        self.send_response(303)
        self.send_header("Location", "/mooc-ans/work/failResult")
        self.end_headers()


class CoreUnitTests(unittest.TestCase):
    def test_parse_review_text(self) -> None:
        c1, m1 = core.parse_review_text("题干\n正确答案： D 我的答案：A", "0")
        self.assertEqual((c1, m1), ("D", "A"))
        c2, m2 = core.parse_review_text("正确答案：a c d 我的答案：A B C D 得分：0", "1")
        self.assertEqual((c2, m2), ("ACD", "ABCD"))
        c3, m3 = core.parse_review_text("正确答案：√\n我的答案：×", "3")
        self.assertEqual((c3, m3), ("√", "×"))
        c4, m4 = core.parse_review_text("正确答案：× 我的答案：√", "3")
        self.assertEqual((c4, m4), ("×", "√"))

    def test_first_pass_accuracy(self) -> None:
        items = [
            core.ReviewItem(0, "0", "A", "A"),
            core.ReviewItem(1, "1", "AC", "ABC"),
            core.ReviewItem(2, "3", "×", "×"),
        ]
        fp = core.first_pass_accuracy(items)
        self.assertEqual(fp["total"], 3)
        self.assertEqual(fp["fully_correct"], 2)
        self.assertAlmostEqual(fp["accuracy_by_question"], 0.6667)

    def test_sanitize_edge_profile(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            prof = Path(td)
            default = prof / "Default"
            sessions = default / "Sessions"
            sessions_enc = default / "Sessions_Encrypted"
            sessions.mkdir(parents=True)
            sessions_enc.mkdir(parents=True)
            pref = default / "Preferences"
            pref.write_text(
                json.dumps({"profile": {"exit_type": "Crashed", "exited_cleanly": False}}),
                encoding="utf-8",
            )
            (sessions / "Session_123").write_text("x", encoding="utf-8")
            (sessions_enc / "Tabs_456").write_text("y", encoding="utf-8")
            (default / "Cookies").write_text("keep", encoding="utf-8")

            core.sanitize_edge_profile(prof)
            updated = json.loads(pref.read_text(encoding="utf-8"))
            self.assertEqual(updated["profile"]["exit_type"], "Normal")
            self.assertTrue(updated["profile"]["exited_cleanly"])
            self.assertFalse((sessions / "Session_123").exists())
            self.assertFalse((sessions_enc / "Tabs_456").exists())
            self.assertTrue((default / "Cookies").exists())

    def test_clear_edge_cache_preserves_cookies(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            prof = Path(td)
            default = prof / "Default"
            (default / "Cache").mkdir(parents=True)
            (default / "Cache" / "data_0").write_text("cache", encoding="utf-8")
            (default / "Service Worker" / "CacheStorage").mkdir(parents=True)
            (default / "Cookies").write_text("keep", encoding="utf-8")

            removed = core.clear_edge_cache(prof)
            self.assertEqual(removed, 2)
            self.assertFalse((default / "Cache").exists())
            self.assertFalse((default / "Service Worker" / "CacheStorage").exists())
            self.assertTrue((default / "Cookies").exists())

    def test_parse_task_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            txt = Path(td) / "tasks.txt"
            txt.write_text("# comment\n1. 第一章\n- 第二章，第三章\n第二章\n", encoding="utf-8")
            self.assertEqual(gui.parse_task_file(txt), ["第一章", "第二章", "第三章"])

            js = Path(td) / "tasks.json"
            js.write_text(json.dumps({"tasks": ["第四章", "第五章"]}), encoding="utf-8")
            self.assertEqual(gui.parse_task_file(js), ["第四章", "第五章"])

    def test_ui_guards_and_classification(self) -> None:
        self.assertTrue(core.is_login_page("https://passport2.chaoxing.com/login"))
        self.assertTrue(core.is_new_ui_page("https://mooc2-ans.chaoxing.com/mooc2-ans/mycourse/stu"))
        self.assertTrue(core.is_new_ui_page("https://mooc1.chaoxing.com/mooc2/work/list"))
        self.assertTrue(core.is_personal_space("https://i.chaoxing.com/"))
        self.assertTrue(core.is_personal_space("https://i.chaoxing.com/base?t=123"))
        self.assertFalse(core.is_personal_space("https://passport2.chaoxing.com/login"))
        self.assertTrue(core.is_work_list_page("https://mooc1-2.chaoxing.com/mooc-ans/work/getallwork?courseId=1"))
        self.assertEqual(core.classify_page("chrome-error://chromewebdata/"), "error")
        self.assertEqual(
            core.classify_page("https://mooc1-2.chaoxing.com/mooc-ans/work/selectWorkQuestionYiPiYue?id=1"),
            "work_detail",
        )
        self.assertEqual(
            core.classify_page("https://mooc1-2.chaoxing.com/mooc-ans/work/record-list?id=1"),
            "work_detail",
        )
        self.assertEqual(core.extract_course_name("人工智能通识教育-作业"), "人工智能通识教育")
        self.assertEqual(core.extract_course_name("高等数学I-首页"), "高等数学I")
        self.assertEqual(core.extract_course_name("个人空间"), "")

    def test_diagnose_browser_error(self) -> None:
        self.assertIn("代理", core.diagnose_browser_error("net::ERR_PROXY_CONNECTION_FAILED"))
        self.assertIn("DNS", core.diagnose_browser_error("net::ERR_NAME_NOT_RESOLVED"))
        self.assertIn("ERR_NETWORK_CHANGED", core.diagnose_browser_error("连接已中断\nERR_NETWORK_CHANGED"))
        self.assertIn("网络", core.diagnose_browser_error("连接已中断\nERR_NETWORK_CHANGED"))
        self.assertIn("占用", core.diagnose_browser_error("ProcessSingleton already exists"))
        self.assertIn("超时", core.diagnose_browser_error("Page.goto: Timeout 45000ms exceeded"))

    def test_match_task_queries(self) -> None:
        items = [
            core.WorkItem(0, "第一章 人工智能导论", "已完成", "100", 3, True, ""),
            core.WorkItem(1, "第二章 搜索与求解", "待做", None, 3, True, ""),
            core.WorkItem(2, "第3章 机器学习", "已完成", "80", 2, True, ""),
            core.WorkItem(3, "第四章 深度学习", "待做", None, 3, True, ""),
            core.WorkItem(4, "第十二章 伦理治理", "待做", None, 3, True, ""),
        ]
        self.assertEqual(core.chinese_to_int("十二"), 12)
        self.assertEqual(core.chinese_to_int("二"), 2)
        self.assertEqual(core.extract_chapter_number("第二章 搜索与求解"), 2)
        self.assertEqual(core.extract_chapter_number("第3章 机器学习"), 3)

        # Split free-form input preserving ranges like "2-4" and "2、3"
        self.assertEqual(
            core.split_task_queries("第二章、3-4\n导论，2"),
            ["第二章", "3-4", "导论", "2"],
        )

        # Chinese numeral <-> Arabic + keyword + range + unmatched
        res = core.match_task_queries(["第2章", "导论", "3-4", "不存在的章"], items)
        self.assertEqual(
            res.matched_titles,
            ["第二章 搜索与求解", "第一章 人工智能导论", "第3章 机器学习", "第四章 深度学习"],
        )
        self.assertEqual(res.unmatched, ["不存在的章"])

        # Bare numeral "2" must not match chapter 12
        r2 = core.match_task_queries(["2"], items)
        self.assertEqual(r2.matched_titles, ["第二章 搜索与求解"])

        # Shortcuts
        self.assertEqual(
            core.match_task_queries(["待做"], items).matched_titles,
            ["第二章 搜索与求解", "第四章 深度学习", "第十二章 伦理治理"],
        )
        self.assertEqual(
            core.match_task_queries(["未满分"], items).matched_titles,
            ["第二章 搜索与求解", "第3章 机器学习", "第四章 深度学习", "第十二章 伦理治理"],
        )
        self.assertEqual(len(core.match_task_queries(["全部"], items).matched_titles), 5)


class SameTabWorkflowE2ETests(unittest.TestCase):
    def _run_with_mock(self, mode: str) -> dict:
        state = MockChaoxingState()
        state.mode = mode

        class BoundHandler(MockHandler):
            pass

        BoundHandler.state = state
        httpd = socketserver.TCPServer(("127.0.0.1", 0), BoundHandler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        try:
            with tempfile.TemporaryDirectory() as td:
                out_dir = Path(td) / "results"
                with sync_playwright() as p:
                    browser = p.chromium.launch(channel="msedge", headless=True)
                    ctx = browser.new_context(viewport={"width": 1400, "height": 900})
                    ctx.add_init_script(core.SAME_TAB_INIT_SCRIPT)
                    page = ctx.new_page()

                    # 1. Personal space with iframe -> read_courses + same-tab navigation
                    core.navigate_and_focus(page, f"http://127.0.0.1:{port}/base")
                    courses = core.read_courses(page)
                    self.assertEqual(len(courses), 1)
                    self.assertEqual(courses[0].title, "人工智能通识教育")

                    core.enter_course_same_tab(page, courses[0].href, lambda _m: None)
                    self.assertEqual(len(ctx.pages), 1)
                    self.assertIn("studentcourse", page.url)

                    core.enter_work_list_from_course(page, lambda _m: None)
                    self.assertEqual(len(ctx.pages), 1)
                    self.assertIn("getAllWork", page.url)
                    list_url = page.url

                    # 2. Verify list reading
                    items = core.read_work_list(page)
                    self.assertEqual([it.title for it in items], ["第二章", "实验一"])

                    # 3. Run full attempt -> verify 100
                    core.open_work_from_list(page, "第二章", lambda _m: None)
                    metrics = core.run_current_attempt(
                        page,
                        "第二章",
                        out_dir,
                        log=lambda _m: None,
                        already_open=True,
                        list_url=list_url,
                    )
                    self.assertTrue(metrics["success"])
                    self.assertEqual(metrics["final_score"], "100")
                    self.assertEqual(len(ctx.pages), 1)
                    self.assertTrue((out_dir / "第二章-report.json").exists())

                    # 4. Also verify clicking target=_blank directly in iframe stays in same tab
                    core.navigate_and_focus(page, f"http://127.0.0.1:{port}/base")
                    frame = next(f for f in page.frames if "courses_frame" in f.url)
                    frame.locator("a.courseName").click()
                    page.wait_for_url("**/studentcourse**", timeout=10000)
                    self.assertEqual(len(ctx.pages), 1)

                    # 5. Clicking any generic target=_blank link inside course also stays in same tab
                    page.locator("#blankLink").click()
                    page.wait_for_url("**/getAllWork**", timeout=10000)
                    self.assertEqual(len(ctx.pages), 1)

                    # 6. <base target="_blank"> also navigates in the same tab
                    core.navigate_and_focus(page, f"http://127.0.0.1:{port}/base_target")
                    page.locator("#baseBlankLink").click()
                    page.wait_for_url("**/getAllWork**", timeout=10000)
                    self.assertEqual(len(ctx.pages), 1)

                    # 7. Delayed async course rendering is detected via wait_seconds
                    core.navigate_and_focus(page, f"http://127.0.0.1:{port}/delayed_base")
                    delayed_courses = core.read_courses(page, wait_seconds=4.0)
                    self.assertEqual([c.title for c in delayed_courses], ["延迟课程"])

                    ctx.close()
                    browser.close()
                return metrics
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_e2e_fail_first_branch(self) -> None:
        m = self._run_with_mock("fail_first")
        self.assertEqual(m["first_pass"]["fully_correct"], 0)

    def test_e2e_pass_80_first_branch(self) -> None:
        m = self._run_with_mock("pass_80_first")
        self.assertEqual(m["first_pass"]["fully_correct"], 0)


class DifferentAccountListTemplateTests(unittest.TestCase):
    """新登录账号的列表按钮模板与“本人已完成可重做”的模板不同。"""

    HTML = """
    <ul>
      <li class="lookLi">
        <div class="titTxt"><a title="第一章 导论">第一章 导论</a></div>
        <span>待做</span>
        <a href="javascript:;" onclick="goHomeWork('11')">开始做作业</a>
        <a href="/mooc-ans/work/viewWork?id=11">查看</a>
      </li>
      <li class="lookLi">
        <div class="titTxt"><a title="第二章 算法">第二章 算法</a></div>
        <span>待做</span>
        <button type="button" class="workBtn" onclick="doHomeWork(12)">去完成</button>
      </li>
      <li class="lookLi">
        <div class="titTxt"><a title="第三章 数据">第三章 数据</a></div>
        <span>已完成 100分</span>
        <a href="/mooc-ans/work/viewWork?id=13" class="viewWork">查看</a>
      </li>
      <li class="lookLi">
        <div class="titTxt"><a title="实验一 环境搭建">实验一 环境搭建</a></div>
        <span>待做</span>
        <a href="javascript:;" onclick="goHomeWork('14')">继续做作业</a>
      </li>
      <li class="lookLi">
        <div class="titTxt"><a title="实验二 报告">实验二 报告</a></div>
        <span>待批阅</span>
        <a href="/mooc-ans/work/viewWork?id=15">查看</a>
      </li>
    </ul>
    """

    def test_rows_without_inspect_task(self) -> None:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page()
            page.set_content(self.HTML)
            rows = page.locator("li.lookLi").evaluate_all(core.LIST_JS)
            picked = []
            for i in range(page.locator("li.lookLi").count()):
                li = page.locator("li.lookLi").nth(i)
                node = core._pick_work_entry(li)
                picked.append(None if node is None else node.inner_text().strip())
            browser.close()

        items = [core.WorkItem(**r) for r in rows]
        self.assertEqual([it.title for it in items], ["第一章 导论", "第二章 算法", "第三章 数据", "实验一 环境搭建", "实验二 报告"])
        self.assertEqual([it.can_open for it in items], [True, True, False, True, False])
        # 入口文案/按钮类型各不相同，但都应点中真正的作答按钮，而不是“查看”
        self.assertEqual(picked, ["开始做作业", "去完成", None, "继续做作业", None])
        self.assertEqual([it.do_entry for it in items], [True, True, False, True, False])
        actionable = [gui.AssistantApp._is_actionable(None, it) for it in items]
        # 待做/有直接作答入口的“实验”章节不再被误杀；只有“查看”的已完成作业与实验报告跳过
        self.assertEqual(actionable, [True, True, False, True, False])
        self.assertEqual(items[0].redo_times, None)


class VisibleCardTemplateTests(unittest.TestCase):
    """2026-12-26 实际遇到的新账号页面：div 卡片 + 绿色“做作业/查看”按钮，没有 li.lookLi 旧按钮。"""

    HTML = """
    <div class="page">
      <div class="workCard">
        <div class="workTitle">AI智能办公实践—文档处理</div>
        <p>开始时间：2026-11-11 13:46</p>
        <p>截止时间：2026-12-25 13:46</p>
        <p>作业状态：待批阅</p>
        <a class="greenBtn" href="/mooc-ans/work/doHomeWorkNew?workId=1"><span>查看</span></a>
      </div>
      <div class="workCard">
        <div class="workTitle">第四章 数据处理</div>
        <p>开始时间：2026-10-12 17:17</p>
        <p>截止时间：2027-02-28 17:18</p>
        <p>作业状态：待做</p>
        <button type="button" class="greenBtn" onclick="location.href='/mooc-ans/work/doHomeWorkNew?workId=2'">做作业</button>
      </div>
      <div class="workCard">
        <div class="workTitle">实验1提交_人工智能大模型实验</div>
        <p>作业状态：待做</p>
        <span class="greenBtn" onclick="location.href='/mooc-ans/work/doHomeWorkNew?workId=3'"><span>做作业</span></span>
      </div>
      <div class="workCard">
        <div class="workTitle">第五章 综合实践</div>
        <p>作业状态：已过期</p>
        <a class="greenBtn" href="javascript:;">查看</a>
      </div>
    </div>
    """

    def test_visible_cards_without_legacy_selectors(self) -> None:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page()
            page.set_content(self.HTML)
            rows = page.evaluate(core.VISIBLE_LIST_JS)
            registry = page.evaluate("() => (window.__xxtWorkEntries || []).map(e => ({title: e.title, label: e.label}))")
            browser.close()

        self.assertEqual(len(rows), 4, rows)
        self.assertEqual(
            [(r["title"], r["status"], r["can_open"], r["do_entry"]) for r in rows],
            [
                ("AI智能办公实践—文档处理", "待批阅", False, False),
                ("第四章 数据处理", "待做", True, True),
                ("实验1提交_人工智能大模型实验", "待做", True, True),
                ("第五章 综合实践", "已过期", False, False),
            ],
        )
        self.assertEqual([r["label"] for r in registry], ["查看", "做作业", "做作业", "查看"])
        items = [core.WorkItem(**r) for r in rows]
        self.assertEqual(
            [gui.AssistantApp._is_actionable(None, it) for it in items],
            [False, True, True, False],
        )
        # 待做项的可点击对象必须是“做作业”，不能是同一卡片内的“查看”
        for row in rows:
            if row["do_entry"]:
                self.assertIn("做作业", row["entry_hint"])


class MockDeepSeekState:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.mode = "correct"


class MockDeepSeekHandler(http.server.BaseHTTPRequestHandler):
    state: MockDeepSeekState

    def log_message(self, fmt: str, *args) -> None:
        pass

    def do_POST(self) -> None:
        n = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(n).decode("utf-8"))
        self.state.requests.append(payload)
        user = payload["messages"][-1]["content"]
        if self.state.mode == "bad_json":
            content = "我觉得答案是B"
        elif "题型：多选题" in user:
            content = json.dumps({"answers": ["C", "A"]})
        elif "题型：判断题" in user:
            content = json.dumps({"answers": "B"})
        else:
            content = json.dumps({"answers": ["B"]})
        body = json.dumps(
            {
                "id": "mock",
                "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 120,
                    "completion_tokens": 12,
                    "total_tokens": 132,
                    "prompt_cache_hit_tokens": 20,
                    "prompt_cache_miss_tokens": 100,
                },
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class DeepSeekUnitTests(unittest.TestCase):
    def test_protect_roundtrip(self) -> None:
        encrypted = ai_engine.protect_secret("sk-unit-test-123456")
        self.assertTrue(encrypted.startswith("dpapi:"))
        self.assertNotIn("sk-unit-test", encrypted)
        self.assertEqual(ai_engine.unprotect_secret(encrypted), "sk-unit-test-123456")
        self.assertEqual(ai_engine.unprotect_secret("garbage"), "")

    def test_parse_answer_json(self) -> None:
        q_single = {"type": "single", "index": 1, "options": [{"key": "A", "text": "x"}, {"key": "B", "text": "y"}]}
        q_multi = {"type": "multi", "index": 2, "options": [{"key": "A"}, {"key": "B"}, {"key": "C"}]}
        self.assertEqual(ai_engine.parse_answer_json('{"answers":["b"]}', q_single), ["B"])
        self.assertEqual(ai_engine.parse_answer_json('```json\n{"answer":"CA"}\n```', q_multi), ["A", "C"])
        with self.assertRaises(ai_engine.AIError):
            ai_engine.parse_answer_json('{"answers":["B","C"]}', q_single)
        with self.assertRaises(ai_engine.AIError):
            ai_engine.parse_answer_json("没有答案", q_single)
        with self.assertRaises(ai_engine.AIError):
            ai_engine.parse_answer_json('{"answers":["Z"]}', q_single)

    def test_cost_estimate(self) -> None:
        usage = {"prompt_cache_hit_tokens": 20, "prompt_cache_miss_tokens": 100, "completion_tokens": 12}
        peak = ai_engine.estimate_cost_cny(usage, "deepseek-flash", datetime(2026, 12, 28, 10, 0))
        idle = ai_engine.estimate_cost_cny(usage, "deepseek-flash", datetime(2026, 12, 26, 20, 0))
        self.assertAlmostEqual(peak, (100 * 2 + 20 * 0.04 + 12 * 8) / 1_000_000, places=9)
        self.assertAlmostEqual(idle, peak / 2, places=9)
        self.assertIsNone(ai_engine.estimate_cost_cny(usage, "unknown-model"))

    def test_client_request_and_error_paths(self) -> None:
        state = MockDeepSeekState()

        class Handler(MockDeepSeekHandler):
            pass

        Handler.state = state
        httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            client = ai_engine.DeepSeekClient(
                api_key="sk-unit-key", base_url=f"http://127.0.0.1:{port}", model="deepseek-flash", thinking=False
            )
            q = {"index": 1, "type": "single", "stem": "单选", "options": [{"key": "A", "text": "a"}, {"key": "B", "text": "b"}]}
            self.assertEqual(client.solve_question(q), ["B"])
            self.assertEqual(client.calls, 1)
            sent = state.requests[0]
            self.assertEqual(sent["model"], "deepseek-flash")
            self.assertEqual(sent["thinking"], {"type": "disabled"})
            self.assertEqual(sent["response_format"], {"type": "json_object"})
            self.assertEqual(sent["temperature"], 0.0)
            self.assertGreater(client.total_cost, 0)

            # 非法 JSON 会重试一次后报错
            state.mode = "bad_json"
            client.format_retries = 1
            with self.assertRaises(ai_engine.AIError):
                client.solve_question(q)
            self.assertEqual(len(state.requests), 3)

            # 空 Key 直接给出可读错误
            with self.assertRaises(ai_engine.AIError) as ctx:
                ai_engine.DeepSeekClient(api_key="").solve_question(q)
            self.assertIn("API Key", str(ctx.exception))
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_legacy_extract_fill_verify(self) -> None:
        html = """
        <div class="TiMu">
          <div class="Zy_TItle">1. 中国的首都是哪里？</div>
          <ul>
            <li><label><input type="radio" name="a1" value="A">A. 上海</label></li>
            <li><label><input type="radio" name="a1" value="B">B. 北京</label></li>
          </ul>
          <input type="hidden" name="answertype1" value="0">
        </div>
        <div class="TiMu">
          <div class="Zy_TItle">2. 以下哪些是编程语言？</div>
          <ul>
            <li><label><input type="checkbox" name="a2" value="A">A. Python</label></li>
            <li><label><input type="checkbox" name="a2" value="B">B. HTML</label></li>
            <li><label><input type="checkbox" name="a2" value="C">C. Java</label></li>
          </ul>
          <input type="hidden" name="answertype2" value="1">
        </div>
        <div class="TiMu">
          <div class="Zy_TItle">3. 地球是方的。</div>
          <label><input type="radio" name="a3" value="true">对</label>
          <label><input type="radio" name="a3" value="false">错</label>
          <input type="hidden" name="answertype3" value="3">
        </div>
        """
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page()
            page.set_content(html)
            frame, qs = ai_engine.extract_questions(page)
            self.assertEqual([q["type"] for q in qs], ["single", "multi", "judge"])
            self.assertEqual(qs[0]["stem"], "1. 中国的首都是哪里？")
            self.assertEqual([o["text"] for o in qs[0]["options"]], ["上海", "北京"])
            self.assertEqual([o["key"] for o in qs[2]["options"]], ["A", "B"])
            answers = {1: ["B"], 2: ["A", "C"], 3: ["B"]}
            ai_engine.fill_answers(frame, qs, answers)
            self.assertEqual(ai_engine.verify_answers(frame, qs, answers), [])
            self.assertTrue(page.locator('input[name="a1"][value="B"]').is_checked())
            self.assertTrue(page.locator('input[name="a2"][value="A"]').is_checked())
            self.assertFalse(page.locator('input[name="a2"][value="B"]').is_checked())
            self.assertTrue(page.locator('input[name="a2"][value="C"]').is_checked())
            self.assertTrue(page.locator('input[name="a3"][value="false"]').is_checked())
            browser.close()

    def test_modern_extract_fill_verify(self) -> None:
        html = """
        <div class="questionLi" typename="多选题" data="101">
          <h3><span class="colorShallow">多选题</span>以下属于浏览器的是？</h3>
          <div class="answerBg"><span class="num_option" data="A">A</span><div class="answer_p">Chrome</div></div>
          <div class="answerBg"><span class="num_option" data="B">B</span><div class="answer_p">Linux</div></div>
          <div class="answerBg"><span class="num_option" data="C">C</span><div class="answer_p">Edge</div></div>
        </div>
        <script>
        document.querySelectorAll('.answerBg').forEach(o => o.addEventListener('click', () => {
          o.classList.toggle('checked'); o.setAttribute('aria-checked', o.classList.contains('checked') ? 'true' : 'false');
        }));
        </script>
        """
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page()
            page.set_content(html)
            frame, qs = ai_engine.extract_questions(page)
            self.assertEqual(len(qs), 1)
            self.assertEqual(qs[0]["ui"], "modern")
            self.assertEqual(qs[0]["type"], "multi")
            self.assertEqual([o["key"] for o in qs[0]["options"]], ["A", "B", "C"])
            answers = {1: ["A", "C"]}
            ai_engine.fill_answers(frame, qs, answers)
            self.assertEqual(ai_engine.verify_answers(frame, qs, answers), [])
            browser.close()


class AIWorkflowE2ETests(unittest.TestCase):
    def test_ai_answers_and_submits_to_100(self) -> None:
        st = MockChaoxingState()

        class BoundHandler(MockHandler):
            pass

        BoundHandler.state = st
        class Handler(MockDeepSeekHandler):
            pass

        ds_state = MockDeepSeekState()
        Handler.state = ds_state
        httpd = socketserver.TCPServer(("127.0.0.1", 0), BoundHandler)
        ds = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        port = httpd.server_address[1]
        ds_port = ds.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        threading.Thread(target=ds.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as td:
                out_dir = Path(td) / "results"
                with sync_playwright() as p:
                    browser = p.chromium.launch(channel="msedge", headless=True)
                    page = browser.new_page()
                    page.goto(f"http://127.0.0.1:{port}/mooc-ans/work/doHomeWorkNew?workId=2")
                    client = ai_engine.DeepSeekClient(
                        api_key="sk-e2e", base_url=f"http://127.0.0.1:{ds_port}", model="deepseek-flash"
                    )
                    logs: list[str] = []
                    metrics = core.run_ai_attempt(page, "第二章", out_dir, client, log=logs.append)
                    self.assertTrue(metrics["success"])
                    self.assertEqual(metrics["final_score"], "100")
                    self.assertEqual(metrics["answers"], {"1": ["B"], "2": ["A", "C"], "3": ["B"]})
                    self.assertEqual(metrics["ai_calls"], 3)
                    self.assertGreater(metrics["ai_cost_cny"], 0)
                    self.assertEqual(st.attempt_num, 1)
                    self.assertEqual(len(ds_state.requests), 3)
                    self.assertTrue(any("识别到 3 道题" in m for m in logs))
                    self.assertTrue((out_dir / "第二章-AI-report.json").exists())
                    report = json.loads((out_dir / "第二章-AI-report.json").read_text(encoding="utf-8"))
                    self.assertEqual(report["model"], "deepseek-flash")
                    self.assertNotIn("sk-e2e", json.dumps(report))
                    browser.close()
        finally:
            httpd.shutdown()
            httpd.server_close()
            ds.shutdown()
            ds.server_close()

    def test_click_accepts_native_confirm_dialog(self) -> None:
        """学习通“做作业”可能弹出原生 confirm；Playwright 默认会取消导致页面不动。"""
        st = MockChaoxingState()

        class BoundHandler(MockHandler):
            pass

        BoundHandler.state = st
        httpd = socketserver.TCPServer(("127.0.0.1", 0), BoundHandler)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(channel="msedge", headless=True)
                page = browser.new_page()
                page.goto(f"http://127.0.0.1:{port}/mooc-ans/work/getAllWork?courseId=1&classId=2")
                page.evaluate(
                    """() => {
                        document.querySelectorAll('a.inspectTask').forEach(a => {
                            const href = a.getAttribute('href');
                            a.setAttribute('href', 'javascript:;');
                            a.onclick = () => { if (confirm('确定要开始做作业吗？')) { location.href = href; } };
                        });
                    }"""
                )
                logs: list[str] = []
                target = core.open_work_from_list(page, "第二章", logs.append)
                self.assertIn("doHomeWorkNew", target.url)
                self.assertEqual(target.locator(".TiMu").count(), 3)
                self.assertTrue(any("确定要开始做作业吗" in m for m in logs), logs)
                self.assertTrue(any("已确认网页弹窗" in m for m in logs), logs)
                browser.close()
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_failure_diagnostics_written(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_temp = os.environ.get("TEMP")
            os.environ["TEMP"] = td
            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(channel="msedge", headless=True)
                    page = browser.new_page()
                    page.set_content('<html><body><div>作业列表</div></body></html>')
                    with self.assertRaises(core.WorkflowError) as ctx:
                        core._wait_for_attempt_after_click(page, "测试章节", lambda _m: None, seconds=1, dialogs=["alert:测试弹窗"])
                    self.assertIn("诊断文件", str(ctx.exception))
                    latest = Path(td) / "xxt-diagnostics" / "latest.json"
                    self.assertTrue(latest.exists())
                    data = json.loads(latest.read_text(encoding="utf-8"))
                    self.assertEqual(data["dialogs"], ["alert:测试弹窗"])
                    self.assertTrue((latest.parent / "latest.html").exists())
                    browser.close()
            finally:
                if old_temp is not None:
                    os.environ["TEMP"] = old_temp

    def test_wait_for_attempt_error_page_retry_and_message(self) -> None:
        class _FakeLocator:
            def __init__(self, text: str = "", count_val: int = 0) -> None:
                self._text = text
                self._count = count_val

            def inner_text(self, timeout: int = 0) -> str:
                return self._text

            def count(self) -> int:
                return self._count

            def is_visible(self) -> bool:
                return False

        class _FakeContext:
            def __init__(self, pages: list) -> None:
                self.pages = pages

        class _FakePage:
            def __init__(self, recover_after: int | None, error_text: str) -> None:
                self.url = "chrome-error://chromewebdata/"
                self.recover_after = recover_after
                self.error_text = error_text
                self.reloads = 0
                self.context = _FakeContext([self])

            def is_closed(self) -> bool:
                return False

            def locator(self, sel: str) -> _FakeLocator:
                if sel == "body":
                    return _FakeLocator(self.error_text)
                if sel == ".TiMu, .questionLi":
                    return _FakeLocator(count_val=1 if core.is_attempt_page(self.url) else 0)
                return _FakeLocator(count_val=0)

            def wait_for_timeout(self, ms: int) -> None:
                pass

            def reload(self, wait_until: str = "domcontentloaded", timeout: int = 15000) -> None:
                self.reloads += 1
                if self.recover_after is not None and self.reloads >= self.recover_after:
                    self.url = "https://mooc1-2.chaoxing.com/work/doHomeWorkNew?workId=1"

            def title(self) -> str:
                return "mooc1-2.chaoxing.com"

            def content(self) -> str:
                return f"<html><body>{self.error_text}</body></html>"

            def evaluate(self, _script: str):
                return []

            def screenshot(self, **_kwargs) -> None:
                pass

        # 1) Transient ERR_NETWORK_CHANGED recovers on reload -> returns attempt page
        logs: list[str] = []
        recovering = _FakePage(recover_after=1, error_text="连接已中断\n检测到网络更改。\nERR_NETWORK_CHANGED")
        res = core._wait_for_attempt_after_click(recovering, "第四章", logs.append, seconds=5, max_error_reloads=2)
        self.assertIs(res, recovering)
        self.assertEqual(recovering.reloads, 1)
        self.assertTrue(any("自动刷新重试" in m and "ERR_NETWORK_CHANGED" in m for m in logs), logs)

        # 2) Exhausted retries -> raises clear ERR_NETWORK_CHANGED error with retry count & diagnostics
        with tempfile.TemporaryDirectory() as td:
            old_temp = os.environ.get("TEMP")
            os.environ["TEMP"] = td
            try:
                logs2: list[str] = []
                failing = _FakePage(recover_after=None, error_text="连接已中断\nERR_NETWORK_CHANGED")
                with self.assertRaises(core.WorkflowError) as ctx:
                    core._wait_for_attempt_after_click(failing, "第四章", logs2.append, seconds=5, max_error_reloads=2)
                msg = str(ctx.exception)
                self.assertEqual(failing.reloads, 2)
                self.assertIn("ERR_NETWORK_CHANGED", msg)
                self.assertIn("已自动刷新重试 2 次", msg)
                self.assertIn("诊断文件", msg)
                self.assertNotIn("是否已截止", msg)
                self.assertTrue((Path(td) / "xxt-diagnostics" / "latest.json").exists())

                # 3) Non-transient error fails fast without wasting reloads
                non_transient = _FakePage(recover_after=None, error_text="ERR_NAME_NOT_RESOLVED")
                with self.assertRaises(core.WorkflowError) as ctx2:
                    core._wait_for_attempt_after_click(non_transient, "第四章", lambda _m: None, seconds=5, max_error_reloads=2)
                self.assertEqual(non_transient.reloads, 0)
                self.assertIn("DNS", str(ctx2.exception))
            finally:
                if old_temp is not None:
                    os.environ["TEMP"] = old_temp


if __name__ == "__main__":
    unittest.main(verbosity=2)
