#!/bin/sh
# Track A (prod-env databases): warm, cold-short, held. Track B (dev-env databases): long, then sandbox client.
# usage: run.sh A|B hybrid|neon
cd "$(dirname "$0")"
APP=${APP:?the floo app id that owns the hybrid database}
SB=$(cat sandbox.id)
eng=$2
if [ "$eng" = hybrid ]; then IDLE=90; else IDLE=360; fi
common="--engine $eng --service $eng --app-id $APP --out results.jsonl"
if [ "$1" = A ]; then
  python3 bench.py warm --url-file $eng-prod.url --instance prod $common --tries 30 --gap 2
  python3 bench.py cold --case cold-short --url-file $eng-prod.url --instance prod $common --tries 20 --idle $IDLE
  python3 bench.py held --url-file $eng-prod.url --instance prod $common --tries 10 --idle $IDLE
else
  python3 bench.py cold --case long --url-file $eng-dev.url --instance dev $common --tries 5 --idle 1800
  python3 bench.py warm --client sandbox:$SB --remote-url-file /work/$eng-dev.url --instance dev $common --tries 10 --gap 2
  python3 bench.py cold --case cold-short --client sandbox:$SB --remote-url-file /work/$eng-dev.url --instance dev $common --tries 10 --idle $IDLE
fi
echo "done $1 $eng $(date -u +%FT%TZ)"
