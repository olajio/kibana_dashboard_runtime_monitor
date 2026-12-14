#!/usr/bin/env python3
"""Per-dashboard load-time baseline from what the collector has already written, and the
per-dashboard limits to put in config/thresholds.yaml.

The global limits (degraded at 30 s, failed at 120 s) cannot describe dashboards that range from
0.2 s to 170 s, so each dashboard gets its own, judged against what it normally does.

A baseline must describe NORMAL behaviour, so these results are left out:
  - runs in which several dashboards had not-ok panels at the same time (a platform outage or
    blip: in the 15 to 23 Nov data, one run had every dashboard at the 180 s timeout);
  - results with not-ok panels (a broken panel changes the load time: Agency Details' errored
    panel failed after about 18 s);
  - results with a load error, and results at the timeout (the real time is unknown: it was cut off).
It reports percentiles (median, p95, p99), not the maximum, which one bad result would set.

The limits leave headroom on purpose. A percentile describes what was seen, and the next busy
hour can be worse, so a dashboard is rated degraded only well beyond that: the largest of a floor
(45 s), 2.5 x its p95 and 1.5 x its p99. A dashboard that normally loads in a second is therefore
not flagged for a 26 s spike; it is flagged at 45 s. The floor, multipliers and failed floor are
options (--min-degraded-s, --multiplier, --p99-multiplier, --min-failed-s).

Read-only: three small queries with the collector's key.

A period when a dashboard was slow for a known reason (an incident, a data load, a change since
reverted) is not normal either: leave it out with --exclude START/END (repeatable; END is not
included). --trend prints the median per day for every dashboard, to find such periods.

Usage:
    python scripts/baseline.py                       # the table
    python scripts/baseline.py --yaml > config/thresholds.yaml
    python scripts/baseline.py --days 14 --timeout-s 300
    python scripts/baseline.py --trend --days 30     # median per dashboard per day
    python scripts/baseline.py --days 45 --exclude 2026-12-02/2026-12-13
"""
from __future__ import annotations

import argparse
import datetime as dt
import math
import os
import sys
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import requests

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from dhm.config import load_settings, tls_verify  # noqa: E402
from dhm.secrets import describe_sources, resolve_connection  # noqa: E402

INDEX = "dashboard-health-monitor"
PERCENTS = [50, 95, 99]


def _window(days: int) -> Dict[str, Any]:
    return {"range": {"@timestamp": {"gte": f"now-{days}d"}}}


def parse_exclusion(text: str) -> Dict[str, Any]:
    """'2026-12-02/2026-12-13' -> a range clause for [start, end). Dates or ISO date-times."""
    parts = text.split("/")
    if len(parts) != 2 or not all(parts):
        raise argparse.ArgumentTypeError(f"{text!r}: use START/END, e.g. 2026-12-02/2026-12-13")
    try:
        start, end = (dt.datetime.fromisoformat(x) for x in parts)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r}: START and END must be dates like 2026-12-02 or 2026-12-02T08:00:00")
    if start >= end:
        raise argparse.ArgumentTypeError(f"{text!r}: START must be before END")
    return {"range": {"@timestamp": {"gte": parts[0], "lt": parts[1]}}}


def _outside(exclude: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    return list(exclude or [])


def build_total_query(days: int, exclude: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    return {"size": 0, "track_total_hits": True,
            "query": {"bool": {"filter": [_window(days)], "must_not": _outside(exclude)}}}


def build_outage_query(days: int, min_dashboards: int, exclude: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Runs in which at least `min_dashboards` dashboards had not-ok panels."""
    return {"size": 0, "query": {"bool": {"filter": [_window(days)], "must_not": _outside(exclude)}},
            "aggs": {"runs": {
                "terms": {"field": "collector_run_id", "size": 10000},
                "aggs": {"bad": {"filter": {"range": {"panels_not_ok": {"gt": 0}}}},
                         "keep": {"bucket_selector": {"buckets_path": {"n": "bad>_count"},
                                                      "script": f"params.n >= {int(min_dashboards)}"}}}}}}


def outage_run_ids(resp: Dict[str, Any]) -> List[str]:
    return [b["key"] for b in ((resp.get("aggregations") or {}).get("runs") or {}).get("buckets", [])]


def _clean_results(days: int, timeout_s: float, exclude_runs: List[str],
                   exclude: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
    must_not: List[Dict[str, Any]] = [{"exists": {"field": "load_error"}}] + _outside(exclude)
    if exclude_runs:
        must_not.append({"terms": {"collector_run_id": exclude_runs}})
    return {"bool": {
        "filter": [_window(days), {"term": {"panels_not_ok": 0}},
                   {"range": {"load_time_ms": {"lt": int(timeout_s * 1000) - 1000}}}],
        "must_not": must_not}}


def build_stats_query(days: int, timeout_s: float, exclude_runs: List[str],
                      exclude: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    return {
        "size": 0, "track_total_hits": True,
        "query": _clean_results(days, timeout_s, exclude_runs, exclude),
        "aggs": {"runs": {"cardinality": {"field": "collector_run_id"}},
                 "by_dashboard": {"terms": {"field": "dashboard_title", "size": 200},
                                  "aggs": {"load": {"percentiles": {"field": "load_time_ms", "percents": PERCENTS}}}}},
    }


def build_trend_query(days: int, timeout_s: float, exclude_runs: List[str],
                      exclude: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    return {"size": 0, "query": _clean_results(days, timeout_s, exclude_runs, exclude),
            "aggs": {"by_dashboard": {"terms": {"field": "dashboard_title", "size": 200}, "aggs": {
                "day": {"date_histogram": {"field": "@timestamp", "calendar_interval": "day"}, "aggs": {
                    "p": {"percentiles": {"field": "load_time_ms", "percents": [50]}}}}}}}}


def format_trend(resp: Dict[str, Any]) -> str:
    """Median load time in seconds, one row per dashboard and one column per day (UTC)."""
    table: Dict[str, Dict[str, float]] = {}
    days: List[str] = []
    for b in ((resp.get("aggregations") or {}).get("by_dashboard") or {}).get("buckets", []):
        row: Dict[str, float] = {}
        for d in (b.get("day") or {}).get("buckets", []):
            if not d.get("doc_count"):
                continue
            label = str(d.get("key_as_string", ""))[5:10]
            row[label] = ((d.get("p") or {}).get("values") or {}).get("50.0") or 0.0
            if label not in days:
                days.append(label)
        table[b["key"]] = row
    days.sort()

    def level(row: Dict[str, float]) -> float:
        v = sorted(row.values())
        return v[len(v) // 2] if v else 0.0

    names = sorted(table, key=lambda n: -level(table[n]))
    out = ["median load time per day, seconds (UTC days, MM-DD); - = no clean result",
           f"{'dashboard':30} " + " ".join(f"{d:>6}" for d in days)]
    for n in names:
        out.append(f"{n[:30]:30} " + " ".join(f"{table[n][d] / 1000:6.1f}" if d in table[n] else f"{'-':>6}" for d in days))
    return "\n".join(out)


def _ceil5(seconds: float) -> int:
    return int(math.ceil(seconds / 5.0) * 5)


@dataclass
class Rule:
    """How limits are derived from a dashboard's percentiles. The defaults leave generous headroom:
    a result has to be well beyond what the dashboard has been seen to do before it is rated."""
    multiplier: float = 2.5          # degraded >= multiplier x p95 ...
    p99_multiplier: float = 1.5      # ... and >= p99_multiplier x p99 (spikes the p95 does not show)
    min_degraded_s: float = 45       # no dashboard is rated degraded under this, however fast it normally is
    min_failed_s: float = 90         # nor failed under this


def suggest(p95_s: float, p99_s: float, timeout_s: float = 180, rule: Optional[Rule] = None) -> Optional[Dict[str, int]]:
    """Limits in ms for a dashboard with these p95 and p99 load times.

    degraded = the largest of the floor, multiplier x p95 and p99_multiplier x p99; failed = twice
    that, but never under the failed floor; both rounded UP to 5 s, and failed kept 10 s under the
    timeout. None when degraded would not fit under the timeout: the dashboard needs a longer
    timeout before it can have limits."""
    rule = rule or Rule()
    cap = int(timeout_s) - 10
    degraded = max(_ceil5(rule.min_degraded_s), _ceil5(p95_s * rule.multiplier), _ceil5(p99_s * rule.p99_multiplier))
    if degraded >= cap:
        return None
    failed = max(_ceil5(rule.min_failed_s), _ceil5(2 * degraded))
    failed = max(min(failed, cap), degraded + 5)
    return {"degraded_over_ms": degraded * 1000, "failed_over_ms": min(failed, cap) * 1000}


def summarise(resp: Dict[str, Any], timeout_s: float, rule: Optional[Rule] = None) -> Dict[str, Any]:
    aggs = resp.get("aggregations") or {}
    rows: List[Dict[str, Any]] = []
    for b in (aggs.get("by_dashboard") or {}).get("buckets", []):
        pct = (b.get("load") or {}).get("values") or {}
        p50, p95, p99 = ((pct.get(f"{p}.0") or 0.0) / 1000.0 for p in PERCENTS)
        rows.append({"dashboard": b["key"], "results": b["doc_count"], "p50": p50, "p95": p95, "p99": p99,
                     "limits": suggest(p95, p99, timeout_s, rule)})
    rows.sort(key=lambda r: -r["p95"])
    total = resp.get("hits", {}).get("total", {})
    return {"runs": int((aggs.get("runs") or {}).get("value") or 0),
            "results": total.get("value", 0) if isinstance(total, dict) else int(total or 0), "rows": rows}


def rule_text(rule: Rule) -> str:
    return (f"degraded = the largest of {rule.min_degraded_s:g} s, {rule.multiplier:g} x p95 and "
            f"{rule.p99_multiplier:g} x p99; failed = twice that, at least {rule.min_failed_s:g} s, kept 10 s under "
            f"the timeout; rounded up to 5 s")


def format_report(s: Dict[str, Any], days: int, min_runs: int, timeout_s: float, total_results: int,
                  excluded_runs: int, rule: Optional[Rule] = None, windows: Optional[List[str]] = None) -> str:
    rule = rule or Rule()
    out = [f"last {days} days: {total_results} results; {s['results']} used "
           f"({total_results - s['results']} left out: {excluded_runs} outage run(s), results with not-ok "
           f"panels, load errors, and results at the {timeout_s:g} s timeout)"]
    if windows:
        out.append("periods left out by --exclude: " + ", ".join(windows) + " (not counted in the figures above)")
    out.append(f"runs contributing: {s['runs']}")
    if s["runs"] < min_runs:
        out.append(f"NOT YET A BASELINE: {s['runs']} run(s), want at least {min_runs}, spread over "
                   f"business hours, nights and a weekend.")
    out += ["", f"{'dashboard':42} {'n':>5} {'p50 s':>7} {'p95 s':>7} {'p99 s':>7} {'degraded>':>10} {'failed>':>8}  note"]
    for r in s["rows"]:
        lim = r["limits"]
        if lim:
            d, f, note = f"{lim['degraded_over_ms'] / 1000:.0f}s", f"{lim['failed_over_ms'] / 1000:.0f}s", ""
        else:
            d = f = "-"
            note = f"p95 too close to the {timeout_s:g} s timeout: raise timeout_ms first"
        out.append(f"{r['dashboard'][:42]:42} {r['results']:>5} {r['p50']:7.1f} {r['p95']:7.1f} {r['p99']:7.1f} "
                   f"{d:>10} {f:>8}  {note}")
    out += ["", f"limits: {rule_text(rule)}. `--yaml` prints them as config/thresholds.yaml."]
    return "\n".join(out)


def format_yaml(s: Dict[str, Any], days: int, timeout_s: float, rule: Optional[Rule], generated: str) -> str:
    rule = rule or Rule()
    lines = [f"# Per-dashboard load-time limits. Generated by scripts/baseline.py --yaml on {generated}",
             f"# from {days} days, {s['runs']} runs, {s['results']} results (outage runs, not-ok panels, load errors",
             f"# and timeouts left out). {rule_text(rule)}.",
             "# A dashboard not listed here uses the global limits. Review monthly: rerun the script and compare.",
             "thresholds:"]
    for r in s["rows"]:
        stats = f"p50 {r['p50']:.1f} s, p95 {r['p95']:.1f} s"
        if r["limits"]:
            lim = r["limits"]
            lines.append(f'  "{r["dashboard"]}": {{degraded_over_ms: {lim["degraded_over_ms"]}, '
                         f'failed_over_ms: {lim["failed_over_ms"]}}}   # {stats}')
        else:
            lines.append(f'  # "{r["dashboard"]}": {stats}, too close to the {timeout_s:g} s timeout: '
                         f'give it a longer timeout_ms, collect, then rerun')
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--settings", default="config/settings.yaml")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--min-runs", type=int, default=48)
    ap.add_argument("--timeout-s", type=float, default=180,
                    help="the collector's per-dashboard timeout, to leave out results cut off by it")
    ap.add_argument("--multiplier", type=float, default=Rule.multiplier, help="degraded limit >= multiplier x p95")
    ap.add_argument("--p99-multiplier", type=float, default=Rule.p99_multiplier, help="degraded limit >= this x p99")
    ap.add_argument("--min-degraded-s", type=float, default=Rule.min_degraded_s,
                    help="no dashboard is rated degraded under this many seconds")
    ap.add_argument("--min-failed-s", type=float, default=Rule.min_failed_s,
                    help="no dashboard is rated failed under this many seconds")
    ap.add_argument("--outage-dashboards", type=int, default=5,
                    help="leave out runs in which at least this many dashboards had not-ok panels")
    ap.add_argument("--yaml", action="store_true", help="print config/thresholds.yaml instead of the table")
    ap.add_argument("--trend", action="store_true",
                    help="print the median per dashboard per day instead of the table, to spot slow periods")
    ap.add_argument("--exclude", action="append", default=[], metavar="START/END",
                    help="leave out a period (END not included), e.g. 2026-12-02/2026-12-13; repeat for more")
    ap.add_argument("--es-api-key", default=None)
    ap.add_argument("--es-url", default=None)
    ap.add_argument("--aws-secret-id", default=None)
    args = ap.parse_args()
    rule = Rule(args.multiplier, args.p99_multiplier, args.min_degraded_s, args.min_failed_s)
    try:
        exclude = [parse_exclusion(x) for x in args.exclude]
    except argparse.ArgumentTypeError as exc:
        ap.error(str(exc))

    settings = load_settings(args.settings)
    if args.aws_secret_id:
        settings.aws_secret_id = args.aws_secret_id
    sources = resolve_connection(settings, cli_es_api_key=args.es_api_key, cli_es_url=args.es_url)
    print(f"Connection: {describe_sources(sources)}", file=sys.stderr)
    if not settings.elasticsearch.base_url or not settings.elasticsearch.api_key:
        print("ERROR: no Elasticsearch URL or API key resolved.", file=sys.stderr)
        return 2
    base = settings.elasticsearch.base_url
    headers = {"Authorization": f"ApiKey {settings.elasticsearch.api_key}"}
    verify = tls_verify(settings, settings.elasticsearch.verify_tls)

    def search(body: Dict[str, Any]) -> Dict[str, Any]:
        resp = requests.post(f"{base}/{INDEX}/_search", headers=headers, json=body, verify=verify, timeout=120)
        if resp.status_code != 200:
            raise SystemExit(f"ERROR: HTTP {resp.status_code} from {INDEX}/_search")
        return resp.json()

    outage = outage_run_ids(search(build_outage_query(args.days, args.outage_dashboards, exclude)))
    if args.trend:
        print(format_trend(search(build_trend_query(args.days, args.timeout_s, outage, exclude))))
        return 0
    total = search(build_total_query(args.days, exclude))["hits"]["total"]["value"]
    summary = summarise(search(build_stats_query(args.days, args.timeout_s, outage, exclude)),
                        args.timeout_s, rule)
    if args.yaml:
        print(format_yaml(summary, args.days, args.timeout_s, rule,
                          dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")), end="")
    else:
        print(format_report(summary, args.days, args.min_runs, args.timeout_s, total, len(outage), rule,
                            args.exclude))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
