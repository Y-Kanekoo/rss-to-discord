"""受入テスト用のローカル通信環境。外部通信・実Discord・追加依存なし。

- ``offline_pki``: openssl CLI で使い捨ての CA と葉証明書を作る
- ``TlsServer``: 受信内容・SNI・接続数を記録する TLS HTTP サーバ
- ``RawListener``: 接続が来たかどうかだけを数える TCP リスナー
- ``LocalInternet``: DNS・接続先・CA をソケット層でループバックへ差し替える
- ``GitHttpServer``: Basic 認証つきの git-http-backend

``LocalInternet`` は実装の内部に触れないため、修正前後のコードを同じ条件で観測できる。
経路を登録していない宛先への接続と名前解決は、すべて失敗させて記録する。
"""

from __future__ import annotations

import atexit
import base64
import contextlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
import functools
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import ipaddress
import json
import os
from pathlib import Path
import select
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
from typing import Any
import unittest
from unittest.mock import patch
import weakref

import certifi

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_rss

FEED_HOST = "feeds.example.test"
PUBLIC_IP = "93.184.216.34"
OTHER_PUBLIC_IP = "93.184.216.35"
THIRD_PUBLIC_IP = "93.184.216.36"
DISCORD_IP = "93.184.216.40"
# 秘密情報スキャンの対象長（20字以上）に届かない合成トークン。
BLOG_WEBHOOK = "https://discord.com/api/webhooks/100000000000000000/fake_blog_tok01"
RELEASE_WEBHOOK = "https://discord.com/api/webhooks/100000000000000001/fake_rel_tok01"

_REAL_CONNECT = socket.socket.connect
_REAL_GETPEERNAME = socket.socket.getpeername
_REAL_GETADDRINFO = socket.getaddrinfo


@dataclass(frozen=True)
class Certificate:
    cert: str
    key: str


@dataclass(frozen=True)
class Pki:
    ca: str
    feed: Certificate
    discord: Certificate
    mismatch: Certificate
    untrusted: Certificate


def _openssl(*args: str) -> None:
    subprocess.run(["openssl", *args], check=True, capture_output=True, timeout=30)


def _make_ca(root: Path, name: str) -> Certificate:
    config = root / f"{name}.cnf"
    config.write_text(
        "[req]\ndistinguished_name=dn\nx509_extensions=v3\nprompt=no\n"
        f"[dn]\nCN={name}\n"
        "[v3]\nbasicConstraints=critical,CA:TRUE\n"
        "keyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\n"
    )
    cert, key = root / f"{name}.pem", root / f"{name}.key"
    _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(key))
    _openssl(
        *("req", "-x509", "-new", "-sha256", "-days", "2", "-config", str(config)),
        *("-key", str(key), "-out", str(cert)),
    )
    return Certificate(str(cert), str(key))


def _make_leaf(root: Path, name: str, san: str, ca: Certificate) -> Certificate:
    config = root / f"{name}.cnf"
    config.write_text(
        "[req]\ndistinguished_name=dn\nprompt=no\n"
        f"[dn]\nCN={san}\n"
        "[v3]\nbasicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n"
        "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n"
        f"subjectAltName=DNS:{san}\n"
    )
    cert, key = root / f"{name}.pem", root / f"{name}.key"
    request = root / f"{name}.csr"
    _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(key))
    _openssl(
        *("req", "-new", "-sha256", "-config", str(config)),
        *("-key", str(key), "-out", str(request)),
    )
    _openssl(
        *("x509", "-req", "-sha256", "-days", "2", "-in", str(request)),
        *("-CA", ca.cert, "-CAkey", ca.key, "-CAcreateserial"),
        *("-extfile", str(config), "-extensions", "v3", "-out", str(cert)),
    )
    return Certificate(str(cert), str(key))


@functools.cache
def offline_pki() -> Pki:
    """証明書一式をプロセス内で1回だけ作る。"""
    temporary = tempfile.TemporaryDirectory(prefix="rss-test-pki-")
    atexit.register(temporary.cleanup)
    root = Path(temporary.name)
    ca = _make_ca(root, "offline-test-ca")
    rogue = _make_ca(root, "untrusted-test-ca")
    return Pki(
        ca=ca.cert,
        feed=_make_leaf(root, "feed", FEED_HOST, ca),
        discord=_make_leaf(root, "discord", "discord.com", ca),
        mismatch=_make_leaf(root, "mismatch", "other.example.test", ca),
        untrusted=_make_leaf(root, "untrusted", FEED_HOST, rogue),
    )


class RawListener:
    """TCP 接続を受理した回数だけを数え、応答せずに閉じる。"""

    def __init__(self) -> None:
        self._socket = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._socket.getsockname()[1]
        self._accepted = 0
        self._marker = threading.Semaphore(0)
        self._markers: set[int] = set()
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self) -> RawListener:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stopping.set()
        self._thread.join(timeout=5)
        self._socket.close()

    def _run(self) -> None:
        while not self._stopping.is_set():
            readable, _, _ = select.select([self._socket], [], [], 0.05)
            if not readable:
                continue
            connection, peer = self._socket.accept()
            connection.close()
            with self._lock:
                if peer[1] in self._markers:
                    self._markers.discard(peer[1])
                    self._marker.release()
                else:
                    self._accepted += 1

    @property
    def accept_count(self) -> int:
        """目印の接続を最後に並べ、それ以前の接続をすべて数え終えてから返す。"""
        marker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            marker.bind(("127.0.0.1", 0))
            with self._lock:
                self._markers.add(marker.getsockname()[1])
            _REAL_CONNECT(marker, ("127.0.0.1", self.port))
            if not self._marker.acquire(timeout=10):
                raise AssertionError("リスナーが応答しません")
        finally:
            marker.close()
        with self._lock:
            return self._accepted


@dataclass(frozen=True)
class Reply:
    """1回分の応答。chunk_size を指定すると chunked で送る。"""

    status: int = 200
    body: bytes = b""
    headers: tuple[tuple[str, str], ...] = ()
    chunk_size: int = 0
    send_length: bool = True


@dataclass(frozen=True)
class Received:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes


Responder = Reply | Callable[[BaseHTTPRequestHandler], None]


class _TlsHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: TlsServer

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _respond(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        self.close_connection = True
        responder = self.server.take(
            Received(self.command, self.path, dict(self.headers.items()), body)
        )
        if not isinstance(responder, Reply):
            responder(self)
            return
        self.send_response(responder.status)
        for name, value in responder.headers:
            self.send_header(name, value)
        self.send_header("Connection", "close")
        if responder.chunk_size:
            self.send_header("Transfer-Encoding", "chunked")
        elif responder.send_length and not any(
            name.lower() == "content-length" for name, _ in responder.headers
        ):
            self.send_header("Content-Length", str(len(responder.body)))
        self.end_headers()
        if not responder.chunk_size:
            self.wfile.write(responder.body)
            return
        for start in range(0, len(responder.body), responder.chunk_size):
            part = responder.body[start : start + responder.chunk_size]
            self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
            self.wfile.flush()
        self.wfile.write(b"0\r\n\r\n")

    do_GET = _respond
    do_POST = _respond


class _LoopbackServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def server_bind(self) -> None:
        # HTTPServer は逆引きDNSを行うため、TCPServer の処理だけを使う。
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request: Any, client_address: Any) -> None:
        # クライアントが期限や上限で切断するのは想定内。
        pass


class TlsServer(_LoopbackServer):
    """SNI・受信要求・受理数を記録するループバック TLS サーバ。"""

    def __init__(self, certificate: Certificate) -> None:
        super().__init__(("127.0.0.1", 0), _TlsHandler)
        self.port: int = self.server_address[1]
        self.accept_count = 0
        self.received: list[Received] = []
        self.sni_names: list[str | None] = []
        self.stopping = threading.Event()
        self._routes: dict[str, list[Responder]] = {}
        self._lock = threading.Lock()
        self._context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._context.load_cert_chain(certificate.cert, certificate.key)
        self._context.sni_callback = self._record_sni
        self._thread = threading.Thread(
            target=self.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )

    def __enter__(self) -> TlsServer:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stopping.set()
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=5)

    def _record_sni(self, _socket: object, name: str | None, _context: object) -> None:
        self.sni_names.append(name)

    def route(self, path: str, *responders: Responder) -> None:
        """path への応答を順番に登録する。最後の応答は繰り返す。"""
        self._routes[path] = list(responders)

    def take(self, received: Received) -> Responder:
        with self._lock:
            self.received.append(received)
            responders = self._routes.get(received.path)
            if not responders:
                return Reply(status=404)
            return responders.pop(0) if len(responders) > 1 else responders[0]

    def paths(self) -> list[str]:
        return [item.path for item in self.received]

    def get_request(self) -> tuple[socket.socket, Any]:
        connection, address = super().get_request()
        self.accept_count += 1
        return connection, address

    def finish_request(self, request: Any, client_address: Any) -> None:
        # ハンドシェイクは接続ごとのスレッドで行い、受理ループを止めない。
        try:
            request.settimeout(20)
            tls = self._context.wrap_socket(request, server_side=True)
        except OSError:
            return
        with contextlib.closing(tls):
            super().finish_request(tls, client_address)
            with contextlib.suppress(OSError):
                tls.shutdown(socket.SHUT_WR)


def drip_headers(
    server: TlsServer, *, interval: float = 0.2, count: int = 15
) -> Responder:
    """ヘッダを interval 秒ごとに1行ずつ送る。"""

    def respond(handler: BaseHTTPRequestHandler) -> None:
        handler.wfile.write(b"HTTP/1.1 200 OK\r\n")
        for index in range(count):
            handler.wfile.write(b"X-Drip-%d: 1\r\n" % index)
            handler.wfile.flush()
            if server.stopping.wait(interval):
                return
        handler.wfile.write(b"Content-Length: 0\r\n\r\n")

    return respond


def drip_body(
    server: TlsServer, *, interval: float = 0.2, count: int = 15
) -> Responder:
    """本文を interval 秒ごとに1バイトずつ送る。"""

    def respond(handler: BaseHTTPRequestHandler) -> None:
        handler.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % count)
        for _ in range(count):
            handler.wfile.write(b" ")
            handler.wfile.flush()
            if server.stopping.wait(interval):
                return

    return respond


@dataclass
class LocalInternet:
    """名前解決・接続先・CA をソケット層で差し替える疑似インターネット。"""

    cafile: str
    dns: dict[str, list[str]] = field(default_factory=dict)
    routes: dict[tuple[str, int], int] = field(default_factory=dict)
    stalled: set[str] = field(default_factory=set)
    lookups: list[str] = field(default_factory=list)
    attempts: list[tuple[str, int]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._peers: weakref.WeakKeyDictionary[socket.socket, tuple[str, int]] = (
            weakref.WeakKeyDictionary()
        )
        self._never = threading.Event()

    def host(self, name: str, addresses: list[str], port: int = 443) -> None:
        self.dns[name] = addresses
        for address in addresses:
            self.routes.setdefault((address, 443), port)

    @contextlib.contextmanager
    def active(self) -> Iterator[LocalInternet]:
        internet = self

        def getaddrinfo(
            host: Any,
            port: Any,
            family: int = 0,
            type: int = 0,
            proto: int = 0,
            flags: int = 0,
        ) -> list[Any]:
            return internet._getaddrinfo(host, port, family, type, proto, flags)

        def connect(sock: socket.socket, address: Any) -> None:
            internet._connect(sock, address)

        def connect_ex(sock: socket.socket, address: Any) -> int:
            raise AssertionError("connect_ex は疑似環境で未対応")

        def getpeername(sock: socket.socket) -> Any:
            return internet._peers.get(sock) or _REAL_GETPEERNAME(sock)

        with (
            patch.object(socket, "getaddrinfo", getaddrinfo),
            patch.object(socket.socket, "connect", connect),
            patch.object(socket.socket, "connect_ex", connect_ex),
            patch.object(socket.socket, "getpeername", getpeername),
            patch.object(certifi, "where", lambda: internet.cafile),
            patch.dict(
                os.environ,
                {"SSL_CERT_FILE": self.cafile, "REQUESTS_CA_BUNDLE": self.cafile},
            ),
        ):
            yield self

    def _getaddrinfo(self, host: Any, port: Any, *args: int) -> list[Any]:
        name = host.decode() if isinstance(host, bytes) else str(host)
        self.lookups.append(name)
        if name in self.dns:
            return [
                entry
                for address in self.dns[name]
                for entry in _REAL_GETADDRINFO(
                    address, port, 0, socket.SOCK_STREAM, 0, socket.AI_NUMERICHOST
                )
            ]
        numeric = name == "localhost"
        with contextlib.suppress(ValueError):
            ipaddress.ip_address(name.strip("[]"))
            numeric = True
        with contextlib.suppress(OSError):
            socket.inet_aton(name)
            numeric = True
        if not numeric:
            raise socket.gaierror(socket.EAI_NONAME, "疑似環境に登録がありません")
        family, kind, proto, flags = args
        return _REAL_GETADDRINFO(name, port, family, kind, proto, flags)

    def _connect(self, sock: socket.socket, address: Any) -> None:
        target = (str(address[0]), int(address[1]))
        self.attempts.append(target)
        if target[0] in self.stalled:
            # 応答のない宛先と同じく、ソケットの制限時間を使い切るまで完了しない。
            limit = sock.gettimeout()
            self._never.wait(10.0 if limit is None else min(limit, 10.0))
            raise TimeoutError("timed out")
        port = self.routes.get(target)
        if port is None:
            if not ipaddress.ip_address(target[0]).is_loopback:
                raise ConnectionRefusedError("疑似環境に経路がありません")
            _REAL_CONNECT(sock, address)
            return
        if sock.family == socket.AF_INET:
            _REAL_CONNECT(sock, ("127.0.0.1", port))
        else:
            # IPv6 の宛先も IPv4 のローカルサーバで観測する。
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as substitute:
                _REAL_CONNECT(substitute, ("127.0.0.1", port))
                timeout = sock.gettimeout()
                os.dup2(substitute.fileno(), sock.fileno())
                sock.settimeout(timeout)
        self._peers[sock] = target


class _GitHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: GitHttpServer

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _read_body(self) -> bytes:
        if self.headers.get("Transfer-Encoding", "").lower() != "chunked":
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = b""
        while size := int(self.rfile.readline().split(b";")[0], 16):
            body += self.rfile.read(size)
            self.rfile.readline()
        self.rfile.readline()
        return body

    def _serve(self) -> None:
        body = self._read_body()
        self.close_connection = True
        credential = self.headers.get("Authorization", "")
        if credential:
            self.server.credentials.append(credential)
        if self.server.stall:
            self.server.stalled.set()
            self.server.stopping.wait(60)
            return
        if credential != self.server.expected:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="offline"')
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        path, _, query = self.path.partition("?")
        result = subprocess.run(
            ["git", "http-backend"],
            input=body,
            capture_output=True,
            timeout=30,
            env={
                "PATH": os.environ.get("PATH", ""),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_PROJECT_ROOT": str(self.server.root),
                "GIT_HTTP_EXPORT_ALL": "1",
                "PATH_INFO": path,
                "QUERY_STRING": query,
                "REQUEST_METHOD": self.command,
                "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                "CONTENT_LENGTH": str(len(body)),
                "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""),
                "HTTP_GIT_PROTOCOL": self.headers.get("Git-Protocol", ""),
                "REMOTE_USER": "offline",
                "REMOTE_ADDR": "127.0.0.1",
            },
        )
        head, _, payload = result.stdout.partition(b"\r\n\r\n")
        headers = [line.split(": ", 1) for line in head.decode().split("\r\n") if line]
        status = next((int(v[:3]) for k, v in headers if k == "Status"), 200)
        self.send_response(status)
        for name, value in headers:
            if name != "Status":
                self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)

    do_GET = _serve
    do_POST = _serve


class GitHttpServer(_LoopbackServer):
    """Basic 認証を必須にした git-http-backend。stall=True では応答を止める。"""

    def __init__(
        self, root: Path, user: str, password: str, *, stall: bool = False
    ) -> None:
        super().__init__(("127.0.0.1", 0), _GitHandler)
        self.root = root
        self.port: int = self.server_address[1]
        self.stall = stall
        self.stalled = threading.Event()
        self.stopping = threading.Event()
        self.credentials: list[str] = []
        pair = base64.b64encode(f"{user}:{password}".encode()).decode()
        self.expected = f"Basic {pair}"
        self._thread = threading.Thread(
            target=self.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )

    def __enter__(self) -> GitHttpServer:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stopping.set()
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=5)


def character_reference(text: str) -> str:
    """XML の解析を通して元の文字へ戻るよう、英数字以外を文字参照にする。"""
    return "".join(c if c.isascii() and c.isalnum() else f"&#{ord(c)};" for c in text)


def rss_item(index: int, **overrides: str) -> str:
    values = {
        "title": f"Article {index}",
        "link": f"https://{FEED_HOST}/articles/{index}",
        "guid": f"article-{index}",
        "description": f"Summary {index}",
        "extra": "",
        **overrides,
    }
    return (
        "<item>"
        f"<title>{character_reference(values['title'])}</title>"
        f"<link>{character_reference(values['link'])}</link>"
        f'<guid isPermaLink="false">{character_reference(values["guid"])}</guid>'
        f"<description>{character_reference(values['description'])}</description>"
        f"<pubDate>Thu, 01 Oct 2026 09:{index % 60:02d}:00 +0900</pubDate>"
        f"{values['extra']}</item>"
    )


def rss(*items: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
        f"<title>Offline</title><link>https://{FEED_HOST}/</link>"
        f"<description>Offline</description>{''.join(items)}</channel></rss>"
    ).encode()


def feed_reply(*items: str, **options: Any) -> Reply:
    headers = (("Content-Type", "application/rss+xml; charset=utf-8"),)
    return Reply(body=rss(*items), headers=headers, **options)


class E2ECase(unittest.TestCase):
    """疑似インターネット上で公開入口（fetch_feed・send_to_discord・main）を動かす。"""

    def setUp(self) -> None:
        self.pki = offline_pki()
        self.enterContext(
            patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True)
        )
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.internet = self.enterContext(LocalInternet(self.pki.ca).active())
        self.sleep = self.enterContext(patch.object(check_rss.time, "sleep"))
        self.out = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.err = self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.state_path = self.root / "data" / "sent_articles.json"
        self.config_path = self.root / "config" / "feeds.yml"
        self.enterContext(
            patch.object(check_rss, "STATE_FILE", str(self.state_path)),
        )
        self.enterContext(
            patch.object(check_rss, "FEEDS_CONFIG_PATH", str(self.config_path))
        )

    def feed_server(self, certificate: Certificate | None = None) -> TlsServer:
        """FEED_HOST として名前解決できる TLS サーバを起動する。"""
        server = self.enterContext(TlsServer(certificate or self.pki.feed))
        self.internet.host(FEED_HOST, [PUBLIC_IP], server.port)
        return server

    def discord_server(self, *replies: Responder) -> TlsServer:
        server = self.enterContext(TlsServer(self.pki.discord))
        self.internet.host("discord.com", [DISCORD_IP], server.port)
        for webhook in (BLOG_WEBHOOK, RELEASE_WEBHOOK):
            path = webhook.removeprefix("https://discord.com")
            server.route(path, *(replies or (Reply(status=204),)))
        return server

    def catch(self, call: Callable[[], object]) -> Exception:
        try:
            result = call()
        except Exception as error:
            return error
        self.fail(f"拒否されるべき処理が成功しました: {type(result).__name__}")

    def assert_rejected(
        self, error: Exception, names: str | tuple[str, ...], reason: str | None = None
    ) -> None:
        """修正前のコードでも読み込めるよう、例外型は名前で照合する。"""
        expected = (names,) if isinstance(names, str) else names
        self.assertIn(type(error).__name__, expected)
        if reason is not None:
            self.assertEqual(getattr(error, "reason", None), reason)

    def write_config(self, feeds: list[tuple[str, str, str]]) -> None:
        """(ID, Webhook 環境変数, URL) から実際の YAML 設定を作る。"""
        lines = ["defaults:", "  max_articles_first_run: 5"]
        lines += ["  rate_limit_interval: 0", "feeds:"]
        for feed_id, webhook_env, url in feeds:
            category = "ja_blog" if feed_id == "ja-blog" else "release"
            lines += [f"  - id: {feed_id}", f"    name: {feed_id}", f'    url: "{url}"']
            lines += [f"    category: {category}", f"    webhook_env: {webhook_env}"]
        self.config_path.parent.mkdir(exist_ok=True)
        self.config_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def write_state(self, state: dict[str, Any] | None = None) -> None:
        self.state_path.parent.mkdir(exist_ok=True)
        default = {"sent_guids": [], "last_checked": "2026-10-01T00:00:00+00:00"}
        self.state_path.write_text(json.dumps(state or default), encoding="utf-8")

    def run_main(self, **options: Any) -> tuple[int, dict[str, Any], str]:
        """main を1回実行し、終了コード・stdout の JSON・stderr を返す。"""
        for stream in (self.out, self.err):
            stream.seek(0)
            stream.truncate(0)
        code = check_rss.main(**options)
        return (
            code,
            json.loads(self.out.getvalue().splitlines()[-1]),
            self.err.getvalue(),
        )
