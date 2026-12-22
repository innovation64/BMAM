"""StoryArc v2 — a per-scope timeline of events and the arcs (threads) they belong to.

What v1 (src/memory/story_arc.py, kept unchanged for the published benchmarks) cannot do in real
use: it types events from an English keyword table, finds people from a fixed list of English
names, files every event under the day it was *said*, merges same-day events of a type, and keeps
one state file for the whole process. On real Chinese conversation it produced 6 mislabelled
events out of 117 memories.

v2, enabled with ``BMAM_STORY_ARC=v2``:

  write time (no LLM)   ``ingest`` resolves time expressions in the speaker's words (src/story/timex)
                        and files a provisional event under the time it happens — so a plan made
                        today is a future event — and queues the memory for consolidation.
  offline (one LLM call per batch, nightly)
                        ``consolidate`` turns queued memories into clean events (what / when / who /
                        status) and threads them into arcs with a running summary.
  read                  events in a time range (past or future), upcoming events, arcs.

Storage: ``<BMAM_DATA_ROOT>/<scope>/story/{events.json, arcs.json, inbox.jsonl}`` — one store per
scope, so one person's timeline never shows in another's.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.story import timex

STATUSES = ("planned", "happened", "cancelled", "unknown")


def enabled(scope: Optional[str] = None) -> bool:
    """v2 is on, and (when a scope is given) on for that scope. ``BMAM_STORY_ARC_SCOPES`` is a comma
    list; empty means every scope. A scope shared by several people must stay off until its
    timeline is kept per person, or one person's plans would surface for another."""
    if os.getenv("BMAM_STORY_ARC", "").strip().lower() != "v2":
        return False
    allowed = [x.strip() for x in os.getenv("BMAM_STORY_ARC_SCOPES", "").split(",") if x.strip()]
    return scope is None or not allowed or scope in allowed


@dataclass
class StoryEvent:
    id: str
    what: str
    start: str                       # ISO local time the event happens
    end: Optional[str] = None
    granularity: str = "day"         # minute | hour | day | week | month | year
    status: str = "unknown"
    who: List[str] = field(default_factory=list)
    where: str = ""
    arc_id: Optional[str] = None
    source_memory_ids: List[str] = field(default_factory=list)
    said_at: str = ""                # when it was mentioned
    quote: str = ""
    origin: str = "rule"             # rule (write time) | llm (consolidated)
    confidence: float = 0.6


@dataclass
class Arc:
    id: str
    title: str
    summary: str = ""
    status: str = "active"           # active | resolved | dormant
    event_ids: List[str] = field(default_factory=list)
    first: str = ""
    last: str = ""
    updated: str = ""


def _eid(what: str, start: str) -> str:
    key = re.sub(r"\s+", "", what)[:24] + "|" + start[:13]      # same thing, same hour -> same event
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def _user_text(content: str) -> str:
    """The speaker's own words from a stored turn ("user: …\\nassistant: …"): plans are his, not hers."""
    m = re.search(r"(?:^|\n)\s*user\s*[:：]\s*(.*?)(?=\n\s*assistant\s*[:：]|\Z)", content, re.S | re.I)
    return (m.group(1) if m else content).strip()


_STAGE_NOTE = re.compile(r"^\s*[（(][^）)]{0,30}[）)]\s*$")     # the user side is only a bracketed note
_QUESTION = re.compile(r"[?？]\s*$|什么|怎么|怎样|吗[?？。]?\s*$|几点|多少|哪(天|里|个)|是不是|\b(what|how|when|which|is it|do you)\b", re.I)
_PLAN_CUE = re.compile(r"要|得去|会去|去|开|交|截止|到期|约|见|出发|飞|考|答辩|汇报|提醒|安排|计划|面试|上课|组会|开会|"
                       r"\b(meeting|deadline|due|submit|flight|appointment|remind|call|exam|interview)\b", re.I)


def _is_plan(text: str) -> bool:
    return bool(_PLAN_CUE.search(text)) and not _QUESTION.search(text)


class StoryStore:
    _locks: Dict[str, threading.Lock] = {}

    def __init__(self, scope: str, data_root: Optional[str] = None) -> None:
        self.scope = scope
        self.dir = Path(data_root or os.getenv("BMAM_DATA_ROOT", "data")) / scope / "story"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = self._locks.setdefault(str(self.dir), threading.Lock())

    # ---- persistence ----
    def _load(self, name: str) -> Dict[str, Any]:
        p = self.dir / name
        return json.loads(p.read_text("utf-8")) if p.exists() else {}

    def _save(self, name: str, data: Dict[str, Any]) -> None:
        tmp = self.dir / (name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
        tmp.replace(self.dir / name)

    def events(self) -> Dict[str, StoryEvent]:
        return {k: StoryEvent(**v) for k, v in self._load("events.json").items()}

    def arcs(self) -> Dict[str, Arc]:
        return {k: Arc(**v) for k, v in self._load("arcs.json").items()}

    def put_events(self, events: Dict[str, StoryEvent]) -> None:
        self._save("events.json", {k: asdict(v) for k, v in events.items()})

    def put_arcs(self, arcs: Dict[str, Arc]) -> None:
        self._save("arcs.json", {k: asdict(v) for k, v in arcs.items()})

    # ---- write path (no LLM) ----
    def ingest(self, memory_id: str, content: str, said_at: datetime, speaker: str = "") -> List[StoryEvent]:
        """Queue the memory for consolidation and file provisional events for the time expressions
        in the speaker's own words. Vague spans (a week, a month, a year) are left to consolidation."""
        text = _user_text(content)
        if _STAGE_NOTE.match(text):
            # 2026-10-12: a turn the assistant opened ("user: （灵主动开口）") has no words of his; what she
            # said there is hers, and consolidation filed it as his ("他阅读了……").
            return []
        said = said_at.replace(tzinfo=None)
        with self.lock:
            with (self.dir / "inbox.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps({"memory_id": memory_id, "said_at": said.isoformat(timespec="seconds"),
                                    "speaker": speaker, "content": content[:2000]}, ensure_ascii=False) + "\n")
            # Provisional events are for what is needed before tonight's consolidation: a concrete plan
            # that lies ahead (so it can be recalled and announced). Questions ("明天什么天气？"), remarks
            # without a plan cue ("今天是周四") and everything already past are left to the LLM pass.
            refs = [r for r in timex.find(text, said)
                    if r.granularity in ("minute", "hour", "day") and r.start > said] if _is_plan(text) else []
            if not refs:
                return []
            events, made = self.events(), []
            for r in refs[:3]:
                a, b = max(0, r.pos - 30), min(len(text), r.pos + len(r.text) + 40)
                what = re.sub(r"\s+", " ", text[a:b]).strip()
                start = r.start.isoformat(timespec="minutes")
                eid = _eid(what, start)
                if eid in events:
                    if memory_id not in events[eid].source_memory_ids:
                        events[eid].source_memory_ids.append(memory_id)
                    continue
                ev = StoryEvent(
                    id=eid, what=what, start=start, end=r.end.isoformat(timespec="minutes") if r.end else None,
                    granularity=r.granularity, status="planned" if r.start > said else "happened",
                    who=[speaker] if speaker else [], source_memory_ids=[memory_id],
                    said_at=said.isoformat(timespec="seconds"), quote=text[:200], origin="rule", confidence=0.5)
                events[eid] = ev
                made.append(ev)
            self.put_events(events)
            return made

    def take_inbox(self, limit: int = 200) -> List[Dict[str, Any]]:
        p = self.dir / "inbox.jsonl"
        if not p.exists():
            return []
        lines = [json.loads(x) for x in p.read_text("utf-8").splitlines() if x.strip()]
        return lines[:limit]

    def drop_inbox(self, n: int) -> None:
        p = self.dir / "inbox.jsonl"
        with self.lock:
            rest = [x for x in p.read_text("utf-8").splitlines() if x.strip()][n:]
            p.write_text("".join(x + "\n" for x in rest), "utf-8")

    # ---- read ----
    def in_range(self, start: datetime, end: datetime) -> List[StoryEvent]:
        a, b = start.replace(tzinfo=None), end.replace(tzinfo=None)
        out = []
        for e in self.events().values():
            if e.status == "cancelled":
                continue
            s0 = datetime.fromisoformat(e.start)          # compare as times: stored strings differ in precision
            e0 = datetime.fromisoformat(e.end) if e.end else s0
            # [s0, e0) overlaps [a, b); a point event (no end) belongs to the range that contains it
            if s0 < b and (e0 > a if e.end else s0 >= a):
                out.append(e)
        return sorted(out, key=lambda e: e.start)

    def upcoming(self, now: datetime, hours: float = 48) -> List[StoryEvent]:
        """Planned events that start within the window and carry a concrete time or day."""
        t = now.replace(tzinfo=None)
        return [e for e in self.in_range(t, t + timedelta(hours=hours))
                if e.status == "planned" and (datetime.fromisoformat(e.start) >= t or e.granularity == "day")]

    def active_arcs(self, limit: int = 8) -> List[Arc]:
        arcs = [a for a in self.arcs().values() if a.status == "active"]
        return sorted(arcs, key=lambda a: a.last or a.updated, reverse=True)[:limit]
