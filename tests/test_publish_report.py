"""publish_report.py: what it sends to Kibana, and how it fails."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import publish_report as pr


class Reply:
    def __init__(self, code):
        self.status_code = code


class Session:
    def __init__(self, code=200):
        self.code, self.calls = code, []

    def post(self, url, **kw):
        self.calls.append((url, kw))
        return Reply(self.code)


def test_it_overwrites_the_markdown_panel_with_the_table():
    s = Session()
    oid = pr.publish("https://kb.example.gov", "fed2", "KEY", "| a |\n", session=s)
    url, kw = s.calls[0]
    assert url == f"https://kb.example.gov/s/fed2/api/saved_objects/visualization/{oid}"
    assert kw["params"] == {"overwrite": "true"}
    assert kw["headers"]["Authorization"] == "ApiKey KEY" and kw["headers"]["kbn-xsrf"]
    state = json.loads(kw["json"]["attributes"]["visState"])
    assert state["type"] == "markdown" and state["params"]["markdown"] == "| a |\n"
    assert kw["json"]["references"] == []


def test_the_panel_it_writes_is_the_one_on_the_report_dashboard():
    import build_monitor_dashboard as bd
    assert pr.panel_object("x")["id"] == bd._id("report-table")
    assert ("visualization", bd._id("report-table")) in {(o["type"], o["id"]) for o in bd.build_report("light")}


def test_the_default_space_has_no_space_prefix():
    s = Session()
    pr.publish("https://kb.example.gov", "default", "KEY", "x", session=s)
    assert "/s/" not in s.calls[0][0]


@pytest.mark.parametrize("code,word", [(401, "may not write"), (403, "may not write"), (404, "kibana_url"), (500, "500")])
def test_a_refusal_says_what_to_check(code, word):
    with pytest.raises(SystemExit, match=word):
        pr.publish("https://kb.example.gov", "fed2", "KEY", "x", session=Session(code))


def test_the_publisher_key_is_a_separate_secret_field_and_never_the_collectors_key():
    from dhm.secrets import bundle_get
    bundle = {"ans_dashboard_health_monitor": "COLLECTOR", "kibana_api_key": "BROWSER", "report_kibana_api_key": "PUBLISHER"}
    assert bundle_get(bundle, "report_api_key") == "PUBLISHER"
    assert bundle_get({"ans_dashboard_health_monitor": "COLLECTOR"}, "report_api_key") == ""


def test_the_key_definition_grants_only_visualization_write_in_the_one_space():
    d = json.load(open(os.path.join(os.path.dirname(__file__), "..", "es", "api_key_report_publisher.json")))
    role = d["role_descriptors"]["dhm_report_publisher"]
    assert "indices" not in role and "cluster" not in role
    assert role["applications"] == [{"application": "kibana-.kibana", "privileges": ["feature_visualize.all"], "resources": ["space:fed2"]}]
