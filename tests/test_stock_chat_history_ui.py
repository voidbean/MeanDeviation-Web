"""个股追问浏览器回归（本机 Chrome）：uv run --with playwright python tests/test_stock_chat_history_ui.py"""
import json
import unittest
from importlib.util import find_spec
from pathlib import Path

from jinja2 import Environment, FileSystemLoader


def sse(event, **data):
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@unittest.skipUnless(find_spec("playwright"), "浏览器回归需要 Playwright 和本机 Chrome")
class StockChatHistoryTests(unittest.TestCase):
    def test_followups_keep_their_own_replies(self):
        from playwright.sync_api import expect, sync_playwright

        templates = Path(__file__).resolve().parents[1] / "templates"
        html = Environment(loader=FileSystemLoader(templates), autoescape=True).get_template("index.html").render(
            result=dict(code="600000", cost_price=0, quantity=0, stage_high=0, stage_low=0, max_price=0)
        )
        done = sse("done", session_id="test-session")
        replies = {
            "第一问": sse("token", text="第一轮") + sse("token", text="回答") + done,
            "第二问": sse("progress", msg="查询中") + sse("token", text="第二轮回答") + done,
            "第三问": sse("error", msg="会话已过期"),
        }
        with sync_playwright() as pw, pw.chromium.launch(channel="chrome") as browser:
            page = browser.new_page()
            page.route("**/*", lambda route: route.abort())  # 不访问 CDN、行情或模型
            page.route("http://stock.test/", lambda r: r.fulfill(content_type="text/html; charset=utf-8", body=html))
            page.route("**/ai_stream?*", lambda r: r.fulfill(
                content_type="text/event-stream", body=sse("token", text="初始分析") + done
            ))
            page.route("**/ai_chat", lambda r: r.fulfill(
                content_type="text/event-stream", body=replies[r.request.post_data_json["message"]]
            ))
            page.add_init_script("window.marked = {parse: text => '<p>' + text + '</p>'};")
            page.goto("http://stock.test/")
            page.locator("#ai-btn").click()

            chat_input = page.locator("#ai-chat-input")
            send = page.locator("#ai-chat-send")
            history = []
            for question, answer in (("第一问", "第一轮回答"), ("第二问", "第二轮回答"), ("第三问", "会话已过期")):
                chat_input.fill(question)
                if not history:
                    send.click()
                else:
                    chat_input.press("Enter")
                expect(send).to_be_enabled()
                history.extend([question, answer])
                expect(page.locator("#ai-chat-history > *")).to_have_text(history)
            expect(page.locator("#ai-stream-result")).to_have_text("初始分析")


if __name__ == "__main__":
    unittest.main()
