# Dashboard behavior

orch-hub serves a dependency-free, mobile-first single-page application from
the same FastAPI process as its protected data routes. It is designed for one
operator checking a portfolio from a phone, tablet, or another computer on a
private network.

## Login and credential handling

The bootstrap shell (`/`, `/app.js`, and `/styles.css`) is public because a
browser cannot attach a bearer header to ordinary page navigation. The shell
contains no repo data or secret.

On first load, the dashboard asks for the bearer token and stores it in that
browser profile's `localStorage`. Every data request carries
`Authorization: Bearer <token>`. Tokens are not put in cookies, query strings,
URL fragments, SSE URLs, or server logs. A 401 clears the stored token and
returns to the login gate.

The login gate says where the token comes from: on the Mac running orch-hub,
`orch-hub open` opens the dashboard and copies the token to the clipboard, and
`orch-hub token --copy` only copies it. Paste it into the token field and press
Connect. Where the browser can read the clipboard (a secure context, such as
https or the `localhost` page `orch-hub open` uses, exposing
`navigator.clipboard.readText`), the gate also shows a **Paste** button that
fills the field from the clipboard, trimmed. Paste never submits; a refused
clipboard permission or an empty clipboard leaves a short note instead. Over a
plain-http tailnet address the button is absent, and an ordinary paste into the
field works as before.

Use only a trusted device and browser profile. The HTTP service must still stay
on localhost or inside a private tailnet; bearer authentication is not a
replacement for that network boundary.

## Main views

| View | What it shows |
|---|---|
| Overview | Repos ready, active tasks, current activity, outcomes needing attention, display-only Claude/Codex capacity, and the cross-repo Layer 2 evaluation state with its per-job cancel control |
| Repos | Registry-backed repo cards with readiness, live-run state, active-task counts, latest commit, and housekeeping warnings |
| Repo detail | One repo's readiness, commits, task inventory, live run, and remote-intake entry point |
| Tasks | Cross-repo active task inventory with repo, status, text, and blocker filters |
| Task detail | Task frontmatter/body, current or recent run, session context, Start/Stop controls, logs, and pending questions |
| Runs | Cursor-paged history grouped by repo/task, including session rollups and authoritative launch snapshots |
| Auto | Auto cycles, changes since the last review, task and decision evidence, usage and the planner timeline |
| Log view | Bounded recent tail for ended runs or a bearer-authenticated live SSE stream |
| Intake review | Draft/revise/confirm/cancel lifecycle with a metadata-only audit trail |
| Task evaluation | Layer 1 metrics, optional Layer 2 reports, evidence/provenance, and evaluation history |
| Evaluation reports | Globally ordered cross-repo feed of complete archived-task reports |

The Overview refreshes while visible. Missing subscription-usage data degrades
only its own panel; evaluation failures remain isolated to history and
evaluation surfaces. Neither becomes repo health or a launch gate. The Layer 2
section is a read with one control, and it changes only what gets *measured*:
cancelling stops one attempt, killing its model turn if one is running, and
touches neither readiness, run state, nor launch/intake admission. A Cancel
pressed after that job's turn has already returned reports that the job is
settling instead of stopping it; the row shows the outcome it reached on the next
refresh. Nothing on this section can start an evaluation — a Layer 2 turn begins
only from a task's own evaluation view.

## Auto run reports

Open **Auto** (`#/auto`) or follow **Auto run report** from Runs or a repo
detail page. Choose a registered project and a report window. **Refresh**
reads the local records again. Reading a report makes no model calls and
does not wake the planner, answer a question, dispatch work or control Auto.

- **Current or latest cycle** selects the active `auto_run_id`, otherwise
  the most recently ended cycle. A pause, release, resumption, takeover,
  client change, task split or midnight can all occur in one cycle. Pick
  a dated cycle in the same menu to inspect an earlier one.
- **Available history** is the fallback when Coord has no reliable cycle
  record. A legacy cap stop can identify outstanding questions at that
  instant. The start of a driver's tenure cannot establish the start of Auto.
  An interrupted cycle's end is an upper bound. Partial cycles are labeled.
- **Since last review** spans every cycle of the selected project. The first
  read starts with all available history. **Mark as reviewed** advances the
  shared local cursor through the start of that snapshot. Refreshing alone
  leaves it unchanged. Activity during reading belongs to the next review.
  Delayed records bearing earlier timestamps remain visible in **All available
  history** and **Custom dates**. The dashboard and Coord CLI share progress
  when running under the same host account for the same real project path.
- **Custom dates** uses the displayed browser time zone. The start is
  inclusive and the end exclusive. Either bound can be left empty.

Each start, end, question and reply counts at its own timestamp. An earlier
question can provide context for a new answer without counting as a new
question. Outstanding questions include carry-ins. Session totals use the
full sessions of runs started in the window. Change requests come from the
current task files, counted once per started task ID.

Use **Needs attention** to jump to evidence. **Decisions** shows the original
question, Hub receipt, responder, planner basis when recorded and wait time.
A planner journal entry alone cannot confirm delivery. **Tasks** shows split
and continuation details, run IDs and log links. **Timeline** includes the
closing event of a selected cycle. **Usage & policy** separates the selected
cycle's readings from the latest project snapshot. Holds, blockers, task
files and subsequent replies can change after a stop. An absent end record
does not establish process liveness. Keep these reports private.

## First run: adding a repo

orch-hub lists only repos registered with Mandrel. When the repo list loads
successfully and is empty, Overview, Repos, and Tasks show a **Get started**
card instead of an empty state. The Overview also omits its all-clear texts
("Nothing needs attention right now.", "No live runs.", "No recent runs.") so
an empty hub never reads as healthy. A repo list that failed to load is not
this state; those views keep their usual error or unavailable handling. The
card offers two routes:

- **Tell your coding agent.** *Copy prompt for your agent* copies a prompt that
  points the agent at the
  [add-a-repo guide](https://github.com/qinglin89/orch-hub/blob/dev/docs/agent-setup.md#add-a-repo).
  Replace `/path/to/your-repo` before sending it. Without clipboard access (a
  plain-http address) the button says so, and the prompt text stays
  selectable.
- **Run it yourself.** Deploy with
  `~/.local/share/mandrel/bin/mandrel deploy --bootstrap-orchestrator /path/to/your-repo`
  (the installer's default Mandrel location; use your own checkout's
  `bin/mandrel` if Mandrel lives elsewhere), commit `.gitignore` and
  `.ai-deploy-lock.json`, then run `/ai-init` in that repo with your coding
  agent and commit `.ai/`.

The card only explains and copies text. Every step runs on the Mac; no
dashboard control writes into a target repo. Once Mandrel registers the repo,
it appears on the next load or Overview refresh.

## Readiness fixes

Wherever the dashboard lists failed readiness checks (repo cards, repo detail,
the task-detail run controls, and the New task intake refusal), each check shows
its message and, under it in muted text, a one-line **Fix:** hint from the hub.
The hint is usually a command to run on the Mac, for example
`<mandrel>/bin/mandrel deploy --bootstrap-orchestrator <repo>` for a missing
deploy piece, or the first few uncommitted paths for a dirty tree. Overview
attention rows stay a compact list of failed check names; their hints ride the
row's tooltip, and the row opens repo detail, where they are listed in full.
Hints are guidance only. They never change which checks fail or what gates a
launch or intake.

## Starting a run

The task-detail Start dialog queries
`GET /api/repos/{repo_id}/orchestrator-config`. orch-hub understands Mandrel's
current backend/profile launch schema; the target repo's deployed orchestrator
is the source of truth for resolved defaults and published model/effort choices.

- One run has one shared backend.
- DEV and REVIEW choose their profiles independently.
- Each role can inherit Default, select an available named profile such as
  Standard or Excellent, or use Custom overrides.
- On the `cc-codex` backend, a Custom role selects its own agent, model, and
  effort as a complete tuple.
- Option catalogs are filtered by backend, role, and agent. When a catalog is
  absent, that role degrades to explained free text rather than a hub-invented
  list. An uncatalogued model remains reachable through Other.
- Changing an agent clears model and effort values that belonged to the prior
  agent.
- The optional plan gate is independent of profile selection.

If the config query fails or reports a deployment too old to accept role-local
launch flags, Start is disabled with the orchestrator's reason. The hub never
guesses a launch policy.

Start is also withheld when the task is not runnable, the repo fails raw launch
readiness, another run is live, or a non-terminal remote intake owns the repo's
admission slot. A `blocked` task requires explicit acknowledgement.

## Human questions and stopping

A waiting run exposes its current question on task detail. Ordinary questions
offer Discuss and Answer; plan gates offer Feedback and Confirm. The server
normalizes those modes against the question kind and rejects an answer whose
button intent would be ambiguous.

Stop requests are graceful. The dashboard writes the control-dir `stop.flag`
through `POST /api/runs/{run_id}/stop`; the scheduler consumes it at the next
session boundary or during an outstanding human-input wait. It does not kill
the current coding-agent process immediately. Stopping the launchd service is a
different operation and does not stop detached runs.

## Remote task intake

New Task Intake starts a Claude-backed draft without writing `.ai-tasks/` in
the target repo. The operator can review the complete proposed task and index
entry, request changes through the same intake session, confirm, or cancel.
Only confirmation reaches the write path.

Starting an intake requires the same full repo readiness report as launch,
including a clean worktree and deployed scheduler. A live run and a
non-terminal intake cannot coexist for one repo. The UI shows the blocking run
or intake and links to the surface where the operator can resolve it.

## History, logs, and evaluation

Run history is server-paged and newest first. Each task group keeps its
frontmatter estimate beside observed development sessions, per-session context,
elapsed run time, events, and the effective configuration captured from the
run itself. Historical task links continue working after task closeout by
falling back to the local task archive.

Each run card also carries a `Protocol identity:` disclosure: whether the hub
can prove which deployed protocol that run ran under end to end, and when it
cannot, which reason applies. See
[Protocol provenance](evaluation.md#protocol-provenance).

`Protocol identity coverage →` opens the aggregate of that field over every run
and every published task (`#/protocol`): how many carry a verified identity and
what the reasons are for the rest. A republished task counts once, under its
newest report, with the report-version figures shown beside the task ones. It is
a read — it starts no check and repairs no run — and it stays available with the
evaluation sidecar switched off, since the run half is a property of run records.

Ended runs show a bounded recent log tail. Live runs use `fetch` plus a
`ReadableStream` reader so the bearer header remains attached; browser
`EventSource` is not used. Log text is inserted as text, not HTML.

When evaluation is enabled, Run history links each task group to its evaluation
sidecar. Layer 1 generates deterministic metrics. Layer 2 starts an asynchronous
Claude-backed job, persists its state, and reports bounded failure diagnostics.
Complete Layer 1 + Layer 2 evaluations for archived tasks can appear in the
global report feed. See [Task evaluation](evaluation.md) for the artifact and
provenance contract.
