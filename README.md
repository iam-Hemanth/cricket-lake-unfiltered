# Pipeline

Scheduled jobs that fetch, normalize and package structured match records.
The code is published for the maintainer's own automation. There is no
documentation and no support.

## Ingest health

`ingest.yml` ends with an "Assert ingest health" job (`if: always()`) that
runs `scripts/pipeline_ingest.py --health` after the commit step. It fails
the run when a plan selected matches but built none, when any worker's
circuit breaker tripped, or when at least half of the planned matches failed.
What was built is still committed and published before the check fails. The
rule lives in `evaluate_ingest_health()` in `scripts/pipeline_ingest.py`.
