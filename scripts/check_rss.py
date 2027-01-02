"""複数RSSフィードの新着記事をDiscord Webhookに送信するスクリプト"""

import argparse
from collections.abc import Callable, Iterable
import errno
import io
import json
import math
import os
import re
import secrets
import stat
import sys
import time
from pathlib import Path
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import IO, Any, TypedDict

import feedparser  # type: ignore[import-untyped]
import requests
import yaml

import _net_safety
from _net_safety import (
    FeedHTTP5xxError,
    FeedTimeoutError,
    FeedTransientConnectionError,
    FetchResult,
    InvalidURLError,
    NetSafetyError,
    ResponseTooLargeError,
)

# 定数
RSS_URL = "https://yoshikiito.github.io/test-qa-rss-feed/feeds/rss.xml"
FEEDS_CONFIG_PATH = os.path.join(os.path.dirname(__file__), "..", "config", "feeds.yml")
STATE_FILE = os.path.join(os.path.dirname(__file__), "..", "data", "sent_articles.json")
MAX_ARTICLES_FIRST_RUN = 5
RATE_LIMIT_INTERVAL = 2.0
EMBED_COLOR = 0x5865F2
DESCRIPTION_MAX_LENGTH = 300
TITLE_MAX_LENGTH = 256
FOOTER_MAX_LENGTH = 2048
URL_MAX_LENGTH = 2000
FETCH_RETRY_WAIT = 1.0
# 全体の実行予算。待機を始める前は、次の通信1回分の余裕も残っていることを求める。
MAX_RUN_SECONDS = 420.0
RETRY_RESERVE_SECONDS = 25.0
# 読込上限は送信前の上限より大きくし、マージで微増した状態を次回も読めるようにする。
MAX_STATE_BYTES = 5 * 1024 * 1024
MAX_STATE_LOAD_BYTES = 6 * 1024 * 1024
MAX_CONFIG_BYTES = 1024 * 1024
MAX_FEEDS = 100
MAX_GUIDS_PER_FEED = 20_000
SOFT_WARN_GUIDS_PER_FEED = 10_000
MAX_GUID_LENGTH = 2048
CATEGORY_COLORS = {
    "ja_blog": 0x7ED321,
    "release": 0x2EA44F,
    "arxiv": 0xB31B1B,
    "youtube": 0xFF0000,
    "event": 0xF5A623,
}
ARXIV_KEYWORDS = (
    "test",
    "testing",
    "fuzzing",
    "mutation",
    "coverage",
    "regression",
    "assertion",
    "flaky",
    "oracle",
    "test generation",
    "test automation",
    "test case",
)


# ログに出してよい失敗理由の全一覧。これ以外は unexpected に置き換える。
DIAGNOSTIC_REASONS = frozenset(
    {
        "http_4xx",
        "http_5xx",
        "timeout",
        "dns",
        "connect",
        "tls",
        "blocked_address",
        "invalid_url",
        "redirect_limit",
        "too_large",
        "unsupported_encoding",
        "decode",
        "parse",
        "guid_invalid",
        "entry_invalid",
        "invalid_webhook",
        "capacity_limit",
        "run_budget_exceeded",
        "delivery_unknown",
        "delivery_failed",
        "unexpected",
    }
)


class RunResult(TypedDict):
    status: str
    dry_run: bool
    selected: int
    sent: int
    failed: int
    delivery_unknown: int
    unpersisted_sent: int
    errors: list[str]


class FeedResult(TypedDict):
    selected: int
    sent: int
    status: str


class StateError(ValueError):
    """A state snapshot cannot safely be used; never reset it automatically."""


class FeedParseError(RuntimeError):
    """取得した文書をフィードとして解釈できない。"""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class RunBudgetExceededError(RuntimeError):
    """全体の実行予算が足りず、これ以上の待機や再試行を始められない。"""


class RunBudget:
    """実行全体の壁時計予算。"""

    def __init__(self, seconds: float, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._deadline = clock() + seconds

    def is_exhausted(self) -> bool:
        return self._clock() >= self._deadline

    def require_wait(self, wait: float) -> None:
        """wait 秒の待機と次の通信が予算に収まらなければ、待機せずに中止する。"""
        if self._clock() + wait + RETRY_RESERVE_SECONDS >= self._deadline:
            raise RunBudgetExceededError("run_budget_exceeded")


def safe_diagnostic(
    code: str,
    *,
    feed_id: str | None = None,
    reason: str | None = None,
    status_code: int | None = None,
) -> str:
    """固定コード・フィードID・固定理由・HTTP エラー番号だけで診断行を作る。"""
    line = f"エラー: {code}"
    if feed_id is not None:
        line += f" feed={feed_id}"
    if reason is not None:
        line += f" reason={reason if reason in DIAGNOSTIC_REASONS else 'unexpected'}"
    if status_code is not None and 400 <= status_code < 600:
        line += f" status={status_code}"
    return line


def reject_symlinks(path: str | Path) -> None:
    """対象と直接の親ディレクトリだけを調べ、シンボリックリンクなら拒否する。"""
    target = Path(path)
    for candidate in (target.parent, target):
        if candidate.is_symlink():
            raise OSError(errno.ELOOP, "symlink_rejected")


def _open_regular(path: str, flags: int, mode: str) -> tuple[IO[str], int]:
    """リンクを追わずに通常ファイルだけを開き、(ファイル, サイズ) を返す。"""
    if Path(path).parent.is_symlink():
        raise OSError(errno.ELOOP, "symlink_rejected")
    # O_NONBLOCK は FIFO で停止せずに種類を確認するためで、通常ファイルには影響しない。
    descriptor = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode):
            raise OSError(errno.EINVAL, "not_regular_file")
        return open(descriptor, mode, encoding="utf-8"), status.st_size
    except BaseException:
        os.close(descriptor)
        raise


def _open_for_read(path: str, limit: int) -> IO[str]:
    source, size = _open_regular(path, os.O_RDONLY, "r")
    if size > limit:
        source.close()
        raise OSError(errno.EFBIG, "file_too_large")
    return source


def validate_state(state: object) -> dict[str, Any]:
    if not isinstance(state, dict):
        raise StateError("state_invalid")
    guids = state.get("sent_guids")
    if not isinstance(guids, list) or any(
        not isinstance(g, str) or not g for g in guids
    ):
        raise StateError("state_invalid")
    if "last_checked" not in state or not (
        state["last_checked"] is None
        or isinstance(state["last_checked"], str)
        and bool(state["last_checked"])
    ):
        raise StateError("state_invalid")
    if state["last_checked"] is not None:
        try:
            datetime.fromisoformat(state["last_checked"])
        except ValueError as error:
            raise StateError("state_invalid") from error
    if "version" in state or "feeds" in state:
        if (
            type(state.get("version")) is not int
            or state["version"] != 2
            or not isinstance(state.get("feeds"), dict)
        ):
            raise StateError("state_invalid")
        for feed_id, feed_state in state["feeds"].items():
            if (
                not isinstance(feed_id, str)
                or not re.fullmatch(r"[a-z0-9-]+", feed_id)
                or feed_id == "ja-blog"
                or not isinstance(feed_state, dict)
                or "version" in feed_state
                or "feeds" in feed_state
            ):
                raise StateError("state_invalid")
            validate_state(feed_state)
    return state


def load_feeds_config(path: str) -> list[dict[str, Any]]:
    """有効フィードを読み込み、不正な設定は送信前に拒否する。"""
    try:
        with _open_for_read(path, MAX_CONFIG_BYTES) as source:
            config = yaml.safe_load(source)
        if not isinstance(config, dict) or not isinstance(config.get("feeds"), list):
            raise ValueError("invalid_config")
        defaults = config.get("defaults", {})
        if not isinstance(defaults, dict):
            raise ValueError("invalid_config")
        feeds = []
        ids = set()
        for item in config["feeds"]:
            if not isinstance(item, dict):
                raise ValueError("invalid_config")
            feed = {**defaults, **item}
            feed_id = feed.get("id")
            if (
                not isinstance(feed_id, str)
                or not re.fullmatch(r"[a-z0-9-]+", feed_id)
                or feed_id in ids
                or not isinstance(feed.get("url"), str)
                or not feed["url"].startswith("https://")
                or not isinstance(feed.get("webhook_env"), str)
                or not re.fullmatch(r"DISCORD_WEBHOOK_[A-Z_]+", feed["webhook_env"])
                or not isinstance(feed.get("category"), str)
                or feed["category"] not in CATEGORY_COLORS
                or not isinstance(feed.get("enabled", True), bool)
            ):
                raise ValueError("invalid_config")
            ids.add(feed_id)
            for key in ("max_articles_first_run", "rate_limit_interval"):
                value = feed.get(key)
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                    or value < 0
                    or key == "max_articles_first_run"
                    and (not isinstance(value, int) or value < 1)
                ):
                    raise ValueError("invalid_config")
            if feed.get("enabled", True):
                feeds.append(feed)
        if not feeds or not any(feed["id"] == "ja-blog" for feed in feeds):
            raise ValueError("invalid_config")
        return feeds
    except FileNotFoundError:
        # 単一フィード構成で配布されたスクリプトも引き続き実行できる。
        return [
            {
                "id": "ja-blog",
                "name": "テスト・QAブログ",
                "url": RSS_URL,
                "category": "ja_blog",
                "webhook_env": "DISCORD_WEBHOOK_BLOG",
                "max_articles_first_run": MAX_ARTICLES_FIRST_RUN,
                "rate_limit_interval": RATE_LIMIT_INTERVAL,
            }
        ]
    except (OSError, UnicodeError, yaml.YAMLError, ValueError) as error:
        raise ValueError("feeds_config_invalid") from error


def get_feed_state(state: dict[str, Any], feed_id: str) -> dict[str, Any]:
    """旧状態は ja-blog の履歴としてそのまま使う。"""
    if feed_id == "ja-blog":
        return state
    return state.setdefault("feeds", {}).setdefault(
        feed_id, {"sent_guids": [], "last_checked": None}
    )


def read_feed_state(state: dict[str, Any], feed_id: str) -> dict[str, Any]:
    """状態を変えずに履歴を読む。未登録のフィードは初回として扱う。"""
    if feed_id == "ja-blog":
        return state
    empty: dict[str, Any] = {"sent_guids": [], "last_checked": None}
    return state.get("feeds", {}).get(feed_id, empty)


def get_entry_guid(entry: feedparser.FeedParserDict) -> str | None:
    return entry.get("id") or entry.get("link") or entry.get("guid")


def is_valid_guid(guid: object) -> bool:
    """送信後に確実に保存・照合できる GUID だけを認める。"""
    return (
        isinstance(guid, str)
        and 0 < len(guid) <= MAX_GUID_LENGTH
        and re.search(r"[\x00-\x1f\x7f\u2028\u2029\ud800-\udfff]", guid) is None
    )


def is_arxiv_match(entry: feedparser.FeedParserDict) -> bool:
    title = entry.get("title") or ""
    summary = entry.get("summary") or ""
    description = entry.get("description") or ""
    body = summary if summary == description else summary + " " + description
    if not isinstance(title, str) or not isinstance(body, str):
        return False
    score = 0
    for keyword in ARXIV_KEYWORDS:
        pattern = r"\b" + re.escape(keyword) + r"\b"
        score += 2 * len(re.findall(pattern, title, re.IGNORECASE))
        score += len(re.findall(pattern, body, re.IGNORECASE))
    return score >= 2


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise StateError("state_invalid")
        result[key] = value
    return result


def warn_oversized_state(state: dict[str, Any]) -> None:
    """上限を超えた既存履歴は拒否も削除もせず、件数だけを警告する。"""
    for feed_id, feed_state in {"ja-blog": state, **state.get("feeds", {})}.items():
        count = len(feed_state["sent_guids"])
        if count > MAX_GUIDS_PER_FEED:
            _warn_state_capacity(feed_id, count)


def _warn_state_capacity(feed_id: str, count: int) -> None:
    print(f"WARNING: state_capacity_high feed={feed_id} count={count}", file=sys.stderr)


def load_state(path: str) -> dict[str, Any]:
    """Missing is a first run; unreadable, malformed or invalid state is fatal."""
    try:
        with _open_for_read(path, MAX_STATE_LOAD_BYTES) as f:
            state = validate_state(json.load(f, object_pairs_hook=_unique_keys))
    except FileNotFoundError:
        return {"sent_guids": [], "last_checked": None}
    except (OSError, ValueError, UnicodeError) as error:
        raise StateError("state_unreadable_or_invalid") from error
    warn_oversized_state(state)
    return state


def save_state(path: str, state: dict[str, Any]) -> None:
    """Replace atomically in the same directory; a failure keeps the old file."""
    validate_state(state)
    target = Path(path)
    reject_symlinks(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.parent / f".sent-state-{secrets.token_hex(8)}"
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
    )
    try:
        try:
            # closefd=False で閉じ、バッファを書き切ってから同じ記述子を同期する。
            with open(descriptor, "w", encoding="utf-8", closefd=False) as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    _sync_directory(target.parent)


def _sync_directory(path: Path) -> None:
    """置き換えたファイル名を、電源断の後も残るようにディスクへ反映する。"""
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def project_state(
    state: dict[str, Any], feed_id: str, guids: Iterable[str]
) -> dict[str, Any]:
    """全件の送信に成功した場合の状態を、元の状態を変えずに組み立てる。"""
    snapshot = {
        "sent_guids": sorted(guids),
        "last_checked": datetime.now(timezone.utc).isoformat(),
    }
    feeds = dict(state.get("feeds", {}))
    if feed_id == "ja-blog":
        return {**state, **snapshot, "version": 2, "feeds": feeds}
    feeds[feed_id] = {**feeds.get(feed_id, {}), **snapshot}
    return {**state, "version": 2, "feeds": feeds}


def exceeds_state_capacity(projected: dict[str, Any], guid_count: int) -> bool:
    """送信後に保存できなくなる状態を、送信前に検出する。"""
    if len(projected["feeds"]) > MAX_FEEDS or guid_count > MAX_GUIDS_PER_FEED:
        return True
    serialized = json.dumps(projected, ensure_ascii=False, indent=2) + "\n"
    return len(serialized.encode("utf-8", "surrogatepass")) > MAX_STATE_BYTES


def _fetch_feed_bytes(url: str) -> FetchResult:
    return _net_safety.safe_fetch_bytes(url)


def fetch_feed(
    url: str | bytes, *, budget: RunBudget | None = None
) -> feedparser.FeedParserDict:
    """Fetch RSS; HTTP errors and unparseable feeds must not look like no news."""
    if isinstance(url, bytes):
        if len(url) > _net_safety.MAX_FEED_BYTES:
            raise ResponseTooLargeError()
        return _require_feed(feedparser.parse(io.BytesIO(url)))
    try:
        fetched = _fetch_feed_bytes(url)
    except (FeedHTTP5xxError, FeedTimeoutError, FeedTransientConnectionError):
        # 一時的な失敗だけを1回再試行する。取得は冪等なので重複送信は起きない。
        if budget is not None:
            budget.require_wait(FETCH_RETRY_WAIT)
        time.sleep(FETCH_RETRY_WAIT)
        fetched = _fetch_feed_bytes(url)
    # サーバの Content-Location ではなく、検証済みの最終 URL を相対 URL の基準にする。
    headers = {"content-location": fetched.final_url}
    if fetched.content_type:
        headers["content-type"] = fetched.content_type
    return _require_feed(
        feedparser.parse(io.BytesIO(fetched.body), response_headers=headers)
    )


def _require_feed(feed: feedparser.FeedParserDict) -> feedparser.FeedParserDict:
    if (
        feed.get("status", 200) >= 400
        or not feed.get("version")
        or (feed.bozo and not feed.entries)
    ):
        raise FeedParseError("feed_unavailable_or_invalid", reason="parse")
    return feed


# 表示順を偽装できる双方向制御文字。
_BIDI_CONTROL = re.compile("[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def _require_text(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("entry_invalid")
    return value


def sanitize_line(value: object) -> str:
    """見出しと出典用に、制御文字を空白へ変えて1行に整える。"""
    text = _BIDI_CONTROL.sub("", _require_text(value))
    return re.sub(r" {2,}", " ", re.sub(r"[\x00-\x1f\x7f]", " ", text)).strip()


def sanitize_description(value: object) -> str:
    """改行を残し、他の制御文字と Markdown リンクによる表示の偽装を無効にする。"""
    text = _BIDI_CONTROL.sub("", _require_text(value))
    text = re.sub(r"\r\n?", "\n", text)
    text = re.sub(r"[\x00-\x09\x0b-\x1f\x7f]", " ", text).replace("](", "]\\(")
    if len(text) > DESCRIPTION_MAX_LENGTH:
        text = text[: DESCRIPTION_MAX_LENGTH - 3] + "..."
    return text


def _is_safe_thumbnail(url: object) -> bool:
    if not isinstance(url, str) or len(url) > URL_MAX_LENGTH:
        return False
    try:
        _net_safety.validate_https_url(url)
    except NetSafetyError:
        return False
    return True


def build_embed(
    entry: feedparser.FeedParserDict, feed_config: dict[str, Any] | None = None
) -> dict[str, Any]:
    """RSS記事からDiscord Embedオブジェクトを構築

    表示に使う文字列を無害化し、見出しやリンクが不正な記事は例外にする。各項目の上限の
    合計は Discord の上限 6000 字に収まる。
    """
    link = _require_text(entry.link)
    if len(link) > URL_MAX_LENGTH:
        raise ValueError("entry_invalid")
    _net_safety.validate_link_url(link)
    # タイトルから出典元を分離
    category = feed_config.get("category", "ja_blog") if feed_config else "ja_blog"
    title = sanitize_line(entry.title)
    title_parts = title.rsplit(" | ", 1) if category == "ja_blog" else [title]
    article_title = title_parts[0]
    source = title_parts[1] if len(title_parts) > 1 else ""
    if not article_title:
        raise ValueError("entry_invalid")
    if feed_config:
        source = source or feed_config.get("name", "")
        if category == "release":
            article_title = f"{feed_config.get('name', '')}: {article_title}"

    # pubDateのパース
    timestamp = None
    pub_date = entry.get("published") or entry.get("updated") or ""
    if pub_date:
        try:
            dt = parsedate_to_datetime(pub_date)
            timestamp = dt.isoformat()
        except Exception:
            try:
                timestamp = datetime.fromisoformat(
                    pub_date.replace("Z", "+00:00")
                ).isoformat()
            except (ValueError, TypeError, AttributeError):
                pass

    embed: dict[str, Any] = {
        "title": sanitize_line(article_title)[:TITLE_MAX_LENGTH],
        "url": link,
        "description": sanitize_description(entry.get("description", "")),
        "color": CATEGORY_COLORS.get(category, EMBED_COLOR)
        if feed_config
        else EMBED_COLOR,
    }

    source = sanitize_line(source) if source else ""
    if source:
        embed["footer"] = {"text": source[:FOOTER_MAX_LENGTH]}
    if timestamp:
        embed["timestamp"] = timestamp

    # enclosure（サムネイル画像）があれば追加
    thumbnails = entry.get("media_thumbnail") or [] if category == "youtube" else []
    img_url = thumbnails[0].get("url", "") if thumbnails else ""
    if not img_url and hasattr(entry, "enclosures") and entry.enclosures:
        img_url = entry.enclosures[0].get("url", "")
    if img_url and _is_safe_thumbnail(img_url):
        embed["thumbnail"] = {"url": img_url}

    return embed


def _post_webhook(webhook_url: str, payload: dict[str, Any]) -> requests.Response:
    return _net_safety.post_webhook(webhook_url, payload)


def _retry_after_seconds(response: requests.Response) -> float:
    """429 の待機秒数を返す。解釈できない値や範囲外では待機せずに失敗させる。"""
    try:
        document = response.json()
    except ValueError:
        raise ValueError("invalid_retry_after") from None
    retry_after = document.get("retry_after", 5) if isinstance(document, dict) else None
    if (
        isinstance(retry_after, bool)
        or not isinstance(retry_after, (int, float))
        or not math.isfinite(retry_after)
        or not 0 <= retry_after <= 60
    ):
        raise ValueError("invalid_retry_after")
    return retry_after


def send_to_discord(
    webhook_url: str, embed: dict[str, Any], *, budget: RunBudget | None = None
) -> None:
    """Retry only an explicit 429, once. Do not retry an ambiguous response."""
    _net_safety.validate_discord_webhook_url(webhook_url)
    # 記事の文字列に含まれる @everyone などを通知として解釈させない。
    payload = {"embeds": [embed], "allowed_mentions": {"parse": []}}
    for attempt in range(2):
        response = _post_webhook(webhook_url, payload)
        if response.status_code == 429 and attempt == 0:
            retry_after = _retry_after_seconds(response)
            if budget is not None:
                budget.require_wait(retry_after)
            time.sleep(retry_after)
            continue
        response.raise_for_status()
        if not 200 <= response.status_code < 300:
            raise requests.HTTPError("unexpected_discord_status")
        return


def _http_status(error: Exception) -> int | None:
    """例外が持つ HTTP ステータスだけを取り出す。"""
    if isinstance(error, NetSafetyError):
        return error.status_code
    if isinstance(error, requests.HTTPError) and error.response is not None:
        return error.response.status_code
    return None


def _write_summary(path: str, feed_results: dict[str, FeedResult]) -> None:
    summary, _ = _open_regular(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, "a")
    with summary:
        summary.write(
            "## RSS フィード処理結果\n\n"
            "| フィード | 選択 | 送信 | 状態 |\n|---|---:|---:|---|\n"
        )
        for feed_id, feed_result in feed_results.items():
            summary.write(
                f"| {feed_id} | {feed_result['selected']} "
                f"| {feed_result['sent']} | {feed_result['status']} |\n"
            )


def main(
    *,
    dry_run: bool = False,
    _run_budget_seconds: float = MAX_RUN_SECONDS,
    _clock: Callable[[], float] = time.monotonic,
) -> int:
    budget = RunBudget(_run_budget_seconds, _clock)
    result: RunResult = {
        "status": "ok",
        "dry_run": dry_run,
        "selected": 0,
        "sent": 0,
        "failed": 0,
        "delivery_unknown": 0,
        "unpersisted_sent": 0,
        "errors": [],
    }
    feed_results: dict[str, FeedResult] = {}
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")

    def fail(
        code: str,
        *,
        feed_id: str | None = None,
        reason: str | None = None,
        status_code: int | None = None,
    ) -> None:
        if code not in result["errors"]:
            result["errors"].append(code)
        if feed_id is not None and feed_id in feed_results:
            feed_results[feed_id]["status"] = code
        # Never print exception text, URLs, response bodies, titles or GUIDs.
        print(
            safe_diagnostic(
                code, feed_id=feed_id, reason=reason, status_code=status_code
            ),
            file=sys.stderr,
        )

    def finish() -> int:
        failed = bool(result["errors"])
        result["status"] = "failed" if failed else ("dry_run" if dry_run else "ok")
        if summary_path:
            try:
                _write_summary(summary_path, feed_results)
            except OSError:
                fail("summary_write_failed")
                result["status"] = "failed"
                failed = True
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 1 if failed else 0

    if summary_path:
        try:
            reject_symlinks(summary_path)
        except OSError:
            # 書込先が差し替えられた環境では、送信も始めない。
            summary_path = None
            fail("summary_write_failed")
            return finish()
    try:
        configured_feeds = load_feeds_config(FEEDS_CONFIG_PATH)
    except ValueError:
        fail("feeds_config_invalid")
        return finish()
    active_feeds = []
    has_blog_webhook = False
    for feed_config in configured_feeds:
        feed_id = feed_config["id"]
        webhook = os.environ.get(feed_config["webhook_env"], "").strip()
        if feed_id == "ja-blog":
            webhook = webhook or os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
            has_blog_webhook = bool(webhook)
        if webhook:
            try:
                _net_safety.validate_discord_webhook_url(webhook)
            except InvalidURLError:
                # 不正な宛先のフィードだけを止め、他のフィードは続ける。
                feed_results[feed_id] = {"selected": 0, "sent": 0, "status": "ok"}
                fail("invalid_webhook", feed_id=feed_id, reason="invalid_webhook")
                continue
        if webhook or (dry_run and feed_id == "ja-blog"):
            active_feeds.append((feed_config, webhook))
        elif feed_id != "ja-blog":
            print(f"WARNING: missing_webhook feed={feed_id}", file=sys.stderr)
    if not dry_run and not has_blog_webhook:
        fail("missing_webhook")
    if not active_feeds:
        return finish()
    try:
        state = load_state(STATE_FILE)
    except StateError:
        fail("state_unreadable_or_invalid")
        return finish()
    for feed_config, webhook_url in active_feeds:
        feed_id = feed_config["id"]
        feed_results[feed_id] = {"selected": 0, "sent": 0, "status": "ok"}
        if budget.is_exhausted():
            fail("run_budget_exceeded", feed_id=feed_id, reason="run_budget_exceeded")
            return finish()
        try:
            feed = fetch_feed(feed_config["url"], budget=budget)
            history = read_feed_state(state, feed_id)
            sent_guids = set(history["sent_guids"])
            is_first_run = history["last_checked"] is None
            # 不明な配送を同じ実行中に再試行しないよう、選択前に重複を除く。
            seen = set(sent_guids)
            new_entries: list[tuple[str, Any]] = []
            for entry in feed.entries:
                if feed_config["category"] == "arxiv" and not is_arxiv_match(entry):
                    continue
                guid = get_entry_guid(entry)
                if guid in seen:
                    continue
                if guid is None or not is_valid_guid(guid):
                    # 送信後に保存できない GUID は、再送の原因になるため送らない。
                    result["failed"] += 1
                    fail("entry_invalid", feed_id=feed_id, reason="guid_invalid")
                    continue
                seen.add(guid)
                new_entries.append((guid, entry))
            new_entries.sort(
                key=lambda item: (
                    item[1].get("published_parsed")
                    or item[1].get("updated_parsed")
                    or ()
                )
            )
        except RunBudgetExceededError:
            fail("run_budget_exceeded", feed_id=feed_id, reason="run_budget_exceeded")
            return finish()
        except Exception as error:
            fail(
                "feed_unavailable_or_invalid",
                feed_id=feed_id,
                reason=getattr(error, "reason", "unexpected"),
                status_code=_http_status(error),
            )
            continue
        max_first = feed_config["max_articles_first_run"]
        skipped_count = 0
        if is_first_run and len(new_entries) > max_first:
            sent_guids.update(guid for guid, _ in new_entries[:-max_first])
            skipped_count = len(new_entries) - max_first
            new_entries = new_entries[-max_first:]
        result["selected"] += len(new_entries)
        feed_results[feed_id]["selected"] = len(new_entries)
        if dry_run:
            continue
        guid_count = len(sent_guids) + len(new_entries)
        projected = project_state(
            state, feed_id, sent_guids.union(guid for guid, _ in new_entries)
        )
        if exceeds_state_capacity(projected, guid_count):
            # 送信後に保存できないと次回も再送するため、1件も送らずに止める。
            fail("state_capacity_exceeded", feed_id=feed_id, reason="capacity_limit")
            continue
        if guid_count >= SOFT_WARN_GUIDS_PER_FEED:
            _warn_state_capacity(feed_id, guid_count)
        migrating = "version" not in state
        state.setdefault("version", 2)
        state.setdefault("feeds", {})
        feed_state = get_feed_state(state, feed_id)
        feed_state["sent_guids"] = sorted(sent_guids)
        if is_first_run:
            feed_state["last_checked"] = datetime.now(timezone.utc).isoformat()
        if new_entries or is_first_run or skipped_count or migrating:
            try:
                # 各フィードの送信前に書込可能性を確認し、初回の除外分を保存する。
                save_state(STATE_FILE, state)
            except Exception:
                fail("state_save_failed", feed_id=feed_id)
                break
        for index, (guid, entry) in enumerate(new_entries):
            if budget.is_exhausted():
                fail(
                    "run_budget_exceeded",
                    feed_id=feed_id,
                    reason="run_budget_exceeded",
                )
                return finish()
            try:
                embed = build_embed(entry, feed_config)
            except Exception:
                result["failed"] += 1
                fail("entry_invalid", feed_id=feed_id, reason="entry_invalid")
                continue
            try:
                send_to_discord(webhook_url, embed, budget=budget)
            except RunBudgetExceededError:
                # 429 で拒否された記事は未送信なので、次回の実行で送る。
                result["failed"] += 1
                fail(
                    "run_budget_exceeded",
                    feed_id=feed_id,
                    reason="run_budget_exceeded",
                )
                return finish()
            except (requests.Timeout, requests.ConnectionError):
                result["failed"] += 1
                result["delivery_unknown"] += 1
                fail("delivery_unknown", feed_id=feed_id, reason="delivery_unknown")
            except Exception as error:
                result["failed"] += 1
                fail(
                    "delivery_failed",
                    feed_id=feed_id,
                    reason="delivery_failed",
                    status_code=_http_status(error),
                )
            else:
                result["sent"] += 1
                feed_results[feed_id]["sent"] += 1
                sent_guids.add(guid)
                feed_state["sent_guids"] = sorted(sent_guids)
                feed_state["last_checked"] = datetime.now(timezone.utc).isoformat()
                try:
                    save_state(STATE_FILE, state)
                except Exception:
                    result["unpersisted_sent"] += 1
                    fail("state_save_failed_after_send", feed_id=feed_id)
                    return finish()
            if index < len(new_entries) - 1:
                time.sleep(feed_config["rate_limit_interval"])
    return finish()


def cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and count only; never send or save state",
    )
    args = parser.parse_args(argv)
    return main(dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(cli())
