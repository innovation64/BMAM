"""Brain-loop v3 core: gating, evidence race, urgency, ACC hold, escalation, lesions."""

import asyncio

import pytest

from src.coordination.brain_loop import BrainLoop, LoopConfig, Proposal
from src.coordination.brain_loop import conflict, gating
from src.coordination.brain_loop.types import Candidate


class FakeChannel:
    def __init__(self, name, ids, delay=0.0, contents=None, meta=None):
        self.name = name
        self.ids = ids
        self.delay = delay
        self.contents = contents or {}
        self.meta = meta or {}
        self.calls = 0

    async def propose(self, query, k, context):
        self.calls += 1
        await asyncio.sleep(self.delay)
        return [
            Proposal(i, self.contents.get(i, f"memory {i}"), 1.0 / (r + 1), metadata=self.meta.get(i, {}))
            for r, i in enumerate(self.ids[:k])
        ]


def run(loop, query, **kw):
    return asyncio.run(loop.run(query, **kw))


# ---------------------------------------------------------------- gating ---

def test_gate_opens_timeline_on_time_cue_only():
    avail = ["hippocampus", "lexical", "timeline", "entity", "working"]
    plain = gating.gate("what does he like to drink", avail)
    timed = gating.gate("我们上周什么时候见过面", avail)
    assert "timeline" not in plain
    assert timed["timeline"] > 0


def test_gate_is_deterministic_and_limited_to_available():
    g1 = gating.gate("When did Calvin meet Frank?", ["hippocampus", "entity"])
    g2 = gating.gate("When did Calvin meet Frank?", ["hippocampus", "entity"])
    assert g1 == g2 and set(g1) <= {"hippocampus", "entity"}


# --------------------------------------------------------------- evidence ---

def test_convergent_evidence_beats_single_channel_top():
    hip = FakeChannel("hippocampus", ["a", "b", "c"])
    lex = FakeChannel("lexical", ["b", "d", "e"])
    loop = BrainLoop([hip, lex], LoopConfig(lesion_basal_ganglia_urgency=True))
    res = run(loop, "q")
    assert res.memories[0].memory_id == "b"  # supported by two channels
    assert res.llm_calls == 0 and res.path == "fast"


def test_same_input_same_output():
    make = lambda: BrainLoop([FakeChannel("hippocampus", list("abcdef")),
                              FakeChannel("lexical", list("fedcba"))])
    ids1 = [m.memory_id for m in run(make(), "q").memories]
    ids2 = [m.memory_id for m in run(make(), "q").memories]
    assert ids1 == ids2


def test_amygdala_salience_breaks_ties_and_lesion_removes_it():
    meta = {"b": {"importance": 1.0}}
    chans = lambda: [FakeChannel("hippocampus", ["a", "b"], meta=meta),
                     FakeChannel("lexical", ["b", "a"], meta=meta)]
    # Thalamus lesioned so both channels have unit gain and a and b tie on evidence.
    with_amyg = run(BrainLoop(chans(), LoopConfig(lesion_acc=True, lesion_thalamus=True)), "q")
    lesioned = run(BrainLoop(chans(), LoopConfig(lesion_acc=True, lesion_thalamus=True,
                                                 lesion_amygdala=True)), "q")
    assert with_amyg.memories[0].memory_id == "b"
    assert lesioned.memories[0].evidence == lesioned.memories[1].evidence


# ---------------------------------------------------------------- urgency ---

def test_early_commit_cuts_slow_channel_when_margin_is_clear():
    hip = FakeChannel("hippocampus", ["a"] + [f"x{i}" for i in range(7)])
    slow = FakeChannel("lexical", ["a", "z"], delay=0.3)
    loop = BrainLoop([hip, slow], LoopConfig(commit_margin=0.3))
    res = run(loop, "q", deadline_ms=1000)
    assert "lexical" in res.channels_cut
    assert res.timings_ms["race"] < 250


def test_deadline_bounds_latency():
    hip = FakeChannel("hippocampus", ["a", "b"], delay=0.0)
    slow = FakeChannel("lexical", ["b"], delay=2.0)
    loop = BrainLoop([hip, slow], LoopConfig(lesion_basal_ganglia_urgency=True))
    res = run(loop, "q", deadline_ms=150)
    assert res.timings_ms["total"] < 400
    assert res.channels_cut == ["lexical"]


# ---------------------------------------------------------- ACC / escalate ---

def test_conflict_detects_incompatible_dates():
    a = Candidate("m1", "Calvin and Frank started collaborating in August 2022", evidence=1.0,
                  support={"hippocampus": 0})
    b = Candidate("m2", "Calvin and Frank started collaborating on 22 August 2023", evidence=0.9,
                  support={"lexical": 0})
    level, reasons = conflict.measure([a, b])
    assert level >= 0.8 and any("incompatible" in r for r in reasons)


def test_escalation_happens_once_and_reorders():
    contents = {"m1": "they met in 2023 at the festival", "m2": "they met in 2022 at the festival"}
    hip = FakeChannel("hippocampus", ["m1", "m2"], contents=contents)
    lex = FakeChannel("lexical", ["m2", "m1"], contents=contents)
    calls = []

    async def adjudicate(query, cands):
        calls.append([c.memory_id for c in cands])
        return ["m2", "m1"]

    res = run(BrainLoop([hip, lex], adjudicator=adjudicate), "when did they meet")
    assert len(calls) == 1 and res.llm_calls == 1
    assert res.path == "slow" and res.memories[0].memory_id == "m2"


def test_no_escalation_without_permission_or_when_pfc_lesioned():
    contents = {"m1": "met in 2023 at the festival", "m2": "met in 2022 at the festival"}
    chans = lambda: [FakeChannel("hippocampus", ["m1", "m2"], contents=contents),
                     FakeChannel("lexical", ["m2", "m1"], contents=contents)]

    async def adjudicate(query, cands):
        raise AssertionError("must not be called")

    r1 = run(BrainLoop(chans(), adjudicator=adjudicate), "q", allow_escalation=False)
    r2 = run(BrainLoop(chans(), LoopConfig(lesion_pfc=True), adjudicator=adjudicate), "q")
    assert r1.llm_calls == 0 and r2.llm_calls == 0
    assert r1.conflict >= 0.5


def test_escalation_timeout_keeps_race_order():
    contents = {"m1": "met in 2023 at the festival", "m2": "met in 2022 at the festival"}
    chans = [FakeChannel("hippocampus", ["m1", "m2"], contents=contents),
             FakeChannel("lexical", ["m2", "m1"], contents=contents)]

    async def slow(query, cands):
        await asyncio.sleep(1)
        return ["m2"]

    res = run(BrainLoop(chans, LoopConfig(escalation_timeout_ms=50), adjudicator=slow), "q")
    assert res.path == "fast" and "escalation_failed" in res.conflict_reasons


def test_failing_channel_is_ignored():
    class Broken:
        name = "lexical"

        async def propose(self, query, k, context):
            raise RuntimeError("boom")

    res = run(BrainLoop([FakeChannel("hippocampus", ["a"]), Broken()]), "q")
    assert [m.memory_id for m in res.memories] == ["a"]
