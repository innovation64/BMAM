"""Brain-loop channels against a real KeyValueMemoryStore (no LLM, deterministic embedder)."""

import asyncio
import zlib
from datetime import datetime

import numpy as np
import pytest

from src.coordination.brain_loop import BrainLoop, LoopConfig
from src.coordination.brain_loop.channels import (
    EntityChannel,
    HippocampusChannel,
    LexicalChannel,
    TimelineChannel,
    WorkingChannel,
    resolve_time_range,
    tokenize,
)
from src.memory.key_value_stores import KeyValueMemoryStore

NOW = datetime(2026, 9, 30, 12, 0)


def fake_vec(text: str) -> np.ndarray:
    """Bag-of-bigrams, stably hashed into 256 dims: similar text -> similar vector."""
    v = np.zeros(256, dtype=np.float32)
    for t in tokenize(text):
        v[zlib.crc32(t.encode()) % 256] += 1.0
    n = np.linalg.norm(v)
    return v / n if n else v


async def embed(text):
    return fake_vec(text)


@pytest.fixture
def store(tmp_path):
    s = KeyValueMemoryStore(value_store_path=str(tmp_path / "v.db"))
    rows = [
        ("m1", "小明喜欢喝乌龙茶，尤其是冻顶乌龙", ["小明"], datetime(2026, 9, 20), 0.5),
        ("m2", "上周三在实验室讨论了 BMAM 的调度循环", ["BMAM"], datetime(2026, 9, 23), 0.8),
        ("m3", "Calvin and Frank Ocean started collaborating in August 2022", ["Calvin", "Frank Ocean"],
         datetime(2022, 8, 10), 0.5),
        ("m4", "去年冬天去了首尔开会", [], datetime(2025, 12, 5), 0.3),
        ("m5", "The Reachy Mini can run all day for testing", ["Reachy"], datetime(2026, 8, 10), 0.4),
    ]
    for mid, text, ents, ts, imp in rows:
        s.store_memory_sync(memory_id=mid, content=text, embedding=fake_vec(text).tolist(),
                            entities=ents, timestamp=ts, importance=imp)
    return s


def names(props):
    return [p.memory_id for p in props]


def test_tokenize_handles_chinese_and_english():
    toks = tokenize("小明喜欢 BMAM memory")
    assert "小明" in toks and "bmam" in toks and "memory" in toks


def test_hippocampus_channel_uses_vectors_for_chinese(store):
    out = asyncio.run(HippocampusChannel(store, embed).propose("他喜欢喝什么茶", 3, {}))
    assert names(out)[0] == "m1"


def test_lexical_channel_bm25(store):
    out = asyncio.run(LexicalChannel(store).propose("Frank Ocean collaborating", 3, {}))
    assert names(out)[0] == "m3"


def test_time_range_resolution():
    assert resolve_time_range("上周我们聊了什么", NOW)[0] == datetime(2026, 9, 21)
    assert resolve_time_range("去年去哪了", NOW) == (datetime(2025, 1, 1), datetime(2026, 1, 1))
    assert resolve_time_range("2022年8月发生了什么", NOW)[0] == datetime(2022, 8, 1)
    assert resolve_time_range("他喜欢喝什么", NOW) is None


def test_timeline_channel_restricts_to_range(store):
    lex = LexicalChannel(store)
    out = asyncio.run(TimelineChannel(store, lex).propose("去年去了哪里", 5, {"now": NOW}))
    assert names(out) == ["m4"]


def test_entity_channel(store):
    out = asyncio.run(EntityChannel(store, lambda q: ["Reachy"]).propose("Reachy 能跑多久", 3, {}))
    assert names(out)[0] == "m5"


def test_working_channel_prefers_recent_and_overlap():
    ctx = {"working_memory": [{"id": "w1", "content": "刚才说到乌龙茶"}, {"id": "w2", "content": "天气"}]}
    out = asyncio.run(WorkingChannel().propose("乌龙茶", 2, ctx))
    assert names(out)[0] == "w1"


def test_full_loop_over_real_store_makes_no_llm_call(store):
    lex = LexicalChannel(store)
    loop = BrainLoop([
        HippocampusChannel(store, embed), lex, TimelineChannel(store, lex),
        EntityChannel(store, lambda q: []), WorkingChannel(),
    ])
    res = asyncio.run(loop.run("上周在实验室讨论了什么", k=3, context={"now": NOW}))
    assert res.memories[0].memory_id == "m2"
    assert res.llm_calls == 0 and "timeline" in res.gains


def test_function_words_do_not_outvote_semantics(tmp_path):
    """Regression from a live run: '我的猫叫什么名字' ranked a memory sharing only
    '我的' above the cat memory, because weak lexical agreement earned the convergence bonus."""
    s = KeyValueMemoryStore(value_store_path=str(tmp_path / "v2.db"))
    for mid, text in [("cat", "我养了一只橘猫，叫年糕"), ("phd", "我的博士课题是类脑记忆，系统叫 BMAM")]:
        s.store_memory_sync(memory_id=mid, content=text, embedding=fake_vec(text).tolist())
    assert "的" not in tokenize("我的猫") and "猫" in tokenize("我的猫")
    lex = asyncio.run(LexicalChannel(s).propose("我的猫叫什么名字", 2, {}))
    assert names(lex)[0] == "cat"
    loop = BrainLoop([HippocampusChannel(s, embed), LexicalChannel(s)])
    res = asyncio.run(loop.run("我的猫叫什么名字", k=2))
    assert res.memories[0].memory_id == "cat"
