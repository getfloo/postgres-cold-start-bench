#!/usr/bin/env python3
"""Time each phase of a new Postgres connection (TCP, SSLRequest, TLS, startup, SCRAM, query). Stdlib only.

Reads the database URL from a file (never the command line, never printed).
Each op is one JSON line on stdout and in --out, with UTC times to match the host's journal.

  warm  --rounds N              new connection + SELECT 1, back to back
  cold  --rounds N --idle S     no connection for S seconds, then new connection + SELECT 1,
                                then one more at once (the warm reference of that round)
  held  --rounds N --idle S     one connection kept open: SELECT 1, quiet for S seconds,
                                SELECT 1 (the take-up), SELECT 1 again (warm reference)
  sweep --idles 55,62,64,...    held, once for each idle, to find where a pause lands

Phases of a new connection (ms): tcp, sslreq (SSLRequest to 'S'), tls, first (startup message
to the server's first byte: the wake is here), auth (SCRAM to ReadyForQuery), query (SELECT 1).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import socket
import ssl
import struct
import sys
import time
import urllib.parse

SSL_REQUEST = struct.pack("!II", 8, 80877103)


def ms(a: float, b: float) -> float:
    return round((b - a) * 1000, 1)


class Connection:
    def __init__(self, url: str) -> None:
        parts = urllib.parse.urlparse(url)
        self.host, self.port = parts.hostname, parts.port or 5432
        self.user = urllib.parse.unquote(parts.username or "")
        self.password = urllib.parse.unquote(parts.password or "")
        self.database = parts.path.lstrip("/") or self.user
        self.address = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)[0][4]
        self.sock: ssl.SSLSocket | None = None
        self._buffer = b""

    def open(self) -> dict[str, float]:
        """Connect and log in. Return each phase's milliseconds."""
        t0 = time.perf_counter()
        raw = socket.create_connection(self.address[:2], timeout=90)
        raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        t1 = time.perf_counter()
        raw.sendall(SSL_REQUEST)
        if raw.recv(1) != b"S":
            raise ConnectionError("the server took no TLS")
        t2 = time.perf_counter()
        context = ssl.create_default_context()
        if os.environ.get("PGPHASE_INSECURE"):  # a local test server's self-signed certificate
            context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
        self.sock = context.wrap_socket(raw, server_hostname=self.host)
        self._buffer = b""
        t3 = time.perf_counter()
        fields = b"user\0" + self.user.encode() + b"\0database\0" + self.database.encode() + b"\0\0"
        self.sock.sendall(struct.pack("!II", 8 + len(fields), 196608) + fields)
        kind, body = self._message()
        t4 = time.perf_counter()
        self._login(kind, body)
        t5 = time.perf_counter()
        return {
            "tcp": ms(t0, t1),
            "sslreq": ms(t1, t2),
            "tls": ms(t2, t3),
            "first": ms(t3, t4),
            "auth": ms(t4, t5),
        }

    def query(self, sql: str = "SELECT 1") -> float:
        """Run one simple query to its ReadyForQuery. Return its milliseconds."""
        assert self.sock is not None
        t0 = time.perf_counter()
        text = sql.encode() + b"\0"
        self.sock.sendall(b"Q" + struct.pack("!I", 4 + len(text)) + text)
        while True:
            kind, body = self._message()
            if kind == b"E":
                raise RuntimeError(_error(body))
            if kind == b"Z":
                return ms(t0, time.perf_counter())

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.sendall(b"X" + struct.pack("!I", 4))
            except OSError:
                pass
            self.sock.close()
            self.sock = None

    def _login(self, kind: bytes, body: bytes) -> None:
        if kind == b"E":
            raise RuntimeError(_error(body))
        if kind != b"R" or struct.unpack("!I", body[:4])[0] != 10:
            raise RuntimeError("the server asked for no SCRAM login")
        nonce = base64.b64encode(os.urandom(18)).decode()
        first_bare = f"n=,r={nonce}"
        initial = ("n,," + first_bare).encode()
        self._send(b"p", b"SCRAM-SHA-256\0" + struct.pack("!I", len(initial)) + initial)
        kind, body = self._message()
        if kind == b"E":
            raise RuntimeError(_error(body))
        server_first = body[4:].decode()
        got = dict(item.split("=", 1) for item in server_first.split(","))
        salted = hashlib.pbkdf2_hmac(
            "sha256", self.password.encode(), base64.b64decode(got["s"]), int(got["i"])
        )
        client_key = hmac.digest(salted, b"Client Key", "sha256")
        stored = hashlib.sha256(client_key).digest()
        final_bare = f"c=biws,r={got['r']}"
        message = f"{first_bare},{server_first},{final_bare}".encode()
        signature = hmac.digest(stored, message, "sha256")
        proof = base64.b64encode(bytes(a ^ b for a, b in zip(client_key, signature))).decode()
        self._send(b"p", f"{final_bare},p={proof}".encode())
        while True:
            kind, body = self._message()
            if kind == b"E":
                raise RuntimeError(_error(body))
            if kind == b"Z":
                return

    def _send(self, kind: bytes, body: bytes) -> None:
        assert self.sock is not None
        self.sock.sendall(kind + struct.pack("!I", 4 + len(body)) + body)

    def _message(self) -> tuple[bytes, bytes]:
        head = self._exactly(5)
        return head[:1], self._exactly(struct.unpack("!I", head[1:])[0] - 4)

    def _exactly(self, count: int) -> bytes:
        assert self.sock is not None
        while len(self._buffer) < count:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("the server closed the connection")
            self._buffer += chunk
        got, self._buffer = self._buffer[:count], self._buffer[count:]
        return got


def _error(body: bytes) -> str:
    fields = {part[:1]: part[1:].decode(errors="replace") for part in body.split(b"\0") if part}
    return f"{fields.get(b'C', '?')}: {fields.get(b'M', '?')}"


class Log:
    def __init__(self, path: str | None, label: str) -> None:
        self._out = open(path, "a") if path else None  # noqa: SIM115 - open for the run
        self._label = label

    def write(self, op: str, **facts: object) -> None:
        line = {
            "utc": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".{int(time.time() % 1 * 1000):03d}Z",
            "db": self._label,
            "op": op,
            **facts,
        }
        text = json.dumps(line)
        print(text, flush=True)
        if self._out:
            self._out.write(text + "\n")
            self._out.flush()


def fresh(url: str) -> dict[str, object]:
    """One new connection and one SELECT 1: its phases, or its error."""
    connection = Connection(url)
    started = time.perf_counter()
    try:
        phases = connection.open()
        phases["query"] = connection.query()
        phases["total"] = ms(started, time.perf_counter())
        return phases
    except Exception as error:  # every failure is a data point
        return {"error": f"{type(error).__name__}: {error}"[:300], "total": ms(started, time.perf_counter())}
    finally:
        connection.close()


def warm(url: str, log: Log, rounds: int) -> None:
    for round_ in range(rounds):
        log.write("warm", round=round_, **fresh(url))


def cold(url: str, log: Log, rounds: int, idle: float) -> None:
    log.write("prime", **fresh(url))
    for round_ in range(rounds):
        time.sleep(idle)
        log.write("cold", round=round_, idle=idle, **fresh(url))
        log.write("cold-after", round=round_, **fresh(url))


def held(url: str, log: Log, idles: list[float]) -> None:
    connection = Connection(url)
    log.write("held-open", **connection.open())
    try:
        log.write("held-prime", query=connection.query())
        for round_, idle in enumerate(idles):
            time.sleep(idle)
            try:
                took = connection.query()
            except Exception as error:
                log.write("held", round=round_, idle=idle, error=f"{type(error).__name__}: {error}"[:300])
                connection.close()
                connection = Connection(url)
                log.write("held-reopen", **connection.open())
                continue
            log.write("held", round=round_, idle=idle, query=took)
            log.write("held-after", round=round_, query=connection.query())
    finally:
        connection.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["warm", "cold", "held", "sweep"])
    parser.add_argument("--url-file", required=True, help="a file holding only the database URL")
    parser.add_argument("--label", default="db")
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--idle", type=float, default=100.0)
    parser.add_argument("--idles", default="")
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    with open(args.url_file) as source:
        url = source.read().strip()
    log = Log(args.out, args.label)
    if args.mode == "warm":
        warm(url, log, args.rounds)
    elif args.mode == "cold":
        cold(url, log, args.rounds, args.idle)
    elif args.mode == "held":
        held(url, log, [args.idle] * args.rounds)
    else:
        held(url, log, [float(each) for each in args.idles.split(",") if each])


if __name__ == "__main__":
    sys.exit(main())
