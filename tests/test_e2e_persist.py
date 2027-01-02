"""E2E-10: 認証付き HTTP の Git リモートへ、トークンを漏らさず状態を保存する。"""

import base64
import contextlib
import inspect
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from _tls_harness import GitHttpServer, check_rss
import persist_state

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
TOKEN = "offline-synthetic-value"


def call_supported(function, *args, **options):
    """未対応の引数を除いて呼ぶ。修正前のコードの実際の失敗を観測するため。"""
    accepted = inspect.signature(function).parameters
    options = {name: value for name, value in options.items() if name in accepted}
    return function(*args, **options)


class E2E10AuthenticatedGitTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.trace = self.root / "git-trace.log"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "PATH": os.environ.get("PATH", ""),
                    "HOME": str(self.root),
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_ALLOW_PROTOCOL": "http:file",
                    "GIT_TERMINAL_PROMPT": "0",
                },
                clear=True,
            )
        )
        self.remote = self.root / "remote.git"
        self.repo = self.root / "checkout"
        self.git(self.root, "init", "--bare", "--initial-branch=main", self.remote)
        self.git(self.root, "clone", self.remote, self.repo)
        self.git(self.repo, "config", "user.name", "Offline Test")
        self.git(self.repo, "config", "user.email", "test@example.test")
        self.state = self.repo / persist_state.STATE_PATH
        self.recovery = self.repo / persist_state.RECOVERY_PATH
        self.write_state(["remote-only"])
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-m", "initial")
        self.git(self.repo, "push", "origin", "main")
        self.write_state(["local-success"])

    def git(self, root, *args):
        command = ["git", "-C", str(root), *(str(arg) for arg in args)]
        result = subprocess.run(
            command, check=True, capture_output=True, text=True, timeout=30
        )
        return result.stdout.strip()

    def write_state(self, guids):
        self.state.parent.mkdir(exist_ok=True)
        value = {"sent_guids": guids, "last_checked": "2026-10-02T04:00:00+00:00"}
        self.state.write_text(json.dumps(value))

    def serve(self, **options):
        server = self.enterContext(
            GitHttpServer(self.root, "x-access-token", TOKEN, **options)
        )
        url = f"http://127.0.0.1:{server.port}/{self.remote.name}"
        self.git(self.repo, "remote", "set-url", "origin", url)
        return server

    def remote_guids(self):
        shown = self.git(self.remote, "show", f"main:{persist_state.STATE_PATH}")
        return json.loads(shown)["sent_guids"]

    def persist(self, **options):
        """GIT_TRACE と実プロセスの引数を記録しながら persist を実行する。"""
        commands = []
        real_run = subprocess.run

        def recording_run(command, **kwargs):
            if command[1] != "-C":
                # ローカルの git-http-backend は persist の処理ではない。
                return real_run(command, **kwargs)
            token_given = "GITHUB_TOKEN" in kwargs.get("env", {})
            commands.append(([str(part) for part in command], token_given))
            return real_run(command, **kwargs)

        environment = {"GITHUB_TOKEN": TOKEN, "GIT_TRACE": str(self.trace)}
        output = io.StringIO()
        with (
            patch.dict(os.environ, environment),
            patch.object(persist_state.subprocess, "run", recording_run),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
        ):
            try:
                outcome = call_supported(persist_state.persist, self.repo, **options)
            except persist_state.PersistenceError as error:
                outcome = f"PersistenceError: {error}"
        self.assertNotIn(TOKEN, output.getvalue())
        return outcome, commands

    def test_token_reaches_only_the_allowed_host_and_never_argv(self):
        server = self.serve()
        outcome, commands = self.persist(
            _allowed_askpass_host="127.0.0.1", _allowed_askpass_scheme="http"
        )
        self.assertEqual(outcome, "persisted")
        self.assertEqual(self.remote_guids(), ["local-success", "remote-only"])
        # git が askpass へ渡した引数を含む、全プロセスの引数を確認する。
        trace = self.trace.read_text()
        prompts = [line for line in trace.splitlines() if "askpass" in line]
        self.assertGreaterEqual(len(prompts), 2)
        self.assertNotIn(TOKEN, trace)
        for command, token_given in commands:
            self.assertNotIn(TOKEN, " ".join(command))
            self.assertEqual(token_given, command[3] in ("fetch", "push"), command[3])
        expected = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
        self.assertTrue(server.credentials)
        self.assertEqual(set(server.credentials), {f"Basic {expected}"})
        # 一時的な askpass も認証情報も、作業ツリーと設定に残らない。
        self.assertNotIn(TOKEN, (self.repo / ".git" / "config").read_text())

    def test_other_host_never_receives_the_token(self):
        server = self.serve()
        # 方式は一致させ、ホストの不一致だけで拒否されることを確かめる。
        outcome, _ = self.persist(_allowed_askpass_scheme="http")
        self.assertEqual(outcome, "PersistenceError: git_operation_failed")
        self.assertEqual(server.credentials, [], "別ホストへ認証情報を送りました")
        self.assertTrue("askpass" in self.trace.read_text(), "askpass が未使用です")
        self.assertEqual(self.remote_guids(), ["remote-only"])

    def test_killed_during_fetch_leaves_local_state_for_recovery(self):
        server = self.serve(stall=True)
        code = (
            "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]);"
            "import persist_state; persist_state.persist(Path(sys.argv[2]))"
        )
        child = subprocess.Popen(
            [sys.executable, "-B", "-c", code, str(SCRIPTS), str(self.repo)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            self.assertTrue(server.stalled.wait(30), "fetch が始まりません")
            self.assertIsNone(child.poll())
        finally:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=10)
        self.assertTrue(self.recovery.is_file(), "回復用の状態がありません")
        # fetch は完了していないため、マージ後ではなくローカルの状態と一致する。
        self.assertEqual(
            check_rss.load_state(str(self.recovery)),
            check_rss.load_state(str(self.state)),
        )
        self.assertEqual(
            json.loads(self.recovery.read_text())["sent_guids"], ["local-success"]
        )


if __name__ == "__main__":
    unittest.main()
