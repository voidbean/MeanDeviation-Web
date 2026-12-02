"""个股研究笔记浏览器回归（本机 Chrome）：uv run --with playwright python tests/test_stock_chat_history_ui.py"""
import json
import unittest
from importlib.util import find_spec
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from jinja2 import Environment, FileSystemLoader


def sse(event, **data):
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@unittest.skipUnless(find_spec("playwright"), "浏览器回归需要 Playwright 和本机 Chrome")
class StockChatHistoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright

        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch(channel="chrome")
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page()
        self.addCleanup(self.page.context.close)

    def open_note(self, **context):
        templates = Path(__file__).resolve().parents[1] / "templates"
        html = Environment(loader=FileSystemLoader(templates), autoescape=True).get_template("index.html").render(
            result=dict(code="600000", name="示例股份", cost_price=0, quantity=0, stage_high=0, stage_low=0, max_price=0),
            **context,
        )
        self.page.route("**/*", lambda r: r.abort())  # 离线；同时覆盖 Markdown CDN 不可用时的纯文本回退
        self.page.route("http://stock.test/", lambda r: r.fulfill(content_type="text/html; charset=utf-8", body=html))
        self.page.route("**/ai_stream?*", lambda r: r.fulfill(
            content_type="text/event-stream", body=sse("token", text="初始分析") + sse("done", session_id="session")
        ))
        self.page.goto("http://stock.test/")

    def test_followups_keep_their_own_replies(self):
        from playwright.sync_api import expect

        self.open_note()
        page = self.page
        done = sse("done", session_id="session")
        replies = {
            "第一问": sse("token", text="第一轮") + sse("token", text="回答") + done,
            "第二问": sse("progress", msg="查询中") + sse("token", text="第二轮回答") + done,
            "第三问": sse("error", msg="会话已过期"),
        }
        page.route("**/ai_chat", lambda r: r.fulfill(content_type="text/event-stream", body=replies[r.request.post_data_json["message"]]))
        page.locator("#ai-btn").click()
        turns = page.locator("#ai-chat-history > details")
        send = page.locator("#ai-chat-send")
        for index, question in enumerate(replies):
            chat_input = page.locator("#ai-chat-input")
            chat_input.fill(question)
            if index:
                chat_input.press("Enter")
            else:
                send.click()
            expect(send).to_be_enabled()
            expect(turns).to_have_count(index + 1)

        expect(turns.locator(".note-index")).to_have_text(["追问 01", "追问 02", "追问 03"])
        expect(turns.locator(".note-title")).to_have_text(list(replies))
        expect(turns.locator(".note-prose")).to_have_text(["第一轮回答", "第二轮回答", ""])
        expect(turns.last.get_by_role("status")).to_have_text("会话已过期")
        expect(page.locator("#ai-stream-result")).to_have_text("初始分析")
        turns.first.locator("summary").click()
        expect(turns.first.locator(".note-prose")).to_be_hidden()
        expect(turns.nth(1).locator(".note-prose")).to_be_visible()
        turns.first.locator("summary").press("Enter")
        expect(turns.first.locator(".note-prose")).to_be_visible()

        page.locator("#ai-settings > summary").click()
        page.locator("#ai-btn").click()
        expect(send).to_be_visible()
        expect(turns).to_have_count(0)

    def test_mobile_long_stream_stays_on_page_and_keeps_partial_answer_on_disconnect(self):
        from playwright.sync_api import expect

        page = self.page
        page.set_viewport_size({"width": 360, "height": 780})
        self.open_note()
        page.locator("#ai-btn").click()
        page.evaluate("""() => {
            const fetch = window.fetch;
            window.fetch = (url, opts) => url === '/ai_chat'
                ? Promise.resolve(new Response(new ReadableStream({start(c) {window.reply = c;}})))
                : fetch(url, opts);
        }""")
        chat_input = page.locator("#ai-chat-input")
        chat_input.fill("继续")
        chat_input.dispatch_event("keydown", {"key": "Enter", "isComposing": True})
        chat_input.press("Shift+Enter")
        self.assertIn("\n", chat_input.input_value())
        turns = page.locator("#ai-chat-history > details")
        expect(turns).to_have_count(0)
        chat_input.press("Enter")
        expect(page.locator("#ai-chat-send")).to_be_disabled()
        expect(turns.get_by_role("status")).to_be_visible()

        def chunk(value):
            page.evaluate("v => window.reply.enqueue(new TextEncoder().encode(v))", value)

        chunk("event: progress\n")
        chunk('data: {"msg": "核对数据中"}\n\n')
        expect(turns.get_by_role("status")).to_have_text("核对数据中")
        answer = "已收到的内容 " * 180 + "<b>未完</b>"
        chunk(sse("token", text=answer))
        page.evaluate("window.reply.close()")
        expect(turns.locator(".note-prose")).to_have_text(answer)
        expect(turns.locator(".note-prose b")).to_have_count(0)
        expect(turns.get_by_role("status")).to_contain_text("连接中断")
        expect(page.locator("#ai-chat-send")).to_be_enabled()
        height, scroll_height = page.locator("#ai-chat-history").evaluate("el => [el.clientHeight, el.scrollHeight]")
        self.assertGreater(height, 400)
        self.assertEqual(height, scroll_height)
        self.assertTrue(page.locator("#stock-ai-note").evaluate("el => el.scrollWidth <= el.clientWidth"))

    def test_static_report_can_start_a_fresh_followup_session(self):
        from playwright.sync_api import expect

        self.open_note(ai_analysis="已保存的分析", ai_provider="测试模型")
        page = self.page
        expect(page.locator("#ai-stream-result")).to_have_text("已保存的分析")
        expect(page.locator("#ai-chat-area")).to_be_hidden()
        page.locator("#ai-settings > summary").click()
        page.locator("label[for=mode-nextday]").click()
        page.locator("#user-hint").fill("关注量价变化")
        with page.expect_request("**/ai_stream?*") as request:
            page.locator("#ai-btn").click()
        self.assertEqual(parse_qs(urlsplit(request.value.url).query), {
            "stock_code": ["600000"], "ai_mode": ["next_day"], "user_hint": ["关注量价变化"],
        })
        expect(page.locator("#ai-stream-title")).to_have_text("盘后 · 明日操作计划")
        expect(page.locator("#ai-stream-result")).to_have_text("初始分析")
        expect(page.locator("#ai-chat-input")).to_be_visible()

    def test_initial_error_stays_in_the_report_and_allows_retry(self):
        from playwright.sync_api import expect

        self.open_note()
        page = self.page
        page.route("**/ai_stream?*", lambda r: r.fulfill(
            content_type="text/event-stream", body=sse("error", msg="行情暂不可用")
        ), times=1)
        page.locator("#ai-btn").click()
        expect(page.locator("#ai-progress-msg")).to_have_text("行情暂不可用")
        expect(page.locator("#ai-chat-area")).to_be_hidden()
        page.locator("#ai-settings > summary").click()
        page.get_by_role("button", name="重新分析").click()
        expect(page.locator("#ai-chat-input")).to_be_visible()
        expect(page.locator("#ai-progress-msg")).to_be_hidden()


if __name__ == "__main__":
    unittest.main()
