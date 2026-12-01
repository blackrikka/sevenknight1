"""토스증권 Open API 클라이언트.

경로·헤더는 토스증권 공식 가이드를 요약한 자료(검색 결과)에서 가져왔고, 이 코드를 만든 환경에서는
공식 문서 사이트에 접속할 수 없어 **응답 필드명을 직접 확인하지 못했다.** 그래서 두 가지를 해 뒀다.

1. 응답 파싱은 후보 필드명을 여러 개 받아 주고, 해석하지 못하면 "비어 있음"으로 넘기지 않고 오류를 낸다.
   (보유 종목을 못 읽었는데 "없다"고 착각해 중복 매수하는 사고를 막기 위해서)
2. 실주문은 `python -m autotrader check` 가 통과해 `verified_toss_real` 표식이 생긴 뒤에만 열린다.

확인된 것: 토큰 POST /oauth2/token (client_credentials), 계좌 헤더 X-Tossinvest-Account(accountSeq),
GET /api/v1/accounts, GET /api/v1/holdings, POST /api/v1/orders (symbol, side, orderType, quantity, clientOrderId),
시장가에는 price 를 보내면 안 됨, 허용 IP 등록 필요.
"""

from __future__ import annotations

import base64
from typing import Any

from autotrader.brokers.base import BrokerError, OrderResult, Position
from autotrader.brokers.http import HttpStatusError, request

BASE = "https://openapi.tossinvest.com"
ACCOUNT_HEADER = "X-Tossinvest-Account"
LIST_KEYS = ("accounts", "holdings", "items", "content", "data", "result")


def items(data: Any) -> list[dict] | None:
    """응답에서 목록을 꺼낸다. 목록을 찾지 못하면 None (빈 목록과 구분한다)."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in LIST_KEYS:
            value = data.get(key)
            if isinstance(value, list):
                return value
        for key in LIST_KEYS:
            if isinstance(data.get(key), dict):
                found = items(data[key])
                if found is not None:
                    return found
    return None


def pick(row: Any, *keys: str) -> Any:
    if isinstance(row, dict):
        for key in keys:
            if row.get(key) not in (None, ""):
                return row[key]
        for inner in row.values():  # {"data": {...}} 처럼 한 겹 감싼 경우
            if isinstance(inner, dict):
                for key in keys:
                    if inner.get(key) not in (None, ""):
                        return inner[key]
    return None


def _num(value: Any) -> float | None:
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None


class TossClient:
    def __init__(self, client_id: str, client_secret: str, account_seq: str = "", transport=request, base: str = BASE):
        self.client_id, self.client_secret = client_id, client_secret
        self._account = account_seq
        self.transport = transport
        self.base = base
        self._token: str | None = None

    def _auth(self) -> str:
        if self._token is None:
            url = f"{self.base}/oauth2/token"
            form_header = {"Content-Type": "application/x-www-form-urlencoded"}
            form = {"grant_type": "client_credentials"}
            basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
            try:  # 자료마다 client 인증 방식이 달라 Basic 헤더 → 본문 순으로 시도한다
                data = self.transport("POST", url, {**form_header, "Authorization": f"Basic {basic}"}, form, True)
            except HttpStatusError as e:
                if e.status not in (400, 401):
                    raise
                data = self.transport("POST", url, form_header,
                                      {**form, "client_id": self.client_id, "client_secret": self.client_secret}, True)
            token = pick(data, "access_token")
            if not token:
                raise BrokerError(f"토스 토큰 발급 실패: {data}")
            self._token = str(token)
        return self._token

    def account_seq(self) -> str:
        if not self._account:
            rows = items(self.call("GET", "/api/v1/accounts", account=False))
            if rows is None:
                raise BrokerError("토스 계좌 목록 응답을 해석하지 못했습니다. .env 에 TOSS_ACCOUNT_SEQ 를 직접 넣어 주세요")
            seqs = [str(pick(r, "accountSeq", "seq", "id")) for r in rows if pick(r, "accountSeq", "seq", "id") is not None]
            if not seqs:
                raise BrokerError("토스 계좌가 없거나 계좌번호 필드를 찾지 못했습니다")
            if len(seqs) > 1:
                raise BrokerError(f"토스 계좌가 {len(seqs)}개입니다. .env 에 TOSS_ACCOUNT_SEQ 를 지정하세요: {seqs}")
            self._account = seqs[0]
        return self._account

    def call(self, method: str, path: str, body: dict[str, Any] | None = None, account: bool = True) -> Any:
        headers = {"Authorization": f"Bearer {self._auth()}"}
        if account:
            headers[ACCOUNT_HEADER] = self.account_seq()
        if body is not None:
            headers["Content-Type"] = "application/json"
        return self.transport(method, f"{self.base}{path}", headers, body, False)


class TossBroker:
    """토스 주문 가능 금액 조회 경로를 확인하지 못해, 현금은 '계좌 예산 − 전략 종목 보유 원가'로 계산한다."""

    def __init__(self, name: str, client: TossClient, budget_krw: int, codes: set[str]):
        self.name = name
        self.client = client
        self.budget_krw = budget_krw
        self.codes = codes

    def positions(self) -> dict[str, Position]:
        rows = items(self.client.call("GET", "/api/v1/holdings"))
        if rows is None:
            raise BrokerError("토스 보유종목 응답을 해석하지 못했습니다 (목록 필드를 찾지 못함)")
        out: dict[str, Position] = {}
        for row in rows:
            code = str(pick(row, "symbol", "stockCode", "code", "ticker") or "").strip()
            qty = _num(pick(row, "quantity", "qty", "holdingQuantity", "balanceQuantity"))
            if not code or qty is None:
                raise BrokerError(f"토스 보유종목 행을 해석하지 못했습니다: {row}")
            if int(qty) > 0:
                avg = _num(pick(row, "averagePrice", "avgPrice", "averageCost", "purchasePrice")) or 0.0
                out[code] = Position(code=code, qty=int(qty), avg_price=avg)
        return out

    def cash(self) -> int:
        invested = sum(p.qty * p.avg_price for c, p in self.positions().items() if c in self.codes)
        return max(0, int(self.budget_krw - invested))

    def market_order(self, side: str, code: str, qty: int, ref_price: int, client_id: str = "") -> OrderResult:
        body: dict[str, Any] = {
            "symbol": code,
            "side": {"buy": "BUY", "sell": "SELL"}[side],
            "orderType": "MARKET",  # 시장가에는 price 를 보내면 400
            "quantity": str(qty),
        }
        if client_id:
            body["clientOrderId"] = client_id
        data = self.client.call("POST", "/api/v1/orders", body)
        order_id = pick(data, "orderId", "id", "orderNo")
        if order_id is None:
            raise BrokerError(f"토스 주문 응답에서 주문번호를 찾지 못했습니다. 접수됐을 수 있으니 앱에서 확인하세요: {data}")
        return OrderResult(code=code, side=side, qty=qty, ref_price=ref_price, order_id=str(order_id))
