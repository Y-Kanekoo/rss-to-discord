"""Exercise the real __main__ exit code with mocked HTTP in a child process."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
# 形式は正しく、秘匿の検査で探す文字列をトークンに持つ合成 URL。
SECRET_WEBHOOK = "https://discord.com/api/webhooks/100000000000000000/secret-token"
# scripts/ を sys.path に加えて実モジュールを読み込む。runpy.run_path は別の名前空間で
# 実行され、境界関数の差し替えが効かないため使わない。
WRAPPER = r"""
import json, os, socket, sys
from unittest.mock import patch

sys.path.insert(0, os.environ['TEST_SCRIPTS'])
import feedparser, requests
import check_rss
import _net_safety

def blocked(*args, **kwargs):
    raise AssertionError('Network forbidden')
socket.socket.connect = blocked
socket.socket.connect_ex = blocked
socket.getaddrinfo = blocked
responses = json.loads(os.environ['TEST_RESPONSES'])
posts = []
entries = [feedparser.FeedParserDict(id=str(i), title='Article', link='https://example.invalid/' + str(i)) for i in [1, 2, 2]]
def fetch(url):
    return _net_safety.FetchResult(b'offline', url, '')
def post(url, payload):
    assert payload['allowed_mentions'] == {'parse': []}
    posts.append(payload['embeds'][0]['url'])
    value = responses.pop(0)
    if value == 'timeout':
        raise requests.Timeout('https://example.invalid/secret-token')
    response = requests.Response()
    response.status_code = value
    response.url = 'https://example.invalid/secret-token'
    response._content = b'{"retry_after": 0}'
    return response
parsed = feedparser.FeedParserDict(bozo=False, version='rss20', entries=entries)
try:
    with (
        patch.object(_net_safety, 'safe_fetch_bytes', side_effect=AssertionError('Network forbidden')),
        patch.object(check_rss, '_fetch_feed_bytes', side_effect=fetch),
        patch.object(check_rss, '_post_webhook', side_effect=post),
        patch.object(feedparser, 'parse', return_value=parsed),
        patch('time.sleep'),
    ):
        sys.exit(check_rss.cli(json.loads(os.environ.get('TEST_ARGS', '[]'))))
finally:
    print(json.dumps({'posts': posts}), file=sys.stderr)
"""


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "scripts").mkdir()
        (self.root / "data").mkdir()
        for name in ("check_rss.py", "_net_safety.py"):
            shutil.copy(ROOT / "scripts" / name, self.root / "scripts" / name)
        self.state = self.root / "data/sent_articles.json"
        self.state.write_text(
            json.dumps({"sent_guids": [], "last_checked": "2026-10-01"})
        )

    def run_cli(self, responses, args=(), webhook=True):
        env = {
            "PATH": os.environ.get("PATH", ""),
            "TEST_SCRIPTS": str(self.root / "scripts"),
            "TEST_RESPONSES": json.dumps(responses),
            "TEST_ARGS": json.dumps(args),
        }
        if webhook:
            env["DISCORD_WEBHOOK_URL"] = SECRET_WEBHOOK
        result = subprocess.run(
            [sys.executable, "-c", WRAPPER],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotIn("secret-token", result.stdout + result.stderr)
        return (
            result,
            json.loads(result.stdout),
            json.loads(result.stderr.splitlines()[-1])["posts"],
        )

    def test_partial_failure_real_exit_and_rerun_idempotency(self):
        result, summary, posts = self.run_cli([204, 500])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(len(posts), 2)
        self.assertEqual(json.loads(self.state.read_text())["sent_guids"], ["1"])
        result, summary, posts = self.run_cli([204])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(posts, ["https://example.invalid/2"])
        self.assertEqual(json.loads(self.state.read_text())["sent_guids"], ["1", "2"])

    def test_429_success_then_unknown_response(self):
        result, summary, posts = self.run_cli([429, 204, "timeout"])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(summary["delivery_unknown"], 1)
        self.assertEqual(len(posts), 3)
        self.assertEqual(json.loads(self.state.read_text())["sent_guids"], ["1"])

    def test_429_retry_failure_is_nonzero(self):
        result, summary, posts = self.run_cli([429, 429, 204])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(len(posts), 3)
        self.assertEqual(json.loads(self.state.read_text())["sent_guids"], ["2"])

    def test_corruption_preserves_original_bytes(self):
        self.state.write_text("{broken")
        result, summary, posts = self.run_cli([])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(summary["errors"], ["state_unreadable_or_invalid"])
        self.assertEqual(posts, [])
        self.assertEqual(self.state.read_text(), "{broken")

    def test_missing_webhook_and_explicit_dry_run_are_distinct(self):
        original = self.state.read_bytes()
        result, summary, posts = self.run_cli([], webhook=False)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(summary["errors"], ["missing_webhook"])
        result, summary, posts = self.run_cli([], ["--dry-run"], webhook=False)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(summary["status"], "dry_run")
        self.assertEqual(summary["selected"], 2)
        self.assertEqual(posts, [])
        self.assertEqual(self.state.read_bytes(), original)

    def test_script_entrypoint_returns_the_failure_exit_code(self):
        # 取得前に終わる条件だけを使い、差し替えなしで実際のスクリプトを起動する。
        result = subprocess.run(
            [sys.executable, str(self.root / "scripts/check_rss.py")],
            env={"PATH": os.environ.get("PATH", "")},
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)["errors"], ["missing_webhook"])
