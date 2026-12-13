"""Separate timestamped Auto activity from the state observed on a report read."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone

CYCLE_ID = re.compile(r"[0-9a-f]{32}")


def instant(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        # Python 3.10 needs the explicit offset. Like Coord, naive dates are local.
        iso = value[:-1] + "+00:00" if value.endswith("Z") else value
        return datetime.fromisoformat(iso).astimezone(timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None


def _bound(value: str | None) -> datetime | None:
    if value is None:
        return None
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9]{2}:[0-9]{2}"
                    r"(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|[+-][0-9]{2}:[0-9]{2})?)?", value):
        result = instant(value)
        if result:
            return result
    raise ValueError("Use an ISO date or timestamp for each bound.")


@dataclass(frozen=True)
class ReportRange:
    mode: str
    since: datetime | None = None
    until: datetime | None = None
    cycle: dict | None = None

    @classmethod
    def parse(cls, window: str | None, since: str | None, until: str | None) -> ReportRange:
        start, end = _bound(since), _bound(until)
        if start and end and start >= end:
            raise ValueError("Start must precede the exclusive end.")
        if start or end:
            if window not in (None, "range"):
                raise ValueError("Date filters require a custom range.")
            return cls("range", start, end)
        if window not in (None, "latest", "history", "since-review") and not CYCLE_ID.fullmatch(window):
            raise ValueError("Choose an Auto run, latest, history, since-review or a date range.")
        return cls(window or "latest")

    def resolve(self, cycles: list[dict], active: str | None) -> ReportRange:
        # A takeover can reset AUTO.since and epoch. They never define a cycle.
        if self.mode in ("range", "history", "since-review"):
            return self
        if self.mode == "latest" and active is None:
            cycle = max((c for c in cycles if c["ended_at"]),
                        key=lambda c: c["ended_at"], default=None)
        else:
            key = active if self.mode == "latest" else self.mode
            cycle = next((c for c in cycles if c["auto_run_id"] == key), None)
            if self.mode == "latest" and cycle and cycle["ended_at"]:
                cycle = None
        if not cycle:
            if self.mode != "latest":
                raise LookupError("Unknown Auto run.")
            return ReportRange("available")
        return ReportRange("closed" if cycle["ended_at"] else "current",
                           cycle["started_at"], cycle["ended_at"], cycle)

    def contains(self, at: datetime | None) -> bool:
        return bool(at and (not self.since or self.since <= at)
                    and (not self.until or at < self.until))

    def overlaps(self, run: dict) -> bool:
        # An observed end exactly at the lower bound is itself a period event.
        return not ((self.until and run["start"] >= self.until)
                    or (self.since and run["end"] and run["end"] < self.since))


def _outstanding(q: dict, task: dict, cutoff: datetime) -> bool:
    """Is there evidence a question was still outstanding just before cutoff?"""
    return bool(q["at"] and q["at"] < cutoff and (not task["end"] or task["end"] >= cutoff)
                and (not q["answered_at"] or q["answered_at"] >= cutoff)
                and not (q["answer"] and not q["answered_at"]))


def project_window(window: ReportRange, generated: datetime, tasks: list[dict],
                   questions: list[dict], timeline: list[dict]) -> dict:
    """Keep whole-run context, counting starts, ends, asks and replies separately."""
    stop = None
    pending = set()
    if window.cycle and window.until:
        stop = dict(at=window.until, reason=window.cycle["end_reason"])
        pending = {(p["run_id"], p["seq"]) for p in window.cycle["pending"]}
    elif not window.cycle:
        # In legacy history we can still show a documented stop without
        # pretending to know when that Auto run began.
        for event in timeline:
            if (event["event"] == "usage-cap" and event["actor"] == "auto"
                    and event["lane"] == event["task"] == "-"):
                stop = dict(at=event["at"], reason="usage-cap")
            elif event["event"] == "off" and event.get("auto_run_id"):
                stop = dict(at=event["at"], reason=event["reason"])
    cutoff = min(window.until, generated) if window.until else generated
    by_run = {t["run"]: t for t in tasks}
    counts: Counter[str] = Counter()
    for t in tasks:
        t["started_here"] = window.contains(t["start"])
        t["ended_here"] = window.contains(t["end"])
        t["open_at_stop"] = bool(stop and t["start"] < stop["at"]
                                 and (not t["end"] or t["end"] >= stop["at"]))
        t["at_end"] = "ended" if t["end"] and t["end"] < cutoff else "open"
        if t["started_here"]:
            counts["runs"] += 1
            counts["dev"] += t["dev"]
            counts["review"] += t["review"]
        if t["ended_here"]:
            counts["ended"] += 1
            if t["result"] in ("completed", "split", "failed"):
                counts[t["result"]] += 1

    questions.sort(key=lambda q: q["at"] or generated)
    for q in questions:
        task = by_run[q["run"]]
        q["asked_here"] = window.contains(q["at"])
        q["answered_here"] = bool(q["answer"] and window.contains(q["answered_at"]))
        q["open_at_stop"] = ((q["run"], q["seq"]) in pending
                             or bool(stop and _outstanding(q, task, stop["at"])))
        q["wait_at_stop"] = (
            int((stop["at"] - q["at"]).total_seconds())
            if stop and q["open_at_stop"] and q["at"] and q["at"] <= stop["at"] else None
        )
        q["open_at_end"] = _outstanding(q, task, cutoff)
        if q["open_at_end"]:
            task["at_end"] = "waiting"
        until = q["answered_at"] or (cutoff if q["open_at_end"] else None)
        q["wait_seconds"] = (int((until - q["at"]).total_seconds())
                             if until and q["at"] and until >= q["at"] else None)
        if q["asked_here"]:
            counts["questions"] += 1
            counts["pending"] += int(q["open_at_end"])
        if q["answered_here"]:
            counts[q["who"]] += 1
        if (q["asked_here"] or q["answered_here"] or not q["at"]) and q["who"] in (
                "incomplete", "unknown"):
            counts["unverified"] += 1

    unique = {t["id"]: t for t in tasks if t["started_here"]}
    summary = {k: counts[k] for k in ("runs", "ended", "completed", "split", "failed", "dev",
                                      "review", "questions", "planning", "owner", "pending",
                                      "unverified")}
    summary.update(tasks=len(unique), changes=sum(t["changes"] for t in unique.values()),
                   outstanding=sum(q["open_at_end"] for q in questions),
                   open_runs=sum(t["at_end"] != "ended" for t in tasks))
    if window.mode == "since-review":
        questions = [q for q in questions if q["asked_here"] or q["answered_here"] or q["open_at_end"]]
        changed = {q["run"] for q in questions}
        tasks = [t for t in tasks if t["started_here"] or t["ended_here"] or t["run"] in changed
                 or t["at_end"] != "ended"]
    starts = [t["start"] for t in tasks] + [e["at"] for e in timeline]
    return dict(window=window.mode, since=window.since, until=window.until,
                first_record=min(starts, default=None), stop=stop, summary=summary,
                tasks=tasks, questions=questions, events=timeline)
