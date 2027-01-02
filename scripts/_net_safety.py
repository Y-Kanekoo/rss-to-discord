"""外部取得と Webhook 送信の通信境界。

接続先は「URL 検証 → 1回だけの名前解決 → 全 IP の検証 → 検証済み IP への直接接続」の
順に固定し、応答はサイズと全体期限で打ち切る。例外は固定の reason だけを持ち、URL や
応答本文を含めない。

先頭が ``_`` の引数（_resolver・_addr_rewrite・_peer_check・_cafile）はオフライン
テスト専用で、環境変数や設定からは変更できない。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
import contextlib
from dataclasses import dataclass
import ipaddress
import re
import socket
import ssl
import time
from typing import Any, ClassVar, NamedTuple
from urllib.parse import SplitResult, parse_qsl, urljoin, urlsplit
import zlib

import certifi
import feedparser  # type: ignore[import-untyped]
import idna
import requests
from requests.adapters import HTTPAdapter
import urllib3
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool

MAX_FEED_BYTES = 5 * 1024 * 1024
MAX_WEBHOOK_RESPONSE_BYTES = 64 * 1024
COMPRESSED_WIRE_OVERHEAD = 65_536
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 15.0
TOTAL_FETCH_TIMEOUT = 30.0
WEBHOOK_READ_TIMEOUT = 20.0
WEBHOOK_TOTAL_TIMEOUT = CONNECT_TIMEOUT + WEBHOOK_READ_TIMEOUT
MAX_REDIRECTS = 5

_READ_CHUNK = 65_536
_MIN_SOCKET_TIMEOUT = 0.05
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_GZIP_MAGIC = b"\x1f\x8b"

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[..., list[Any]]
AddressRewrite = Callable[[Any], Any]
PeerCheck = Callable[[str], object]


class NetSafetyError(RuntimeError):
    """通信境界で拒否・失敗した理由を、固定の reason だけで表す。"""

    default_reason: ClassVar[str] = "unexpected"

    def __init__(
        self, reason: str | None = None, status_code: int | None = None
    ) -> None:
        self.reason = reason or self.default_reason
        self.status_code = status_code
        super().__init__(self.reason)


class SSRFBlockedError(NetSafetyError):
    default_reason = "blocked_address"


class InvalidURLError(NetSafetyError):
    default_reason = "invalid_url"


class RedirectLocationError(InvalidURLError):
    """Location のない 3xx。遷移先が決まらないため invalid_url とする。"""


class RedirectLimitError(NetSafetyError):
    default_reason = "redirect_limit"


class ResponseTooLargeError(NetSafetyError):
    default_reason = "too_large"


class UnsupportedEncodingError(NetSafetyError):
    default_reason = "unsupported_encoding"


class DecompressionError(NetSafetyError):
    default_reason = "decode"


class MalformedResponseError(DecompressionError):
    """Content-Length の矛盾など、応答の区切りを信頼できない。"""


class FeedTLSError(NetSafetyError):
    default_reason = "tls"


class FeedHTTP4xxError(NetSafetyError):
    default_reason = "http_4xx"


class FeedUnexpectedStatusError(NetSafetyError):
    """200 以外の 2xx と、追跡対象外の 3xx。本文をフィードとして扱わない。"""


class FeedHTTP5xxError(NetSafetyError):
    default_reason = "http_5xx"


class FeedTimeoutError(NetSafetyError):
    default_reason = "timeout"


class FeedTransientConnectionError(NetSafetyError):
    default_reason = "connect"


class ValidatedURL(NamedTuple):
    url: str
    host: str
    port: int


class FetchResult(NamedTuple):
    body: bytes
    final_url: str
    content_type: str


class ResolvedAddress(NamedTuple):
    family: int
    socktype: int
    proto: int
    sockaddr: Any


# --- IP・ホスト・URL の検証 -------------------------------------------------

# ipaddress の属性だけでは公開扱いになる範囲を含め、明示的に遮断する。
_BLOCKED_IPV4 = tuple(
    ipaddress.IPv4Network(network)
    for network in (
        "100.64.0.0/10",  # CGNAT
        "168.63.129.16/32",  # Azure WireServer
        "192.0.0.0/24",
        "192.0.2.0/24",
        "192.88.99.0/24",  # 6to4 リレー
        "198.18.0.0/15",
        "198.51.100.0/24",
        "203.0.113.0/24",
    )
)
_BLOCKED_IPV6 = tuple(
    ipaddress.IPv6Network(network)
    for network in (
        "::ffff:0:0:0/96",  # IPv4-translated
        "64:ff9b::/96",  # NAT64
        "64:ff9b:1::/48",
        "2001:2::/48",
        "2001:db8::/32",
        "fec0::/10",
    )
)
_BLOCKED_HOSTS = frozenset(
    {"localhost", "metadata.goog", "instance-data", "metadata.google.internal"}
)
_BLOCKED_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
    ".metadata.goog",
)
_LEGACY_IPV4 = re.compile(r"(?:0x[0-9a-f]*|[0-9]+)(?:\.(?:0x[0-9a-f]*|[0-9]+)){0,3}")
_HOST_LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")

_DISCORD_HOSTS = frozenset(
    {
        "discord.com",
        "discordapp.com",
        "ptb.discord.com",
        "canary.discord.com",
        "ptb.discordapp.com",
        "canary.discordapp.com",
    }
)
_DISCORD_PATH = re.compile(
    r"/api(?:/v(?:[6-9]|10))?/webhooks/[0-9]{17,20}/[A-Za-z0-9_-]{10,128}"
)


def parse_ip_literal(host: str) -> IPAddress | None:
    """ホスト表記が IP リテラルなら返す。16進・8進・短縮表記の IPv4 も解釈する。"""
    name = host.strip("[]").partition("%")[0].removesuffix(".").lower()
    with contextlib.suppress(ValueError):
        return ipaddress.ip_address(name)
    if _LEGACY_IPV4.fullmatch(name):
        with contextlib.suppress(OSError):
            return ipaddress.IPv4Address(socket.inet_aton(name))
    return None


def is_public_ip(ip: IPAddress) -> bool:
    """IPv6 に埋め込まれた IPv4 も含め、公開アドレスだけを True にする。"""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_public_ip(ip.ipv4_mapped)
        embedded = [
            address for address in (ip.sixtofour, *(ip.teredo or ())) if address
        ]
        if not all(is_public_ip(address) for address in embedded):
            return False
        if any(ip in network for network in _BLOCKED_IPV6):
            return False
    elif any(ip in network for network in _BLOCKED_IPV4):
        return False
    return ip.is_global and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def ensure_public_ip(ip: str | IPAddress) -> None:
    address = parse_ip_literal(ip) if isinstance(ip, str) else ip
    if address is None or not is_public_ip(address):
        raise SSRFBlockedError()


def is_blocked_hostname(host: str) -> bool:
    name = host.lower().removesuffix(".")
    return "." not in name or name in _BLOCKED_HOSTS or name.endswith(_BLOCKED_SUFFIXES)


def _normalize_host(host: str) -> str:
    """requests と同じ IDNA 変換をしてから、ASCII のホスト名として検証する。"""
    try:
        name = host if host.isascii() else idna.encode(host, uts46=True).decode("ascii")
    except UnicodeError:
        raise InvalidURLError() from None
    name = name.lower()
    if parse_ip_literal(name) is None:
        labels = name.removesuffix(".").split(".")
        if len(name) > 253 or not all(_HOST_LABEL.fullmatch(label) for label in labels):
            raise InvalidURLError()
    return name


def _ensure_public_host(host: str) -> None:
    literal = parse_ip_literal(host)
    if literal is not None:
        ensure_public_ip(literal)
    elif is_blocked_hostname(host):
        raise SSRFBlockedError()


def _split_url(url: object, schemes: frozenset[str]) -> tuple[SplitResult, str, int]:
    """制御文字・空白・userinfo・不正ポートを拒否し、(分割結果, ホスト, ポート) を返す。"""
    if not isinstance(url, str) or url != url.strip() or _CONTROL.search(url):
        raise InvalidURLError()
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise InvalidURLError() from None
    if parts.scheme not in schemes or not host or "@" in parts.netloc or port == 0:
        raise InvalidURLError()
    default_port = 443 if parts.scheme == "https" else 80
    return parts, _normalize_host(host), default_port if port is None else port


_HTTPS = frozenset({"https"})
_WEB = frozenset({"http", "https"})


def validate_https_url(url: object) -> ValidatedURL:
    """取得先・リダイレクト先として使える公開 HTTPS URL だけを通す。"""
    parts, host, port = _split_url(url, _HTTPS)
    _ensure_public_host(host)
    return ValidatedURL(parts.geturl(), host, port)


def validate_link_url(url: object) -> None:
    """Embed のリンクとして表示できる http(s) URL か検証する（接続はしない）。"""
    _split_url(url, _WEB)


def validate_discord_webhook_url(url: object) -> ValidatedURL:
    """公式ホストの Webhook URL だけを通す。"""
    parts, host, port = _split_url(url, _HTTPS)
    if (
        host not in _DISCORD_HOSTS
        or parts.netloc.lower() not in (host, f"{host}:443")
        or not _DISCORD_PATH.fullmatch(parts.path)
        or parts.fragment
        or not _is_allowed_webhook_query(parts.query)
    ):
        raise InvalidURLError()
    return ValidatedURL(parts.geturl(), host, port)


def _is_allowed_webhook_query(query: str) -> bool:
    if not query:
        return True
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return False
    values = dict(pairs)
    return (
        len(values) == len(pairs)
        and values.keys() <= {"wait", "thread_id"}
        and values.get("wait", "true") in {"true", "false"}
        and re.fullmatch(r"[0-9]+", values.get("thread_id", "0")) is not None
    )


# --- 検証済み IP への接続と全体期限 -----------------------------------------


@dataclass(frozen=True)
class _Network:
    """テストで差し替えられる4点。None は本番の既定値を呼出時に使う。"""

    resolver: Resolver | None = None
    addr_rewrite: AddressRewrite | None = None
    peer_check: PeerCheck | None = None
    cafile: str | None = None


@dataclass(frozen=True)
class _ConnectionPlan:
    """1回の要求で接続してよい、検証済みの宛先と期限。"""

    host: str
    addresses: tuple[ResolvedAddress, ...]
    deadline: float
    network: _Network


def _resolve_public(
    target: ValidatedURL, network: _Network
) -> tuple[ResolvedAddress, ...]:
    """名前解決を1回だけ行い、1件でも非公開 IP があれば全体を拒否する。"""
    resolver = socket.getaddrinfo if network.resolver is None else network.resolver
    try:
        resolved = resolver(target.host, target.port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise FeedTransientConnectionError("dns") from None
    if not resolved:
        raise FeedTransientConnectionError("dns")
    for entry in resolved:
        ensure_public_ip(str(entry[4][0]))
    return tuple(
        ResolvedAddress(family, socktype, proto, sockaddr)
        for family, socktype, proto, _canonname, sockaddr in resolved
    )


class _DeadlineSSLSocket(ssl.SSLSocket):
    """TLS の各読取りの直前に、全体期限の残りをソケットの制限時間へ反映する。"""

    _deadline: ClassVar[float]
    _read_timeout: ClassVar[float]

    def _apply_deadline(self) -> None:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("total_fetch_timeout")
        self.settimeout(min(self._read_timeout, max(_MIN_SOCKET_TIMEOUT, remaining)))

    def do_handshake(self, block: bool = False) -> None:
        self._apply_deadline()
        super().do_handshake(block)

    def read(self, len: int = 1024, buffer: Any = None) -> Any:
        self._apply_deadline()
        return super().read(len, buffer)

    def recv(self, buflen: int = 1024, flags: int = 0) -> bytes:
        self._apply_deadline()
        return super().recv(buflen, flags)

    def recv_into(self, buffer: Any, nbytes: int | None = None, flags: int = 0) -> int:
        self._apply_deadline()
        return super().recv_into(buffer, nbytes, flags)


def _tls_context(
    cafile: str, *, deadline: float, read_timeout: float
) -> ssl.SSLContext:
    """要求ごとに作る検証必須の TLS 設定。期限つきソケットを使わせる。"""
    context = ssl.create_default_context(cafile=cafile)
    context.verify_mode = ssl.CERT_REQUIRED
    context.check_hostname = True
    context.sslsocket_class = type(
        "_BoundDeadlineSSLSocket",
        (_DeadlineSSLSocket,),
        {"_deadline": deadline, "_read_timeout": read_timeout},
    )
    return context


class _PinnedHTTPSConnection(HTTPSConnection):
    """TCP の接続先だけを検証済み IP に固定する。

    ``self.host`` は変えないため、SNI・証明書検証・Host ヘッダは元のホスト名になる。
    """

    plan: ClassVar[_ConnectionPlan]

    def _new_conn(self) -> socket.socket:
        plan = self.plan
        if self.host.strip("[]").lower() != plan.host.strip("[]").removesuffix("."):
            # URL の解釈が検証時と異なる場合は、別の名前で接続しない。
            raise InvalidURLError()
        last_error: OSError = OSError("no_address")
        for address in plan.addresses:
            remaining = plan.deadline - time.monotonic()
            if remaining <= 0:
                last_error = TimeoutError("total_fetch_timeout")
                break
            try:
                return self._connect_address(address, remaining)
            except OSError as error:
                last_error = error
        if isinstance(last_error, TimeoutError):
            raise urllib3.exceptions.ConnectTimeoutError(
                self, "connect_timeout"
            ) from last_error
        raise urllib3.exceptions.NewConnectionError(
            self, "connect_failed"
        ) from last_error

    def _connect_address(
        self, address: ResolvedAddress, remaining: float
    ) -> socket.socket:
        network = self.plan.network
        target = address.sockaddr
        if network.addr_rewrite is not None:
            target = network.addr_rewrite(target)
        sock = socket.socket(address.family, address.socktype, address.proto)
        try:
            sock.settimeout(
                min(CONNECT_TIMEOUT, max(_MIN_SOCKET_TIMEOUT, remaining)),
            )
            for option in self.socket_options or ():
                sock.setsockopt(*option)
            sock.connect(target)
            (network.peer_check or ensure_public_ip)(sock.getpeername()[0])
        except BaseException:
            sock.close()
            raise
        return sock


class PinnedIPHTTPAdapter(HTTPAdapter):
    """検証済みの接続計画だけを使う HTTPS アダプタ。1要求ごとに作る。"""

    def __init__(self, plan: _ConnectionPlan, context: ssl.SSLContext) -> None:
        self._plan = plan
        self._context = context
        super().__init__(pool_connections=1, pool_maxsize=1, max_retries=0)

    def init_poolmanager(
        self, connections: int, maxsize: int, block: bool = False, **pool_kwargs: Any
    ) -> None:
        super().init_poolmanager(
            connections, maxsize, block, ssl_context=self._context, **pool_kwargs
        )
        connection = type(
            "_Connection", (_PinnedHTTPSConnection,), {"plan": self._plan}
        )
        pool = type("_Pool", (HTTPSConnectionPool,), {"ConnectionCls": connection})
        self.poolmanager.pool_classes_by_scheme = {"https": pool}


class _SingleHopSession(requests.Session):
    """リダイレクトを解釈しないセッション。

    requests は ``allow_redirects=False`` でも次の要求を用意するために 3xx の本文を
    無制限に読む。遷移先を返さないことで、その読取りを止める。
    """

    def get_redirect_target(self, resp: requests.Response) -> str | None:
        return None


@contextlib.contextmanager
def _open_pinned(
    method: str,
    target: ValidatedURL,
    *,
    headers: dict[str, str],
    deadline: float,
    read_timeout: float,
    network: _Network,
    json: object = None,
) -> Iterator[requests.Response]:
    """検証済み IP へ1要求だけ送り、本文を読まずに応答を渡す。"""
    plan = _ConnectionPlan(
        target.host, _resolve_public(target, network), deadline, network
    )
    cafile = network.cafile or certifi.where()
    context = _tls_context(cafile, deadline=deadline, read_timeout=read_timeout)
    with _SingleHopSession() as session:
        session.trust_env = False
        session.verify = cafile
        session.headers.clear()
        session.adapters.clear()
        session.mount("https://", PinnedIPHTTPAdapter(plan, context))
        response = session.request(
            method,
            target.url,
            headers=headers,
            json=json,
            timeout=(CONNECT_TIMEOUT, read_timeout),
            allow_redirects=False,
            stream=True,
        )
        with contextlib.closing(response):
            yield response


# --- 応答本文の境界つき読取り -----------------------------------------------


class _BoundedInflater:
    """展開後のサイズに上限を設けた逐次展開。

    出力の残りを一度に取り出す flush は上限を無視するため使わない。
    """

    def __init__(self, encoding: str, cap: int) -> None:
        self._is_gzip = encoding != "deflate"
        self._cap = cap
        self._output = bytearray()
        self._head = b""
        self._decoder: Any = None
        self._at_end = False

    def feed(self, data: bytes) -> None:
        while data:
            if self._decoder is None:
                # 形式の判定に必要な2バイトがそろうまで待つ。
                self._head += data
                if len(self._head) < 2:
                    return
                data, self._head = self._start_member(self._head), b""
            else:
                data = self._inflate(data)

    def finish(self) -> bytes:
        if self._head or not self._at_end:
            raise DecompressionError()
        return bytes(self._output)

    def _start_member(self, data: bytes) -> bytes:
        """展開器を選び、まだ渡していない入力を返す。"""
        self._at_end = False
        if self._is_gzip:
            if not data.startswith(_GZIP_MAGIC):
                raise DecompressionError()
            self._decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            return data
        self._decoder = zlib.decompressobj(zlib.MAX_WBITS)
        try:
            # zlib ヘッダは2バイトで、正しければ出力なしに消費される。
            self._decoder.decompress(data[:2], 1)
        except zlib.error:
            self._decoder = zlib.decompressobj(-zlib.MAX_WBITS)
            return data
        return data[2:]

    def _inflate(self, data: bytes) -> bytes:
        """上限まで展開し、未処理の入力を返す。"""
        max_length = self._cap + 1 - len(self._output)
        if max_length < 1:
            # zlib では 0 が無制限を意味するため、渡す前に止める。
            raise ResponseTooLargeError()
        try:
            self._output += self._decoder.decompress(data, max_length)
        except zlib.error:
            raise DecompressionError() from None
        if len(self._output) > self._cap:
            raise ResponseTooLargeError()
        if not self._decoder.eof:
            return self._decoder.unconsumed_tail
        rest = self._decoder.unused_data
        self._at_end = True
        if self._is_gzip:
            # 後続は次のメンバーとして扱い、先頭の識別子で検証する。
            self._decoder = None
        elif rest:
            raise DecompressionError()
        return rest


def _content_encoding(headers: Any) -> str | None:
    """展開が必要な単一の符号化だけを返す。多段・未対応は拒否する。"""
    tokens = [
        token.strip().lower()
        for value in headers.getlist("Content-Encoding")
        for token in value.split(",")
        if token.strip()
    ]
    if not tokens or tokens == ["identity"]:
        return None
    if len(tokens) > 1 or tokens[0] not in {"gzip", "x-gzip", "deflate"}:
        raise UnsupportedEncodingError()
    return tokens[0]


def _check_content_length(headers: Any, limit: int) -> None:
    """矛盾・負・非数字を拒否し、上限超過は本文を読む前に止める。"""
    values = {
        value.strip()
        for header in headers.getlist("Content-Length")
        for value in header.split(",")
    }
    if not values:
        return
    if len(values) > 1 or not all(re.fullmatch(r"[0-9]+", value) for value in values):
        raise MalformedResponseError()
    digits = values.pop().lstrip("0") or "0"
    if len(digits) > len(str(limit)) or int(digits) > limit:
        raise ResponseTooLargeError()


def read_bounded_body(
    response: requests.Response, *, cap: int, deadline: float
) -> bytes:
    """通信量・展開後サイズ・全体期限のいずれかを超えた時点で読取りを止める。"""
    headers = response.raw.headers
    encoding = _content_encoding(headers)
    wire_limit = cap if encoding is None else cap + COMPRESSED_WIRE_OVERHEAD
    _check_content_length(headers, wire_limit)
    plain = bytearray()
    inflater = None if encoding is None else _BoundedInflater(encoding, cap)
    received = 0
    while True:
        if time.monotonic() >= deadline:
            raise FeedTimeoutError()
        chunk = response.raw.read1(_READ_CHUNK, decode_content=False)
        if not chunk:
            break
        received += len(chunk)
        if received > wire_limit:
            raise ResponseTooLargeError()
        if inflater is None:
            plain += chunk
        else:
            inflater.feed(chunk)
    return bytes(plain) if inflater is None else inflater.finish()


# --- 公開入口 ---------------------------------------------------------------


@contextlib.contextmanager
def _translate_errors() -> Iterator[None]:
    """通信ライブラリの例外を、再試行の可否が決まる固定分類へ変換する。

    SSLError は ConnectionError の、多くの例外は OSError の派生なので順序を変えない。
    """
    try:
        yield
    except (
        requests.exceptions.SSLError,
        urllib3.exceptions.SSLError,
        ssl.SSLError,
    ):
        raise FeedTLSError() from None
    except (
        requests.exceptions.Timeout,
        urllib3.exceptions.TimeoutError,
        TimeoutError,
    ):
        raise FeedTimeoutError() from None
    except (
        requests.exceptions.InvalidURL,
        requests.exceptions.InvalidSchema,
        requests.exceptions.MissingSchema,
        urllib3.exceptions.LocationParseError,
    ):
        raise InvalidURLError() from None
    except requests.exceptions.InvalidHeader:
        raise MalformedResponseError() from None
    except (urllib3.exceptions.HTTPError, OSError):
        raise FeedTransientConnectionError("connect") from None


def _raise_for_feed_status(status: int) -> None:
    if status == 200:
        return
    if 400 <= status < 500:
        raise FeedHTTP4xxError(status_code=status)
    if 500 <= status < 600:
        raise FeedHTTP5xxError(status_code=status)
    raise FeedUnexpectedStatusError(status_code=status)


def _redirect_location(response: requests.Response) -> str:
    location = response.headers.get("Location")
    if not location:
        raise RedirectLocationError(status_code=response.status_code)
    # http.client はヘッダを Latin-1 として読むため、UTF-8 の URL を復元する。
    with contextlib.suppress(UnicodeError):
        return location.encode("latin-1").decode("utf-8")
    return location


def _feed_headers() -> dict[str, str]:
    """取得時に送る全ヘッダ。別オリジンへの遷移時もこれ以外は送らない。"""
    return {
        "User-Agent": feedparser.USER_AGENT,
        "Accept": feedparser.http.ACCEPT_HEADER,
        "Accept-Encoding": "gzip, deflate",
    }


def safe_fetch_bytes(
    url: str,
    *,
    _resolver: Resolver | None = None,
    _addr_rewrite: AddressRewrite | None = None,
    _peer_check: PeerCheck | None = None,
    _cafile: str | None = None,
) -> FetchResult:
    """公開 HTTPS の文書を1回取得する。再試行は呼出側で判断する。"""
    network = _Network(_resolver, _addr_rewrite, _peer_check, _cafile)
    deadline = time.monotonic() + TOTAL_FETCH_TIMEOUT
    target = validate_https_url(url)
    redirects = 0
    while True:
        with (
            _translate_errors(),
            _open_pinned(
                "GET",
                target,
                headers=_feed_headers(),
                deadline=deadline,
                read_timeout=READ_TIMEOUT,
                network=network,
            ) as response,
        ):
            if response.status_code not in _REDIRECT_STATUSES:
                _raise_for_feed_status(response.status_code)
                body = read_bounded_body(
                    response, cap=MAX_FEED_BYTES, deadline=deadline
                )
                content_type = _CONTROL.sub(
                    "", response.headers.get("Content-Type", "")
                )
                return FetchResult(body, target.url, content_type)
            location = _redirect_location(response)
        if redirects >= MAX_REDIRECTS:
            raise RedirectLimitError()
        redirects += 1
        try:
            destination = urljoin(target.url, location)
        except ValueError:
            raise InvalidURLError() from None
        target = validate_https_url(destination)


def post_webhook(
    url: str,
    payload: dict[str, Any],
    *,
    _resolver: Resolver | None = None,
    _addr_rewrite: AddressRewrite | None = None,
    _peer_check: PeerCheck | None = None,
    _cafile: str | None = None,
) -> requests.Response:
    """Discord へ1回だけ送信する。

    requests の Timeout と ConnectionError は、配送結果が不明なことを呼出側が区別
    できるよう変換しない。本文は待機時間の確認に使う 429 のときだけ読む。
    """
    target = validate_discord_webhook_url(url)
    network = _Network(_resolver, _addr_rewrite, _peer_check, _cafile)
    deadline = time.monotonic() + WEBHOOK_TOTAL_TIMEOUT
    headers = {
        "User-Agent": requests.utils.default_user_agent(),
        "Accept": "*/*",
        "Accept-Encoding": "gzip, deflate",
        "Content-Type": "application/json",
    }
    try:
        with _open_pinned(
            "POST",
            target,
            headers=headers,
            deadline=deadline,
            read_timeout=WEBHOOK_READ_TIMEOUT,
            network=network,
            json=payload,
        ) as response:
            body = b""
            if response.status_code == 429:
                # 読めない 429 は待機時間が不明な失敗として、空の本文で返す。
                with contextlib.suppress(NetSafetyError), _translate_errors():
                    body = read_bounded_body(
                        response, cap=MAX_WEBHOOK_RESPONSE_BYTES, deadline=deadline
                    )
            # 接続を閉じた後も json() を使えるよう、読んだ範囲で本文を確定する。
            response._content = body
            return response
    except FeedTransientConnectionError as error:
        # 名前解決の失敗も、従来どおり requests の接続エラーとして扱う。
        raise requests.exceptions.ConnectionError(error.reason) from None
