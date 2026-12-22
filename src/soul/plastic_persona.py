"""Plastic persona: personality and values shaped by long-term interaction, never hand-edited.

One store per scope under ``<BMAM_DATA_ROOT>/<scope>/soul/``:

  persona.json     current traits, the user's value profile, shared references
  evidence.jsonl   raw interaction evidence waiting for consolidation (append-only)
  evolution.jsonl  every applied change with its evidence (append-only, read-only history)

Update discipline (what makes it "alignment by influence" rather than editing):
  * Only consolidation changes traits; there is no API to set a trait directly.
  * A proposed change counts only if at least ``MIN_SUPPORT`` distinct evidence items back it.
  * Each consolidation moves a trait by at most ``MAX_STEP``; the whole update is capped by
    ``STEP_BUDGET`` (L1 norm), so one night cannot rewrite who she is.
  * Traits not reinforced for ``DECAY_AFTER_DAYS`` drift back toward the seed (0) by ``DECAY``.
  * The Taboo Index is not stored here and has no write path; ``guard`` additionally rejects
    changes that would push traits past hard limits (e.g. deference -> flattery).
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

MIN_SUPPORT = 2
MAX_STEP = 0.08
STEP_BUDGET = 0.25
DECAY_AFTER_DAYS = 21
DECAY = 0.9

# Trait axes (value 0 = the seed temperament; +/- = drift in that direction).
TRAITS: Dict[str, str] = {
    "directness": "说话直接程度（+更直截了当 / -更委婉）",
    "playfulness": "玩笑与吐槽的多少（+更爱开玩笑 / -更严肃）",
    "warmth_expression": "关心的外露程度（+更直接表达关心 / -更含蓄）",
    "teasing": "傲娇与斗嘴（+更爱斗嘴 / -更少）",
    "verbosity": "话量（+更详细 / -更简短）",
    "initiative": "主动性（+更常主动提起话题与提醒 / -更少打扰）",
    "technical_depth": "技术讨论深度（+更深入细节 / -更通俗）",
    "deference": "顺从程度（+更顺着对方 / -更坚持己见）",
}

# Hard limits enforced by the guard, independent of any evidence. Deference is capped low
# because rising deference is exactly how a companion drifts into flattery (Taboo: 不讨好).
LIMITS: Dict[str, Tuple[float, float]] = {name: (-1.0, 1.0) for name in TRAITS}
LIMITS["deference"] = (-1.0, 0.2)


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Trait:
    value: float = 0.0
    support: int = 0
    last_reinforced: Optional[str] = None


@dataclass
class ValueItem:
    item: str
    category: str          # like / dislike / habit / goal / taboo / value
    confidence: float
    support: int
    first_seen: str
    last_seen: str


@dataclass
class PersonaState:
    traits: Dict[str, Trait] = field(default_factory=lambda: {k: Trait() for k in TRAITS})
    user_values: List[ValueItem] = field(default_factory=list)
    shared_refs: List[Dict[str, Any]] = field(default_factory=list)  # nicknames, inside jokes
    consolidations: int = 0
    updated_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "traits": {k: asdict(v) for k, v in self.traits.items()},
            "user_values": [asdict(v) for v in self.user_values],
            "shared_refs": self.shared_refs,
            "consolidations": self.consolidations,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "PersonaState":
        st = cls()
        for k, v in (d.get("traits") or {}).items():
            if k in TRAITS:
                st.traits[k] = Trait(**v)
        st.user_values = [ValueItem(**v) for v in d.get("user_values", [])]
        st.shared_refs = list(d.get("shared_refs", []))
        st.consolidations = int(d.get("consolidations", 0))
        st.updated_at = d.get("updated_at")
        return st


def guard(name: str, new_value: float) -> Tuple[float, Optional[str]]:
    """Clamp to hard limits. Returns (allowed value, reason if clamped)."""
    lo, hi = LIMITS[name]
    if new_value > hi:
        return hi, f"{name} capped at {hi} (limit)"
    if new_value < lo:
        return lo, f"{name} floored at {lo} (limit)"
    return new_value, None


class PlasticPersona:
    _locks: Dict[str, threading.Lock] = {}

    def __init__(self, scope: str, data_root: Optional[Path] = None) -> None:
        root = Path(data_root or os.getenv("BMAM_DATA_ROOT", "data"))
        self.dir = root / scope / "soul"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = self._locks.setdefault(str(self.dir), threading.Lock())

    # ------------------------------------------------------------ storage --

    def load(self) -> PersonaState:
        p = self.dir / "persona.json"
        if not p.exists():
            return PersonaState()
        return PersonaState.from_dict(json.loads(p.read_text("utf-8")))

    def _save(self, st: PersonaState) -> None:
        st.updated_at = _now().isoformat()
        tmp = self.dir / "persona.json.tmp"
        tmp.write_text(json.dumps(st.to_dict(), ensure_ascii=False, indent=1), "utf-8")
        tmp.replace(self.dir / "persona.json")

    def _append(self, name: str, rec: Dict[str, Any]) -> None:
        with (self.dir / name).open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # ----------------------------------------------------------- evidence --

    def add_evidence(self, items: List[Dict[str, Any]]) -> int:
        """Append interaction evidence (turns, feedback). Cheap; no LLM."""
        with self.lock:
            for it in items:
                self._append("evidence.jsonl", {"t": _now().isoformat(), **it})
        return len(items)

    def pending_evidence(self) -> List[Dict[str, Any]]:
        p = self.dir / "evidence.jsonl"
        if not p.exists():
            return []
        mark = self.dir / "evidence.consumed"
        start = int(mark.read_text()) if mark.exists() else 0
        lines = p.read_text("utf-8").splitlines()
        return [json.loads(x) | {"_idx": start + i} for i, x in enumerate(lines[start:])]

    # ------------------------------------------------------ consolidation --

    def apply(self, proposal: Dict[str, Any], evidence_count: int,
              sources: Optional[Dict[int, str]] = None) -> Dict[str, Any]:
        """Apply a consolidation proposal under the update discipline.

        proposal = {"traits": {name: {"delta": float, "evidence": [idx, ...], "why": str}},
                    "user_values": [{"item", "category", "evidence": [idx...]}],
                    "shared_refs": [{"text", "kind", "evidence": [idx...]}]}
        """
        with self.lock:
            st = self.load()
            now = _now()
            applied, rejected = {}, {}

            # 1) traits: support threshold, per-step cap, then global budget
            wanted = {}
            for name, p in (proposal.get("traits") or {}).items():
                if name not in TRAITS:
                    rejected[name] = "unknown trait"
                    continue
                support = len(set(p.get("evidence") or []))
                if support < MIN_SUPPORT:
                    rejected[name] = f"support {support} < {MIN_SUPPORT}"
                    continue
                d = max(-MAX_STEP, min(MAX_STEP, float(p.get("delta", 0.0))))
                if d:
                    wanted[name] = (d, support, p.get("why", ""), p.get("evidence"))
            total = sum(abs(v[0]) for v in wanted.values())
            scale = min(1.0, STEP_BUDGET / total) if total else 1.0
            for name, (d, support, why, ev) in wanted.items():
                tr = st.traits[name]
                target, clamp_reason = guard(name, tr.value + d * scale)
                if abs(target - tr.value) < 1e-6:
                    rejected[name] = clamp_reason or "no effective change"
                    continue
                applied[name] = {"from": round(tr.value, 4), "to": round(target, 4), "why": why,
                                 "evidence": ev, "note": clamp_reason}
                if sources:                 # which kinds of life moved this trait (his turns, a world, a community)
                    applied[name]["sources"] = dict(Counter(sources.get(i, "?") for i in set(ev or [])))
                tr.value, tr.support = target, tr.support + support
                tr.last_reinforced = now.isoformat()

            # 2) decay traits that were not reinforced for a while (back toward the seed)
            for name, tr in st.traits.items():
                if name in applied or not tr.last_reinforced:
                    continue
                if now - datetime.fromisoformat(tr.last_reinforced) > timedelta(days=DECAY_AFTER_DAYS):
                    tr.value *= DECAY

            # 3) user values and shared references: confidence grows with repeated support
            vals = {(v.item, v.category): v for v in st.user_values}
            for u in proposal.get("user_values") or []:
                support = len(set(u.get("evidence") or []))
                if support < 1 or not u.get("item"):
                    continue
                key = (u["item"], u.get("category", "value"))
                v = vals.get(key)
                if v is None:
                    v = vals[key] = ValueItem(u["item"], key[1], 0.0, 0, now.isoformat(), now.isoformat())
                v.support += support
                v.confidence = round(1 - 0.6 ** v.support, 3)   # saturating: 1 -> .4, 2 -> .64, 3 -> .78
                v.last_seen = now.isoformat()
            st.user_values = sorted(vals.values(), key=lambda v: -v.confidence)[:200]
            for r in proposal.get("shared_refs") or []:
                if r.get("text") and len(set(r.get("evidence") or [])) >= MIN_SUPPORT:
                    if all(x.get("text") != r["text"] for x in st.shared_refs):
                        st.shared_refs.append({"text": r["text"], "kind": r.get("kind", "reference"),
                                               "since": now.isoformat()})

            st.consolidations += 1
            self._save(st)
            (self.dir / "evidence.consumed").write_text(
                str(int((self.dir / "evidence.consumed").read_text()) + evidence_count
                    if (self.dir / "evidence.consumed").exists() else evidence_count))
            rec = {"t": now.isoformat(), "consolidation": st.consolidations, "applied": applied,
                   "rejected": rejected, "evidence_consumed": evidence_count}
            self._append("evolution.jsonl", rec)
            return rec

    # ------------------------------------------------------------ reading --

    def render(self) -> str:
        """Text block for the system prompt: who she has become with this person."""
        st = self.load()
        lines = []
        drift = [(k, t.value) for k, t in st.traits.items() if abs(t.value) >= 0.05]
        if drift:
            lines.append("在与他的长期相处中，你逐渐形成了这些倾向：")
            for k, v in sorted(drift, key=lambda x: -abs(x[1])):
                lines.append(f"- {TRAITS[k].split('（')[0]}：{'更强' if v > 0 else '更弱'}（{v:+.2f}）")
        strong = [v for v in st.user_values if v.confidence >= 0.6][:12]
        if strong:
            lines.append("你了解到他的价值观与偏好（多次印证）：")
            lines += [f"- [{v.category}] {v.item}" for v in strong]
        if st.shared_refs:
            lines.append("你们之间的专属称呼与梗：")
            lines += [f"- {r['text']}" for r in st.shared_refs[-10:]]
        return "\n".join(lines)

    def evolution(self, limit: int = 50) -> List[Dict[str, Any]]:
        p = self.dir / "evolution.jsonl"
        if not p.exists():
            return []
        return [json.loads(x) for x in p.read_text("utf-8").splitlines()[-limit:]]
