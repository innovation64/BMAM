"""Nightly consolidation: turn the day's interaction evidence into a bounded persona update.

One LLM call reads the pending evidence and proposes trait deltas, user value items and shared
references, each citing evidence indices. ``PlasticPersona.apply`` then enforces the update
discipline (support threshold, per-step cap, global budget, hard limits). The Taboo Index is
never shown to or writable by this step.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List

from src.soul.plastic_persona import TRAITS, PlasticPersona

PROMPT = """你在为一个陪伴型 AI 做"睡眠巩固"：阅读她和用户这段时间的对话证据，找出**反复出现**的相处模式。
只根据证据判断，不要臆测。每条结论必须引用证据编号（至少 2 条不同证据才算反复出现）。

可调的性格维度（delta 取 -0.08 到 0.08，正负含义见说明；没有明显证据就不要提）：
{traits}

输出 JSON，且只输出 JSON：
{{"traits": {{"维度名": {{"delta": 0.05, "evidence": [编号...], "why": "一句话理由"}}}},
 "user_values": [{{"item": "他在意/反感/习惯/目标的具体内容", "category": "like|dislike|habit|goal|taboo|value", "evidence": [编号...]}}],
 "shared_refs": [{{"text": "你们之间反复出现的称呼或梗", "kind": "nickname|joke|reference", "evidence": [编号...]}}]}}

判断方向的依据举例：他多次对她的吐槽笑或接梗 → playfulness/teasing 上调；他多次说"简单点""说重点" → verbosity 下调；
他多次纠正她、而她立刻改口认同 → 这不是"更顺从"的理由（不要上调 deference）。

标为"她自己的经历"的证据，是她独自在别处（比如一个虚拟世界、她管理的社区）里的所想所做，和用户无关。
它们只能作为性格维度的证据（她在困境、压力、陌生人面前反复表现出来的倾向，比如更主动、更直接、更会调侃）；
不能用来推断他的价值观（user_values），也不能当作你们之间的称呼或梗（shared_refs）。

证据：
{evidence}"""


EXPERIENCE_LIMIT = 150     # her own experiences can number hundreds a day; they must not crowd out his turns


def is_experience(e: Dict[str, Any]) -> bool:
    return e.get("kind") == "experience"


def _pick(ev: List[Dict[str, Any]], limit: int = 400) -> List[Dict[str, Any]]:
    """Turns/feedback: the latest `limit`. Experiences: at most EXPERIENCE_LIMIT, spread evenly over the period."""
    turns = [e for e in ev if not is_experience(e)][-limit:]
    exp = [e for e in ev if is_experience(e)]
    if len(exp) > EXPERIENCE_LIMIT:
        step = len(exp) / EXPERIENCE_LIMIT
        exp = [exp[int(i * step)] for i in range(EXPERIENCE_LIMIT)]
    return sorted(turns + exp, key=lambda e: e["_idx"])


def _format_evidence(ev: List[Dict[str, Any]], limit: int = 400) -> str:
    out = []
    for e in _pick(ev, limit):
        if is_experience(e):
            out.append(f"[{e['_idx']}] 她自己的经历（{e.get('source') or '别处'}）：{str(e.get('text', ''))[:300]}")
        elif e.get("user") or e.get("assistant"):
            out.append(f"[{e['_idx']}] 他：{str(e.get('user',''))[:300]}\n     她：{str(e.get('assistant',''))[:300]}")
        elif e.get("feedback"):
            out.append(f"[{e['_idx']}] 反馈：{str(e['feedback'])[:300]}")
    return "\n".join(out)


def parse_proposal(text: str) -> Dict[str, Any]:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return {}
    try:
        d = json.loads(m.group(0))
    except json.JSONDecodeError:
        return {}
    return d if isinstance(d, dict) else {}


async def consolidate(persona: PlasticPersona, llm_client=None, model: str | None = None) -> Dict[str, Any]:
    ev = persona.pending_evidence()
    if not ev:
        return {"skipped": "no pending evidence"}
    if llm_client is None:
        from src.services.shared_openai_client import shared_client_manager
        llm_client = await shared_client_manager.get_chat_client()
    prompt = PROMPT.format(traits="\n".join(f"- {k}: {v}" for k, v in TRAITS.items()),
                           evidence=_format_evidence(ev))
    resp = await llm_client.chat.completions.create(
        model=model or os.getenv("DEFAULT_MODEL", "gpt-4o-mini"),
        messages=[{"role": "user", "content": prompt}], temperature=0, max_tokens=1500,
        # The shared client's 30 s default is sized for interactive calls; this one reads up to
        # 400 turns at night and timed out (500) on 2026-10-01 and 10-02.
        timeout=float(os.getenv("BMAM_SOUL_CONSOLIDATE_TIMEOUT_S", "600")),
    )
    proposal = parse_proposal(resp.choices[0].message.content)
    valid = {e["_idx"] for e in ev}
    for section in ("traits",):
        for p in (proposal.get(section) or {}).values():
            p["evidence"] = [i for i in (p.get("evidence") or []) if i in valid]
    about_him = {e["_idx"] for e in ev if not is_experience(e)}       # her own experiences say nothing about him
    for section in ("user_values", "shared_refs"):
        for p in proposal.get(section) or []:
            p["evidence"] = [i for i in (p.get("evidence") or []) if i in about_him]
    sources = {e["_idx"]: (e.get("source") or "experience") if is_experience(e) else (e.get("channel") or "turn")
               for e in ev}
    return persona.apply(proposal, evidence_count=len(ev), sources=sources)
