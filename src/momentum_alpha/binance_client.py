from __future__ import annotations

import gzip
import hashlib
import hmac
import http.client
import io
import json
import logging
import queue
import re
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from typing import Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.error import HTTPError, URLError
from urllib.request import Request, getproxies, urlopen

from momentum_alpha.structured_log import emit_structured_log


BINANCE_FAPI_BASE_URL = "https://fapi.binance.com"
BINANCE_TESTNET_FAPI_BASE_URL = "https://testnet.binancefuture.com"
BINANCE_FSTREAM_WS_URL = "wss://fstream.binance.com/private/ws"
BINANCE_TESTNET_FSTREAM_WS_URL = "wss://stream.binancefuture.com/ws"
BINANCE_FSTREAM_MARKET_WS_URL = "wss://fstream.binance.com/market/ws"
BINANCE_TESTNET_FSTREAM_MARKET_WS_URL = "wss://stream.binancefuture.com/market/ws"
_RETRYABLE_HTTP_STATUS_CODES = {418, 429, 500, 502, 503, 504}
_BAN_UNTIL_RE = re.compile(r"banned until (\d+)", re.IGNORECASE)


def sign_query(*, secret: str, query: str) -> str:
    return hmac.new(secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()


_SENSITIVE_QUERY_KEYS = {
    "apikey",
    "api_key",
    "authorization",
    "listenkey",
    "secret",
    "signature",
    "token",
}


def _sanitize_url_for_logs(url: str) -> str:
    parts = urlsplit(url)
    if not parts.query:
        return url
    filtered_params = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in _SENSITIVE_QUERY_KEYS
    ]
    if not filtered_params:
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", parts.fragment))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(filtered_params), parts.fragment))


@dataclass(frozen=True)
class BinanceRequest:
    method: str
    url: str
    headers: dict[str, str]
    body: str | None = None
    refresh: Callable[[], "BinanceRequest"] | None = None


class BinanceHttpError(HTTPError):
    def __init__(
        self,
        http_error: HTTPError,
        response_body: str,
        *,
        request_method: str = "UNKNOWN",
        request_url: str = "",
    ) -> None:
        url = request_url or http_error.__dict__.get("url") or http_error.__dict__.get("filename") or ""
        super().__init__(
            url=url,
            code=http_error.code,
            msg=http_error.msg,
            hdrs=http_error.hdrs,
            fp=None,
        )
        self.status_code = http_error.code
        self.response_body = response_body
        # Gateways can return plain text. Keep the original HTTP error in that case.
        try:
            payload = json.loads(response_body)
        except json.JSONDecodeError:
            payload = None
        self.error_payload: dict[str, object] = payload if isinstance(payload, dict) else {}
        self.request_method = request_method
        self.request_url = request_url

    def __str__(self) -> str:
        request_label = f"{self.request_method} {_sanitize_url_for_logs(self.request_url)}".strip()
        if self.response_body:
            return f"HTTP Error {self.status_code}: {self.msg} request={request_label} body={self.response_body}"
        return super().__str__()


def _retry_sleep_seconds(*, response_body: str, fallback_seconds: float) -> float:
    match = _BAN_UNTIL_RE.search(response_body or "")
    if match is None:
        return fallback_seconds
    try:
        banned_until_ms = int(match.group(1))
    except ValueError:
        return fallback_seconds
    now_ms = int(time.time() * 1000)
    ban_sleep_seconds = (banned_until_ms - now_ms) / 1000.0
    if ban_sleep_seconds <= 0:
        return fallback_seconds
    return max(fallback_seconds, ban_sleep_seconds + 1.0)


def rate_limit_backoff_seconds(exc: Exception, *, fallback_seconds: float = 120.0) -> float:
    status_code = getattr(exc, "status_code", getattr(exc, "code", None))
    if status_code not in {418, 429}:
        return 0.0
    return _retry_sleep_seconds(
        response_body=getattr(exc, "response_body", ""),
        fallback_seconds=fallback_seconds,
    )


class _KeepAliveResponse:
    def __init__(self, *, status: int, body: bytes, headers, connection_reused: bool) -> None:
        self.status = status
        self.connection_reused = connection_reused
        self.code = status
        self.headers = headers
        self._body = body

    def __enter__(self) -> "_KeepAliveResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def read(self) -> bytes:
        return self._body


class _KeepAliveHttpOpener:
    """Thread-safe persistent HTTP/HTTPS connection pool using only stdlib.

    Reuses warm TLS sockets across Binance REST calls, enables TCP_NODELAY for
    low-latency order submission, and requests gzip compression on responses.
    Falls back to urllib.request.urlopen if an environment proxy is configured.
    """

    def __init__(
        self,
        *,
        max_pool_size: int = 16,
        max_idle_seconds: float = 25.0,
    ) -> None:
        self._max_pool_size = max(1, max_pool_size)
        self._max_idle_seconds = max(1.0, max_idle_seconds)
        self._ssl_context = ssl.create_default_context()
        self._pool_lock = threading.Lock()
        self._pools: dict[tuple[str, str, int], queue.LifoQueue[tuple[http.client.HTTPConnection, float]]] = {}

    def _pool_for(self, key: tuple[str, str, int]) -> queue.LifoQueue[tuple[http.client.HTTPConnection, float]]:
        with self._pool_lock:
            pool = self._pools.get(key)
            if pool is None:
                pool = queue.LifoQueue(maxsize=self._max_pool_size)
                self._pools[key] = pool
            return pool

    def _checkout(self, *, scheme: str, host: str, port: int, timeout: float) -> tuple[http.client.HTTPConnection, bool]:
        pool = self._pool_for((scheme, host, port))
        now = time.monotonic()
        while True:
            try:
                conn, last_used = pool.get_nowait()
            except queue.Empty:
                break
            if (now - last_used) <= self._max_idle_seconds and conn.sock is not None:
                conn.timeout = timeout
                conn.sock.settimeout(timeout)
                return conn, True
            try:
                conn.close()
            except OSError:
                pass
        return self._create_connection(scheme=scheme, host=host, port=port, timeout=timeout), False

    def _create_connection(self, *, scheme: str, host: str, port: int, timeout: float) -> http.client.HTTPConnection:
        if scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                host,
                port=port,
                timeout=timeout,
                context=self._ssl_context,
            )
        else:
            conn = http.client.HTTPConnection(host, port=port, timeout=timeout)
        conn.connect()
        if conn.sock is not None:
            try:
                conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        return conn

    def _checkin(self, *, key: tuple[str, str, int], conn: http.client.HTTPConnection) -> None:
        if conn.sock is None:
            return
        pool = self._pool_for(key)
        try:
            pool.put_nowait((conn, time.monotonic()))
        except queue.Full:
            try:
                conn.close()
            except OSError:
                pass

    def close(self) -> None:
        with self._pool_lock:
            pools = list(self._pools.values())
            self._pools.clear()
        for pool in pools:
            while True:
                try:
                    conn, _ = pool.get_nowait()
                except queue.Empty:
                    break
                try:
                    conn.close()
                except OSError:
                    pass

    @staticmethod
    def _direct_target(url: str) -> tuple[str, str, int] | None:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        proxies = getproxies()
        if scheme not in {"http", "https"} or scheme in proxies or "all" in proxies:
            return None
        host = parts.hostname
        if not host:
            raise URLError("missing host in url")
        port = parts.port or (443 if scheme == "https" else 80)
        return scheme, host, port

    def preconnect(self, url: str, *, timeout: float, connections: int) -> None:
        key = self._direct_target(url)
        if key is None:
            return
        scheme, host, port = key
        # Hold the sockets until all checkouts finish so each one is distinct.
        ready: list[http.client.HTTPConnection] = []
        try:
            for _ in range(connections):
                conn, _reused = self._checkout(scheme=scheme, host=host, port=port, timeout=timeout)
                ready.append(conn)
        finally:
            for conn in ready:
                self._checkin(key=key, conn=conn)

    def __call__(self, request: Request, timeout: float = 10.0):
        key = self._direct_target(request.full_url)
        if key is None:
            return urlopen(request, timeout=timeout)
        scheme, host, port = key
        parts = urlsplit(request.full_url)
        target = parts.path or "/"
        if parts.query:
            target = f"{target}?{parts.query}"

        method = request.get_method().upper()
        headers = {key: value for key, value in request.header_items()}
        header_keys_lower = {key.lower() for key in headers}
        if "connection" not in header_keys_lower:
            headers["Connection"] = "keep-alive"
        if "accept-encoding" not in header_keys_lower:
            headers["Accept-Encoding"] = "gzip"
        if request.data is not None and "content-type" not in header_keys_lower:
            headers["Content-Type"] = "application/x-www-form-urlencoded"

        # Allow a single silent reconnect if an idle keep-alive socket was
        # closed by the server before an idempotent request completed.
        max_socket_attempts = 2 if method in {"GET", "DELETE", "PUT"} else 1
        for socket_attempt in range(max_socket_attempts):
            conn, reused = self._checkout(scheme=scheme, host=host, port=port, timeout=timeout)
            try:
                conn.request(method, target, body=request.data, headers=headers)
                response = conn.getresponse()
                raw_body = response.read()
                status = response.status
                reason = response.reason
                resp_headers = response.headers
                will_close = response.will_close
            except (http.client.RemoteDisconnected, http.client.BadStatusLine, ConnectionResetError, BrokenPipeError) as exc:
                try:
                    conn.close()
                except OSError:
                    pass
                if reused and socket_attempt + 1 < max_socket_attempts:
                    continue
                raise URLError(exc) from exc
            except TimeoutError:
                try:
                    conn.close()
                except OSError:
                    pass
                raise
            except (OSError, http.client.HTTPException) as exc:
                try:
                    conn.close()
                except OSError:
                    pass
                raise URLError(exc) from exc

            if will_close:
                try:
                    conn.close()
                except OSError:
                    pass
            else:
                self._checkin(key=key, conn=conn)

            if resp_headers.get("Content-Encoding", "").lower() == "gzip" and raw_body:
                raw_body = gzip.decompress(raw_body)
            if status >= 400:
                raise HTTPError(
                    url=request.full_url,
                    code=status,
                    msg=reason,
                    hdrs=resp_headers,
                    fp=io.BytesIO(raw_body),
                )
            return _KeepAliveResponse(status=status, body=raw_body, headers=resp_headers, connection_reused=reused)
        raise URLError("failed to execute HTTP request")


class BinanceRestClient:
    def __init__(
        self,
        *,
        api_key: str,
        api_secret: str,
        base_url: str = BINANCE_FAPI_BASE_URL,
        opener=None,
        retry_delays: tuple[float, ...] = (),
        allow_non_idempotent_retries: bool = False,
        read_retry_delays: tuple[float, ...] = (0.5, 1.5),
        sleep_fn=None,
        timeout_seconds: float = 10.0,
        logger: object | None = None,
    ) -> None:
        self.api_key = api_key
        self.api_secret = api_secret
        self.base_url = base_url.rstrip("/")
        self._owned_opener: _KeepAliveHttpOpener | None = None
        if opener is None:
            self._owned_opener = _KeepAliveHttpOpener()
            self.opener = self._owned_opener
        else:
            self.opener = opener
        self.supports_concurrent_requests = self._owned_opener is not None
        self.retry_delays = retry_delays
        self.allow_non_idempotent_retries = allow_non_idempotent_retries
        self.read_retry_delays = read_retry_delays
        self.sleep_fn = sleep_fn or time.sleep
        self.timeout_seconds = timeout_seconds
        self.logger = logger or logging.getLogger(__name__)

    def close(self) -> None:
        if self._owned_opener is not None:
            self._owned_opener.close()

    def preconnect(self, *, connections: int = 1) -> None:
        """Open the transport only. Sign and send at the actual tick."""
        if self._owned_opener is None:
            return
        try:
            self._owned_opener.preconnect(
                self.base_url, timeout=min(2.0, self.timeout_seconds), connections=connections,
            )
        except OSError as exc:
            # The scheduled request can still open its own connection.
            emit_structured_log(self.logger, service="binance-client", event="preconnect-failed",
                                level="WARN", error=str(exc))

    def _headers(self) -> dict[str, str]:
        return {"X-MBX-APIKEY": self.api_key}

    def build_public_request(self, *, path: str, params: dict[str, str] | None = None) -> BinanceRequest:
        query = urlencode(params or {})
        suffix = f"?{query}" if query else ""
        return BinanceRequest(
            method="GET",
            url=f"{self.base_url}{path}{suffix}",
            headers=self._headers(),
        )

    def build_api_key_request(self, *, method: str, path: str, params: dict[str, str] | None = None) -> BinanceRequest:
        body = urlencode(params or {}) or None
        return BinanceRequest(
            method=method,
            url=f"{self.base_url}{path}",
            headers=self._headers(),
            body=body,
        )

    def build_signed_request(
        self,
        *,
        method: str,
        path: str,
        params: dict[str, str],
        timestamp_ms: int | None = None,
    ) -> BinanceRequest:
        signed_params = dict(params)
        signed_params["timestamp"] = str(timestamp_ms if timestamp_ms is not None else int(time.time() * 1000))
        query = urlencode(signed_params)
        signature = sign_query(secret=self.api_secret, query=query)
        signed_query = f"{query}&signature={signature}"
        upper_method = method.upper()
        refresh = (
            None
            if timestamp_ms is not None
            else lambda: self.build_signed_request(method=method, path=path, params=params)
        )
        if upper_method in {"GET", "DELETE"}:
            return BinanceRequest(
                method=upper_method,
                url=f"{self.base_url}{path}?{signed_query}",
                headers=self._headers(),
                body=None,
                refresh=refresh,
            )
        return BinanceRequest(
            method=upper_method,
            url=f"{self.base_url}{path}",
            headers=self._headers(),
            body=signed_query,
            refresh=refresh,
        )

    def new_order(self, **params: str) -> BinanceRequest:
        return self.build_signed_request(method="POST", path="/fapi/v1/order", params=params)

    def new_algo_order(self, **params: str) -> BinanceRequest:
        algo_params = dict(params)
        algo_params["algoType"] = algo_params.get("algoType", "CONDITIONAL")
        if "stopPrice" in algo_params:
            algo_params["triggerPrice"] = algo_params.pop("stopPrice")
        if "newClientOrderId" in algo_params:
            algo_params["clientAlgoId"] = algo_params.pop("newClientOrderId")
        return self.build_signed_request(method="POST", path="/fapi/v1/algoOrder", params=algo_params)

    def send(self, request: BinanceRequest) -> dict:
        retry_delays = self.retry_delays
        method = request.method.upper()
        if method not in {"GET", "DELETE"} and not self.allow_non_idempotent_retries:
            retry_delays = ()
        elif not retry_delays and method in {"GET", "DELETE"}:
            retry_delays = self.read_retry_delays
        attempts = len(retry_delays) + 1
        timestamp_retried = False
        for attempt in range(attempts):
            attempt_request = request if attempt == 0 or request.refresh is None else request.refresh()
            raw_request = Request(
                url=attempt_request.url,
                headers=attempt_request.headers,
                data=attempt_request.body.encode("utf-8") if attempt_request.body is not None else None,
                method=attempt_request.method,
            )
            attempt_started_at = time.perf_counter()
            try:
                try:
                    response_context = self.opener(raw_request, timeout=self.timeout_seconds)
                except TypeError:
                    response_context = self.opener(raw_request)
                with response_context as response:
                    payload = json.loads(response.read().decode("utf-8"))
                    elapsed_ms = int((time.perf_counter() - attempt_started_at) * 1000)
                    emit_structured_log(
                        self.logger,
                        service="binance-client",
                        event="request",
                        method=attempt_request.method,
                        endpoint=urlsplit(attempt_request.url).path,
                        attempt=attempt + 1,
                        retries=attempt,
                        elapsed_ms=elapsed_ms,
                        status_code=getattr(response, "status", getattr(response, "code", None)),
                        connection_reused=getattr(response, "connection_reused", None),
                    )
                    return payload
            except HTTPError as exc:
                response_body = ""
                if exc.fp is not None:
                    response_body = exc.fp.read().decode("utf-8", errors="replace")
                elapsed_ms = int((time.perf_counter() - attempt_started_at) * 1000)
                error = BinanceHttpError(
                    exc,
                    response_body,
                    request_method=attempt_request.method,
                    request_url=attempt_request.url,
                )
                retry_timestamp = (
                    method == "GET"
                    and request.refresh is not None
                    and not timestamp_retried
                    and exc.code == 400
                    and error.error_payload.get("code") == -1021
                )
                if attempt < len(retry_delays) and (retry_timestamp or exc.code in _RETRYABLE_HTTP_STATUS_CODES):
                    if retry_timestamp:
                        timestamp_retried = True
                    sleep_seconds = retry_delays[attempt]
                    if exc.code in {418, 429}:
                        sleep_seconds = _retry_sleep_seconds(
                            response_body=response_body,
                            fallback_seconds=sleep_seconds,
                        )
                    emit_structured_log(
                        self.logger,
                        service="binance-client",
                        event="request-retry",
                        level="WARNING",
                        method=attempt_request.method,
                        endpoint=urlsplit(attempt_request.url).path,
                        attempt=attempt + 1,
                        retries=len(retry_delays),
                        elapsed_ms=elapsed_ms,
                        status_code=exc.code,
                        response_body=response_body,
                        sleep_seconds=sleep_seconds,
                    )
                    self.sleep_fn(sleep_seconds)
                    continue
                emit_structured_log(
                    self.logger,
                    service="binance-client",
                    event="request-failed",
                    level="ERROR",
                    method=attempt_request.method,
                    endpoint=urlsplit(attempt_request.url).path,
                    attempt=attempt + 1,
                    retries=len(retry_delays),
                    elapsed_ms=elapsed_ms,
                    status_code=exc.code,
                    response_body=response_body,
                )
                raise error from exc
            except (URLError, TimeoutError) as exc:
                elapsed_ms = int((time.perf_counter() - attempt_started_at) * 1000)
                if attempt >= len(retry_delays):
                    emit_structured_log(
                        self.logger,
                        service="binance-client",
                        event="request-failed",
                        level="ERROR",
                        method=attempt_request.method,
                        endpoint=urlsplit(attempt_request.url).path,
                        attempt=attempt + 1,
                        retries=len(retry_delays),
                        elapsed_ms=elapsed_ms,
                        error=str(exc),
                    )
                    raise
                emit_structured_log(
                    self.logger,
                    service="binance-client",
                    event="request-retry",
                    level="WARNING",
                    method=attempt_request.method,
                    endpoint=urlsplit(attempt_request.url).path,
                    attempt=attempt + 1,
                    retries=len(retry_delays),
                    elapsed_ms=elapsed_ms,
                    error=str(exc),
                    sleep_seconds=retry_delays[attempt],
                )
                self.sleep_fn(retry_delays[attempt])

    def fetch_exchange_info(self) -> dict:
        return self.send(self.build_public_request(path="/fapi/v1/exchangeInfo"))

    def create_listen_key(self) -> dict:
        return self.send(self.build_api_key_request(method="POST", path="/fapi/v1/listenKey"))

    def keepalive_listen_key(self, *, listen_key: str) -> dict:
        _ = listen_key
        return self.send(
            self.build_api_key_request(
                method="PUT",
                path="/fapi/v1/listenKey",
            )
        )

    def close_listen_key(self, *, listen_key: str) -> dict:
        _ = listen_key
        return self.send(
            self.build_api_key_request(
                method="DELETE",
                path="/fapi/v1/listenKey",
            )
        )

    def fetch_ticker_price(self, *, symbol: str) -> dict:
        return self.send(
            self.build_public_request(
                path="/fapi/v2/ticker/price",
                params={"symbol": symbol},
            )
        )

    def fetch_ticker_prices(self) -> list[dict]:
        return self.send(
            self.build_public_request(
                path="/fapi/v2/ticker/price",
            )
        )

    def fetch_klines(
        self,
        *,
        symbol: str,
        interval: str,
        limit: int,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
    ) -> list:
        params = {
            "symbol": symbol,
            "interval": interval,
            "limit": str(limit),
        }
        if start_time_ms is not None:
            params["startTime"] = str(start_time_ms)
        if end_time_ms is not None:
            params["endTime"] = str(end_time_ms)
        return self.send(
            self.build_public_request(
                path="/fapi/v1/klines",
                params=params,
            )
        )

    def fetch_position_risk(self, *, symbol: str | None = None, timestamp_ms: int | None = None) -> list:
        params: dict[str, str] = {}
        if symbol is not None:
            params["symbol"] = symbol
        request = self.build_signed_request(
            method="GET",
            path="/fapi/v3/positionRisk",
            params=params,
            timestamp_ms=timestamp_ms,
        )
        return self.send(request)

    def fetch_open_orders(self, *, symbol: str | None = None, timestamp_ms: int | None = None) -> list:
        params: dict[str, str] = {}
        if symbol is not None:
            params["symbol"] = symbol
        request = self.build_signed_request(
            method="GET",
            path="/fapi/v1/openOrders",
            params=params,
            timestamp_ms=timestamp_ms,
        )
        return self.send(request)

    def fetch_order(
        self,
        *,
        symbol: str,
        order_id: int | str | None = None,
        orig_client_order_id: str | None = None,
        timestamp_ms: int | None = None,
    ) -> dict:
        params: dict[str, str] = {"symbol": symbol}
        if order_id is not None:
            params["orderId"] = str(order_id)
        if orig_client_order_id is not None:
            params["origClientOrderId"] = orig_client_order_id
        request = self.build_signed_request(
            method="GET",
            path="/fapi/v1/order",
            params=params,
            timestamp_ms=timestamp_ms,
        )
        return self.send(request)

    def fetch_open_algo_orders(self, *, symbol: str | None = None, timestamp_ms: int | None = None) -> list:
        params: dict[str, str] = {}
        if symbol is not None:
            params["symbol"] = symbol
        request = self.build_signed_request(
            method="GET",
            path="/fapi/v1/openAlgoOrders",
            params=params,
            timestamp_ms=timestamp_ms,
        )
        return self.send(request)

    def fetch_account_info(self, *, timestamp_ms: int | None = None) -> dict:
        request = self.build_signed_request(
            method="GET",
            path="/fapi/v3/account",
            params={},
            timestamp_ms=timestamp_ms,
        )
        return self.send(request)

    def fetch_income_history(
        self,
        *,
        income_type: str | None = None,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        limit: int | None = None,
        timestamp_ms: int | None = None,
    ) -> list[dict]:
        params: dict[str, str] = {}
        if income_type is not None:
            params["incomeType"] = income_type
        if start_time_ms is not None:
            params["startTime"] = str(start_time_ms)
        if end_time_ms is not None:
            params["endTime"] = str(end_time_ms)
        if limit is not None:
            params["limit"] = str(limit)
        request = self.build_signed_request(
            method="GET",
            path="/fapi/v1/income",
            params=params,
            timestamp_ms=timestamp_ms,
        )
        return self.send(request)

    def fetch_user_trades(
        self,
        *,
        symbol: str,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        from_id: int | None = None,
        limit: int | None = None,
        timestamp_ms: int | None = None,
    ) -> list[dict]:
        params: dict[str, str] = {"symbol": symbol}
        if start_time_ms is not None:
            params["startTime"] = str(start_time_ms)
        if end_time_ms is not None:
            params["endTime"] = str(end_time_ms)
        if from_id is not None:
            params["fromId"] = str(from_id)
        if limit is not None:
            params["limit"] = str(limit)
        request = self.build_signed_request(
            method="GET",
            path="/fapi/v1/userTrades",
            params=params,
            timestamp_ms=timestamp_ms,
        )
        return self.send(request)

    def fetch_all_orders(
        self,
        *,
        symbol: str,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        limit: int | None = None,
        timestamp_ms: int | None = None,
    ) -> list[dict]:
        params: dict[str, str] = {"symbol": symbol}
        if start_time_ms is not None:
            params["startTime"] = str(start_time_ms)
        if end_time_ms is not None:
            params["endTime"] = str(end_time_ms)
        if limit is not None:
            params["limit"] = str(limit)
        request = self.build_signed_request(
            method="GET",
            path="/fapi/v1/allOrders",
            params=params,
            timestamp_ms=timestamp_ms,
        )
        return self.send(request)

    def cancel_open_orders(self, *, symbol: str, timestamp_ms: int | None = None) -> list:
        request = self.build_signed_request(
            method="DELETE",
            path="/fapi/v1/allOpenOrders",
            params={"symbol": symbol},
            timestamp_ms=timestamp_ms,
        )
        return self.send(request)

    def cancel_order(self, *, symbol: str, order_id: int, timestamp_ms: int | None = None) -> dict:
        request = self.build_signed_request(
            method="DELETE",
            path="/fapi/v1/order",
            params={
                "symbol": symbol,
                "orderId": str(order_id),
            },
            timestamp_ms=timestamp_ms,
        )
        return self.send(request)

    def cancel_algo_order(
        self,
        *,
        algo_id: int | None = None,
        client_algo_id: str | None = None,
        timestamp_ms: int | None = None,
    ) -> dict:
        params: dict[str, str] = {}
        if algo_id is not None:
            params["algoId"] = str(algo_id)
        if client_algo_id is not None:
            params["clientAlgoId"] = client_algo_id
        request = self.build_signed_request(
            method="DELETE",
            path="/fapi/v1/algoOrder",
            params=params,
            timestamp_ms=timestamp_ms,
        )
        return self.send(request)

    def fetch_position_mode(self, *, timestamp_ms: int | None = None) -> dict:
        request = self.build_signed_request(
            method="GET",
            path="/fapi/v1/positionSide/dual",
            params={},
            timestamp_ms=timestamp_ms,
        )
        return self.send(request)
