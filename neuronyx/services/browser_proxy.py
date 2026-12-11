"""Forward proxy for the built-in browser's Chromium: the only way its pages reach the network.

Chromium is started with every browser context pointed at its OWN listening port here (so each request is known to
come from one tab) and with ``<-loopback>`` in the bypass list, so even ``localhost`` goes through the proxy. For each
CONNECT tunnel (https, wss) and each plain-HTTP request (absolute URI) the proxy:

1. asks the ad blocker whether the host is an ad / tracker host for that tab's site (never fetched, only counted);
2. applies the SAME address rules as every reader-mode fetch (``browser.check_host``): it resolves the name itself,
   EVERY address must be public (no loopback / private / link-local / metadata / reserved / odd numeric hosts; the
   exact ip:port test allowlist only in the test environment);
3. connects to the address it checked - never to a name - so DNS rebinding cannot switch it afterwards, and checks
   the socket's real peer once more.

The ad blocker can only refuse more; it can never allow an address the rules refuse. Requests that are not CONNECT or
absolute-URI http:// are refused. No regex.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from . import browser

log = logging.getLogger("neuronyx.browser.proxy")

HEAD_MAX = 32 * 1024
CONNECT_TIMEOUT = 15.0
IDLE_TIMEOUT = 300.0  # an idle tunnel is closed after 5 minutes
MAX_CONNECTIONS = 256  # per context
HOP_BY_HOP = {"connection", "keep-alive", "proxy-connection", "proxy-authorization", "proxy-authenticate", "te", "trailer", "upgrade"}

# (context key, host, port) -> a reason to refuse (the ad blocker), or None
AdCheck = Callable[[str, str, int], str | None]
Report = Callable[[str, dict], None]


@dataclass
class Listener:
    key: str
    server: asyncio.base_events.Server
    port: int
    connections: set[asyncio.Task] = field(default_factory=set)


def _split_host_port(target: str, default: int) -> tuple[str, int]:
    """'host:port', '[v6]:port' or 'host' -> (host, port); ValueError when malformed."""
    target = target.strip()
    if target.startswith("["):
        close = target.find("]")
        if close < 0:
            raise ValueError("bad IPv6 literal")
        host, rest = target[1:close], target[close + 1:]
        port = int(rest[1:]) if rest.startswith(":") else default
    elif target.count(":") == 1:
        host, _, number = target.partition(":")
        port = int(number)
    elif ":" in target:
        raise ValueError("an IPv6 address needs [brackets]")
    else:
        host, port = target, default
    if not host or not 0 < port < 65536:
        raise ValueError("bad host or port")
    return host, port


def _parse_head(head: bytes) -> tuple[str, str, str, list[tuple[str, str]]]:
    text = head.decode("latin-1")
    lines = text.split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
        raise ValueError("not an HTTP/1.x request")
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        if not line:
            continue
        name, colon, value = line.partition(":")
        if not colon or not name or name != name.strip():
            raise ValueError("malformed header")
        headers.append((name, value.strip()))
    return parts[0].upper(), parts[1], parts[2], headers


def _refusal(status: int, reason: str, *, body: bool) -> bytes:
    phrase = {403: "Forbidden", 400: "Bad Request", 502: "Bad Gateway", 501: "Not Implemented", 504: "Gateway Timeout"}.get(status, "Error")
    if not body:
        return f"HTTP/1.1 {status} {phrase}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode("latin-1")
    safe = reason.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    page = (f"<!doctype html><meta charset=utf-8><title>blocked</title><body style='font-family:sans-serif;padding:2em'>"
            f"<h1>NEURONYX blocked this request</h1><p>{safe}</p></body>").encode("utf-8")
    return (f"HTTP/1.1 {status} {phrase}\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: {len(page)}\r\n"
            "Cache-Control: no-store\r\nConnection: close\r\n\r\n").encode("latin-1") + page


async def _read_head(reader: asyncio.StreamReader) -> tuple[bytes, bytes]:
    """The request head (without the blank line) and any bytes the client already sent after it."""
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = await reader.read(4096)
        if not chunk:
            raise ConnectionError("closed before the request head")
        data += chunk
        if len(data) > HEAD_MAX:
            raise ValueError("request head too large")
    end = data.index(b"\r\n\r\n")
    return bytes(data[:end]), bytes(data[end + 4:])


async def _pipe(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await asyncio.wait_for(source.read(65536), IDLE_TIMEOUT)
            if not chunk:
                break
            sink.write(chunk)
            await sink.drain()
    except (asyncio.TimeoutError, ConnectionError, OSError):
        pass
    finally:
        with contextlib.suppress(Exception):
            if sink.can_write_eof():
                sink.write_eof()


class Proxy:
    """One asyncio forward proxy with a listening port per browser context."""

    def __init__(self, ad_check: AdCheck, report: Report) -> None:
        self.ad_check = ad_check
        self.report = report
        self.listeners: dict[str, Listener] = {}

    async def listen(self, key: str) -> int:
        if key in self.listeners:
            return self.listeners[key].port

        async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            listener = self.listeners.get(key)
            if listener is None or len(listener.connections) >= MAX_CONNECTIONS:
                writer.close()
                return
            task = asyncio.current_task()
            listener.connections.add(task)
            try:
                await self._handle(key, reader, writer)
            finally:
                listener.connections.discard(task)
                with contextlib.suppress(Exception):
                    writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        self.listeners[key] = Listener(key, server, port)
        return port

    async def close(self, key: str) -> None:
        listener = self.listeners.pop(key, None)
        if listener is None:
            return
        listener.server.close()
        for task in list(listener.connections):
            task.cancel()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(listener.server.wait_closed(), 2)

    async def close_all(self) -> None:
        for key in list(self.listeners):
            await self.close(key)

    async def _connect(self, key: str, host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        reason = self.ad_check(key, host, port)
        if reason:
            self.report(key, {"kind": "adblock", "host": host, "reason": reason})
            raise browser.BrowseError(f"blocked by the ad blocker ({reason})", 403, "adblock")
        try:
            host, ips = await browser.check_host(host, port)
        except browser.BrowseError as exc:
            if exc.kind == "blocked":
                self.report(key, {"kind": "blocked", "host": host, "reason": str(exc)})
            raise
        last: Exception | None = None
        for ip in ips:  # every one of them passed the rules; connect to the CHECKED address (no second lookup)
            try:
                reader, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), CONNECT_TIMEOUT)
            except (OSError, asyncio.TimeoutError) as exc:
                last = exc
                continue
            peer = writer.get_extra_info("peername")
            ok, why = browser.ip_allowed(str(peer[0]), int(peer[1])) if peer else (False, "an unknown peer")
            if not ok:
                writer.close()
                self.report(key, {"kind": "blocked", "host": host, "reason": f"the connection went to {why}"})
                raise browser.BrowseError(f"blocked: the connection went to {why}", 403, "blocked")
            return reader, writer
        raise browser.BrowseError(f"could not connect to {host} ({type(last).__name__ if last else 'no address'})", 502, "network")

    async def _handle(self, key: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head, early = await asyncio.wait_for(_read_head(reader), CONNECT_TIMEOUT)
        except (asyncio.TimeoutError, ConnectionError, ValueError, OSError):
            return
        try:
            method, target, _version, headers = _parse_head(head)
        except ValueError:
            writer.write(_refusal(400, "malformed request", body=False))
            return
        if method == "CONNECT":
            await self._tunnel(key, target, early, reader, writer)
        elif target.lower().startswith("http://"):
            await self._forward(key, method, target, headers, early, reader, writer)
        else:  # origin-form requests (someone talking to the proxy directly), https:// absolute URIs, ftp:// ...
            writer.write(_refusal(501, "only CONNECT and http:// requests go through this proxy", body=True))
            await writer.drain()

    async def _tunnel(self, key: str, target: str, early: bytes, reader, writer) -> None:
        try:
            host, port = _split_host_port(target, 443)
            upstream_reader, upstream = await self._connect(key, host, port)
        except ValueError:
            writer.write(_refusal(400, "bad CONNECT target", body=False))
            await writer.drain()
            return
        except browser.BrowseError as exc:
            writer.write(_refusal(exc.status if exc.status in (403, 502) else 502, str(exc), body=False))
            await writer.drain()
            return
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        if early:
            upstream.write(early)
        await asyncio.gather(_pipe(reader, upstream), _pipe(upstream_reader, writer))
        with contextlib.suppress(Exception):
            upstream.close()

    async def _forward(self, key: str, method: str, target: str, headers: list[tuple[str, str]], early: bytes, reader, writer) -> None:
        parts = urlsplit(target)
        try:
            host, port = parts.hostname or "", parts.port or 80
        except ValueError:
            writer.write(_refusal(400, "bad port", body=True))
            return
        if parts.username is not None or parts.password is not None:
            writer.write(_refusal(403, "addresses with a user name or password are not opened", body=True))
            return
        lower = {name.lower(): value for name, value in headers}
        if "chunked" in lower.get("transfer-encoding", "").lower():
            writer.write(_refusal(501, "chunked request bodies are not supported", body=True))
            return
        try:
            length = int(lower.get("content-length", "0") or "0")
        except ValueError:
            writer.write(_refusal(400, "bad content-length", body=True))
            return
        try:
            upstream_reader, upstream = await self._connect(key, host, port)
        except browser.BrowseError as exc:
            writer.write(_refusal(exc.status if exc.status in (403, 502) else 502, str(exc), body=True))
            await writer.drain()
            return
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        lines = [f"{method} {path} HTTP/1.1"]
        lines += [f"{name}: {value}" for name, value in headers if name.lower() not in HOP_BY_HOP]
        lines.append("Connection: close")  # one request per upstream connection: a reused socket can never switch hosts
        upstream.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        body = early[:length]
        upstream.write(body)
        remaining = length - len(body)
        try:
            while remaining > 0:
                chunk = await asyncio.wait_for(reader.read(min(65536, remaining)), IDLE_TIMEOUT)
                if not chunk:
                    break
                upstream.write(chunk)
                remaining -= len(chunk)
            await upstream.drain()
        except (asyncio.TimeoutError, ConnectionError, OSError):
            upstream.close()
            return
        await _pipe(upstream_reader, writer)  # the response, until the server closes
        with contextlib.suppress(Exception):
            upstream.close()
