"""한 번 실행 = 하루치 판단 한 번. cron/작업 스케줄러로 장중에 하루 1회 돌리는 것을 전제로 한다."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from autotrader import risk
from autotrader.brokers.base import Broker, BrokerError, QuoteSource
from autotrader.brokers.kiwoom import KiwoomBroker, KiwoomClient
from autotrader.brokers.paper import PaperBroker
from autotrader.brokers.toss import TossBroker, TossClient
from autotrader.config import LIVE_CONFIRM_ENV, LIVE_CONFIRM_VALUE, Config, ConfigError
from autotrader.jev import JevGate, make_client
from autotrader.store import DailyCounter, PriceHistory
from autotrader.strategy import decide

log = logging.getLogger(__name__)


@dataclass
class Runtime:
    quotes: QuoteSource
    brokers: dict[str, Broker]
    jev: JevGate
    bootstrap: Callable[[str, str], dict[str, int]] | None = None  # (code, YYYYMMDD) -> 일봉 종가


def build_runtime(cfg: Config, base_dir: Path) -> Runtime:
    enabled = [a for a in cfg.accounts if a.enabled]
    live = [a for a in enabled if cfg.account_mode(a) == "live"]
    if live and not cfg.live_confirmed:
        raise ConfigError(
            f"실주문 계좌({', '.join(a.name for a in live)})가 있어 환경변수 {LIVE_CONFIRM_ENV}={LIVE_CONFIRM_VALUE} 가 필요합니다. "
            "실제 돈이 나갑니다."
        )
    for a in live:  # 응답 형식을 한 번도 확인하지 못한 API 로는 실주문을 보내지 않는다
        if not cfg.verified_marker(a).exists():
            raise ConfigError(
                f"[{a.name}] 실주문 전에 `python -m autotrader check` 가 통과해야 합니다 "
                f"({cfg.verified_marker(a).name} 표식이 없음)"
            )

    kiwoom_accounts = [a for a in enabled if a.broker == "kiwoom"]
    server = kiwoom_accounts[0].server if kiwoom_accounts else "mock"
    # 시세는 두 계좌 모두 키움 API 에서 가져온다 (토스 시세 API 는 쓰지 않는다)
    kiwoom = KiwoomClient(cfg.secret("KIWOOM_APPKEY"), cfg.secret("KIWOOM_SECRETKEY"), server=server)

    codes = {a.code for a in cfg.strategy.universe}
    kinds = {a.code: a.kind for a in cfg.strategy.universe}
    brokers: dict[str, Broker] = {}
    for acct in enabled:
        if cfg.account_mode(acct) == "paper":
            brokers[acct.name] = PaperBroker(acct.name, cfg.state_dir, acct.budget_krw, cfg.costs, kinds)
        elif acct.broker == "kiwoom":
            brokers[acct.name] = KiwoomBroker(acct.name, kiwoom)
        else:
            toss = TossClient(cfg.secret("TOSS_CLIENT_ID"), cfg.secret("TOSS_CLIENT_SECRET"),
                              account_seq=cfg.env.get("TOSS_ACCOUNT_SEQ", "") or os.environ.get("TOSS_ACCOUNT_SEQ", ""))
            brokers[acct.name] = TossBroker(acct.name, toss, acct.budget_krw, codes)

    jev_client = make_client(cfg.secret("TYPESAFE_API_KEY")) if cfg.jev.enabled and cfg.has_secret("TYPESAFE_API_KEY") else None
    if cfg.jev.enabled and jev_client is None:
        log.warning("TYPESAFE_API_KEY 가 없어 Jev 없이 실행합니다")
    jev = JevGate(cfg.jev, jev_client, cfg.state_dir, base_dir)
    return Runtime(quotes=kiwoom, brokers=brokers, jev=jev, bootstrap=kiwoom.daily_closes)


def run_cycle(cfg: Config, rt: Runtime, now: datetime) -> list[dict]:
    date = now.strftime("%Y-%m-%d")
    history = PriceHistory(cfg.state_dir)
    counter = DailyCounter(cfg.state_dir)
    events: list[dict] = []

    def emit(**event) -> None:
        event = {"time": now.isoformat(timespec="seconds"), **event}
        events.append(event)
        log.info(json.dumps(event, ensure_ascii=False))

    # 1) 시세 수집 + 이동평균용 기록
    prices: dict[str, int] = {}
    for asset in cfg.strategy.universe:
        try:
            prices[asset.code] = rt.quotes.price(asset.code)
        except BrokerError as e:
            emit(event="quote_error", code=asset.code, error=str(e))
            continue
        if rt.bootstrap and len(history.closes(asset.code)) < cfg.strategy.ma_days:
            try:
                daily = rt.bootstrap(asset.code, now.strftime("%Y%m%d"))
                history.merge(asset.code, {f"{d[:4]}-{d[4:6]}-{d[6:]}": p for d, p in daily.items() if d < now.strftime("%Y%m%d")})
            except BrokerError as e:
                emit(event="bootstrap_error", code=asset.code, error=str(e))
        history.record(asset.code, date, prices[asset.code])
    # 이동평균은 "어제까지의 종가"로 계산해야 오늘 가격과 비교가 의미 있다
    past = {code: history.closes(code)[:-1] for code in prices}
    by_code = {a.code: a for a in cfg.strategy.universe}

    # 2) 계좌별 판단 → Jev 확인 → 리스크 확인 → 주문
    for acct in cfg.accounts:
        broker = rt.brokers.get(acct.name)
        if broker is None:
            continue
        mode = cfg.account_mode(acct)
        try:
            cash = broker.cash()
            # 사용자가 직접 산 다른 종목은 건드리지 않는다: 전략 종목 목록에 있는 보유분만 관리한다
            positions = {c: p for c, p in broker.positions().items() if c in by_code}
            decision = decide(
                universe=cfg.strategy.universe,
                prices=prices,
                history=past,
                positions=positions,
                cash=cash,
                budget_krw=acct.budget_krw,
                ma_days=cfg.strategy.ma_days,
                risk=cfg.risk,
                costs=cfg.costs,
            )
            emit(event="decision", account=acct.name, mode=mode, cash=cash, action=decision.action, code=decision.code,
                 qty=decision.qty, price=decision.price, reason=decision.reason)
            if decision.action == "hold":
                continue

            if decision.action == "buy":
                verdict = rt.jev.check_buy(by_code[decision.code], date)
                emit(event="jev", account=acct.name, code=decision.code, veto=verdict.veto, reason=verdict.reason)
                if verdict.veto:
                    continue

            blocked = risk.check(
                decision, account=acct.name, now=now, risk=cfg.risk, counter=counter,
                state_dir=cfg.state_dir, allowed_codes=set(by_code),
            )
            if blocked:
                emit(event="blocked", account=acct.name, reason=blocked)
                continue

            # 접수 여부가 불확실한 실패(타임아웃 등) 뒤에 같은 날 다시 주문하지 않도록 보내기 전에 횟수를 올린다.
            # clientOrderId 는 같은 날 같은 주문이 중복 접수되는 것을 증권사 쪽에서도 막아 준다.
            counter.incr(date, f"orders:{acct.name}")
            client_id = f"{date}-{acct.name}-{decision.action}-{decision.code}"
            result = broker.market_order(decision.action, decision.code, decision.qty, decision.price, client_id=client_id)
            emit(event="order", account=acct.name, mode=mode, side=result.side, code=result.code, qty=result.qty,
                 ref_price=result.ref_price, order_id=result.order_id, fee=result.fee, tax=result.tax)
        except (BrokerError, NotImplementedError) as e:
            emit(event="account_error", account=acct.name, error=str(e))

    log_path = cfg.state_dir / "events.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as f:
        for event in events:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    return events
