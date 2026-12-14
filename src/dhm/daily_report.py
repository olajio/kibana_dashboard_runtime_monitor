"""The daily load-time table the team pastes into Confluence, built from the collector's results.

Pure functions only: given the Elasticsearch response they return rows and a markdown table; nothing
here talks to Elasticsearch or Kibana (scripts/publish_report.py does that). The table has the columns
of the Confluence document, one row per monitored dashboard, from each dashboard's latest result.
"""
from __future__ import annotations

import datetime as dt
from typing import Any, Dict, List, NamedTuple, Optional

TITLE = "FDB ES Operational Visibility Load-Times"
COLUMNS = ["Dashboard", "Load-Time", "Request/Ticket #", "Date", "Comments"]

# The first rows are the dashboards the Confluence document already has, under the names it uses (Kibana
# title -> name in the document). Every other dashboard that has a result follows, alphabetically, under its
# Kibana title, so a dashboard added to the monitor appears without a change here.
NAMES = [("Federal Overview", "Federal Overview"), ("Priority Risks", "Priority Risks"),
         ("Hardware Overview", "Hardware"), ("Software Overview", "Software"),
         ("Misconfiguration Overview", "Open Misconfigurations"),
         ("Remediated Vulnerabilities", "Remediated Vulnerabilities"),
         ("Vulnerability Overview", "Open Vulnerabilities")]

# A dashboard that took at least MIN_DASHBOARD_S lists its slowest panels: up to MAX_PANELS, each of at least MIN_PANEL_S.
MIN_DASHBOARD_S, MIN_PANEL_S, MAX_PANELS = 6, 3, 2
DEFAULT_HOURS = 24
DEFAULT_TIMEZONE = "America/New_York"      # the report is kept in Eastern time, whatever the host or the reader's zone is
INDEX = "dashboard-health-monitor*"
TIME_FIELD = "@timestamp"


class Row(NamedTuple):
    order: int
    sort_name: str
    dashboard: str          # the name shown
    load: str               # "88 seconds - Overall; 13 seconds - <slowest panel>"
    date: str               # "11 Dec 2026"
    run: str                # "Time of run: 0730"


def build_query(hours: int = DEFAULT_HOURS) -> Dict[str, Any]:
    """The latest result of every dashboard in the last `hours` hours, with the panel timings."""
    return {"size": 0,
            "query": {"range": {TIME_FIELD: {"gte": f"now-{int(hours)}h"}}},
            "aggs": {"d": {"terms": {"field": "dashboard_title", "size": 100}, "aggs": {
                "latest": {"top_hits": {"size": 1, "sort": [{TIME_FIELD: {"order": "desc"}}],
                                        "_source": {"includes": [TIME_FIELD, "load_time_ms",
                                                                 "panels.panel_title", "panels.render_ms"]}}}}}}}


def seconds(ms: float) -> str:
    """88000 -> '88', 6600 -> '6.6': one decimal, and no '.0'."""
    text = f"{ms / 1000.0:.1f}"
    return text[:-2] if text.endswith(".0") else text


def resolve_timezone(name: Optional[str]) -> dt.tzinfo:
    """An IANA name such as 'America/New_York'; Eastern time (DEFAULT_TIMEZONE) when none is given."""
    name = name or DEFAULT_TIMEZONE
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception as exc:                                              # unknown name or no tz database
        raise ValueError(f"unknown time zone {name!r}: use a name like 'America/New_York' or 'UTC'") from exc


def _parse_time(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(dt.timezone.utc)


def rows_from_response(resp: Dict[str, Any], tz: dt.tzinfo) -> List[Row]:
    """One row per dashboard in the response, ordered: the named ones first, then the rest by name."""
    order = {title: i for i, (title, _label) in enumerate(NAMES)}
    label = dict(NAMES)
    rows: List[Row] = []
    for bucket in ((resp.get("aggregations") or {}).get("d") or {}).get("buckets", []):
        hits = (((bucket.get("latest") or {}).get("hits") or {}).get("hits")) or []
        if not hits:
            continue
        src = hits[0].get("_source") or {}
        title = bucket["key"]
        ms = src.get("load_time_ms") or 0
        when = _parse_time(src[TIME_FIELD]).astimezone(tz)
        panels = sorted((p for p in (src.get("panels") or []) if (p.get("render_ms") or 0) >= MIN_PANEL_S * 1000),
                        key=lambda p: -p["render_ms"])[:MAX_PANELS] if ms >= MIN_DASHBOARD_S * 1000 else []
        parts = [f"{seconds(ms)} seconds" + (" - Overall" if panels else "")]
        parts += [f"{seconds(p['render_ms'])} seconds - {p.get('panel_title') or 'panel'}" for p in panels]
        rows.append(Row(order.get(title, 1000), title.lower(), label.get(title, title), "; ".join(parts),
                        when.strftime("%d %b %Y"), "Time of run: " + when.strftime("%H%M")))
    return sorted(rows, key=lambda r: (r.order, r.sort_name))


def _cell(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ").strip()


def render_markdown(rows: List[Row]) -> str:
    """The markdown table. Kibana's Markdown panel shows it as a real table, which pastes as a table."""
    lines = ["| " + " | ".join(COLUMNS) + " |", "|" + "|".join(["---"] * len(COLUMNS)) + "|"]
    lines += [f"| {_cell(r.dashboard)} | {_cell(r.load)} |  | {r.date} | {r.run} |" for r in rows]
    return "\n".join(lines) + "\n"


def placeholder_markdown() -> str:
    """What the panel says before the first publish."""
    return ("**No table has been published yet.**\n\nOn the collector host run "
            "`python scripts/publish_report.py`, then refresh this page.\n")
