"""Read the local mandrel-coord Auto report contract from a Hub trust boundary.

Mirrors mandrel-coord/bin/auto_report.py (journal, receipt and task formats,
policy allowlist and attribution). The CLI can follow sibling lanes and paths
that an HTTP request must not access. Never import or execute a repo's code,
use a path from run.json, or scan the contents of unrelated runs.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .auto_window import CYCLE_ID, ReportRange, instant, project_window
from .models import ManagedRepo
from .sessions import parse_sessions

TASK = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}-[a-z0-9-]+")
RUN = re.compile(r"(?<![\w.-])[0-9]{8}T[0-9]{6}Z-[a-zA-Z0-9._-]+")
HEADER = re.compile(r"^### (\S+) \| lane (\S+) \| (\S+) \| ([^|\n]+?) \| ([^\n]+)$", re.M)
QUESTION = re.compile(r"^question: run (\S+) seq ([0-9]{1,10}) kind (\S+)", re.M)
CONTROL = re.compile(r"([0-9]{1,10})-(question|answer)\.json")
POLICY = {"client", "lanes", "max-lanes", "lane-target", "answers", "refill",
          "fixed-lanes", "codex-model", "claude-model",
          "risk", "merge", "codex-cap", "all-cap", "fable-cap", "since"}
FILE_LIMIT = 16 * 1024 * 1024


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


@contextmanager
def _directory(root: Path, *parts: str) -> Iterator[int]:
    """Pin each directory before opening children, including under control/."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for name in parts:
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


class _Records:
    """Request-local bounded reads. A missing optional file is a normal state."""

    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.remaining = 64 * 1024 * 1024

    def names(self, root: Path, *parts: str) -> set[str] | None:
        try:
            with _directory(root, *parts) as fd:
                return set(os.listdir(fd))
        except FileNotFoundError:
            return None
        except OSError:
            self.warnings.append(f"Cannot read {parts[-1]} directory safely.")
            return None

    def read(self, root: Path, *parts: str, required: bool = False) -> str | None:
        try:
            with _directory(root, *parts[:-1]) as fd:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                with os.fdopen(os.open(parts[-1], flags, dir_fd=fd), "rb") as stream:
                    info = os.fstat(stream.fileno())
                    limit = min(FILE_LIMIT, self.remaining)
                    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                        raise ValueError
                    raw = stream.read(limit + 1)
                    if len(raw) > limit:
                        raise ValueError
                    self.remaining -= len(raw)
                    return raw.decode("utf-8")
        except FileNotFoundError:
            if not required:
                return None
        except (OSError, ValueError):
            pass
        self.warnings.append(f"Missing, unsafe or unreadable record ({parts[-1]}).")
        return None

    def obj(self, root: Path, *parts: str, required: bool = False) -> dict:
        raw = self.read(root, *parts, required=required)
        if raw is None:
            return {}
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                # Reject escaped unpaired surrogates before JSON response encoding.
                json.dumps(data, ensure_ascii=False).encode()
                return data
        except (ValueError, RecursionError):
            pass
        self.warnings.append(f"Malformed record ({parts[-1]}).")
        return {}


def project_choices(repos: list[ManagedRepo]) -> list[dict]:
    """Names only, prioritizing projects with a local Auto switch or history."""
    choices = []
    for repo in repos:
        names = _Records().names(repo.path, ".coord") or set()
        choices.append(dict(name=repo.name, configured="project.json" in names,
                            enabled="AUTO" in names))
    return sorted(choices, key=lambda p: (not p["enabled"], not p["configured"], p["name"]))


def _journal(raw: str, lanes: dict[str, int], files: _Records) -> list[dict]:
    headers = list(HEADER.finditer(raw))
    events = []
    allowed = {str(n) for n in lanes.values()} | {"-"}
    for i, match in enumerate(headers):
        ts, lane, task, event, actor = match.groups()
        end = headers[i + 1].start() if i + 1 < len(headers) else len(raw)
        if lane not in allowed:
            continue
        at = instant(ts)
        if not at:
            files.warnings.append("A journal entry has no valid timestamp.")
            continue
        events.append(dict(at=at, lane=lane, task=task, event=event, actor=actor,
                           body=raw[match.end():end].strip()))
    return sorted(events, key=lambda e: e["at"])


def _usage(row: dict) -> dict | None:
    name = _text(row.get("name"))
    if name + "-cap" not in POLICY:
        return None
    used, cap = row.get("used"), row.get("cap")
    if not all(isinstance(v, (str, int)) and re.fullmatch(r"[0-9]{1,3}", str(v))
               for v in (used, cap)):
        return None
    return dict(name=name, used=int(used), cap=int(cap), at=instant(row.get("at")))


def _boundary(data: dict, kind: str, at: datetime | None, policy: dict) -> list[dict]:
    """Only frozen evidence from this cycle may describe start or stop."""
    if not at or (kind == "off" and data.get("end_reason") == "interrupted"):
        return []
    events = _rows(data.get("events"))
    event = next((e for e in events if e.get("kind") == kind and instant(e.get("at")) == at), {})
    # v1 could bind legacy dispatches before recording the opening sample.
    # Retain the original partial flag and never use a later account reading.
    if not event and kind == "on" and data.get("partial") is True:
        openings = [i for i, e in enumerate(events) if e.get("kind") == "on"]
        if len(openings) == 1 and openings[0] > 0:
            i = openings[0]
            opened = instant(events[i].get("at"))
            end = instant(data.get("ended_at"))
            if (opened and at <= opened and (not end or opened <= end)
                    and instant(events[0].get("at")) == at and events[i].get("driver")
                    and all(e.get("kind") == "dispatch" and e.get("reason") == "reconciled"
                            and e.get("driver") == events[i]["driver"]
                            and e.get("client") == events[i].get("client")
                            for e in events[:i])):
                event = events[i]
    client = event.get("client") or policy.get("client")
    rows = event.get("usage", data.get("usage") if kind == "off" else [])
    return [r for row in _rows(rows) if (r := _usage(row)) and r["at"] and r["at"] <= at
            and 0 <= r["used"] <= 100 and 1 <= r["cap"] <= 100
            and (not client or (client == "codex") == (r["name"] == "codex"))]


def _readings(selected: dict, cycles: list[dict], timeline: list[dict]) -> dict:
    if not selected:
        for e in reversed(timeline):
            if e["event"] == "off" and e.get("auto_run_id"):
                selected = next((r for r in cycles if r["auto_run_id"] == e["auto_run_id"]), {})
                break
            if (e["event"] == "usage-cap" and e["actor"] == "auto"
                    and e["lane"] == e["task"] == "-"):
                m = re.fullmatch(r"weekly (Codex|Fable|all-models) usage ([0-9]{1,3})% is at or above the cap "
                                 r"([0-9]{1,3})%; auto mode switched off \(driver [\w.-]+\)\.", e["body"])
                if m and 1 <= int(m[3]) <= int(m[2]) <= 100:
                    name = {"Codex": "codex", "Fable": "fable", "all-models": "all"}[m[1]]
                    row = dict(name=name, used=int(m[2]), cap=int(m[3]), at=e["at"])
                    return dict(usage_at_start=[], usage_at_stop=[row])
                break
    return dict(usage_at_start=selected.get("usage_at_start", []),
                usage_at_stop=selected.get("usage_at_stop", []))


def _snapshot(files: _Records, root: Path, names: set[str], cfg: dict,
              lanes: dict[str, int], pending: list[list[str]]) -> dict:
    on = "AUTO" in names
    options = files.read(root, ".coord", "AUTO" if on else "auto-last", required=on)
    settings = {k: v for line in (options or "").splitlines()
                for k, sep, v in [line.partition(": ")] if sep}
    policy = {k: v for k, v in settings.items() if k in POLICY}
    active = settings.get("auto_run_id", "") if on else None
    usage = []
    for line in (files.read(root, ".coord", "auto-usage") or "").splitlines():
        parts = line.split("\t")
        if len(parts) < 3 or parts[0] + "-cap" not in policy:
            continue
        name, used, ts = parts[:3]
        cap = policy[name + "-cap"]
        reading = _usage(dict(name=name, used=used, cap=cap, at=ts))
        if not reading:
            files.warnings.append("Invalid Auto usage reading.")
            continue
        usage.append(reading)

    state = files.read(root, ".coord", "state.md") or ""
    held = [f"{n}:{task}" for n, items in re.findall(r"^- Hold ([1-8]) \| (.+)$", state, re.M)
            for task in items.split() if int(n) in lanes.values() and TASK.fullmatch(task)]
    scope = "maintenance"
    if cfg.get("mode") == "goal":
        goal = files.obj(root, ".coord", "goals", "current.json")
        scope = "goal-" + (_text(goal.get("id")) or "draft")
    targets = held + ["goal"] + [f"{lanes[row[4]]}:{row[5]}" for row in pending]
    dependencies = []
    for target in dict.fromkeys(targets):
        # mandrel-coord/scripts/core.py digest([scope, target])
        key = json.dumps([scope, target], ensure_ascii=False, separators=(",", ":"))
        filename = hashlib.sha256(key.encode()).hexdigest() + ".json"
        for name, spec in files.obj(root, ".coord", "blockers", filename).items():
            if isinstance(spec, dict) and not spec.get("resolution"):
                dependencies.append(dict(target=target, name=name, **{
                    k: _text(spec.get(k)) for k in ("cause", "verify", "owner")
                }))
    return dict(auto=None if on and options is None else on, policy=policy, active_id=active,
                usage=usage, held=held, dependencies=dependencies)


def _rows(value: object) -> list[dict]:
    return [e for e in value if isinstance(e, dict)] if isinstance(value, list) else []


def _cycles(files: _Records, root: Path, lanes: dict[str, int]) -> list[dict]:
    """Project just the v1 cycle fields the dashboard needs."""
    cycles = []
    allowed = {str(n) for n in lanes.values()} | {"-"}
    for name in sorted(files.names(root, ".coord", "auto-runs") or ()):
        key = name.removesuffix(".json")
        if not name.endswith(".json") or not CYCLE_ID.fullmatch(key):
            continue
        data = files.obj(root, ".coord", "auto-runs", name, required=True)
        start, end = instant(data.get("started_at")), instant(data.get("ended_at"))
        phase, reason = data.get("phase"), data.get("end_reason")
        if (data.get("version") != 1 or data.get("auto_run_id") != key or not start
                or (data.get("ended_at") is not None and not end)
                or (end and (end < start or phase != "ended"
                             or reason not in ("manual", "usage-cap", "interrupted")))
                or (not end and phase not in ("active", "paused", "released"))):
            files.warnings.append("Skipped an inconsistent Auto cycle record.")
            continue
        options = data.get("policy")
        policy = {k: v for k, v in options.items() if k in POLICY and isinstance(v, str)} \
            if isinstance(options, dict) else {}
        ids = data.get("run_ids")
        linked = {_text(rid) for rid in ids if RUN.fullmatch(_text(rid))} \
            if isinstance(ids, list) else set()
        pending = []
        for row in _rows(data.get("pending")):
            rid, seq = _text(row.get("run_id")), row.get("seq")
            if RUN.fullmatch(rid) and type(seq) is int and TASK.fullmatch(_text(row.get("task"))):
                pending.append(dict(run_id=rid, seq=seq, task=row["task"], kind=_text(row.get("kind"))))
                linked.add(rid)
        events = []
        for row in _rows(data.get("events")):
            at, kind = instant(row.get("at")), _text(row.get("kind"))
            if not at or not kind:
                files.warnings.append("Skipped an incomplete lifecycle event.")
                continue
            body = {k: row[k] for k in ("at", "kind", "driver", "client", "reason", "run_id", "name", "batch",
                                         "used", "cap", "task", "seq")
                    if isinstance(row.get(k), (str, int))}
            if isinstance(row.get("policy"), dict):
                body["policy"] = {k: v for k, v in row["policy"].items()
                                  if k in POLICY and isinstance(v, str)}
            if "usage" in row:
                body["usage"] = [r for u in _rows(row["usage"]) if (r := _usage(u))]
            lane = str(row.get("lane")) if isinstance(row.get("lane"), (str, int)) else "-"
            if lane not in allowed:
                continue
            event_reason = _text(row.get("reason")) or (_text(reason) if kind == "off" else "")
            events.append(dict(at=at, event=kind, actor=_text(row.get("client")) or "auto", lane=lane,
                               task=_text(row.get("task")) or "-", auto_run_id=key,
                               reason=event_reason, body=json.dumps(body, ensure_ascii=False, indent=2,
                                                                   default=datetime.isoformat)))
        cycles.append(dict(auto_run_id=key, started_at=start, ended_at=end, phase=phase,
                           end_reason=_text(reason), partial=data.get("partial") is True,
                           policy=policy, usage=[r for u in _rows(data.get("usage")) if (r := _usage(u))],
                           usage_at_start=_boundary(data, "on", start, policy),
                           usage_at_stop=_boundary(data, "off", end, policy),
                           pending=pending, run_ids=linked, events=events,
                           journal_start=data.get("journal_start"), journal_end=data.get("journal_end")))
    return sorted(cycles, key=lambda c: c["started_at"], reverse=True)


def _timeline(window: ReportRange, cycles: list[dict], raw: str, events: list[dict],
              lanes: dict[str, int], files: _Records) -> list[dict]:
    # Older journals only have whole seconds. Coord's exact UTF-8 byte slice wins
    # when adjacent Auto cycles share a second, even with multibyte prompts.
    selected = window.cycle
    journal = [e for e in events if window.contains(e["at"])]
    if selected:
        data = raw.encode("utf-8")
        start, end = selected["journal_start"], selected["journal_end"]
        if not window.until:
            end = len(data)
        try:
            if type(start) is not int or type(end) is not int or not 0 <= start <= end <= len(data):
                raise ValueError
            journal = _journal(data[start:end].decode("utf-8"), lanes, files)
        except ValueError:
            files.warnings.append("Journal offsets unavailable. Used timestamps instead.")
    # All lifecycle transitions of an explicitly selected cycle belong to it,
    # including its off at exactly ended_at. Calendar filters stay half-open.
    lifecycle = [e for c in ([selected] if selected else cycles) for e in c["events"]
                 if selected or window.contains(e["at"])]
    return sorted(journal + lifecycle, key=lambda e: e["at"])


def _questions(files: _Records, runs: Path, run: dict, planned: dict) -> list[dict]:
    rid, task = run["run_id"], run["task_id"]
    names = files.names(runs, rid, "control")
    if names is None:
        files.warnings.append(f"{task} has no readable Hub question directory.")
        return []
    pairs: dict[int, dict] = {}
    for name in sorted(names):
        match = CONTROL.fullmatch(name)
        if match:
            seq, part = int(match[1]), match[2]
            pair = pairs.setdefault(seq, {})
            if part in pair:
                files.warnings.append(f"{task} Q{seq} has duplicate {part} files.")
                pair[part] = {}
            else:
                pair[part] = files.obj(runs, rid, "control", name, required=True)

    questions = []
    for seq, pair in sorted(pairs.items()):
        q, a = pair.get("question", {}), pair.get("answer", {})
        entry = planned.get((rid, seq), {})
        audit = entry.get("body", "")
        recorded = audit.partition("answer (as sent):\n")[2].partition("\nbasis (")[0].strip()
        basis = audit.partition("\nbasis (")[2].partition("):\n")[2]
        message = _text(q.get("message")) or _text(q.get("banner"))
        answer = _text(a.get("answer"))
        source = _text(a.get("responder"))
        at, answered = instant(q.get("ts")), instant(a.get("ts"))
        issues = []
        if not message or type(q.get("seq")) is not int or q.get("seq") != seq or not at:
            issues.append("Question record is incomplete.")
        if "answer" in pair and (type(a.get("seq")) is not int or a.get("seq") != seq
                                 or not answer.strip() or not answered or (at and answered < at)):
            issues.append("Answer receipt is incomplete or inconsistent.")
        if issues:
            who = "incomplete"
        elif not answer:
            who = "incomplete" if run.get("ended_ts") else "pending"
        elif source == "mandrel-coord" or (recorded and recorded == answer.strip()):
            who = "planning"
        elif source == "dashboard":
            who = "owner"
        else:
            who = "unknown"
        if recorded and recorded != answer.strip():
            issues.append("Journal answer differs from the Hub receipt.")
        questions.append(dict(run=rid, task=task, seq=seq, kind=_text(q.get("kind")) or "unknown",
                              at=at, answered_at=answered, who=who, mode=_text(a.get("mode")),
                              question=message, answer=answer, basis=basis, source=source,
                              journal_answer=recorded if recorded != answer.strip() else "",
                              issues=issues))
    return questions


def _section(body: str, name: str) -> str:
    return body.partition("\n## " + name + "\n")[2].partition("\n## ")[0].strip()


def _task(files: _Records, runs: Path, run: dict, lane: int, latest: bool,
          questions: list[dict]) -> dict:
    task, rid = run["task_id"], run["run_id"]
    root = Path(run["repo_path"])
    active = files.read(root, ".ai-tasks", task + ".md")
    archive = files.read(root, ".ai-tasks", "archive", task + ".md")
    if active is None and archive is None:
        files.warnings.append(f"{task} has no readable task file.")
    if active is not None and archive is not None:
        files.warnings.append(f"{task} has both active and archived files.")
    body = (active if active is not None else archive) or ""
    head = body.split("---", 2)[1] if body.startswith("---") else ""
    fields = dict(re.findall(r"^([\w-]+): (.+)$", head, re.M))
    status = fields.get("status", "unknown")
    estimate, limit = fields.get("session-est", ""), fields.get("session-limit", "")
    used = estimate.partition("/")[0]
    if (re.fullmatch(r"[0-9]{1,9}", used) and re.fullmatch(r"[0-9]{1,9}", limit)
            and int(used) > int(limit)):
        files.warnings.append(f"{task} used {used} dev sessions against a limit of {limit}.")
    split_body = _section(body, "Split")
    split = re.search(r"^- Target: (\S+)", split_body, re.M)
    title = re.search(r"^# (.+)$", body, re.M)
    sessions = files.obj(runs, rid, "sessions.json").get("sessions")
    roles = Counter(s["role"] for s in _rows(sessions) if _text(s.get("role")))
    if not roles:
        # Hub's own stdout capture belongs to exactly this run, even while live.
        capture = files.read(runs, rid, "spawn.out") or ""
        roles.update(s.role for s in parse_sessions(capture.splitlines()).sessions)
    if not roles:
        files.warnings.append(f"{task} has no session counts for {rid}.")
    session_log = body.partition("\n## Session log")[2]
    changes = len(re.findall(r"^- Verdict: changes-requested\b", session_log, re.M))
    bad = (run.get("error") or run.get("state") in ("stopped", "error", "failed")
           or run.get("exit_code") not in (0, None))
    if bad:
        result = "failed"
    elif run["end"]:
        confirmed = (latest and run.get("exit_code") == 0 and status == "completed"
                     and active is None and archive is not None)
        result = ("split" if split else "completed") if confirmed else "ended"
    else:
        result = "waiting" if any(q["who"] == "pending" for q in questions) else "open"
    return dict(id=task, run=rid, lane=lane, start=run["start"], end=run["end"],
                result=result, title=title[1] if title else task, status=status,
                estimate=estimate, limit=limit,
                split=split[1] if split else "", transfer=split_body, goal=_section(body, "Goal"),
                dev=roles["dev"], review=roles["review"], changes=changes,
                latest=session_log.rsplit("\n### ", 1)[-1].strip(), questions=len(questions))


def collect(repo: ManagedRepo, repos: list[ManagedRepo], runs: Path, period: ReportRange,
            *, now: datetime | None = None) -> dict:
    """Join only Auto-linked runs whose identity and registered lane agree."""
    files = _Records()
    root = repo.path
    generated = now or datetime.now(timezone.utc)
    names = files.names(root, ".coord")
    if names is None:
        return dict(project=repo.name, available=False, warnings=files.warnings)
    cfg = files.obj(root, ".coord", "project.json", required=True)
    registered = {r.path for r in repos}
    lanes = {str(root): 1}
    pool = cfg.get("lanes")
    for n in pool if isinstance(pool, list) else []:
        if type(n) is int and 2 <= n <= 8:
            sibling = root.with_name(f"{root.name}-lane{n}")
            if sibling in registered:
                lanes[str(sibling)] = n
            else:
                files.warnings.append(f"Lane {n} is not registered and was excluded.")

    raw = files.read(root, ".coord", "auto-log.md") or ""
    events = _journal(raw, lanes, files)
    if raw.strip() and not events:
        files.warnings.append("No readable Auto journal entries.")
    pending_raw = _text(files.obj(root, ".coord", "auto-pending.json").get("events"))
    pending = [row for line in pending_raw.splitlines() for row in [line.split("\t")]
               if len(row) == 6 and row[0] == "question" and row[4] in lanes
               and TASK.fullmatch(row[5]) and re.fullmatch(r"[0-9]{1,10}", row[2])]
    snapshot = _snapshot(files, root, names, cfg, lanes, pending)
    cycles = _cycles(files, root, lanes)
    active_id = snapshot.pop("active_id")
    active_phase = next((c["phase"] for c in cycles if c["auto_run_id"] == active_id
                         and not c["ended_at"]), None)
    window = period.resolve(cycles, active_id)
    timeline = _timeline(window, cycles, raw, events, lanes, files)
    if window.mode == "available" and cycles:
        files.warnings.append("The live switch does not identify a reliable cycle.")
    planned = {}
    linked = {rid for cycle in cycles for rid in cycle["run_ids"]}
    for event in events:
        linked.update(m[0].rstrip(".") for m in RUN.finditer(event["body"]))
        match = QUESTION.search(event["body"])
        if event["event"] == "answer" and match:
            planned[match[1], int(match[2])] = event
            linked.add(match[1])
    if window.cycle:
        # Membership is not simply time overlap. Include a carry-in if the
        # selected cycle actually mentions it, even when it started earlier.
        linked = window.cycle["run_ids"] | {
            m[0].rstrip(".") for e in timeline for m in RUN.finditer(e["body"])}
    else:
        for name in sorted(names):
            if re.fullmatch(r"auto-dispatch-[1-8]\.json", name):
                linked.add(_text(files.obj(root, ".coord", name).get("run_id")))
    if window.mode != "closed":
        linked.update(m[0].rstrip(".") for m in RUN.finditer(pending_raw))
    records = []
    excluded = set()
    for rid in sorted(linked):
        if not RUN.fullmatch(rid) or len(rid) > 255:
            continue
        run = files.obj(runs, rid, "run.json", required=True)
        if (run.get("run_id") != rid or _text(run.get("repo_path")) not in lanes
                or not TASK.fullmatch(_text(run.get("task_id")))):
            if run:
                excluded.add(rid)
                files.warnings.append("An Auto link did not match a registered project run.")
            continue
        run["start"], run["end"] = instant(run.get("started_ts")), instant(run.get("ended_ts"))
        if (not run["start"] or (run.get("ended_ts") and not run["end"])
                or (run["end"] and run["end"] < run["start"])):
            files.warnings.append(f"{rid} has invalid run timestamps.")
            continue
        records.append(run)
    records.sort(key=lambda r: r["start"])
    if excluded:
        timeline = [e for e in timeline if not any(
            m[0].rstrip(".") in excluded for m in RUN.finditer(e["body"]))]
    latest = {(r["repo_path"], r["task_id"]): r["run_id"] for r in records}
    tasks, questions = [], []
    for run in records:
        if not window.overlaps(run) and not window.cycle:
            continue
        path, task, rid = run["repo_path"], run["task_id"], run["run_id"]
        qs = _questions(files, runs, run, planned)
        questions.extend(qs)
        tasks.append(_task(files, runs, run, lanes[path], latest[path, task] == rid, qs))
    seen = {(q["run"], q["seq"]) for q in questions}
    for key, entry in planned.items():
        if (key not in seen and key[0] in linked and key[0] not in excluded
                and window.contains(entry["at"])):
            files.warnings.append(f"{entry['task']} Q{key[1]} has journal evidence only. See timeline.")
    for row in pending:
        if (row[1], int(row[2])) not in seen and row[1] not in excluded and not window.until:
            files.warnings.append(f"{row[5]} Q{row[2]} is in the pending batch without a Hub question.")
    menu = [{k: c[k] for k in ("auto_run_id", "started_at", "ended_at", "phase",
                                "end_reason", "partial")} for c in cycles]
    selected = window.cycle or {}
    current = dict(policy=snapshot.pop("policy"), usage=snapshot.pop("usage"))
    return dict(project=repo.name, generated=generated, available=True, **snapshot,
                active_phase=active_phase, **_readings(selected, cycles, timeline),
                auto_runs=menu, auto_run_id=selected.get("auto_run_id"),
                phase=selected.get("phase"), end_reason=selected.get("end_reason"),
                partial=selected.get("partial", False), snapshot=current,
                policy=selected.get("policy", current["policy"]),
                usage=selected.get("usage", current["usage"]),
                pending_at_stop=[p for p in selected.get("pending", []) if p["run_id"] not in excluded]
                if window.mode == "closed" else [],
                warnings=list(dict.fromkeys(files.warnings)),
                **project_window(window, generated, tasks, questions, timeline))
