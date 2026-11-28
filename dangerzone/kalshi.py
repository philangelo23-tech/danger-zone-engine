"""Kalshi Trade API v2 client.

Auth: every request is signed with your API key. The signed message is
timestamp_ms + METHOD + path (path includes /trade-api/v2, query string removed).
RSA keys sign with RSA-PSS / SHA-256 / MGF1(SHA-256) / salt = digest length;
Ed25519 keys sign the message directly. Prices are dollar strings ("0.5400");
this module converts them to cents (floats).
"""
from __future__ import annotations

import base64
import time
import uuid
from dataclasses import dataclass
from typing import Any, Iterator
from urllib.parse import urlparse

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

BASE_URLS = {
    "PRODUCTION": "https://api.elections.kalshi.com/trade-api/v2",
    "DEMO": "https://demo-api.kalshi.co/trade-api/v2",
}

RETRYABLE = {408, 429, 500, 502, 503, 504}


class KalshiError(Exception):
    def __init__(self, status: int, code: str, message: str, body: Any = None):
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message, self.body = status, code, message, body


def cents(dollars: Any) -> float | None:
    """'0.5400' -> 54.0. None/'' -> None."""
    if dollars in (None, ""):
        return None
    try:
        return round(float(dollars) * 100, 4)
    except (TypeError, ValueError):
        return None


def num(fp: Any) -> float:
    try:
        return float(fp)
    except (TypeError, ValueError):
        return 0.0


def load_private_key(pem: str):
    pem_bytes = pem.strip().encode()
    return serialization.load_pem_private_key(pem_bytes, password=None)


def sign(private_key, message: str) -> str:
    data = message.encode()
    if isinstance(private_key, rsa.RSAPrivateKey):
        sig = private_key.sign(
            data,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )
    elif isinstance(private_key, ed25519.Ed25519PrivateKey):
        sig = private_key.sign(data)
    else:
        raise ValueError("Unsupported key type: use an RSA or Ed25519 Kalshi API key")
    return base64.b64encode(sig).decode()


@dataclass
class KalshiClient:
    env: str = "DEMO"
    key_id: str | None = None
    private_key_pem: str | None = None
    timeout: float = 20.0

    def __post_init__(self):
        self.base = BASE_URLS[self.env]
        self.base_path = urlparse(self.base).path  # /trade-api/v2
        self._key = load_private_key(self.private_key_pem) if self.private_key_pem else None
        self.s = requests.Session()

    @property
    def authenticated(self) -> bool:
        return bool(self.key_id and self._key)

    def _headers(self, method: str, path: str) -> dict:
        if not self.authenticated:
            return {}
        ts = str(int(time.time() * 1000))
        msg = ts + method.upper() + self.base_path + path.split("?")[0]
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": sign(self._key, msg),
        }

    def request(self, method: str, path: str, params: dict | None = None, json: dict | None = None,
                retries: int = 3, retry_writes: bool = False) -> dict:
        url = self.base + path
        for attempt in range(retries + 1):
            r = self.s.request(method, url, params=params, json=json,
                               headers=self._headers(method, path), timeout=self.timeout)
            if r.status_code < 400:
                return r.json() if r.content else {}
            try:
                body = r.json()
            except ValueError:
                body = {"error": {"code": "http_error", "message": r.text[:300]}}
            err = body.get("error", body) if isinstance(body, dict) else {}
            code = str(err.get("code", "http_error"))
            # Never blindly retry an order write: the outcome is unknown. Callers reconcile.
            can_retry = r.status_code in RETRYABLE and (method == "GET" or retry_writes)
            if can_retry and attempt < retries:
                time.sleep(min(8, 0.5 * 2 ** attempt))
                continue
            raise KalshiError(r.status_code, code, str(err.get("message", "")), body)
        raise KalshiError(0, "unreachable", "retries exhausted")

    def paged(self, path: str, key: str, params: dict | None = None, limit: int = 1000,
              max_pages: int = 20) -> Iterator[dict]:
        p = dict(params or {})
        p["limit"] = limit
        for _ in range(max_pages):
            data = self.request("GET", path, params=p)
            for item in data.get(key, []) or []:
                yield item
            cur = data.get("cursor")
            if not cur:
                return
            p["cursor"] = cur

    # ---- market data -------------------------------------------------
    def series_list(self, category: str | None = None) -> list[dict]:
        params = {"category": category} if category else None
        return self.request("GET", "/series", params=params).get("series", []) or []

    def series(self, ticker: str) -> dict:
        return self.request("GET", f"/series/{ticker}").get("series", {}) or {}

    def open_markets(self, series_ticker: str) -> list[dict]:
        return list(self.paged("/markets", "markets", {"series_ticker": series_ticker, "status": "open"}))

    def events(self, series_ticker: str) -> list[dict]:
        return list(self.paged("/events", "events", {"series_ticker": series_ticker, "status": "open"},
                               limit=200))

    def market(self, ticker: str) -> dict:
        return self.request("GET", f"/markets/{ticker}").get("market", {}) or {}

    # ---- portfolio ---------------------------------------------------
    def balance(self) -> dict:
        return self.request("GET", "/portfolio/balance")

    def positions(self) -> list[dict]:
        return list(self.paged("/portfolio/positions", "market_positions", {"settlement_status": "unsettled"}))

    def fills(self, min_ts: int | None = None) -> list[dict]:
        params = {"min_ts": min_ts} if min_ts else {}
        return list(self.paged("/portfolio/fills", "fills", params))

    def orders(self, ticker: str | None = None, status: str | None = None, min_ts: int | None = None) -> list[dict]:
        params: dict = {}
        if ticker:
            params["ticker"] = ticker
        if status:
            params["status"] = status
        if min_ts:
            params["min_ts"] = min_ts
        return list(self.paged("/portfolio/orders", "orders", params))

    def create_order(self, ticker: str, outcome: str, price_cents: float, count: int,
                     client_order_id: str, expiration_ts: int | None = None, post_only: bool = False) -> dict:
        """Buy `count` contracts of `outcome` ('YES' or 'NO') at a limit of `price_cents`.

        The V2 endpoint books orders on the YES leg: buying YES is a bid at the YES
        price; buying NO is an ask (sell YES) at 100 - NO price.
        """
        outcome = outcome.upper()
        if outcome not in ("YES", "NO"):
            raise ValueError("outcome must be YES or NO")
        if not (1 <= price_cents <= 99) or count < 1:
            raise ValueError("price must be 1-99 cents and count >= 1")
        yes_price = price_cents if outcome == "YES" else 100 - price_cents
        body = {
            "ticker": ticker,
            "side": "bid" if outcome == "YES" else "ask",
            "count": f"{int(count)}.00",
            "price": f"{yes_price / 100:.4f}",
            "time_in_force": "good_till_canceled",
            "self_trade_prevention_type": "taker_at_cross",
            "client_order_id": client_order_id,
            "cancel_order_on_pause": True,
        }
        if expiration_ts:
            body["expiration_time"] = int(expiration_ts)
        if post_only:
            body["post_only"] = True  # rests on the book as a maker order (lower fee); rejected if it would cross
        return self.request("POST", "/portfolio/events/orders", json=body, retries=0)

    def cancel_order(self, order_id: str, ticker: str | None = None) -> dict:
        params = {"market_ticker": ticker} if ticker else None
        return self.request("DELETE", f"/portfolio/events/orders/{order_id}", params=params, retries=1,
                            retry_writes=True)


def new_client_order_id(pick_id: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "_-:+=/" else "-" for ch in pick_id)
    return ("dz-" + safe)[:64] if safe else "dz-" + uuid.uuid4().hex[:20]
