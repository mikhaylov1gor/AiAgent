import json
import re
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from core.tools.base import ToolError
from skills import http

PRIVET_CP1251 = "Привет".encode("cp1251")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Server:
    def __init__(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path, _, query = self.path.partition("?")
                if path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/json")
                    self.end_headers()
                    return
                if path == "/echo":
                    body = json.dumps({"path": self.path, "agent": self.headers.get("User-Agent"),
                                       "accept": self.headers.get("Accept")}).encode()
                    content_type = "application/json"
                else:
                    content_type, body = {
                        "/json": ("application/json", b'{"ok": true}'),
                        "/cp1251": ("text/plain; charset=windows-1251", PRIVET_CP1251),
                        "/meta": ("text/html", b'<meta charset="windows-1251">' + PRIVET_CP1251),
                        "/big": ("text/plain", b"x" * 100_000),
                        "/missing": ("text/plain", b"not here"),
                    }.get(path, ("text/plain", b"unknown"))
                    if path == "/missing":
                        self.send_response(404)
                        self.send_header("Content-Type", content_type)
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                payload = json.dumps({"body": body.decode("utf-8", "replace"),
                                      "type": self.headers.get("Content-Type")}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class RequestTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = Server()

    @classmethod
    def tearDownClass(cls):
        cls.server.close()

    def test_json_request_carries_params_and_headers(self):
        self.assertEqual(http.get_json(f"{self.server.base}/json", params={"a": 1, "b": [1, 2]}), {"ok": True})
        seen = http.get_json(f"{self.server.base}/echo?x=1", params={"q": "привет & мир"})
        self.assertEqual(seen["path"], "/echo?x=1&q=%D0%BF%D1%80%D0%B8%D0%B2%D0%B5%D1%82+%26+%D0%BC%D0%B8%D1%80")
        self.assertEqual(seen["agent"], http.USER_AGENT)
        self.assertEqual(seen["accept"], "application/json")

    def test_response_helpers(self):
        response = http.request("GET", f"{self.server.base}/redirect")
        self.assertEqual((response.status, response.url, response.json()), (200, f"{self.server.base}/json", {"ok": True}))
        self.assertIsInstance(response.headers, object)
        self.assertEqual(response.headers.get("content-TYPE"), "application/json")

    def test_decoding(self):
        for path in ("/cp1251", "/meta"):  # charset in the header, then only in <meta>
            with self.subTest(path=path):
                prefix = '<meta charset="windows-1251">' if path == "/meta" else ""
                self.assertEqual(http.request("GET", self.server.base + path).text(), prefix + "Привет")
        self.assertEqual(http.decode_text(PRIVET_CP1251), "Привет")  # no hint: utf-8 fails, cp1251 fits
        self.assertEqual(http.decode_text("Привет".encode("utf-8"), "text/html; charset=utf-8"), "Привет")
        self.assertEqual(http.decode_text(b"\xff\xfe", "text/plain; charset=no-such-charset"), "яю")
        self.assertEqual(http.decode_text(b"\x98\x98"), "\ufffd\ufffd")  # nothing fits: replacement characters

    def test_body_is_limited(self):
        self.assertEqual(len(http.request("GET", f"{self.server.base}/big", max_bytes=1000).body), 1000)

    def test_post_bodies(self):
        seen = http.request("POST", f"{self.server.base}/echo", body={"a": "привет"}).json()
        self.assertEqual(seen, {"body": '{"a": "привет"}', "type": "application/json"})
        seen = http.request("POST", f"{self.server.base}/echo", body="a=1&b=2", headers={"X-Token": "t"}).json()
        self.assertEqual(seen, {"body": "a=1&b=2", "type": "application/x-www-form-urlencoded"})
        seen = http.request("POST", f"{self.server.base}/echo", body=b"raw", headers={"Content-Type": "text/plain"}).json()
        self.assertEqual(seen["type"], "text/plain")

    def test_http_and_network_errors(self):
        with self.assertRaises(http.HttpError) as context:
            http.request("GET", f"{self.server.base}/missing")
        self.assertEqual((context.exception.status, context.exception.body), (404, "not here"))
        with self.assertRaisesRegex(ToolError, "failed"):
            http.request("GET", f"http://127.0.0.1:{free_port()}/json")
        with self.assertRaisesRegex(ToolError, "invalid JSON"):
            http.request("GET", f"{self.server.base}/unknown").json()


class PublicUrlTest(unittest.TestCase):
    def test_local_and_private_targets_are_refused(self):
        cases = {
            "http://127.0.0.1/": "private address",
            "http://localhost:4000/v1/models": "not allowed",  # the local LLM gateway
            "http://localhost:80/": "local address",
            "http://machine.local/x": "local address",
            "http://10.0.0.1/": "private address",
            "http://169.254.169.254/latest/meta-data/": "private address",
            "http://[::1]/": "private address",
            "http://192.168.0.5:8080/": "not allowed",
            "ftp://example.com/x": "only http(s)",
            "http:///no-host": "only http(s)",
        }
        for url, message in cases.items():
            with self.subTest(url=url), self.assertRaisesRegex(ToolError, re.escape(message)):
                http.check_public_url(url)

    def test_public_host_is_accepted(self):
        public = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with patch("skills.http.socket.getaddrinfo", return_value=public) as resolve:
            http.check_public_url("https://example.com/a?b=1")
        resolve.assert_called_once()
        with patch("skills.http.socket.getaddrinfo", side_effect=OSError("name error")):
            with self.assertRaisesRegex(ToolError, "cannot resolve"):
                http.check_public_url("https://no-such-host.invalid/")

    def test_request_mode_and_redirect_guard(self):
        with patch("skills.http.socket.getaddrinfo", side_effect=OSError("no network in tests")):
            with self.assertRaisesRegex(ToolError, "cannot resolve"):
                http.request("GET", "https://example.com/", public_only=True)  # never leaves the machine
        redirect = http._PublicRedirectHandler()
        with self.assertRaisesRegex(ToolError, "private address"):
            redirect.redirect_request(http.urllib.request.Request("https://example.com/"), None,
                                      302, "Found", {}, "http://127.0.0.1/admin")
        with patch("skills.http.socket.getaddrinfo", return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]) as resolve:
            follow = redirect.redirect_request(http.urllib.request.Request("https://example.com/"), None,
                                               302, "Found", {}, "https://example.com/next")
        resolve.assert_called_once()
        self.assertEqual(follow.full_url, "https://example.com/next")


if __name__ == "__main__":
    unittest.main()
