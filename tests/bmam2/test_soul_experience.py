"""her own experiences shape her traits, never the user's profile, and never crowd out his turns."""
import asyncio
import json
import types

import pytest

from src.soul import PlasticPersona
from src.soul import consolidate as cons


@pytest.fixture
def persona(tmp_path):
    return PlasticPersona("alice", data_root=tmp_path)


def fake_llm(proposal):
    seen = {}

    async def create(**kw):
        seen["prompt"] = kw["messages"][0]["content"]
        msg = types.SimpleNamespace(content=json.dumps(proposal, ensure_ascii=False))
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)])
    return types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create))), seen


def test_experiences_move_traits_but_not_his_profile(persona):
    persona.add_evidence([{"user": "简单点", "assistant": "好", "channel": "voice"}])                       # 0
    persona.add_evidence([{"kind": "experience", "source": "lingxi", "text": f"饿着也先去集市试，第{i}次"} for i in range(3)])  # 1..3
    llm, seen = fake_llm({"traits": {"initiative": {"delta": 0.05, "evidence": [1, 2, 3], "why": "困境里一直主动想办法"}},
                          "user_values": [{"item": "他爱吃饭", "category": "like", "evidence": [1, 2]},
                                          {"item": "偏好简洁", "category": "like", "evidence": [0]}],
                          "shared_refs": [{"text": "集市", "kind": "joke", "evidence": [2, 3]}]})
    rec = asyncio.run(cons.consolidate(persona, llm_client=llm, model="m"))
    assert "她自己的经历（lingxi）" in seen["prompt"] and "他：简单点" in seen["prompt"]
    assert rec["applied"]["initiative"]["sources"] == {"lingxi": 3}
    st = persona.load()
    assert [v.item for v in st.user_values] == ["偏好简洁"]          # world lines never become his values
    assert st.shared_refs == []


def test_many_experiences_do_not_crowd_out_his_turns():
    ev = [{"_idx": i, "user": f"u{i}", "assistant": "a"} for i in range(30)]
    ev += [{"_idx": 30 + i, "kind": "experience", "source": "lingxi", "text": f"x{i}"} for i in range(1000)]
    picked = cons._pick(ev)
    assert sum(1 for e in picked if not cons.is_experience(e)) == 30
    assert sum(1 for e in picked if cons.is_experience(e)) == cons.EXPERIENCE_LIMIT
    idx = [e["_idx"] for e in picked if cons.is_experience(e)]
    assert idx[0] == 30 and idx[-1] > 900                            # spread over the whole period, not just the start
