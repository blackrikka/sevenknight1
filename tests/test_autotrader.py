import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from autotrader import risk
from autotrader.brokers.base import BrokerError, Position
from autotrader.brokers.kiwoom import KiwoomBroker, KiwoomClient, _num
from autotrader.brokers.paper import PaperBroker, StaticQuotes
from autotrader.brokers.http import RESPONSE_HEADERS, HttpStatusError
from autotrader.brokers.toss import TossBroker, TossClient
from autotrader.config import Asset, Costs, JevConfig, RiskConfig, ScreenConfig, load_config
from autotrader.config import ConfigError
from autotrader.engine import Runtime, build_runtime, run_cycle
from autotrader.jev import JevGate
from autotrader.screener import screen, to_universe_toml
from autotrader.store import DailyCounter, PriceHistory
from autotrader.strategy import Decision, decide

ROOT = Path(__file__).resolve().parent.parent
KST = ZoneInfo("Asia/Seoul")
WEEKDAY_OPEN = datetime(2026, 10, 15, 10, 0, tzinfo=KST)  # 목요일 10:00
COSTS = Costs(fee_rate=0.00015, stock_sell_tax_rate=0.002, etf_sell_tax_rate=0.0)
RISK = RiskConfig(max_order_krw=5000, max_orders_per_day=1, stop_loss_pct=0.07, trading_start="09:10", trading_end="15:10")
CHEAP = Asset("111111", "싼ETF", "etf")
PRICEY = Asset("222222", "비싼ETF", "etf")


def jev_cfg(**kw):
    base = dict(enabled=True, model="jev-latest", veto_threshold=0.6, max_calls_per_day=2,
                headlines_dir="news", rss_url_template="", max_headlines=15)
    return JevConfig(**{**base, **kw})


class FakeJev:
    def __init__(self, noul=0.1, score=2.0):
        self.calls = []
        self.noul, self.score = noul, score

    def system_one(self, state, questions, *, model=None):
        self.calls.append((state, questions, model))
        return SimpleNamespace(answers={
            "serious_negative": SimpleNamespace(noul=self.noul),
            "sentiment": SimpleNamespace(score=self.score),
        })


class StrategyTest(unittest.TestCase):
    def run_decide(self, prices, history, positions=None, cash=5000):
        return decide(universe=(CHEAP, PRICEY), prices=prices, history=history, positions=positions or {},
                      cash=cash, budget_krw=5000, ma_days=3, risk=RISK, costs=COSTS)

    def test_buys_affordable_asset_above_ma_and_skips_expensive(self):
        d = self.run_decide({"111111": 1100, "222222": 9000}, {"111111": [1000] * 3, "222222": [8000] * 3})
        self.assertEqual((d.action, d.code, d.qty), ("buy", "111111", 4))

    def test_holds_when_not_enough_history(self):
        d = self.run_decide({"111111": 1100}, {"111111": [1000]})
        self.assertEqual(d.action, "hold")
        self.assertIn("데이터 부족", d.reason)

    def test_sells_on_trend_break(self):
        d = self.run_decide({"111111": 950}, {"111111": [1000] * 3}, {"111111": Position("111111", 4, 960)})
        self.assertEqual((d.action, d.qty), ("sell", 4))

    def test_stop_loss(self):
        d = self.run_decide({"111111": 920}, {"111111": [900] * 3}, {"111111": Position("111111", 4, 1000)})
        self.assertEqual(d.action, "sell")
        self.assertIn("손절", d.reason)


class PaperBrokerTest(unittest.TestCase):
    def test_round_trip_charges_fee_and_stock_tax(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = PaperBroker("t", Path(tmp), 10000, COSTS, {"A": "stock"})
            b.market_order("buy", "A", 2, 4000)
            self.assertEqual(b.cash(), 10000 - 8000 - 1)
            r = b.market_order("sell", "A", 2, 4000)
            self.assertEqual((r.fee, r.tax), (1, 16))
            self.assertEqual(b.cash(), 1999 + 8000 - 1 - 16)
            self.assertEqual(b.positions(), {})

    def test_rejects_overspend(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = PaperBroker("t", Path(tmp), 5000, COSTS, {})
            with self.assertRaises(BrokerError):
                b.market_order("buy", "A", 2, 3000)


class RiskTest(unittest.TestCase):
    def check(self, now=WEEKDAY_OPEN, decision=Decision("buy", "111111", 2, 1000), state_dir=None, counter=None):
        state_dir = state_dir or Path(tempfile.mkdtemp())
        return risk.check(decision, account="k", now=now, risk=RISK, counter=counter or DailyCounter(state_dir),
                          state_dir=state_dir, allowed_codes={"111111"})

    def test_passes_normal_order(self):
        self.assertIsNone(self.check())

    def test_blocks(self):
        self.assertIn("주말", self.check(now=datetime(2026, 10, 17, 10, 0, tzinfo=KST)))
        self.assertIn("거래 시간", self.check(now=datetime(2026, 10, 15, 15, 25, tzinfo=KST)))
        self.assertIn("한도 초과", self.check(decision=Decision("buy", "111111", 6, 1000)))
        self.assertIn("허용 목록", self.check(decision=Decision("buy", "999999", 1, 1000)))

    def test_kill_switch_and_daily_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            counter = DailyCounter(d)
            counter.incr("2026-10-15", "orders:k")
            self.assertIn("하루 주문 한도", self.check(state_dir=d, counter=counter))
            risk.kill_switch_path(d).touch()
            self.assertIn("킬스위치", self.check(state_dir=d, counter=counter))


class JevGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "news").mkdir()
        (self.tmp / "news" / "111111.txt").write_text("운용사 상장폐지 검토\n", encoding="utf-8")

    def test_veto_on_high_risk_and_caches(self):
        fake = FakeJev(noul=0.9)
        gate = JevGate(jev_cfg(), fake, self.tmp / "state", self.tmp)
        v = gate.check_buy(CHEAP, "2026-10-15")
        self.assertTrue(v.veto)
        self.assertTrue(gate.check_buy(CHEAP, "2026-10-15").veto)
        self.assertEqual(len(fake.calls), 1)
        state, questions, model = fake.calls[0]
        self.assertEqual(state["headlines"], ["운용사 상장폐지 검토"])
        self.assertEqual(questions["serious_negative"]["type"], "noul")
        self.assertEqual(model, "jev-latest")

    def test_no_headlines_or_budget_spent_skips_call(self):
        fake = FakeJev()
        gate = JevGate(jev_cfg(max_calls_per_day=0), fake, self.tmp / "state", self.tmp)
        self.assertFalse(gate.check_buy(CHEAP, "2026-10-15").veto)
        self.assertFalse(gate.check_buy(PRICEY, "2026-10-15").veto)
        self.assertEqual(fake.calls, [])


class KiwoomTest(unittest.TestCase):
    def test_num(self):
        self.assertEqual((_num("+00070000"), _num("-1234"), _num("")), (70000, 1234, 0))

    def test_order_request_shape(self):
        sent = []

        def transport(url, headers, body):
            sent.append((url, headers, body))
            if url.endswith("/oauth2/token"):
                return {"token": "T", "return_code": 0}
            return {"ord_no": "0001", "return_code": 0}

        broker = KiwoomBroker("k", KiwoomClient("ak", "sk", server="mock", transport=transport))
        r = broker.market_order("buy", "111111", 3, 1000)
        self.assertEqual(r.order_id, "0001")
        url, headers, body = sent[-1]
        self.assertEqual(url, "https://mockapi.kiwoom.com/api/dostk/ordr")
        self.assertEqual((headers["api-id"], headers["authorization"]), ("kt10000", "Bearer T"))
        self.assertEqual((body["stk_cd"], body["ord_qty"], body["trde_tp"]), ("111111", "3", "3"))

    def test_error_code_raises(self):
        client = KiwoomClient("ak", "sk", transport=lambda u, h, b: {"token": "T"} if "oauth2" in u else {"return_code": 1, "return_msg": "x"})
        with self.assertRaises(BrokerError):
            client.price("111111")


class KiwoomPagingTest(unittest.TestCase):
    def test_follows_next_key(self):
        sent = []

        def transport(url, headers, body):
            sent.append(headers)
            if "oauth2" in url:
                return {"token": "T"}
            if "next-key" not in headers:
                return {"list": [{"code": "1"}], RESPONSE_HEADERS: {"cont-yn": "Y", "next-key": "K2"}}
            return {"list": [{"code": "2"}], RESPONSE_HEADERS: {"cont-yn": "N"}}

        rows = KiwoomClient("a", "s", transport=transport).listed("8")
        self.assertEqual([r["code"] for r in rows], ["1", "2"])
        self.assertEqual((sent[-1]["cont-yn"], sent[-1]["next-key"], sent[-1]["api-id"]), ("Y", "K2", "ka10099"))


class FakeListing:
    def __init__(self, listings, quotes):
        self.listings, self.quotes = listings, quotes

    def listed(self, market):
        return self.listings.get(market, [])

    def quote(self, code):
        return self.quotes[code]


class ScreenerTest(unittest.TestCase):
    CFG = ScreenConfig(max_price_krw=5000, markets=("etf", "kospi"), exclude_keywords=("인버스", "레버리지"),
                       min_market_cap_krw=100_000_000_000, min_trade_value_krw=100_000_000, max_quote_checks=10)

    def test_filters_and_ranks(self):
        etf = [
            {"code": "E1", "name": "좋은ETF", "lastPrice": "4500", "orderWarning": "0"},
            {"code": "E2", "name": "KODEX 인버스", "lastPrice": "3000", "orderWarning": "0"},
            {"code": "E3", "name": "비싼ETF", "lastPrice": "12000", "orderWarning": "0"},
            {"code": "E4", "name": "한산ETF", "lastPrice": "2000", "orderWarning": "0"},
        ]
        stocks = [
            {"code": "S1", "name": "큰회사", "lastPrice": "3000", "listCount": "200000000", "orderWarning": "0", "auditInfo": "정상"},
            {"code": "S2", "name": "작은회사", "lastPrice": "3000", "listCount": "1000000", "orderWarning": "0"},
            {"code": "S3", "name": "관리회사", "lastPrice": "3000", "listCount": "900000000", "orderWarning": "0", "auditInfo": "관리종목"},
            {"code": "S4", "name": "경고회사", "lastPrice": "3000", "listCount": "900000000", "orderWarning": "3"},
        ]
        quotes = {"E1": {"price": 4500, "volume": 100_000}, "E4": {"price": 2000, "volume": 10},
                  "S1": {"price": 3100, "volume": 1_000_000}}
        result = screen(FakeListing({"8": etf, "0": stocks}, quotes), self.CFG, sleep=0)
        self.assertEqual([(c.code, c.kind) for c in result.candidates], [("S1", "stock"), ("E1", "etf")])
        self.assertEqual(result.scanned, 8)
        self.assertEqual(result.rejected["관리·경고·정지 종목"], 2)
        self.assertEqual(result.rejected["거래대금 부족"], 1)
        self.assertIn('{ code = "E1", name = "좋은ETF", kind = "etf" }', to_universe_toml(result.candidates))


class FakeToss:
    """(method, path) 별로 응답을 돌려주는 가짜 토스 서버. 호출 내역을 calls 에 남긴다."""

    def __init__(self, routes, basic_ok=True):
        self.routes, self.calls, self.basic_ok = routes, [], basic_ok

    def __call__(self, method, url, headers, body=None, form=False):
        path = url.split("openapi.tossinvest.com")[1]
        self.calls.append((method, path, headers, body))
        if path == "/oauth2/token":
            if "Authorization" in headers and not self.basic_ok:
                raise HttpStatusError(401, url, "invalid_client")
            return {"access_token": "TKN", "expires_in": 3600}
        return self.routes[(method, path)]


class TossTest(unittest.TestCase):
    ROUTES = {
        ("GET", "/api/v1/accounts"): {"accounts": [{"accountSeq": 7}]},
        ("GET", "/api/v1/holdings"): {"holdings": [
            {"symbol": "111111", "quantity": "10", "averagePrice": "1000"},
            {"symbol": "AAPL", "quantity": "0.5", "averagePrice": "200"},
        ]},
        ("POST", "/api/v1/orders"): {"orderId": "T-1"},
    }

    def broker(self, fake, **kw):
        return TossBroker("toss", TossClient("id", "secret", transport=fake), budget_krw=50000, codes={"111111"})

    def test_market_order_request_shape(self):
        fake = FakeToss(self.ROUTES)
        r = self.broker(fake).market_order("buy", "111111", 3, 1100, client_id="2026-12-02-toss-buy-111111")
        self.assertEqual(r.order_id, "T-1")
        method, path, headers, body = fake.calls[-1]
        self.assertEqual((method, path), ("POST", "/api/v1/orders"))
        self.assertEqual(headers["X-Tossinvest-Account"], "7")
        self.assertEqual(headers["Authorization"], "Bearer TKN")
        self.assertEqual(body, {"symbol": "111111", "side": "BUY", "orderType": "MARKET", "quantity": "3",
                                "clientOrderId": "2026-12-02-toss-buy-111111"})  # 시장가에는 price 없음

    def test_token_falls_back_to_body_credentials(self):
        fake = FakeToss(self.ROUTES, basic_ok=False)
        self.broker(fake).positions()
        token_calls = [c for c in fake.calls if c[1] == "/oauth2/token"]
        self.assertEqual(len(token_calls), 2)
        self.assertEqual(token_calls[1][3]["client_id"], "id")

    def test_cash_is_budget_minus_strategy_holdings_only(self):
        # 전략 종목 10주 x 1000원 = 10,000원만 차감. 다른 종목(AAPL)은 예산에 영향 없음
        self.assertEqual(self.broker(FakeToss(self.ROUTES)).cash(), 40000)

    def test_unparseable_holdings_raise_instead_of_looking_empty(self):
        routes = {**self.ROUTES, ("GET", "/api/v1/holdings"): {"weird": 1}}
        with self.assertRaises(BrokerError):
            self.broker(FakeToss(routes)).positions()
        routes = {**self.ROUTES, ("GET", "/api/v1/holdings"): {"holdings": [{"foo": "bar"}]}}
        with self.assertRaises(BrokerError):
            self.broker(FakeToss(routes)).positions()
        routes = {**self.ROUTES, ("GET", "/api/v1/holdings"): {"holdings": []}}
        self.assertEqual(self.broker(FakeToss(routes)).positions(), {})

    def test_order_without_id_is_an_error_not_silent_success(self):
        routes = {**self.ROUTES, ("POST", "/api/v1/orders"): {"status": "ok"}}
        with self.assertRaises(BrokerError):
            self.broker(FakeToss(routes)).market_order("buy", "111111", 1, 1100)

    def test_multiple_accounts_require_explicit_seq(self):
        routes = {**self.ROUTES, ("GET", "/api/v1/accounts"): {"accounts": [{"accountSeq": 1}, {"accountSeq": 2}]}}
        with self.assertRaises(BrokerError):
            self.broker(FakeToss(routes)).positions()


class LiveSafetyTest(unittest.TestCase):
    def cfg(self, tmp, mode="live", verified=False, confirm=True):
        text = (ROOT / "config.example.toml").read_text(encoding="utf-8").replace('mode = "paper"', f'mode = "{mode}"')
        (tmp / "config.toml").write_text(text, encoding="utf-8")
        env = "KIWOOM_APPKEY=a\nKIWOOM_SECRETKEY=b\nTOSS_CLIENT_ID=c\nTOSS_CLIENT_SECRET=d\n"
        if confirm:
            env += "AUTOTRADER_LIVE_CONFIRM=yes-i-accept-the-risk\n"
        (tmp / ".env").write_text(env, encoding="utf-8")
        cfg = load_config(tmp / "config.toml")
        if verified:
            cfg.state_dir.mkdir(parents=True, exist_ok=True)
            for a in cfg.accounts:
                cfg.verified_marker(a).write_text("ok")
        return cfg

    def test_live_needs_confirm_and_verification(self):
        tmp = Path(tempfile.mkdtemp())
        with self.assertRaises(ConfigError):
            build_runtime(self.cfg(tmp, confirm=False), tmp)
        with self.assertRaises(ConfigError) as ctx:
            build_runtime(self.cfg(tmp, verified=False), tmp)
        self.assertIn("check", str(ctx.exception))
        rt = build_runtime(self.cfg(tmp, verified=True), tmp)
        self.assertEqual({type(b).__name__ for b in rt.brokers.values()}, {"KiwoomBroker", "TossBroker"})

    def test_account_mode_override_keeps_toss_on_paper(self):
        tmp = Path(tempfile.mkdtemp())
        cfg = self.cfg(tmp, mode="paper")
        text = (tmp / "config.toml").read_text(encoding="utf-8")
        text = text.replace('broker = "kiwoom"\nenabled = true', 'broker = "kiwoom"\nenabled = true\nmode = "live"')
        (tmp / "config.toml").write_text(text, encoding="utf-8")
        cfg = load_config(tmp / "config.toml")
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        cfg.verified_marker(cfg.accounts[0]).write_text("ok")
        rt = build_runtime(cfg, tmp)
        self.assertEqual({n: type(b).__name__ for n, b in rt.brokers.items()}, {"kiwoom": "KiwoomBroker", "toss": "PaperBroker"})


class RealMoneyGuardsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "config.toml").write_text((ROOT / "config.example.toml").read_text(encoding="utf-8").replace(
            '{ code = "069500", name = "KODEX 200", kind = "etf" }', '{ code = "111111", name = "싼ETF", kind = "etf" }'
        ).replace('rss_url_template = "https', 'rss_url_template = "" # "https'), encoding="utf-8")
        self.cfg = load_config(self.tmp / "config.toml")
        history = PriceHistory(self.cfg.state_dir)
        for i in range(25):
            history.record("111111", f"2026-11-{i + 1:02d}", 1000)

    def runtime(self, broker_cls, **kw):
        brokers = {"kiwoom": broker_cls("kiwoom", **kw)}
        return Runtime(quotes=StaticQuotes({"111111": 1100, "999999": 10}), brokers=brokers,
                       jev=JevGate(self.cfg.jev, None, self.cfg.state_dir, self.tmp))

    def test_never_touches_holdings_outside_the_universe(self):
        class Holder:
            name = "kiwoom"
            sold = []

            def cash(self): return 0
            def positions(self): return {"999999": Position("999999", 100, 1000.0)}  # 사용자가 직접 산 종목, 손절 조건 충족
            def market_order(self, *a, **k): self.sold.append(a); raise AssertionError("must not order")

        broker = Holder()
        rt = Runtime(quotes=StaticQuotes({"111111": 1100, "999999": 10}), brokers={"kiwoom": broker},
                     jev=JevGate(self.cfg.jev, None, self.cfg.state_dir, self.tmp))
        events = run_cycle(self.cfg, rt, WEEKDAY_OPEN)
        self.assertEqual(broker.sold, [])
        self.assertFalse([e for e in events if e["event"] == "order"])

    def test_failed_send_still_uses_up_the_daily_order(self):
        class Flaky:
            name = "kiwoom"
            attempts = 0

            def cash(self): return 50000
            def positions(self): return {}
            def market_order(self, *a, **k):
                Flaky.attempts += 1
                raise BrokerError("timeout: 접수 여부 불확실")

        rt = Runtime(quotes=StaticQuotes({"111111": 1100}), brokers={"kiwoom": Flaky()},
                     jev=JevGate(self.cfg.jev, None, self.cfg.state_dir, self.tmp))
        run_cycle(self.cfg, rt, WEEKDAY_OPEN)
        events = run_cycle(self.cfg, rt, WEEKDAY_OPEN)  # 같은 날 재실행
        self.assertEqual(Flaky.attempts, 1)
        self.assertTrue([e for e in events if e["event"] == "blocked" and "한도" in e["reason"]])

    def test_client_order_id_is_deterministic_per_day(self):
        seen = []

        class Recorder:
            name = "kiwoom"

            def cash(self): return 50000
            def positions(self): return {}
            def market_order(self, side, code, qty, price, client_id=""):
                seen.append(client_id)
                return SimpleNamespace(side=side, code=code, qty=qty, ref_price=price, order_id="1", fee=0, tax=0)

        rt = Runtime(quotes=StaticQuotes({"111111": 1100}), brokers={"kiwoom": Recorder()},
                     jev=JevGate(self.cfg.jev, None, self.cfg.state_dir, self.tmp))
        run_cycle(self.cfg, rt, WEEKDAY_OPEN)
        self.assertEqual(seen, ["2026-10-15-kiwoom-buy-111111"])


class EngineTest(unittest.TestCase):
    def test_full_cycle_buys_in_paper_mode(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "config.toml").write_text((ROOT / "config.example.toml").read_text(encoding="utf-8").replace(
            '{ code = "069500", name = "KODEX 200", kind = "etf" }', '{ code = "111111", name = "싼ETF", kind = "etf" }'
        ).replace('rss_url_template = "https', 'rss_url_template = "" # "https'), encoding="utf-8")
        cfg = load_config(tmp / "config.toml")
        history = PriceHistory(cfg.state_dir)
        for i in range(25):
            history.record("111111", f"2026-09-{i + 1:02d}", 1000)

        brokers = {a.name: PaperBroker(a.name, cfg.state_dir, a.budget_krw, cfg.costs, {"111111": "etf"}) for a in cfg.accounts}
        rt = Runtime(quotes=StaticQuotes({"111111": 1100}), brokers=brokers,
                     jev=JevGate(cfg.jev, FakeJev(), cfg.state_dir, tmp))
        events = run_cycle(cfg, rt, WEEKDAY_OPEN)

        orders = [e for e in events if e["event"] == "order"]
        self.assertEqual(sorted(e["account"] for e in orders), ["kiwoom", "toss"])
        self.assertEqual(brokers["kiwoom"].positions()["111111"].qty, 45)  # 5만 원 / (1,100원 + 수수료)
        self.assertTrue((cfg.state_dir / "events.jsonl").exists())

        # 같은 날 다시 돌려도 보유 중이라 추가 매수 없음
        again = run_cycle(cfg, rt, WEEKDAY_OPEN)
        self.assertFalse([e for e in again if e["event"] == "order"])


if __name__ == "__main__":
    unittest.main()
