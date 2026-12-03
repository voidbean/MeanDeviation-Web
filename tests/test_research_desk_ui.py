"""研究工作台模板与交互回归；浏览器部分使用本机 Chrome，不访问外部服务。"""
import unittest
from importlib.util import find_spec
from pathlib import Path
from urllib.parse import parse_qs

from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader


TEMPLATES = Environment(loader=FileSystemLoader(Path(__file__).resolve().parents[1] / "templates"), autoescape=True)


def render(page, **context):
    return TEMPLATES.get_template(page + ".html").render(**context)


class ResearchDeskTemplatesTests(unittest.TestCase):
    def test_navigation_preserves_entry_points_and_marks_current_section(self):
        links = ["/", "/batch", "/sector", "/review", "/limit-down"]
        pages = [
            ("index", "个股分析", "/", {}),
            ("batch", "自选盯盘", "/batch", {"available_cash": 0, "batch_results": None}),
            ("sector", "板块轮动", "/sector", {}),
            ("review", "交易复盘", "/review", {"trades": [], "imported": None}),
            ("limit_down", "双跌停盘后日报", "/limit-down", {"entry": None, "dates": []}),
            ("ma55_report", "55 战法盘后扫描", "/limit-down", {"entry": None, "dates": []}),
            ("profile_preview", "个人画像更新预览", "/review", {"new_profile": "新版"}),
            ("profile_confirm_result", "个人画像更新结果", "/review", {"success": False}),
        ]
        for template, title, active, context in pages:
            with self.subTest(page=template):
                doc = BeautifulSoup(render(template, **context), "html.parser")
                self.assertEqual([h.get_text(strip=True) for h in doc.select("main h1")], [title])
                self.assertEqual([a["href"] for a in doc.select("nav[aria-label=主导航] a")], links)
                selected = doc.select("nav[aria-label=主导航] [aria-current]")
                self.assertEqual([(a["href"], a["aria-current"]) for a in selected],
                                 [(active, "location" if template.startswith("profile") or template=="ma55_report" else "page")])
                ids = [el["id"] for el in doc.select("[id]")]
                self.assertEqual(len(set(ids)), len(ids))

    def test_next_and_today_plans_remain_separate_post_actions(self):
        html = render("batch", available_cash=0, batch_results=[], watch_plans=[{"status": "draft"}],
                      today_plans=[{"status": "draft"}], plan_date="2026-12-04", today_date="2026-12-03")
        doc = BeautifulSoup(html, "html.parser")
        for route, field, values in [("generate", "target", ["today", "next"]),
                                     ("activate", "trade_date", ["2026-12-03", "2026-12-04"])]:
            inputs = doc.select(f'form[action="/watch_plans/{route}"][method="post"] input[name="{field}"]')
            self.assertCountEqual([el["value"] for el in inputs], values)
        self.assertIn("暂无自选股分析数据", doc.main.get_text())


@unittest.skipUnless(find_spec("playwright"), "浏览器回归需要 Playwright 和本机 Chrome")
class ResearchDeskInteractionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright

        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch(channel="chrome")
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 360, "height": 800})
        self.addCleanup(self.page.context.close)
        self.page.route("**/*", lambda r: r.abort())

    def open(self, template, **context):
        html = render(template, **context)
        self.page.route("http://desk.test/", lambda r: r.fulfill(content_type="text/html; charset=utf-8", body=html))
        self.page.goto("http://desk.test/")

    def test_report_on_mobile_shows_evidence_and_links_without_widening_page(self):
        from playwright.sync_api import expect

        stock = dict(code="002548.SZ", name="样本", industry="农业", vol1=300, vol2=100, ratio=1/3,
                     shrinking=True, median5=None, opens=None, low2=9, close2=9.3, close1=10,
                     limit1=10, limit2=9)
        report = dict(complete=True, total=8, checked=7, excluded=1, missing=0, previous="20261201",
                      reasons={}, issues=[], new=[], continued=[], rebound=[stock], uncertain=[])
        self.open("limit_down", dates=["2026-12-02"], selected="2026-12-02", entry=dict(
            report=report, trade_date="2026-12-02", last_attempt="2026-12-02 17:05:04", last_slot="17:05"))
        page = self.page
        expect(page.get_by_role("heading", name="再次触板后回升")).to_be_visible()
        expect(page.get_by_role("row", name="样本", exact=False)).to_contain_text("常态量待核")
        expect(page.get_by_label("查看交易日")).to_have_value("2026-12-02")
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        page.locator("details > summary").click()
        expect(page.get_by_role("link", name="2026-12-02")).to_have_attribute("href", "/limit-down?day=2026-12-02")

    def test_manual_report_button_posts_today_independently_of_history_picker(self):
        self.open("limit_down", dates=["2026-12-01"], selected="2026-12-01", entry=None)
        page = self.page
        form = page.get_by_role("button", name="生成／补查今日日报")
        self.assertEqual(form.locator("xpath=..").get_attribute("method"), "post")
        page.route("**/limit-down/run-today", lambda r: r.fulfill(content_type="text/html", body="ok"))
        with page.expect_request("**/limit-down/run-today") as sent:
            form.click()
        self.assertEqual(sent.value.method, "POST")
        self.assertFalse(sent.value.post_data)

    def test_ma55_report_mobile_distinguishes_partial_coverage_and_confirmation(self):
        from playwright.sync_api import expect

        s = dict(name="主板样本",code="600000.SH",close=10,ma_day=10,ma60=9.9,ma15=9.8,
                 states={"60min":"等待新突破","15min":"等待新突破"}, reasons=["60分钟波段 11:00 确认"])
        self.open("ma55_report", selected="2026-12-03", dates=["2026-12-03"], scope_label="沪深主板", max_picks=5,
                  entry=dict(day="2026-12-03",stamp="12-03 20:30",state="running",total=100,
                             counts={"checked":1,"todo":99},scope={"创业板":200},issues=[],
                             groups={"confirmed":[s],"pending_setup":[],"near":[]}))
        expect(self.page.get_by_role("row",name="主板样本",exact=False)).to_contain_text("11:00 确认")
        expect(self.page.get_by_role("link",name="双跌停日报")).to_have_attribute("href","/limit-down")
        expect(self.page.get_by_text("尚未扫描",exact=True)).to_be_visible()
        self.assertEqual(self.page.locator("form[method=post]").count(), 1)
        expect(self.page.locator("form[method=post]")).to_have_attribute("action", "/ma55-report/analyze")
        expect(self.page.get_by_role("button", name="开始分析")).to_be_disabled()
        self.assertTrue(self.page.evaluate("document.documentElement.scrollWidth <= innerWidth"))

    def test_ma55_cross_group_picks_submit_only_chosen_codes_and_the_displayed_day(self):
        from playwright.sync_api import expect

        page, day = self.page, "2026-12-03"
        rows = [dict(code=f"60000{i}.SH", name=f"样本{i}", close=10, ma_day=9, ma60=10, ma15=9,
                     states={"60min":"等确认","15min":"等确认"}, reasons=[]) for i in range(6)]
        posts = []
        page.on("request", lambda r: posts.append(r) if r.method == "POST" else None)
        self.open("ma55_report", selected=day, dates=[day], max_picks=5, entry=dict(
            day=day, state="complete", total=6, counts={"checked":6}, scope={}, issues=[],
            groups={"confirmed":rows[:2], "pending_setup":rows[2:4], "near":rows[4:]}))
        boxes, submit = page.get_by_role("checkbox"), page.get_by_role("button", name="开始分析")
        expect(submit).to_be_disabled()
        for i in range(5):
            boxes.nth(i).check()
        expect(boxes.nth(5)).to_be_disabled()
        for i in (0, 2, 3):
            boxes.nth(i).uncheck()
        expect(boxes.nth(5)).to_be_enabled()
        expect(page.get_by_text("已选 2 / 5")).to_be_visible()
        page.locator("#scan-date").fill("2026-12-01")  # date picker edits have not loaded a different report
        self.assertEqual(posts, [])
        page.route("**/ma55-report/analyze", lambda r: r.fulfill(content_type="text/html", body="ok"))
        with page.expect_request("**/ma55-report/analyze"):
            submit.click()
        self.assertEqual(len(posts), 1)
        self.assertEqual(parse_qs(posts[0].post_data), {"day":[day], "codes":[rows[i]["code"] for i in (1, 4)]})

    def test_watchlist_filter_and_keyboard_sort_keep_stock_targets(self):
        from playwright.sync_api import expect

        stocks = [
            dict(code="000001", name="甲", current_price=12, advice_class="warning", signal="止盈"),
            dict(code="000002", name="乙", current_price=18, advice_class="secondary", signal="观察"),
        ]
        self.open("batch", available_cash=100, batch_results=stocks, watch_map={"000002": True})
        page = self.page
        page.get_by_role("button", name="黄金坑/动态止盈").click()
        rows = page.locator("#batch-tbody tr:visible")
        expect(rows).to_have_count(1)
        expect(rows).to_have_attribute("data-code", "000001")
        expect(page.locator("#sf-warning")).to_have_attribute("aria-pressed", "true")
        page.locator("#sf-all").click()
        sort = page.get_by_role("button", name="现价", exact=True)
        sort.press("Enter")
        expect(rows.first).to_have_attribute("data-code", "000002")
        expect(page.locator('th[aria-sort="descending"]')).to_contain_text("现价")
        expect(rows.first.get_by_role("checkbox")).to_be_checked()
        sort.press("Enter")
        expect(rows.first).to_have_attribute("data-code", "000001")
        expect(rows.first.locator('form[action="/analyze"][method="post"] [name="stock_code"]')).to_have_value("000001")
        self.assertTrue(page.locator("#batch-table").evaluate("t => t.parentElement.scrollWidth > t.parentElement.clientWidth"))
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))

    def test_tag_and_older_queries_remain_accessible(self):
        from playwright.sync_api import expect

        tag = "A'类"
        stocks = [dict(code="000001", name="甲", tag=tag), dict(code="000002", name="乙", tag="其他")]
        self.open("index", common_stocks=stocks, query_history=[dict(code=f"{i:06}") for i in range(1, 7)])
        page = self.page
        group = page.get_by_role("group", name="按行业筛选")
        group.get_by_role("button", name=tag, exact=True).click()
        expect(page.locator("#common-stocks-tbody tr:visible")).to_have_count(1)
        expect(group.get_by_role("button", name=tag)).to_have_attribute("aria-pressed", "true")
        group.get_by_role("button", name="全部").click()
        expect(page.locator("#common-stocks-tbody tr:visible")).to_have_count(2)
        history = page.get_by_role("button", name="再次查询")
        expect(history).to_have_count(3)
        page.locator("details > summary", has_text="更早的").press("Enter")
        expect(history).to_have_count(6)

    def test_profile_writes_original_markdown_only_on_confirmation(self):
        profile = '## 记录\n\n- 保留 **强调**、"双引号" 和 A & B'
        self.open("profile_preview", new_profile=profile, current_profile="旧版", change_summary="新增记录")
        page = self.page
        self.assertEqual(page.locator("#new-profile-content").text_content(), profile)  # 无 CDN 时可读
        self.assertEqual(page.get_by_role("link", name="放弃，不做修改").get_attribute("href"), "/review")
        page.route("**/review/confirm_profile", lambda r: r.fulfill(content_type="text/html", body="ok"))
        with page.expect_request("**/review/confirm_profile") as posted:
            page.get_by_role("button", name="确认写入个人画像").click()
        self.assertEqual(posted.value.method, "POST")
        # HTML 原生表单在传输时使用 CRLF；提交的是 Markdown，不是排版后的 innerText/HTML。
        self.assertEqual(parse_qs(posted.value.post_data), {"new_profile": [profile.replace("\n", "\r\n")]})

    def test_stored_review_reopens_in_one_note_without_changing_stage_result(self):
        from playwright.sync_api import expect

        trades = [dict(id=i, code=f"{i:06}", name=f"股票{i}", trade_time="2026-12-03 10:30",
                       price=10, volume=1, review_result=note) for i, note in [(1, "第一笔"), (2, "第二笔")]]
        self.open("review", trades=trades, imported=None, stage_result="阶段笔记")
        card = self.page.locator("#review-result-card")
        expect(card).to_be_hidden()
        for i in [1, 2]:
            self.page.locator(f"#trade-row-{i}").get_by_role("button", name="查看").click()
            expect(card).to_be_visible()
            expect(card.locator("#review-result-content")).to_have_text(trades[i - 1]["review_result"])
            card.get_by_role("button", name="收起单笔复盘").click()
            expect(card).to_be_hidden()
        expect(self.page.locator("#stage-result-content")).to_have_text("阶段笔记")


if __name__ == "__main__":
    unittest.main()
