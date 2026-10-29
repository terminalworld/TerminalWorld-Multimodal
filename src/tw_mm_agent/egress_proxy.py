"""An allow-list CONNECT proxy for a vendor harness that is a native binary.

The Node harnesses (Kimi Code, MiniMax Code) preload an egress guard into
the process. A native binary such as Grok Build cannot be preloaded, but it
routes HTTPS through ``HTTPS_PROXY`` (checked for ``grok`` 1.0.70: with the
variable set, every request it made, model and session-title calls alike,
arrived as a ``CONNECT``). The runtime therefore points the harness at this
proxy on the loopback interface: a ``CONNECT`` to an allowed ``host:port``
is spliced through unchanged (TLS stays end to end), anything else is
refused with 403 and logged (method and target only) as one JSON line.
"""

from __future__ import annotations

import json
import select
import socket
import threading
import time
from pathlib import Path


_BUFFER_BYTES = 256 * 1024
_HEADER_LIMIT_BYTES = 64 * 1024
_CONNECT_TIMEOUT_SECONDS = 30.0


class EgressProxy:
    """A loopback proxy that lets only ``CONNECT`` to allowed targets through."""

    def __init__(self, allowed: set[tuple[str, int]], log_path: Path) -> None:
        self.allowed = {(host.lower(), port) for host, port in allowed}
        self.log_path = log_path
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(64)
        self.port = self._server.getsockname()[1]
        self._lock = threading.Lock()
        self._closed = False
        self.connections = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> "EgressProxy":
        threading.Thread(target=self._accept_loop, daemon=True).start()
        return self

    def close(self) -> None:
        self._closed = True
        try:
            self._server.close()
        except OSError:
            pass

    def _log(self, method: str, target: str) -> None:
        with self._lock, self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"timestamp": time.time(), "method": method, "url": target}) + "\n")

    def _accept_loop(self) -> None:
        while not self._closed:
            try:
                client, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _handle(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = client.recv(4096)
                if not chunk:
                    return
                head += chunk
                if len(head) > _HEADER_LIMIT_BYTES:
                    return
            header, _, rest = head.partition(b"\r\n\r\n")
            request_line = header.split(b"\r\n", 1)[0].decode("latin-1")
            parts = request_line.split(" ")
            method = parts[0].upper() if parts else ""
            target = parts[1] if len(parts) > 1 else ""
            host, _, port_text = target.rpartition(":")
            allowed = (
                method == "CONNECT"
                and port_text.isdigit()
                and (host.strip("[]").lower(), int(port_text)) in self.allowed
            )
            if not allowed:
                self._log(method, target)
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            try:
                upstream = socket.create_connection(
                    (host.strip("[]"), int(port_text)), timeout=_CONNECT_TIMEOUT_SECONDS
                )
            except OSError:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            upstream.settimeout(None)
            with self._lock:
                self.connections += 1
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if rest:
                upstream.sendall(rest)
            self._splice(client, upstream)
        except OSError:
            pass
        finally:
            for sock in (client, upstream):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

    @staticmethod
    def _splice(a: socket.socket, b: socket.socket) -> None:
        peers = {a: b, b: a}
        while True:
            readable, _, _ = select.select(list(peers), [], [])
            for sock in readable:
                data = sock.recv(_BUFFER_BYTES)
                if not data:
                    return
                peers[sock].sendall(data)


def blocked_egress(path: Path) -> dict[str, object]:
    """The refused targets an episode's proxy logged."""
    try:
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, json.JSONDecodeError):
        return {"count": 0, "targets": []}
    targets = sorted({f"{row.get('method')} {row.get('url')}" for row in rows})
    return {"count": len(rows), "targets": targets}
