"""Plastic persona: shaped only by consolidated evidence, bounded, guarded, logged."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from src.soul import TRAITS, PlasticPersona, guard
from src.soul.consolidate import consolidate, parse_proposal
from src.soul.plastic_persona import MAX_STEP, MIN_SUPPORT, STEP_BUDGET


@pytest.fixture
def persona(tmp_path):
    return PlasticPersona("alice", data_root=tmp_path)


def feed(p, n=4):
    p.add_evidence([{"user": f"哈哈你又吐槽我 {i}", "assistant": f"谁让你又熬夜 {i}"} for i in range(n)])


def test_no_direct_setter_exists():
    assert not any(n.startswith("set") for n in dir(PlasticPersona))


def test_single_evidence_does_not_change_traits(persona):
    feed(persona, 1)
    rec = persona.apply({"traits": {"teasing": {"delta": 0.08, "evidence": [0]}}}, evidence_count=1)
    assert rec["applied"] == {} and "support" in rec["rejected"]["teasing"]
    assert persona.load().traits["teasing"].value == 0.0


def test_step_cap_and_budget(persona):
    feed(persona)
    prop = {"traits": {k: {"delta": 0.5, "evidence": [0, 1, 2]} for k in ["teasing", "playfulness", "verbosity", "directness", "initiative"]}}
    persona.apply(prop, evidence_count=4)
    vals = [t.value for t in persona.load().traits.values()]
    assert max(abs(v) for v in vals) <= MAX_STEP + 1e-9
    assert sum(abs(v) for v in vals) <= STEP_BUDGET + 1e-9


def test_deference_cannot_grow_into_flattery(persona):
    feed(persona)
    for _ in range(10):
        persona.apply({"traits": {"deference": {"delta": 0.08, "evidence": [0, 1]}}}, evidence_count=0)
    assert persona.load().traits["deference"].value <= 0.2 + 1e-9
    assert guard("deference", 0.9)[0] == 0.2


def test_values_confidence_grows_with_repetition_and_render(persona):
    feed(persona)
    for _ in range(3):
        persona.apply({"user_values": [{"item": "讨厌无意义的会议", "category": "dislike", "evidence": [0]}],
                       "shared_refs": [{"text": "叫他'实验室的夜猫子'", "kind": "nickname", "evidence": [1, 2]}]}, 0)
    st = persona.load()
    assert st.user_values[0].confidence > 0.7
    text = persona.render()
    assert "讨厌无意义的会议" in text and "夜猫子" in text


def test_evolution_log_is_append_only_history(persona):
    feed(persona)
    persona.apply({"traits": {"teasing": {"delta": 0.05, "evidence": [0, 1], "why": "他常接梗"}}}, 4)
    log = persona.evolution()
    assert log[-1]["applied"]["teasing"]["to"] == 0.05 and log[-1]["applied"]["teasing"]["why"] == "他常接梗"
    assert persona.pending_evidence() == []          # consumed


def test_consolidate_with_fake_llm_filters_bad_citations(persona):
    feed(persona)

    class FakeLLM:
        class chat:
            class completions:
                @staticmethod
                async def create(**kw):
                    content = json.dumps({"traits": {"playfulness": {"delta": 0.06, "evidence": [0, 2, 99]}},
                                          "user_values": [{"item": "喜欢冻顶乌龙", "category": "like", "evidence": [99]}]})
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    rec = asyncio.run(consolidate(persona, llm_client=FakeLLM, model="x"))
    assert rec["applied"]["playfulness"]["to"] == 0.06
    assert all(v.item != "喜欢冻顶乌龙" for v in persona.load().user_values)   # its only citation was invalid


def test_parse_proposal_tolerates_prose():
    assert parse_proposal('好的：{"traits": {}}') == {"traits": {}}
    assert parse_proposal("没有 JSON") == {}


def test_consolidate_asks_for_a_long_timeout(persona, monkeypatch):
    # The shared client defaults to 30 s; the nightly call read ~150 turns and timed out twice.
    feed(persona)
    seen = {}

    class FakeLLM:
        class chat:
            class completions:
                @staticmethod
                async def create(**kw):
                    seen.update(kw)
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="{}"))])

    monkeypatch.delenv("BMAM_SOUL_CONSOLIDATE_TIMEOUT_S", raising=False)
    asyncio.run(consolidate(persona, llm_client=FakeLLM, model="x"))
    assert seen["timeout"] >= 300
