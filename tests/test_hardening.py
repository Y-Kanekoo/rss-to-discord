"""表示の無害化・状態容量・実行予算・askpass を単体で検証する。"""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import feedparser

from _tls_harness import (
    BLOG_WEBHOOK,
    FEED_HOST,
    RELEASE_WEBHOOK,
    E2ECase,
    Reply,
    check_rss,
    feed_reply,
    rss_item,
)
import persist_state

BLOG_URL = f"https://{FEED_HOST}/blog.xml"
RELEASE_URL = f"https://{FEED_HOST}/release.xml"


def entry(**overrides):
    values = {
        "id": "1",
        "title": "Title",
        "link": "https://example.test/1",
        "description": "",
    }
    return feedparser.FeedParserDict({**values, **overrides})


class EmbedTests(unittest.TestCase):
    def embed(self, **overrides):
        return check_rss.build_embed(entry(**overrides))

    def test_title_is_reduced_to_one_visible_line(self):
        cases = {
            "Hello\nWorld": "Hello World",
            "A\u202eB": "AB",
            "  A \t\r\n B\x7f ": "A B",
            "\u2066A\u2069\u200e\u200f\u061c": "A",
            "記事　その１": "記事　その１",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(self.embed(title=value)["title"], expected)

    def test_title_without_visible_text_is_rejected(self):
        for value in ("", " \n ", "\u202e", None):
            with self.subTest(value=value):
                with self.assertRaises((ValueError, AttributeError)):
                    self.embed(title=value)
                with self.assertRaises((ValueError, AttributeError)):
                    release = {"category": "release", "name": "Tool"}
                    check_rss.build_embed(entry(title=value), release)

    def test_description_keeps_line_breaks_and_disables_masked_links(self):
        cases = {
            "L1\nL2": "L1\nL2",
            "L1\r\nL2\rL3": "L1\nL2\nL3",
            "A\tB\x00C": "A B C",
            "See [fake](https://evil.example.test)": (
                "See [fake]\\(https://evil.example.test)"
            ),
            "[TAG] plain (note)": "[TAG] plain (note)",
            "A\u202eB": "AB",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                embed = self.embed(description=value)
                self.assertEqual(embed["description"], expected)

    def test_all_fields_stay_within_discord_limits(self):
        embed = check_rss.build_embed(
            entry(title="t" * 5000, description="](" * 5000),
            {"category": "release", "name": "n" * 5000},
        )
        footer = embed["footer"]["text"]
        self.assertEqual(len(embed["title"]), 256)
        self.assertEqual(len(embed["description"]), 300)
        self.assertEqual(len(footer), 2048)
        self.assertLessEqual(
            len(embed["title"]) + len(embed["description"]) + len(footer), 6000
        )

    def test_link_policy(self):
        prefix = "https://example.test/"
        longest = prefix + "a" * (2000 - len(prefix))
        for link in ("http://example.test/", longest):
            with self.subTest(size=len(link)):
                self.assertEqual(self.embed(link=link)["url"], link)
        userinfo = f"https://user:pw@{FEED_HOST}/"
        for link in (
            longest + "a",
            "javascript:alert(1)",
            "data:text/html,x",
            "//example.test/",
            "https://",
            "https://example.test/\nx",
            userinfo,
            "",
            None,
        ):
            with self.subTest(link=(link or "")[:30]):
                with self.assertRaises((ValueError, RuntimeError)):
                    self.embed(link=link)

    def test_unsafe_thumbnail_is_dropped_without_rejecting_the_entry(self):
        for url in (
            "http://img.example.test/a.png",
            "DATA:image/png;base64,AA==",
            "https://localhost/a.png",
            "https://169.254.169.254/a.png",
            f"https://user:pw@{FEED_HOST}/a.png",
            "https://img.example.test/" + "a" * 2000,
            7,
        ):
            with self.subTest(url=str(url)[:30]):
                self.assertNotIn("thumbnail", self.embed(enclosures=[{"url": url}]))


class DiagnosticTests(unittest.TestCase):
    def test_only_fixed_values_are_printed(self):
        line = check_rss.safe_diagnostic
        self.assertEqual(line("code"), "エラー: code")
        self.assertEqual(
            line("code", feed_id="f", reason="http_5xx", status_code=503),
            "エラー: code feed=f reason=http_5xx status=503",
        )
        self.assertEqual(
            line("code", reason="https://private.example.test", status_code=202),
            "エラー: code reason=unexpected",
        )


class GuidTests(unittest.TestCase):
    def test_guid_policy(self):
        for guid in ("a", "g" * 2048, "記事 1", "https://example.test/?a=1"):
            with self.subTest(size=len(guid)):
                self.assertTrue(check_rss.is_valid_guid(guid))
        control = ["a\x00", "a\n", "a\x1f", "a\x7f", "a\u2028", "a\u2029"]
        for guid in ("", "g" * 2049, None, 5, "a\ud800", *control):
            with self.subTest(guid=repr(guid)[:20]):
                self.assertFalse(check_rss.is_valid_guid(guid))


class StateFileTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "state.json"
        self.err = self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def sized_state(self, size):
        """保存形式で ちょうど size バイトになる状態を作る。"""
        empty = {"version": 2, "sent_guids": [""], "last_checked": None, "feeds": {}}
        overhead = len(json.dumps(empty, ensure_ascii=False, indent=2)) + 1
        return {**empty, "sent_guids": ["g" * (size - overhead)]}

    def test_state_grown_by_a_merge_can_still_be_loaded(self):
        # S8: 送信前の上限を超えても、読込上限までは次回も読める。
        self.assertGreater(check_rss.MAX_STATE_LOAD_BYTES, check_rss.MAX_STATE_BYTES)
        for size in (check_rss.MAX_STATE_BYTES + 1, check_rss.MAX_STATE_LOAD_BYTES):
            with self.subTest(size=size):
                state = self.sized_state(size)
                check_rss.save_state(str(self.path), state)
                self.assertEqual(self.path.stat().st_size, size)
                self.assertEqual(check_rss.load_state(str(self.path)), state)
                merged = persist_state.merge_states(state, state)
                self.assertEqual(merged, state)

    def test_state_over_the_load_limit_is_refused_and_kept(self):
        state = self.sized_state(check_rss.MAX_STATE_LOAD_BYTES + 1)
        check_rss.save_state(str(self.path), state)
        with self.assertRaises(check_rss.StateError):
            check_rss.load_state(str(self.path))
        self.assertEqual(self.path.stat().st_size, check_rss.MAX_STATE_LOAD_BYTES + 1)

    def test_projected_size_boundary(self):
        limit = check_rss.MAX_STATE_BYTES
        for size, expected in ((limit, False), (limit + 1, True)):
            with self.subTest(size=size):
                state = self.sized_state(size)
                self.assertIs(check_rss.exceeds_state_capacity(state, 1), expected)
        small = self.sized_state(1000)
        for count, expected in ((20_000, False), (20_001, True)):
            with self.subTest(count=count):
                self.assertIs(check_rss.exceeds_state_capacity(small, count), expected)
        for count, expected in ((100, False), (101, True)):
            with self.subTest(feeds=count):
                feeds = {
                    f"feed-{i}": {"sent_guids": [], "last_checked": None}
                    for i in range(count)
                }
                state = {**small, "feeds": feeds}
                self.assertIs(check_rss.exceeds_state_capacity(state, 1), expected)

    def test_existing_history_over_the_limit_is_kept_with_a_warning(self):
        guids = [f"g-{index:05d}" for index in range(20_001)]
        state = {
            "version": 2,
            "sent_guids": ["a"],
            "last_checked": None,
            "feeds": {"release-tool": {"sent_guids": guids, "last_checked": None}},
        }
        check_rss.save_state(str(self.path), state)
        warning = "WARNING: state_capacity_high feed=release-tool count=20001\n"
        self.assertEqual(check_rss.load_state(str(self.path)), state)
        self.assertEqual(self.err.getvalue(), warning)
        merged = persist_state.merge_states(state, state)
        self.assertEqual(merged["feeds"]["release-tool"]["sent_guids"], guids)
        self.assertEqual(self.err.getvalue(), warning * 2)

    def test_special_file_is_refused_without_blocking(self):
        os.mkfifo(self.path)
        with self.assertRaises(check_rss.StateError):
            check_rss.load_state(str(self.path))

    def test_summary_is_written_only_to_a_regular_file(self):
        with self.assertRaises(OSError):
            check_rss._write_summary(os.devnull, {})

    def test_saved_file_is_private_and_leaves_no_temporary(self):
        check_rss.save_state(str(self.path), self.sized_state(200))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.root.iterdir()), [self.path])


class RunBudgetTests(E2ECase):
    def setUp(self):
        super().setUp()
        self.now = 0.0
        self.feeds = self.feed_server()
        self.write_state()
        os.environ["DISCORD_WEBHOOK_BLOG"] = BLOG_WEBHOOK
        self.write_config([("ja-blog", "DISCORD_WEBHOOK_BLOG", BLOG_URL)])

    def run_at(self, started, moment):
        """開始時刻の後、時計が moment を指す状態で1回実行する。"""
        readings = [started]
        return self.run_main(_clock=lambda: readings.pop() if readings else moment)

    def test_wait_needs_room_for_the_next_request(self):
        # S4: 待機と次の通信 25 秒が予算内に収まるときだけ待つ。
        budget = check_rss.RunBudget(420.0, lambda: self.now)
        self.now = 420.0 - 25.0 - 60.0 - 0.001
        budget.require_wait(60.0)
        self.now = 420.0 - 25.0 - 60.0
        with self.assertRaises(check_rss.RunBudgetExceededError):
            budget.require_wait(60.0)
        self.assertFalse(budget.is_exhausted())
        self.now = 420.0
        self.assertTrue(budget.is_exhausted())

    def test_rate_limit_wait_is_refused_near_the_end(self):
        self.feeds.route("/blog.xml", feed_reply(rss_item(1), rss_item(2)))
        limited = Reply(status=429, body=b'{"retry_after": 30}')
        discord = self.discord_server(limited, Reply(status=204))
        code, summary, stderr = self.run_at(0.0, 370.0)
        self.assertEqual(code, 1)
        self.assertEqual(summary["errors"], ["run_budget_exceeded"])
        self.assertEqual((summary["sent"], summary["failed"]), (0, 1))
        self.assertEqual(len(discord.received), 1)
        self.sleep.assert_not_called()
        self.assertEqual(
            stderr,
            "エラー: run_budget_exceeded feed=ja-blog reason=run_budget_exceeded\n",
        )

    def test_fetch_retry_is_refused_near_the_end(self):
        self.feeds.route("/blog.xml", Reply(status=503))
        code, summary, _ = self.run_at(0.0, 394.0)
        self.assertEqual((code, summary["errors"]), (1, ["run_budget_exceeded"]))
        self.assertEqual(len(self.feeds.received), 1)
        self.sleep.assert_not_called()

    def test_fetch_is_not_started_after_the_budget(self):
        code, summary, _ = self.run_at(0.0, 420.0)
        self.assertEqual((code, summary["errors"]), (1, ["run_budget_exceeded"]))
        self.assertEqual(self.feeds.received, [])


class CapacityFlowTests(E2ECase):
    def setUp(self):
        super().setUp()
        self.feeds = self.feed_server()
        self.discord = self.discord_server()
        os.environ["DISCORD_WEBHOOK_BLOG"] = BLOG_WEBHOOK
        os.environ["DISCORD_WEBHOOK_RELEASE"] = RELEASE_WEBHOOK
        self.write_config(
            [
                ("new-feed", "DISCORD_WEBHOOK_RELEASE", RELEASE_URL),
                ("ja-blog", "DISCORD_WEBHOOK_BLOG", BLOG_URL),
            ]
        )
        self.feeds.route("/release.xml", feed_reply(rss_item(1)))
        self.feeds.route("/blog.xml", feed_reply(rss_item(2)))

    def test_refused_new_feed_does_not_consume_capacity(self):
        known = {
            f"feed-{index}": {"sent_guids": ["x"], "last_checked": "2026-10-01"}
            for index in range(100)
        }
        state = {"version": 2, "sent_guids": [], "last_checked": "2026-10-01"}
        self.write_state({**state, "feeds": known})
        code, summary, stderr = self.run_main()
        self.assertEqual((code, summary["errors"]), (1, ["state_capacity_exceeded"]))
        self.assertIn("feed=new-feed reason=capacity_limit", stderr)
        self.assertEqual(summary["sent"], 1)
        saved = json.loads(self.state_path.read_text())
        self.assertEqual(saved["sent_guids"], ["article-2"])
        self.assertEqual(saved["feeds"], known)

    def test_large_history_only_warns(self):
        history = [f"old-{index:05d}" for index in range(9_999)]
        self.write_state({"sent_guids": history, "last_checked": "2026-10-01"})
        code, summary, stderr = self.run_main()
        self.assertEqual((code, summary["sent"]), (0, 2), stderr)
        self.assertEqual(
            stderr, "WARNING: state_capacity_high feed=ja-blog count=10000\n"
        )

    def test_already_sent_invalid_guid_is_not_reported_again(self):
        self.write_state({"sent_guids": ["a\nb"], "last_checked": "2026-10-01"})
        self.feeds.route("/blog.xml", feed_reply(rss_item(2, guid="a\nb")))
        code, summary, stderr = self.run_main()
        self.assertEqual((code, summary["sent"]), (0, 1), stderr)


class AskpassTests(unittest.TestCase):
    TOKEN = "offline-synthetic-value"

    def ask(self, *arguments, token=TOKEN, host="github.com", scheme="https"):
        """生成された askpass を実際のプロセスとして起動する。"""
        with (
            patch.dict(os.environ, {"GITHUB_TOKEN": self.TOKEN}),
            persist_state._network_credential(host, scheme),
        ):
            credential = persist_state._CREDENTIAL.get()
            script = Path(credential.askpass)
            self.assertEqual(script.stat().st_mode & 0o777, 0o700)
            self.assertNotIn(self.TOKEN, script.read_text())
            self.assertNotIn(self.TOKEN, repr(credential))
            result = subprocess.run(
                [str(script), *arguments],
                env={} if token is None else {"GITHUB_TOKEN": token},
                capture_output=True,
                text=True,
                timeout=10,
            )
        self.assertFalse(script.exists())
        self.assertIsNone(persist_state._CREDENTIAL.get())
        return result.returncode, result.stdout

    def test_allowed_host_receives_fixed_user_and_token(self):
        user = "x-access-token"
        self.assertEqual(
            self.ask("Username for 'https://github.com': "), (0, f"{user}\n")
        )
        host = "github.com"
        self.assertEqual(
            self.ask(f"Password for 'https://{user}@{host}': "), (0, f"{self.TOKEN}\n")
        )

    def test_every_other_question_is_refused(self):
        host = "github.com"
        for prompt in (
            "Password for 'https://example.test': ",
            f"Password for 'https://{host}.example.test': ",
            f"Password for 'https://{host}@example.test': ",
            f"Password for 'http://{host}': ",
            f"Password for '{host}': ",
            f"Password for https://{host}: ",
            f"Passphrase for 'https://{host}': ",
            f"Enter 'https://{host}' Password: ",
            "Password for 'https://[': ",
            "",
        ):
            with self.subTest(prompt=prompt):
                self.assertEqual(self.ask(prompt), (1, ""))
        self.assertEqual(self.ask(), (1, ""))

    def test_missing_token_is_refused(self):
        prompt = "Password for 'https://github.com': "
        for token in (None, ""):
            with self.subTest(token=token):
                self.assertEqual(self.ask(prompt, token=token), (1, ""))

    def test_environment_gives_the_token_only_to_network_commands(self):
        existing = {
            "GITHUB_TOKEN": self.TOKEN,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "user.name",
            "GIT_CONFIG_VALUE_0": "Offline",
        }
        with patch.dict(os.environ, existing, clear=True):
            self.assertNotIn("GITHUB_TOKEN", persist_state._git_environment("fetch"))
            with persist_state._network_credential("github.com", "https"):
                for command in ("rev-parse", "worktree", "ls-tree", "add", "commit"):
                    environment = persist_state._git_environment(command)
                    self.assertNotIn(self.TOKEN, environment.values())
                    self.assertNotIn("GIT_ASKPASS", environment)
                for command in ("fetch", "push"):
                    environment = persist_state._git_environment(command)
                    self.assertEqual(environment["GITHUB_TOKEN"], self.TOKEN)
                    self.assertEqual(environment["GIT_CONFIG_COUNT"], "2")
                    self.assertEqual(
                        environment["GIT_CONFIG_KEY_1"], "credential.helper"
                    )
                    self.assertEqual(environment["GIT_CONFIG_VALUE_1"], "")
                    self.assertEqual(environment["GIT_CONFIG_KEY_0"], "user.name")

    def test_blank_token_keeps_the_default_authentication(self):
        with (
            patch.dict(os.environ, {"GITHUB_TOKEN": " "}),
            persist_state._network_credential("github.com", "https"),
        ):
            self.assertIsNone(persist_state._CREDENTIAL.get())
            self.assertNotIn("GIT_CONFIG_COUNT", persist_state._git_environment("push"))


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.root / persist_state.STATE_PATH
        self.state.parent.mkdir()
        self.state.write_text('{"sent_guids": ["a"], "last_checked": null}')
        self.recovery = self.root / persist_state.RECOVERY_PATH
        self.err = self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def test_recovery_exists_before_the_first_git_command(self):
        seen = []

        def git(_root, *args):
            seen.append((args[0], self.recovery.is_file()))
            raise persist_state.PersistenceError("git_operation_failed")

        with patch.object(persist_state, "git", side_effect=git):
            with self.assertRaises(persist_state.PersistenceError):
                persist_state.persist(self.root)
        self.assertEqual(seen, [("fetch", True)] * persist_state.MAX_ATTEMPTS)

    def test_recovery_failure_does_not_stop_the_push(self):
        outside = self.root / "outside"
        outside.mkdir()
        self.recovery.parent.symlink_to(outside, target_is_directory=True)
        with patch.object(persist_state, "_publish", return_value="persisted"):
            self.assertEqual(persist_state.persist(self.root), "persisted")
        self.assertEqual(self.err.getvalue(), "エラー: recovery_write_failed\n")
        self.assertEqual(list(outside.iterdir()), [])

    def test_symlinked_state_is_never_published(self):
        target = self.root / "elsewhere.json"
        for content in (self.state.read_text(), None):
            with self.subTest(dangling=content is None):
                self.state.unlink()
                target.unlink(missing_ok=True)
                if content is not None:
                    target.write_text(content)
                self.state.symlink_to(target)
                with patch.object(persist_state, "git") as git:
                    with self.assertRaises(persist_state.PersistenceError) as raised:
                        persist_state.persist(self.root)
                self.assertEqual(str(raised.exception), "state_path_unsafe")
                git.assert_not_called()
                self.assertFalse(self.recovery.exists())


if __name__ == "__main__":
    unittest.main()
