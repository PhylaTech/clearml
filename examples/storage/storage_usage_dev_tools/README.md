# Development helpers for `clearml-storage`

Scripts for exercising the storage usage CLI against a test server. They write data: run them against a
local or scratch server only (`gen_workload.py` refuses non-local hosts; `gen_hosted_scratch.py` creates
everything under one existing project that you name and refuses any other workspace).

- `gen_workload.py`: synthetic projects, tasks, artifacts, models and dataset versions with a fixed seed.
- `gen_cleanup_cases.py`: archived tasks covering cleanup edge cases (unreachable file link, published, running).
- `gen_hosted_scratch.py`, `inspect_scratch.py`: a small workload under one scratch project and a read-only check
  of what the API stored, including a scan for machine-identifying strings.
- `compare_es.py`: compares the Metrics estimate with Elasticsearch index sizes on a self-hosted server
  (how the calibration factors were measured). It also compares the report's event counts per type with the
  Elasticsearch document counts, which must be equal when the report covers every task and model.
- `verify_cleanup.py`: checks that a cleanup removed exactly what its plan listed. Order matters: `snapshot`
  (before anything is removed), dry run, `cleanup --execute`, then `verify`. `verify` rejects a snapshot taken
  after the removal log starts. Pass `--project` to both `snapshot` and `verify` so other writers on the server
  do not affect the result. `gen_cleanup_cases.py` honours `CLEANUP_CASES_PROJECT` for a fresh project.
