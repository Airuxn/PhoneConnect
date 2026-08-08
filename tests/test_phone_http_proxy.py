"""Unit tests for scripts/phone-http-proxy.py.

These tests exercise the proxy helper without requiring a real phone or
network connection. urllib.request.urlopen is mocked so all HTTP traffic
stays in-process.
"""

import importlib.util
import io
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

# The proxy script requires POCKET_MCP_TARGET to be set at import time.
os.environ.setdefault("POCKET_MCP_TARGET", "http://100.64.0.1:8080")
# Force a valid SOCKS5 proxy string so the helper functions can be exercised.
os.environ["ALL_PROXY"] = "socks5://127.0.0.1:1055"

_spec = importlib.util.spec_from_file_location(
    "phone_http_proxy", Path(__file__).parent.parent / "scripts" / "phone-http-proxy.py"
)
_phone_http_proxy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_phone_http_proxy)


def _headers(items):
    """Return a headers object supporting .get() and .items()."""
    # A plain dict is enough for the proxy logic.
    return dict(items)


class _TestableHandler(_phone_http_proxy.ProxyHandler):
    """ProxyHandler subclass that avoids network/socket setup."""

    def __init__(self, command="GET", path="/test", body=b"", headers=None):
        self.command = command
        self.path = path
        self.headers = headers or {}
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.client_address = ("127.0.0.1", 54321)
        self._response_code = None
        self._response_headers = []
        self._headers_ended = False

    def send_response(self, code, message=None):
        self._response_code = code

    def send_header(self, keyword, value):
        self._response_headers.append((keyword, value))

    def end_headers(self):
        self._headers_ended = True


class TestSetupSocks(unittest.TestCase):
    def test_setup_socks_with_valid_proxy(self):
        mock_socks = MagicMock()
        mock_socks.SOCKS5 = 2
        mock_socks.socksocket = MagicMock()
        mock_socket = MagicMock()
        with patch.dict(sys.modules, {"socks": mock_socks, "socket": mock_socket}):
            _phone_http_proxy.setup_socks()
        mock_socks.set_default_proxy.assert_called_once_with(2, "127.0.0.1", 1055)
        self.assertEqual(mock_socket.socket, mock_socks.socksocket)

    def test_setup_socks_exits_on_invalid_proxy(self):
        original = _phone_http_proxy.ALL_PROXY
        _phone_http_proxy.ALL_PROXY = "http://invalid"
        try:
            with self.assertRaises(SystemExit):
                _phone_http_proxy.setup_socks()
        finally:
            _phone_http_proxy.ALL_PROXY = original

    def test_setup_socks_exits_on_missing_port(self):
        original = _phone_http_proxy.ALL_PROXY
        _phone_http_proxy.ALL_PROXY = "socks5://127.0.0.1"
        try:
            with self.assertRaises(SystemExit):
                _phone_http_proxy.setup_socks()
        finally:
            _phone_http_proxy.ALL_PROXY = original


class TestProxyHandlerDispatch(unittest.TestCase):
    def test_do_get_delegates_to_proxy(self):
        handler = _TestableHandler(command="GET")
        with patch.object(handler, "_proxy") as mock_proxy:
            handler.do_GET()
        mock_proxy.assert_called_once()

    def test_do_post_delegates_to_proxy(self):
        handler = _TestableHandler(command="POST")
        with patch.object(handler, "_proxy") as mock_proxy:
            handler.do_POST()
        mock_proxy.assert_called_once()


class TestProxyHandlerGet(unittest.TestCase):
    def test_get_proxies_to_target_path(self):
        handler = _TestableHandler(command="GET", path="/mcp")
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.headers.items.return_value = [("Content-Type", "application/json")]
        mock_resp.read.return_value = b'{"ok":true}'

        with patch.object(_phone_http_proxy, "urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__.return_value = mock_resp
            handler._proxy()

        mock_urlopen.assert_called_once()
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(req.full_url, "http://100.64.0.1:8080/mcp")
        self.assertEqual(req.method, "GET")
        self.assertIsNone(req.data)
        self.assertEqual(handler._response_code, 200)
        self.assertIn(("Content-Type", "application/json"), handler._response_headers)
        self.assertEqual(handler.wfile.getvalue(), b'{"ok":true}')
        self.assertTrue(handler._headers_ended)

    def test_response_body_written(self):
        handler = _TestableHandler(command="GET")
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.headers.items.return_value = []
        mock_resp.read.return_value = b"hello"

        with patch.object(_phone_http_proxy, "urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__.return_value = mock_resp
            handler._proxy()

        self.assertEqual(handler.wfile.getvalue(), b"hello")


class TestProxyHandlerPost(unittest.TestCase):
    def test_post_forwards_body_and_headers(self):
        body = b'{"jsonrpc":"2.0"}'
        handler = _TestableHandler(
            command="POST",
            path="/mcp",
            body=body,
            headers=_headers(
                [
                    ("Content-Type", "application/json"),
                    ("Content-Length", str(len(body))),
                    ("X-Custom", "value"),
                ]
            ),
        )
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.headers.items.return_value = []
        mock_resp.read.return_value = b""

        with patch.object(_phone_http_proxy, "urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__.return_value = mock_resp
            handler._proxy()

        req = mock_urlopen.call_args[0][0]
        self.assertEqual(req.method, "POST")
        self.assertEqual(req.data, body)
        forwarded = dict(req.headers.items())
        self.assertEqual(forwarded.get("Content-type"), "application/json")
        self.assertEqual(forwarded.get("X-custom"), "value")
        self.assertNotIn("Content-length", forwarded)

    def test_hop_by_hop_headers_stripped(self):
        body = b"data"
        handler = _TestableHandler(
            command="POST",
            body=body,
            headers=_headers(
                [
                    ("Host", "localhost:18090"),
                    ("Connection", "keep-alive"),
                    ("Content-Length", str(len(body))),
                    ("Transfer-Encoding", "chunked"),
                    ("X-Keep", "yes"),
                ]
            ),
        )
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.headers.items.return_value = []
        mock_resp.read.return_value = b""

        with patch.object(_phone_http_proxy, "urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__.return_value = mock_resp
            handler._proxy()

        req = mock_urlopen.call_args[0][0]
        forwarded = {k.lower() for k, _ in req.headers.items()}
        self.assertNotIn("host", forwarded)
        self.assertNotIn("connection", forwarded)
        self.assertNotIn("content-length", forwarded)
        self.assertNotIn("transfer-encoding", forwarded)
        self.assertIn("x-keep", forwarded)

    def test_empty_post_body(self):
        handler = _TestableHandler(
            command="POST", headers=_headers([("Content-Type", "application/json")])
        )
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.headers.items.return_value = []
        mock_resp.read.return_value = b""

        with patch.object(_phone_http_proxy, "urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__.return_value = mock_resp
            handler._proxy()

        req = mock_urlopen.call_args[0][0]
        self.assertIsNone(req.data)


class TestProxyHandlerErrors(unittest.TestCase):
    def test_http_error_returns_code_and_body(self):
        handler = _TestableHandler(command="GET")
        error = HTTPError(
            url="http://100.64.0.1:8080/test",
            code=500,
            msg="Internal Server Error",
            hdrs={},
            fp=io.BytesIO(b"boom"),
        )

        with patch.object(_phone_http_proxy, "urlopen", side_effect=error):
            handler._proxy()

        self.assertEqual(handler._response_code, 500)
        self.assertEqual(handler.wfile.getvalue(), b"boom")
        self.assertTrue(handler._headers_ended)

    def test_url_error_returns_bad_gateway(self):
        handler = _TestableHandler(command="GET")
        error = URLError("Connection refused")

        with patch.object(_phone_http_proxy, "urlopen", side_effect=error):
            handler._proxy()

        self.assertEqual(handler._response_code, 502)
        self.assertIn(
            ("Content-Type", "text/plain; charset=utf-8"), handler._response_headers
        )
        self.assertEqual(handler.wfile.getvalue(), b"Connection refused")


class TestProxyHandlerResponseHeaders(unittest.TestCase):
    def test_response_hop_by_hop_headers_stripped(self):
        handler = _TestableHandler(command="GET")
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.headers.items.return_value = [
            ("Content-Type", "application/json"),
            ("Transfer-Encoding", "chunked"),
            ("Connection", "close"),
            ("X-Extra", "keep"),
        ]
        mock_resp.read.return_value = b""

        with patch.object(_phone_http_proxy, "urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__.return_value = mock_resp
            handler._proxy()

        sent = {h[0].lower() for h in handler._response_headers}
        self.assertIn("content-type", sent)
        self.assertIn("x-extra", sent)
        self.assertNotIn("transfer-encoding", sent)
        self.assertNotIn("connection", sent)


class TestLogMessage(unittest.TestCase):
    def test_log_message_format(self):
        handler = _TestableHandler(command="GET")
        with patch.object(sys.stderr, "write") as mock_write:
            handler.log_message('"%s" %s %s', "GET /mcp", "200", "42")
        mock_write.assert_called_once_with(
            "[phone-proxy] 127.0.0.1 \"GET /mcp\" 200 42\n"
        )


class TestMain(unittest.TestCase):
    def test_main_starts_server(self):
        mock_server = MagicMock()
        mock_server_class = MagicMock(return_value=mock_server)
        with patch.object(_phone_http_proxy, "setup_socks") as mock_setup, patch.object(
            _phone_http_proxy, "HTTPServer", mock_server_class
        ):
            _phone_http_proxy.main()

        mock_setup.assert_called_once()
        mock_server_class.assert_called_once_with(
            (_phone_http_proxy.LISTEN_HOST, _phone_http_proxy.LISTEN_PORT),
            _phone_http_proxy.ProxyHandler,
        )
        mock_server.serve_forever.assert_called_once()


class TestModuleGlobals(unittest.TestCase):
    def test_default_listen_address(self):
        self.assertEqual(_phone_http_proxy.LISTEN_HOST, "127.0.0.1")
        self.assertEqual(_phone_http_proxy.LISTEN_PORT, 18090)

    def test_target_set_from_environment(self):
        self.assertEqual(_phone_http_proxy.TARGET, "http://100.64.0.1:8080")

    def test_all_proxy_default(self):
        self.assertEqual(_phone_http_proxy.ALL_PROXY, "socks5://127.0.0.1:1055")


if __name__ == "__main__":
    unittest.main()
