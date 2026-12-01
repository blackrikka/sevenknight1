from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from autotrader.brokers.base import BrokerError

Transport = Callable[[str, dict[str, str], dict[str, Any]], dict[str, Any]]

# 연속조회(cont-yn/next-key)처럼 응답 헤더가 필요한 경우를 위해 본문 dict 에 함께 실어 보낸다
RESPONSE_HEADERS = "_response_headers"


def post_json(url: str, headers: dict[str, str], body: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
            data[RESPONSE_HEADERS] = {k.lower(): v for k, v in resp.headers.items()}
            return data
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:500]
        raise BrokerError(f"HTTP {e.code} {url}: {detail}") from e
    except urllib.error.URLError as e:
        raise BrokerError(f"연결 실패 {url}: {e.reason}") from e


class HttpStatusError(BrokerError):
    def __init__(self, status: int, url: str, detail: str):
        super().__init__(f"HTTP {status} {url}: {detail}")
        self.status = status


def request(method: str, url: str, headers: dict[str, str], body: dict[str, Any] | None = None,
            form: bool = False, timeout: float = 10.0) -> Any:
    """GET/POST 공용. form=True 면 application/x-www-form-urlencoded, 아니면 JSON 본문."""
    data = None
    if body is not None:
        data = urllib.parse.urlencode(body).encode("utf-8") if form else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        raise HttpStatusError(e.code, url, e.read().decode("utf-8", errors="replace")[:500]) from e
    except urllib.error.URLError as e:
        raise BrokerError(f"연결 실패 {url}: {e.reason}") from e
    try:
        return json.loads(raw) if raw else {}
    except json.JSONDecodeError as e:
        raise BrokerError(f"JSON 이 아닌 응답 {url}: {raw[:200]}") from e
