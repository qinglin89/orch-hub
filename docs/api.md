# HTTP API reference

orch-hub exposes one FastAPI service for the dashboard and for trusted clients
inside the same private-network boundary. Inventory routes reuse registry and
readiness services also used by the CLI; run, intake, and evaluation routes
delegate to their owning application services.

## Access and authentication

The default base URL is `http://127.0.0.1:8765`.

The public allowlist is deliberately small:

| Method/path | Purpose |
|---|---|
| `GET /api/health` | Minimal `{"status":"ok"}` liveness probe |
| `GET /` | Dashboard bootstrap HTML |
| `GET /app.js` | Dashboard client code |
| `GET /styles.css` | Dashboard styles |

Every operational data and action route requires
`Authorization: Bearer <token>`. With no configured token, protected routes
return 503; a missing or invalid presented token returns 401. Unknown and
future paths are protected by the same default-deny middleware unless
deliberately added to the public allowlist.

```bash
curl -H "Authorization: Bearer $ORCH_HUB_TOKEN" \
  http://127.0.0.1:8765/api/repos
```

OpenAPI routes are protected too. A trusted client can retrieve the schema with
an authenticated request to `/openapi.json`.

## Portfolio and inventory

| Method/path | Purpose |
|---|---|
| `GET /api/repos` | Managed repos, launch readiness, latest commit, and housekeeping state |
| `GET /api/auto/projects` | Registered project names with local Coord and Auto switch indicators |
| `GET /api/repos/{repo_id}/auto-report` | Local Auto report for a registered project |
| `POST /api/repos/{repo_id}/auto-report/review` | Explicitly acknowledge an incremental snapshot |
| `GET /api/usage` | Display-only Claude and Codex subscription capacity |
| `GET /api/tasks` | Active task inventory across all repos |
| `GET /api/repos/{repo_id}/tasks` | Active task inventory for one repo |
| `GET /api/repos/{repo_id}/tasks/{task_id}` | One indexed task plus its raw active task-file body |
| `GET /api/repos/{repo_id}/commits` | Recent commits, newest first |
| `GET /api/repos/{repo_id}/orchestrator-config` | Target orchestrator's resolved launch configuration and option catalog |

`repo_id` is the name in the Mandrel registry, not a filesystem path. Inventory
keeps missing index/file states explicit rather than silently dropping them.
The task-detail route is active-index scoped; historical run/task access uses
the run-scoped route below.

Dashboard reads share a repo-discovery and readiness snapshot, warmed at startup.
After 30 seconds, reads return the last successful snapshot immediately while one
background refresh updates it; a failed refresh keeps that snapshot. Task files,
commit history, and orchestrator configuration are still read on each request.
Run and intake starts always discover repos and check readiness afresh.

### Auto reports and review progress

The three Auto routes use the normal bearer header and fresh registry
membership. They send `Cache-Control: no-store`. The dashboard selector
prefers projects with Auto enabled. Only configured, registered lanes
participate. The report matches local Hub run IDs and repo paths to Coord
evidence and ignores path fields such as `control_dir` in run records.
The reader uses the mandrel-coord Auto report v1 file formats directly.
It never loads project scripts. A read is bounded to 16 MiB per file and
64 MiB across the report. Inaccessible or malformed evidence can yield
warnings alongside a partial report.

The report accepts `window=latest` (default), `history`, `since-review`, a
32-character lowercase hex Auto run ID or `range` with `since` and/or `until`.
Date bounds alone imply `range`. Use ISO dates or timestamps and encode a
literal plus sign as `%2B`. Zone-free values use host local time. The browser
sends UTC instants. Unknown or repeated parameters and invalid intervals
return 400. Unknown projects and unknown cycle IDs return 404.

`available: false` indicates that the project's Coord directory is absent
or inaccessible. A successful read includes `auto_runs`, selected-cycle
metadata, `summary`, `tasks`, `questions`, `events`, `policy`, `usage`,
`pending_at_stop`, `snapshot`, `held`, `dependencies` and `warnings`.
The [dashboard guide](dashboard.md#auto-run-reports) explains the counts.
The selected cycle uses Coord's UTF-8 journal offsets where available.
The end event belongs to its cycle even when ordinary time filters would
exclude it. Legacy records without reliable IDs use `window=available`.

An incremental GET supplies `review.snapshot_at` and an opaque `receipt`.
Only explicit confirmation sends `{"receipt":"<value from that GET>"}`
to the review POST. The server verifies the snapshot against the registered
project and returns `reviewed_through`. A stale receipt after a server restart,
a mismatched project or an unsafe cursor produces a 409. Refresh before
retrying. When progress is unreadable, the report flags `review_error`
and withholds the receipt.

This POST writes only local review progress. The cursor is
`~/.mandrel-coord/reviews/<key>.json`, version 1. The key is SHA-256 of the
UTF-8 real absolute project path. Writers take an exclusive flock on
`<key>.lock`, reread and advance monotonically by atomic replacement with
mode 0600. GET requests create neither directories nor locks.

### Readiness payload

Each repo in `GET /api/repos` carries a `readiness` object. CLI
`orch-hub repos --json` emits the same objects, and the dashboard's repo cards,
repo detail, run controls, and intake section all read it from this route.
`checks` lists only the failed checks, in the stable check order:

```json
{
  "ready": false,
  "checks": [
    {
      "name": "venv_python_exists",
      "message": "missing: /work/app/.mandrel/orchestrator/.venv/bin/python",
      "hint": "run /opt/mandrel/bin/mandrel deploy --bootstrap-orchestrator /work/app to create the scheduler's Python environment (needs a Python 3.11+; --orchestrator-python /path/to/python picks one)"
    },
    {
      "name": "git_clean",
      "message": "working tree has uncommitted changes",
      "hint": "commit or stash the uncommitted changes: .gitignore, .ai-deploy-lock.json; right after a mandrel deploy these are usually .gitignore and .ai-deploy-lock.json"
    }
  ]
}
```

`name` and `message` are unchanged by hints. `hint` is an additive, optional
string: a one-line fix for that failure, usually a copy-pasteable command that
names the configured absolute Mandrel CLI path and a shell-quoted repo path.
Hints never contain secrets. A failure item omits the `hint` key when the hub
has no hint for it, so clients should treat it as optional and render nothing
when it is absent. Hints are guidance only and never change which checks fail
or whether a launch or intake is allowed.

A Mandrel CLI that is missing or cannot be executed (for example a
non-executable `bin/mandrel`) does not fail the route. Discovery falls back to
the Mandrel registry file, and readiness reports a failed `mandrel_status`
check with a hint naming `ORCH_HUB_MANDREL_PATH` and
`orch-hub setup --mandrel <path>`.

## Runs, history, logs, and human input

| Method/path | Purpose |
|---|---|
| `POST /api/runs` | Start one repo-local orchestrator run |
| `GET /api/runs` | Current and known run states |
| `GET /api/history/runs` | Cursor-paged history or a bounded recent summary |
| `GET /api/runs/{run_id}` | One run's current state |
| `GET /api/runs/{run_id}/task` | Run-associated task body, active first and archive fallback |
| `POST /api/runs/{run_id}/stop` | Request graceful stop at a scheduler boundary |
| `GET /api/runs/{run_id}/sessions` | Live or persisted per-session context summary |
| `GET /api/runs/{run_id}/effective-config` | Authoritative launch snapshot parsed from the run |
| `GET /api/runs/{run_id}/logs` | Bounded recent log tail |
| `GET /api/runs/{run_id}/logs/stream` | Bearer-authenticated SSE log stream |
| `GET /api/escalations` | Pending questions across live runs |
| `POST /api/runs/{run_id}/escalations/{seq}/answer` | Answer or discuss one pending question |

Run starts fail closed on readiness, repo admission, task legality, and an
uninterpretable launch selection. One repo may have at most one live run. A
non-terminal remote intake also holds that repo's admission slot.

One start-request field is hub-only and never becomes orchestrator argv:
`acknowledge_blocked` (launch a `blocked` task anyway). A completed run generates
its task's deterministic Layer 1 report and starts no model turn, so there is no
launch-time Layer 2 choice to make; a semantic report is asked for explicitly on
the task's evaluation view (see `docs/evaluation.md`).

The launch snapshot a run stores and serves — on the effective-config route and
embedded per run in run history — is the orchestrator's startup line minus its
`options` catalog. That catalog states what any launch may select rather than
what this run resolved to, so it belongs to
`GET /api/repos/{repo_id}/orchestrator-config`, the live query a client builds a
launch selection from, and not to a per-run record.

The stop route is graceful: it writes the scheduler's stop request and returns.
The scheduler consumes it at the next session boundary or during an outstanding
human-input wait; it does not kill the current coding-agent process immediately.
Log streams use `fetch` with an authorization header rather than browser
`EventSource`, which cannot attach that header.

## Remote task intake

| Method/path | Purpose |
|---|---|
| `POST /api/intakes` | Start a draft for one repo |
| `GET /api/intakes` | List known intake records |
| `GET /api/intakes/{intake_id}` | Current draft and lifecycle state |
| `GET /api/intakes/{intake_id}/history` | Current intake record plus metadata-only audit events |
| `POST /api/intakes/{intake_id}/revise` | Ask the existing intake session for a revised draft |
| `POST /api/intakes/{intake_id}/confirm` | Confirm and write the reviewed task into the target repo |
| `POST /api/intakes/{intake_id}/cancel` | Cancel without writing the target repo |

Draft and revise turns are read-only over the target repo. Confirmation is the
only route that reaches the task write path. The default intake backend uses an
installed and authenticated Claude CLI. Starting an intake shares the full repo
readiness and admission gates used for launch: the worktree must be clean and
no live run or other non-terminal intake may own the repo.

## Task evaluation and report feed

| Method/path | Purpose |
|---|---|
| `GET /api/evaluation` | Whether the optional evaluation subsystem is enabled |
| `GET /api/evaluation/doctor` | Layer 2 backend availability without a model call |
| `GET /api/evaluation/queue` | Cross-repo census of the Layer 2 job store: one record per task holding its latest attempt, plus the jobs still outstanding |
| `GET /api/repos/{repo_id}/evaluations/{task_id}` | Persisted evaluations for an active or archived task |
| `GET /api/repos/{repo_id}/evaluations/{task_id}/{evaluation_id}` | One evaluation's artifacts |
| `POST /api/repos/{repo_id}/evaluations/{task_id}/evidence` | Generate a fresh bounded evidence pack |
| `POST /api/repos/{repo_id}/evaluations/{task_id}/metrics` | Generate deterministic Layer 1 metrics |
| `POST /api/repos/{repo_id}/evaluations/{task_id}/semantic/job` | Start or reuse an asynchronous Layer 2 job |
| `GET /api/repos/{repo_id}/evaluations/{task_id}/semantic/job` | Read the current Layer 2 job state |
| `POST /api/repos/{repo_id}/evaluations/{task_id}/semantic/job/cancel` | Cancel a held or in-flight Layer 2 job: stops its model turn and frees its slot; `409` once the turn has returned and the result is being settled |
| `GET /api/evaluation/reports` | Cursor-paged cross-repo report feed |
| `GET /api/evaluation/reports/{report_key}` | One published report bundle |
| `GET /api/evaluation/reports/{report_key}/artifacts/{name}` | Exact persisted artifact bytes |

`GET /api/protocol-coverage` reports how many runs and how many published tasks
carry a verified deployed-protocol identity, and the reasons for the rest. A task
is answered by its newest published report, with the report-version counts
carried beside the task ones. It sits outside `/api/evaluation` on purpose: its
run half is a property of run records and still answers while the evaluation
subsystem is disabled, where its report half states that as its reason instead.

Evaluation writes only hub-owned artifacts under `ORCH_HUB_DATA_DIR`; it does
not mutate target repos, task files, run records, or Mandrel protocol state.
Layer 1 is deterministic. Layer 2 invokes Claude over a bounded persisted
evidence prompt. See [Task evaluation](evaluation.md) for evidence, retention,
provenance, and report-feed semantics.

## Error model

| Status | Meaning |
|---|---|
| 400 | Invalid launch selection, query, or lifecycle input |
| 401 | Missing or invalid bearer token |
| 404 | Unknown resource, or a disabled optional evaluation route |
| 409 | Repo busy, lifecycle conflict, duplicate answer, or incoherent artifact identity |
| 410 | Published evaluation artifact was pruned or not retained |
| 422 | Request body does not match the declared API schema |
| 500 | Registry, storage, or internal consistency failure |
| 502 | The target orchestrator could not provide a usable configuration |
| 503 | No service bearer token is configured |

Operational failures return concise details and structured conflict fields
where a client needs the blocking run, intake, or readiness reason. Presented
tokens and secret Bark URLs are never echoed.
