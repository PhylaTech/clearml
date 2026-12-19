"""Read-only: show what the API stored for every task and model under a scratch project, and scan the
full stored JSON for anything that identifies this machine (host name, user name, home dir, local paths).

Usage: python inspect_scratch.py --project "My scratch project"
"""

import argparse
import getpass
import json
import os
import socket
import tempfile

from clearml.cli.storage.client import Client
from clearml.cli.storage.guard import scope_project_ids


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--project", required=True)
    args = p.parse_args()
    c = Client()
    who = c.whoami()
    scope = scope_project_ids(c, args.project)
    print(f"workspace {who['workspace']}; {len(scope)} projects under {args.project!r}")
    tasks = c.call("tasks", "get_all_ex", project=list(scope), search_hidden=True, page=0, page_size=500).get(
        "tasks", []
    )
    models = c.call("models", "get_all_ex", project=list(scope), search_hidden=True, page=0, page_size=500).get(
        "models", []
    )
    needles = {
        socket.gethostname(),
        socket.gethostname().split(".")[0],
        getpass.getuser(),
        os.path.expanduser("~"),
        "/Users",
    }
    needles |= {os.getcwd(), tempfile.gettempdir(), "/var/folders", "/tmp", "scratch-cwd-"}
    leaks = []
    for t in tasks:
        blob = json.dumps(t)
        leaks += [(t["id"][:8], n) for n in needles if n and n in blob]
        s = t.get("script") or {}
        ex = t.get("execution") or {}
        print(
            f"{t['id'][:8]} {scope.get(t['project'] if isinstance(t['project'], str) else t['project']['id'], '?')[-30:]:<30} "
            f"{t['name']:<12} status={t['status']} sys_tags={t.get('system_tags')} repo={s.get('repository')!r} "
            f"entry={s.get('entry_point')!r} reqs={s.get('requirements')} diff={bool(s.get('diff'))} "
            f"runtime={t.get('runtime')} comment={t.get('comment')!r} hyperparams={list(t.get('hyperparams') or {})} "
            f"artifacts={[(a.get('key'), a.get('content_size'), (a.get('uri') or '').split('/')[2]) for a in ex.get('artifacts', [])]} "
            f"last_change={'yes' if t.get('last_change') else 'NO'}"
        )
    for m in models:
        leaks += [(m["id"][:8], n) for n in needles if n and n in json.dumps(m)]
        print(
            f"model {m['id'][:8]} {m['name']} uri_host={(m.get('uri') or '').split('/')[2:3]} comment={m.get('comment')!r}"
        )
    print(f"tasks={len(tasks)} models={len(models)}")
    print(
        f"machine-identifying strings found in stored task/model JSON: {len(leaks)}"
        + (f" {leaks[:5]}" if leaks else "")
    )


if __name__ == "__main__":
    main()
