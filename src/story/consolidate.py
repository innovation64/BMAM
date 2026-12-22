"""Offline StoryArc consolidation: queued memories -> clean events threaded into arcs.

One LLM call per batch (nightly, next to persona consolidation and the deferred write work). The
model is given what was said (with when it was said), the arcs already open and the provisional
events the write path filed, and returns structured events and arc updates. Everything it returns
is checked: times must parse, statuses must be known, and an event must point back at a memory
from the batch.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from typing import Any, Dict, List

from src.story.store import STATUSES, Arc, StoryEvent, StoryStore, _eid

BATCH = 40
PROMPT = """现在是 {now}（周{wd}）。下面是一个人和他的 AI 助手最近的对话片段，每段前面是编号和说话时间。
你的任务是整理出一条时间线：

1. events：对话里提到的具体的事（会议、截止、出行、完成的工作、决定、约定等）。
   - what：一句话说清是什么事，用第三人称“他”。
   - start：这件事发生的时间，格式 YYYY-MM-DD 或 YYYY-MM-DD HH:MM。注意“明天”“下周五”要根据那句话的说话时间换算；
     事情发生的时间不等于说话时间。只在对话里有依据时才写，不要猜。
   - status：planned（还没发生的计划）/ happened（已经发生）/ cancelled（取消了）/ unknown。
   - who：涉及的人（他本人写“他”）。where：地点，没有就空。
   - arc：这件事属于哪条线（见下面的已有线索；没有合适的就起一个新的短名字，比如“AAAI 投稿”“ARIA 项目”）。琐碎的单次事件可以为空。
   - src：依据的对话编号（数组）。quote：他原话里的关键片段。
   闲聊、提问、对助手的调试指令、天气查询不算事件。
   每段里“他：”是这个人说的话，“助手：”是 AI 助手说的话。只登记他的事、他参与的事；助手说她自己读了什么、做了什么、
   想到什么，是助手的事，不是他的，不要登记成“他阅读了……”。
2. arcs：这批对话涉及的线索的最新情况。title 和上面 arc 的名字一致；summary 用两三句话说清这条线目前进展到哪、下一步是什么；
   status：active（还在进行）/ resolved（已经结束）。

已有的线索：
{arcs}

写入时按规则初步登记的事件（可能不准，供参考，可以修正）：
{provisional}

对话：
{dialog}

只输出一个 JSON 对象：{{"events": [...], "arcs": [...]}}。没有就输出 {{"events": [], "arcs": []}}。"""


def _speakers(content: str) -> str:
    """Stored turns read "user: …\\nassistant: …". 2026-10-12: with those labels the LLM filed what the
    assistant said she had read ("昨天读了两批……") as his events ("他阅读了……"), four of four in alice."""
    content = re.sub(r"(?:^|(?<=\n))\s*user\s*[:：]\s*", "他：", content, flags=re.I)
    return re.sub(r"(?:^|(?<=\n))\s*assistant\s*[:：]\s*", "助手：", content, flags=re.I)


def _parse_time(s: str) -> tuple[str, str] | None:
    s = str(s).strip().replace("T", " ")
    for fmt, gran in (("%Y-%m-%d %H:%M", "minute"), ("%Y-%m-%d", "day")):
        try:
            return datetime.strptime(s[:16] if gran == "minute" else s[:10], fmt).isoformat(timespec="minutes"), gran
        except ValueError:
            continue
    return None


def _arc_id(title: str) -> str:
    return "arc_" + re.sub(r"[^0-9a-z一-鿿]+", "", title.lower())[:24]


async def consolidate(store: StoryStore, llm_client=None, model: str | None = None, now: datetime | None = None) -> Dict[str, Any]:
    batch = store.take_inbox(BATCH)
    if not batch:
        return {"memories": 0, "events": 0, "arcs": 0, "remaining": 0}
    now = now or datetime.now()
    events, arcs = store.events(), store.arcs()
    ids = {b["memory_id"] for b in batch}
    provisional = [e for e in events.values() if e.origin == "rule" and ids & set(e.source_memory_ids)]
    dialog = "\n".join(f"[{i}]（{b['said_at'][:16].replace('T', ' ')}）{_speakers(b['content'][:600])}"
                       for i, b in enumerate(batch))
    prompt = PROMPT.format(
        now=now.strftime("%Y-%m-%d %H:%M"), wd="一二三四五六日"[now.weekday()],
        arcs="\n".join(f"- {a.title}（{a.status}）：{a.summary}" for a in arcs.values() if a.status == "active") or "（还没有）",
        provisional="\n".join(f"- {e.start} {e.what}（{e.status}）" for e in provisional) or "（没有）", dialog=dialog)
    if llm_client is None:
        from src.services.shared_openai_client import shared_client_manager
        llm_client = await shared_client_manager.get_chat_client()
    resp = await llm_client.chat.completions.create(
        model=model or os.getenv("BMAM_STORY_MODEL") or os.getenv("DEFAULT_MODEL", "gpt-4o-mini"),
        messages=[{"role": "user", "content": prompt}], temperature=0.1, max_tokens=3000,
        extra_body={"chat_template_kwargs": {"enable_thinking": False}})
    raw = resp.choices[0].message.content or ""
    a, b = raw.find("{"), raw.rfind("}")
    try:
        data = json.loads(raw[a:b + 1])
    except ValueError:
        return {"memories": len(batch), "events": 0, "arcs": 0, "remaining": len(store.take_inbox(10**6)), "error": "unreadable output"}

    stamp = now.isoformat(timespec="seconds")
    for ad in data.get("arcs") or []:
        title = str(ad.get("title", "")).strip()[:40]
        if not title:
            continue
        arc = arcs.get(_arc_id(title)) or Arc(id=_arc_id(title), title=title)
        arc.summary = str(ad.get("summary", arc.summary))[:400]
        arc.status = ad.get("status") if ad.get("status") in ("active", "resolved", "dormant") else arc.status
        arc.updated = stamp
        arcs[arc.id] = arc
    made = 0
    for ed in data.get("events") or []:
        what, t = str(ed.get("what", "")).strip()[:160], _parse_time(ed.get("start", ""))
        srcs = [batch[i]["memory_id"] for i in (ed.get("src") or []) if isinstance(i, int) and 0 <= i < len(batch)]
        if not what or not t or not srcs:
            continue                                   # no time or no source in this batch: not trusted
        start, gran = t
        said = min(b["said_at"] for b in batch if b["memory_id"] in srcs)
        status = ed.get("status") if ed.get("status") in STATUSES else "unknown"
        ev = StoryEvent(id=_eid(what, start), what=what, start=start, granularity=gran, status=status,
                        who=[str(w)[:20] for w in (ed.get("who") or [])][:6], where=str(ed.get("where", ""))[:60],
                        source_memory_ids=srcs, said_at=said, quote=str(ed.get("quote", ""))[:200], origin="llm", confidence=0.8)
        title = str(ed.get("arc") or "").strip()[:40]
        if title:
            arc = arcs.get(_arc_id(title)) or Arc(id=_arc_id(title), title=title, updated=stamp)
            ev.arc_id = arc.id
            if ev.id not in arc.event_ids:
                arc.event_ids.append(ev.id)
            arc.first = min(filter(None, [arc.first, start]))
            arc.last = max(arc.last, start)
            arcs[arc.id] = arc
        events[ev.id] = ev
        made += 1
    # the rule-based events of this batch are superseded by what the model made of the same memories
    for e in provisional:
        if any(set(e.source_memory_ids) & set(x.source_memory_ids) for x in events.values() if x.origin == "llm"):
            events.pop(e.id, None)
    store.put_events(events)
    store.put_arcs(arcs)
    store.drop_inbox(len(batch))
    return {"memories": len(batch), "events": made, "arcs": len(data.get("arcs") or []),
            "remaining": len(store.take_inbox(10**6))}
