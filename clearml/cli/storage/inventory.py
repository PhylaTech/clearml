"""Enumerate projects, tasks (incl. hidden and archived), models and dataset versions."""

from datetime import datetime
from typing import Dict, List, Optional

from dateutil import parser as dateparser

from clearml.cli.storage.client import Client
from clearml.cli.storage.model import Item


TASK_FIELDS = [
    "id", "name", "project", "last_update", "last_change", "tags", "system_tags", "status", "type", "company",
    "execution.artifacts", "models.output.model",
]  # fmt: skip
MODEL_FIELDS = ["id", "name", "project", "last_update", "created", "system_tags", "uri", "company"]


def output_model_ids(task: dict) -> List[str]:
    """Ids of a task's output models. The API returns each as {"id": ...} when expanded, or as a bare id."""
    ids = []
    for ref in (task.get("models") or {}).get("output") or []:
        model = ref.get("model")
        model_id = model.get("id") if isinstance(model, dict) else model
        if model_id:
            ids.append(model_id)
    return ids


def _ts(value: Optional[str]) -> Optional[datetime]:
    return dateparser.parse(value) if value else None


def _task_kind(system_tags: List[str], tags: List[str]) -> str:
    if "clearml-storage-usage" in tags:
        return "report"  # this tool's own "Storage usage" task: own line in the report, never a cleanup target
    return "dataset" if "dataset" in system_tags else "task"


def _is_hidden(system_tags: List[str], project_name: str) -> bool:
    # server hides entities tagged "hidden" and anything under a dot-prefixed project (.datasets, .pipelines)
    return "hidden" in system_tags or any(p.startswith(".") for p in project_name.split("/"))


class Inventory:
    def __init__(self, client: Client, company_id: str, include_shared: bool = False) -> None:
        self.projects: Dict[str, str] = {}
        self.items: List[Item] = []
        self.artifacts: Dict[str, List[dict]] = {}  # task id -> output artifacts
        self.model_uris: Dict[str, str] = {}
        self.output_models: Dict[str, List[str]] = {}  # task id -> ids of its output models
        self.shared_excluded = {"projects": 0, "tasks": 0, "models": 0}
        self._load(client, company_id, include_shared)

    def _own(self, entity: dict, company_id: str, include_shared: bool, what: str) -> bool:
        # Own means the entity's company is the acting company. Public examples carry an empty
        # company, and entities of other companies are shared too: neither is billed to us.
        company = (entity.get("company") or {}).get("id")
        shared = company != company_id
        if shared and not include_shared:
            self.shared_excluded[what] += 1
            return False
        return True

    def _load(self, client: Client, company_id: str, include_shared: bool) -> None:
        for p in client.paginate(
            "projects", "get_all_ex", "projects", search_hidden=True, only_fields=["id", "name", "company"]
        ):
            if self._own(p, company_id, include_shared, "projects"):
                self.projects[p["id"]] = p["name"]

        for t in client.paginate("tasks", "get_all_ex", "tasks", search_hidden=True, only_fields=TASK_FIELDS):
            if not self._own(t, company_id, include_shared, "tasks"):
                continue
            tags = t.get("system_tags") or []
            project = self.projects.get((t.get("project") or {}).get("id"), "(no project)")
            self.items.append(
                Item(
                    kind=_task_kind(tags, t.get("tags") or []),
                    id=t["id"],
                    name=t.get("name", ""),
                    project=project,
                    last_update=_ts(t.get("last_update")),
                    status=t.get("status", ""),
                    last_change=t.get("last_change"),
                    archived="archived" in tags,
                    hidden=_is_hidden(tags, project),
                )
            )
            outputs = [
                a for a in (t.get("execution") or {}).get("artifacts") or [] if a.get("mode", "output") == "output"
            ]
            if outputs:
                self.artifacts[t["id"]] = outputs
            models = output_model_ids(t)
            if models:
                self.output_models[t["id"]] = models

        for m in client.paginate("models", "get_all_ex", "models", only_fields=MODEL_FIELDS):
            if not self._own(m, company_id, include_shared, "models"):
                continue
            tags = m.get("system_tags") or []
            project = self.projects.get((m.get("project") or {}).get("id"), "(no project)")
            self.items.append(
                Item(
                    kind="model",
                    id=m["id"],
                    name=m.get("name", ""),
                    project=project,
                    last_update=_ts(m.get("last_update") or m.get("created")),
                    archived="archived" in tags,
                    hidden=_is_hidden(tags, project),
                )
            )
            if m.get("uri"):
                self.model_uris[m["id"]] = m["uri"]

    def counts(self) -> Dict[str, int]:
        kinds = [i.kind for i in self.items]
        return {
            "projects": len({i.project for i in self.items}),  # holding scanned items, so it follows --project
            "tasks": kinds.count("task"),
            "dataset_versions": kinds.count("dataset"),
            "report_tasks": kinds.count("report"),
            "models": kinds.count("model"),
            "archived": sum(i.archived for i in self.items),
            "hidden": sum(i.hidden for i in self.items),
        }
