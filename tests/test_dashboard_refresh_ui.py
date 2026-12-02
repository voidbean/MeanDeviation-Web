"""离线 Chrome：首屏请求次数、休市定时器、SSE 重连和补漏。"""
import json
import unittest
from collections import Counter
from datetime import datetime, timezone
from importlib.util import find_spec
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


@unittest.skipUnless(find_spec('playwright'), '需要 Playwright 和 Chrome')
class DashboardRefreshUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch(channel='chrome')
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page()
        self.addCleanup(self.page.context.close)
        self.page.clock.install(time=datetime(2026,12,2,6,59,30,tzinfo=timezone.utc))
        self.log = []
        self.rows = [self.event(i) for i in [1,2]]
        self.signal_delay = 30000
        self.defer_events = False
        self.page.add_init_script("""window.EventSource = class {
            static OPEN = 1;
            constructor() {window.feed=this; this.readyState=0;}
            open() {this.readyState=1; this.onopen();}
            drop() {this.readyState=0; this.onerror();}
        };""")

    @staticmethod
    def event(i):
        return dict(id=i, code='600000', name='示例', price=10, priority='observe', message='事件'+str(i),
                    triggered_at='2026-12-02', event_type='breakout', action='reduce', execution_status='pending')

    def open(self, template, before=''):
        html = before + (Path(__file__).resolve().parents[1]/'templates'/template).read_text()
        def route(r):
            u = urlsplit(r.request.url)
            if u.hostname != 'home.test':
                r.abort(); return
            if u.path=='/':
                r.fulfill(body=html,content_type='text/html; charset=utf-8'); return
            params = parse_qs(u.query)
            self.log.append((u.path, params))
            health = dict(market_state='closed')
            if u.path.endswith('common_stocks_status'):
                data = dict(refresh_after_ms=self.signal_delay, stocks=[dict(
                    code='600000',name='测试股',signal='观望',advice_class='secondary',current_price=10,
                    tooltip='区间',source='分钟快照',as_of='2026-12-02 14:59')])
            elif u.path.endswith('/watch_events'):
                after=int(params['after_id'][0]); limit=int(params['limit'][0])
                items=([row for row in self.rows if row['id']>after][:limit] if after or 'oldest_first' in params
                       else self.rows[-limit:])
                data=dict(events=items,health=health)
                if self.defer_events:
                    self.defer_events = False
                    self.held = (r, json.dumps(data))
                    self.page.evaluate("window.snapshotHeld = true")
                    return
            elif u.path.endswith('/feedback'):
                self.rows[-1].update(execution_status='disabled')
                data={'ok':True}
            else:
                data=health
            r.fulfill(body=json.dumps(data),content_type='application/json')
        self.page.route('**/*', route)
        self.page.goto('http://home.test/')

    def test_watchlist_initial_then_close_sleep_and_next_session(self):
        from playwright.sync_api import expect
        self.open('_watchlist_signals.html', '<div id="common-stocks-tbody"></div><div id="watchlist-update-status"></div>'
                  '<div id="signal-600000"></div><span id="watchlist-name-600000"></span>')
        expect(self.page.locator('#signal-600000')).to_contain_text('分钟快照 · 2026-12-02 14:59')
        expect(self.page.locator('#watchlist-name-600000')).to_have_text('测试股')
        self.assertEqual(len(self.log),1)
        self.signal_delay = 18*3600*1000 + 30*60000  # 15:00 → 次日 09:30
        with self.page.expect_response('**/api/common_stocks_status'):
            self.page.clock.fast_forward(30001)
        self.page.evaluate('new Promise(r => requestAnimationFrame(r))')
        self.page.clock.fast_forward(12*3600*1000)
        self.page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        self.assertEqual(len(self.log),2)
        with self.page.expect_response('**/api/common_stocks_status'):
            self.page.clock.fast_forward(7*3600*1000)
        self.assertEqual(len(self.log),3)

    def test_monitor_initial_only_once_reconnect_pages_and_feedback_reconciles(self):
        from playwright.sync_api import expect
        self.open('_monitor_center.html')
        self.page.evaluate('feed.open()')
        events=self.page.locator('#monitor-event-list .list-group-item')
        expect(events).to_have_count(2)
        self.page.clock.fast_forward(2100)
        with self.page.expect_response('**/api/watch_health'):
            self.page.clock.fast_forward(60001)
        self.assertEqual(Counter(p for p,_ in self.log), {'/api/watch_events':1, '/api/watch_health':1})
        # 同 ID 的合并提醒也要在重连时恢复。
        self.page.evaluate('feed.drop()')
        self.rows[0]['message'] = '同一条提醒已更新'
        self.page.evaluate('feed.open()')
        expect(self.page.locator('#monitor-event-1')).to_contain_text('同一条提醒已更新')
        # 超过两页的新提醒不能因只取最近 50 条而跳过。
        self.page.evaluate('feed.drop()')
        self.rows += [self.event(i) for i in range(3,108)]
        self.page.evaluate('feed.open()')
        expect(events).to_have_count(107)
        ids = events.evaluate_all("rows => rows.map(x => +x.id.slice('monitor-event-'.length))")
        self.assertEqual(ids,list(range(107,0,-1)))
        pages = [int(q['after_id'][0]) for p,q in self.log if p=='/api/watch_events']
        self.assertEqual(pages, [0,0,0,2,52])
        row=self.page.locator('#monitor-event-107')
        row.get_by_text('忽略本次').click()
        expect(row).to_contain_text('动作已停用')

    def test_deferred_stream_initial_fallback_then_incremental_open(self):
        from playwright.sync_api import expect
        self.open('_monitor_center.html')
        self.page.clock.fast_forward(2100)
        expect(self.page.locator('#monitor-event-2')).to_have_count(1)
        self.rows += [self.event(3)]
        self.page.evaluate('feed.open()')
        expect(self.page.locator('#monitor-event-3')).to_have_count(1)
        self.assertEqual([q['after_id'][0] for _,q in self.log], ['0','2'])

    def test_live_push_during_slow_first_handshake_does_not_skip_gap(self):
        from playwright.sync_api import expect
        self.defer_events = True
        self.open('_monitor_center.html')
        with self.page.expect_request('**/api/watch_events?*'):
            self.page.clock.fast_forward(2100)  # SSE 未建立时的首屏读取，结果暂扣
        self.page.wait_for_function("window.snapshotHeld === true")
        self.rows += [self.event(3),self.event(4)]
        self.page.evaluate("item => {feed.open(); feed.onmessage({data:JSON.stringify(item)});}", self.rows[-1])
        route, original = self.held
        route.fulfill(body=original,content_type='application/json')
        expect(self.page.locator('#monitor-event-list .list-group-item')).to_have_count(4)
        self.assertEqual([q['after_id'][0] for _,q in self.log], ['0','2'])
