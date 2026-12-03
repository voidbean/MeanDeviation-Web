"""Selection → request-local Agent → dated results, without live models, market data or the user's DB."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from core import ma55_reports as reports, ma55_reviews as archive
from routes.ma55_report import register
from services import ma55_review as agent


DAY, LATER = "2026-12-02", "2026-12-03"
A, B, C, OUT, BROKEN = "600000.SH", "000001.SZ", "600002.SH", "600003.SH", "600004.SH"


class ReviewFlowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "scan.db"
        with reports.writer(self.path) as con:
            for day in (DAY, LATER):
                reports.start(con, day, ("main",), 1)
                reports.freeze(con, day, [], {}, [(c, "样本" + c[:6], 10, "") for c in (A, B, C, OUT, BROKEN)], 2)
                base = dict(as_of=day+" 15:00:00", close=10, ma_day=9., ma60=10, ma15=9.7, gap=0,
                            states={"60min":"等待新突破", "15min":"等待新突破"}, reasons=["归档理由"+day])
                for code, group in ((A,"confirmed"), (B,"near"), (C,"pending_setup"), (BROKEN,"near")):
                    item = dict(base, group=group)
                    if code == A:
                        item["evidence"] = {"signals":[{"basis":"60min", "evidence":{"time":day+" 11:00:00"}}],
                                            "recent_bars":{"60min":[{"time":day+" 15:00:00"}]}}
                    if code == BROKEN:
                        item["as_of"] = "2026-12-20 15:00:00"
                    reports.checkpoint(con, day, code, "checked", "", item, {"tip":"最新滚动缓存"+day}, 3)
                reports.checkpoint(con, day, OUT, "checked", "", None, None, 3)
        app = FastAPI()
        register(app, Jinja2Templates(directory=str(Path(__file__).resolve().parents[1] / "templates")))
        self.client = TestClient(app, follow_redirects=False)
        self.addCleanup(self.client.close)
        self.calls = []
        self.model = self.enter_patch(patch.object(agent.ai, "call_ai_model_with_tools", side_effect=self.fake_model))
        self.enter_patch(patch.object(reports, "db_path", return_value=self.path))
        self.enter_patch(patch.object(agent.config, "AI_PROVIDER", "openai"))

    def enter_patch(self, p):
        mocked = p.start()
        self.addCleanup(p.stop)
        return mocked

    def fake_model(self, system, user, *, toolset, provider):
        self.assertEqual(provider, "openai")
        self.assertEqual([t["name"] for t in toolset.definitions], [agent.TOOL])
        self.assertIn("60 分钟波段", system)
        code = next(c for c in (A, B, C) if c in user)
        self.assertEqual(sum(c in user for c in (A, B, C)), 1)
        for name, args in (("get_moneyflow", {"ts_code":code}),
                           (agent.TOOL, {"ts_code":OUT}), (agent.TOOL, {"ts_code":code, "day":LATER})):
            self.assertIn("error", json.loads(toolset.execute(name, args)))
        payload = json.loads(toolset.execute(agent.TOOL, {"ts_code":code}))
        self.calls.append(payload)
        return f"复核正文 {code}：<script>alert(17)</script>"

    def post(self, codes, day=DAY, **kwargs):
        return self.client.post("/ma55-report/analyze", data={"day":day, "codes":codes}, **kwargs)

    def states(self):
        return {r["code"]: r["state"] for r in archive.results(self.path, DAY)}

    def test_get_and_invalid_posts_never_create_jobs_or_call_the_model(self):
        for url in ("/ma55-report?day="+DAY, "/ma55-report/reviews?day="+DAY):
            self.assertEqual(self.client.get(url).status_code, 200)
        for codes in ([], [A, OUT], [BROKEN], [A, A], [A, "000001"], [A, B, C, OUT, BROKEN, "600005.SH"]):
            with self.subTest(codes=codes):
                self.assertEqual(self.post(codes).status_code, 422)
        self.assertEqual(self.post([A], "2026-12-01").status_code, 422)
        for headers in ({"Origin":"https://external.invalid"}, {"Sec-Fetch-Site":"cross-site"},
                        {"Sec-Fetch-Site":"same-site"}):
            self.assertEqual(self.post([A], headers=headers).status_code, 403)
        with archive.connect(self.path) as con:
            self.assertIsNone(con.execute("SELECT 1 FROM sqlite_master WHERE name='agent_reviews'").fetchone())
        self.model.assert_not_called()

    def test_selected_only_dated_evidence_legacy_coverage_and_reopen_without_rebilling(self):
        result = self.post([B, A])
        self.assertEqual(result.status_code, 303)
        self.assertEqual([p["summary"]["code"] for p in self.calls], [B, A])
        legacy, current = self.calls
        self.assertIsNone(legacy["evidence"])
        self.assertIn("旧日报仅存摘要", legacy["coverage"])
        self.assertEqual(current["evidence"]["recent_bars"]["60min"][0]["time"], DAY+" 15:00:00")
        for p in self.calls:
            self.assertEqual(p["summary"]["as_of"], DAY+" 15:00:00")
            self.assertNotIn(LATER, json.dumps(p, ensure_ascii=False))
            self.assertNotIn("最新滚动缓存", json.dumps(p, ensure_ascii=False))
        self.assertEqual(self.states(), {A:"done", B:"done"})
        page = self.client.get(result.headers["location"])
        self.assertEqual(page.status_code, 200)
        self.assertIn("旧日报只有收盘均线", page.text)
        self.assertIn("本期冻结的日线背景", page.text)
        self.assertIn("复核正文", page.text)
        self.assertNotIn("<script>alert(17)", page.text)
        self.client.get(result.headers["location"])
        self.post([A])
        self.assertEqual(self.model.call_count, 2)
        self.post([A], LATER)
        self.assertEqual(self.calls[-1]["summary"]["as_of"], LATER+" 15:00:00")
        self.assertEqual(self.model.call_count, 3)

    def test_failure_is_per_stock_retry_only_failed_and_require_evidence(self):
        def fail_first(system, user, **kw):
            if A in user:
                raise ValueError("sensitive-provider-detail")
            return self.fake_model(system, user, **kw)
        self.model.side_effect = fail_first
        result = self.post([A, B])
        self.assertEqual(self.states(), {A:"failed", B:"done"})
        page = self.client.get(result.headers["location"]).text
        self.assertNotIn("sensitive-provider-detail", page)
        self.assertIn("重试 " + A, page)
        self.assertNotIn("重试 " + B, page)
        self.model.side_effect = lambda *a, **kw: "未读工具的猜测"
        self.post([A, B])
        self.assertEqual(self.states()[A], "failed")
        self.assertNotIn("未读工具的猜测", self.client.get(result.headers["location"]).text)
        self.model.side_effect = self.fake_model
        self.post([A, B])
        self.assertEqual([p["summary"]["code"] for p in self.calls], [B, A])
        self.assertEqual(self.states(), {A:"done", B:"done"})

    def test_inflight_dedup_separate_scan_lock_and_restart_require_manual_post(self):
        tasks = []
        def enqueue(*task):
            tasks.append(task)
        with reports.exclusive(self.path) as scan_lock:
            self.assertTrue(scan_lock)
            agent.submit(self.path, DAY, [A, B], enqueue)
            fn, lock, *args = tasks[0]
            self.addCleanup(lock.close)
            self.assertTrue(archive.running(self.path))
            agent.submit(self.path, DAY, [A], enqueue)
            self.assertEqual(len(tasks), 1)
            self.assertEqual(self.post([C]).status_code, 409)
            self.assertIn("排队或分析中", self.client.get("/ma55-report/reviews?day="+DAY).text)
            self.model.assert_not_called()
            lock.close()  # process stopped before it finished; kernel releases the review (not scan) lock
            self.assertFalse(archive.running(self.path))
            self.assertIn("上次任务中断", self.client.get("/ma55-report/reviews?day="+DAY).text)
            self.model.assert_not_called()
            self.assertEqual(self.post([B]).status_code, 303)
            self.assertEqual(self.states(), {A:"interrupted", B:"done"})
        self.assertEqual([p["summary"]["code"] for p in self.calls], [B])
