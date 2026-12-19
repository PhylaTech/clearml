"""Thin wrappers over the ClearML SDK session.

`Client` is read-only: only `get_*` actions (including `*.get_all*`) pass its guard.
`WriteClient` adds an explicit allow-list of mutating actions and is only constructed by the
cleanup execute and property-writing paths, so a report can never mutate anything.
"""

import os
import time
from typing import Any, FrozenSet, Iterator, Optional, Set, Tuple

import requests

from clearml import Task
from clearml.backend_api import Session


PAGE_SIZE = 500
MAX_ATTEMPTS = 6
RETRY_STATUS = (429, 502, 503, 504)
TRANSIENT = (requests.exceptions.Timeout, requests.exceptions.ConnectionError, requests.exceptions.ChunkedEncodingError)
_sleep = time.sleep  # replaced in tests


ENV_OVERRIDES = ("CLEARML_CONFIG_FILE", "CLEARML_API_HOST", "CLEARML_API_ACCESS_KEY", "CLEARML_API_SECRET_KEY")


def config_source() -> dict:
    """Which standard SDK overrides are in effect. Names and the config path only, never key values."""
    env = [k for k in ENV_OVERRIDES if os.environ.get(k)]
    return {
        "config_file": os.environ.get("CLEARML_CONFIG_FILE") or "~/clearml.conf (SDK default)",
        "env_overrides_set": env,
    }


class ApiError(RuntimeError):
    pass


class Client:
    WRITE_ACTIONS: FrozenSet[Tuple[str, str]] = frozenset()
    # Calls that must not be re-sent after an ambiguous failure (timeout, dropped connection, 5xx): the server
    # may already have acted, and a blind second send could lose information or act twice.
    RETRY_UNSAFE: FrozenSet[Tuple[str, str]] = frozenset()

    def __init__(self, session: Optional[Session] = None, timeout: Optional[float] = None) -> None:
        # the SDK's default session, as the other clearml CLIs use it: same configuration and credentials
        self.session = session or Task._get_default_session()
        self.api_calls = 0  # requests sent, including retries, for load reporting
        if timeout is not None:
            # The SDK uses a 10 s read timeout for the first request of a session and 300 s after. These are
            # private SDK attributes, set on the instance so only this client is affected.
            self.session._session_initial_timeout = (3.0, timeout)
            self.session._session_timeout = (10.0, timeout)

    def _allowed(self, service: str, action: str) -> bool:
        return action.startswith("get_") or (service, action) in self.WRITE_ACTIONS

    @property
    def host(self) -> str:
        return self.session.host

    def call(self, service: str, action: str, **body: Any) -> dict:
        if not self._allowed(service, action):
            raise ApiError(f"{type(self).__name__} refused {service}.{action}")
        safe = (service, action) not in self.RETRY_UNSAFE
        what = f"{service}.{action}" + "".join(f" {k}={str(body[k])[:8]}" for k in ("task", "id") if body.get(k))
        reason = ""
        for attempt in range(MAX_ATTEMPTS):
            if attempt:
                _sleep(min(2**attempt, 30))
            self.api_calls += 1
            try:
                resp = self.session.send_request(service, action, method="post", json=body)
            except TRANSIENT as ex:
                reason = f"{type(ex).__name__}"
                if not safe:
                    raise ApiError(
                        f"{what}: {reason}; outcome unknown and not retried, check the entity before re-running"
                    ) from None
                continue
            if resp.status_code not in RETRY_STATUS:
                break
            reason = f"HTTP {resp.status_code}"
            # 429 means the request was refused before it ran, so even unsafe calls may be re-sent; 5xx is ambiguous
            if not safe and resp.status_code != 429:
                raise ApiError(f"{what}: {reason}; outcome unknown and not retried, check the entity before re-running")
        else:
            raise ApiError(f"{what}: gave up after {MAX_ATTEMPTS} attempts ({reason})")
        try:
            payload = resp.json()
        except ValueError:
            raise ApiError(f"{what}: HTTP {resp.status_code}, non-JSON body") from None
        code = payload.get("meta", {}).get("result_code")
        if code != 200:
            msg = payload.get("meta", {}).get("result_msg")
            raise ApiError(f"{service}.{action} failed: {code} {msg}")
        return payload.get("data") or {}

    def paginate(self, service: str, action: str, key: str, **body: Any) -> Iterator[dict]:
        page = 0
        while True:
            items = self.call(service, action, page=page, page_size=PAGE_SIZE, **body).get(key, [])
            yield from items
            if not items:  # a short page is not the end: the server may cap page_size below what we asked
                return
            page += 1

    def acting_identity(self) -> dict:
        """The company id the credentials act in, from the session token.

        On hosted ClearML the token's `tenant` claim is the acting company and `tiers` maps each
        company the user belongs to onto its tier. `identity.company` and `users.get_current_user.company`
        are the user's HOME company, which differs when the key was issued in another workspace.
        Without a tenant claim (self-hosted) the identity company is the acting one.
        """
        try:
            claims = self.session.get_decoded_token(self.session.token)
        except Exception:
            claims = {}
        ident = claims.get("identity") or {}
        return {
            "company_id": claims.get("tenant") or ident.get("company"),
            "identity_company": ident.get("company"),
            "identity_name": ident.get("company_name"),
            "tier": (claims.get("tiers") or {}).get(claims.get("tenant")),
        }

    def whoami(self) -> dict:
        user = self.call("users", "get_current_user")["user"]
        home = user.get("company") or {}
        acting = self.acting_identity()
        company_id = acting["company_id"] or home.get("id")
        known = {c["id"]: c for c in [home, *(user.get("companies") or [])] if c.get("id")}
        if acting["identity_company"]:
            known.setdefault(
                acting["identity_company"], {"id": acting["identity_company"], "name": acting["identity_name"]}
            )
        entry = known.get(company_id) or {}
        out = {
            "api_server": self.host,
            "user": user.get("name"),
            "role": user.get("role"),
            "company_id": company_id,
            "workspace": entry.get("name") or f"(name unavailable, id {company_id})",
            "tier": acting["tier"] or entry.get("tier") or "n/a",
            "config_source": config_source(),
        }
        if home.get("id") and home.get("id") != company_id:
            out["home_workspace"] = {
                "company_id": home["id"],
                "workspace": home.get("name"),
                "tier": home.get("tier") or "n/a",
            }
        return out


class WriteClient(Client):
    """Allow-listed mutations: cleanup (delete a task, trim its console log) and opt-in user properties."""

    # tasks.delete returns the file urls to remove only once: re-sending after an ambiguous failure would
    # answer "not found" and orphan the files. edit_hyper_params (replace none) and
    # events.clear_task_log (fixed threshold) give the same end state when repeated, so they may be retried.
    RETRY_UNSAFE = frozenset({("tasks", "delete")})
    WRITE_ACTIONS = frozenset(
        {
            ("tasks", "delete"),
            ("events", "clear_task_log"),
            ("tasks", "edit_hyper_params"),
        }
    )

    def __init__(
        self, session: Optional[Session] = None, allowed_ids: Optional[Set[str]] = None, timeout: Optional[float] = None
    ) -> None:
        super().__init__(session, timeout)
        self.allowed_ids = allowed_ids  # when set, every write must name a task in this vetted set

    def call(self, service: str, action: str, **body: Any) -> dict:
        if self.allowed_ids is not None and body.get("task") not in self.allowed_ids:
            raise ApiError(
                f"WriteClient refused {service}.{action}: task {str(body.get('task'))[:8]} is outside the vetted set"
            )
        return super().call(service, action, **body)
