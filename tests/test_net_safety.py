"""通信境界の判定表・境界値・例外分類を単体で検証する。"""

import gzip
import ipaddress
import time
import unittest
from unittest.mock import Mock, patch
import zlib

import requests
import urllib3

from _tls_harness import (
    BLOG_WEBHOOK,
    DISCORD_IP,
    FEED_HOST,
    E2ECase,
    RawListener,
    Reply,
    check_rss,
    feed_reply,
    rss_item,
)
import _net_safety

FEED_URL = f"https://{FEED_HOST}/feed.xml"
LIMIT = _net_safety.MAX_FEED_BYTES


class AddressPolicyTests(unittest.TestCase):
    def test_public_and_blocked_addresses(self):
        public = (
            "8.8.8.8",
            "93.184.216.34",
            "168.63.129.15",
            "168.63.129.17",
            "192.88.98.255",
            "192.88.100.0",
            "2606:4700:4700::1111",
            "::ffff:8.8.8.8",
        )
        blocked = (
            "0.0.0.0",
            "10.0.0.1",
            "100.64.0.1",
            "100.127.255.255",
            "127.0.0.1",
            "168.63.129.16",
            "169.254.169.254",
            "172.16.0.1",
            "192.0.0.1",
            "192.0.0.9",
            "192.0.2.1",
            "192.88.99.0",
            "192.88.99.255",
            "192.168.0.1",
            "198.18.0.1",
            "198.19.255.255",
            "198.51.100.1",
            "203.0.113.1",
            "224.0.0.1",
            "240.0.0.1",
            "255.255.255.255",
            "::",
            "::1",
            "::ffff:10.0.0.1",
            "::ffff:0:127.0.0.1",
            "64:ff9b::808:808",
            "64:ff9b:1::1",
            "100::1",
            "2001::1",
            "2001:2::1",
            "2001:db8::1",
            "2002:7f00:1::1",
            "2002:808:808::1",
            "fc00::1",
            "fe80::1",
            "fec0::1",
            "ff02::1",
        )
        for address in public:
            with self.subTest(address=address):
                self.assertTrue(_net_safety.is_public_ip(ipaddress.ip_address(address)))
                _net_safety.ensure_public_ip(address)
        for address in blocked:
            with self.subTest(address=address):
                self.assertFalse(
                    _net_safety.is_public_ip(ipaddress.ip_address(address))
                )
                with self.assertRaises(_net_safety.SSRFBlockedError):
                    _net_safety.ensure_public_ip(address)

    def test_unparseable_address_is_blocked(self):
        for value in ("", "feeds.example.test", "1.2.3.4.5"):
            with self.subTest(value=value):
                with self.assertRaises(_net_safety.SSRFBlockedError):
                    _net_safety.ensure_public_ip(value)

    def test_ip_literal_notations(self):
        loopback = ipaddress.ip_address("127.0.0.1")
        for host in (
            "127.0.0.1",
            "127.0.0.1.",
            "127.1",
            "2130706433",
            "0x7f000001",
            "0X7F.0.0.1",
            "0177.0.0.1",
        ):
            with self.subTest(host=host):
                self.assertEqual(_net_safety.parse_ip_literal(host), loopback)
        link_local = ipaddress.ip_address("fe80::1")
        for host in ("fe80::1", "[fe80::1]", "fe80::1%en0", "[fe80::1%25en0]"):
            with self.subTest(host=host):
                self.assertEqual(_net_safety.parse_ip_literal(host), link_local)
        for host in ("example.test", "1.2.3.4.example.test", "1.2.3.4 x", ""):
            with self.subTest(host=host):
                self.assertIsNone(_net_safety.parse_ip_literal(host))


class UrlPolicyTests(unittest.TestCase):
    def test_accepted_feed_urls(self):
        cases = {
            "https://feeds.example.test/a?b=c": ("feeds.example.test", 443),
            "https://feeds.example.test:8443/": ("feeds.example.test", 8443),
            "https://FEEDS.example.test/": ("feeds.example.test", 443),
            "https://例え.example.test/": ("xn--r8jz45g.example.test", 443),
            "https://8.8.8.8/": ("8.8.8.8", 443),
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                target = _net_safety.validate_https_url(url)
                self.assertEqual((target.host, target.port), expected)

    def test_malformed_feed_urls(self):
        for url in (
            None,
            b"https://feeds.example.test/",
            "",
            "feeds.example.test/rss",
            "http://feeds.example.test/",
            "file:///etc/hosts",
            "https://",
            "https:///rss",
            " https://feeds.example.test/",
            "https://feeds.example.test/\n",
            "https://feeds.example.test/a\tb",
            "https://feeds.example.test/\x7f",
            f"https://user@{FEED_HOST}/",
            f"https://@{FEED_HOST}/",
            "https://feeds.example.test:0/",
            "https://feeds.example.test:65536/",
            "https://feeds.example.test:port/",
            "https://[::1/",
            "https://feeds%2eexample.test/",
            "https://feeds..example.test/",
            "https://feeds.example.test\\.other.test/",
            f"https://{'a' * 64}.example.test/",
        ):
            with self.subTest(url=url):
                with self.assertRaises(_net_safety.InvalidURLError) as raised:
                    _net_safety.validate_https_url(url)
                self.assertEqual(raised.exception.reason, "invalid_url")

    def test_internal_names_and_literals_are_blocked(self):
        for host in (
            "localhost",
            "LOCALHOST.",
            "intranet",
            "app.localhost",
            "printer.local",
            "metadata.google.internal",
            "metadata.goog",
            "x.metadata.goog",
            "router.home.arpa",
            "127.0.0.1",
            "0x7f000001",
            "[::1]",
            "[::ffff:127.0.0.1]",
            "１２７.0.0.1",
        ):
            with self.subTest(host=host):
                with self.assertRaises(_net_safety.SSRFBlockedError) as raised:
                    _net_safety.validate_https_url(f"https://{host}/")
                self.assertEqual(raised.exception.reason, "blocked_address")

    def test_accepted_webhooks(self):
        path = "webhooks/100000000000000000/fake_blog_tok01"
        for url in (
            BLOG_WEBHOOK,
            f"https://discord.com:443/api/{path}",
            f"https://discord.com/api/v10/{path}",
            f"https://discord.com/api/v6/{path}",
            f"https://discordapp.com/api/{path}",
            f"https://ptb.discord.com/api/{path}",
            f"https://canary.discord.com/api/{path}",
            f"{BLOG_WEBHOOK}?wait=true",
            f"{BLOG_WEBHOOK}?wait=false&thread_id=123",
        ):
            with self.subTest(url=url):
                _net_safety.validate_discord_webhook_url(url)

    def test_rejected_webhooks(self):
        host = "discord.com"
        path = "/api/webhooks/100000000000000000/fake_blog_tok01"
        for url in (
            "",
            BLOG_WEBHOOK.replace("https", "http"),
            f"https://evildiscord.com{path}",
            f"https://discord.com.example.test{path}",
            f"https://evil.discord.com{path}",
            f"https://discord.com.{path}",
            f"https://discord.com:8443{path}",
            f"https://user@{host}{path}",
            f"{BLOG_WEBHOOK}/",
            f"{BLOG_WEBHOOK}#fragment",
            f"{BLOG_WEBHOOK}\n",
            f"{BLOG_WEBHOOK}/slack",
            f"{BLOG_WEBHOOK}?wait=yes",
            f"{BLOG_WEBHOOK}?wait=true&wait=true",
            f"{BLOG_WEBHOOK}?thread_id=abc",
            f"{BLOG_WEBHOOK}?with_components=true",
            "https://discord.com/api/v5/webhooks/100000000000000000/fake_blog_tok01",
            "https://discord.com/api/v11/webhooks/100000000000000000/fake_blog_tok01",
            "https://discord.com/api/webhooks/1234/fake_blog_tok01",
            "https://discord.com/api/webhooks/100000000000000000/short",
            "https://discord.com/channels/100000000000000000",
        ):
            with self.subTest(url=url):
                with self.assertRaises(_net_safety.InvalidURLError):
                    _net_safety.validate_discord_webhook_url(url)


class FakeRaw:
    """read1 で決めた断片だけを返す応答本文。"""

    def __init__(self, chunks, headers=()):
        self.headers = urllib3.HTTPHeaderDict()
        for name, value in headers:
            self.headers.add(name, value)
        self.chunks = list(chunks)

    def read1(self, _size, decode_content):
        assert decode_content is False
        value = self.chunks.pop(0) if self.chunks else b""
        if isinstance(value, Exception):
            raise value
        return value


class BoundedBodyTests(unittest.TestCase):
    def read(self, chunks, *headers, cap=100, deadline=None):
        response = Mock(raw=FakeRaw(chunks, headers))
        limit = time.monotonic() + 60 if deadline is None else deadline
        return _net_safety.read_bounded_body(response, cap=cap, deadline=limit)

    def test_plain_body_boundary(self):
        self.assertEqual(self.read([b"a" * 60, b"b" * 40]), b"a" * 60 + b"b" * 40)
        with self.assertRaises(_net_safety.ResponseTooLargeError):
            self.read([b"a" * 60, b"b" * 41])

    def test_expanded_body_boundary(self):
        encodings = {"gzip": gzip.compress, "deflate": zlib.compress}
        for encoding, compress in encodings.items():
            header = ("Content-Encoding", encoding)
            with self.subTest(encoding=encoding):
                self.assertEqual(self.read([compress(bytes(100))], header), bytes(100))
                with self.assertRaises(_net_safety.ResponseTooLargeError):
                    self.read([compress(bytes(101))], header)

    def test_expansion_limit_covers_all_gzip_members(self):
        header = ("Content-Encoding", "gzip")
        member = gzip.compress(bytes(60))
        self.assertEqual(self.read([gzip.compress(b""), member], header), bytes(60))
        with self.assertRaises(_net_safety.ResponseTooLargeError):
            self.read([member, member], header)

    def test_compressed_wire_size_is_limited(self):
        # 展開結果が空のメンバーを並べ、通信量だけを増やす。
        empty = gzip.compress(b"")
        count = (100 + _net_safety.COMPRESSED_WIRE_OVERHEAD) // len(empty)
        header = ("Content-Encoding", "gzip")
        self.assertEqual(self.read([empty * count], header), b"")
        with self.assertRaises(_net_safety.ResponseTooLargeError):
            self.read([empty * count, empty], header)

    def test_content_length_boundary_and_contradictions(self):
        name = "Content-Length"
        self.assertEqual(self.read([b"ok"], (name, "100")), b"ok")
        self.assertEqual(self.read([b"ok"], (name, "2"), (name, "2")), b"ok")
        for value in ("101", "9" * 5000):
            with self.subTest(size=len(value)):
                with self.assertRaises(_net_safety.ResponseTooLargeError):
                    self.read([AssertionError("本文を読みました")], (name, value))
        malformed = [(name, "-1")], [(name, "2"), (name, "3")], [(name, "2, 3")]
        for headers in (*malformed, [(name, "+2")], [(name, "abc")], [(name, "")]):
            with self.subTest(headers=headers):
                with self.assertRaises(_net_safety.MalformedResponseError) as raised:
                    self.read([AssertionError("本文を読みました")], *headers)
                self.assertEqual(raised.exception.reason, "decode")

    def test_invalid_compressed_streams(self):
        complete = gzip.compress(b"body")
        raw = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        raw_deflate = raw.compress(b"body") + raw.flush()
        cases = (
            ("gzip", []),
            ("gzip", [b"\x1f"]),
            ("gzip", [b"plain text"]),
            ("gzip", [complete[:-1]]),
            ("gzip", [complete, b"\x00"]),
            ("gzip", [complete, b"\x1f"]),
            ("gzip", [complete, b"\x00" * 8]),
            ("gzip", [complete[:12] + b"\xff\xff\xff\xff" + complete[16:]]),
            ("deflate", []),
            ("deflate", [b"\x78"]),
            ("deflate", [zlib.compress(b"body")[:-1]]),
            ("deflate", [zlib.compress(b"body"), b"x"]),
            ("deflate", [raw_deflate, b"x"]),
            ("deflate", [raw_deflate[:-1]]),
        )
        for encoding, chunks in cases:
            with self.subTest(encoding=encoding, chunks=chunks):
                with self.assertRaises(_net_safety.DecompressionError):
                    self.read(chunks, ("Content-Encoding", encoding))

    def test_content_encoding_policy(self):
        name = "Content-Encoding"
        self.assertEqual(self.read([b"ok"], (name, "Identity")), b"ok")
        self.assertEqual(self.read([b"ok"], (name, "")), b"ok")
        for values in (["br"], ["zstd"], ["gzip, identity"], ["gzip", "gzip"]):
            with self.subTest(values=values):
                with self.assertRaises(_net_safety.UnsupportedEncodingError):
                    self.read([b"ok"], *((name, value) for value in values))

    def test_expired_deadline_stops_buffered_reads(self):
        with self.assertRaises(_net_safety.FeedTimeoutError):
            self.read([b"ok"], deadline=time.monotonic() - 1)


class ErrorClassificationTests(unittest.TestCase):
    def classify(self, error):
        with self.assertRaises(_net_safety.NetSafetyError) as raised:
            with _net_safety._translate_errors():
                raise error
        return type(raised.exception), raised.exception.reason

    def test_library_errors_map_to_fixed_reasons(self):
        net = _net_safety
        pool = Mock()
        cases = (
            # requests の SSLError は ConnectionError の派生なので、先に判定する。
            (requests.exceptions.SSLError("x"), net.FeedTLSError, "tls"),
            (urllib3.exceptions.SSLError("x"), net.FeedTLSError, "tls"),
            (requests.exceptions.ConnectTimeout("x"), net.FeedTimeoutError, "timeout"),
            (requests.exceptions.ReadTimeout("x"), net.FeedTimeoutError, "timeout"),
            (
                urllib3.exceptions.ReadTimeoutError(pool, "/", "x"),
                net.FeedTimeoutError,
                "timeout",
            ),
            (TimeoutError("x"), net.FeedTimeoutError, "timeout"),
            (
                requests.exceptions.ConnectionError("x"),
                net.FeedTransientConnectionError,
                "connect",
            ),
            (
                urllib3.exceptions.ProtocolError("x"),
                net.FeedTransientConnectionError,
                "connect",
            ),
            (ConnectionResetError("x"), net.FeedTransientConnectionError, "connect"),
            (requests.exceptions.InvalidURL("x"), net.InvalidURLError, "invalid_url"),
            (
                requests.exceptions.InvalidHeader("x"),
                net.MalformedResponseError,
                "decode",
            ),
        )
        for error, expected, reason in cases:
            with self.subTest(error=type(error).__name__):
                self.assertEqual(self.classify(error), (expected, reason))

    def test_every_reason_is_in_the_diagnostic_list(self):
        pending = [_net_safety.NetSafetyError]
        while pending:
            error_class = pending.pop()
            pending += error_class.__subclasses__()
            self.assertIn(error_class.default_reason, check_rss.DIAGNOSTIC_REASONS)
            self.assertEqual(str(error_class()), error_class.default_reason)


class ResponseStatusTests(E2ECase):
    """S7: 200 以外の 2xx、Location のない 3xx、本文読取中の TLS 障害。"""

    def fetch_error(self, reply):
        self.server = self.feed_server()
        self.server.route("/feed.xml", reply)
        error = self.catch(lambda: check_rss.fetch_feed(FEED_URL))
        self.assertEqual(len(self.server.received), 1, "再試行しました")
        self.sleep.assert_not_called()
        return error

    def test_other_success_statuses_are_not_a_feed(self):
        for status in (201, 202, 203, 204, 206):
            with self.subTest(status=status):
                error = self.fetch_error(feed_reply(rss_item(1), status=status))
                self.assertIs(type(error), _net_safety.FeedUnexpectedStatusError)
                self.assertEqual(
                    (error.reason, error.status_code), ("unexpected", status)
                )

    def test_redirect_without_location_is_an_invalid_destination(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                error = self.fetch_error(feed_reply(rss_item(1), status=status))
                self.assertIs(type(error), _net_safety.RedirectLocationError)
                self.assertEqual(
                    (error.reason, error.status_code), ("invalid_url", status)
                )

    def test_unfollowed_redirect_statuses_are_errors(self):
        for status in (300, 304, 305):
            with self.subTest(status=status):
                reply = Reply(status=status, headers=(("Location", "/other.xml"),))
                error = self.fetch_error(reply)
                self.assertIs(type(error), _net_safety.FeedUnexpectedStatusError)
                self.assertEqual(self.server.paths(), ["/feed.xml"])

    def test_unexpected_status_is_reported_without_a_number(self):
        server = self.feed_server()
        server.route("/blog.xml", Reply(status=202))
        self.write_config(
            [("ja-blog", "DISCORD_WEBHOOK_BLOG", f"https://{FEED_HOST}/blog.xml")]
        )
        with patch.dict("os.environ", {"DISCORD_WEBHOOK_BLOG": BLOG_WEBHOOK}):
            code, _, stderr = self.run_main()
        self.assertEqual(code, 1)
        self.assertEqual(
            stderr,
            "エラー: feed_unavailable_or_invalid feed=ja-blog reason=unexpected\n",
        )

    def test_tls_failure_while_reading_the_body_is_not_retried(self):
        with patch.object(
            urllib3.HTTPResponse, "read1", side_effect=urllib3.exceptions.SSLError("x")
        ):
            error = self.fetch_error(feed_reply(rss_item(1)))
        self.assertIs(type(error), _net_safety.FeedTLSError)

    def test_truncated_body_is_a_connection_failure(self):
        server = self.feed_server()
        short = Reply(body=b"<rss>", headers=(("Content-Length", "100"),))
        server.route("/feed.xml", short)
        error = self.catch(lambda: check_rss.fetch_feed(FEED_URL))
        self.assertIs(type(error), _net_safety.FeedTransientConnectionError)
        self.assertEqual(error.reason, "connect")
        self.assertEqual(len(server.received), 2)

    def test_name_resolution_failure_is_retried_with_dns_reason(self):
        error = self.catch(lambda: check_rss.fetch_feed(FEED_URL))
        self.assertIs(type(error), _net_safety.FeedTransientConnectionError)
        self.assertEqual(error.reason, "dns")
        self.assertEqual(self.internet.lookups, [FEED_HOST, FEED_HOST])

    def test_non_ascii_location_is_followed(self):
        server = self.feed_server()
        location = "/記事.xml".encode().decode("latin-1")
        server.route("/feed.xml", Reply(status=302, headers=(("Location", location),)))
        server.route("/%E8%A8%98%E4%BA%8B.xml", feed_reply(rss_item(1)))
        feed = check_rss.fetch_feed(FEED_URL)
        self.assertEqual(feed.entries[0].id, "article-1")


class WebhookTransportTests(E2ECase):
    def post(self):
        return _net_safety.post_webhook(BLOG_WEBHOOK, {"embeds": []})

    def test_ambiguous_failures_keep_requests_exception_types(self):
        # S5: 配送結果が不明な失敗を、呼出側が区別できる型のまま渡す。
        self.internet.dns["discord.com"] = [DISCORD_IP]
        for error in (requests.ReadTimeout("x"), requests.ConnectionError("x")):
            with (
                self.subTest(error=type(error).__name__),
                patch.object(requests.Session, "request", side_effect=error),
            ):
                self.assertIs(self.catch(self.post), error)

    def test_unresolvable_discord_host_is_a_connection_error(self):
        self.assertIs(type(self.catch(self.post)), requests.ConnectionError)

    def test_internal_discord_address_is_never_contacted(self):
        with RawListener() as listener:
            self.internet.dns["discord.com"] = ["127.0.0.1"]
            self.internet.routes[("127.0.0.1", 443)] = listener.port
            error = self.catch(self.post)
            self.assertEqual(listener.accept_count, 0)
        self.assertIsInstance(error, _net_safety.SSRFBlockedError)

    def test_success_is_decided_without_reading_the_body(self):
        broken = Reply(status=200, body=b"x", headers=(("Content-Length", "999"),))
        self.discord_server(broken)
        response = self.post()
        self.assertEqual((response.status_code, response.content), (200, b""))

    def test_oversized_rate_limit_body_is_discarded(self):
        body = b'{"retry_after": 1}' + b" " * _net_safety.MAX_WEBHOOK_RESPONSE_BYTES
        self.discord_server(Reply(status=429, body=body))
        response = self.post()
        self.assertEqual((response.status_code, response.content), (429, b""))


if __name__ == "__main__":
    unittest.main()
