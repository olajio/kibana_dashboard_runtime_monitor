"""baseline.py: what it leaves out, and the limits it suggests."""
import os
import sys

import yaml

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import baseline as bl
from dhm.config import Settings, dashboard_limits, threshold_problems


def bucket(title, n, p50, p95, p99):
    return {"key": title, "doc_count": n, "load": {"values": {"50.0": p50, "95.0": p95, "99.0": p99}}}


def reply(*buckets, runs=300, total=1000):
    return {"hits": {"total": {"value": total}},
            "aggregations": {"runs": {"value": runs}, "by_dashboard": {"buckets": list(buckets)}}}


# ---------------------------------------------------------------------- what is left out
def test_the_stats_query_leaves_out_not_ok_results_errors_timeouts_and_outage_runs():
    q = bl.build_stats_query(14, 180, ["run-a", "run-b"])["query"]["bool"]
    assert {"term": {"panels_not_ok": 0}} in q["filter"]
    assert {"range": {"load_time_ms": {"lt": 179000}}} in q["filter"]          # under the cut-off, not at it
    assert {"exists": {"field": "load_error"}} in q["must_not"]
    assert {"terms": {"collector_run_id": ["run-a", "run-b"]}} in q["must_not"]


def test_with_no_outage_runs_there_is_no_empty_terms_filter():
    q = bl.build_stats_query(14, 180, [])["query"]["bool"]
    assert all("terms" not in c for c in q["must_not"])


def test_the_timeout_cut_off_follows_the_timeout_in_use():
    q = bl.build_stats_query(14, 300, [])["query"]["bool"]
    assert {"range": {"load_time_ms": {"lt": 299000}}} in q["filter"]


def test_outage_runs_are_those_with_several_dashboards_not_ok():
    q = bl.build_outage_query(14, 5)
    sel = q["aggs"]["runs"]["aggs"]["keep"]["bucket_selector"]
    assert sel["script"] == "params.n >= 5" and sel["buckets_path"] == {"n": "bad>_count"}
    resp = {"aggregations": {"runs": {"buckets": [{"key": "r1", "doc_count": 22}, {"key": "r2", "doc_count": 22}]}}}
    assert bl.outage_run_ids(resp) == ["r1", "r2"]
    assert bl.outage_run_ids({}) == []


def test_it_reports_percentiles_and_never_the_maximum():
    q = bl.build_stats_query(14, 180, [])
    p = q["aggs"]["by_dashboard"]["aggs"]["load"]["percentiles"]
    assert p["percents"] == [50, 95, 99]
    assert "max" not in str(q["aggs"]).replace("percentiles", "")


# ---------------------------------------------------------------------- suggested limits
def test_a_fast_dashboard_is_not_rated_degraded_for_a_spike_under_the_floor():
    # normally 0.7 s; a 26 s spike (seen on HVA System Boundaries) must not be rated degraded
    lim = bl.suggest(1.2, 2.7)
    assert lim == {"degraded_over_ms": 45000, "failed_over_ms": 90000}
    assert 26200 < lim["degraded_over_ms"]


def test_the_p99_keeps_a_spiky_dashboard_clear_of_its_own_spikes():
    # Hardware Overview: p95 11.7 s but p99 32.3 s, and it has been seen at 27 s and 42 s
    lim = bl.suggest(11.7, 32.3)
    assert lim == {"degraded_over_ms": 50000, "failed_over_ms": 100000}
    assert lim["degraded_over_ms"] > 42326


def test_the_p95_term_sets_the_limit_for_a_dashboard_with_a_tight_tail():
    assert bl.suggest(47.1, 60, timeout_s=300) == {"degraded_over_ms": 120000, "failed_over_ms": 240000}


def test_failed_is_kept_under_the_timeout_and_above_degraded():
    assert bl.suggest(35.2, 64.7) == {"degraded_over_ms": 100000, "failed_over_ms": 170000}   # 2 x 100 would be 200 s
    for p95, p99 in ((0.1, 0.2), (1, 3), (10, 30), (30, 55), (50, 60)):
        lim = bl.suggest(p95, p99)
        assert lim and lim["failed_over_ms"] > lim["degraded_over_ms"]
        assert lim["failed_over_ms"] <= 170000


def test_a_dashboard_too_close_to_the_timeout_gets_no_limits():
    assert bl.suggest(80.3, 113.7) is None                                                  # 2.5 x 80.3 = 205 s, over a 180 s timeout
    assert bl.suggest(80.3, 113.7, timeout_s=300) == {"degraded_over_ms": 205000, "failed_over_ms": 290000}
    assert bl.suggest(173.1, 174.9) is None


def test_the_floors_and_multipliers_can_be_changed():
    rule = bl.Rule(multiplier=1.5, p99_multiplier=1.0, min_degraded_s=30, min_failed_s=60)
    assert bl.suggest(1.2, 2.7, rule=rule) == {"degraded_over_ms": 30000, "failed_over_ms": 60000}
    assert bl.suggest(33.8, 40, rule=rule) == {"degraded_over_ms": 55000, "failed_over_ms": 110000}


# ---------------------------------------------------------------------- output
def test_rows_are_slowest_first_and_slow_ones_say_why_they_have_no_limits():
    s = bl.summarise(reply(bucket("Fast", 500, 300, 500, 900), bucket("Slow", 500, 143000, 173100, 175000)), 180)
    assert [r["dashboard"] for r in s["rows"]] == ["Slow", "Fast"]
    text = bl.format_report(s, 14, 48, 180, 1000, 1)
    assert "raise timeout_ms first" in text and "1 outage run(s)" in text


def test_a_short_window_says_it_is_not_yet_a_baseline():
    s = bl.summarise(reply(bucket("A", 10, 300, 500, 900), runs=10), 180)
    assert "NOT YET A BASELINE" in bl.format_report(s, 14, 48, 180, 20, 0)


def test_the_yaml_is_loadable_and_passes_the_collectors_own_validation():
    s = bl.summarise(reply(bucket("Fast", 500, 300, 500, 900), bucket("Vulnerability Overview", 500, 20000, 35200, 64700),
                           bucket("Slow", 500, 143000, 173100, 175000)), 180)
    text = bl.format_yaml(s, 14, 180, None, "2026-11-24")
    data = yaml.safe_load(text)["thresholds"]
    assert set(data) == {"Fast", "Vulnerability Overview"}                  # "Slow" is a comment, not an entry
    assert "too close to the 180 s timeout" in text
    st = Settings()
    st.collector.thresholds = data
    assert threshold_problems(st) == ([], [])
    assert dashboard_limits(st, "Vulnerability Overview")["failed_over_ms"] == 170000


# ---------------------------------------------------------------------- excluded periods and the trend
import argparse

import pytest


def test_an_excluded_period_is_a_half_open_range():
    c = bl.parse_exclusion("2026-12-02/2026-12-13")
    assert c == {"range": {"@timestamp": {"gte": "2026-12-02", "lt": "2026-12-13"}}}
    assert bl.parse_exclusion("2026-12-02T08:00:00/2026-12-02T20:00:00")["range"]["@timestamp"]["lt"] == "2026-12-02T20:00:00"


@pytest.mark.parametrize("bad", ["2026-12-02", "a/b", "2026-12-13/2026-12-02", "2026-12-02/", "/2026-12-02", "1/2/3"])
def test_a_bad_exclusion_is_refused(bad):
    with pytest.raises(argparse.ArgumentTypeError):
        bl.parse_exclusion(bad)


def test_the_excluded_period_is_left_out_of_every_query():
    ex = [bl.parse_exclusion("2026-12-02/2026-12-13")]
    for q in (bl.build_total_query(30, ex), bl.build_outage_query(30, 5, ex),
              bl.build_stats_query(30, 180, [], ex), bl.build_trend_query(30, 180, [], ex)):
        assert ex[0] in q["query"]["bool"]["must_not"]
    assert bl.build_total_query(30)["query"]["bool"]["must_not"] == []


def test_the_trend_has_a_row_per_dashboard_and_a_column_per_day():
    def day(label, n, p50):
        return {"key_as_string": f"2026-{label}T00:00:00.000Z", "doc_count": n, "p": {"values": {"50.0": p50}}}
    resp = {"aggregations": {"by_dashboard": {"buckets": [
        {"key": "Steady", "day": {"buckets": [day("12-01", 48, 1000), day("12-02", 48, 1100)]}},
        {"key": "Stepped", "day": {"buckets": [day("12-01", 48, 9000), day("12-02", 0, 0), day("12-03", 48, 30000)]}}]}}}
    lines = bl.format_trend(resp).splitlines()
    assert lines[1].split()[1:] == ["12-01", "12-02", "12-03"]
    assert lines[2].startswith("Stepped") and lines[2].split()[-3:] == ["9.0", "-", "30.0"]      # slowest first; empty day is "-"
    assert lines[3].split()[-3:] == ["1.0", "1.1", "-"]


def test_the_report_names_the_periods_it_left_out():
    s = bl.summarise(reply(bucket("A", 10, 300, 500, 900)), 180)
    assert "2026-12-02/2026-12-13" in bl.format_report(s, 45, 48, 180, 20, 0, None, ["2026-12-02/2026-12-13"])
