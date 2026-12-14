#!/usr/bin/env python3
"""Publish the daily load-time table to its Kibana dashboard, ready to copy into Confluence.

Reads the latest result of every monitored dashboard from Elasticsearch (the collector's read-only key)
and writes the table, as markdown, into the Markdown panel of the dashboard "FDB ES Operational
Visibility Load-Times". Kibana shows that markdown as a real table, so selecting it and pasting into
Confluence or Word gives a real table.

Writing a panel needs a key that can write visualizations in the space. That is a SEPARATE key (create it
with es/api_key_report_publisher.json), kept in the AWS secret as `report_kibana_api_key`; it is never
the collector's key. For a first test it can be given with --kibana-api-key.

Usage:
    python scripts/publish_report.py --dry-run          # print the table, publish nothing
    python scripts/publish_report.py                    # publish it
    python scripts/publish_report.py --tz America/Chicago     # the default is America/New_York
"""
from __future__ import annotations

import argparse
import os
import sys
from typing import Any, Dict, List, Optional

import requests

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from dhm import daily_report as dr  # noqa: E402
from dhm.config import load_settings, tls_verify  # noqa: E402
from dhm.secrets import bundle_get, describe_sources, load_aws_bundle, resolve_connection  # noqa: E402

PANEL = "report-table"            # name of the Markdown panel in build_monitor_dashboard.py


def fetch_rows(base: str, api_key: str, verify: Any, hours: int, tz) -> List[dr.Row]:
    resp = requests.post(f"{base}/{dr.INDEX}/_search", json=dr.build_query(hours), verify=verify, timeout=120,
                         headers={"Authorization": f"ApiKey {api_key}"})
    if resp.status_code != 200:
        raise SystemExit(f"ERROR: HTTP {resp.status_code} from Elasticsearch ({dr.INDEX}/_search)")
    return dr.rows_from_response(resp.json(), tz)


def panel_object(markdown_text: str) -> Dict[str, Any]:
    import build_monitor_dashboard as bd
    return bd.markdown(PANEL, "Daily load-time table", markdown_text, 12)


def publish(kibana: str, space: str, api_key: str, markdown_text: str, verify: Any = True,
            session: Optional[Any] = None) -> str:
    """Write the markdown into the panel (create or overwrite) and return the object id."""
    obj = panel_object(markdown_text)
    prefix = "" if space in ("", "default") else f"/s/{space}"
    http = session or requests
    resp = http.post(f"{kibana}{prefix}/api/saved_objects/visualization/{obj['id']}", params={"overwrite": "true"},
                     headers={"Authorization": f"ApiKey {api_key}", "kbn-xsrf": "dhm", "Content-Type": "application/json"},
                     json={"attributes": obj["attributes"], "references": obj["references"]}, verify=verify, timeout=60)
    if resp.status_code in (401, 403):
        raise SystemExit(f"ERROR: Kibana answered HTTP {resp.status_code}: the key may not write visualizations in the "
                         f"'{space}' space. Create it with es/api_key_report_publisher.json (see command.md).")
    if resp.status_code == 404:
        raise SystemExit("ERROR: Kibana answered HTTP 404: check kibana_url and the space name.")
    if resp.status_code >= 300:
        raise SystemExit(f"ERROR: Kibana answered HTTP {resp.status_code} when writing the panel.")
    return obj["id"]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--settings", default="config/settings.yaml")
    ap.add_argument("--hours", type=int, default=dr.DEFAULT_HOURS, help="only dashboards with a result in this many hours")
    ap.add_argument("--tz", default=None, help="time zone of 'Time of run' and the date (default: %s)" % dr.DEFAULT_TIMEZONE)
    ap.add_argument("--dry-run", action="store_true", help="print the table and publish nothing")
    ap.add_argument("--out", default=None, help="also write the markdown to this file")
    ap.add_argument("--kibana-api-key", default=None, help="the publisher key, for a first test (otherwise the AWS secret)")
    ap.add_argument("--es-api-key", default=None)
    ap.add_argument("--es-url", default=None)
    ap.add_argument("--kibana-url", default=None)
    ap.add_argument("--aws-secret-id", default=None)
    args = ap.parse_args()

    try:
        tz = dr.resolve_timezone(args.tz)
    except ValueError as exc:
        ap.error(str(exc))
    settings = load_settings(args.settings)
    if args.aws_secret_id:
        settings.aws_secret_id = args.aws_secret_id
    sources = resolve_connection(settings, cli_es_api_key=args.es_api_key, cli_kibana_url=args.kibana_url,
                                 cli_es_url=args.es_url)
    print(f"Connection: {describe_sources(sources)}", file=sys.stderr)
    es = settings.elasticsearch
    if not es.base_url or not es.api_key:
        print("ERROR: no Elasticsearch URL or API key resolved.", file=sys.stderr)
        return 2

    rows = fetch_rows(es.base_url, es.api_key, tls_verify(settings, es.verify_tls), args.hours, tz)
    text = dr.render_markdown(rows)
    print(f"{len(rows)} dashboards; times in {args.tz or dr.DEFAULT_TIMEZONE}", file=sys.stderr)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text)
    if args.dry_run:
        print(text, end="")
        return 0
    if not rows:
        print("ERROR: no results in the time range; nothing published (the old table is kept).", file=sys.stderr)
        return 1

    key = args.kibana_api_key or bundle_get(load_aws_bundle(settings), "report_api_key")
    if not key:
        print("ERROR: no publisher key. Put `report_kibana_api_key` in the AWS secret (create the key with "
              "es/api_key_report_publisher.json), or pass --kibana-api-key for a first test.", file=sys.stderr)
        return 2
    if not settings.kibana.base_url:
        print("ERROR: no Kibana URL resolved.", file=sys.stderr)
        return 2
    object_id = publish(settings.kibana.base_url, settings.kibana_space, key, text,
                        tls_verify(settings, settings.kibana.verify_tls))
    print(f"Published {len(rows)} rows to the panel {object_id} in space '{settings.kibana_space}'.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
