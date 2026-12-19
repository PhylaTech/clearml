"""Estimate Metrics (event) bytes and file storage bytes.

Metrics method: for each (task or model, event type) the API returns the exact event count
(`total`) plus a sample of events. The one exception is console logs: events.get_task_log caps its total at
10,000, so a task at the cap is counted another way (see `_log_count`). Estimated bytes = count x mean compact-JSON size of the
sampled events. This is the size over the wire, not Elasticsearch disk size (no index
structures, no replicas). When a type has more events than the sample, half the sample is the
earliest events and half the latest, to reduce bias from event sizes drifting over a run. Console logs are
sampled differently, from slices spread over the whole log (see `Estimator._log_sample`), because their first and
last lines (startup banners, shutdown output) are much longer than the rest.
"""

import json
import logging
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Set, Tuple, Union
from urllib.parse import urlparse

from clearml import StorageManager
from clearml.storage.helper import _HttpDriver
from clearml.backend_api import Session
from clearml.cli.storage.calibration import FACTORS, NOTE
from clearml.cli.storage.client import ApiError, Client
from clearml.cli.storage.events import event_file_urls
from clearml.cli.storage.inventory import Inventory
from clearml.cli.storage.model import METRIC_TYPES, Usage


logging.getLogger("clearml.storage").setLevel(logging.CRITICAL)  # unreachable buckets are reported as unsized

METHOD = (
    "Metrics bytes = exact event count per (task|model, type) x mean compact-JSON size of up to "
    "{sample} sampled events, half earliest and half latest (console logs: four slices spread over the whole log) "
    "(wire size before calibration). "
    "Debug sample files = debug sample event count x mean size of up to {files} sampled files; names "
    "recycle after 100 per metric/variant, so this is an upper bound. Plot image files = plot event count x "
    "mean images per sampled plot event x mean size of the sampled files. Artifacts = exact content_size of "
    "output artifacts. Model files = size of the model uri via StorageManager (HEAD request)."
)


def mean_size_estimate(total: int, sizes: List[int]) -> int:
    """total events x mean sampled size; 0 when nothing was sampled."""
    return round(total * sum(sizes) / len(sizes)) if total and sizes else 0


def hosted_hosts() -> Set[str]:
    return {urlparse(Session.get_files_server_host()).netloc}


def classify_uri(uri: Optional[str], hosts: Set[str]) -> str:
    if not uri:
        return "unknown"
    p = urlparse(uri)
    if p.scheme in ("http", "https"):
        return "hosted" if p.netloc in hosts else "bucket"
    if p.scheme in ("s3", "gs", "azure", "wasbs", "azure-blob"):
        return "bucket"
    if p.scheme in ("file", ""):
        return "local"
    return "unknown"


CONNECT_TIMEOUT = 3  # seconds to reach a file host before it is written off for the rest of the run
SLOW_FAILURE = 5  # a size request that fails after this long marks its host unreachable too
LOG_TOTAL_CAP = 10000  # events.get_task_log never reports a total above this
LOG_PAGE = 10000
LOG_PAGES = 4  # slices of a console log that are sampled
MAX_LOG_PAGES = 100  # counting by paging gives up after this many pages (a million lines) and reports a lower bound


class Estimator:
    def __init__(
        self, client: Client, sample: int = 20, file_samples: int = 5, workers: int = 8, calibrate: bool = True
    ) -> None:
        self.client, self.sample, self.file_samples, self.workers = client, sample, file_samples, workers
        self.calibrate = calibrate
        self.hosts = hosted_hosts()
        self._sizes: Dict[str, Optional[int]] = {}
        self._dead: Dict[str, str] = {}  # file host -> why it is not asked again in this run
        self.skipped: Dict[str, int] = {}  # file host -> sampled files not sized because the host is unreachable
        self._host_locks: Dict[str, threading.Lock] = {}
        self._checked: Set[str] = set()  # http(s) hosts whose connection was already tried
        # The SDK's http driver retries 15 times with 30 second timeouts, minutes per unreachable file.
        _HttpDriver.timeout_connection, _HttpDriver.timeout_total, _HttpDriver.max_retries = 5, 10, 2
        self._log_events_ok: Optional[bool] = None  # does events.get_task_events accept event_type=log here?
        self.unmeasured: Dict[str, str] = {}  # item id -> why it could not be measured (set by run)

    @property
    def method(self) -> str:
        text = METHOD.format(sample=self.sample, files=self.file_samples)
        return text + " " + (NOTE if self.calibrate else "Calibration disabled: Metrics bytes are raw wire size.")

    def file_size(self, uri: str) -> Optional[int]:
        """Size of one file, or None. A host that cannot be reached is asked once (a short connection check for
        http(s), a slow failure for any scheme) and then skipped for the rest of the run, so unreachable file
        servers cost seconds, not a timeout per file."""
        if uri in self._sizes:
            return self._sizes[uri]
        parts = urlparse(uri)
        host = parts.netloc
        with self._host_locks.setdefault(host, threading.Lock()):  # only the lookup and the one-time check
            if host not in self._dead and parts.scheme in ("http", "https") and host not in self._checked:
                self._checked.add(host)
                self._check_reachable(host, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
            if host in self._dead:
                self.skipped[host] = self.skipped.get(host, 0) + 1
                return None
        started = time.time()
        try:
            size = StorageManager.get_file_size_bytes(uri, silence_errors=True)
        except Exception:  # missing credentials, unreadable bucket: counted as unsized
            size = None
        if size is None and time.time() - started > SLOW_FAILURE:
            self._dead.setdefault(host, f"no answer after {round(time.time() - started)} s")
        self._sizes[uri] = size
        return size

    def _check_reachable(self, host: str, hostname: Optional[str], port: int) -> None:
        try:
            socket.create_connection((hostname or host, port), CONNECT_TIMEOUT).close()
        except OSError as ex:
            self._dead[host] = f"cannot connect ({ex.__class__.__name__}: {ex})"[:80]

    def event_usage(self, item_id: str, is_model: bool) -> List[Usage]:
        out = []
        for name, event_type in METRIC_TYPES.items():
            if name == "logs" and not is_model:
                total, events = self._log_sample(item_id)
            else:
                data = self._fetch(item_id, event_type, is_model, newest_first=False)
                total, events = int(data.get("total") or 0), data.get("events") or []
                if total > len(events):  # more events than the first half-sample: add the opposite end
                    events = events + (self._fetch(item_id, event_type, is_model, newest_first=True).get("events") or [])
            exact = True
            if not total:
                continue
            if name == "logs" and not is_model and total >= LOG_TOTAL_CAP:
                total, exact = self._log_count(item_id)
            sizes = [len(json.dumps(e, separators=(",", ":"))) for e in events]
            wire = mean_size_estimate(total, sizes)
            stored = round(wire * FACTORS[name]) if self.calibrate else wire
            out.append(Usage(item_id, "metrics", name, "elasticsearch", total, stored, wire_bytes=wire, lower_bound=not exact))
            if name in ("debug_samples", "plots"):
                kind = "debug_files" if name == "debug_samples" else "plot_files"
                files = self._event_files(item_id, kind, total, events)
                if files:
                    out.append(files)
        return out

    def _log_sample(self, task_id: str) -> Tuple[int, List[dict]]:
        """(get_task_log total, sampled console lines) for one task. Lines are not drawn from the two ends of the
        log, as other event types are: startup banners and shutdown output are far longer than the typical line
        and would be over-represented. Instead LOG_PAGES short pages are read at evenly spaced timestamps between
        the first and the last line (the ends only give those two timestamps), which needs no line index."""
        body: Dict[str, Any] = {"task": task_id, "navigate_earlier": False}
        head = self.client.call("events", "get_task_log", batch_size=self.sample, **body)
        total, events = int(head.get("total") or 0), head.get("events") or []
        if total <= len(events):
            return total, events
        tail = self.client.call("events", "get_task_log", task=task_id, batch_size=1, navigate_earlier=True)
        first, last = events[0]["timestamp"], max(e["timestamp"] for e in tail.get("events") or events)
        pages, size = LOG_PAGES, max(self.sample // LOG_PAGES, 1)
        if last - first < pages:  # all lines within a few milliseconds: nothing to spread over
            return total, events
        sample: List[dict] = []
        for i in range(pages):
            start = first + (last - first) * (2 * i + 1) // (2 * pages)  # middle of the i-th slice, exclusive bound
            sample += self.client.call("events", "get_task_log", batch_size=size, from_timestamp=start, **body).get("events") or []
        return total, sample or events

    def _log_count(self, task_id: str) -> Tuple[int, bool]:
        """(count, exact) of a task's console log events, for a task whose get_task_log total hit the server cap.
        events.get_task_events with event_type=log reports an exact total on a self-hosted server but fails on the
        hosted one, so there the lines are counted by paging through get_task_log: bounded, and a lower bound
        if the bound is reached."""
        if self._log_events_ok is not False:
            try:
                data = self.client.call("events", "get_task_events", task=task_id, event_type="log", batch_size=1)
                self._log_events_ok = True
                return int(data.get("total") or 0), True
            except ApiError:
                self._log_events_ok = False
        count, cursor, tied = 0, None, 0
        for _ in range(MAX_LOG_PAGES):
            body: Dict[str, Any] = {"task": task_id, "batch_size": LOG_PAGE, "navigate_earlier": False}
            if cursor is not None:
                body["from_timestamp"] = cursor - 1  # exclusive bound: restart at the last timestamp to keep its ties
            events = self.client.call("events", "get_task_log", **body).get("events") or []
            new = len(events) - tied
            if new <= 0:  # a whole page of one timestamp: cannot move on
                return count, False
            count += new
            if len(events) < LOG_PAGE:
                return count, True
            cursor = events[-1]["timestamp"]
            tied = sum(1 for e in events if e["timestamp"] == cursor)
        return count, False

    def _fetch(self, item_id: str, event_type: str, is_model: bool, newest_first: bool) -> dict:
        batch = max(self.sample // 2, 1)
        if event_type == "log" and not is_model:
            return self.client.call(
                "events", "get_task_log", task=item_id, batch_size=batch, navigate_earlier=newest_first
            )
        return self.client.call(
            "events", "get_task_events", task=item_id, event_type=event_type, batch_size=batch,
            model_events=is_model, order="desc" if newest_first else "asc",
        )  # fmt: skip

    def _event_files(self, item_id: str, kind: str, total: int, events: List[dict]) -> Optional[Usage]:
        """Files referenced by the events of one type. A debug sample event has one file. A plot event has none
        or several, so the file count is extrapolated from the sampled events."""
        per_event = [event_file_urls(e) for e in events]
        urls = [u for found in per_event for u in found]
        if not urls and kind == "plot_files":
            return None
        count = round(total * len(urls) / len(events)) if kind == "plot_files" else total
        sizes = [s for s in map(self.file_size, urls[: self.file_samples]) if s is not None]
        location = classify_uri(urls[0], self.hosts) if urls else "unknown"
        unsized = count if not sizes else 0
        return Usage(item_id, "storage", kind, location, count, mean_size_estimate(count, sizes),
                     "sampled" if sizes else "unsized", unsized=unsized)  # fmt: skip

    def artifact_usage(self, task_id: str, artifacts: List[dict]) -> List[Usage]:
        by_location: Dict[str, Usage] = {}
        for a in artifacts:
            loc = classify_uri(a.get("uri"), self.hosts)
            u = by_location.setdefault(loc, Usage(task_id, "storage", "artifacts", loc, method="exact"))
            u.count += 1
            if a.get("content_size") is None:
                u.unsized += 1
            else:
                u.bytes += int(a["content_size"])
        return list(by_location.values())

    def model_file_usage(self, model_id: str, uri: str) -> Usage:
        size = self.file_size(uri)
        return Usage(model_id, "storage", "models", classify_uri(uri, self.hosts), 1, size or 0,
                     "exact" if size is not None else "unsized", unsized=0 if size is not None else 1)  # fmt: skip

    def run(self, inv: Inventory, limit: Optional[int] = None) -> Tuple[list, List[Usage]]:
        """Measure items (newest first, at most `limit`). Returns (measured items, usages)."""
        items = sorted(inv.items, key=lambda i: i.last_update.timestamp() if i.last_update else 0, reverse=True)
        items = items[:limit] if limit else items

        def measure(item) -> List[Usage]:
            usages = self.event_usage(item.id, item.kind == "model")
            if item.id in inv.artifacts:
                usages += self.artifact_usage(item.id, inv.artifacts[item.id])
            if item.id in inv.model_uris:
                usages.append(self.model_file_usage(item.id, inv.model_uris[item.id]))
            return usages

        def safe_measure(item) -> Union[List[Usage], str]:
            try:
                return measure(item)
            except ApiError as ex:  # retries are exhausted inside the client: record this item and carry on
                return str(ex)

        with ThreadPoolExecutor(self.workers) as pool:
            results = list(pool.map(safe_measure, items))
        self.unmeasured = {i.id: r for i, r in zip(items, results) if isinstance(r, str)}
        kept = [i for i in items if i.id not in self.unmeasured]  # never plan or publish what could not be measured
        return kept, [u for r in results if not isinstance(r, str) for u in r]
