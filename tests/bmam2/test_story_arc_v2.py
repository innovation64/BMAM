"""StoryArc v2: events filed under when they happen, per scope; consolidation threads them into arcs."""
import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from src.story import StoryStore
from src.story.consolidate import consolidate

SAID = datetime(2026, 9, 30, 21, 15)


def test_plan_is_filed_under_its_own_time(tmp_path):
    s = StoryStore("alice", str(tmp_path))
    made = s.ingest("m1", "user: 明天早上九点我要开组会，讲记忆系统的进展\nassistant: 明天九点我会提醒你的", SAID, "user")
    assert len(made) == 1                                       # her reply repeats the time: only his words count
    e = made[0]
    assert (e.start, e.status, e.granularity) == ("2026-10-01T09:00", "planned", "hour") and "组会" in e.what
    assert [x.id for x in s.upcoming(SAID, 24)] == [e.id]
    assert s.in_range(datetime(2026, 9, 30), datetime(2026, 10, 1)) == []      # nothing "happened" on the day it was said


def test_past_event_and_chitchat(tmp_path):
    s = StoryStore("alice", str(tmp_path))
    assert s.ingest("m1", "user: 你好呀\nassistant: 你好", SAID) == []
    assert s.ingest("m2", "user: 这个方法快 3.5 倍", SAID) == []
    assert s.ingest("m3", "user: 昨天把实验跑完了", SAID) == []          # the past is for the LLM pass
    for i, noise in enumerate(["明天什么天气？", "呃，今天是周四。", "我听不明白 请你尽可能说详细一点", "明天你会想我吗"]):
        assert s.ingest(f"n{i}", f"user: {noise}", SAID) == [], noise
    assert len(s.take_inbox()) == 7                             # everything waits for consolidation, events or not


def test_same_plan_said_twice_is_one_event(tmp_path):
    s = StoryStore("alice", str(tmp_path))
    s.ingest("m1", "user: 明天九点开组会", SAID)
    s.ingest("m2", "user: 明天九点开组会", SAID)
    (e,) = s.events().values()
    assert e.source_memory_ids == ["m1", "m2"]


def test_scopes_do_not_share_a_timeline(tmp_path):
    StoryStore("alice", str(tmp_path)).ingest("m1", "user: 明天九点去体检", SAID)
    assert StoryStore("people", str(tmp_path)).events() == {}
    assert (tmp_path / "alice" / "story" / "events.json").exists() and not (tmp_path / "people" / "story" / "events.json").exists()


class FakeLLM:
    def __init__(self, payload):
        self.payload, self.prompts = payload, []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kw):
        self.prompts.append(kw["messages"][0]["content"])
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(self.payload, ensure_ascii=False)))])


def test_consolidation_builds_events_and_arcs(tmp_path):
    s = StoryStore("alice", str(tmp_path))
    s.ingest("m1", "user: 明天早上九点我要开组会，讲记忆系统的进展", SAID)
    s.ingest("m2", "user: AAAI 的稿子周五要交初稿", SAID)
    s.ingest("m3", "user: 你好呀", SAID)
    llm = FakeLLM({"events": [
        {"what": "他和导师开组会，讲记忆系统进展", "start": "2026-10-01 09:00", "status": "planned", "who": ["他", "导师"],
         "arc": "记忆系统", "src": [0], "quote": "明天早上九点我要开组会"},
        {"what": "他要交 AAAI 初稿", "start": "2026-10-02", "status": "planned", "who": ["他"], "arc": "AAAI 投稿", "src": [1]},
        {"what": "没有时间的事", "start": "", "status": "planned", "src": [1]},                 # dropped: no time
        {"what": "没有依据的事", "start": "2026-10-03", "status": "planned", "src": [99]},      # dropped: no source
    ], "arcs": [{"title": "AAAI 投稿", "summary": "初稿周五交。", "status": "active"},
                {"title": "记忆系统", "summary": "明天组会汇报进展。", "status": "active"}]})
    r = asyncio.run(consolidate(s, llm_client=llm, now=SAID))
    assert r == {"memories": 3, "events": 2, "arcs": 2, "remaining": 0}
    assert "（2026-09-30 21:15）" in llm.prompts[0]                  # the model sees when each thing was said
    ev = s.events()
    assert sorted(e.what for e in ev.values()) == ["他和导师开组会，讲记忆系统进展", "他要交 AAAI 初稿"]   # rule drafts superseded
    assert all(e.origin == "llm" for e in ev.values())
    arcs = {a.title: a for a in s.active_arcs()}
    assert arcs["AAAI 投稿"].summary == "初稿周五交。" and len(arcs["AAAI 投稿"].event_ids) == 1
    assert [e.what for e in s.upcoming(SAID, 72)] == ["他和导师开组会，讲记忆系统进展", "他要交 AAAI 初稿"]
    assert asyncio.run(consolidate(s, llm_client=llm, now=SAID))["memories"] == 0       # inbox drained


def test_unreadable_output_keeps_the_inbox(tmp_path):
    s = StoryStore("alice", str(tmp_path))
    s.ingest("m1", "user: 明天九点开组会", SAID)

    class Bad(FakeLLM):
        async def _create(self, **kw):
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="对不起，我不会"))])
    r = asyncio.run(consolidate(s, llm_client=Bad({}), now=SAID))
    assert r.get("error") and len(s.take_inbox()) == 1 and len(s.events()) == 1         # nothing lost


def test_timeline_channel_finds_a_plan_by_when_it_happens(tmp_path, monkeypatch):
    from src.coordination import deferred_write
    from src.coordination.brain_loop.channels import TimelineChannel, resolve_time_range
    monkeypatch.setenv("BMAM_STORY_ARC", "v2"); monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(deferred_write, "_scope", lambda: "alice")
    StoryStore("alice").ingest("m1", "user: 后天下午三点去深圳见合作方", SAID)
    store = SimpleNamespace(retrieve=lambda **kw: [])
    ch = TimelineChannel(store, SimpleNamespace(rank=lambda q, ids: []))
    got = asyncio.run(ch.propose("我后天有什么安排", 5, {"now": SAID}))
    assert len(got) == 1 and "2026-10-02 15:00" in got[0].content and "深圳" in got[0].content
    assert asyncio.run(ch.propose("我昨天做了什么", 5, {"now": SAID})) == []
    StoryStore("alice").ingest("m2", "user: 这周五要交 AAAI 初稿", SAID)
    got = asyncio.run(ch.propose("这周五要交什么", 5, {"now": SAID}))                     # Friday 10-02 = 后天: both that day
    assert sorted(("AAAI" in p.content, "深圳" in p.content) for p in got) == [(False, True), (True, False)]
    assert asyncio.run(ch.propose("明天有什么安排", 5, {"now": SAID})) == []              # nothing is planned for 10-01
    assert resolve_time_range("下周有什么安排", SAID) == (datetime(2026, 10, 5), datetime(2026, 10, 12))
    monkeypatch.setenv("BMAM_STORY_ARC", "")                                            # v1 default: untouched
    assert asyncio.run(ch.propose("我后天有什么安排", 5, {"now": SAID})) == []


def test_scope_allowlist(monkeypatch):
    from src import story
    monkeypatch.setenv("BMAM_STORY_ARC", "v2"); monkeypatch.setenv("BMAM_STORY_ARC_SCOPES", "alice, test")
    assert story.enabled() and story.enabled("alice") and not story.enabled("people")
    monkeypatch.setenv("BMAM_STORY_ARC_SCOPES", "")
    assert story.enabled("people")
    monkeypatch.setenv("BMAM_STORY_ARC", "")
    assert not story.enabled("alice")


def test_range_boundaries(tmp_path):
    s = StoryStore("alice", str(tmp_path))
    s.ingest("m1", "user: 这周五要交 AAAI 初稿", SAID)                    # day-level: [10-02 00:00, 10-03 00:00)
    s.ingest("m2", "user: 后天下午三点去深圳", SAID)                       # point: 10-02 15:00
    day = lambda d: datetime(2026, 10, d)
    assert s.in_range(day(1), day(2)) == []                               # the day before: neither
    assert len(s.in_range(day(2), day(3))) == 2
    assert s.in_range(day(3), day(4)) == []                               # the day after: neither
    assert [e.granularity for e in s.upcoming(datetime(2026, 10, 2, 16, 0), 24)] == ["day"]   # 15:00 has passed, the day has not
