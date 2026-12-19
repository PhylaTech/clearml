"""Per-type factor from event JSON wire size to Elasticsearch primary store size.

Both measurements compare the CLI's uncalibrated wire estimate (or the true wire size, below) with the
`events-<type>` primary store size of a self-hosted clearml-server 2.4.0 (single node, no replicas, default index
settings), in the merged steady state (after forcemerge), because that is stable across runs and the unmerged
state is not: fresh small indices carry segment and translog overhead that varies run to run.
`examples/storage/storage_usage_dev_tools/compare_es.py` does the comparison.

Where each factor comes from:

- scalars 0.42 and plots 0.71: fitted on two synthetic workloads (scalars 0.417 and 0.419, plots 0.70 and 0.716),
  then checked on real event content (events of a real workspace replayed into a clean server): implied 0.400 and
  0.722, so the shipped values were +5.0 percent and -1.7 percent off there.
- logs 0.27: from real console logs only (95,664 lines of a real workspace replayed into a clean server):
  Elasticsearch primary store 20,000,055 bytes over 74,196,712 bytes of true compact-JSON wire size is 0.2695.
  The first value (0.39) was fitted on synthetic logs and was wrong for real ones, which compress much better.
  The wire estimate itself has to be unbiased for this factor to apply: see `Estimator._log_sample`.
- debug samples 0.47: synthetic workloads only (0.53 and 0.449). The real workspace had 53 debug sample events,
  which is not a basis for a factor (their store size is mostly fixed per-document overhead), so this one is
  weakly supported.

It is NOT a measurement of the hosted service, whose storage and billing may differ. Disable with
`--no-calibration` to get raw wire bytes.
"""

FACTORS = {
    "scalars": 0.42,
    "plots": 0.71,
    "logs": 0.27,
    "debug_samples": 0.47,
}
NOTE = (
    "Metrics bytes are an estimate: wire size x a per-type factor measured on a self-hosted server against "
    "Elasticsearch primary store size, merged steady state ("
    + ", ".join(f"{k}={v}" for k, v in FACTORS.items())
    + "). Counts are exact; bytes depend on how compressible the content is, and the factors are fitted to "
    "particular workloads (debug samples weakly). The hosted service may store and bill differently."
)
