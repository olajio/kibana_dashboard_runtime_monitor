# Dashboard Health Monitor: baseline now, then roll out collector 0.2.0

Two parts, in this order. Part A needs nothing pulled. Part B is the rollout of PR #74.
Run everything on the prd appserver as `root`, from `/opt/kibana_dashboard_runtime_monitor`.
Every command names `.venv/bin/python` by its path, so no shell alias can interfere. Nothing
here prints a secret. Paste results into chat as text; do not commit them.

## Part A: baseline (works before or after the pull)

The new `scripts/baseline.py` only needs fields the current index already maps. Do not run an
older copy: it does not leave out the outage runs, results with not-ok panels, or results cut off
by the timeout, so its numbers are skewed.

**A1. Get the script.** If you have already run `git pull origin main`, it is there: skip to A2.
Otherwise fetch just that file, and delete it again afterwards (A6):

```bash
cd /opt/kibana_dashboard_runtime_monitor
git fetch origin main
git show origin/main:scripts/baseline.py > scripts/baseline_new.py
grep -c "outage" scripts/baseline_new.py        # must print a number above 0 (it is the new version)
```

In A2 to A5 use `scripts/baseline.py` after a pull, or `scripts/baseline_new.py` if you fetched it.

**A2. Look at the trend first**: the median per dashboard per day, to spot slow periods. A slow
period (an incident, a data load, a change since reverted) is not normal and should not set a limit.

```bash
cd /opt/kibana_dashboard_runtime_monitor
.venv/bin/python scripts/baseline.py --trend --days 45 --timeout-s 180 2>&1 | tee /tmp/baseline_trend.txt
```

Send me `/tmp/baseline_trend.txt` as text. Each row is one dashboard, each column one day (UTC);
a row that steps up for several days and comes back down is a slow period.

**A3. The table.** Use a recent window (`--days 14`): several dashboards drift slower week by week,
and limits set from old data would flag today's normal. `--exclude` leaves a period out for EVERY
dashboard, so use it only when the slow period hit all of them; if it hit one dashboard, run once
with `--exclude` for that dashboard's row and once without for the rest.

```bash
.venv/bin/python scripts/baseline.py --days 14 --timeout-s 180 2>&1 | tee /tmp/baseline_report.txt
# only if a slow period must be left out (end day not included; repeat the option for more):
.venv/bin/python scripts/baseline.py --days 45 --timeout-s 180 --exclude 2026-12-02/2026-12-13
```

**A4. Optional: the draft `thresholds.yaml`** (same options as A3, plus `--yaml`)

```bash
.venv/bin/python scripts/baseline.py --days 14 --timeout-s 180 --yaml > /tmp/thresholds.draft.yaml
cat /tmp/thresholds.draft.yaml
```

**A5. Send me the output as text.** It is only dashboard names and numbers. The report's first
lines say how many results were used and which periods were left out.

What to expect: Software Overview and Priority Risks show `raise timeout_ms first` while their
results are still cut off at the old timeout. After Part B they have a 300 s timeout.

**A6. Clean up**, only if you fetched the script in A1:

```bash
rm scripts/baseline_new.py
```

## Daily load-time table for Confluence

A separate dashboard, **FDB ES Operational Visibility Load-Times**, holds the table the team pastes into Confluence
each day. A script fills its Markdown panel from the latest results; Kibana shows it as a real table, so you
select it, copy, and paste. (The first version offered text lines to copy; Confluence pasted them as plain text.
This replaces it.)

**1. Import the dashboard** (one file, any theme): download `kibana/fdb_es_load_times.ndjson`, then in the same space
**Stack Management > Saved Objects > Import**, overwrite conflicts. If the earlier version is there, the visualization
*Daily load-time table (markdown, to copy)* in the library is no longer used and can be deleted.

**2. See the table first, publishing nothing** (on the prd host, as root; use your own time zone):

```bash
cd /opt/kibana_dashboard_runtime_monitor && git pull origin main
.venv/bin/python scripts/publish_report.py --dry-run --tz America/New_York
```

It prints the markdown table (one row per dashboard). Check the times and the names.

**3. Create the key that may write the panel** (Dev Tools on `cdm-fdb`, once). Paste the contents of
`es/api_key_report_publisher.json` after `POST /_security/api_key`, and copy the `encoded` value from the answer.
Then add it to the AWS secret `federal_store` as a new field **`report_kibana_api_key`** (the other fields stay as
they are). This key can write visualizations in the `fed2` space and nothing else; it is not the collector's key.

For a first test you can skip the secret and pass the key once:
`.venv/bin/python scripts/publish_report.py --tz America/New_York --kibana-api-key '<encoded>'`
(it will be in your shell history, so prefer the secret).

**4. Publish, then look at the dashboard**

```bash
.venv/bin/python scripts/publish_report.py --tz America/New_York
```

It prints `Published N rows to the panel ...`. Refresh **FDB ES Operational Visibility Load-Times**: the table is
there. Select it (click in the first header cell and drag to the last cell of the last row), copy, and paste into a
scratch Confluence page. A 401 or 403 means the key cannot write visualizations in the space (step 3); a 404, that
the Kibana URL or space is wrong.

**5. Keep it current** (optional). The table is as of the last run, so either run step 4 before you copy, or
schedule it a few minutes after the collector (which runs at :00 and :30 and takes 6 to 8 minutes):

Add this line with `sudo crontab -u dhm -e`:

```cron
12,42 * * * * cd /opt/kibana_dashboard_runtime_monitor && .venv/bin/python scripts/publish_report.py --tz America/New_York >> /var/log/dhm/publish_report.log 2>&1
```

The scheduled run needs the key in the secret (step 3), not on the command line.

## Part B: roll out per-dashboard thresholds and fail-fast (collector 0.2.0)

**1. Get the code and check it**

```bash
cd /opt/kibana_dashboard_runtime_monitor && git pull origin main
PYTHONPATH=src .venv/bin/python -c "import dhm; print(dhm.__version__)"      # 0.2.0 (the package lives in src/, so it needs PYTHONPATH)
.venv/bin/python scripts/run_collector.py --dry-run --out /var/lib/dhm/run.json 2>&1 | tail -30
```

The dry run reads `config/thresholds.yaml`. A bad entry stops it with `invalid per-dashboard
thresholds`; a dashboard named there that Kibana does not return is a WARNING. Look for
`(skipped)` rows: there should be none.

**2. Update the index template** (new fields `degraded_over_ms`, `failed_over_ms`, `timeout_ms`,
`load_attempts`, `elapsed_ms`). This must happen BEFORE the rollover in step 3: a new backing
index copies the template as it is at that moment, and a rollover done first creates an index
without the new fields (this happened on 14 Dec; the fix is to apply the template and roll over again).

```bash
sudo -u dhm env HOME=/var/lib/dhm bash -c \
  'cd /opt/kibana_dashboard_runtime_monitor && .venv/bin/python scripts/setup_elasticsearch.py'
```

It must print `Applied index template: dashboard-health-monitor`. If it answers 403, the collector
key lacks `manage_index_templates`: an admin runs the same script, or pastes the contents of
`es/index_template.json` (open it on GitHub) into Dev Tools as
`PUT _index_template/dashboard-health-monitor`.

Check that the template now has the fields (Dev Tools). The answer must list all five names:

```
GET _index_template/dashboard-health-monitor?filter_path=index_templates.index_template.template.mappings.properties.degraded_over_ms,index_templates.index_template.template.mappings.properties.failed_over_ms,index_templates.index_template.template.mappings.properties.timeout_ms,index_templates.index_template.template.mappings.properties.load_attempts,index_templates.index_template.template.mappings.properties.elapsed_ms
```

**3. Roll the data stream over** (an admin, in Dev Tools on `cdm-fdb`), only after step 2 is verified.
The template only applies to new backing indices, and the new fields are searchable only in those.

```
POST dashboard-health-monitor/_rollover
```

Then check the new index has them (the answer lists the index with the five fields):

```
GET dashboard-health-monitor/_mapping/field/degraded_over_ms,failed_over_ms,timeout_ms,load_attempts,elapsed_ms
```

**4. Run the collector once, then let the schedule carry on**

```bash
sudo -u dhm env HOME=/var/lib/dhm bash -c \
  'cd /opt/kibana_dashboard_runtime_monitor && .venv/bin/python scripts/run_collector.py' 2>&1 | tail -30
```

**4b. Check the new fields are being written** (Dev Tools on `cdm-fdb`). `exists` only matches a field
that is both in the template and in the new documents, so a hit count above 0 proves both:

```
GET dashboard-health-monitor/_search
{"size":2,"track_total_hits":true,"sort":[{"@timestamp":"desc"}],
 "query":{"exists":{"field":"degraded_over_ms"}},
 "_source":["dashboard_title","load_status","load_time_ms","degraded_over_ms","failed_over_ms","timeout_ms","load_attempts","elapsed_ms","collector_version","schema_version"]}
```

**5. Import the dashboard again** (steps below): its baseline chart now marks each dashboard's own
degraded (amber) and failed (red) limit.

**6. In about two weeks**, once Software Overview and Priority Risks have uncapped results
(timeout 300 s instead of 180 s), regenerate their limits and everyone else's:

```bash
.venv/bin/python scripts/baseline.py --days 14 --timeout-s 300 --yaml > /tmp/thresholds.new.yaml
diff config/thresholds.yaml /tmp/thresholds.new.yaml
```

Review the difference, put the new values into `config/thresholds.yaml` (keep `timeout_ms:
300000` on the two slow dashboards), commit and pull. The report lists what was left out: outage
runs, results with not-ok panels, load errors, and results cut off by the timeout.

What changed in behaviour: a timeout is no longer retried; three dashboards in a row failing to
load skips the rest of the run (recorded as `failed`, `load_error: "skipped: ..."`, so every run
still has 22 documents); no run starts new dashboards after 25 minutes. `load_time_ms` is now the
last attempt only; `elapsed_ms` is the total wall time and `load_attempts` the number of tries.

---

# Import the redesigned Dashboard Health Monitor dashboard

Two files, one dashboard. Import the one that matches your Kibana theme (Kibana's Vega panels
cannot follow the theme, so the colours are baked in):

| Your Kibana theme | File |
|---|---|
| Light (default) | `kibana/dashboard_health_monitor.ndjson` |
| Dark | `kibana/dashboard_health_monitor_dark.ndjson` |

Both use the same object ids, so importing the other one later overwrites the first.

## Import

1. Switch to the target space. Download the file from GitHub (**Download raw file**).
2. **Stack Management > Saved Objects > Import**, choose the file, and when it reports existing
   objects choose **Automatically overwrite conflicts**. This replaces the earlier version.
3. Open **Analytics > Dashboard > Dashboard Health Monitor**. It defaults to the last 24 hours and
   refreshes every 5 minutes.

## What the page is

| Section | Panels |
|---|---|
| **Start here** banner | How to read the page |
| **1 · Health right now** | Five cards (Overall health, Dashboards checked, Slow by load time, Panels not ok, Last run) and one card per dashboard, worst first, each showing its state, load time and panels ok |
| **2 · What needs attention now** | Table of dashboards not healthy, with coloured state pills; **Latest result per dashboard** (all 22, sortable); Slowest panels; Panel health heatmap |
| **3 · Trends and baseline** | **Load time over time** (the trend line, left); Dashboards by collector status; Baseline chart (median to p95 and slowest per dashboard, with each dashboard's own degraded and failed limit marked on its row); Latest load time per dashboard; **Load time by dashboard (baseline)** table (runs, median, p95, slowest, not-ok panels); Collector run duration against the 30 minute schedule |
| **4 · Monitored dashboards** | Links to all 22 (they open in space `fed2`) |
| **5 · Reference** | The rules behind the states |

The states are one word each: **Healthy**, **Slow** (all panels rendered but the load time is over
that dashboard's own limit in `config/thresholds.yaml`), **Attention** (some panels not ok) and **Action** (half or more not ok).
Overall health ignores Slow, so a dashboard that is only slower than usual does not turn the page red;
the Slow count, the cards and the baseline chart show it.

## Panels brought back from the previous version

The two tables that the redesign had replaced are back as Lens tables, with their old titles:
**Latest result per dashboard** (section 2) and **Load time by dashboard (baseline)** (section 3).
**Load time over time** was already on the page, in section 3, to the left of *Dashboards by collector
status*. If you do not see it, tell me what is in that spot.

## New since the first version

- **Last run** card: turns amber after 45 minutes and red after 90, so a stopped collector shows up.
- **Collector run duration**: how long each run takes against the 30 minute schedule.
- **Dashboards by collector status** over time.
- **Baseline** as a range chart with each dashboard's own limits on it, plus the share of results that were ok.
- **Needs attention** table and one card per dashboard, built from each dashboard's *latest* result.
- Filters renamed with icons: Dashboard and Collector status.

## If a panel shows an error

Seven panels are Vega charts that query Elasticsearch. I rendered all of them in Chromium against
mock responses shaped like the real ones, in both themes, but I have no Elasticsearch to run the
queries on. Open the panel menu, choose **Inspect**, and send me the message as text. Do not upload
screenshots or exports of the data to this repository.

## Regenerating

Edit `scripts/build_monitor_dashboard.py` (layout) or `scripts/monitor_vega.py` (the Vega panels),
run `python scripts/build_monitor_dashboard.py`, and commit both files. `pytest` checks that every
panel, reference and field agrees, and that the two themes differ only in colour.
