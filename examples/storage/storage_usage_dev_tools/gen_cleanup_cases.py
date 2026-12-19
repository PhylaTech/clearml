"""Create the cleanup test cases on a LOCAL server (refuses other hosts).

Project storage-cleanup-cases (override with CLEANUP_CASES_PROJECT): archived tasks with scalars/logs/artifacts (one also links an unreachable
s3 artifact), one archived and published task, and one active task that is kept (log trim target).
"""

import os
import random
import sys
import tempfile
import time
from typing import List
from urllib.parse import urlparse

from clearml import Task
from clearml.backend_api import Session
from clearml.backend_api.services import tasks


PROJECT = os.environ.get("CLEANUP_CASES_PROJECT", "storage-cleanup-cases")


def make(name: str, tmp: str, tags: List[str], external: bool = False, publish: bool = False, lines: int = 300) -> str:
    task = Task.init(project_name=PROJECT, task_name=name, reuse_last_task_id=False)
    logger = task.get_logger()
    for i in range(1500):
        logger.report_scalar("loss", "s", value=random.random(), iteration=i)
    for i in range(lines):
        print(f"{name} line {i} " + " ".join(random.choices(["alpha", "beta", "gamma", "delta"], k=12)))
    path = os.path.join(tmp, f"{name}.bin")
    with open(path, "wb") as f:
        f.write(os.urandom(400_000))
    task.upload_artifact("blob", artifact_object=path)
    if external:  # registered through the API only: the SDK never contacts the bucket, so nothing can hang on it
        task.send(
            tasks.AddOrUpdateArtifactsRequest(
                task=task.id,
                artifacts=[
                    tasks.Artifact(key="unreachable", type="custom", mode="output", uri="s3://no-such-bucket-for-test/data.bin")
                ],
                force=True,
            )
        )
    task.flush(wait_for_uploads=True)
    task.close()
    if publish:
        task.mark_completed()
        task.publish()
    if tags:
        task.set_system_tags(tags)
    return task.id


def spread_logs() -> str:
    """Console logs in two bursts about 75 s apart, to exercise --keep-last-days."""
    task = Task.init(project_name=PROJECT, task_name="spread-logs", reuse_last_task_id=False)
    logger = task.get_logger()
    for burst in ("old", "recent"):
        for i in range(50):
            logger.report_text(f"{burst} burst line {i}", print_console=False)
        task.flush(wait_for_uploads=True)
        if burst == "old":
            time.sleep(75)
    task.close()
    return task.id


def main() -> None:
    host = urlparse(Session.get_api_server_host()).hostname
    if host not in ("localhost", "127.0.0.1"):
        sys.exit(f"refusing to generate on non-local server {host!r}")
    only = set(sys.argv[1:])
    if "spread-logs" in only:
        print(f"CASE spread-logs={spread_logs()}", flush=True)
        return
    recipes = {
        "archived-a": dict(tags=["archived"]),
        "archived-b-external": dict(tags=["archived"], external=True),
        "archived-c": dict(tags=["archived"]),
        "archived-published": dict(tags=["archived"], publish=True),
        "kept-active": dict(tags=[], lines=3000),
    }
    with tempfile.TemporaryDirectory() as tmp:
        for name, kw in recipes.items():
            if not only or name in only:
                print(f"CASE {name}={make(name, tmp, **kw)}", flush=True)


if __name__ == "__main__":
    main()
