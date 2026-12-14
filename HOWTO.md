# HOW TO — Implement the Federal Overview Dashboard Health Monitor

A step-by-step runbook to stand this up from scratch, in the **test** environment
(Chrome, API key on the command line) and then in **production** (Edge, API key
from AWS Secrets Manager). Follow the steps in order; each has a "verify" check so
we know it worked before moving on.

Two environment differences are baked into the tooling, so the same code runs in
both:

| | Test | Production |
|---|---|---|
| Browser | Google **Chrome** (`browser_channel: chrome`) | Microsoft **Edge** (`browser_channel: msedge`, default) |
| ES API key | passed on the command line (`--es-api-key`) | read from **AWS Secrets Manager** |
| Dashboard list | static export (`registry_source: export`) | live Kibana API (`registry_source: api`) — no file on the server |
| Space (`DHM_SPACE`) | `fed2` | set per environment |

---

## 0. Prerequisites (once per machine)

- Python **3.10 – 3.14**. The pins in `requirements.txt` have prebuilt wheels for
  this whole range; going outside it means a C extension (PyYAML, greenlet) has no
  wheel and the install fails to build. Verify with `python -V` **inside the
  activated virtualenv** — the tracebacks name the interpreter, which is the
  fastest way to spot a venv that is not actually being used.
- The browser already installed: **Chrome** (test) or **Edge** (prod). No browser
  is downloaded.
- Network access from the machine to Kibana and Elasticsearch.
- An Elasticsearch API key with: **read** on the monitored Kibana space, and
  **write** to `dashboard-health-monitor`. See
  [§0.1 API key privileges](#01-api-key-privileges) for the exact set — getting this
  wrong is the most common cause of a fleet-wide false failure.

```bash
git clone <this repo> && cd kibana_dashboard_runtime_monitor
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

**Verify:** `python -m pytest -q` → all tests pass (113 at the time of writing).

> If the `playwright` pip package is blocked in the boundary, use the Selenium
> backend instead — see [Appendix A](#appendix-a--selenium-fallback).

### 0.0 What the server needs — and what it does not

Read this before the shell block below, because the block is easy to mistake for a
deployment step. It is not one.

**The deployed server needs exactly two environment variables**, and the Ansible
playbook sets both in the cron entry for us — there is nothing to export by hand:

| On the server | Value | Why |
|---|---|---|
| `DHM_AWS_SECRET_ID` | e.g. `federal_store` | which secret to read |
| `DHM_AWS_REGION` | `us-east-1` | optional — this is already the default |

Plus AWS credentials, which are not an environment variable: an instance or task role
with `secretsmanager:GetSecretValue` on that secret (§3B.2).

**The server needs no URL and no API key.** `kibana_url`, `elastic_url` and
`ans_dashboard_health_monitor` are read from the secret at the start of every run.
Nothing else about the connection lives on the host.

#### Optional: shorthand for this runbook's `curl` checks

The block below is for **your own terminal**, not the server, and only if you want to
run the `curl` verification commands in this runbook. Skip it entirely and the
deployment is unaffected — or paste the URLs inline instead.

```bash
# Note the names carry NO "DHM_" prefix — see the rule below.
# Kibana and Elasticsearch are DIFFERENT hosts — check the ...kb... vs ...es...
# segment. Pointing both at Kibana makes every write 404.
export KB_URL="https://<host>.kb.<domain>:9243"
export ES_URL="https://<host>.es.<domain>:9243"

# The base64 `encoded` value from the create-key response in §0.1 — the same
# string we pass to --es-api-key. Not the key id, and not id:key in plain text.
export APIKEY="<base64 id:key>"
```

**Verify:** both hosts answer and the key authenticates.

```bash
curl -s "$ES_URL" -H "Authorization: ApiKey $APIKEY" | head -5
curl -s -o /dev/null -w '%{http_code}\n' "$KB_URL/api/status" \
  -H "Authorization: ApiKey $APIKEY"          # expect 200
```

> **How to tell a setting from a scratch variable:** every environment variable the
> collector actually reads is prefixed **`DHM_`** (`DHM_AWS_SECRET_ID`,
> `DHM_ES_API_KEY`, `DHM_SPACE`, ...). The variables above have no such prefix
> precisely because they change nothing about a run — `KB_URL` and `ES_URL` are just
> shorthand for typing `curl`.
>
> **There is no `DHM_KIBANA_URL` or `DHM_ES_URL`.** The two endpoints are not
> environment-settable at all: they resolve from the AWS secret's `kibana_url` and
> `elastic_url` fields (or `settings.yaml`, or a one-off `--kibana-url` / `--es-url`
> flag). So no stale export in a shell or a crontab can redirect a collection run.
> Every run prints a `Connection:` line naming the source of each value, so this is
> verifiable rather than a matter of trust.
>
> `DHM_ES_API_KEY` *is* honoured by the collector — that is how the test environment
> passes the key — so keep that one out of production shells.

---

### 0.1 API key privileges

The collector authenticates to **both** Elasticsearch and Kibana with the same API
key, so the key needs three distinct kinds of privilege. Two ready-to-post requests
are in the repo — paste the body into Dev Tools after `POST /_security/api_key`:

| File | Use it when |
|---|---|
| [`es/api_key_collector_ccs.json`](es/api_key_collector_ccs.json) | **This is the one we use.** Local indices + the cross-cluster `remote_indices` grant + Kibana. Needs ES 8.14+ and the API-key-based remote-cluster model. |
| [`es/api_key_collector.json`](es/api_key_collector.json) | Fallback: identical but with no `remote_indices` block. Use this if the POST above is rejected (see below). |

Both create a key named `dashboard_health_monitor` whose inline role grants:

```
cluster        manage_index_templates, manage_ilm    -> PUT _index_template, PUT _ilm/policy
indices        dashboard-health-monitor*             -> create_doc, auto_configure, create_index,
                                                         read, view_index_metadata
               cdm_*, data_dictionary                -> read, view_index_metadata
remote_indices agency-dashboard* / cdm_*             -> read, read_cross_cluster,
                 (CCS variant only)                     view_index_metadata
applications   kibana-.kibana on space:fed2           -> read
```

Those patterns are checked against the real export: the 22 dashboards resolve to
**32 distinct data-view patterns — 18 local, 14 cross-cluster — and the role covers
every one**. Every local pattern is `cdm_*` except `data_dictionary`; every remote
pattern is a `cdm_*` index on a cluster matching `agency-dashboard*` (which covers
both the `agency-dashboard*` and `agency-dashboard-*` aliases in use). Re-check after
any dashboard change that introduces a new data view.

**If the CCS POST is rejected** with an unknown-field error on `remote_indices`, this
deployment uses certificate-based (legacy) remote-cluster trust rather than the
API-key-based model. In that case remote reads are authorized on the *remote*
cluster: use `es/api_key_collector.json` here, and have the equivalent role created
on the remote cluster with `read` + `read_cross_cluster` on those indices. Whoever
owns the remote-cluster configuration will know which model is in play.

**The shortcut that avoids all of this:** the analysts who review these dashboards
by hand already have exactly the read access the collector needs. Dump the role that
grants it and copy its `indices` / `remote_indices` / `applications` blocks
verbatim, rather than re-deriving them:

```
GET  _security/role/<the analysts' role name>
GET  _security/user/<an analyst>          # to find the role name
```

Then keep only the write grant we add on top: `create_doc` + `auto_configure` on
`dashboard-health-monitor*`.

| What the collector does | Privilege it needs |
|---|---|
| `PUT /_ilm/policy/dashboard-health-monitor` (setup only) | cluster `manage_ilm` |
| `PUT /_index_template/dashboard-health-monitor` (setup only) | cluster `manage_index_templates` |
| `POST /_bulk` with `create` into the data stream | index `create_doc`, `auto_configure` on `dashboard-health-monitor` |
| `GET /s/fed2/api/saved_objects/_find` (live discovery) | Kibana application `feature_dashboard.read` on `space:fed2` |
| Browser opens each dashboard and every panel runs its own searches | Kibana `feature_dashboard.read` on `space:fed2` **plus** ES `read` + `view_index_metadata` on every index those panels query |

Three things are easy to get wrong:

- **Kibana access is *not* an index privilege.** Kibana authorizes through
  *application* privileges under the application name `kibana-.kibana`. A key with
  `"applications": []` has no Kibana access at all, however broad its cluster and
  index privileges are — the Saved Objects call and the browser's dashboard loads
  both 403.
- **The `manage` index privilege cannot read or write documents.** It covers index
  *administration* (settings, mappings, aliases, refresh, open/close) plus all
  `monitor` privileges. Writing needs `create_doc` (or `write`); reading needs
  `read`. A key holding only `manage` fails `_bulk` with
  `action [indices:data/write/bulk] is unauthorized`.
- **Roughly half the data views are cross-cluster.** 13 of the 31 data views behind
  these dashboards are CCS patterns (`agency-dashboard*:cdm_…`). Local `read` does
  not cover them — they need `read_cross_cluster` on the remote side. The exact
  syntax depends on which remote-cluster trust model this deployment uses: the
  `remote_indices` block in `api_key_collector.json` is the API-key-based model
  (ES 8.14+); a certificate-based trust instead requires the role to exist with
  `read` + `read_cross_cluster` on the **remote** cluster. Confirm with whoever owns
  the remote cluster configuration.

**The reliable shortcut:** the analysts who review these dashboards by hand already
have exactly the read access the collector needs. Mirror their role's read
privileges and add only `create_doc` + `auto_configure` on
`dashboard-health-monitor`. That sidesteps having to re-derive the CCS setup.

**Tightening after setup:** the two cluster privileges are only used by
`scripts/setup_elasticsearch.py`, which runs once per cluster. Run that step with an
admin credential and drop `"cluster"` to `[]` on the long-lived collector key, so
the key that sits in Secrets Manager and runs every 30 minutes can create no
templates and no policies.

**Validating a new key.** Check the three privilege kinds directly before running
anything, so a failure points at the cause instead of looking like a broken
dashboard. `$APIKEY` is the `encoded` value from the create-key response:

```bash
# 1. The key authenticates at all
curl -s "$ES_URL/_security/_authenticate" -H "Authorization: ApiKey $APIKEY"

# 2. ES cluster + index privileges (every "has_all_requested" should be true)
curl -s "$ES_URL/_security/user/_has_privileges" \
  -H "Authorization: ApiKey $APIKEY" -H 'Content-Type: application/json' -d '{
  "cluster": ["manage_index_templates", "manage_ilm"],
  "index": [
    {"names": ["dashboard-health-monitor"], "privileges": ["create_doc", "auto_configure"]},
    {"names": ["cdm_cyhy_vuln"], "privileges": ["read"]}
  ],
  "application": [
    {"application": "kibana-.kibana", "privileges": ["read"], "resources": ["space:fed2"]}
  ]
}'

# 3. Kibana accepts it for the space (should return the dashboards, not a 403)
curl -s -H "Authorization: ApiKey $APIKEY" -H 'kbn-xsrf: dhm' \
  "$KB_URL/s/fed2/api/saved_objects/_find?type=dashboard&type=links&per_page=1"

# 4. Cross-cluster reads actually resolve (empty hits + no error = privileges fine
#    but no data; a security_exception = the CCS grant is missing)
curl -s -H "Authorization: ApiKey $APIKEY" \
  "$ES_URL/agency-dashboard*:cdm_vuln_current/_search?size=0"
```

Then swap it in and compare against a known-good run:

```bash
python scripts/run_collector.py --es-api-key "<new id:key>" --dry-run --out newkey.json
```

A privilege gap shows up as a *sharp* change in shape, not a subtle one:

| Symptom | Missing privilege |
|---|---|
| Every dashboard `failed` with a `load_error` | Kibana application privilege on `space:fed2` |
| Discovery returns 0 dashboards (`registry_source: api`) | Kibana application privilege, or the `links` saved object type |
| Panels `empty` en masse, load times stay fast | ES `read` on the source indices |
| Only the cross-cluster panels `empty` | `read_cross_cluster` on the remote indices |
| `_bulk` 403 `action [indices:data/write/bulk] is unauthorized` | `create_doc` on `dashboard-health-monitor` |
| Run 1 writes nothing, `_bulk` complains the data stream is missing | `auto_configure` (or run `setup_elasticsearch.py` first) |

Compare the per-status counts to the previous run before trusting the new key.

> **Why space-level `read` and not `feature_dashboard.read`?** Both are read-only and
> scoped to `space:fed2`. Space-level `read` also covers the `links` saved object
> type that the navigation graph is built from, and the data views the panels
> resolve. Kibana returns 403 for the *whole* `_find` request if the key lacks access
> to any requested type, so a too-narrow feature privilege makes discovery return
> nothing at all rather than degrading. Tighten to `feature_dashboard.read` later if
> it tests clean.

> **Note on `expiration`.** A key created with `"expiration": "365d"` stops working
> on day 365 with no warning — the collector simply starts 403ing. Put the rotation
> in the calendar ahead of that date. Because the key is read from Secrets Manager,
> rotation is a secret update with no redeploy and no file edit on the server.

---

## 1. Registry (what we monitor) — two modes

The "registry" is just the list of dashboards to monitor and the panels expected on
each (so the collector can flag a **missing** panel). **Nothing is created or
changed in the cluster** — the "Federal Overview" dashboard and its linked
dashboards already exist and are left untouched. There are two ways to get the
list:

- **`api` mode (production):** query Kibana's Saved Objects API live on every run.
  No file on the server, and any dashboard/panel added, removed, or renamed is
  picked up automatically the next cycle. **This is the recommended production
  path** — see [3B](#3b-run-in-production-edge--aws-secrets-manager--live-discovery). Nothing to do
  in this step.
- **`export` mode (test / offline):** build a static manifest from a `.ndjson`
  export. Handy for a first run without hitting the API. Do this step only for
  `export` mode:

```bash
python scripts/build_registry.py federal_overview.ndjson \
    --app federal_overview \
    --out config/dashboards.generated.json
```

**Verify (export mode):** output shows `dashboards: 22` and `data panels total:
215`, and the hub is `Federal Overview`. Re-run it whenever the export changes —
this is exactly the staleness that `api` mode avoids.

---

## 2. Configure

```bash
cp config/settings.example.yaml config/settings.yaml
```

Edit `config/settings.yaml`:

- `kibana.base_url` — the Kibana URL.
- `elasticsearch.base_url` — the Elasticsearch URL.
- `kibana_space` — the space **ID** the dashboards live in. This is **`fed2`**, which
  is also the built-in default in code, so it normally needs no change. It is the
  `/s/<id>` URL slug, not the display name — confirm by opening the Federal Overview
  dashboard and reading the segment right after `/s/` in the URL. Override per
  environment with `DHM_SPACE`.
- Leave `elasticsearch.api_key` **empty** — we supply it per-run (test) or via AWS
  (prod).

- Per-dashboard load-time limits are not set here: they live in `config/thresholds.yaml`, which
  is committed and read from the folder of `settings.yaml` (see the README, *Load-time limits
  (per dashboard)*). `collector.thresholds` in `settings.yaml` can override an entry.

**Do not commit `config/settings.yaml`** — it is git-ignored.

---

## 3A. Run in the TEST environment (Chrome + key on the command line)

Set the browser to Chrome (either in `settings.yaml` or with an env var):

```bash
export DHM_BROWSER_CHANNEL=chrome
```

### 3A.1 Apply the ILM policy and index template (once per cluster)

```bash
python scripts/setup_elasticsearch.py --es-api-key "$APIKEY"
```

This creates exactly two things: the **ILM policy** and the **index template**. It
does **not** create the index.

> **The index is created automatically, not by us.** Because the template declares
> `data_stream: {}`, the first `_bulk` write in §3A.3 auto-creates the
> `dashboard-health-monitor` data stream and its first backing index
> (`.ds-dashboard-health-monitor-000001`). That is what the key's `auto_configure` /
> `create_index` privileges are for. So right after this step there is **no index
> yet** — `_search` returns 404 and Kibana's data-view picker lists nothing. That is
> expected. If you ever want to pre-create it anyway, use the data-stream API
> (`PUT /_data_stream/dashboard-health-monitor`) and **never** `PUT
> /dashboard-health-monitor`, which makes an ordinary index that then collides with
> this template.

**Verify:** both assets exist (expect `200` twice).

```bash
for asset in _ilm/policy/dashboard-health-monitor _index_template/dashboard-health-monitor; do
  curl -s -o /dev/null -w "$asset -> %{http_code}\n" \
    "$ES_URL/$asset" -H "Authorization: ApiKey $APIKEY"
done
```

### 3A.2 Smoke test one dashboard

Before collecting all 22, confirm the browser can drive Kibana and read render state
off a single dashboard:

```bash
python scripts/debug_spike.py --es-api-key "$APIKEY" \
    --dashboard-title "Federal Overview" --out debug.json
```

**Verify:** `debug.json` lists panels with real identity attributes, and the console
prints what the registry expected for that dashboard. If the two line up, the
selectors match this Kibana version.

If the browser fails to launch at all, fix that before going further — check
`DHM_BROWSER_CHANNEL` matches an installed browser (`chrome` here, not the `msedge`
default).

### 3A.3 Full dry run, then write for real

```bash
# collect the monitored dashboards (default: Federal Overview + all linked), write nothing
python scripts/run_collector.py --es-api-key "$APIKEY" --dry-run --out run.json

# looks good? write to Elasticsearch — this is what creates the data stream
python scripts/run_collector.py --es-api-key "$APIKEY"
```

`--dry-run` needs no Elasticsearch access at all, so it is a safe first pass even
before the key's write privileges are sorted out.

**Verify:** open `run.json` — panels have `render_ms` values and a mix of real
`render_status` values (`ok`, maybe `empty`). If everything is `timeout`/`missing`,
the DOM selectors need adjusting for the Kibana version — see
[Troubleshooting](#troubleshooting). Then confirm the write landed:

```bash
# the data stream now exists (it did not before this run)
curl -s "$ES_URL/_data_stream/dashboard-health-monitor" \
  -H "Authorization: ApiKey $APIKEY" | python -m json.tool | head -20

# and holds documents
curl -s "$ES_URL/dashboard-health-monitor/_search?size=1" \
  -H "Authorization: ApiKey $APIKEY" | python -m json.tool
```

The collector also prints `Indexed <n> documents into dashboard-health-monitor` —
`n` should match the dashboard count in the line above it.

---

## 3B. Run in PRODUCTION (Edge + AWS Secrets Manager + live discovery)

Edge is the default, so no browser setting is needed. Two production differences
from test: the key comes from AWS, and the dashboard list comes from Kibana's live
API — so **no `.ndjson` file is kept on the server** and dashboard/panel changes are
picked up automatically.

### 3B.0 Use live registry discovery

Set the registry source to `api` (in `settings.yaml` or via env):

```bash
export DHM_REGISTRY_SOURCE=api
# Which dashboards to monitor (collector.selection, default 'linked'):
#   - linked (default) -> the "Federal Overview" hub + every dashboard reachable
#                         from its navigation (the dashboards linked from that page)
#   - titles           -> exactly collector.include_titles
#   - all              -> every dashboard in the space
# Override via DHM_SELECTION / DHM_HUB_TITLE / DHM_INCLUDE_TITLES.
```

No `build_registry.py` step and no export file are needed in production. Each run
re-reads the current dashboards and their panels from Kibana, then applies the
selection.

### 3B.1 Store the connection settings in AWS Secrets Manager

Production holds nothing environment-specific and nothing sensitive on disk. One
secret carries the Kibana URL, the Elasticsearch URL and the API key as a JSON
object:

```bash
aws secretsmanager create-secret \
  --name federal_store \
  --region us-east-1 \
  --description "Dashboard Health Monitor: Kibana/ES endpoints + API key" \
  --secret-string '{
    "kibana_url":                   "https://<host>.kb.<domain>:9243",
    "elastic_url":                  "https://<host>.es.<domain>:9243",
    "ans_dashboard_health_monitor": "<base64 id:key>"
  }'
```

Those three field names are the defaults the code looks for, so nothing else needs
configuring. (A few alternate spellings — `es_url`, `api_key`, `elasticsearch_url` —
are also accepted, case-insensitively, so a pre-existing secret keeps working. To use
entirely different names, set `aws_secret_keys` in `settings.yaml`.)

Two things to get right:

- **`kibana_url` and `elastic_url` are different hosts** (typically `...kb...` vs
  `...es...`). Pointing both at Kibana makes every `_bulk` write 404 — we hit this
  in pre-staging. The collector warns when the two resolve to the same host.
- **`ans_dashboard_health_monitor`** is the base64 `id:key` value, the same string we
  pass to `--es-api-key` in test. Add `"kibana_api_key"` only if Kibana needs a
  *different* key; otherwise this one is used for both.

To rotate, update this one secret — no redeploy, no file edit on the server.

### 3B.2 Point the deployment at the secret

Two values tie the deployment to the secret, and both can come from the environment:

```yaml
aws_region: us-east-1                # [DHM_AWS_REGION] the default; AWS_REGION also works
aws_secret_id: federal_store # [DHM_AWS_SECRET_ID] the secret name or ARN
```

A `settings.yaml` is still needed, though — **`collector.registry_source` defaults to
`export`**, which reads `config/dashboards.generated.json`, a file we deliberately do
not deploy. Production must set it to `api`. `deploy/settings.prod.yaml.j2` does that
(see §3B.4), or set `DHM_REGISTRY_SOURCE=api` in the cron entry.

Leave `kibana.base_url`, `elasticsearch.base_url` and every `api_key` field empty
— the bundle supplies them. (If `settings.yaml` does carry URLs, the bundle wins:
the file holds defaults, the secret is the source of truth.) There are no
`DHM_KIBANA_URL` / `DHM_ES_URL` overrides to worry about — the URLs are not
environment-settable, so the secret cannot be bypassed by a stray export.

**Nothing else needs setting on the host.** To be explicit about what is *not*
required there:

| Not on the server | Where it comes from instead |
|---|---|
| the Kibana URL | the secret's `kibana_url` field |
| the Elasticsearch URL | the secret's `elastic_url` field |
| the API key | the secret's `ans_dashboard_health_monitor` field |
| `KB_URL` / `ES_URL` / `APIKEY` | nowhere — those are §0.0 shorthand for a human running `curl`, and the collector never reads them |
| a `.ndjson` export | Kibana's Saved Objects API, live, every run (§3B.0) |

The runner needs AWS credentials with `secretsmanager:GetSecretValue` on that
secret (instance role / task role / `AWS_PROFILE` — however this host normally gets
AWS access):

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": "secretsmanager:GetSecretValue",
    "Resource": "arn:aws:secretsmanager:us-east-1:<account-id>:secret:federal_store-*"
  }]
}
```

### 3B.3 Apply the assets, then run — **no URLs, no keys on the command line**

```bash
python scripts/setup_elasticsearch.py          # ILM policy + template; URL + key from AWS
python scripts/run_collector.py                # Edge; creates the data stream on first write
```

As in §3A.1, the first command creates only the ILM policy and index template; the
data stream appears on the first write. The `Connection:` line below confirms both
endpoints came from AWS.

Each run opens with a secret-free provenance line, so we can confirm the values
really came from AWS:

```
Connection: elasticsearch.api_key<-aws-bundle, elasticsearch.base_url<-aws-bundle, kibana.auth.api_key<-elasticsearch.api_key, kibana.base_url<-aws-bundle
```

`kibana.auth.api_key<-elasticsearch.api_key` is the expected reading when one
Elastic key authorizes both. Anything showing `<-settings` that we meant to come
from AWS means the field is missing from the secret (check the field names against
`aws_secret_keys`).

**Verify:** same search query as 3A.3 returns fresh documents.

> **Precedence recap:** URLs are `--kibana-url`/`--es-url` > AWS bundle >
> `settings.yaml` (no env step). API keys are CLI flag > env var > AWS bundle >
> value-specific AWS secret > `settings.yaml`. Passing `--es-api-key` or
> `--kibana-url` in prod would override AWS, which is why we omit them. A one-off override is still available
> for debugging: `python scripts/run_collector.py --kibana-url https://... --dry-run`.

### 3B.4 Deploying with Ansible

The repo is the deployment artifact, and the playbook is in it:

| File | What it is |
|---|---|
| `deploy/dhm-deploy.yml` | the playbook — checkout, virtualenv, settings, log dir, logrotate, cron |
| `deploy/settings.prod.yaml.j2` | the rendered `config/settings.yaml`: no endpoints, no credentials |

The playbook says `hosts: dhm_runners`, and Ansible only runs it against hosts in a group
of that name. **With no such group it prints `skipping: no hosts matched`, does nothing,
and exits 0**, which looks like success. `deploy/inventory.local.ini` defines the group as
the machine you are on. In order:

```bash
# 1. rehearse: runs the read-only preflight, previews every change
ansible-playbook -i deploy/inventory.local.ini deploy/dhm-deploy.yml --check --diff

# 2. first deploy, with the schedule left commented out
ansible-playbook -i deploy/inventory.local.ini deploy/dhm-deploy.yml -e dhm_cron_disabled=true

# 3. ILM policy + index template (runs only that task, as the service account)
ansible-playbook -i deploy/inventory.local.ini deploy/dhm-deploy.yml --tags setup

# 4. run the collector by hand as the service account (LINUX_BROWSER_SETUP.md, step 5c)

# 5. only when that is clean, enable the schedule
ansible-playbook -i deploy/inventory.local.ini deploy/dhm-deploy.yml
```

Why not just run step 5 first: it installs a live `*/30` entry, and if the cluster assets
do not exist yet, the first write auto-creates the data stream with default mappings
instead of ours. Undoing that means deleting the data stream and its data.

On Ansible Automation Platform the same order is a series of job template launches; the
inventory group, credential, project and extra variables are in
[`LINUX_BROWSER_SETUP.md`](LINUX_BROWSER_SETUP.md), step 9, and the manual
Elasticsearch write that should come first is step 8.

Set these in your inventory or with `-e`; the defaults in the playbook match our
pre-staging values:

```yaml
dhm_aws_secret_id: federal_store   # the secret from §3B.1
dhm_aws_region: us-east-1
dhm_cluster: fed2
dhm_space: fed2                             # the /s/<id> slug in production
dhm_cron_minute: "*/30"
dhm_python: python3                         # set to /usr/local/python-3.14/bin/python3 if
                                            # `sudo python3` is older than 3.10 (RHEL 8: 3.6)
dhm_cron_disabled: false                    # true = install the schedule commented out
```

What the playbook does, beyond the obvious:

- **Preflight.** Fails early and explicitly if Python is older than 3.10 or if
  **Edge is not on `PATH`** — the collector drives the system browser and downloads
  nothing, so a missing browser is a deploy-time error, not a runtime mystery.
- **Sets `registry_source: api`** in the rendered settings. This is the one setting
  production *must* override; the default `export` mode would look for an `.ndjson`
  manifest that is not deployed.
- **Runs `setup_elasticsearch.py` only under `--tags setup`.** That step needs the
  `manage_ilm` / `manage_index_templates` cluster privileges, which the long-lived
  collector key should not keep (§0.1). A routine redeploy skips it.
- **Creates `/var/log/dhm` and a logrotate rule** (weekly, 8 kept, compressed).
  Without the directory, cron output goes nowhere.
- **Runs as a dedicated `dhm` system account**, not root.

The rendered `config/settings.yaml` holds no endpoints and no credentials — verified
by rendering it and loading it back — so it is safe to commit the Jinja template
alongside the playbook and to leave the rendered file world-readable.

**Verify after the first deploy:**

```bash
sudo -u dhm bash -c 'cd /opt/dashboard-health-monitor && \
  DHM_AWS_SECRET_ID=federal_store DHM_AWS_REGION=us-east-1 \
  .venv/bin/python scripts/run_collector.py --dry-run'
```

`--dry-run` needs no Elasticsearch write access, so this exercises the secret, the
browser and Kibana discovery without touching the cluster. Check the `Connection:`
line shows `<-aws-bundle` for both URLs and the key.

---

## 4. Alerting

Add a notification connector id to each rule in `es/alerting/*.json`, then create
them in Kibana:

```bash
for rule in es/alerting/*.json; do
  curl -sS -X POST "$KB_URL/api/alerting/rule" \
    -H "Authorization: ApiKey $APIKEY" \
    -H "kbn-xsrf: true" -H "Content-Type: application/json" \
    -d @"$rule"
done
```

These are payloads we POST by hand — no script applies them. Creating rules needs
more than the collector key's read access (Kibana alerting write privileges), so use
an admin credential here rather than the key from §0.1.

Rules: load degraded/failed, any unhealthy panel (`panels_not_ok > 0`), and a
collector dead-man's-switch. These three payloads are the first version. The planned
alerts (persistence conditions, one message per rule, a heartbeat outside the cluster) are
specified in [`epic_tasks.md`](epic_tasks.md); the load-time one waits for the per-dashboard
limits to settle. **Validate each rule fires before attaching
notifications** (Kibana → Stack Management → Rules → Run rule).

---

## 5. Schedule it

Run one cycle every 15–30 minutes. Example cron for **production** (key from AWS,
so nothing secret is on the command line):

```cron
*/20 * * * * cd /opt/dashboard-health-monitor && DHM_AWS_SECRET_ID=federal_store /opt/dashboard-health-monitor/.venv/bin/python scripts/run_collector.py >> /var/log/dhm/collector.log 2>&1
```

Set the dead-man's-switch rule's window to 2× this interval (e.g. 40m).

---

## 6. Trend dashboard

### 6.1 Create the data view in Kibana

1. Kibana → **Stack Management → Data Views → Create data view**.
2. **Name:** `Dashboard Health & Load-Time Monitor` (or anything).
3. **Index pattern:** `dashboard-health-monitor*` (asterisk matches every ILM
   rollover of the data stream).
4. **Timestamp field:** `@timestamp`.
5. Save.

If the pattern picker doesn't list any matching stream, run one live cycle
first — the data stream is created by the first `_bulk` write, not by
`setup_elasticsearch.py`. Then reload the picker.

### 6.2 Build the dashboard

Import the ready-made one: `kibana/dashboard_health_monitor.ndjson` (light theme) or
`kibana/dashboard_health_monitor_dark.ndjson` (dark), through **Stack Management > Saved
Objects > Import** with *Automatically overwrite conflicts*, in the space you monitor. It opens on
the last 24 hours and carries its own *How to read this dashboard* guide. Regenerate it with
`python scripts/build_monitor_dashboard.py` after changing the layout. A second dashboard,
**FDB ES Operational Visibility Load-Times** (`kibana/fdb_es_load_times.ndjson`), holds the daily table for
Confluence: import it the same way, then run `python scripts/publish_report.py` to fill it and copy the table
(README, *Daily load-time report*). Building your own, the
useful pieces are:

- Load-time over time — Lens on `load_time_ms`, split by `dashboard_title`.
- Per-panel render time — Lens on nested `panels.render_ms`, split by
  `panels.panel_title`.
- Panel-health heatmap — count over `panels.render_status`.
- Top-line tiles — "dashboards failed now", "panels not_ok now" from the
  top-level rollups.

Once it and the alerts have run cleanly for an agreed soak period, retire the
manual daily review.

### 6.3 Migrating from a previous `.dashboard-health-monitor` stream

Older versions used a dot-prefixed name that Kibana hides from the data-view
picker. If a stream by that old name already exists, delete it and its template
before applying the new ones:

```bash
curl -sS -X DELETE "$ES_URL/_data_stream/.dashboard-health-monitor" \
  -H "Authorization: ApiKey <id:key>"
curl -sS -X DELETE "$ES_URL/_index_template/dashboard-health-monitor" \
  -H "Authorization: ApiKey <id:key>"
python scripts/setup_elasticsearch.py --es-api-key "<id:key>"
python scripts/run_collector.py --es-api-key "<id:key>"        # writes first docs
```

Historical data on the old stream is lost by the delete — but at this point in
rollout there shouldn't be much of it yet. If keeping the old data matters, use
[Reindex API](https://www.elastic.co/guide/en/elasticsearch/reference/current/docs-reindex.html)
into the new stream before deleting.

---

## Operational notes (built in)

- **Timeouts:** each dashboard is capped at `collector.dashboard_timeout_ms`
  (180s, sized for `time_from=now-30d` and heavy dashboards) unless it has its own
  `timeout_ms` in `config/thresholds.yaml` (Software Overview and Priority Risks: 300s); a
  hung dashboard is recorded `failed` and the cycle continues.
- **Load-time limits per dashboard:** `load_status` is judged against each dashboard's own
  `degraded_over_ms` / `failed_over_ms` (`config/thresholds.yaml`, falling back to the global
  30s / 120s). Every result records the limits it was judged against. How to set and review
  them is in the README, *Load-time limits (per dashboard)*; `scripts/baseline.py` computes
  them from the data.
- **Failing fast:** a timeout is not retried (`retry_on_timeout: false`); after
  `consecutive_failure_limit` (3) dashboards in a row fail to load, the rest of the run is
  written as `failed` with `load_error: "skipped: ..."`; no new dashboard starts after
  `max_run_seconds` (1500). Every run still writes one document per dashboard.
- **Politeness / request limits:** `collector.inter_request_delay_ms` (500ms) paces
  loads so Kibana is not hammered; dashboards load sequentially by default
  (`concurrency: 1`).
- **Retries:** a failed dashboard load is retried `collector.load_retries` (1) time, except a
  timeout (see *Failing fast*);
  ES writes retry on 429/5xx/connection errors with exponential backoff
  (`elasticsearch.max_retries`, `retry_backoff_s`), honouring `Retry-After`.
- **Bulk sizing:** documents are written in chunks of `elasticsearch.bulk_chunk_size`
  (500) so no single `_bulk` request is oversized.
- **Isolation:** an unexpected error on one dashboard becomes a `failed` document,
  never an aborted run.
- **Retention:** the ILM policy rolls the data stream monthly (or at 5 GB) and
  deletes after 365 days — roughly one year of historical performance kept per
  cluster. Tune both in `es/ilm_policy.json`.

---

## Troubleshooting

- **`pip install` fails building `greenlet` (e.g. `"this header requires
  Py_BUILD_CORE define"`, or a C++ compile error under `TMainGreenlet.cpp`)** —
  the installed Playwright version is too old for the Python version in use, so
  pip falls back to compiling an incompatible `greenlet` from source instead of
  using a prebuilt wheel. `requirements.txt` pins a Playwright version that
  supports current Python releases; make sure the environment is on that pinned
  version (`pip install -r requirements.txt` again, in a clean virtualenv), and
  confirm Python is 3.10+.
- **`invalid per-dashboard thresholds` when the collector starts** — an entry in
  `config/thresholds.yaml` is wrong; the message names it. See the README, *Load-time limits*.
- **Rows ending `(skipped)`** — the circuit breaker or the run-time cap fired (3 dashboards in a
  row failed to load, or the run passed `max_run_seconds`). Look at the first failed dashboard's
  `load_error`; Kibana is usually down or very slow.
- **A dashboard reads `degraded`/`failed` every run** — it has no limits of its own or they are
  too tight: `python scripts/baseline.py --trend` then `--yaml`, and review the result.
- **The per-dashboard fields are not searchable** — the template must be applied before the
  data stream is rolled over; apply it, verify, roll over again (README, *Load-time limits*).
- **All panels `timeout`/`missing`** — DOM selectors don't match this Kibana
  version. Everything version-specific is in `src/dhm/selectors.py`; adjust it and
  re-run the spike (step 3A.2). To see exactly what the browser sees on this
  version, run the diagnostic: `python scripts/debug_spike.py --es-api-key
  "$APIKEY" --dashboard-title "Federal Overview" --out debug.json`. Compare the
  observed attributes to what `selectors.py` expects and adjust. Kibana 8.19
  needed us to follow `aria-labelledby` for titles and add a DOM-order fallback,
  both included.
- **`no Elasticsearch API key`** — pass `--es-api-key`, set `DHM_ES_API_KEY`, or set
  `aws_secret_id` / `elasticsearch.aws_secret_id` (+ AWS credentials).
- **`no Kibana URL` / `no Elasticsearch URL`** — add `kibana_url` / `elastic_url` to
  the AWS secret, set them in `settings.yaml`, or pass `--kibana-url` / `--es-url` for
  a one-off. There is no env-var route for these. The provenance line printed at the
  top of every run says which source each value actually came from.
- **`is not a JSON object`** — the secret named by `aws_secret_id` holds a bare
  string. The bundle must be a JSON object
  (`{"kibana_url": ..., "elastic_url": ..., "ans_dashboard_health_monitor": ...}`).
  For a secret that holds only a key, use `elasticsearch.aws_secret_id` instead.
- **Values show `<-settings` when they should come from AWS** — the field is missing
  from the secret, or named differently; check it against `aws_secret_keys`.
- **`Chromium distribution 'msedge' is not found at /opt/microsoft/msedge/msedge`** —
  no Microsoft Edge on the host. The collector drives an already-installed browser, so
  this is host provisioning, not a code or config problem. First see what *is* there:

  ```bash
  ls -l /opt/microsoft/msedge/msedge /opt/google/chrome/chrome 2>/dev/null
  which microsoft-edge google-chrome chromium 2>/dev/null
  ```

  If Chrome is installed, just use it — Edge and Chrome are both Chromium, so the
  render detection is identical:

  ```bash
  export DHM_BROWSER_CHANNEL=chrome
  ```

  If nothing is installed, install a browser with the system package manager. On
  RHEL-family hosts, Edge:

  ```bash
  sudo tee /etc/yum.repos.d/microsoft-edge.repo >/dev/null <<'REPO'
  [microsoft-edge]
  name=microsoft-edge
  baseurl=https://packages.microsoft.com/yumrepos/edge
  enabled=1
  gpgcheck=1
  gpgkey=https://packages.microsoft.com/keys/microsoft.asc
  REPO
  sudo dnf install -y microsoft-edge-stable
  ```

  Playwright will also offer `playwright install msedge`. That works, but it downloads
  a browser — the thing we set out to avoid — and may be blocked in a restricted
  boundary, so prefer the package manager. `browser_channel: chromium` is worse still:
  it needs `playwright install chromium`, a download with no upside over the system
  browser.

  The collector warns about a missing browser **before** the discovery crawl, and on a
  failed launch prints which browsers it can see plus the exact
  `DHM_BROWSER_CHANNEL=` to switch to. The Ansible playbook fails preflight on this
  rather than at the first cron run.

  **If nothing is installed and the boundary restricts what you can fetch**, work out
  what is reachable before choosing:

  ```bash
  dnf repolist                                        # which repos this host has
  dnf list available 2>/dev/null | grep -Ei 'chromium|microsoft-edge|google-chrome'
  ```

  In preference order:

  | Option | Setting | Notes |
  |---|---|---|
  | Edge from Microsoft's repo | `DHM_BROWSER_CHANNEL=msedge` | matches production intent; needs `packages.microsoft.com` |
  | Chrome | `DHM_BROWSER_CHANNEL=chrome` | identical render behaviour (both Chromium) |
  | distro `chromium` package | `DHM_BROWSER_EXECUTABLE=/usr/bin/chromium` | usually in an internal mirror already; see the warning below |
  | `playwright install chromium` | `DHM_BROWSER_CHANNEL=chromium` | last resort — a download, which we set out to avoid |

  A distro chromium needs **`browser_executable`, not `browser_channel: chromium`** —
  the latter means Playwright's own downloaded build, a different browser entirely.
  That distinction has bitten us; the setting exists to make it explicit.

  **The next wall after installing a browser: shared libraries.** On a minimal server
  a browser package can install yet fail to start, because headless Chromium needs
  graphics and accessibility libraries that a server image omits. The symptom is a
  launch failure mentioning a missing `.so`. Check before blaming the collector:

  ```bash
  ldd /opt/microsoft/msedge/msedge | grep -i "not found"   # or your browser's path
  ```

  **Do not use `python -m playwright install-deps` on RHEL-family hosts.** It is
  hardcoded to `apt-get`: for any distro that is not Ubuntu, Debian or Mint it falls
  back to an Ubuntu profile and runs `apt-get`, which does not exist here. (Checked in
  Playwright's own source, not assumed.) On RHEL, installing the browser's RPM with
  `dnf` pulls in its declared dependencies automatically, which is the reason to
  prefer the vendor RPM over unpacking a browser by hand. If a library is still
  reported missing, install it by name; the usual suspects are `nss`, `nspr`, `atk`,
  `at-spi2-atk`, `cups-libs`, `libdrm`, `libxkbcommon`, `libXcomposite`, `libXdamage`,
  `libXrandr`, `mesa-libgbm`, `alsa-lib`, `pango`. On Ubuntu/Debian hosts
  `install-deps` does work.

  For the RHEL 8 EC2 host specifically, see
  [`LINUX_BROWSER_SETUP.md`](LINUX_BROWSER_SETUP.md).

- **`SSLCertVerificationError: ... self signed certificate in certificate chain`** —
  almost always a TLS-inspecting proxy between the runner and the endpoint, re-signing
  traffic with an internal CA. Against a public endpoint (e.g. Elastic Cloud, whose
  certificate is publicly valid) that is the only likely explanation. `requests`
  verifies against **certifi's** bundle, which has no reason to trust a corporate CA,
  so every REST call fails while a browser on the same host is often fine — the
  browser reads the OS trust store.

  The fix is to trust that CA, not to stop verifying. Find the bundle, then set
  `ca_bundle`:

  ```bash
  # common locations for the system bundle the proxy's CA is usually added to
  ls -l /etc/pki/tls/certs/ca-bundle.crt /etc/ssl/certs/ca-certificates.crt 2>/dev/null

  # confirm it actually validates the endpoint before wiring it in
  curl -sS --cacert /etc/pki/tls/certs/ca-bundle.crt "$KB_URL/api/status" -o /dev/null \
       -w 'HTTP %{http_code}\n'
  ```

  ```yaml
  ca_bundle: /etc/pki/tls/certs/ca-bundle.crt   # [DHM_CA_BUNDLE]
  ```

  If the CA is not in the system bundle yet, get the PEM from whoever runs the proxy
  and point `ca_bundle` at it directly. Also add it to the OS trust store, because the
  **browser** needs it too — otherwise discovery succeeds and every dashboard then
  fails to load.

  To prove the rest of the chain works before the CA is sorted, verification can be
  switched off temporarily. Every run then prints a warning saying so:

  ```bash
  DHM_KIBANA_VERIFY_TLS=false DHM_ES_VERIFY_TLS=false \
    python scripts/run_collector.py --dry-run --out run.json
  ```

  That is a diagnostic, not a configuration. In a government boundary especially, do
  not leave it set.

- **`ModuleNotFoundError: No module named 'yaml'`** (or `requests`, `boto3`) when
  running pytest or a script — a dependency did not install. Almost always a wheel
  problem rather than a missing step: a C-extension package pinned below the Python
  in use has no prebuilt wheel, pip falls back to the sdist, the build fails, and the
  module is simply absent. Check which interpreter is in play first, since the
  traceback names it:

  ```bash
  python -V && python -c "import sys; print(sys.executable)"
  pip install -r requirements.txt            # re-run and read the BUILD error
  python -c "import yaml, requests, boto3; print('deps ok')"
  ```

  We hit this twice: `playwright==1.44.0` pulled an old `greenlet` that would not
  compile on Python 3.13, and `PyYAML==6.0.1` (wheels only to cp312) failed on Python
  3.14. Both are fixed in the current `requirements.txt`, which covers cp310–cp314 —
  so if you see this, make sure the environment is on the current pins
  (`pip install -r requirements.txt` in a clean virtualenv), not an older checkout's.
  To check a pin yourself:

  ```bash
  curl -s https://pypi.org/pypi/PyYAML/6.0.3/json | grep -o 'cp3[0-9]*' | sort -u
  ```

- **`boto3 is not installed`** — the AWS path needs boto3 (`pip install -r
  requirements.txt` includes it), or pass the values on the command line instead.
- **`both ... 404 on _bulk`** — the warning means Kibana's and Elasticsearch's URLs
  resolved to the same host. Fix `es_url` in the secret (`...es...`, not `...kb...`).
- **Navigation/auth failures (`load_error`)** — check the browser can reach Kibana
  and the key/space is correct.
- **Selenium `WebDriverException`** — install `msedgedriver`/`chromedriver` on PATH
  or set `collector.webdriver_path`; the driver major version must match the browser.

---

## Appendix A — Selenium fallback

If the `playwright` pip package cannot be installed:

```bash
pip install -r requirements-selenium.txt
export DHM_BACKEND=selenium
# Edge (prod): ensure msedgedriver is on PATH, or set collector.webdriver_path
# Chrome (test): export DHM_BROWSER_CHANNEL=chrome  (chromedriver on PATH)
```

Everything else (steps 1–6) is identical — the Selenium backend produces the same
documents.
