"""E2E-07〜09・11・13・14: 取得から送信・保存までをローカル TLS で検証する。"""

import gzip
import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from _tls_harness import (
    BLOG_WEBHOOK,
    DISCORD_IP,
    FEED_HOST,
    OTHER_PUBLIC_IP,
    PUBLIC_IP,
    RELEASE_WEBHOOK,
    E2ECase,
    RawListener,
    Reply,
    TlsServer,
    check_rss,
    feed_reply,
    offline_pki,
    rss_item,
)

ROOT = Path(__file__).resolve().parents[1]
BLOG = "DISCORD_WEBHOOK_BLOG"
RELEASE = "DISCORD_WEBHOOK_RELEASE"


def feed_url(name):
    return f"https://{FEED_HOST}/{name}.xml"


def payloads(server):
    return [json.loads(item.body) for item in server.received]


def sent_urls(server):
    return [payload["embeds"][0]["url"] for payload in payloads(server)]


def article(index):
    return f"https://{FEED_HOST}/articles/{index}"


class DeliveryCase(E2ECase):
    def setUp(self):
        super().setUp()
        self.feeds = self.feed_server()
        self.write_config(
            [
                ("ja-blog", BLOG, feed_url("blog")),
                ("release-tool", RELEASE, feed_url("release")),
            ]
        )
        self.write_state()
        os.environ[BLOG] = BLOG_WEBHOOK

    def saved_guids(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))["sent_guids"]


class E2E07PayloadTests(DeliveryCase):
    def test_embed_is_neutralised_and_mentions_are_disabled(self):
        discord = self.discord_server()
        bad_host = "evil.example.test"
        enclosure = '<enclosure type="image/png" length="1" url="{}"/>'
        items = [
            rss_item(
                1,
                title="@everyone Hello\nWorld A\u202eB",
                description=f"L1\nL2 [fake](https://{bad_host}) [TAG]",
                extra=enclosure.format("https://img.example.test/ok.png"),
            ),
            rss_item(2, extra=enclosure.format("DATA:image/png;base64,AA==")),
            rss_item(3, extra=enclosure.format("http://img.example.test/x.png")),
            rss_item(4, extra=enclosure.format("https://127.0.0.1/x.png")),
            rss_item(5, link="javascript:alert(1)"),
            rss_item(6, link=f"https://user:pw@{bad_host}/"),
            rss_item(7, link="ftp://files.example.test/a"),
        ]
        self.feeds.route("/blog.xml", feed_reply(*items))
        code, summary, stderr = self.run_main()
        embeds = [payload["embeds"][0] for payload in payloads(discord)]
        for payload in payloads(discord):
            self.assertEqual(payload.get("allowed_mentions"), {"parse": []})
        self.assertEqual(
            [embed["url"] for embed in embeds],
            [article(index) for index in range(1, 5)],
        )
        self.assertEqual(embeds[0]["title"], "@everyone Hello World AB")
        self.assertEqual(
            embeds[0]["description"], f"L1\nL2 [fake]\\(https://{bad_host}) [TAG]"
        )
        self.assertEqual(
            [embed.get("thumbnail") for embed in embeds],
            [{"url": "https://img.example.test/ok.png"}, None, None, None],
        )
        self.assertEqual(code, 1)
        self.assertEqual(summary["errors"], ["entry_invalid"])
        self.assertEqual(summary["failed"], 3)
        self.assertEqual(
            stderr.count("エラー: entry_invalid feed=ja-blog reason=entry_invalid\n"), 3
        )

    def test_invalid_webhook_only_stops_its_own_feed(self):
        discord = self.discord_server()
        self.feeds.route("/blog.xml", feed_reply(rss_item(1)))
        self.feeds.route("/release.xml", feed_reply(rss_item(2)))
        path = RELEASE_WEBHOOK.removeprefix("https://discord.com")
        with RawListener() as listener:
            self.internet.dns["evildiscord.com"] = [OTHER_PUBLIC_IP]
            self.internet.dns["example.invalid"] = [OTHER_PUBLIC_IP]
            self.internet.routes[(OTHER_PUBLIC_IP, 443)] = listener.port
            for host in ("evildiscord.com", "example.invalid"):
                with self.subTest(host=host):
                    self.write_state()
                    discord.received.clear()
                    os.environ[RELEASE] = f"https://{host}{path}"
                    code, summary, stderr = self.run_main()
                    self.assertEqual(listener.accept_count, 0, "不正な宛先へ接続")
                    self.assertEqual(code, 1)
                    self.assertEqual(summary["errors"], ["invalid_webhook"])
                    self.assertEqual(sent_urls(discord), [article(1)])
                    self.assertEqual(self.saved_guids(), ["article-1"])
                    self.assertIn(
                        "エラー: invalid_webhook feed=release-tool "
                        "reason=invalid_webhook\n",
                        stderr,
                    )
                    self.assertNotIn("fake_rel_tok01", stderr)


class E2E08RateLimitTests(DeliveryCase):
    SECRET = "private-response-token"

    def setUp(self):
        super().setUp()
        self.feeds.route("/blog.xml", feed_reply(rss_item(1)))

    def limited(self, body):
        return Reply(status=429, body=body)

    def assert_not_retried(self, body):
        discord = self.discord_server(self.limited(body), Reply(status=204))
        code, summary, stderr = self.run_main()
        self.sleep.assert_not_called()
        self.assertEqual(code, 1)
        self.assertEqual(summary["errors"], ["delivery_failed"])
        self.assertEqual(len(discord.received), 1)
        self.assertEqual(self.saved_guids(), [])
        self.assertNotIn(self.SECRET, self.out.getvalue() + stderr)
        self.assertIn("feed=ja-blog reason=delivery_failed", stderr)

    def test_html_rate_limit_body_fails_without_waiting(self):
        self.assert_not_retried(f"<html>{self.SECRET}</html>".encode())

    def test_non_object_rate_limit_body_fails_without_waiting(self):
        self.assert_not_retried(b"[1]")

    def test_excessive_wait_is_refused(self):
        self.assert_not_retried(b'{"retry_after": 999}')

    def test_negative_wait_is_refused(self):
        self.assert_not_retried(b'{"retry_after": -1}')

    def test_valid_rate_limit_is_retried_once(self):
        discord = self.discord_server(
            self.limited(b'{"retry_after": 1.5}'), Reply(status=204)
        )
        code, summary, stderr = self.run_main()
        self.assertEqual((code, summary["sent"]), (0, 1), stderr)
        self.assertEqual(len(discord.received), 2)
        self.assertEqual([call.args for call in self.sleep.call_args_list], [(1.5,)])

    def test_second_rate_limit_is_a_failure(self):
        discord = self.discord_server(self.limited(b'{"retry_after": 1}'))
        code, summary, stderr = self.run_main()
        self.assertEqual((code, summary["failed"]), (1, 1))
        self.assertEqual(len(discord.received), 2)
        self.assertEqual(self.sleep.call_count, 1)
        self.assertIn("reason=delivery_failed status=429\n", stderr)

    def test_server_error_body_and_token_stay_private(self):
        self.discord_server(Reply(status=500, body=self.SECRET.encode()))
        code, summary, stderr = self.run_main()
        self.assertEqual((code, summary["failed"]), (1, 1))
        logs = self.out.getvalue() + stderr
        for secret in (self.SECRET, "fake_blog_tok01", "article-1", FEED_HOST):
            self.assertNotIn(secret, logs)
        self.assertIn(
            "エラー: delivery_failed feed=ja-blog reason=delivery_failed status=500\n",
            stderr,
        )


# scripts/ を sys.path に加えて実モジュールを読み込む（runpy.run_path は使わない）。
CLI_WRAPPER = r"""
import json, os, sys
spec = json.loads(os.environ.pop("E2E_SPEC"))
sys.path[:0] = [spec["scripts"], spec["tests"]]
# ハーネスより先に読み込み、複製した scripts/ を確実に検証対象にする。
import check_rss
assert check_rss.__file__.startswith(spec["scripts"])
import _tls_harness
internet = _tls_harness.LocalInternet(spec["cafile"])
for name, (address, port) in spec["hosts"].items():
    internet.host(name, [address], port)
with internet.active():
    sys.exit(check_rss.main())
"""


class E2E09SymlinkTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        pki = offline_pki()
        self.cafile = pki.ca
        self.feeds = self.enterContext(TlsServer(pki.feed))
        self.feeds.route("/blog.xml", feed_reply(rss_item(1)))
        self.discord = self.enterContext(TlsServer(pki.discord))
        self.discord.route(
            BLOG_WEBHOOK.removeprefix("https://discord.com"), Reply(status=204)
        )
        self.app = self.root / "app"
        shutil.copytree(
            ROOT / "scripts",
            self.app / "scripts",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.state = self.app / "data" / "sent_articles.json"
        self.config = self.app / "config" / "feeds.yml"
        self.summary = self.app / "summary.md"
        for path in (self.state, self.config):
            path.parent.mkdir()
        self.state.write_text('{"sent_guids": [], "last_checked": "2026-10-01"}')
        self.config.write_text(
            "defaults: {max_articles_first_run: 5, rate_limit_interval: 0}\n"
            "feeds:\n"
            f'  - {{id: ja-blog, name: b, url: "{feed_url("blog")}", '
            f"category: ja_blog, webhook_env: {BLOG}}}\n"
        )
        self.summary.write_text("")

    def run_cli(self):
        spec = {
            "scripts": str(self.app / "scripts"),
            "tests": str(ROOT / "tests"),
            "cafile": self.cafile,
            "hosts": {
                FEED_HOST: [PUBLIC_IP, self.feeds.port],
                "discord.com": [DISCORD_IP, self.discord.port],
            },
        }
        return subprocess.run(
            [sys.executable, "-B", "-c", CLI_WRAPPER],
            env={
                "PATH": os.environ.get("PATH", ""),
                "E2E_SPEC": json.dumps(spec),
                "GITHUB_STEP_SUMMARY": str(self.summary),
                BLOG: BLOG_WEBHOOK,
            },
            capture_output=True,
            text=True,
            timeout=30,
        )

    def snapshot(self):
        return {
            path.relative_to(self.outside): path.read_bytes()
            for path in self.outside.rglob("*")
            if path.is_file()
        }

    def assert_fail_closed(self, link, error_code):
        before = self.snapshot()
        result = self.run_cli()
        self.assertEqual(self.snapshot(), before, "リンク先を書き換えました")
        self.assertTrue(link.is_symlink(), "リンクを置き換えました")
        self.assertEqual(len(self.discord.received), 0, "送信しました")
        self.assertEqual(result.returncode, 1, result.stderr)
        summary = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual(summary["errors"], [error_code])

    def replace_with_link(self, path):
        target = self.outside / path.name
        path.rename(target)
        path.symlink_to(target, target_is_directory=target.is_dir())
        return path

    def test_regular_files_are_processed(self):
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.discord.received), 1)
        self.assertEqual(
            json.loads(self.state.read_text())["sent_guids"], ["article-1"]
        )
        self.assertIn("| ja-blog | 1 | 1 | ok |", self.summary.read_text())

    def test_state_file_symlink_is_refused(self):
        self.assert_fail_closed(
            self.replace_with_link(self.state), "state_unreadable_or_invalid"
        )

    def test_state_directory_symlink_is_refused(self):
        self.assert_fail_closed(
            self.replace_with_link(self.state.parent), "state_unreadable_or_invalid"
        )

    def test_config_symlink_is_refused(self):
        self.assert_fail_closed(
            self.replace_with_link(self.config), "feeds_config_invalid"
        )

    def test_summary_symlink_is_refused(self):
        self.assert_fail_closed(
            self.replace_with_link(self.summary), "summary_write_failed"
        )

    def link_fixture(self, kind):
        """kind（file か parent）がリンクの状態ファイルを用意する。"""
        link = self.state if kind == "file" else self.state.parent
        return self.replace_with_link(link)

    def test_load_state_refuses_each_kind_of_symlink(self):
        for kind in ("file", "parent"):
            with self.subTest(kind=kind):
                link = self.link_fixture(kind)
                with self.assertRaises(check_rss.StateError):
                    check_rss.load_state(str(self.state))
                self.restore(link)

    def test_save_state_refuses_each_kind_of_symlink(self):
        for kind in ("file", "parent"):
            with self.subTest(kind=kind):
                link = self.link_fixture(kind)
                before = self.snapshot()
                with self.assertRaises(OSError):
                    check_rss.save_state(
                        str(self.state), {"sent_guids": ["x"], "last_checked": None}
                    )
                self.assertEqual(self.snapshot(), before, "リンク先を書き換えました")
                self.assertTrue(link.is_symlink(), "リンクを置き換えました")
                self.restore(link)

    def restore(self, link):
        target = link.resolve()
        link.unlink()
        target.rename(link)


class E2E11RetryTests(DeliveryCase):
    def test_temporary_server_error_is_retried_once(self):
        self.feeds.route("/blog.xml", Reply(status=503), feed_reply(rss_item(1)))
        discord = self.discord_server()
        code, summary, stderr = self.run_main()
        self.assertEqual((code, summary["sent"]), (0, 1), stderr)
        self.assertEqual(self.feeds.paths(), ["/blog.xml", "/blog.xml"])
        self.assertEqual([call.args for call in self.sleep.call_args_list], [(1.0,)])
        self.assertEqual(sent_urls(discord), [article(1)])

    def test_persistent_server_error_stops_after_one_retry(self):
        self.feeds.route("/blog.xml", Reply(status=503))
        code, _, stderr = self.run_main()
        self.assertEqual(code, 1)
        self.assertEqual(len(self.feeds.received), 2)
        self.assertIn(
            "エラー: feed_unavailable_or_invalid feed=ja-blog "
            "reason=http_5xx status=503\n",
            stderr,
        )

    def test_permanent_failures_are_requested_once_with_fixed_reason(self):
        pki = offline_pki()
        bad_tls = self.enterContext(TlsServer(pki.mismatch))
        self.internet.host("tls.example.test", [OTHER_PUBLIC_IP], bad_tls.port)
        self.internet.dns["internal.example.test"] = ["10.0.0.5"]
        bomb = gzip.compress(bytes(20 * 1024 * 1024))
        self.feeds.route("/missing.xml", Reply(status=404))
        self.feeds.route(
            "/bomb.xml", Reply(body=bomb, headers=(("Content-Encoding", "gzip"),))
        )
        self.feeds.route("/blog.xml", feed_reply(rss_item(1)))
        discord = self.discord_server()
        os.environ[RELEASE] = RELEASE_WEBHOOK
        self.write_config(
            [
                ("missing", RELEASE, feed_url("missing")),
                ("tls", RELEASE, "https://tls.example.test/rss"),
                ("internal", RELEASE, "https://internal.example.test/rss"),
                ("bomb", RELEASE, feed_url("bomb")),
                ("ja-blog", BLOG, feed_url("blog")),
            ]
        )
        code, summary, stderr = self.run_main()
        self.assertEqual(code, 1)
        self.assertEqual(summary["errors"], ["feed_unavailable_or_invalid"])
        self.assertEqual(self.feeds.paths(), ["/missing.xml", "/bomb.xml", "/blog.xml"])
        self.assertEqual(bad_tls.accept_count, 1)
        self.assertEqual(self.internet.lookups.count("internal.example.test"), 1)
        self.sleep.assert_not_called()
        prefix = "エラー: feed_unavailable_or_invalid feed="
        self.assertEqual(
            [line for line in stderr.splitlines() if line.startswith("エラー")],
            [
                f"{prefix}missing reason=http_4xx status=404",
                f"{prefix}tls reason=tls",
                f"{prefix}internal reason=blocked_address",
                f"{prefix}bomb reason=too_large",
            ],
        )
        self.assertEqual(sent_urls(discord), [article(1)])


class E2E13DuplicateLoopTests(DeliveryCase):
    def run_twice(self, discord):
        results = []
        for _ in range(2):
            discord.received.clear()
            code, summary, stderr = self.run_main()
            results.append((code, summary, stderr, sent_urls(discord)))
        return results

    def assert_bad_guid_is_isolated(self, guid):
        discord = self.discord_server()
        self.feeds.route("/blog.xml", feed_reply(rss_item(1, guid=guid), rss_item(2)))
        first, second = self.run_twice(discord)
        self.assertEqual(first[3], [article(2)])
        self.assertEqual(second[3], [], "再送しました")
        for code, summary, stderr, _ in (first, second):
            self.assertEqual(code, 1)
            self.assertEqual(summary["errors"], ["entry_invalid"])
            self.assertIn(
                "エラー: entry_invalid feed=ja-blog reason=guid_invalid\n", stderr
            )
        self.assertEqual(self.saved_guids(), ["article-2"])

    def test_control_character_guid_is_never_sent(self):
        self.assert_bad_guid_is_isolated("a\nb")

    def test_overlong_guid_is_never_sent(self):
        self.assert_bad_guid_is_isolated("g" * 2049)

    def test_full_feed_is_skipped_and_the_next_feed_continues(self):
        discord = self.discord_server()
        os.environ[RELEASE] = RELEASE_WEBHOOK
        existing = [f"old-{index:05d}" for index in range(19_999)]
        self.write_state({"sent_guids": existing, "last_checked": "2026-10-01"})
        self.feeds.route("/blog.xml", feed_reply(rss_item(1), rss_item(2)))
        self.feeds.route("/release.xml", feed_reply(rss_item(3)))
        first, second = self.run_twice(discord)
        self.assertEqual(first[3], [article(3)])
        self.assertEqual(second[3], [], "再送しました")
        for code, summary, stderr, _ in (first, second):
            self.assertEqual(code, 1)
            self.assertEqual(summary["errors"], ["state_capacity_exceeded"])
            self.assertIn(
                "エラー: state_capacity_exceeded feed=ja-blog reason=capacity_limit\n",
                stderr,
            )
        self.assertEqual(self.saved_guids(), existing)


class E2E14RunBudgetTests(DeliveryCase):
    def test_exhausted_budget_keeps_sent_state_and_resumes_without_duplicates(self):
        parameters = inspect.signature(check_rss.main).parameters
        if "_clock" not in parameters:
            self.fail("main に全体の実行予算がありません")
        now = [0.0]

        def accept_slowly(handler):
            now[0] += 500.0
            handler.send_response(204)
            handler.send_header("Content-Length", "0")
            handler.end_headers()

        discord = self.discord_server(accept_slowly)
        self.feeds.route("/blog.xml", feed_reply(rss_item(1), rss_item(2)))
        code, summary, stderr = self.run_main(_clock=lambda: now[0])
        self.assertEqual(code, 1)
        self.assertEqual(summary["errors"], ["run_budget_exceeded"])
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(sent_urls(discord), [article(1)])
        self.assertEqual(self.saved_guids(), ["article-1"])
        self.assertIn("feed=ja-blog reason=run_budget_exceeded", stderr)

        code, summary, stderr = self.run_main(_clock=lambda: now[0])
        self.assertEqual((code, summary["sent"]), (0, 1), stderr)
        self.assertEqual(sent_urls(discord), [article(1), article(2)])
        self.assertEqual(self.saved_guids(), ["article-1", "article-2"])


if __name__ == "__main__":
    unittest.main()
