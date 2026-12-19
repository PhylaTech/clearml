"""Files that an event refers to: debug sample images and images embedded in plots.

The server stores these files outside Elasticsearch and `tasks.delete` does not return them, so both the
estimate (what the files weigh) and cleanup (which files to remove) read them from the events here.
"""

import json
from typing import Dict, List, Optional
from urllib.parse import urlparse

FILE_EVENT_TYPES = {"debug_files": "training_debug_image", "plot_files": "plot"}


def _is_url(value: Optional[str]) -> bool:
    return bool(value) and urlparse(value).scheme in ("http", "https", "s3", "gs", "azure", "file")


def event_file_urls(event: Dict) -> List[str]:
    """File urls of one event: its `url` (debug sample) or the image sources of a plot's layout."""
    urls = [event["url"]] if _is_url(event.get("url")) else []
    if event.get("plot_str"):
        try:
            layout = json.loads(event["plot_str"]).get("layout") or {}
            urls += [i["source"] for i in layout.get("images") or [] if _is_url(i.get("source"))]
        except (ValueError, AttributeError, TypeError):
            pass  # a plot that is not plotly JSON has no files
    return urls


def entity_file_urls(read, entity_id: str, is_model: bool = False, batch_size: int = 200) -> List[str]:
    """Every file url referenced by the debug sample and plot events of a task or a model."""
    urls = set()
    for event_type in FILE_EVENT_TYPES.values():
        scroll_id, previous = None, None
        while True:
            body = {"task": entity_id, "event_type": event_type, "batch_size": batch_size, "model_events": is_model}
            if scroll_id:
                body["scroll_id"] = scroll_id
            data = read.call("events", "get_task_events", **body)
            events = data.get("events") or []
            page = json.dumps(events, sort_keys=True)
            for event in events:
                urls.update(event_file_urls(event))
            scroll_id = data.get("scroll_id")
            # a short page ends the scroll; so does a repeated one (plot events are returned again on every scroll)
            if len(events) < batch_size or not scroll_id or page == previous:
                break
            previous = page
    return sorted(urls)
