"""Create a small synthetic workload inside ONE scratch project of a (possibly hosted) workspace.

Every entity is created under --project: names go through `scoped()`, which refuses anything else.
The acting workspace must match --workspace and the scratch project must already exist there.
Tasks are made with Task.create (never Task.init) and run from an empty temp dir, so nothing about
this machine is captured: no repo, diff, packages, console output, hostname or user name.

Usage: python gen_hosted_scratch.py --project "My scratch project" \
           --workspace "My Workspace" --manifest out.json
"""

import argparse
import json
import os
import random
import sys
import tempfile

import numpy as np

from clearml import Dataset, OutputModel, Task
from clearml.cli.storage.client import Client
from clearml.cli.storage.guard import under


WORDS = "batch epoch loss accuracy gradient checkpoint validation warning shard worker queue tensor step metric".split()
# (sub-project, task count, archived count)
LAYOUT = [("vision", 5, 2), ("nlp", 4, 1), (".internal", 1, 0)]
COMMENT = "Synthetic task for storage usage testing."


class Scope:
    def __init__(self, root: str) -> None:
        self.root = root

    def scoped(self, sub: str) -> str:
        name = f"{self.root}/{sub}"
        if not under(name, self.root) or ".." in sub:
            raise SystemExit(f"refusing project outside scope: {name!r}")
        return name


def make_task(scope: Scope, sub: str, idx: int, rng: random.Random, tmp: str) -> Task:
    task = Task.create(
        project_name=scope.scoped(sub), task_name=f"scratch-{idx:02d}", task_type=Task.TaskTypes.training,
        add_task_init_call=False, detect_repository=False, packages=False,
    )  # fmt: skip
    task.set_comment(COMMENT)  # replaces the auto comment, which carries the local user and host name
    task.output_uri = True  # the workspace's default (hosted) fileserver
    task.mark_started(force=True)
    lg = task.get_logger()
    for s in range(2):
        v = rng.random()
        for i in range(rng.randint(500, 1500)):
            v = max(0.0, v + rng.gauss(0, 0.02))
            lg.report_scalar("loss", f"s{s}", value=v, iteration=i)
    for i in range(rng.randint(3, 5)):
        pts = np.random.default_rng(rng.randint(0, 10**6)).random((rng.randint(50, 300), 2))
        lg.report_scatter2d("scatter", f"p{i}", scatter=pts, iteration=i, xaxis="x", yaxis="y")
    for i in range(rng.randint(300, 800)):
        lg.report_text(f"[{idx}] step {i} {' '.join(rng.choices(WORDS, k=rng.randint(3, 12)))}", print_console=False)
    for i in range(3):
        img = (np.random.default_rng(i + idx).random((64, 64, 3)) * 255).astype("uint8")
        lg.report_image("samples", f"img{i}", iteration=i, image=img)
    for i in range(rng.randint(1, 2)):
        path = os.path.join(tmp, f"artifact-{idx}-{i}.bin")
        with open(path, "wb") as f:
            f.write(os.urandom(rng.randint(50_000, 400_000)))
        task.upload_artifact(f"artifact{i}", artifact_object=path)
    path = os.path.join(tmp, f"model-{idx}.bin")
    with open(path, "wb") as f:
        f.write(os.urandom(rng.randint(100_000, 600_000)))
    model = OutputModel(task, name=f"scratch-model-{idx:02d}")
    model.update_weights(weights_filename=path)
    task.flush(wait_for_uploads=True)
    model.comment = COMMENT  # the SDK's default comment embeds the local weights path; set it after the upload settles
    return task


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--project", required=True, help="scratch project; everything is created under it")
    p.add_argument("--workspace", required=True, help="acting workspace name that must match the credentials")
    p.add_argument("--manifest", required=True)
    p.add_argument("--seed", type=int, default=223)
    args = p.parse_args()

    client = Client()
    who = client.whoami()
    if who["workspace"] != args.workspace:
        sys.exit(f"refusing: acting workspace is {who['workspace']!r}, not {args.workspace!r}")
    found = client.call("projects", "get_all_ex", name=f"^{args.project}$", only_fields=["id", "name", "company"])
    own = [x for x in found.get("projects", []) if (x.get("company") or {}).get("id") == who["company_id"]]
    if not own:
        sys.exit(f"refusing: scratch project {args.project!r} does not exist in workspace {who['workspace']!r}")
    scope = Scope(args.project)
    print(f"workspace {who['workspace']} (acting company {who['company_id']}), scratch project id {own[0]['id']}")

    rng = random.Random(args.seed)
    manifest: dict = {"workspace": who["workspace"], "project": args.project, "tasks": [], "datasets": []}
    idx = 0
    os.chdir(tempfile.mkdtemp(prefix="scratch-cwd-"))  # no git repo, no local files visible to detection
    with tempfile.TemporaryDirectory() as tmp:
        for sub, n, archived in LAYOUT:
            for k in range(n):
                task = make_task(scope, sub, idx, rng, tmp)
                is_archived = k < archived
                if is_archived:
                    task.set_system_tags(["archived"])
                task.mark_completed(force=True)
                manifest["tasks"].append(
                    {"id": task.id, "name": f"scratch-{idx:02d}", "project": scope.scoped(sub), "archived": is_archived}
                )
                print(f"created {task.id} {scope.scoped(sub)} / scratch-{idx:02d} archived={is_archived}")
                idx += 1
        ds = Dataset.create(dataset_name="scratch-ds", dataset_project=scope.scoped("datasets"), dataset_version="1.0")
        ds._task.set_comment(COMMENT)
        with open("ds-0.bin", "wb") as f:  # relative path: the dataset records its add_files call in the task script
            f.write(os.urandom(1_000_000))
        ds.add_files("ds-0.bin")
        ds.upload()
        ds.finalize()
        manifest["datasets"].append({"id": ds.id, "project": ds._task.get_project_name()})
        print(f"created dataset version {ds.id} in {ds._task.get_project_name()}")
    with open(args.manifest, "w") as f:
        json.dump(manifest, f, indent=2)


if __name__ == "__main__":
    main()
