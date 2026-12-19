# `clearml-storage`: where does my Metrics and storage quota go?

No ClearML API returns how many bytes a task, a project or an event type occupies. `clearml-storage`
builds that picture from what the API does expose, tells you how far to trust it, and can publish it into
the web UI or clean up what it finds. It adds no dependencies and works with any ClearML Server version
that exposes the standard `events`, `tasks`, `models` and `projects` services.

```
clearml-storage whoami
clearml-storage report [--project GLOB] [--billed 42GB] [--format json] [--publish] [--write-properties --yes]
clearml-storage cleanup [filters] [--action delete|trim-logs]          # dry run, writes a plan
clearml-storage cleanup --execute --plan PLAN.json --workspace NAME    # acts only on the plan
```

`python -m clearml.cli.storage` is equivalent. Credentials come from the usual configuration
(`~/clearml.conf`, `CLEARML_CONFIG_FILE`, `CLEARML_API_*`); `whoami` shows which workspace they act in.

## What is measured, and how

- **Inventory:** every task (hidden and archived included), model and dataset version, paginated.
  Entities of other companies, including the public examples, are excluded unless `--include-shared`.
- **Metrics:** for each task and model and each event type (scalars, plots, console logs, debug samples) the
  exact event count comes from the API (`events.get_task_events`; for console logs, whose `events.get_task_log`
  total stops at 10,000, an exact-total call or, where the server lacks it, a counted walk through the log; a
  count that still cannot be finished is shown as "at least" and marked as a lower bound in the table, the JSON
  and the published summary). Bytes are that count times the mean compact-JSON size of a sample of up
  to `--sample-events` events (half earliest, half latest; for console logs four short slices spread evenly over the
  whole log, because the first and last lines are unusually long), then multiplied by a per-type calibration factor.
- **Storage:** artifact `content_size` is exact. Model files and the files that debug sample events and plot
  events refer to (debug images, and images embedded in plots) are sized with `StorageManager` (a HEAD request;
  event files by sampling). Debug sample and plot files are measured for tasks and for models. Each file is
  attributed to the workspace file server or to a user bucket by its host.
- **Report:** grouped by project, task, type, age (last update), archived or active, hidden or visible,
  location and kind, as tables or `--format json`. Sizes are decimal (1 GB = 10^9 bytes) unless the unit says GiB, so they read about 7% smaller than the
  web UI's GB figures, which divide by 1024 (the table, JSON, published plots and the `mb_*` properties are all
  decimal MB).

## Options

`report`:

| Flag | Meaning |
| --- | --- |
| `--project GLOB` | measure only items whose project path matches the glob |
| `--format table\|json` | output format (default table); `--output FILE` writes it to a file |
| `--group-by DIM` | repeatable; one of project, task, type, age, archived, hidden, location, kind |
| `--top N` | rows per table section (default 10) |
| `--limit N` | measure only the N most recently updated tasks and models (quick run) |
| `--billed SIZE` | billed Metrics figure, e.g. `42GB` (decimal), `42GiB` (binary) or bytes |
| `--include-shared` | include public example entities and entities of other companies |
| `--publish`, `--publish-project NAME` | write the report into ClearML (see below) |
| `--write-properties`, `--yes` | write per-task size user properties; `--yes` is required to write |
| `--only-under PROJECT` | scope for writes; required on a non-local server with `--publish` or `--write-properties` |

`cleanup`:

| Flag | Meaning |
| --- | --- |
| `--project GLOB`, `--older-than DAYS`, `--archived yes\|no\|any`, `--kind task\|dataset\|report`, `--hidden yes\|no\|any`, `--min-size SIZE` | filters for the dry run |
| `--action delete\|trim-logs`, `--keep-last-days N` | what to do; `--keep-last-days` keeps recent console log records when trimming |
| `--plan-out FILE` | where the dry run writes the plan (default `cleanup-plan-<timestamp>.json`) |
| `--execute --plan FILE --workspace NAME` | act on the plan; filters are not evaluated |
| `--only-under PROJECT` | abort unless every planned task is in this project tree; required on a non-local server |
| `--allow-published` | allow deleting published tasks (refused on a non-local server) |
| `--log FILE` | removal log path (default `cleanup-log-<timestamp>.jsonl`; never overwritten) |

Both commands also take `--sample-events N` (events sampled per entity and type, default 20), `--sample-files N`
(files sized per entity, default 5), `--no-calibration` (raw wire bytes), `--workers N` (default 8) and
`--timeout SECONDS` (read timeout per API request, default 60).

## Limits

- The Metrics figure is an estimate, not a measurement of the server. Event counts are exact; bytes are the
  count times a sampled mean size times a per-type calibration factor (Elasticsearch primary store size over wire
  size, after a force merge, on a self-hosted clearml-server 2.4.0), so how close they are depends on how
  compressible the content is. Measured against the primary store:
  - on the two workloads the factors were fitted to, each factor was within 2 percent of the measured ratio
    for scalars, plots and logs, and 5 to 12 percent for debug samples;
  - on two other, deliberately adversarial synthetic workloads (random floats, random words, random long
    metadata) the total was 26 to 35 percent too low. Per type it ranged from 6 to 73 percent too low, except plots,
    which were 43 percent too high on one of them. Those runs used a console log factor of 0.39; recomputed with
    the current 0.27 (not re-measured) the totals are about 31 and 40 percent too low;
  - on the events of a real workspace (95,664 log lines, 943,823 scalar events) replayed into a
    clean server, scalars were 5 percent high, plots 2 percent low and console logs about 4 percent low, about
    3 percent high in total. The console log factor was derived from that same data, so that agreement
    is not independent. The real workspace had only 53 debug sample events, too few to judge that type, whose
    factor is the least supported.
  Right after deletes the store is larger than the estimate until Elasticsearch merges its segments (in the synthetic runs,
  after deleting a fifth of the tasks, the estimate was about 50 percent low instead of 27 to 35 percent). Nothing here is known about how the hosted service bills storage.
- The API cannot see: events of tasks that no longer exist, space Elasticsearch has not yet reclaimed after a
  delete, index overhead and replicas, how many documents the server keeps for the events (a self-hosted 2.4.0
  server keeps one document per task, metric, variant and iteration, while one hosted workspace was seen holding
  over a hundred thousand scalar events with the same key as separate documents), and the provider's own recompute schedule. `--billed SIZE` prints the
  unexplained part of a billed figure and lists these causes, marking which ones the client can measure.
- Items that keep failing after retries are listed as unmeasured and left out of the totals, so the totals
  are then lower bounds. Publishing and property writes refuse an incomplete run.
- Debug sample and plot image names recycle per metric and variant, so their file sizes are an upper bound.

## Cleanup

1. `clearml-storage cleanup --project 'team/*' --older-than 90 --archived yes` lists what would be removed
   and writes a plan file. Nothing is changed. Filters: project glob, age, archived, kind (task, dataset),
   hidden, minimum size. `--action trim-logs` only clears console logs (optionally keeping a recent window);
   the API has no call that deletes only some scalars, plots or debug samples.
2. `cleanup --execute --plan PLAN.json --workspace NAME` acts only on the ids in the plan. The workspace name
   must equal the one the credentials act in. Each item is re-checked against the server first and skipped
   with a reason if it changed since the plan (edited, moved, no longer archived, running, published without
   `--allow-published`). A removal log (JSON lines) records every task and every file outcome.
   Ctrl-C finishes the task being removed (its files included), starts no further task, records an
   `interrupted` line in the log and exits with status 130. Run the same plan again with a new `--log` to continue:
   tasks already removed are skipped as already gone. A second Ctrl-C stops immediately.
3. Deleting a task deletes its events and output models, and the tool removes the files they refer to on the
   workspace file server: artifacts and model weights (listed by `tasks.delete`), plus debug sample images and
   plot images of the task and of its output models. The server does not return those event files, so the tool
   lists them from the events before the task is deleted and removes them afterwards. If that listing fails,
   the task is not deleted. Files outside the workspace file server (a user's own bucket) are never touched:
   each is recorded in the removal log as `skipped`, and the task's own record is still deleted. Files of an
   output model that another task still uses are kept. The plan's estimate counts only metrics and file server
   storage of the task and its output models, so it matches what execute removes. `tasks.delete` is never
   re-sent after an ambiguous failure such as a timeout, because the file list it returns is available only
   once; check the task before running again.

For a managed workspace, restrict writes to a scratch project with `--only-under PROJECT`. It is required for
`--execute`, `--publish` and `--write-properties` on a non-local server. Before anything is written the tool
asserts that every planned item is inside that project tree, re-reads each task's current project from the
server, and only then allows writes to exactly those ids. `--allow-published` is refused there.

Freed Elasticsearch space appears only after segment merges, and a managed workspace's billed figure changes
only at its next recompute.

## Publishing to the web UI

`report --publish` writes the report into a reused task named "Storage usage" (project "Storage usage",
override with `--publish-project`, tag `clearml-storage-usage`). Each run adds plots, tables and scalar series at
iteration = run index, so scheduled runs draw a trend on one Scalars page. The task is created with
`Task.create`, so it records no repository, packages, console output or machine details. Plot and table titles do
not depend on the data, so a new run adds an iteration to the same plots instead of new ones; the "Largest items"
table lists the 12 largest items.

`report --write-properties --yes` (opt in; without `--yes` it only prints a count) writes `mb_total`,
`mb_metrics`, `mb_storage`, `file_count` and `updated` as user properties. Add them as columns in the Tasks
table (Customize columns, Hyperparameters, properties). The server sorts these numeric values numerically in
both directions (the Tasks table sorts on `hyperparams.properties.mb_total.value`, for example), so 9.5 comes
before 12.
Published tasks cannot be edited and are skipped. A property write moves a task's `last_change`, so re-plan
any cleanup afterwards.

## Scheduling

Run it daily for the trend, for example `0 6 * * * clearml-storage report --publish`, or as a ClearML
scheduled task running the same command.

## Development

Python 3.6 and later is supported, like the rest of the SDK. Tests need no server:
`pytest tests/cli/storage`. Helpers for generating a synthetic workload, comparing against Elasticsearch on a
self-hosted server and verifying a cleanup are in `examples/storage/storage_usage_dev_tools/`.
