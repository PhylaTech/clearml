"""Flat data model: an inventory Item plus any number of Usage measurements per item.

Every report dimension (project, task, type, age, archived, hidden, location) is a key on
one of these two records, so grouping is a plain sum and later stages (residual, cleanup,
publish) consume the same records.
"""

from datetime import datetime, timezone
from typing import Optional

import attr


@attr.s(auto_attribs=True)
class Item:
    kind: str  # task | dataset | model
    id: str
    name: str
    project: str
    last_update: Optional[datetime]
    archived: bool = False
    hidden: bool = False
    status: str = ""  # task status, e.g. published
    last_change: Optional[str] = None  # any edit, unlike last_update which tracks activity
    shared: bool = False  # owned by another company (public examples), not billed to us

    def age_days(self, now: Optional[datetime] = None) -> Optional[float]:
        if self.last_update is None:
            return None
        return ((now or datetime.now(timezone.utc)) - self.last_update).total_seconds() / 86400


@attr.s(auto_attribs=True)
class Usage:
    item_id: str
    category: str  # metrics | storage
    type: str  # scalars plots logs debug_samples | artifacts models debug_files
    location: str  # elasticsearch | hosted | bucket | local | unknown
    count: int = 0  # events, or files
    bytes: int = 0  # estimate (sampled, calibrated for metrics) or exact (content_size)
    method: str = "sampled"  # sampled | exact | unsized
    wire_bytes: int = 0  # metrics only: uncalibrated event JSON size
    unsized: int = 0  # files whose size could not be determined
    lower_bound: bool = False  # the event count hit a server limit: the real count is at least this


METRIC_TYPES = {
    "scalars": "training_stats_scalar",
    "plots": "plot",
    "logs": "log",
    "debug_samples": "training_debug_image",
}
