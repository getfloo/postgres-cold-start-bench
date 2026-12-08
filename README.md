# postgres-cold-start-bench

How long the first query takes on a Postgres that has gone to sleep: floo Postgres (hybrid engine) vs Neon, measured 2026-12-07/08. Raw data: [`results.jsonl`](results.jsonl). Code: [`pgphase.py`](pgphase.py) (phase-timed TLS + SCRAM client, stdlib only), [`bench.py`](bench.py) (cases), [`summarize.py`](summarize.py) (tables), [`run.sh`](run.sh) (how the run was driven).

Run 2026-12-07 23:29Z to 2026-12-08 03:00Z, on the floo production platform, US East.

## Results (ms, new TLS connection + SCRAM login + `SELECT 1`, DNS excluded)

| client | engine | case | n kept | dropped (not cold) | errors | p50 | p95 | min | max |
|---|---|---|---|---|---|---|---|---|---|
| laptop | hybrid | warm | 30 | 0 | 0 | 244 | 341 | 210 | 393 |
| laptop | neon | warm | 30 | 0 | 0 | 199 | 338 | 172 | 379 |
| laptop | hybrid | cold-short | 20 | 0 | 0 | 438 | 488 | 395 | 492 |
| laptop | neon | cold-short | 20 | 0 | 0 | 793 | 1909 | 715 | 2048 |
| laptop | hybrid | long | 5 | 0 | 0 | 489 | 785 | 419 | 785 |
| laptop | neon | long | 5 | 0 | 0 | 1241 | 1484 | 809 | 1484 |
| laptop | hybrid | held | 10 | 0 | 0 | 171 | 205 | 160 | 205 |
| laptop | neon | held | 0 | 0 | 9 | - | - | - | - |
| sandbox | hybrid | warm | 10 | 0 | 0 | 54 | 68 | 44 | 68 |
| sandbox | neon | warm | 10 | 0 | 0 | 43 | 59 | 35 | 59 |
| sandbox | hybrid | cold-short | 10 | 0 | 0 | 256 | 310 | 245 | 310 |
| sandbox | neon | cold-short | 10 | 0 | 0 | 667 | 1142 | 589 | 1142 |

Median phase breakdown (ms; DNS shown apart, not in totals):

| client | engine | case | dns | tcp | sslreq | tls | first | auth | query |
|---|---|---|---|---|---|---|---|---|---|
| laptop | hybrid | warm | 2.5 | 27 | 29 | 70 | 34 | 54 | 24 |
| laptop | neon | warm | 3.0 | 29 | 28 | 34 | 23 | 52 | 23 |
| laptop | hybrid | cold-short | 30.0 | 31 | 31 | 72 | 196 | 69 | 27 |
| laptop | neon | cold-short | 26.6 | 34 | 34 | 45 | 27 | 612 | 32 |
| laptop | hybrid | long | 29.3 | 33 | 33 | 74 | 217 | 64 | 31 |
| laptop | neon | long | 93.7 | 31 | 29 | 43 | 30 | 1096 | 24 |
| sandbox | hybrid | warm | 52.6 | 1 | 6 | 21 | 10 | 9 | 3 |
| sandbox | neon | warm | 32.7 | 4 | 2 | 12 | 6 | 16 | 4 |
| sandbox | hybrid | cold-short | 37.3 | 3 | 6 | 38 | 175 | 23 | 8 |
| sandbox | neon | cold-short | 37.2 | 6 | 2 | 28 | 5 | 604 | 6 |

Held connection detail:

- hybrid: 10 tries, 0 dropped, postmaster unchanged on 10, states before: ['paused']
- neon: 10 tries, 9 dropped, postmaster unchanged on 1, states before: ['None']

Neon held: 9 of 10 connections were dropped when the compute suspended. The 10th saw no suspend (same postmaster), so it measures nothing and is excluded.

## What it says

- **Warm, Neon is a little faster.** New connection p50: laptop 199 vs 244 ms; in-region 43 vs 54 ms. Most of the gap is the TLS handshake on floo's Postgres door: laptop 70 vs 34 ms, in-region 21 vs 12 ms.
- **Cold, hybrid is faster, with a much tighter tail.** Idle before each try was 90 s for hybrid and 6 min for Neon.
  - Laptop: p50 438 vs 793 ms (1.8x), p95 488 vs 1,909 ms.
  - In-region: p50 256 vs 667 ms (2.6x), p95 310 vs 1,142 ms.
- **After 30 min idle:** laptop p50 489 vs 1,241 ms (2.5x, n=5 each).
- **Wake cost**, as each engine's wake phase minus its warm median:
  - Hybrid wakes in the startup message ("first" 196 vs 34 ms, about +160 ms).
  - Neon wakes during login ("auth" 612 vs 52 ms, about +560 ms).
- **Held connections survive sleep on hybrid, not on Neon's direct endpoint.**
  - Hybrid: 10 of 10 connections idled 90 s while the database showed `paused`, and the next query on the same connection answered in 171 ms p50 from the laptop.
  - Neon: 9 of 10 connections idled 6 min were killed at suspend (`57P01 terminating connection due to administrator command`).
  - Neon's pooler endpoint was not tested.
- **Trade-off.** Hybrid sleeps much sooner. floo shows it `paused` 10–15 s after the last query, and the docs say "about a minute". Neon sleeps after 5 min. So more of an app's queries can hit a hybrid wake, but each wake costs about a third of Neon's.
  - Hybrid wake cost after idles under 90 s was not measured.
  - Neon can avoid wakes entirely with an always-on compute. Hybrid has no `keep_warm`.

## Method

- **Databases.** One managed Postgres service per engine, in one floo app. Both of the app's envs (dev, prod) were used as two independent databases per engine, tagged `instance` in results.jsonl.
  - prod-env databases: warm, cold-short, held. dev-env databases: long pause, then the in-region runs.
  - Hybrid: Postgres 17 in a floo sandbox (1 vCPU, 512 MiB) on a GCP us-east4 host. Reached at `db.getfloo.com:5432` through a Google TCP proxy load balancer; floo's door terminates TLS on the host.
  - Neon: floo's default Neon compute (autoscaling up to 0.25 CU, 5-min suspend), AWS us-east-1. Direct endpoint, not `-pooler`, with a separate endpoint for dev and prod.
- **Client.** A stdlib Python client (pgphase.py, bench.py) times each phase:
  - tcp, then SSLRequest, then TLS;
  - startup message to the first byte back ("first");
  - SCRAM login to ReadyForQuery ("auth");
  - `SELECT 1`.
  - `sslmode=require` with full certificate verification. DNS is resolved once before each try and reported apart.
- **Cases.**
  - warm: 30 tries 2 s apart, after one untimed prime.
  - cold-short: 20 tries, every connection closed, then idle 90 s (hybrid) or 360 s (Neon: 300 s suspend + 60 s).
  - long: 5 tries after 1,800 s idle.
  - held: open, query, idle 90 s / 360 s, query again on the same connection; 10 tries.
  - The hybrid and Neon processes ran at the same time from the same machine.
- **Cold proof.** A try not proven cold is dropped; none were.
  - Hybrid: its sandbox was `paused` in floo's sandbox list just before the try. That state shows 10–15 s after a query, so it may not separate a frozen machine from one written to disk.
  - Neon: `pg_postmaster_start_time()`, read after the timed query, had changed since the previous try (the compute restarted).
- **Clients.**
  - Laptop on home broadband. TCP connect p50 was 25 ms to db.getfloo.com and 27 ms to Neon (17–34 ms); Neon over IPv6, hybrid over IPv4.
  - In-region: a floo sandbox (1 vCPU) in GCP us-east4, so next to the hybrid database and cross-cloud to Neon. TCP connect was 1–3 ms to hybrid and 4–6 ms to Neon. Each try ran inside it via `floo sandboxes exec`, and timing was taken inside the sandbox.
- **Statistics.** Nearest-rank percentiles; with n ≤ 20, p95 is the max or next to it. No try errored except the Neon held drops. Idle was checked on wall and monotonic clocks, and no client sleep happened.
- **Disclosure.** floo built and runs the hybrid engine and also resells Neon as its default engine. This bench was run by floo.

## Reproduce

Python 3.10+, no dependencies. Put each database URL in a file (mode 0600). `python3 bench.py once --url-file db.url` prints one try. [`run.sh`](run.sh) is the exact driver used here. The hybrid cold check calls the `floo` CLI, so on another platform replace `hybrid_state()` with your own check. Issues with your numbers or with flaws in the method are welcome.

## License

MIT
