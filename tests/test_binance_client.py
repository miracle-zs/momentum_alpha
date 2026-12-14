import sys
import unittest
from pathlib import Path
import json
from io import BytesIO
from urllib.error import HTTPError, URLError
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


class BinanceClientTests(unittest.TestCase):
    @patch("momentum_alpha.binance_client.getproxies", return_value={})
    @patch("momentum_alpha.binance_client.http.client.HTTPSConnection")
    def test_partial_preconnect_keeps_first_connection_available(self, https, proxies) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        client = BinanceRestClient(api_key="", api_secret="", logger=lambda line: None)
        self.addCleanup(client.close)
        first = Mock()
        first.getresponse.return_value = Mock(status=200, headers={}, will_close=False, read=Mock(return_value=b"[]"))
        https.side_effect = [first, TimeoutError("second connection failed")]
        client.preconnect(connections=2)
        self.assertEqual(https.call_count, 2)
        first.request.assert_not_called()
        self.assertEqual(client.fetch_ticker_prices(), [])
        first.request.assert_called_once()

    @patch("momentum_alpha.binance_client.getproxies", return_value={})
    @patch("momentum_alpha.binance_client.http.client.HTTPSConnection")
    def test_preconnect_reuses_tls_without_sending_a_request(self, https, proxies) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        logs = []
        client = BinanceRestClient(api_key="key", api_secret="secret", logger=logs.append)
        self.addCleanup(client.close)
        conn = https.return_value
        conn.getresponse.return_value = Mock(
            status=200, headers={}, will_close=False, read=Mock(return_value=b"[]"),
        )
        client.preconnect()
        conn.connect.assert_called_once()
        conn.request.assert_not_called()
        self.assertEqual(client.fetch_ticker_prices(), [])
        https.assert_called_once()
        conn.request.assert_called_once()
        conn.sock.settimeout.assert_called_with(client.timeout_seconds)
        self.assertIn("connection_reused=true", logs[-1])

    @patch("momentum_alpha.binance_client.getproxies", return_value={})
    @patch("momentum_alpha.binance_client.http.client.HTTPSConnection")
    def test_failed_preconnect_leaves_next_read_available(self, https, proxies) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        logs = []
        client = BinanceRestClient(api_key="key", api_secret="secret", logger=logs.append)
        self.addCleanup(client.close)
        conn = https.return_value
        conn.connect.side_effect = [TimeoutError("timeout"), None]
        conn.getresponse.return_value = Mock(
            status=200, headers={}, will_close=False, read=Mock(return_value=b"[]"),
        )
        client.preconnect()
        self.assertIn("event=preconnect-failed", logs[-1])
        self.assertEqual(client.fetch_ticker_prices(), [])
        self.assertEqual(https.call_count, 2)
        conn.request.assert_called_once()
        self.assertIn("connection_reused=false", logs[-1])

    @patch("momentum_alpha.binance_client.http.client.HTTPSConnection")
    def test_preconnect_respects_proxies_and_custom_opener(self, https) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        with patch("momentum_alpha.binance_client.getproxies", return_value={"https": "proxy"}):
            BinanceRestClient(api_key="", api_secret="").preconnect()
        opener = Mock()
        BinanceRestClient(api_key="", api_secret="", opener=opener).preconnect()
        opener.assert_not_called()
        https.assert_not_called()

    def test_expired_signed_query_is_signed_again_before_retry(self) -> None:
        from urllib.parse import parse_qs, urlsplit
        from momentum_alpha.binance_client import BinanceRestClient, sign_query

        opener = Mock(side_effect=[
            HTTPError("https://example.test", 400, "Bad Request", {}, BytesIO(b'{"code":-1021}')),
            BytesIO(b'[{"algoId":7}]'),
        ])
        sleeps = []
        client = BinanceRestClient(
            api_key="key", api_secret="secret", opener=opener, sleep_fn=sleeps.append, logger=lambda line: None,
        )
        with patch("momentum_alpha.binance_client.time.time", side_effect=[1700000000, 1700000006]):
            self.assertEqual(client.fetch_open_algo_orders(symbol="BTCUSDT"), [{"algoId": 7}])
        self.assertEqual(sleeps, [0.5])
        self.assertEqual(opener.call_count, 2)
        for call, timestamp in zip(opener.call_args_list, ("1700000000000", "1700000006000"), strict=True):
            query, signature = urlsplit(call.args[0].full_url).query.split("&signature=")
            self.assertEqual(parse_qs(query), {"symbol": ["BTCUSDT"], "timestamp": [timestamp]})
            self.assertEqual(signature, sign_query(secret="secret", query=query))

    def test_timestamp_retry_is_bounded_and_excludes_writes_and_fixed_timestamps(self) -> None:
        from momentum_alpha.binance_client import BinanceHttpError, BinanceRestClient

        expired = b'{"code":-1021}'
        for method, timestamp, body, delays, attempts in [
            ("GET", None, expired, (0, 0), 2),
            ("GET", None, expired, (), 1),
            ("GET", 1700000000000, expired, (0, 0), 1),
            ("GET", None, b'{"code":-2013,"msg":"-1021"}', (0, 0), 1),
            ("GET", None, b"Bad Request", (0, 0), 1),
            ("POST", None, expired, (0, 0), 1),
            ("DELETE", None, expired, (0, 0), 1),
            ("PUT", None, expired, (0, 0), 1),
        ]:
            with self.subTest(method=method, timestamp=timestamp, body=body, delays=delays):
                opener = Mock(side_effect=[
                    HTTPError("https://example.test", 400, "Bad Request", {}, BytesIO(body)) for _ in range(3)
                ])
                client = BinanceRestClient(
                    api_key="key", api_secret="secret", opener=opener, retry_delays=delays, read_retry_delays=delays,
                    allow_non_idempotent_retries=True, logger=lambda line: None,
                )
                request = client.build_signed_request(
                    method=method, path="/fapi/v1/order", params={}, timestamp_ms=timestamp,
                )
                with self.assertRaises(BinanceHttpError) as raised:
                    client.send(request)
                self.assertEqual(raised.exception.response_body, body.decode())
                self.assertEqual(opener.call_count, attempts)

    def test_signed_query_uses_hmac_sha256_signature(self) -> None:
        from momentum_alpha.binance_client import sign_query

        query = "symbol=BTCUSDT&timestamp=1700000000000"
        signature = sign_query(secret="secret", query=query)
        self.assertEqual(signature, "6244d11c958f45ac56733152cb3cb1831d23a2b3709b3a88b8b42a072aceb410")

    def test_public_request_builds_expected_url(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        client = BinanceRestClient(api_key="key", api_secret="secret")
        request = client.build_public_request(path="/fapi/v1/exchangeInfo")
        self.assertEqual(request.url, "https://fapi.binance.com/fapi/v1/exchangeInfo")
        self.assertEqual(request.headers["X-MBX-APIKEY"], "key")

    def test_testnet_client_uses_testnet_base_url(self) -> None:
        from momentum_alpha.binance_client import BINANCE_TESTNET_FAPI_BASE_URL, BinanceRestClient

        client = BinanceRestClient(api_key="key", api_secret="secret", base_url=BINANCE_TESTNET_FAPI_BASE_URL)
        request = client.build_public_request(path="/fapi/v1/exchangeInfo")
        self.assertEqual(request.url, "https://testnet.binancefuture.com/fapi/v1/exchangeInfo")

    def test_signed_request_appends_timestamp_and_signature(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        client = BinanceRestClient(api_key="key", api_secret="secret")
        request = client.build_signed_request(
            method="POST",
            path="/fapi/v1/order",
            params={"symbol": "BTCUSDT", "side": "BUY"},
            timestamp_ms=1700000000000,
        )
        self.assertIn("timestamp=1700000000000", request.body)
        self.assertIn("signature=", request.body)
        self.assertEqual(request.method, "POST")

    def test_send_parses_json_response(self) -> None:
        from momentum_alpha.binance_client import BinanceRequest, BinanceRestClient

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self) -> bytes:
                return json.dumps({"serverTime": 1700000000000}).encode("utf-8")

        class FakeOpener:
            def __call__(self, request):
                self.request = request
                return FakeResponse()

        opener = FakeOpener()
        client = BinanceRestClient(api_key="key", api_secret="secret", opener=opener)
        response = client.send(
            BinanceRequest(
                method="GET",
                url="https://fapi.binance.com/fapi/v1/time",
                headers={"X-MBX-APIKEY": "key"},
            )
        )
        self.assertEqual(response["serverTime"], 1700000000000)
        self.assertEqual(opener.request.full_url, "https://fapi.binance.com/fapi/v1/time")

    def test_fetch_exchange_info_uses_public_endpoint(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        class FakeClient(BinanceRestClient):
            def __init__(self) -> None:
                super().__init__(api_key="key", api_secret="secret")
                self.requests = []

            def send(self, request):
                self.requests.append(request)
                return {"symbols": []}

        client = FakeClient()
        payload = client.fetch_exchange_info()
        self.assertEqual(payload, {"symbols": []})
        self.assertEqual(client.requests[0].url, "https://fapi.binance.com/fapi/v1/exchangeInfo")

    def test_send_retries_after_url_error(self) -> None:
        from momentum_alpha.binance_client import BinanceRequest, BinanceRestClient

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self) -> bytes:
                return json.dumps({"ok": True}).encode("utf-8")

        class FlakyOpener:
            def __init__(self) -> None:
                self.calls = 0

            def __call__(self, request):
                self.calls += 1
                if self.calls == 1:
                    raise URLError("temporary")
                return FakeResponse()

        sleeps = []
        opener = FlakyOpener()
        client = BinanceRestClient(
            api_key="key",
            api_secret="secret",
            opener=opener,
            retry_delays=(0.5,),
            sleep_fn=lambda seconds: sleeps.append(seconds),
        )
        payload = client.send(
            BinanceRequest(
                method="GET",
                url="https://fapi.binance.com/fapi/v1/time",
                headers={"X-MBX-APIKEY": "key"},
            )
        )
        self.assertEqual(payload["ok"], True)
        self.assertEqual(opener.calls, 2)
        self.assertEqual(sleeps, [0.5])

    def test_default_read_retry_budget_does_not_apply_to_post(self) -> None:
        from momentum_alpha.binance_client import BinanceRequest, BinanceRestClient

        class AlwaysFailOpener:
            def __init__(self) -> None:
                self.calls = 0

            def __call__(self, request):
                self.calls += 1
                raise URLError("temporary")

        opener = AlwaysFailOpener()
        client = BinanceRestClient(
            api_key="key",
            api_secret="secret",
            opener=opener,
            retry_delays=(0,),
        )

        with self.assertRaises(URLError):
            client.send(
                BinanceRequest(
                    method="POST",
                    url="https://fapi.binance.com/fapi/v1/order",
                    headers={},
                    body="symbol=BTCUSDT",
                )
            )

        self.assertEqual(opener.calls, 1)

    def test_send_retries_after_http_error_429(self) -> None:
        from momentum_alpha.binance_client import BinanceRequest, BinanceRestClient

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self) -> bytes:
                return json.dumps({"ok": True}).encode("utf-8")

        class FlakyOpener:
            def __init__(self) -> None:
                self.calls = 0

            def __call__(self, request, timeout=None):
                self.calls += 1
                if self.calls == 1:
                    raise HTTPError(
                        url=request.full_url,
                        code=429,
                        msg="Too Many Requests",
                        hdrs=None,
                        fp=BytesIO(b'{"code":-1003,"msg":"Too many requests"}'),
                    )
                return FakeResponse()

        sleeps = []
        opener = FlakyOpener()
        client = BinanceRestClient(
            api_key="key",
            api_secret="secret",
            opener=opener,
            retry_delays=(0.5,),
            sleep_fn=lambda seconds: sleeps.append(seconds),
        )
        payload = client.send(
            BinanceRequest(
                method="GET",
                url="https://fapi.binance.com/fapi/v1/time",
                headers={"X-MBX-APIKEY": "key"},
            )
        )
        self.assertEqual(payload["ok"], True)
        self.assertEqual(opener.calls, 2)
        self.assertEqual(sleeps, [0.5])

    def test_signed_request_refreshes_timestamp_between_retries(self) -> None:
        from urllib.parse import parse_qs

        from momentum_alpha.binance_client import BinanceRestClient

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self) -> bytes:
                return json.dumps({"ok": True}).encode("utf-8")

        class FlakyOpener:
            def __init__(self) -> None:
                self.bodies = []

            def __call__(self, request, timeout=None):
                self.bodies.append(request.data.decode("utf-8"))
                if len(self.bodies) == 1:
                    raise HTTPError(
                        url=request.full_url,
                        code=429,
                        msg="Too Many Requests",
                        hdrs=None,
                        fp=BytesIO(b'{"code":-1003,"msg":"Too many requests"}'),
                    )
                return FakeResponse()

        opener = FlakyOpener()
        client = BinanceRestClient(
            api_key="key",
            api_secret="secret",
            opener=opener,
            retry_delays=(0,),
            allow_non_idempotent_retries=True,
            sleep_fn=lambda seconds: None,
        )
        with patch("momentum_alpha.binance_client.time.time", side_effect=[1700000000.0, 1700000001.0, 1700000001.0]):
            payload = client.send(client.new_order(symbol="BTCUSDT", side="BUY"))

        first_timestamp = parse_qs(opener.bodies[0])["timestamp"][0]
        second_timestamp = parse_qs(opener.bodies[1])["timestamp"][0]
        self.assertEqual(payload["ok"], True)
        self.assertEqual(first_timestamp, "1700000000000")
        self.assertEqual(second_timestamp, "1700000001000")

    def test_send_waits_until_ban_lifts_for_http_error_418(self) -> None:
        from momentum_alpha.binance_client import BinanceRequest, BinanceRestClient

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self) -> bytes:
                return json.dumps({"ok": True}).encode("utf-8")

        class FlakyOpener:
            def __init__(self) -> None:
                self.calls = 0

            def __call__(self, request, timeout=None):
                self.calls += 1
                if self.calls == 1:
                    raise HTTPError(
                        url=request.full_url,
                        code=418,
                        msg="I'm a teapot",
                        hdrs=None,
                        fp=BytesIO(
                            b'{"code":-1003,"msg":"Way too many requests; IP(1.2.3.4) banned until 2000000. Please use the websocket for live updates to avoid bans."}'
                        ),
                    )
                return FakeResponse()

        sleeps = []
        opener = FlakyOpener()
        client = BinanceRestClient(
            api_key="key",
            api_secret="secret",
            opener=opener,
            retry_delays=(0.5,),
            sleep_fn=lambda seconds: sleeps.append(seconds),
        )
        with patch("momentum_alpha.binance_client.time.time", return_value=1999.0):
            payload = client.send(
                BinanceRequest(
                    method="GET",
                    url="https://fapi.binance.com/fapi/v1/time",
                    headers={"X-MBX-APIKEY": "key"},
                )
            )
        self.assertEqual(payload["ok"], True)
        self.assertEqual(opener.calls, 2)
        self.assertEqual(sleeps, [2.0])

    def test_send_logs_request_metrics(self) -> None:
        from momentum_alpha.binance_client import BinanceRequest, BinanceRestClient

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self) -> bytes:
                return json.dumps({"ok": True}).encode("utf-8")

        class FakeOpener:
            def __call__(self, request, timeout=None):
                self.request = request
                return FakeResponse()

        client = BinanceRestClient(api_key="key", api_secret="secret", opener=FakeOpener())
        with self.assertLogs("momentum_alpha.binance_client", level="INFO") as logs:
            payload = client.send(
                BinanceRequest(
                    method="GET",
                    url="https://fapi.binance.com/fapi/v1/time",
                    headers={"X-MBX-APIKEY": "key"},
                )
            )

        self.assertTrue(payload["ok"])
        self.assertTrue(any("service=binance-client" in line and "event=request" in line for line in logs.output))
        self.assertTrue(any("endpoint=/fapi/v1/time" in line for line in logs.output))
        self.assertTrue(any("elapsed_ms=" in line for line in logs.output))

    def test_send_passes_timeout_to_opener(self) -> None:
        from momentum_alpha.binance_client import BinanceRequest, BinanceRestClient

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self) -> bytes:
                return json.dumps({"ok": True}).encode("utf-8")

        class TimeoutCapturingOpener:
            def __call__(self, request, timeout=None):
                self.timeout = timeout
                return FakeResponse()

        opener = TimeoutCapturingOpener()
        client = BinanceRestClient(
            api_key="key",
            api_secret="secret",
            opener=opener,
            timeout_seconds=12.5,
        )
        payload = client.send(
            BinanceRequest(
                method="GET",
                url="https://fapi.binance.com/fapi/v1/time",
                headers={"X-MBX-APIKEY": "key"},
            )
        )
        self.assertEqual(payload["ok"], True)
        self.assertEqual(opener.timeout, 12.5)

    def test_send_raises_after_retry_budget_exhausted(self) -> None:
        from momentum_alpha.binance_client import BinanceRequest, BinanceRestClient

        class AlwaysFailOpener:
            def __call__(self, request):
                raise URLError("down")

        sleeps = []
        client = BinanceRestClient(
            api_key="key",
            api_secret="secret",
            opener=AlwaysFailOpener(),
            retry_delays=(0.1, 0.2),
            sleep_fn=lambda seconds: sleeps.append(seconds),
        )
        with self.assertRaises(URLError):
            client.send(
                BinanceRequest(
                    method="GET",
                    url="https://fapi.binance.com/fapi/v1/time",
                    headers={"X-MBX-APIKEY": "key"},
                )
            )
        self.assertEqual(sleeps, [0.1, 0.2])

    def test_send_raises_binance_http_error_with_response_body(self) -> None:
        from momentum_alpha.binance_client import BinanceHttpError, BinanceRequest, BinanceRestClient

        class HttpFailOpener:
            def __call__(self, request, timeout=None):
                raise HTTPError(
                    url=f"{request.full_url}?timestamp=1700000000000&signature=abc123",
                    code=403,
                    msg="Forbidden",
                    hdrs=None,
                    fp=BytesIO(b'{"code":-2015,"msg":"Invalid API-key, IP, or permissions for action."}'),
                )

        client = BinanceRestClient(
            api_key="key",
            api_secret="secret",
            opener=HttpFailOpener(),
        )
        with self.assertRaises(BinanceHttpError) as context:
            client.send(
                BinanceRequest(
                    method="GET",
                    url="https://fapi.binance.com/fapi/v3/positionRisk?symbol=BTCUSDT&timestamp=1700000000000&signature=abc123",
                    headers={"X-MBX-APIKEY": "key"},
                )
            )
        self.assertEqual(context.exception.status_code, 403)
        self.assertIn("Invalid API-key", context.exception.response_body)
        self.assertIn("/fapi/v3/positionRisk", str(context.exception))
        self.assertIn("symbol=BTCUSDT", str(context.exception))
        self.assertNotIn("signature=abc123", str(context.exception))

    def test_fetch_ticker_price_uses_symbol_query(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        class FakeClient(BinanceRestClient):
            def __init__(self) -> None:
                super().__init__(api_key="key", api_secret="secret")
                self.requests = []

            def send(self, request):
                self.requests.append(request)
                return {"symbol": "BTCUSDT", "price": "61234.56"}

        client = FakeClient()
        payload = client.fetch_ticker_price(symbol="BTCUSDT")
        self.assertEqual(payload["symbol"], "BTCUSDT")
        self.assertIn("symbol=BTCUSDT", client.requests[0].url)
        self.assertIn("/fapi/v2/ticker/price", client.requests[0].url)

    def test_fetch_ticker_prices_without_symbol_uses_batch_endpoint(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        class FakeClient(BinanceRestClient):
            def __init__(self) -> None:
                super().__init__(api_key="key", api_secret="secret")
                self.requests = []

            def send(self, request):
                self.requests.append(request)
                return [{"symbol": "BTCUSDT", "price": "61234.56"}]

        client = FakeClient()
        payload = client.fetch_ticker_prices()
        self.assertEqual(payload[0]["symbol"], "BTCUSDT")
        self.assertEqual(client.requests[0].url, "https://fapi.binance.com/fapi/v2/ticker/price")

    def test_fetch_klines_uses_interval_and_limit(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        class FakeClient(BinanceRestClient):
            def __init__(self) -> None:
                super().__init__(api_key="key", api_secret="secret")
                self.requests = []

            def send(self, request):
                self.requests.append(request)
                return [[1700000000000, "60000", "62000", "59000", "61000"]]

        client = FakeClient()
        payload = client.fetch_klines(symbol="BTCUSDT", interval="1h", limit=2)
        self.assertEqual(payload[0][3], "59000")
        self.assertIn("interval=1h", client.requests[0].url)
        self.assertIn("limit=2", client.requests[0].url)

    def test_fetch_klines_supports_start_and_end_time(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        class FakeClient(BinanceRestClient):
            def __init__(self) -> None:
                super().__init__(api_key="key", api_secret="secret")
                self.requests = []

            def send(self, request):
                self.requests.append(request)
                return [[1744675200000, "60000", "62000", "59000", "61000"]]

        client = FakeClient()
        payload = client.fetch_klines(
            symbol="BTCUSDT",
            interval="1m",
            limit=1,
            start_time_ms=1744675200000,
            end_time_ms=1744675259999,
        )
        self.assertEqual(payload[0][0], 1744675200000)
        self.assertIn("startTime=1744675200000", client.requests[0].url)
        self.assertIn("endTime=1744675259999", client.requests[0].url)

    def test_fetch_position_risk_uses_signed_endpoint(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        class FakeClient(BinanceRestClient):
            def __init__(self) -> None:
                super().__init__(api_key="key", api_secret="secret")
                self.requests = []

            def send(self, request):
                self.requests.append(request)
                return [{"symbol": "BTCUSDT", "positionAmt": "1"}]

        client = FakeClient()
        payload = client.fetch_position_risk(symbol="BTCUSDT", timestamp_ms=1700000000000)
        self.assertEqual(payload[0]["symbol"], "BTCUSDT")
        self.assertIn("https://fapi.binance.com/fapi/v3/positionRisk?", client.requests[0].url)
        self.assertIn("symbol=BTCUSDT", client.requests[0].url)
        self.assertIn("signature=", client.requests[0].url)
        self.assertIsNone(client.requests[0].body)

    def test_fetch_open_orders_uses_signed_endpoint(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        class FakeClient(BinanceRestClient):
            def __init__(self) -> None:
                super().__init__(api_key="key", api_secret="secret")
                self.requests = []

            def send(self, request):
                self.requests.append(request)
                return [{"symbol": "BTCUSDT", "type": "STOP_MARKET"}]

        client = FakeClient()
        payload = client.fetch_open_orders(symbol="BTCUSDT", timestamp_ms=1700000000000)
        self.assertEqual(payload[0]["type"], "STOP_MARKET")
        self.assertIn("https://fapi.binance.com/fapi/v1/openOrders?", client.requests[0].url)
        self.assertIn("timestamp=1700000000000", client.requests[0].url)
        self.assertIsNone(client.requests[0].body)

    def test_fetch_order_uses_orig_client_order_id(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        class FakeClient(BinanceRestClient):
            def __init__(self) -> None:
                super().__init__(api_key="key", api_secret="secret")
                self.requests = []

            def send(self, request):
                self.requests.append(request)
                return {"symbol": "BTCUSDT", "clientOrderId": "ma_260510100000_BTCUSDT_a00e"}

        client = FakeClient()
        payload = client.fetch_order(
            symbol="BTCUSDT",
            orig_client_order_id="ma_260510100000_BTCUSDT_a00e",
            timestamp_ms=1700000000000,
        )
        self.assertEqual(payload["clientOrderId"], "ma_260510100000_BTCUSDT_a00e")
        self.assertIn("https://fapi.binance.com/fapi/v1/order?", client.requests[0].url)
        self.assertIn("symbol=BTCUSDT", client.requests[0].url)
        self.assertIn("origClientOrderId=ma_260510100000_BTCUSDT_a00e", client.requests[0].url)
        self.assertIn("timestamp=1700000000000", client.requests[0].url)
        self.assertIn("signature=", client.requests[0].url)
        self.assertIsNone(client.requests[0].body)

    def test_fetch_open_algo_orders_uses_signed_endpoint(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        class FakeClient(BinanceRestClient):
            def __init__(self) -> None:
                super().__init__(api_key="key", api_secret="secret")
                self.requests = []

            def send(self, request):
                self.requests.append(request)
                return [{"symbol": "BTCUSDT", "orderType": "STOP_MARKET", "triggerPrice": "61000"}]

        client = FakeClient()
        payload = client.fetch_open_algo_orders(symbol="BTCUSDT", timestamp_ms=1700000000000)
        self.assertEqual(payload[0]["orderType"], "STOP_MARKET")
        self.assertIn("https://fapi.binance.com/fapi/v1/openAlgoOrders?", client.requests[0].url)
        self.assertIn("symbol=BTCUSDT", client.requests[0].url)
        self.assertIn("timestamp=1700000000000", client.requests[0].url)
        self.assertIsNone(client.requests[0].body)

    def test_fetch_account_info_uses_signed_endpoint(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        class FakeClient(BinanceRestClient):
            def __init__(self) -> None:
                super().__init__(api_key="key", api_secret="secret")
                self.requests = []

            def send(self, request):
                self.requests.append(request)
                return {
                    "availableBalance": "1200.00",
                    "totalWalletBalance": "1234.56",
                    "totalMarginBalance": "1260.12",
                    "totalUnrealizedProfit": "25.56",
                }

        client = FakeClient()
        payload = client.fetch_account_info(timestamp_ms=1700000000000)
        self.assertEqual(payload["totalWalletBalance"], "1234.56")
        self.assertIn("https://fapi.binance.com/fapi/v3/account?", client.requests[0].url)
        self.assertIn("timestamp=1700000000000", client.requests[0].url)
        self.assertIn("signature=", client.requests[0].url)
        self.assertIsNone(client.requests[0].body)

    def test_fetch_income_history_uses_signed_endpoint_and_filters(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        class FakeClient(BinanceRestClient):
            def __init__(self) -> None:
                super().__init__(api_key="key", api_secret="secret")
                self.requests = []

            def send(self, request):
                self.requests.append(request)
                return [{"incomeType": "TRANSFER"}]

        client = FakeClient()
        payload = client.fetch_income_history(
            income_type="TRANSFER",
            start_time_ms=1700000000000,
            end_time_ms=1700003600000,
            limit=1000,
            timestamp_ms=1700007200000,
        )
        self.assertEqual(payload[0]["incomeType"], "TRANSFER")
        self.assertIn("https://fapi.binance.com/fapi/v1/income?", client.requests[0].url)
        self.assertIn("incomeType=TRANSFER", client.requests[0].url)
        self.assertIn("startTime=1700000000000", client.requests[0].url)
        self.assertIn("endTime=1700003600000", client.requests[0].url)
        self.assertIn("limit=1000", client.requests[0].url)
        self.assertIn("timestamp=1700007200000", client.requests[0].url)
        self.assertIn("signature=", client.requests[0].url)
        self.assertIsNone(client.requests[0].body)

    def test_fetch_user_trades_uses_signed_endpoint_and_symbol_window(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        class FakeClient(BinanceRestClient):
            def __init__(self) -> None:
                super().__init__(api_key="key", api_secret="secret")
                self.requests = []

            def send(self, request):
                self.requests.append(request)
                return [{"id": 123, "symbol": "BTCUSDT"}]

        client = FakeClient()
        payload = client.fetch_user_trades(
            symbol="BTCUSDT",
            start_time_ms=1700000000000,
            end_time_ms=1700003600000,
            limit=1000,
            timestamp_ms=1700007200000,
        )

        self.assertEqual(payload[0]["id"], 123)
        self.assertIn("https://fapi.binance.com/fapi/v1/userTrades?", client.requests[0].url)
        self.assertIn("symbol=BTCUSDT", client.requests[0].url)
        self.assertIn("startTime=1700000000000", client.requests[0].url)
        self.assertIn("endTime=1700003600000", client.requests[0].url)
        self.assertIn("limit=1000", client.requests[0].url)
        self.assertIn("timestamp=1700007200000", client.requests[0].url)
        self.assertIn("signature=", client.requests[0].url)
        self.assertIsNone(client.requests[0].body)

    def test_fetch_all_orders_uses_signed_endpoint_and_symbol_window(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        class FakeClient(BinanceRestClient):
            def __init__(self) -> None:
                super().__init__(api_key="key", api_secret="secret")
                self.requests = []

            def send(self, request):
                self.requests.append(request)
                return [{"orderId": 101, "clientOrderId": "entry"}]

        client = FakeClient()
        payload = client.fetch_all_orders(
            symbol="BTCUSDT",
            start_time_ms=1700000000000,
            end_time_ms=1700003600000,
            limit=1000,
            timestamp_ms=1700007200000,
        )

        self.assertEqual(payload[0]["orderId"], 101)
        self.assertIn("https://fapi.binance.com/fapi/v1/allOrders?", client.requests[0].url)
        self.assertIn("symbol=BTCUSDT", client.requests[0].url)
        self.assertIn("startTime=1700000000000", client.requests[0].url)
        self.assertIn("endTime=1700003600000", client.requests[0].url)
        self.assertIn("limit=1000", client.requests[0].url)
        self.assertIn("timestamp=1700007200000", client.requests[0].url)
        self.assertIn("signature=", client.requests[0].url)
        self.assertIsNone(client.requests[0].body)

    def test_cancel_open_orders_uses_delete_signed_endpoint(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        class FakeClient(BinanceRestClient):
            def __init__(self) -> None:
                super().__init__(api_key="key", api_secret="secret")
                self.requests = []

            def send(self, request):
                self.requests.append(request)
                return [{"symbol": "BTCUSDT", "status": "CANCELED"}]

        client = FakeClient()
        payload = client.cancel_open_orders(symbol="BTCUSDT", timestamp_ms=1700000000000)
        self.assertEqual(payload[0]["status"], "CANCELED")
        self.assertIn("https://fapi.binance.com/fapi/v1/allOpenOrders?", client.requests[0].url)
        self.assertIn("symbol=BTCUSDT", client.requests[0].url)
        self.assertIn("signature=", client.requests[0].url)
        self.assertEqual(client.requests[0].method, "DELETE")
        self.assertIsNone(client.requests[0].body)

    def test_cancel_order_uses_delete_signed_endpoint_with_order_id(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        class FakeClient(BinanceRestClient):
            def __init__(self) -> None:
                super().__init__(api_key="key", api_secret="secret")
                self.requests = []

            def send(self, request):
                self.requests.append(request)
                return {"symbol": "BTCUSDT", "status": "CANCELED", "orderId": 123}

        client = FakeClient()
        payload = client.cancel_order(symbol="BTCUSDT", order_id=123, timestamp_ms=1700000000000)
        self.assertEqual(payload["orderId"], 123)
        self.assertIn("https://fapi.binance.com/fapi/v1/order?", client.requests[0].url)
        self.assertEqual(client.requests[0].method, "DELETE")
        self.assertIn("orderId=123", client.requests[0].url)
        self.assertIn("signature=", client.requests[0].url)
        self.assertIsNone(client.requests[0].body)

    def test_cancel_algo_order_uses_delete_signed_endpoint_with_algo_id(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        class FakeClient(BinanceRestClient):
            def __init__(self) -> None:
                super().__init__(api_key="key", api_secret="secret")
                self.requests = []

            def send(self, request):
                self.requests.append(request)
                return {"algoId": 123, "code": "200"}

        client = FakeClient()
        payload = client.cancel_algo_order(algo_id=123, timestamp_ms=1700000000000)
        self.assertEqual(payload["algoId"], 123)
        self.assertIn("https://fapi.binance.com/fapi/v1/algoOrder?", client.requests[0].url)
        self.assertIn("algoId=123", client.requests[0].url)
        self.assertEqual(client.requests[0].method, "DELETE")
        self.assertIsNone(client.requests[0].body)

    def test_new_algo_order_uses_algo_endpoint_and_maps_stop_fields(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        client = BinanceRestClient(api_key="key", api_secret="secret")
        request = client.new_algo_order(
            symbol="BTCUSDT",
            side="SELL",
            type="STOP_MARKET",
            quantity="0.010",
            stopPrice="61000",
            newClientOrderId="ma_foo",
            positionSide="LONG",
            timestamp="1700000000000",
        )
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.url, "https://fapi.binance.com/fapi/v1/algoOrder")
        self.assertIsNotNone(request.body)
        assert request.body is not None
        self.assertIn("algoType=CONDITIONAL", request.body)
        self.assertIn("type=STOP_MARKET", request.body)
        self.assertIn("triggerPrice=61000", request.body)
        self.assertIn("clientAlgoId=ma_foo", request.body)
        self.assertIn("positionSide=LONG", request.body)

    def test_create_listen_key_uses_api_key_endpoint(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        class FakeClient(BinanceRestClient):
            def __init__(self) -> None:
                super().__init__(api_key="key", api_secret="secret")
                self.requests = []

            def send(self, request):
                self.requests.append(request)
                return {"listenKey": "abc"}

        client = FakeClient()
        payload = client.create_listen_key()
        self.assertEqual(payload["listenKey"], "abc")
        self.assertEqual(client.requests[0].url, "https://fapi.binance.com/fapi/v1/listenKey")
        self.assertEqual(client.requests[0].method, "POST")
        self.assertEqual(client.requests[0].headers["X-MBX-APIKEY"], "key")

    def test_keepalive_listen_key_uses_put(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        class FakeClient(BinanceRestClient):
            def __init__(self) -> None:
                super().__init__(api_key="key", api_secret="secret")
                self.requests = []

            def send(self, request):
                self.requests.append(request)
                return {}

        client = FakeClient()
        client.keepalive_listen_key(listen_key="abc")
        self.assertEqual(client.requests[0].method, "PUT")
        self.assertIsNone(client.requests[0].body)

    def test_close_listen_key_uses_delete(self) -> None:
        from momentum_alpha.binance_client import BinanceRestClient

        class FakeClient(BinanceRestClient):
            def __init__(self) -> None:
                super().__init__(api_key="key", api_secret="secret")
                self.requests = []

            def send(self, request):
                self.requests.append(request)
                return {}

        client = FakeClient()
        client.close_listen_key(listen_key="abc")
        self.assertEqual(client.requests[0].method, "DELETE")
        self.assertIsNone(client.requests[0].body)

    def test_keepalive_opener_reuses_tcp_connection_and_decompresses_gzip(self) -> None:
        import gzip
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading
        from momentum_alpha.binance_client import BinanceRestClient

        client_ports: list[int] = []
        accept_encodings: list[str] = []

        class KeepAliveHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:  # noqa: N802
                client_ports.append(self.client_address[1])
                accept_encodings.append(self.headers.get("Accept-Encoding", ""))
                body = gzip.compress(json.dumps({"ok": True, "path": self.path}).encode("utf-8"))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):  # noqa: A003
                return

        server = HTTPServer(("127.0.0.1", 0), KeepAliveHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            host, port = server.server_address
            client = BinanceRestClient(
                api_key="key",
                api_secret="secret",
                base_url=f"http://{host}:{port}",
            )
            try:
                with patch("momentum_alpha.binance_client.getproxies", return_value={}):
                    first = client.fetch_exchange_info()
                    second = client.fetch_ticker_prices()
                    third = client.fetch_ticker_price(symbol="BTCUSDT")
            finally:
                client.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertTrue(first["ok"])
        self.assertTrue(second["ok"])
        self.assertTrue(third["ok"])
        self.assertEqual(len(set(client_ports)), 1)
        self.assertTrue(all("gzip" in enc.lower() for enc in accept_encodings))
