"""web.py SSRF protection: only public IPs, every redirect hop re-checked,
at most 3 redirects, and the connection goes to the IP that was checked."""

import contextlib
import io
import ipaddress
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import helpers  # noqa: F401  (puts the repo on sys.path)

import web


def fake_getaddrinfo(table):
    """getaddrinfo stand-in: host -> list of IPs (missing host = DNS failure)."""
    def gai(host, port, *args, **kwargs):
        try:                                # IP literals resolve to themselves
            ipaddress.ip_address(host)
            table.setdefault(host, [host])
        except ValueError:
            pass
        if host not in table:
            raise socket.gaierror("no such host")
        out = []
        for ip in table[host]:
            fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
            sa = (ip, port, 0, 0) if fam == socket.AF_INET6 else (ip, port)
            out.append((fam, socket.SOCK_STREAM, 6, "", sa))
        return out
    return gai


class IpRules(unittest.TestCase):
    def test_only_global_addresses(self):
        good = ["8.8.8.8", "93.184.216.34", "2606:4700:4700::1111"]
        bad = ["10.0.0.1", "172.16.5.4", "192.168.10.163", "127.0.0.1", "169.254.1.1",
               "100.64.0.1", "100.100.100.100", "100.127.255.254",      # CGNAT / Tailscale
               "0.0.0.0", "224.0.0.1", "255.255.255.255", "198.18.0.1",
               "::1", "fe80::1", "fc00::1", "fd7a:115c:a1e0::1", "::ffff:10.0.0.1",
               "::ffff:127.0.0.1", "not-an-ip"]
        for ip in good:
            self.assertTrue(web._ip_ok(ip), ip)
        for ip in bad:
            self.assertFalse(web._ip_ok(ip), ip)

    def test_resolve(self):
        table = {"pub.test": ["93.184.216.34"], "lan.test": ["192.168.1.5"],
                 "cgnat.test": ["100.64.3.3"], "mixed.test": ["93.184.216.34", "10.0.0.1"]}
        with mock.patch("web.socket.getaddrinfo", fake_getaddrinfo(table)):
            self.assertEqual(web._resolve("pub.test", 80), ["93.184.216.34"])
            for host in ("lan.test", "cgnat.test", "mixed.test", "nxdomain.test", "localhost", ""):
                with self.assertRaises(web.BlockedURL, msg=host):
                    web._resolve(host, 80)

    def test_blocked_helper(self):
        with mock.patch("web.socket.getaddrinfo", fake_getaddrinfo({"pub.test": ["8.8.8.8"]})):
            self.assertFalse(web._blocked("https://pub.test/x"))
            self.assertTrue(web._blocked("http://127.0.0.1/"))
            self.assertTrue(web._blocked("file:///etc/passwd"))
            self.assertTrue(web._blocked("ftp://pub.test/"))

    def test_bad_scheme_refused(self):
        for url in ("file:///etc/passwd", "ftp://example.com/", "gopher://x/"):
            with self.assertRaises(web.BlockedURL):
                web._get(url, 5)


class _Handler(BaseHTTPRequestHandler):
    seen = []          # (host header, path)

    def log_message(self, *a):
        pass

    def do_GET(self):
        _Handler.seen.append((self.headers.get("Host"), self.path))
        port = self.server.server_address[1]
        if self.path == "/page":
            body = b"<html><body><p>hello <b>world</b></p></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/to-evil":
            self._redirect(f"http://evil.test:{port}/page")
        elif self.path == "/to-cgnat":
            self._redirect(f"http://100.64.0.7:{port}/page")
        elif self.path.startswith("/hop/"):
            n = int(self.path.rsplit("/", 1)[1])
            self._redirect("/page" if n == 0 else f"/hop/{n - 1}")
        elif self.path == "/binary":
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", "3")
            self.end_headers()
            self.wfile.write(b"PNG")
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def _redirect(self, loc):
        self.send_response(302)
        self.send_header("Location", loc)
        self.send_header("Content-Length", "0")
        self.end_headers()


class Fetching(unittest.TestCase):
    """A local server stands in for the internet. good.test is treated as a
    public host that lives at 127.0.0.1 (the test patches the resolver for
    it); every other name goes through the real checks."""

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _Handler.seen.clear()
        real_resolve = web._resolve
        self.resolved = []

        def resolve(host, port):
            self.resolved.append(host)
            if host == "good.test":
                return ["127.0.0.1"]
            return real_resolve(host, port)

        table = {"evil.test": ["10.1.2.3"]}
        p1 = mock.patch("web._resolve", side_effect=resolve)
        p2 = mock.patch("web.socket.getaddrinfo", fake_getaddrinfo(table))
        p1.start()
        p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)

    def url(self, path):
        return f"http://good.test:{self.port}{path}"

    def test_fetches_public_page_with_original_host_header(self):
        with contextlib.redirect_stdout(io.StringIO()):
            text = web.fetch_page(self.url("/page"), 100, 5)
        self.assertEqual(text, "hello world")
        self.assertEqual(_Handler.seen[0], (f"good.test:{self.port}", "/page"))

    def test_redirect_to_private_host_is_blocked(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertIsNone(web.fetch_page(self.url("/to-evil"), 100, 5))
        self.assertIn("blocked", out.getvalue())
        self.assertEqual(self.resolved, ["good.test", "evil.test"])
        self.assertEqual([p for _, p in _Handler.seen], ["/to-evil"])   # never fetched /page

    def test_redirect_to_cgnat_ip_is_blocked(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(web.fetch_page(self.url("/to-cgnat"), 100, 5))
        self.assertEqual(len(_Handler.seen), 1)

    def test_three_redirects_followed_and_each_rechecked(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(web.fetch_page(self.url("/hop/2"), 100, 5), "hello world")
        # /hop/2 -> /hop/1 -> /hop/0 -> /page: 3 redirects, 4 checked hops
        self.assertEqual(self.resolved, ["good.test"] * 4)

    def test_more_than_three_redirects_refused(self):
        with self.assertRaises(web.http.client.HTTPException):
            web._get(self.url("/hop/3"), 5)
        self.assertEqual(len(_Handler.seen), 4)

    def test_http_error_raises(self):
        with self.assertRaises(web.http.client.HTTPException):
            web._get(self.url("/missing"), 5)

    def test_non_text_content_ignored(self):
        self.assertIsNone(web._get(self.url("/binary"), 5))


class Pinning(unittest.TestCase):
    def test_connects_to_the_checked_ip_not_a_fresh_lookup(self):
        """A rebinding resolver would answer public first, private second.
        The fetch must resolve once and connect to that exact address."""
        answers = iter([["93.184.216.34"], ["127.0.0.1"]])

        def gai(host, port, *a, **k):
            return fake_getaddrinfo({host: next(answers)})(host, port)

        connected = []

        def fake_connect(addr, timeout=None, *a, **k):
            connected.append(addr)
            raise ConnectionRefusedError("stop here")

        with mock.patch("web.socket.getaddrinfo", side_effect=gai), \
                mock.patch("web.socket.create_connection", side_effect=fake_connect):
            with self.assertRaises(ConnectionRefusedError):
                web._get("http://rebind.test/", 5)
        self.assertEqual(connected, [("93.184.216.34", 80)])

    def test_falls_back_to_next_checked_ip(self):
        connected = []

        def fake_connect(addr, timeout=None, *a, **k):
            connected.append(addr)
            raise ConnectionRefusedError("down")

        table = {"two.test": ["2606:4700::1", "8.8.8.8"]}
        with mock.patch("web.socket.getaddrinfo", fake_getaddrinfo(table)), \
                mock.patch("web.socket.create_connection", side_effect=fake_connect):
            with self.assertRaises(ConnectionRefusedError):
                web._get("http://two.test/", 5)
        self.assertEqual(connected, [("2606:4700::1", 80), ("8.8.8.8", 80)])

    def test_https_uses_checked_ip_and_original_sni(self):
        connected = []

        def fake_connect(addr, timeout=None, *a, **k):
            connected.append(addr)
            raise ConnectionRefusedError("stop here")

        with mock.patch("web.socket.getaddrinfo", fake_getaddrinfo({"pub.test": ["8.8.4.4"]})), \
                mock.patch("web.socket.create_connection", side_effect=fake_connect):
            with self.assertRaises(ConnectionRefusedError):
                web._get("https://pub.test/x", 5)
        self.assertEqual(connected, [("8.8.4.4", 443)])

    def test_augment_survives_blocked_and_failed_fetches(self):
        with mock.patch("web._cfg", return_value={"enabled": True}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(web.augment("read http://127.0.0.1:8789/admin/config please"))
            self.assertIsNone(web.augment("read http://192.168.10.1/ please"))


if __name__ == "__main__":
    unittest.main()
