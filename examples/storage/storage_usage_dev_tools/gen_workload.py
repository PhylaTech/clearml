"""Generate a synthetic ClearML workload on a LOCAL self-hosted server (never run against hosted).

Projects with tasks that report scalars, plots, console logs, debug images, artifacts and
models of varied sizes; some tasks archived, some hidden, plus dataset versions. Deterministic
for a given --seed. Usage: CLEARML_CONFIG_FILE=<local conf> python gen_workload.py [--scale N]
"""

import argparse
import os
import random
import sys
import tempfile
from urllib.parse import urlparse

import numpy as np

from clearml import Dataset, OutputModel, Task
from clearml.backend_api import Session


WORDS = ("batch epoch loss accuracy gradient learning rate checkpoint validation warning shard worker queue "
         "tensor optimizer scheduler dropout latency throughput memory device step metric sample").split()  # fmt: skip
PROJECTS = {"storage-test/vision": 10, "storage-test/nlp": 8, "storage-test/rl": 6, "storage-test/tabular": 4}


def require_local() -> None:
    host = urlparse(Session.get_api_server_host()).hostname
    if host not in ("localhost", "127.0.0.1"):
        sys.exit(f"refusing to generate a workload against non-local server {host!r}")


def make_task(project: str, idx: int, rng: random.Random, scale: float, tmp: str) -> Task:
    task = Task.init(project_name=project, task_name=f"synthetic-{idx:02d}", reuse_last_task_id=False)
    logger = task.get_logger()
    for series in range(rng.randint(2, 4)):
        value = rng.random()
        for i in range(int(rng.randint(300, 4000) * scale)):
            value = max(0.0, value + rng.gauss(0, 0.02))  # random walk, like a real loss curve
            logger.report_scalar("loss", f"s{series}", value=value, iteration=i)
            if i % 7 == 0:
                logger.report_scalar("accuracy", f"s{series}", value=1 / (1 + value), iteration=i)
    for i in range(rng.randint(0, int(12 * scale) + 1)):
        pts = np.random.default_rng(rng.randint(0, 10**6)).random((rng.randint(20, 800), 2))
        logger.report_scatter2d("scatter", f"p{i}", scatter=pts, iteration=i, xaxis="x", yaxis="y")
    for i in range(rng.randint(0, 2)):
        logger.report_histogram("hist", "h", values=np.random.random(rng.randint(10, 500)), iteration=i)
    for i in range(int(rng.randint(50, 3000) * scale)):
        words = " ".join(rng.choices(WORDS, k=rng.randint(3, 30)))
        print(f"[{idx}] step {i} {words} value={rng.random():.6f}")
    for i in range(rng.randint(0, int(30 * scale) + 1)):
        side = rng.choice([32, 64, 128, 256])
        img = (np.random.default_rng(i).random((side, side, 3)) * 255).astype("uint8")
        logger.report_image("samples", f"img{i % 5}", iteration=i, image=img)
    for i in range(rng.randint(0, 3)):
        path = os.path.join(tmp, f"art-{idx}-{i}.bin")
        with open(path, "wb") as f:
            f.write(os.urandom(rng.randint(10_000, int(3_000_000 * scale) + 20_000)))
        task.upload_artifact(f"artifact{i}", artifact_object=path)
    if rng.random() < 0.5:
        path = os.path.join(tmp, f"model-{idx}.bin")
        with open(path, "wb") as f:
            f.write(os.urandom(rng.randint(50_000, int(5_000_000 * scale) + 60_000)))
        OutputModel(task, name=f"model-{idx}").update_weights(weights_filename=path)
    task.flush(wait_for_uploads=True)
    return task


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--scale", type=float, default=1.0)
    p.add_argument("--seed", type=int, default=7)
    args = p.parse_args()
    require_local()
    rng = random.Random(args.seed)
    created = 0
    with tempfile.TemporaryDirectory() as tmp:
        for project, n in PROJECTS.items():
            for _ in range(n):
                task = make_task(project, created, rng, args.scale, tmp)
                tags = []
                if created % 5 == 2:
                    tags.append("archived")
                if created % 11 == 3:
                    tags.append("hidden")
                if tags:
                    task.set_system_tags(tags)
                task.close()
                created += 1
        for v in range(2):
            ds = Dataset.create(
                dataset_name="synthetic-ds", dataset_project="storage-test/datasets", dataset_version=f"1.{v}"
            )
            path = os.path.join(tmp, f"ds-{v}.bin")
            with open(path, "wb") as f:
                f.write(os.urandom(int(1_000_000 * args.scale) + 100_000))
            ds.add_files(path)
            ds.upload()
            ds.finalize()
    print(f"created {created} tasks and 2 dataset versions")


if __name__ == "__main__":
    main()
