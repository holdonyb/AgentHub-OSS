from __future__ import annotations

import base64
import hashlib
import ipaddress
import os
import socket
import ssl
import struct
import threading
import time
from typing import Any
from urllib.parse import unquote, urlsplit

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_HANDSHAKE_BYTES = 65_536
_DEFAULT_MAX_MESSAGE_BYTES = 32 * 1024 * 1024

OPCODE_CONTINUATION = 0x0
OPCODE_TEXT = 0x1
OPCODE_BINARY = 0x2
OPCODE_CLOSE = 0x8
OPCODE_PING = 0x9
OPCODE_PONG = 0xA


class WebSocketError(OSError):
    """Base RFC 6455 WebSocket client error."""


class WebSocketTimeoutError(WebSocketError, TimeoutError):
    """Raised when waiting for a frame times out before a frame starts."""


class WebSocketClosedError(WebSocketError):
    """Raised when sending or reading on an already closed WebSocket."""


class WebSocketProtocolError(WebSocketError):
    """Raised when the peer violates RFC 6455 framing or handshake rules."""


class WebSocketHandshakeError(WebSocketError):
    """Raised when the HTTP 101 Upgrade handshake is rejected or invalid."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def http_url_to_ws_url(base_url: str, path: str = "") -> str:
    """Convert an HTTP(S) or WS(S) base URL + path into a ws:// or wss:// URL."""
    raw = (base_url or "").strip().rstrip("/")
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme == "https":
        ws_scheme = "wss"
    elif scheme == "http":
        ws_scheme = "ws"
    elif scheme in {"ws", "wss"}:
        ws_scheme = scheme
    else:
        raise ValueError(f"Unsupported base URL scheme for WebSocket: {base_url!r}")
    if not parsed.netloc:
        raise ValueError(f"Missing host in WebSocket base URL: {base_url!r}")
    base_path = parsed.path.rstrip("/")
    suffix = path if not path or path.startswith("/") else f"/{path}"
    full_path = f"{base_path}{suffix}" or "/"
    return f"{ws_scheme}://{parsed.netloc}{full_path}"


def _mask_bytes(payload: bytes, mask_key: bytes) -> bytes:
    if not payload:
        return b""
    length = len(payload)
    repeated_mask = (mask_key * ((length // 4) + 1))[:length]
    masked_int = int.from_bytes(payload, "big") ^ int.from_bytes(repeated_mask, "big")
    return masked_int.to_bytes(length, "big")


def _sanitize_header_value(name: str, value: str) -> tuple[str, str]:
    clean_name = str(name).strip()
    clean_value = str(value).strip()
    if not clean_name or any(ch in clean_name for ch in "\r\n:") or any(ch in clean_value for ch in "\r\n"):
        raise ValueError(f"Invalid HTTP header {name!r}")
    return clean_name, clean_value


def _format_host_header(host: str, port: int, is_tls: bool) -> str:
    bracketed = f"[{host}]" if ":" in host and not host.startswith("[") else host
    default_port = 443 if is_tls else 80
    return bracketed if port == default_port else f"{bracketed}:{port}"


def _is_loopback_or_private_host(host: str) -> bool:
    normalized = host.strip().strip("[]").lower()
    if normalized in {"localhost", "localhost.localdomain"} or normalized.endswith(".localhost"):
        return True
    try:
        addr = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    return bool(addr.is_loopback or addr.is_private or addr.is_link_local)


def _matches_no_proxy(host: str, port: int, no_proxy_raw: str) -> bool:
    normalized_host = host.strip().strip("[]").lower()
    if not normalized_host or not no_proxy_raw.strip():
        return False
    host_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        host_ip = ipaddress.ip_address(normalized_host)
    except ValueError:
        host_ip = None

    for raw_entry in no_proxy_raw.split(","):
        entry = raw_entry.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return True
        if host_ip is not None and "/" in entry:
            try:
                if host_ip in ipaddress.ip_network(entry, strict=False):
                    return True
            except ValueError:
                pass
            continue
        entry_host = entry
        entry_port: int | None = None
        if entry.startswith("[") and "]" in entry:
            idx = entry.index("]")
            entry_host = entry[1:idx]
            rest = entry[idx + 1 :]
            if rest.startswith(":") and rest[1:].isdigit():
                entry_port = int(rest[1:])
        elif entry.count(":") == 1:
            maybe_host, maybe_port = entry.rsplit(":", 1)
            if maybe_port.isdigit():
                entry_host = maybe_host
                entry_port = int(maybe_port)
        if entry_port is not None and entry_port != port:
            continue
        if entry_host.startswith("."):
            suffix = entry_host[1:]
            if normalized_host == suffix or normalized_host.endswith(entry_host):
                return True
        else:
            if normalized_host == entry_host or normalized_host.endswith(f".{entry_host}"):
                return True
    return False


def _select_proxy_url(
    *,
    is_tls: bool,
    target_host: str,
    target_port: int,
    explicit_proxy: str | None,
    trust_env: bool,
    environ: dict[str, str] | None = None,
) -> str | None:
    if explicit_proxy:
        return explicit_proxy.strip() or None
    if not trust_env:
        return None
    if _is_loopback_or_private_host(target_host):
        return None
    env = os.environ if environ is None else environ
    no_proxy = env.get("NO_PROXY") or env.get("no_proxy") or ""
    if _matches_no_proxy(target_host, target_port, no_proxy):
        return None
    keys = (
        ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
        if is_tls
        else ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
    )
    for key in keys:
        val = (env.get(key) or "").strip()
        if val:
            return val
    return None


def _set_tcp_nodelay(sock: socket.socket) -> None:
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass


def _open_proxy_tunnel(
    proxy_url: str,
    target_host: str,
    target_port: int,
    timeout: float,
) -> socket.socket:
    parsed = urlsplit(proxy_url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        raise WebSocketError(f"Unsupported HTTP CONNECT proxy URL: {proxy_url!r}")
    proxy_port = parsed.port or (443 if scheme == "https" else 80)
    raw_sock = socket.create_connection((parsed.hostname, proxy_port), timeout=timeout)
    _set_tcp_nodelay(raw_sock)
    sock: socket.socket = raw_sock
    try:
        if scheme == "https":
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(raw_sock, server_hostname=parsed.hostname)
        target_authority = (
            f"[{target_host}]:{target_port}"
            if ":" in target_host and not target_host.startswith("[")
            else f"{target_host}:{target_port}"
        )
        lines = [
            f"CONNECT {target_authority} HTTP/1.1",
            f"Host: {target_authority}",
            "Proxy-Connection: Keep-Alive",
        ]
        if parsed.username is not None:
            user = unquote(parsed.username)
            pwd = unquote(parsed.password or "")
            token = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
            lines.append(f"Proxy-Authorization: Basic {token}")
        lines.append("")
        lines.append("")
        sock.sendall("\r\n".join(lines).encode("ascii"))

        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            if len(buf) > _MAX_HANDSHAKE_BYTES:
                raise WebSocketHandshakeError("Proxy CONNECT response headers exceeded maximum size")
            chunk = sock.recv(4096)
            if not chunk:
                raise WebSocketHandshakeError("Proxy closed connection during CONNECT tunnel setup")
            buf.extend(chunk)
        header_end = buf.index(b"\r\n\r\n")
        status_line = buf[:header_end].split(b"\r\n", 1)[0].decode("iso-8859-1", errors="replace")
        parts = status_line.split(" ", 2)
        status_code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
        if status_code != 200:
            raise WebSocketHandshakeError(
                f"Proxy CONNECT tunnel failed with status {status_line!r}",
                status_code=status_code or None,
            )
        return sock
    except BaseException:
        try:
            sock.close()
        except OSError:
            pass
        raise


class WebSocketClient:
    """Zero-dependency RFC 6455 WebSocket client over Python stdlib socket + ssl."""

    def __init__(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        connect_timeout: float = 10.0,
        trust_env: bool = False,
        proxy_url: str | None = None,
        ssl_context: ssl.SSLContext | None = None,
        max_message_bytes: int = _DEFAULT_MAX_MESSAGE_BYTES,
    ) -> None:
        self.url = url
        self.max_message_bytes = max(4096, int(max_message_bytes))
        self._write_lock = threading.Lock()
        self._read_lock = threading.Lock()
        self._read_buf = bytearray()
        self._read_pos = 0
        self._closed = False
        self._close_sent = False
        self.close_code: int | None = None
        self.close_reason: str = ""
        self.last_pong_monotonic: float = 0.0
        self.response_headers: dict[str, str] = {}

        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        if scheme not in {"ws", "wss"}:
            raise ValueError(f"WebSocket URL must use ws:// or wss:// scheme: {url!r}")
        if not parsed.hostname:
            raise ValueError(f"WebSocket URL is missing hostname: {url!r}")

        is_tls = scheme == "wss"
        host = parsed.hostname
        port = parsed.port or (443 if is_tls else 80)
        resource = parsed.path or "/"
        if parsed.query:
            resource = f"{resource}?{parsed.query}"

        effective_proxy = _select_proxy_url(
            is_tls=is_tls,
            target_host=host,
            target_port=port,
            explicit_proxy=proxy_url,
            trust_env=trust_env,
        )
        if effective_proxy:
            raw_sock = _open_proxy_tunnel(effective_proxy, host, port, connect_timeout)
        else:
            raw_sock = socket.create_connection((host, port), timeout=connect_timeout)
            _set_tcp_nodelay(raw_sock)

        sock: socket.socket = raw_sock
        try:
            if is_tls:
                ctx = ssl_context if ssl_context is not None else ssl.create_default_context()
                sock = ctx.wrap_socket(raw_sock, server_hostname=host)
            sock.settimeout(connect_timeout)
            self._sock = sock
            self._perform_handshake(
                host=host,
                port=port,
                is_tls=is_tls,
                resource=resource,
                extra_headers=headers or {},
            )
        except BaseException:
            self._closed = True
            try:
                sock.close()
            except OSError:
                pass
            raise

    @property
    def closed(self) -> bool:
        return self._closed

    def __enter__(self) -> "WebSocketClient":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def _perform_handshake(
        self,
        *,
        host: str,
        port: int,
        is_tls: bool,
        resource: str,
        extra_headers: dict[str, str],
    ) -> None:
        sec_key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1(f"{sec_key}{_WS_GUID}".encode("ascii")).digest()
        ).decode("ascii")

        request_headers: dict[str, str] = {
            "Host": _format_host_header(host, port, is_tls),
            "Upgrade": "websocket",
            "Connection": "Upgrade",
            "Sec-WebSocket-Key": sec_key,
            "Sec-WebSocket-Version": "13",
            "User-Agent": "AgentHubWorkerWS/1.0",
        }
        lower_to_key = {k.lower(): k for k in request_headers}
        for raw_k, raw_v in extra_headers.items():
            clean_k, clean_v = _sanitize_header_value(raw_k, raw_v)
            lower_k = clean_k.lower()
            if lower_k in {"upgrade", "connection", "sec-websocket-key", "sec-websocket-version"}:
                continue
            existing = lower_to_key.get(lower_k)
            if existing is not None:
                del request_headers[existing]
            request_headers[clean_k] = clean_v
            lower_to_key[lower_k] = clean_k

        lines = [f"GET {resource} HTTP/1.1"]
        for k, v in request_headers.items():
            lines.append(f"{k}: {v}")
        lines.append("")
        lines.append("")
        self._sock.sendall("\r\n".join(lines).encode("utf-8"))

        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            if len(buf) > _MAX_HANDSHAKE_BYTES:
                raise WebSocketHandshakeError("WebSocket response headers exceeded maximum size")
            chunk = self._sock.recv(4096)
            if not chunk:
                raise WebSocketHandshakeError("Server closed connection before completing WebSocket handshake")
            buf.extend(chunk)

        sep_index = buf.index(b"\r\n\r\n")
        raw_header_block = bytes(buf[:sep_index]).decode("iso-8859-1", errors="replace")
        trailing = buf[sep_index + 4 :]
        if trailing:
            self._read_buf.extend(trailing)

        header_lines = raw_header_block.split("\r\n")
        status_line = header_lines[0] if header_lines else ""
        status_parts = status_line.split(" ", 2)
        status_code = int(status_parts[1]) if len(status_parts) >= 2 and status_parts[1].isdigit() else 0
        if status_code != 101:
            raise WebSocketHandshakeError(
                f"Expected HTTP 101 Switching Protocols, got {status_line!r}",
                status_code=status_code or None,
            )

        parsed_headers: dict[str, str] = {}
        for line in header_lines[1:]:
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            lk = k.strip().lower()
            lv = v.strip()
            if lk in parsed_headers:
                parsed_headers[lk] = f"{parsed_headers[lk]}, {lv}"
            else:
                parsed_headers[lk] = lv
        self.response_headers = parsed_headers

        upgrade_val = parsed_headers.get("upgrade", "").lower()
        connection_val = parsed_headers.get("connection", "").lower()
        accept_val = parsed_headers.get("sec-websocket-accept", "").strip()
        if upgrade_val != "websocket":
            raise WebSocketHandshakeError(f"Invalid Upgrade header in 101 response: {upgrade_val!r}", status_code=101)
        if "upgrade" not in [token.strip() for token in connection_val.split(",")]:
            raise WebSocketHandshakeError(
                f"Invalid Connection header in 101 response: {connection_val!r}",
                status_code=101,
            )
        if accept_val != expected_accept:
            raise WebSocketHandshakeError("Sec-WebSocket-Accept SHA-1 digest mismatch", status_code=101)

    def _send_frame(self, opcode: int, payload: bytes | bytearray | memoryview, *, fin: bool = True) -> None:
        raw = payload if isinstance(payload, bytes) else bytes(payload)
        length = len(raw)
        if opcode >= 0x8 and (not fin or length > 125):
            raise ValueError("Control frame payload must be <= 125 bytes and unfragmented")

        first_byte = (0x80 if fin else 0x00) | (opcode & 0x0F)
        mask_key = os.urandom(4)
        header = bytearray([first_byte])
        if length < 126:
            header.append(0x80 | length)
        elif length <= 0xFFFF:
            header.append(0x80 | 126)
            header.extend(struct.pack(">H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack(">Q", length))
        header.extend(mask_key)
        masked_payload = _mask_bytes(raw, mask_key)

        with self._write_lock:
            if self._closed or (self._close_sent and opcode != OPCODE_CLOSE):
                raise WebSocketClosedError("WebSocket is closed")
            if opcode == OPCODE_CLOSE:
                self._close_sent = True
            self._sock.sendall(bytes(header) + masked_payload)

    def send_text(self, text: str) -> None:
        if not isinstance(text, str):
            raise TypeError("send_text expects a str")
        self._send_frame(OPCODE_TEXT, text.encode("utf-8"))

    def send_binary(self, data: bytes | bytearray | memoryview) -> None:
        self._send_frame(OPCODE_BINARY, data)

    def ping(self, payload: bytes = b"") -> None:
        self._send_frame(OPCODE_PING, payload)

    def pong(self, payload: bytes = b"") -> None:
        self._send_frame(OPCODE_PONG, payload)

    def _compact_read_buf(self) -> None:
        if self._read_pos > 0:
            if self._read_pos >= len(self._read_buf):
                self._read_buf.clear()
            elif self._read_pos >= 8192:
                del self._read_buf[: self._read_pos]
            else:
                return
            self._read_pos = 0

    def _buffered_len(self) -> int:
        return len(self._read_buf) - self._read_pos

    def _ensure_buffered(self, needed: int, deadline: float | None, *, started_frame: bool) -> None:
        while self._buffered_len() < needed:
            if self._closed:
                raise WebSocketClosedError("WebSocket is closed")
            if deadline is None:
                self._sock.settimeout(None)
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if not started_frame:
                        raise WebSocketTimeoutError("Timed out waiting for WebSocket frame")
                    # Once a frame header has begun on the wire, finish reading the frame cleanly
                    # so short poll timeouts never tear frame alignment.
                    remaining = 5.0
                self._sock.settimeout(remaining if not started_frame else max(remaining, 5.0))
            try:
                chunk = self._sock.recv(65536)
            except (TimeoutError, socket.timeout) as exc:
                if not started_frame:
                    raise WebSocketTimeoutError("Timed out waiting for WebSocket frame") from exc
                self._closed = True
                raise WebSocketProtocolError("Timed out mid-frame on WebSocket stream") from exc
            except OSError as exc:
                self._closed = True
                raise WebSocketClosedError(f"WebSocket transport closed: {exc}") from exc

            if not chunk:
                self._closed = True
                if not started_frame:
                    raise WebSocketClosedError("WebSocket EOF")
                raise WebSocketProtocolError("Unexpected EOF in middle of WebSocket frame")
            self._compact_read_buf()
            self._read_buf.extend(chunk)

    def _consume_bytes(self, count: int, deadline: float | None, *, started_frame: bool) -> bytes:
        self._ensure_buffered(count, deadline, started_frame=started_frame)
        start = self._read_pos
        end = start + count
        data = bytes(self._read_buf[start:end])
        self._read_pos = end
        self._compact_read_buf()
        return data

    def _read_single_frame(self, deadline: float | None, *, in_fragment: bool) -> tuple[bool, int, bytes]:
        # Wait for first byte using caller deadline; only once byte 0 arrives is a frame in progress.
        self._ensure_buffered(1, deadline, started_frame=in_fragment)
        head = self._consume_bytes(2, deadline, started_frame=True)
        b0, b1 = head[0], head[1]
        fin = bool(b0 & 0x80)
        rsv = (b0 >> 4) & 0x07
        opcode = b0 & 0x0F
        if rsv != 0:
            self._fail_protocol(1002, f"Unsupported non-zero RSV bits: {rsv}")
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        if opcode >= 0x8:
            if not fin:
                self._fail_protocol(1002, "Control frames must not be fragmented")
            if length > 125:
                self._fail_protocol(1002, "Control frame payload exceeds 125 bytes")

        if length == 126:
            length = struct.unpack(">H", self._consume_bytes(2, deadline, started_frame=True))[0]
        elif length == 127:
            length = struct.unpack(">Q", self._consume_bytes(8, deadline, started_frame=True))[0]

        if length > self.max_message_bytes:
            self._fail_protocol(1009, f"Frame payload {length} exceeds limit {self.max_message_bytes}")

        mask_key = self._consume_bytes(4, deadline, started_frame=True) if masked else b""
        payload = self._consume_bytes(length, deadline, started_frame=True) if length else b""
        if masked and payload:
            payload = _mask_bytes(payload, mask_key)
        return fin, opcode, payload

    def _fail_protocol(self, code: int, message: str) -> None:
        try:
            self.close(code=code, reason=message[:80])
        except Exception:
            pass
        raise WebSocketProtocolError(message)

    def recv(self, timeout: float | None = None) -> tuple[str, bytes | str]:
        """Receive next data or close message as ('text', str), ('binary', bytes), or ('close', str)."""
        deadline = None if timeout is None else (time.monotonic() + max(0.0, float(timeout)))
        with self._read_lock:
            if self._closed and self._buffered_len() == 0:
                return ("close", self.close_reason)

            frag_opcode: int | None = None
            fragments: list[bytes] = []
            total_bytes = 0

            while True:
                try:
                    fin, opcode, payload = self._read_single_frame(deadline, in_fragment=frag_opcode is not None)
                except WebSocketClosedError:
                    if frag_opcode is not None:
                        raise WebSocketProtocolError("WebSocket closed before fragmented message completed") from None
                    return ("close", self.close_reason)

                if opcode == OPCODE_PING:
                    try:
                        self.pong(payload)
                    except WebSocketError:
                        pass
                    continue

                if opcode == OPCODE_PONG:
                    self.last_pong_monotonic = time.monotonic()
                    continue

                if opcode == OPCODE_CLOSE:
                    code = 1005
                    reason = ""
                    if len(payload) == 1:
                        self._fail_protocol(1002, "Invalid 1-byte close frame payload")
                    elif len(payload) >= 2:
                        code = struct.unpack(">H", payload[:2])[0]
                        try:
                            reason = payload[2:].decode("utf-8")
                        except UnicodeDecodeError:
                            self._fail_protocol(1007, "Invalid UTF-8 in close reason")
                    self.close_code = code
                    self.close_reason = reason
                    try:
                        if not self._close_sent:
                            echo = struct.pack(">H", code) if len(payload) >= 2 else b""
                            self._send_frame(OPCODE_CLOSE, echo)
                    except WebSocketError:
                        pass
                    self._shutdown_socket()
                    return ("close", reason)

                if opcode in {OPCODE_TEXT, OPCODE_BINARY}:
                    if frag_opcode is not None:
                        self._fail_protocol(1002, "Received new data opcode before finishing fragmented message")
                    if fin:
                        if opcode == OPCODE_TEXT:
                            try:
                                return ("text", payload.decode("utf-8"))
                            except UnicodeDecodeError:
                                self._fail_protocol(1007, "Invalid UTF-8 in text frame")
                        return ("binary", payload)
                    frag_opcode = opcode
                    fragments = [payload]
                    total_bytes = len(payload)
                    continue

                if opcode == OPCODE_CONTINUATION:
                    if frag_opcode is None:
                        self._fail_protocol(1002, "Unexpected continuation frame without initial data frame")
                    total_bytes += len(payload)
                    if total_bytes > self.max_message_bytes:
                        self._fail_protocol(1009, f"Fragmented message exceeds {self.max_message_bytes} bytes")
                    fragments.append(payload)
                    if fin:
                        assembled = b"".join(fragments)
                        done_opcode = frag_opcode
                        frag_opcode = None
                        fragments = []
                        total_bytes = 0
                        if done_opcode == OPCODE_TEXT:
                            try:
                                return ("text", assembled.decode("utf-8"))
                            except UnicodeDecodeError:
                                self._fail_protocol(1007, "Invalid UTF-8 in fragmented text message")
                        return ("binary", assembled)
                    continue

                self._fail_protocol(1002, f"Unsupported WebSocket opcode: 0x{opcode:x}")

    def _shutdown_socket(self) -> None:
        self._closed = True
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass

    def close(self, code: int = 1000, reason: str = "") -> None:
        if self._closed:
            return
        reason_bytes = reason.encode("utf-8")[:123]
        close_payload = struct.pack(">H", int(code)) + reason_bytes
        try:
            if not self._close_sent:
                self._send_frame(OPCODE_CLOSE, close_payload)
        except OSError:
            pass
        finally:
            self._shutdown_socket()


def connect_websocket(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    connect_timeout: float = 10.0,
    trust_env: bool = False,
    proxy_url: str | None = None,
    ssl_context: ssl.SSLContext | None = None,
    max_message_bytes: int = _DEFAULT_MAX_MESSAGE_BYTES,
) -> WebSocketClient:
    return WebSocketClient(
        url,
        headers=headers,
        connect_timeout=connect_timeout,
        trust_env=trust_env,
        proxy_url=proxy_url,
        ssl_context=ssl_context,
        max_message_bytes=max_message_bytes,
    )
