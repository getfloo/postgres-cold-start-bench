#!/usr/bin/env python3
"""First-query latency bench: floo Postgres (hybrid) vs Neon. Stdlib only.

Uses pgphase.py's Connection (a hand-rolled TLS + SCRAM client that times each phase).
Reads the database URL from a file (never the command line, never printed or logged).

Every try is: resolve DNS (timed, reported apart), open a new TLS connection, log in,
SELECT 1. `total` = tcp + sslreq + tls + first + auth + query, with DNS excluded.
After the timed SELECT 1, one more untimed query reads pg_postmaster_start_time():
on Neon a changed start time proves the compute was restarted (it had suspended).

Modes:
  once                       one try, one JSON line (the sandbox client runs this)
  warm  --tries N --gap S    tries S seconds apart (after one untimed prime)
  cold  --tries N --idle S   close everything, idle S, check state, try
  held  --tries N --idle S   open, SELECT 1, idle S, check state, SELECT 1 on the same conn

--client sandbox:<id> runs each try inside that floo sandbox via `floo sandboxes exec`,
while the idle, the state check and the logging stay here.
Hybrid state comes from `floo sandboxes list` (the database's own sandbox, by app id + name).
"""

from __future__ import annotations

import argparse
import json
import os
import struct
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)  # pgphase.py sits beside it
from pgphase import Connection, ms  # noqa: E402


def utc() -> str:
    now = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now % 1 * 1000):03d}Z"


def one_try(url: str) -> dict:
    """DNS, then a new connection + SELECT 1, then the postmaster start time (untimed)."""
    started = time.perf_counter()
    try:
        connection = Connection(url)  # getaddrinfo happens here
    except Exception as error:
        return {"error": f"dns: {type(error).__name__}: {error}"[:300]}
    out: dict = {"dns": ms(started, time.perf_counter()), "addr": connection.address[0]}
    t0 = time.perf_counter()
    try:
        out.update(connection.open())
        out["query"] = connection.query()
        out["total"] = ms(t0, time.perf_counter())
        out["postmaster"] = scalar(connection, "SELECT pg_postmaster_start_time()::text")
    except Exception as error:
        out["error"] = f"{type(error).__name__}: {error}"[:300]
        out["total_failed"] = ms(t0, time.perf_counter())
    finally:
        connection.close()
    return out


def scalar(connection: Connection, sql: str) -> str | None:
    """The first column of the first row of a simple query."""
    text = sql.encode() + b"\0"
    connection.sock.sendall(b"Q" + struct.pack("!I", 4 + len(text)) + text)
    value = None
    while True:
        kind, body = connection._message()
        if kind == b"D" and value is None:
            size = int.from_bytes(body[2:6], "big", signed=True)
            value = None if size < 0 else body[6 : 6 + size].decode()
        elif kind == b"E":
            raise RuntimeError(body[:200])
        elif kind == b"Z":
            return value


class Bench:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.url = open(args.url_file).read().strip() if args.url_file else None
        self.out = open(args.out, "a")  # noqa: SIM115
        self.last_postmaster: str | None = None

    def log(self, case: str, **facts: object) -> dict:
        row = {
            "utc": utc(),
            "client": self.args.client.split(":")[0],
            "engine": self.args.engine,
            "instance": self.args.instance,
            "case": case,
            **facts,
        }
        line = json.dumps(row)
        print(line, flush=True)
        self.out.write(line + "\n")
        self.out.flush()
        return row

    # --- one try, here or in the sandbox ---
    def attempt(self) -> dict:
        if not self.args.client.startswith("sandbox:"):
            return one_try(self.url)
        sandbox = self.args.client.split(":", 1)[1]
        command = ["floo", "sandboxes", "exec", sandbox, "--", "python3", "/work/bench.py", "once",
                   "--url-file", self.args.remote_url_file]
        done = subprocess.run(command, capture_output=True, text=True, timeout=300)
        for line in done.stdout.splitlines()[::-1]:
            if line.startswith("{"):
                return json.loads(line)
        return {"error": f"exec rc={done.returncode}: {(done.stderr or done.stdout)[-300:]}"}

    # --- state ---
    def hybrid_state(self) -> str | None:
        if self.args.engine != "hybrid":
            return None
        done = subprocess.run(["floo", "sandboxes", "list", "--json"], capture_output=True, text=True, timeout=60)
        try:
            boxes = json.loads(done.stdout)["data"]["sandboxes"]
        except Exception:
            return f"unreadable: {done.stdout[-120:]}{done.stderr[-120:]}"
        prefix = f"pg-{self.args.instance}-{self.args.service}-"
        mine = [b for b in boxes if b["app_id"] == self.args.app_id and (b["name"] or "").startswith(prefix)]
        if len(mine) != 1:
            return f"unreadable: {len(mine)} matches for {prefix}"
        return mine[0]["state"]

    def coldness(self, state: str | None, result: dict) -> bool | None:
        """Hybrid: the database's sandbox was paused/idle. Neon: the postmaster restarted."""
        postmaster = result.get("postmaster")
        if self.args.engine == "hybrid":
            return state in ("paused", "idle")
        if postmaster is None or self.last_postmaster is None:
            return None
        return postmaster != self.last_postmaster

    def remember(self, result: dict) -> None:
        if result.get("postmaster"):
            self.last_postmaster = result["postmaster"]

    def idle(self, seconds: float) -> dict:
        wall, mono = time.time(), time.monotonic()
        time.sleep(seconds)
        return {"idle_wall": round(time.time() - wall, 1), "idle_mono": round(time.monotonic() - mono, 1)}

    # --- modes ---
    def warm(self) -> None:
        prime = self.attempt()
        self.remember(prime)
        self.log("warm-prime", **prime)
        for n in range(self.args.tries):
            time.sleep(self.args.gap)
            result = self.attempt()
            self.remember(result)
            self.log("warm", try_=n, **result)

    def cold(self) -> None:
        prime = self.attempt()
        self.remember(prime)
        self.log(f"{self.args.case}-prime", **prime)
        for n in range(self.args.tries):
            idled = self.idle(self.args.idle)
            state = self.hybrid_state()
            result = self.attempt()
            cold = self.coldness(state, result)
            self.remember(result)
            self.log(self.args.case, try_=n, idle=self.args.idle, state_before=state, cold=cold, **idled, **result)

    def held(self) -> None:
        for n in range(self.args.tries):
            connection = Connection(self.url)
            try:
                phases = connection.open()
                phases["query"] = connection.query()
                before = scalar(connection, "SELECT pg_postmaster_start_time()::text")
            except Exception as error:
                self.log("held-open", try_=n, error=f"{type(error).__name__}: {error}"[:300])
                connection.close()
                time.sleep(5)
                continue
            idled = self.idle(self.args.idle)
            state = self.hybrid_state()
            row: dict = {"try_": n, "idle": self.args.idle, "state_before": state, **idled}
            try:
                row["query"] = connection.query()
                row["postmaster_same"] = scalar(connection, "SELECT pg_postmaster_start_time()::text") == before
                row["dropped"] = False
                row["query_after"] = connection.query()
            except Exception as error:
                row["dropped"] = True
                row["error"] = f"{type(error).__name__}: {error}"[:300]
            finally:
                connection.close()
            row["cold"] = state in ("paused", "idle") if self.args.engine == "hybrid" else None
            self.log("held", **row)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["once", "warm", "cold", "held"])
    parser.add_argument("--url-file")
    parser.add_argument("--remote-url-file", help="the URL file's path inside the sandbox")
    parser.add_argument("--engine", choices=["hybrid", "neon"])
    parser.add_argument("--instance", choices=["prod", "dev"], help="the app env whose database this is")
    parser.add_argument("--service", default="", help="the managed service name (hybrid state lookup)")
    parser.add_argument("--app-id", default="")
    parser.add_argument("--client", default="laptop", help="laptop or sandbox:<id>")
    parser.add_argument("--case", default="cold", help="label for cold mode: cold-short or long")
    parser.add_argument("--tries", type=int, default=10)
    parser.add_argument("--gap", type=float, default=2.0)
    parser.add_argument("--idle", type=float, default=90.0)
    parser.add_argument("--out", default="results.jsonl")
    args = parser.parse_args()
    if args.mode == "once":
        print(json.dumps(one_try(open(args.url_file).read().strip())), flush=True)
        return
    bench = Bench(args)
    getattr(bench, args.mode)()


if __name__ == "__main__":
    main()
