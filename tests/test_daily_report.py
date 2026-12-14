"""The daily load-time table: rows and markdown from an Elasticsearch response."""
import datetime as dt
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from dhm import daily_report as dr

UTC = dt.timezone.utc


def bucket(title, iso, ms, panels=None):
    src = {"@timestamp": iso, "load_time_ms": ms}
    if panels is not None:
        src["panels"] = [{"panel_title": t, "render_ms": r} for t, r in panels]
    return {"key": title, "latest": {"hits": {"hits": [{"_source": src}]}}}


def resp(*buckets):
    return {"aggregations": {"d": {"buckets": list(buckets)}}}


def test_seconds_have_one_decimal_and_no_trailing_zero():
    assert [dr.seconds(x) for x in (88000, 6600, 107500, 3000, 200, 19000, 12345)] == ["88", "6.6", "107.5", "3", "0.2", "19", "12.3"]


def test_the_columns_are_the_ones_in_the_confluence_table():
    assert dr.COLUMNS == ["Dashboard", "Load-Time", "Request/Ticket #", "Date", "Comments"]
    assert dr.TITLE == "FDB ES Operational Visibility Load-Times"


def test_a_fast_dashboard_is_one_line_in_seconds_with_the_date_and_time_of_run():
    rows = dr.rows_from_response(resp(bucket("Federal Overview", "2026-12-11T07:30:02Z", 6600, [("Agencies", 900)])), UTC)
    assert [(r.dashboard, r.load, r.date, r.run) for r in rows] == [("Federal Overview", "6.6 seconds", "11 Dec 2026", "Time of run: 0730")]


def test_a_slow_dashboard_lists_its_slowest_panels_after_the_overall_time():
    rows = dr.rows_from_response(resp(bucket("Priority Risks", "2026-12-11T07:30:40Z", 88000, [
        ("Header", 300), ("Oldest Open Vulnerabilities vizzy", 13000), ("Other", 2500),
        ("List of Open Findings for Vulnerability Records", 6000), ("Third", 4000)])), UTC)
    assert rows[0].load == ("88 seconds - Overall; 13 seconds - Oldest Open Vulnerabilities vizzy; "
                            "6 seconds - List of Open Findings for Vulnerability Records")


def test_panels_are_listed_only_for_a_dashboard_over_the_limit_and_only_if_slow_enough():
    fast = dr.rows_from_response(resp(bucket("CyHy Overview", "2026-12-11T07:30:00Z", 5000, [("p", 4500)])), UTC)
    assert fast[0].load == "5 seconds"                                       # under 6 s: no panels listed
    slow = dr.rows_from_response(resp(bucket("CyHy Overview", "2026-12-11T07:30:00Z", 7000, [("p", 2900)])), UTC)
    assert slow[0].load == "7 seconds"                                       # no panel reached 3 s


def test_a_dashboard_with_no_panels_recorded_still_gets_a_row():
    rows = dr.rows_from_response(resp(bucket("HVA Software", "2026-12-11T07:30:00Z", 9000)), UTC)
    assert rows[0].load == "9 seconds"


def test_the_named_dashboards_come_first_under_their_document_names_then_the_rest_alphabetically():
    rows = dr.rows_from_response(resp(
        bucket("SSVC Overview", "2026-12-11T07:30:00Z", 1000), bucket("Software Overview", "2026-12-11T07:30:00Z", 1000),
        bucket("agency Details", "2026-12-11T07:30:00Z", 1000), bucket("AIM Score Overview", "2026-12-11T07:30:00Z", 1000),
        bucket("Hardware Overview", "2026-12-11T07:30:00Z", 1000), bucket("Federal Overview", "2026-12-11T07:30:00Z", 1000),
        bucket("Vulnerability Overview", "2026-12-11T07:30:00Z", 1000), bucket("Misconfiguration Overview", "2026-12-11T07:30:00Z", 1000)), UTC)
    assert [r.dashboard for r in rows] == ["Federal Overview", "Hardware", "Software", "Open Misconfigurations", "Open Vulnerabilities",
                                           "agency Details", "AIM Score Overview", "SSVC Overview"]


def test_a_new_dashboard_the_monitor_starts_collecting_appears_under_its_own_title():
    rows = dr.rows_from_response(resp(bucket("Brand New Dashboard", "2026-12-11T07:30:00Z", 1200)), UTC)
    assert rows[0].dashboard == "Brand New Dashboard"


def test_the_time_zone_decides_the_date_and_the_time_of_run():
    b = bucket("Federal Overview", "2026-12-11T02:30:00Z", 1000)
    utc = dr.rows_from_response(resp(b), UTC)[0]
    ny = dr.rows_from_response(resp(b), dr.resolve_timezone("America/New_York"))[0]
    assert (utc.date, utc.run) == ("11 Dec 2026", "Time of run: 0230")
    assert (ny.date, ny.run) == ("10 Dec 2026", "Time of run: 2130")


def test_a_bad_time_zone_is_refused_with_a_hint():
    with pytest.raises(ValueError, match="America/New_York"):
        dr.resolve_timezone("Not/AZone")
    assert dr.resolve_timezone(None) is not None


def test_the_report_defaults_to_eastern_time_whatever_the_host_zone_is():
    assert dr.DEFAULT_TIMEZONE == "America/New_York"
    b = bucket("Federal Overview", "2026-12-11T12:30:00Z", 1000)
    r = dr.rows_from_response(resp(b), dr.resolve_timezone(None))[0]
    assert r.run == "Time of run: 0730"            # 12:30 UTC is 07:30 in New York in December


def test_markdown_is_a_table_with_the_header_a_separator_a_blank_ticket_cell_and_escaped_pipes():
    rows = dr.rows_from_response(resp(bucket("Priority Risks", "2026-12-11T07:30:40Z", 88000, [("a|b", 13000)])), UTC)
    lines = dr.render_markdown(rows).splitlines()
    assert lines[0] == "| Dashboard | Load-Time | Request/Ticket # | Date | Comments |"
    assert lines[1] == "|---|---|---|---|---|"
    assert lines[2] == "| Priority Risks | 88 seconds - Overall; 13 seconds - a\\|b |  | 11 Dec 2026 | Time of run: 0730 |"
    assert all(l.startswith("| ") and l.endswith(" |") for l in lines if not l.startswith("|--"))


def test_the_query_asks_for_the_latest_result_and_the_panel_timings_over_the_range():
    q = dr.build_query(24)
    assert q["query"]["range"]["@timestamp"]["gte"] == "now-24h" and q["size"] == 0
    hits = q["aggs"]["d"]["aggs"]["latest"]["top_hits"]
    assert hits["size"] == 1 and hits["sort"] == [{"@timestamp": {"order": "desc"}}]
    assert set(hits["_source"]["includes"]) == {"@timestamp", "load_time_ms", "panels.panel_title", "panels.render_ms"}


def test_an_empty_response_gives_no_rows_and_a_header_only_table():
    assert dr.rows_from_response({}, UTC) == []
    assert len(dr.render_markdown([]).splitlines()) == 2
