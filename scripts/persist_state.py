"""Persist checkpointed sends with bounded, non-force pushes of state only.

The original checkout is never reset. Worktrees start at the latest remote main,
so concurrent code changes survive. An unrecoverable failure leaves a validated
recovery snapshot for the existing workflow's artifact step.
"""

from collections.abc import Iterator
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from typing import Any

from check_rss import (
    load_state,
    reject_symlinks,
    safe_diagnostic,
    save_state,
    validate_state,
    warn_oversized_state,
)

STATE_PATH = "data/sent_articles.json"
RECOVERY_PATH = "recovery/sent_articles.json"
MAX_ATTEMPTS = 3


class PersistenceError(RuntimeError):
    pass


@dataclass(frozen=True)
class _Credential:
    askpass: str
    token: str = field(repr=False)


# persist() の実行中だけ設定する。git() の引数を変えずに認証方法を渡すために使う。
_CREDENTIAL: ContextVar[_Credential | None] = ContextVar("credential", default=None)

# 認証情報は引数にもファイルにも書かない。トークンは git から継承した環境変数だけで
# 受け取り、許可した方式・ホスト以外からの問い合わせには何も答えない。
_ASKPASS_SOURCE = """#!{python} -I
import os
import re
import sys
from urllib.parse import urlsplit

ALLOWED_SCHEME = {scheme!r}
ALLOWED_HOST = {host!r}


def answer(prompt):
    quoted = re.search(r"'([^']+)'", prompt)
    if quoted is None:
        return None
    try:
        target = urlsplit(quoted.group(1))
        host = target.hostname
    except ValueError:
        return None
    if target.scheme != ALLOWED_SCHEME:
        return None
    if host != ALLOWED_HOST:
        return None
    if prompt.startswith("Username"):
        return "x-access-token"
    if prompt.startswith("Password"):
        return os.environ.get("GITHUB_TOKEN")
    return None


reply = answer(sys.argv[1] if len(sys.argv) == 2 else "")
if not reply:
    sys.exit(1)
print(reply)
"""


@contextlib.contextmanager
def _network_credential(host: str, scheme: str) -> Iterator[None]:
    """GITHUB_TOKEN があるときだけ、fetch/push 用の一時 askpass を用意する。"""
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        # 未設定なら checkout が残した認証など、git の既定の方法に任せる。
        yield
        return
    with tempfile.TemporaryDirectory(prefix="rss-askpass-") as temp:
        script = Path(temp) / "askpass"
        source = _ASKPASS_SOURCE.format(python=sys.executable, scheme=scheme, host=host)
        descriptor = os.open(script, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
        with open(descriptor, "w", encoding="utf-8") as stream:
            stream.write(source)
        reset = _CREDENTIAL.set(_Credential(str(script), token))
        try:
            yield
        finally:
            _CREDENTIAL.reset(reset)


def _git_environment(command: str) -> dict[str, str]:
    """トークンを fetch/push だけに渡し、それ以外の git からは取り除く。"""
    environment = {
        name: value for name, value in os.environ.items() if name != "GITHUB_TOKEN"
    }
    environment["GIT_TERMINAL_PROMPT"] = "0"
    credential = _CREDENTIAL.get()
    if credential is not None and command in ("fetch", "push"):
        environment["GIT_ASKPASS"] = credential.askpass
        environment["GITHUB_TOKEN"] = credential.token
        # 認証ヘルパーがトークンをディスクへ保存しないよう、一覧を空にする。
        index = int(environment.get("GIT_CONFIG_COUNT") or 0)
        environment["GIT_CONFIG_COUNT"] = str(index + 1)
        environment[f"GIT_CONFIG_KEY_{index}"] = "credential.helper"
        environment[f"GIT_CONFIG_VALUE_{index}"] = ""
    return environment


def git(root: Path, *args: str) -> str:
    # Capture output because remote URLs and authentication failures can contain
    # credentials. Only fixed error codes are printed by main().
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
            env=_git_environment(args[0] if args else ""),
        )
    except (subprocess.SubprocessError, OSError) as error:
        raise PersistenceError("git_operation_failed") from error
    return result.stdout.strip()


def merge_states(remote: dict[str, Any], local: dict[str, Any]) -> dict[str, Any]:
    validate_state(remote)
    validate_state(local)

    def merge_snapshot(
        first: dict[str, Any], second: dict[str, Any], *, root: bool = False
    ) -> dict[str, Any]:
        merged = dict(first)
        special = (
            ("sent_guids", "last_checked", "version", "feeds")
            if root
            else ("sent_guids", "last_checked")
        )
        for key, value in second.items():
            if key in special:
                continue
            if key in first and first[key] != value:
                raise PersistenceError("state_metadata_conflict")
            merged[key] = value
        merged["sent_guids"] = sorted(
            set(first["sent_guids"]) | set(second["sent_guids"])
        )
        checked = [
            s["last_checked"] for s in (first, second) if s["last_checked"] is not None
        ]
        try:

            def timestamp(value: str) -> datetime:
                parsed = datetime.fromisoformat(value)
                return (
                    parsed.replace(tzinfo=timezone.utc)
                    if parsed.tzinfo is None
                    else parsed
                )

            merged["last_checked"] = max(checked, key=timestamp) if checked else None
        except ValueError as error:
            raise PersistenceError("state_timestamp_invalid") from error
        return merged

    merged = merge_snapshot(remote, local, root=True)
    if "version" in remote or "version" in local:
        merged["version"] = 2
        remote_feeds = remote.get("feeds", {})
        local_feeds = local.get("feeds", {})
        merged["feeds"] = dict(remote_feeds)
        for feed_id, feed_state in local_feeds.items():
            if feed_id in remote_feeds:
                merged["feeds"][feed_id] = merge_snapshot(
                    remote_feeds[feed_id], feed_state
                )
            else:
                merged["feeds"][feed_id] = feed_state
    validate_state(merged)
    warn_oversized_state(merged)
    return merged


def _write_recovery(root: Path, local: dict[str, Any]) -> None:
    """検証済みのローカル状態だけを残す。失敗しても push は続けられる。"""
    try:
        save_state(str(root / RECOVERY_PATH), local)
    except (OSError, ValueError):
        print(safe_diagnostic("recovery_write_failed"), file=sys.stderr)


def persist(
    root: Path,
    *,
    _allowed_askpass_host: str = "github.com",
    _allowed_askpass_scheme: str = "https",
) -> str:
    # A missing local file may mean the sender failed before creating anything.
    # It must not create/reset remote history.
    local_path = root / STATE_PATH
    try:
        reject_symlinks(local_path)
    except OSError as error:
        raise PersistenceError("state_path_unsafe") from error
    if not local_path.is_file():
        return "no_local_state"
    local = load_state(str(local_path))
    # 通信中に強制終了されても送信済みの履歴を失わないよう、最初の git より前に残す。
    _write_recovery(root, local)
    with _network_credential(_allowed_askpass_host, _allowed_askpass_scheme):
        return _publish(root, local)


def _publish(root: Path, local: dict[str, Any]) -> str:
    last_error = "state_push_failed"
    for _ in range(MAX_ATTEMPTS):
        worktree = None
        with tempfile.TemporaryDirectory(prefix="rss-state-") as temp:
            try:
                git(root, "fetch", "--no-tags", "origin", "refs/heads/main")
                remote_sha = git(root, "rev-parse", "FETCH_HEAD")
                worktree = Path(temp) / "checkout"
                git(root, "worktree", "add", "--detach", str(worktree), remote_sha)
                remote_path = worktree / STATE_PATH
                if not remote_path.is_file():
                    # Bootstrap only if the sender's original checkout also had
                    # no committed state. A concurrent deletion is not a reset.
                    if git(root, "ls-tree", "HEAD", "--", STATE_PATH):
                        raise PersistenceError("remote_state_missing")
                    remote: dict[str, Any] = {"sent_guids": [], "last_checked": None}
                else:
                    remote = load_state(str(remote_path))
                merged = merge_states(remote, local)
                # A retry can discover that a previous ambiguous push succeeded.
                if merged == remote:
                    return "already_persisted"
                save_state(str(remote_path), merged)
                git(worktree, "add", "--", STATE_PATH)
                git(worktree, "commit", "-m", "[chore] 送信済み記事の状態を更新")
                git(worktree, "push", "origin", "HEAD:refs/heads/main")
                return "persisted"
            except Exception as error:
                # Never print raw exceptions, including arbitrary subprocess text.
                last_error = (
                    str(error)
                    if isinstance(error, PersistenceError)
                    else "state_persistence_failed"
                )
                if last_error not in ("git_operation_failed", "state_push_failed"):
                    break
            finally:
                if worktree is not None:
                    try:
                        git(root, "worktree", "remove", "--force", str(worktree))
                    except PersistenceError:
                        pass
    # Only validated state is retained; no environment, logs or source tree.
    _write_recovery(root, local)
    raise PersistenceError(last_error)


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    try:
        status = persist(root)
    except Exception:
        print(
            json.dumps(
                {
                    "status": "failed",
                    "error": "state_persistence_failed",
                    "recovery_available": (root / RECOVERY_PATH).is_file(),
                }
            )
        )
        return 1
    print(json.dumps({"status": status}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
