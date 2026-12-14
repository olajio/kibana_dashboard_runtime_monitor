# Dashboard Health & Load-Time Monitor — Project Plan

## 1. Objective

Replace the manual daily review of the **Federal Overview** dashboard family
with an automated, scheduled check that:

- Measures real-world load time (browser-rendered, not just API latency) for the
  Federal Overview hub dashboard and every dashboard it links to.
- Measures per-panel render time, so we know which specific visualization is slow.
- Confirms every expected panel actually rendered data — and flags panels that are
  empty, errored, timed out, or missing entirely.
- Alerts when a dashboard degrades or a panel goes unhealthy.
- Produces a historical trend instead of a point-in-time manual note.

## 2. Scope

The monitored target is the single `federal_overview.ndjson` saved-objects
export, which we already have in this repo. It describes an application bundle:

- **22 dashboards** — the "Federal Overview" hub plus the 21 dashboards it
  reaches through Links panels and panel drilldowns.
- **215 data panels** across those dashboards (131 Lens, 61 visualizations,
  23 saved searches), plus 70 Links (navigation) panels.

Everything runs against **one cluster and one Kibana space**. We are not
monitoring multiple dashboards across different clusters, so there is no
multi-cluster rollout in this plan — cluster and space are recorded on each
document as single configurable labels.

**In scope**
- Load-time measurement per dashboard (all 22).
- Render-time measurement per data panel.
- Per-panel health: `ok | empty | error | timeout | missing`.
- Alerting via Kibana Alerting rules.
- Historical trending via a dedicated ES data stream + Kibana dashboard.

**Out of scope (for v1)**
- Full visual regression testing (pixel-diffing panels).
- Auto-remediation of broken dashboards/queries.
- Monitoring dashboards outside this export.

## 3. Registry — how we know what to monitor

The registry is the list of dashboards to monitor plus the panels expected on each.
It has two interchangeable sources (`collector.registry_source`), and both produce
the same structure:

- **`api` (production)** — query Kibana's Saved Objects API live each run
  (`src/dhm/discovery.py`). No file on the server, and any dashboard/panel added,
  removed, or renamed is reflected automatically the next cycle. This is the
  production default because it never goes stale.
- **`export` (test/offline)** — a deterministic parse of a `.ndjson` export into
  `config/dashboards.generated.json` (`scripts/build_registry.py`). Useful for a
  first run without the API; re-run when the export changes.

Either source is then narrowed by `collector.selection` (default `linked`): the
hub (`hub_title`, "Federal Overview") plus every dashboard reachable from its
navigation — its Links panels and drilldowns, followed transitively. That is "the
Federal Overview dashboard and all the dashboards linked to it," derived from the
hub's actual navigation rather than a hardcoded list, so it adapts if the nav
changes. `selection: titles` monitors an explicit `include_titles` list;
`selection: all` monitors every dashboard in the space.

Either way:

- **We know the expected panel inventory per dashboard**, so the collector can
  detect a panel that failed to appear at all (`missing`), not only one that
  rendered empty. Manual review could never do this reliably.
- **Per-panel runtime is a first-class output**, because we watch each
  embeddable resolve individually.

## 4. Architecture

```
federal_overview.ndjson
        │  build_registry.py (parse export)
        ▼
config/dashboards.generated.json ──▶ dashboard_health_check (collector)
   (22 dashboards, expected panels)     - Playwright loads each dashboard
                                        - waits for per-panel render-complete
                                        - records load time + per-panel render_ms
                                        - classifies each panel's health
                                        │
                                        ▼
                            dashboard-health-monitor  (ES data stream)
                                        │
                        ┌───────────────┼────────────────┐
                        ▼                                ▼
              Kibana Alerting rules            Kibana trend dashboard
       (load degraded/failed, panel           (load time over time,
        unhealthy, dead-man's-switch)          panel-health heatmap)
```

One check path works for every dashboard without needing to know what is behind
each panel:

| Check | Method | Why |
|---|---|---|
| Load time | Headless browser navigates to each dashboard, waits for every panel's render-complete signal, records elapsed ms | Only a rendered-browser measurement matches what we record manually today |
| Per-panel render time | Poll each embeddable's render-complete state and record when each one first resolves | Gives us the runtime of each individual visualization |
| Panel health | Read the rendered state Kibana itself shows, and compare the panels we see against the panels the registry says should be there | Needs nothing about a panel's underlying query — it reads what is on screen and reconciles it against the export |

Optional enrichment (later, only where convenient): for panels whose underlying
query/data view is easy to resolve, add a direct-ES query for exact hit count
and freshness. This is additive and per-panel opt-in — never required for the
core check.

### 4.1 How "loaded" and per-panel state are detected

The whole approach rests on reliably reading Kibana's own render state, so we are
concrete about the mechanism (and de-risk it early — see the Phase 2 spike):

- **"Loaded" signal**: Kibana stamps `data-render-complete="true"` on each panel
  when its embeddable finishes. We wait for every panel to reach that state rather
  than using a fixed `sleep` or `networkidle`. Per-panel render time = elapsed
  from navigation start to the moment that panel first resolves; dashboard load
  time = the last panel to resolve, capped by a hard timeout.
- **Per-panel state**: we read each panel via its `data-test-subj` markers — a
  rendered chart, Kibana's own "No results found" empty state, an error
  embeddable, or no resolution before the timeout → `ok | empty | error | timeout`.
  A registry panel we never see on the page → `missing`.
- **Version sensitivity**: these selectors depend on the Kibana version. We pin the
  target version and keep every selector in one module (`src/dhm/selectors.py`), so
  a version bump is a one-file change.

## 5. Data model

Data stream: `dashboard-health-monitor` (one document per dashboard per cycle).

```json
{
  "@timestamp": "<run timestamp>",
  "schema_version": 2,
  "app": "federal_overview",
  "cluster": "<single cluster label>",
  "kibana_space": "<space id, default 'default'>",
  "dashboard_id": "<saved object id>",
  "dashboard_title": "<dashboard name>",
  "is_hub": true,
  "dashboard_url": "<url the collector navigated to>",
  "load_time_ms": 0,
  "load_status": "ok | degraded | failed",
  "degraded_over_ms": 0,
  "failed_over_ms": 0,
  "timeout_ms": 0,
  "load_attempts": 1,
  "elapsed_ms": 0,
  "load_error": "<dashboard-level failure reason, if any>",
  "expected_data_panels": 0,
  "panel_count": 0,
  "panels_checked": 0,
  "panels_ok": 0,
  "panels_not_ok": 0,
  "panels_empty": 0,
  "panels_error": 0,
  "panels_timeout": 0,
  "panels_missing": 0,
  "panels": [
    {
      "panel_id": "<panelIndex — matches the DOM embeddable id>",
      "panel_title": "<panel title>",
      "panel_type": "lens | visualization | search",
      "render_status": "ok | empty | error | timeout | missing",
      "render_status_detail": "<Kibana's on-screen message, if any>",
      "render_ms": 0
    }
  ],
  "collector_run_id": "<uuid — shared by every doc in one cycle>",
  "collector_version": "<collector build>"
}
```

Notes:
- The top-level `panels_*` rollups let alerting key off a single field instead of
  scanning the nested `panels` array on every evaluation.
- `cluster` / `kibana_space` are single values today; keeping them as fields means
  the trend dashboard and alerts already filter correctly if scope ever widens.
- `panels` is mapped as a `nested` type so per-panel queries are exact.

## 6. Phases & milestones

| Phase | Deliverable | Notes |
|---|---|---|
| **Phase 1 — Registry** | Two sources: `scripts/build_registry.py` parses a `.ndjson` export (`export` mode), and `src/dhm/discovery.py` builds it live from Kibana's Saved Objects API (`api` mode, production) | Both produce the same structure and are unit tested. Done in this repo. |
| **Phase 2 — Render-detection spike (de-risk)** | A throwaway Playwright run against one real dashboard proving we can read render-complete + per-panel `ok/empty/error/timeout` off the DOM against our Kibana version | Do this before trusting Phase 3 at scale. Validates the §4.1 selectors. |
| **Phase 3 — Index + collector (MVP)** | ES data stream (template + ILM), then the collector loads every registry dashboard, records load time + per-panel render time + health, writes to `dashboard-health-monitor` | The whole MVP. Auth to Kibana is the main build risk — see Section 7. |
| **Phase 4 — Optional query enrichment** | For easy-to-resolve panels, add hit count + freshness from a direct ES query | Purely additive; skip where inconvenient. |
| **Phase 5 — Alerting** | Kibana Alerting rules: load degraded/failed, panel unhealthy, collector dead-man's-switch (`es/alerting/*.json`) | Elasticsearch Query rule type. Validate against historical data before enabling notifications. |
| **Phase 6 — Trend dashboard** | A Kibana dashboard over `dashboard-health-monitor`: load-time trend and panel-health heatmap; then hand the daily review over to it | Final step — the dashboard that replaces the manual check. |

## 7. Auth strategy (the main open question)

The collector needs an authenticated Kibana session to load dashboards in a
browser.

- If Kibana allows API-key or basic auth for automation, we inject the key as an
  `Authorization: ApiKey <key>` header before navigation (the collector already
  supports this).
- If Kibana is PKI/SAML-only, we use a dedicated automation service account with a
  long-lived session cookie that the collector injects directly (the collector
  supports a cookie method too), rather than scripting an interactive login.
- We confirm with Cloud Automation whether an existing service identity can front
  this before building anything more elaborate.
- **Credential hygiene**: the automation identity needs only read on the monitored
  space plus write to `dashboard-health-monitor`. Secrets come from the
  environment / Secrets Manager, never the repo. `config/settings.yaml` is
  git-ignored; every secret has an environment-variable override. We define a
  rotation cadence up front.
- **Connection resolution**: the Kibana URL, the Elasticsearch URL and the API keys
  all resolve by one precedence — an explicit command-line argument
  (`--kibana-url` / `--es-url` / `--es-api-key` / `--kibana-api-key`), then an
  environment variable, then the **AWS Secrets Manager connection bundle**
  (`aws_secret_id`: one JSON secret holding `kibana_url`, `es_url`, `api_key`), then
  a value-specific AWS secret, then `settings.yaml`. In test we keep the URLs in
  `settings.yaml` and pass the key on the command line; in production we set only
  `aws_secret_id` (region defaults to `us-east-1`) and pass nothing, so no endpoint
  and no credential lives on the server. Rotation is a secret update — no redeploy.
  The Kibana browser-auth key falls back to the Elasticsearch key when not
  separately set. The same code path runs in both environments, and each run logs
  which source supplied each value — never the value itself.

## 8. Scheduling & deployment

- **Deployment**: the code lives in GitHub and **Ansible** installs it onto an
  existing server — we do not provision a dedicated host. The playbook checks out
  the repo, builds a virtualenv from `requirements.txt`, templates
  `config/settings.yaml`, and installs the schedule. Because both endpoints and the
  credential come from AWS Secrets Manager, the only environment-specific values the
  playbook sets are `DHM_AWS_SECRET_ID` and `DHM_AWS_REGION`. See `HOWTO.md` §3B.4.
- Cron or an AWX job runs one collection cycle on a fixed cadence. Recommended
  cadence: every 15–30 min (far finer-grained than the once-daily manual check).
- **Browser**: the collector drives the runner's already-installed browser via a
  Playwright channel (`collector.browser_channel`) — `msedge` in production,
  `chrome` in the test environment — so nothing has to be downloaded. Edge and
  Chrome are both Chromium-based, so the render-detection logic is identical across
  them. A downloaded Chromium (`browser_channel: chromium`) remains a fallback only
  if the system browser cannot be used.
- **Automation backend**: `collector.backend` selects `playwright` (default) or
  `selenium`. The Selenium backend is a fallback for boundaries where the
  `playwright` pip package cannot be installed; it drives the same system Edge/Chrome
  (via `msedgedriver`/`chromedriver`) and shares the same timing, health logic, and
  document schema (`collect_core`), so results are identical. Only the browser
  plumbing differs between backends.
- **Per-dashboard hard timeout** (default 180s, sized for `time_from=now-30d`
  and heavy dashboards) caps each load so one hung
  dashboard cannot stall the cycle — it is recorded as `failed` and its panels as
  `timeout`, and we move on. A failed navigation is retried once (`load_retries`); a timeout
  is not retried, because that only doubles the wait when Kibana is down. After three
  dashboards in a row fail to load, or when a run passes `max_run_seconds`, the remaining
  dashboards are written as `failed` with `load_error: "skipped: ..."`, so a run is bounded
  and still has one document per dashboard. An unexpected per-dashboard error is isolated into
  a `failed` document rather than aborting the run.
- **Politeness / request limits**: dashboards load sequentially (`concurrency: 1`)
  with a pause between loads (`inter_request_delay_ms`) so Kibana is not hammered.
- **ES write resilience**: writes go through a reused HTTP session, retry on
  429/5xx/connection errors with exponential backoff (honouring `Retry-After`), and
  are chunked (`bulk_chunk_size`) with a per-request timeout so a slow cluster cannot
  stall the run.
- **Concurrency** stays at 1 by default. We raise it only after measuring browser
  memory on the runner; a small bounded pool keeps the cycle short without hammering
  Kibana.
- **Load-time thresholds** are per dashboard (`degraded_over_ms`, `failed_over_ms`, and
  `timeout_ms`), held in `config/thresholds.yaml`, with the global values as the fallback.
  Because a heavy dashboard and a light one have different "normal," the limits come from a
  baseline of what the collector has recorded (`scripts/baseline.py`: outage runs, results with
  not-ok panels, load errors and timeouts left out; degraded is the largest of 45 s, 2.5 x p95
  and 1.5 x p99, failed is twice that and at least 90 s, so there is headroom for spikes) and are reviewed monthly. Each result records the limits it was judged against.
- **Retention**: an ILM policy on the data stream (default: roll over monthly
  or at 5 GB, delete after 365 days — roughly one year of historical dashboard
  performance) keeps history bounded. The data stream name is
  `dashboard-health-monitor` (no leading dot) so Kibana's data-view picker
  surfaces it without needing the "hidden indices" toggle.
- **Liveness**: the dead-man's-switch rule fires if no document is written within
  2x the expected interval.

## 9. Testing & validation

Every stage has a concrete check; see the README for the exact commands.

- **Registry** — unit tests assert all 22 dashboards, the hub, panel counts, and
  data/nav classification against the real export (`tests/test_registry.py`); live
  API discovery, paging, and title filtering are tested with a fake Kibana
  (`tests/test_discovery.py`).
- **Render detection** — unit tests over raw signal fixtures assert every status
  (`ok/empty/error/timeout/missing`) classifies correctly; this is the highest-risk
  logic (`tests/test_render_detection.py`).
- **Collection core** — a fake driver exercises timing, load-retry, error isolation,
  and pacing (`tests/test_collect_core.py`).
- **Secrets & ES writes** — key-resolution precedence and Secrets Manager parsing
  (`tests/test_secrets.py`), and ES retry/backoff + bulk chunking
  (`tests/test_es_writer.py`), all without network or AWS.
- **Collector smoke** — a single-dashboard dry run prints load time and per-panel
  results without writing to ES.
- **End-to-end dry run** — a full cycle with `--dry-run --out run.json` to inspect
  the documents before any are indexed.
- **Alert dry-run** — validate each rule against historical data (or an injected
  bad document) before enabling notifications.

## 10. Risks / open questions

- **Auth to Kibana for the browser path** — gates the MVP (Section 7). Resolve
  early.
- **Render-state detection fragility** — the core check reads Kibana's on-screen
  state; selectors depend on the Kibana version and can shift on upgrade. Mitigated
  by the Phase 2 spike, centralized selectors (§4.1), and render-detection tests.
- **False "empty" during legitimately quiet periods** — low-traffic panels may be
  genuinely empty at times; per-panel expected-volume baselines can refine this if
  it produces noise.
- **Browser availability on the runner** — the collector drives the system Edge
  (`msedge`) or Chrome (`chrome`) rather than downloading a browser, which suits a
  restricted boundary. We confirm the target browser is present on the runner and
  that the `playwright` pip package install is permitted. The bundled-Chromium
  fallback is the only path that needs a package/network allowlist check.

## 11. Success criteria

- No manual daily review of the Federal Overview family is required.
- An alert fires within one collection cycle of a genuine load-time regression, an
  empty/errored panel, or a missing panel.
- A per-dashboard and per-panel load-time trend is visible in Kibana — something
  the manual process never produced.

## 12. Jira mapping

The work is tracked as a single Epic; see
`dashboard_health_monitor_jira_tasks.md`. The Tasks map to the phases above, and
each `DHM-*` sub-task sits under its Task.
