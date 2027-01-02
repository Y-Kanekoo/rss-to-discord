"""E2E-01〜06: 取得経路の安全境界を、ローカル TLS サーバだけで検証する。"""

import contextlib
import gzip
import http.client
import io
import os
import socket
import time
import unittest
from unittest.mock import create_autospec, patch
import zlib

import feedparser

from _tls_harness import (
    BLOG_WEBHOOK,
    FEED_HOST,
    OTHER_PUBLIC_IP,
    PUBLIC_IP,
    THIRD_PUBLIC_IP,
    E2ECase,
    RawListener,
    Reply,
    check_rss,
    drip_body,
    drip_headers,
    feed_reply,
    rss,
    rss_item,
)

try:
    import _net_safety
except ModuleNotFoundError:
    # 修正前のコードでは各テストを個別に失敗させ、RED の根拠を残す。
    _net_safety = None

FEED_URL = f"https://{FEED_HOST}/feed.xml"
BLOCKED = ("SSRFBlockedError", "InvalidURLError")
BODY_READS = ("read", "read1", "readinto")


def require_net_safety(case):
    if _net_safety is None:
        case.fail("scripts/_net_safety.py が未実装です")
    return _net_safety


def fetch_once(url):
    """再試行を含まない1回分の取得。修正前は fetch_feed が相当する。"""
    if _net_safety is None:
        return check_rss.fetch_feed(url)
    return _net_safety.safe_fetch_bytes(url)


@contextlib.contextmanager
def time_limits(*, total, read):
    if _net_safety is None:
        with patch.object(check_rss, "FETCH_TIMEOUT", read):
            yield
        return
    with (
        patch.object(_net_safety, "TOTAL_FETCH_TIMEOUT", total),
        patch.object(_net_safety, "READ_TIMEOUT", read),
    ):
        yield


@contextlib.contextmanager
def count_body_bytes():
    """http.client が呼出側へ渡した本文のバイト数を数える。"""
    sizes = []
    original = {name: getattr(http.client.HTTPResponse, name) for name in BODY_READS}

    def counted(name):
        def read(response, *args, **kwargs):
            data = original[name](response, *args, **kwargs)
            sizes.append(data if isinstance(data, int) else len(data))
            return data

        return read

    with contextlib.ExitStack() as stack:
        for name in BODY_READS:
            stack.enter_context(
                patch.object(http.client.HTTPResponse, name, counted(name))
            )
        yield sizes


class RecordingInflater:
    """zlib の展開1回ごとの出力量と flush 呼出しを記録する。"""

    def __init__(self, inner, outputs, flushes):
        self._inner = inner
        self.outputs = outputs
        self.flushes = flushes

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def decompress(self, *args, **kwargs):
        data = self._inner.decompress(*args, **kwargs)
        self.outputs.append(len(data))
        return data

    def flush(self, *args):
        self.flushes.append(1)
        return self._inner.flush(*args)


@contextlib.contextmanager
def record_inflation():
    outputs, flushes = [], []
    real = zlib.decompressobj

    def factory(*args, **kwargs):
        return RecordingInflater(real(*args, **kwargs), outputs, flushes)

    with patch.object(zlib, "decompressobj", factory):
        yield outputs, flushes


class E2E01SsrfTests(E2ECase):
    def test_internal_url_is_rejected_before_tcp_connect(self):
        hosts = ("127.0.0.1", "localhost", "0x7f000001", "2130706433", "0177.0.0.1")
        for host in hosts:
            with self.subTest(host=host), RawListener() as listener:
                error = self.catch(
                    lambda: check_rss.fetch_feed(f"https://{host}:{listener.port}/rss")
                )
                self.assertEqual(listener.accept_count, 0, "内部宛に接続しました")
                self.assert_rejected(error, BLOCKED)

    def test_name_resolving_to_internal_address_never_connects(self):
        addresses = (
            "127.0.0.1",
            "169.254.169.254",
            "100.64.0.1",
            "168.63.129.16",
            "192.88.99.1",
            "64:ff9b::1",
            "::ffff:127.0.0.1",
        )
        for address in addresses:
            with self.subTest(address=address), RawListener() as listener:
                self.internet.dns[FEED_HOST] = [address]
                self.internet.routes[(address, 443)] = listener.port
                error = self.catch(lambda: check_rss.fetch_feed(FEED_URL))
                self.assertEqual(listener.accept_count, 0, "内部宛に接続しました")
                self.assertEqual(self.internet.attempts, [])
                self.assert_rejected(error, "SSRFBlockedError", "blocked_address")

    def test_one_internal_address_among_public_ones_blocks_all(self):
        with RawListener() as listener:
            self.internet.dns[FEED_HOST] = [PUBLIC_IP, "127.0.0.1"]
            self.internet.routes[(PUBLIC_IP, 443)] = listener.port
            self.internet.routes[("127.0.0.1", 443)] = listener.port
            error = self.catch(lambda: check_rss.fetch_feed(FEED_URL))
            self.assertEqual(listener.accept_count, 0, "一部検証のまま接続しました")
            self.assert_rejected(error, "SSRFBlockedError", "blocked_address")


class E2E02RedirectTests(E2ECase):
    def setUp(self):
        super().setUp()
        self.server = self.feed_server()

    def redirect(self, location, status=302):
        self.server.route(
            "/feed.xml", Reply(status=status, headers=(("Location", location),))
        )

    def test_unsafe_destination_is_never_contacted(self):
        with RawListener() as listener:
            # 名前解決とIP検証を通過する環境でも、URL 検証だけで遷移を止める。
            self.internet.dns["127.0.0.1"] = [OTHER_PUBLIC_IP]
            public = "public.example.test"
            self.internet.dns[public] = [OTHER_PUBLIC_IP]
            self.internet.routes[(OTHER_PUBLIC_IP, 80)] = listener.port
            self.internet.routes[(OTHER_PUBLIC_IP, 443)] = listener.port
            locations = (
                f"http://{public}/rss",
                "https://127.0.0.1/rss",
                "file:///etc/passwd",
                f"https://user:pw@{public}/rss",
            )
            for location in locations:
                with self.subTest(location=location):
                    self.redirect(location)
                    error = self.catch(lambda: check_rss.fetch_feed(FEED_URL))
                    self.assertEqual(listener.accept_count, 0, "遷移先へ接続しました")
                    self.assert_rejected(error, BLOCKED)

    def test_redirect_to_internal_name_is_resolved_and_blocked(self):
        with RawListener() as listener:
            self.internet.dns["rebind.example.test"] = ["10.0.0.5"]
            self.internet.routes[("10.0.0.5", 443)] = listener.port
            self.redirect("https://rebind.example.test/rss")
            error = self.catch(lambda: check_rss.fetch_feed(FEED_URL))
            self.assertEqual(listener.accept_count, 0, "遷移先へ接続しました")
            self.assert_rejected(error, "SSRFBlockedError", "blocked_address")

    def test_sixth_consecutive_redirect_is_refused(self):
        for hop in range(6):
            self.server.route(
                f"/hop/{hop}",
                Reply(status=302, headers=(("Location", f"/hop/{hop + 1}"),)),
            )
        self.server.route("/hop/6", feed_reply(rss_item(1)))
        error = self.catch(
            lambda: check_rss.fetch_feed(f"https://{FEED_HOST}/hop/0"),
        )
        self.assert_rejected(error, "RedirectLimitError", "redirect_limit")
        self.assertEqual(self.server.paths(), [f"/hop/{hop}" for hop in range(6)])

    def test_five_redirects_reach_the_feed_with_fixed_headers(self):
        require_net_safety(self)
        statuses = (301, 302, 303, 307, 308)
        for hop, status in enumerate(statuses):
            self.server.route(
                f"/hop/{hop}",
                Reply(status=status, headers=(("Location", f"/hop/{hop + 1}"),)),
            )
        self.server.route("/hop/5", feed_reply(rss_item(1)))
        feed = check_rss.fetch_feed(f"https://{FEED_HOST}/hop/0")
        self.assertEqual(feed.entries[0].id, "article-1")
        for received in self.server.received:
            self.assertEqual(
                received.headers,
                {
                    "Host": FEED_HOST,
                    "User-Agent": feedparser.USER_AGENT,
                    "Accept": feedparser.http.ACCEPT_HEADER,
                    "Accept-Encoding": "gzip, deflate",
                },
            )

    def test_redirect_body_is_never_read(self):
        self.server.route(
            "/feed.xml",
            Reply(
                status=302,
                headers=(("Location", "/moved.xml"), ("Content-Encoding", "gzip")),
                body=gzip.compress(bytes(2 * 1024 * 1024)),
            ),
        )
        self.server.route("/moved.xml", feed_reply(rss_item(1)))
        with count_body_bytes() as sizes:
            feed = check_rss.fetch_feed(FEED_URL)
        self.assertEqual(feed.entries[0].id, "article-1")
        self.assertEqual(sum(sizes), len(rss(rss_item(1))), "3xx の本文を読みました")


class E2E03ResolverTests(E2ECase):
    def test_validated_address_is_used_without_second_lookup(self):
        net_safety = require_net_safety(self)
        server = self.feed_server()
        server.route("/feed.xml", feed_reply(rss_item(1)))
        answers = [PUBLIC_IP, "127.0.0.1"]
        lookups = []

        def rebinding_resolver(host, port, *, type):
            lookups.append((host, port, type))
            address = answers[min(len(lookups), len(answers)) - 1]
            return [(socket.AF_INET, type, 6, "", (address, port))]

        with patch.object(
            socket, "getaddrinfo", side_effect=AssertionError("再解決禁止")
        ) as getaddrinfo:
            result = net_safety.safe_fetch_bytes(
                FEED_URL,
                _resolver=rebinding_resolver,
                _addr_rewrite=lambda _address: ("127.0.0.1", server.port),
                _peer_check=lambda _ip: None,
                _cafile=self.pki.ca,
            )
        self.assertEqual(result.body, rss(rss_item(1)))
        self.assertEqual(lookups, [(FEED_HOST, 443, socket.SOCK_STREAM)])
        getaddrinfo.assert_not_called()

    def test_default_resolver_receives_socket_type_by_keyword(self):
        net_safety = require_net_safety(self)
        server = self.feed_server()
        server.route("/feed.xml", feed_reply(rss_item(1)))
        resolver = create_autospec(
            socket.getaddrinfo,
            return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, 443))
            ],
        )
        with patch.object(socket, "getaddrinfo", resolver):
            result = net_safety.safe_fetch_bytes(FEED_URL)
        self.assertEqual(result.body, rss(rss_item(1)))
        resolver.assert_called_once()
        self.assertEqual(resolver.call_args.args, (FEED_HOST, 443))
        self.assertEqual(resolver.call_args.kwargs, {"type": socket.SOCK_STREAM})


class E2E03bTlsTests(E2ECase):
    def test_valid_certificate_uses_hostname_for_sni_and_host_header(self):
        require_net_safety(self)
        server = self.feed_server()
        server.route("/feed.xml", feed_reply(rss_item(1)))
        feed = check_rss.fetch_feed(FEED_URL)
        self.assertEqual(feed.entries[0].id, "article-1")
        self.assertEqual(server.sni_names, [FEED_HOST])
        self.assertEqual(server.received[0].headers["Host"], FEED_HOST)

    def assert_tls_failure(self, certificate):
        server = self.feed_server(certificate)
        server.route("/feed.xml", feed_reply(rss_item(1)))
        error = self.catch(lambda: check_rss.fetch_feed(FEED_URL))
        self.assert_rejected(error, "FeedTLSError", "tls")
        self.assertEqual(server.received, [])
        self.assertEqual(server.accept_count, 1, "TLS 失敗を再試行しました")
        self.sleep.assert_not_called()

    def test_certificate_for_another_name_is_rejected_without_retry(self):
        self.assert_tls_failure(self.pki.mismatch)

    def test_untrusted_authority_is_rejected_without_retry(self):
        self.assert_tls_failure(self.pki.untrusted)

    def test_connected_peer_is_checked_again(self):
        net_safety = require_net_safety(self)
        server = self.feed_server()
        server.route("/feed.xml", feed_reply(rss_item(1)))
        error = self.catch(
            lambda: net_safety.safe_fetch_bytes(
                FEED_URL,
                _addr_rewrite=lambda _address: ("127.0.0.1", server.port),
                _cafile=self.pki.ca,
            )
        )
        self.assert_rejected(error, "SSRFBlockedError", "blocked_address")
        self.assertEqual(server.received, [])


class E2E04ProxyTests(E2ECase):
    def test_proxy_environment_is_ignored_for_fetch_and_send(self):
        server = self.feed_server()
        server.route("/feed.xml", feed_reply(rss_item(1)))
        discord = self.discord_server()
        with RawListener() as proxy:
            address = f"http://127.0.0.1:{proxy.port}"
            names = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
            variables = {name: address for name in names}
            variables |= {name.lower(): address for name in names}
            with patch.dict(os.environ, variables):
                failures = []
                try:
                    feed = check_rss.fetch_feed(FEED_URL)
                    check_rss.send_to_discord(BLOG_WEBHOOK, {"title": "Offline"})
                except Exception as error:
                    failures.append(type(error).__name__)
            self.assertEqual(proxy.accept_count, 0, "プロキシへ接続しました")
        self.assertEqual(failures, [])
        self.assertEqual(feed.entries[0].id, "article-1")
        self.assertEqual(len(discord.received), 1)


class E2E05BodyLimitTests(E2ECase):
    def setUp(self):
        super().setUp()
        self.server = self.feed_server()

    def serve(self, body, *headers, **options):
        self.server.route("/feed.xml", Reply(body=body, headers=headers, **options))

    def test_compressed_bomb_stops_one_byte_over_the_limit(self):
        bomb = gzip.compress(bytes(20 * 1024 * 1024))
        self.assertLess(len(bomb), 32 * 1024)
        self.serve(bomb, ("Content-Encoding", "gzip"))
        with record_inflation() as (outputs, flushes):
            error = self.catch(lambda: check_rss.fetch_feed(FEED_URL))
        self.assert_rejected(error, "ResponseTooLargeError", "too_large")
        limit = require_net_safety(self).MAX_FEED_BYTES
        self.assertTrue(outputs)
        self.assertLessEqual(max(outputs), limit + 1)
        self.assertEqual(sum(outputs), limit + 1)
        self.assertEqual(flushes, [])

    def test_declared_oversize_is_refused_without_reading_the_body(self):
        # 本文も上限を超えて送り、読みながらの打切りと事前拒否を区別する。
        self.serve(bytes(6 * 1024 * 1024), ("Content-Length", "999999999"))
        with count_body_bytes() as sizes:
            error = self.catch(lambda: check_rss.fetch_feed(FEED_URL))
        self.assert_rejected(error, "ResponseTooLargeError", "too_large")
        self.assertEqual(sum(sizes), 0, "上限超過の本文を読みました")

    def test_stacked_content_encoding_is_refused(self):
        body = gzip.compress(gzip.compress(rss(rss_item(1))))
        self.serve(body, ("Content-Encoding", "gzip, gzip"))
        error = self.catch(lambda: check_rss.fetch_feed(FEED_URL))
        self.assert_rejected(error, "UnsupportedEncodingError", "unsupported_encoding")

    def test_truncated_gzip_is_refused(self):
        body = gzip.compress(rss(rss_item(1)))[:-12]
        self.serve(body, ("Content-Encoding", "gzip"))
        error = self.catch(lambda: check_rss.fetch_feed(FEED_URL))
        self.assert_rejected(error, "DecompressionError", "decode")

    def test_trailing_bytes_after_gzip_are_refused(self):
        body = gzip.compress(rss(rss_item(1))) + b"trailing"
        self.serve(body, ("Content-Encoding", "gzip"))
        error = self.catch(lambda: check_rss.fetch_feed(FEED_URL))
        self.assert_rejected(error, "DecompressionError", "decode")

    def test_chunked_plain_body_over_the_limit_is_refused(self):
        padding = b" " * (5 * 1024 * 1024)
        self.serve(rss(rss_item(1)) + padding, chunk_size=64 * 1024)
        error = self.catch(lambda: check_rss.fetch_feed(FEED_URL))
        self.assert_rejected(error, "ResponseTooLargeError", "too_large")


class E2E05bDeadlineTests(E2ECase):
    def assert_deadline(self, *, read=1.0):
        started = time.monotonic()
        with time_limits(total=1.0, read=read):
            try:
                fetch_once(FEED_URL)
                error = None
            except Exception as caught:
                error = caught
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.8, "全体期限で打ち切られていません")
        self.assertIsNotNone(error)
        self.assert_rejected(error, "FeedTimeoutError", "timeout")
        self.assertGreater(elapsed, 0.8)

    def test_slow_headers_are_cut_at_the_total_deadline(self):
        server = self.feed_server()
        server.route("/feed.xml", drip_headers(server))
        self.assert_deadline()

    def test_slow_body_is_cut_at_the_total_deadline(self):
        server = self.feed_server()
        server.route("/feed.xml", drip_body(server))
        self.assert_deadline()

    def test_silent_server_is_cut_before_the_read_timeout(self):
        # 読取りの制限時間が長くても、残りの全体期限を優先する。
        server = self.feed_server()
        server.route("/feed.xml", lambda _handler: server.stopping.wait(10))
        self.assert_deadline(read=5.0)

    def test_stalled_addresses_share_the_total_deadline(self):
        addresses = [PUBLIC_IP, OTHER_PUBLIC_IP, THIRD_PUBLIC_IP]
        self.internet.dns[FEED_HOST] = addresses
        self.internet.stalled.update(addresses)
        self.assert_deadline()
        # 1件目で期限を使い切るため、残りの宛先は試行しない。
        self.assertEqual(self.internet.attempts, [(PUBLIC_IP, 443)])


class E2E06ParsingTests(E2ECase):
    def setUp(self):
        super().setUp()
        self.server = self.feed_server()

    def test_supported_encodings_are_decoded(self):
        document = rss(rss_item(1))
        half = len(document) // 2
        raw = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        raw_deflate = raw.compress(document) + raw.flush()
        members = gzip.compress(document[:half]) + gzip.compress(document[half:])
        cases = (
            ("identity", document, 0),
            ("gzip", gzip.compress(document), 0),
            ("x-gzip", gzip.compress(document), 0),
            ("gzip", members, 0),
            ("gzip", members, 1),
            ("deflate", zlib.compress(document), 0),
            ("deflate", zlib.compress(document), 1),
            ("deflate", raw_deflate, 0),
            ("deflate", raw_deflate, 1),
        )
        for encoding, body, chunk_size in cases:
            with self.subTest(encoding=encoding, chunk_size=chunk_size, size=len(body)):
                self.server.route(
                    "/feed.xml",
                    Reply(
                        body=body,
                        headers=(
                            ("Content-Type", "application/rss+xml"),
                            ("Content-Encoding", encoding),
                        ),
                        chunk_size=chunk_size,
                    ),
                )
                feed = check_rss.fetch_feed(FEED_URL)
                self.assertEqual([entry.id for entry in feed.entries], ["article-1"])

    def test_charset_and_relative_urls_use_the_validated_response(self):
        title = "テスト自動化の新着"
        document = (
            '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">'
            "<title>Offline</title><entry><id>posts/1</id>"
            f'<title>{title}</title><link href="/posts/1"/></entry></feed>'
        )
        for charset in ("Shift_JIS", "EUC-JP"):
            with self.subTest(charset=charset):
                self.server.route(
                    "/old.xml", Reply(status=301, headers=(("Location", "/a/new.xml"),))
                )
                self.server.route(
                    "/a/new.xml",
                    Reply(
                        body=document.encode(charset),
                        headers=(
                            (
                                "Content-Type",
                                f"application/atom+xml; charset={charset}",
                            ),
                            # サーバの自己申告は基準URLに使わない。
                            ("Content-Location", "https://elsewhere.example.test/x/"),
                        ),
                    ),
                )
                feed = check_rss.fetch_feed(f"https://{FEED_HOST}/old.xml")
                entry = feed.entries[0]
                self.assertEqual(entry.title, title)
                self.assertEqual(entry.link, f"https://{FEED_HOST}/posts/1")
                self.assertEqual(entry.id, f"https://{FEED_HOST}/a/posts/1")

    def test_response_body_is_never_treated_as_a_path(self):
        local = self.root / "local-feed.xml"
        local.write_bytes(rss(rss_item(1, title="LOCAL FILE")))
        self.server.route("/feed.xml", Reply(body=str(local).encode()))
        with patch.object(
            check_rss.feedparser, "parse", wraps=feedparser.parse
        ) as parse:
            error = self.catch(lambda: check_rss.fetch_feed(FEED_URL))
        self.assertIsInstance(error, RuntimeError)
        self.assertIsInstance(parse.call_args.args[0], io.BytesIO)

    def test_local_path_and_file_url_are_not_opened(self):
        local = self.root / "local-feed.xml"
        local.write_bytes(rss(rss_item(1)))
        for target in (
            str(local),
            local.as_uri(),
            "/etc/hosts",
            "http://example.test/",
        ):
            with (
                self.subTest(scheme=target.partition(":")[0][:5]),
                patch.object(
                    check_rss.feedparser, "parse", wraps=feedparser.parse
                ) as parse,
            ):
                error = self.catch(lambda target=target: check_rss.fetch_feed(target))
                parse.assert_not_called()
                self.assert_rejected(error, "InvalidURLError", "invalid_url")


if __name__ == "__main__":
    unittest.main()
