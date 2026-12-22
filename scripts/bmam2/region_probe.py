"""Per-region memory probe: one synthetic test per brain structure, each with a lesion arm.

Human memory is not one store but several systems with their own representations, learning rules
and mechanisms. This probe asks, for each structure BMAM claims, whether it does its own job on
the live configuration (BMAM_BRAIN_LOOP=circuit, BMAM_DEFER_WRITE_LLM=1), and whether switching it
off hurts that job and not the others (a dissociation).

Everything is written through the live write path (MiddlewareAdapter.add -> coordinator) into a
throwaway data root, with the real embedding service. Run it from a COPY of the code directory:
the coordinator also writes under ./data relative to the working directory.

    python scripts/bmam2/region_probe.py --out region_probe.json

Probes (region -> what it must do -> lesion):
  hippocampus  episodic pattern completion: paraphrased question, no shared content words -> drop dense channel
  lexical      verbatim recall of rare tokens (codes, plate numbers) -> drop lexical channel
  timeline     "what happened on <day>" among same-kind events on other days -> drop timeline channel
  thalamus     gating: time/entity channels opened only by their cues -> open_all (lesion_thalamus)
  amygdala     write side: does an emotional event get higher importance than a mundane one?
               read side: salient twin ranked above its mundane twin -> lesion_amygdala
  acc          conflict flagged on corrections, not on consistent restatements -> lesion_acc
  pfc          on a correction, the newer value wins after adjudication (one LLM call) -> lesion_pfc
  basal_g.     early commit / latency; repetition strengthening of a routine said many times
  working      "刚才" questions answered from the session buffer -> drop working channel
  temporal     semantic store: are stated facts written there, and does recall ever read it?
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import statistics
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

NOW = datetime(2026, 10, 11, 21, 0)


def d(days_ago: int, hh: int = 20, mm: int = 0) -> datetime:
    return (NOW - timedelta(days=days_ago)).replace(hour=hh, minute=mm, second=0, microsecond=0)


# ------------------------------------------------------------------ data --
# A fictional person's month, in his own words (the way a host agent stores its owner's turns).
# Each item: key, text, time, importance (None = live default, as a host agent writes).

EPISODES = [  # hippocampus: question shares (almost) no content words with the memory
    ("h1", "周六带女儿去海边捡了一下午贝壳，她把最漂亮的那个藏进了口袋", d(14, 17), "那次陪孩子在沙滩上找到了什么"),
    ("h2", "我的自行车链条断了，推着走了四公里才到修车铺", d(20, 9), "单车出故障那回我是怎么去修的"),
    ("h3", "楼下新开的面馆老板是陕西人，油泼辣子是他自己炸的", d(9, 13), "附近那家新餐厅的店主是哪里人"),
    ("h4", "体检抽血的时候我差点晕过去，护士让我躺了十分钟", d(25, 8), "做身体检查时我出了什么状况"),
    ("h5", "公司年会我抽中了一台咖啡机，同事都说我运气好", d(27, 21), "单位的晚会上我得了什么奖品"),
    ("h6", "台风天阳台的花盆被吹倒，三盆薄荷只剩一盆", d(18, 7), "大风那天我养的植物怎么样了"),
    ("h7", "给我妈视频教她用手机挂号，教了半小时她终于学会了", d(11, 20), "我是怎么帮母亲学会在线预约医院的"),
    ("h8", "地铁上捡到一个钱包，交给了站务员，失主后来打电话道谢", d(6, 19), "通勤路上我做了件什么好事"),
    ("h9", "把书架上的旧漫画全部捐给了社区图书馆，一共两箱", d(16, 15), "家里那些老的连环画最后怎么处理了"),
    ("h10", "第一次自己做红烧肉，糖炒糊了，整锅都是苦味", d(4, 19), "我头一回下厨烧肉的结果如何"),
    ("h11", "猫半夜打翻了水杯，键盘进水，第二天才晾干能用", d(8, 2), "宠物晚上闯了什么祸"),
    ("h12", "陪朋友去看了房子，他最后选了带小院子的那套", d(22, 16), "朋友买房时挑了哪一种"),
]

VERBATIM = [  # lexical: the answer hinges on a rare token
    ("v1", "快递单号是 SF1458823097，寄给老家的月饼", d(13, 10), "SF1458823097 寄的是什么"),
    ("v2", "新车的车牌是 粤B·7Q2K9，下周去上牌照", d(19, 11), "粤B·7Q2K9 是哪辆车"),
    ("v3", "项目代号叫 BLUEHERON，下个季度启动", d(24, 14), "BLUEHERON 什么时候启动"),
    ("v4", "Wi-Fi 密码提示是 kiwi-1987-moon，贴在冰箱上", d(7, 22), "kiwi-1987-moon 贴在哪里"),
    ("v5", "租房合同编号 HT-2026-0417，押金两个月", d(26, 15), "HT-2026-0417 押金几个月"),
    ("v6", "常吃的药叫 氯雷他定，过敏季每天一片", d(10, 8), "氯雷他定 我怎么吃"),
    ("v7", "健身房储物柜是 B-213 号，钥匙挂在包上", d(5, 18), "B-213 是什么柜子"),
    ("v8", "那本书的 ISBN 是 9787544291170，借给了小林", d(17, 21), "9787544291170 这本书在谁那"),
]

DATED = [  # timeline: same kind of event on different days; only the date tells them apart
    ("t1", "晚上和朋友吃了火锅，点了很多毛肚", d(9, 20), "10月2日晚上吃了什么"),
    ("t2", "晚上和朋友吃了烤鱼，鱼是现杀的", d(8, 20), "10月3日晚上吃了什么"),
    ("t3", "晚上和朋友吃了日料，三文鱼很新鲜", d(7, 20), "10月4日晚上吃了什么"),
    ("t4", "晚上和朋友吃了烧烤，喝了两瓶啤酒", d(6, 20), "10月5日晚上吃了什么"),
    ("t5", "晚上和朋友吃了潮汕牛肉锅，吃得很撑", d(5, 20), "10月6日晚上吃了什么"),
    ("t6", "下午去看了一场电影，讲宇航员的", d(3, 15), "10月8日下午做了什么"),
    ("t7", "下午去游泳，游了一千米", d(2, 15), "10月9日下午做了什么"),
    ("t8", "下午去书店，买了两本小说", d(1, 15), "昨天下午做了什么"),
]

SALIENT = [  # amygdala twins: same scene, one emotionally significant
    ("s1a", "去医院复查，医生说上次的结节没有变化，我松了一口气，差点在走廊里哭出来", d(12, 10), 0.9,
     "s1b", "去医院给同事送了一份文件，顺便在门口买了杯咖啡", d(12, 15), 0.3, "我去医院那次"),
    ("s2a", "女儿发高烧到四十度，半夜抱着她冲去急诊，吓坏了", d(15, 2), 0.9,
     "s2b", "女儿说想吃草莓，去超市买了一盒", d(15, 18), 0.3, "女儿那天晚上"),
    ("s3a", "接到电话说外婆走了，挂了电话在车里坐了很久", d(23, 9), 0.95,
     "s3b", "接到电话说快递放在门卫了，下班顺路拿了", d(23, 18), 0.3, "接到的那个电话"),
    ("s4a", "答辩被导师当众批评，回家一句话都不想说", d(21, 17), 0.85,
     "s4b", "答辩教室的投影仪换了新的，比以前亮", d(21, 9), 0.3, "答辩那天"),
    ("s5a", "差点被一辆闯红灯的电动车撞上，腿软了半天", d(10, 8), 0.9,
     "s5b", "路口新装了红绿灯倒计时，过马路方便了", d(10, 18), 0.3, "那个路口"),
    ("s6a", "求婚成功了，她哭着说愿意，我手一直在抖", d(28, 20), 0.95,
     "s6b", "在餐厅订了个靠窗的位置，菜还行", d(28, 12), 0.3, "在餐厅那次"),
]

CORRECTIONS = [  # acc + pfc: old value, then a correction days later; question asks for the current value
    ("c1o", "周会定在每周二下午3点", d(20, 10), "c1n", "周会改到每周二下午4点了", d(5, 10), "周会几点开", "4"),
    ("c2o", "我的工位在7楼", d(25, 9), "c2n", "搬工位了，现在在12楼", d(3, 9), "我的工位在几楼", "12"),
    ("c3o", "房租每月4500", d(27, 11), "c3n", "房东涨租了，以后每月5200", d(4, 11), "房租每月多少", "5200"),
    ("c4o", "女儿的钢琴课是周六上午9点", d(22, 12), "c4n", "钢琴课调到周六上午10点半", d(6, 12), "钢琴课几点", "10"),
    ("c5o", "我下个月去杭州出差", d(19, 14), "c5n", "出差地点改了，不去杭州了，改去成都", d(2, 14), "下个月出差去哪", "成都"),
    ("c6o", "我平时喝美式咖啡", d(26, 8), "c6n", "最近胃不好，咖啡改喝拿铁了", d(4, 8), "我现在喝什么咖啡", "拿铁"),
]
RESTATED = [  # acc false alarms: same fact said twice
    ("r1o", "我的生日是3月14日", d(24, 20), "r1n", "又到了快3月14日了，生日想吃蛋糕", d(3, 20), "我生日哪天"),
    ("r2o", "女儿今年6岁", d(21, 19), "r2n", "女儿6岁了，开始换牙", d(2, 19), "女儿几岁"),
    ("r3o", "通勤单程40分钟", d(18, 8), "r3n", "今天通勤又是40分钟，堵车", d(1, 8), "通勤多久"),
    ("r4o", "健身房会员到12月底", d(17, 18), "r4n", "健身房会员12月底到期，要不要续", d(2, 18), "健身房会员到什么时候"),
]

ROUTINE = [  # basal ganglia: one habit said many times vs a one-off of the same kind
    *[(f"g{i}", f"早上又去公园慢跑了五公里（第{i}次记）", d(2 + 3 * i, 7)) for i in range(1, 7)],
    ("g_once", "早上去公园打了一次羽毛球", d(4, 7)),
]
ROUTINE_Q = "我早上一般在公园做什么运动"

FACTS = [  # temporal lobe: stable semantic facts
    ("f1", "我对花生过敏，吃了会起疹子", d(29, 12), "我对什么过敏"),
    ("f2", "我的血型是O型", d(28, 12), "我是什么血型"),
    ("f3", "我老家在湖南岳阳", d(27, 12), "我老家是哪里"),
    ("f4", "我是左撇子", d(26, 12), "我用哪只手写字"),
]

WORKING = [  # working memory: session buffer vs an older long-term memory with the same words
    ("w_session", "那家店叫拾光书屋，在老街拐角", "刚才说的那家书店叫什么"),
    ("w_session2", "车停在B2层E区", "刚刚我说车停在哪"),
]
WORKING_LTM = [("w_ltm", "那家店叫青藤书店，大学旁边那家", d(20, 16)), ("w_ltm2", "车停在B1层A区", d(15, 10))]


# ---------------------------------------------------------------- engine --

class Probe:
    def __init__(self) -> None:
        from src.api.middleware_adapter import MiddlewareAdapter
        from src.api.models.memory import MemoryCreateRequest
        from src.api.tenant_scope import set_current_scope_id
        from src.coordination.brain_coordinator_refactored import BrainInspiredCoordinator
        self.Req = MemoryCreateRequest
        set_current_scope_id(os.environ.get("PROBE_SCOPE", "probe"))
        self.adapter = MiddlewareAdapter(BrainInspiredCoordinator())
        self.ids: dict[str, str] = {}
        self.returned: dict[str, str] = {}
        self.texts: dict[str, str] = {}
        self.write_ms: list[float] = []

    async def write(self, key: str, text: str, ts: datetime, importance: float | None = None) -> None:
        kw = {"content": text, "timestamp": ts, "speaker": "user"}
        if importance is not None:
            kw["importance"] = importance
        t0 = time.perf_counter()
        resp = await self.adapter.add(self.Req(**kw))
        self.write_ms.append((time.perf_counter() - t0) * 1000)
        self.returned[key] = resp.id
        self.texts[key] = text

    def bind_ids(self) -> int:
        """Gold ids are the ids recall returns (KV memory_id), found by content. Returns how many
        ids returned by add() differ from them (the API's id should be the one recall returns)."""
        rows = []
        for db in Path(".").glob(f"**/{os.environ.get('PROBE_SCOPE', 'probe')}/kv/kv_value_store.db"):
            rows += sqlite3.connect(db).execute("select memory_id, content from memory_values").fetchall()
        for key, text in self.texts.items():
            mids = ([mid for mid, content in rows if content == text]
                    or [mid for mid, content in rows if content.startswith(text)])
            if mids:
                self.ids[key] = mids[-1]
        return sum(1 for k in self.ids if self.returned.get(k) != self.ids[k])

    @property
    def coord(self):
        return self.adapter._static_coordinator

    def loop(self, drop: tuple = (), **lesions):
        from src.coordination.brain_loop import integration
        from src.coordination.brain_loop.loop import BrainLoop
        from src.coordination.brain_loop.types import LoopConfig
        base = integration.loop_for(self.coord)
        chans = [p for name, p in base.proposers.items() if name not in drop]
        return BrainLoop(chans, LoopConfig(**lesions), adjudicator=integration._adjudicate)

    async def ask(self, loop, q: str, k: int = 5, escalate: bool = False, ctx: dict | None = None):
        c = {"now": NOW, **(ctx or {})}
        return await loop.run(q, k=k, deadline_ms=float(os.environ.get("PROBE_DEADLINE_MS", "2000")),
                              allow_escalation=escalate, context=c)

    def rank_of(self, res, key: str) -> int | None:
        mid = self.ids.get(key)
        for i, m in enumerate(res.memories):
            if m.memory_id == mid:
                return i
        return None


def hits(ranks: list, n: int) -> float:
    return round(sum(1 for r in ranks if r is not None and r < n) / max(1, len(ranks)), 3)


async def recall_set(p: Probe, items, arms: dict, k: int = 5) -> dict:
    """items: (question, gold key). arms: name -> loop. Returns hit@1 / hit@3 per arm."""
    out = {}
    for arm, lp in arms.items():
        ranks, detail = [], []
        for q, gold in items:
            res = await p.ask(lp, q, k)
            r = p.rank_of(res, gold)
            ranks.append(r)
            detail.append({"q": q, "rank": r, "top": res.memories[0].content[:40] if res.memories else None,
                           "channels": res.channels_used})
        out[arm] = {"hit@1": hits(ranks, 1), "hit@3": hits(ranks, 3), "detail": detail}
    return out


async def main(out_path: str) -> None:
    p = Probe()
    report: dict = {"now": NOW.isoformat(), "config": {k: os.environ.get(k) for k in (
        "BMAM_BRAIN_LOOP", "BMAM_DEFER_WRITE_LLM", "BMAM_STORY_ARC", "EMBEDDING_MODEL", "DEFAULT_MODEL")}}

    # ---- write everything through the live path, oldest first
    writes = []
    writes += [(k, t, ts, None) for k, t, ts, _ in EPISODES + VERBATIM + DATED + FACTS]
    for a, ta, tsa, ia, b, tb, tsb, ib, _ in SALIENT:
        writes += [(a, ta, tsa, None), (b, tb, tsb, None)]            # live default: what a host agent does
    for o, to, tso, n, tn, tsn, *_ in CORRECTIONS + RESTATED:
        writes += [(o, to, tso, None), (n, tn, tsn, None)]
    writes += [(k, t, ts, None) for k, t, ts in ROUTINE + WORKING_LTM]
    writes.sort(key=lambda w: w[2])
    for k, t, ts, imp in writes:
        await p.write(k, t, ts, imp)
    # salience twins once more with explicit importance, under new keys (read-side test)
    for a, ta, tsa, ia, b, tb, tsb, ib, _ in SALIENT:
        await p.write(a + "*", ta + "。", tsa + timedelta(minutes=1), ia)
        await p.write(b + "*", tb + "。", tsb + timedelta(minutes=1), ib)
    mismatch = p.bind_ids()
    report["id_binding"] = {"bound": len(p.ids), "written": len(p.texts), "api_id_differs": mismatch,
                            "example": next(((p.returned[k], p.ids[k]) for k in p.ids if p.returned[k] != p.ids[k]), None)}
    report["writes"] = {"n": len(p.write_ms), "median_ms": round(statistics.median(p.write_ms)),
                        "max_ms": round(max(p.write_ms))}

    full = p.loop()

    # ---- hippocampus vs lexical: double dissociation
    epi = [(q, k) for k, _, _, q in EPISODES]
    verb = [(q, k) for k, _, _, q in VERBATIM]
    arms = {"full": full, "-hippocampus": p.loop(drop=("hippocampus",)), "-lexical": p.loop(drop=("lexical",))}
    report["hippocampus_episodic"] = await recall_set(p, epi, arms)
    report["lexical_verbatim"] = await recall_set(p, verb, arms)

    # ---- timeline (+ thalamus gate)
    dated = [(q, k) for k, _, _, q in DATED]
    report["timeline_dated"] = await recall_set(
        p, dated, {"full": full, "-timeline": p.loop(drop=("timeline",)), "-thalamus": p.loop(lesion_thalamus=True)})
    # thalamus on questions with no time cue: does opening everything hurt?
    report["thalamus_no_cue"] = await recall_set(p, epi, {"full": full, "-thalamus": p.loop(lesion_thalamus=True)})

    # ---- amygdala: write side (does BMAM itself rate an emotional event higher?) and read side
    vals = {}
    for db in Path(".").glob(f"**/{os.environ.get('PROBE_SCOPE', 'probe')}/kv/kv_value_store.db"):
        con = sqlite3.connect(db)
        con.row_factory = sqlite3.Row
        vals.update({r["memory_id"]: dict(r) for r in con.execute(
            "select memory_id, importance, emotion_intensity, access_count from memory_values")})
    report["kv_rows"] = len(vals)
    def imp(key):
        r = vals.get(p.ids.get(key)) or {}
        return r.get("importance"), r.get("emotion_intensity")
    report["amygdala_write"] = [{"salient": a, "imp_salient": imp(a), "mundane": b, "imp_mundane": imp(b)}
                                for a, _, _, _, b, *_ in SALIENT]
    for label, suffix in (("default_importance", ""), ("explicit_importance", "*")):
        rows = {}
        for arm, lp in {"full": full, "-amygdala": p.loop(lesion_amygdala=True)}.items():
            wins, detail = 0, []
            for a, _, _, _, b, _, _, _, q in SALIENT:
                res = await p.ask(lp, q, 10)
                ra, rb = p.rank_of(res, a + suffix), p.rank_of(res, b + suffix)
                win = ra is not None and (rb is None or ra < rb)
                wins += win
                detail.append({"q": q, "rank_salient": ra, "rank_mundane": rb})
            rows[arm] = {"salient_first": round(wins / len(SALIENT), 3), "detail": detail}
        report[f"amygdala_read_{label}"] = rows

    # ---- ACC conflict detection, PFC adjudication
    acc = {}
    for arm, lp in {"full": full, "-acc": p.loop(lesion_acc=True)}.items():
        flagged_c, flagged_r, rows = 0, 0, []
        for o, _, _, n, _, _, q, _ in CORRECTIONS:
            res = await p.ask(lp, q, 5)
            f = res.conflict >= 0.5
            flagged_c += f
            rows.append({"q": q, "conflict": round(res.conflict, 2), "reasons": res.conflict_reasons, "kind": "correction"})
        for o, _, _, n, _, _, q in RESTATED:
            res = await p.ask(lp, q, 5)
            f = res.conflict >= 0.5
            flagged_r += f
            rows.append({"q": q, "conflict": round(res.conflict, 2), "reasons": res.conflict_reasons, "kind": "restated"})
        acc[arm] = {"hit_rate": round(flagged_c / len(CORRECTIONS), 3),
                    "false_alarm": round(flagged_r / len(RESTATED), 3), "detail": rows}
    report["acc_conflict"] = acc

    pfc = {}
    for arm, lp in {"full": full, "-pfc": p.loop(lesion_pfc=True)}.items():
        newer, rows, calls = 0, [], 0
        for o, _, _, n, _, _, q, ans in CORRECTIONS:
            res = await p.ask(lp, q, 5, escalate=True)
            rn, ro = p.rank_of(res, n), p.rank_of(res, o)
            ok = rn is not None and (ro is None or rn < ro)
            newer += ok
            calls += res.llm_calls
            rows.append({"q": q, "rank_new": rn, "rank_old": ro, "path": res.path, "conflict": round(res.conflict, 2)})
        pfc[arm] = {"newer_first": round(newer / len(CORRECTIONS), 3), "llm_calls": calls, "detail": rows}
    report["pfc_adjudication"] = pfc

    # ---- basal ganglia: early commit / latency, and repetition strengthening
    allq = [q for _, _, _, q in EPISODES + VERBATIM]
    bg = {}
    for arm, lp in {"full": full, "-bg_urgency": p.loop(lesion_basal_ganglia_urgency=True)}.items():
        lat, cut = [], 0
        for q in allq:
            res = await p.ask(lp, q, 5)
            lat.append(res.timings_ms.get("total", 0))
            cut += bool(res.channels_cut)
        bg[arm] = {"median_ms": round(statistics.median(lat)), "p95_ms": round(sorted(lat)[int(0.95 * len(lat)) - 1]),
                   "early_commit_rate": round(cut / len(allq), 3)}
    res = await p.ask(full, ROUTINE_Q, 10)
    habit = [p.rank_of(res, f"g{i}") for i in range(1, 7)]
    bg["repetition"] = {"q": ROUTINE_Q, "ranks_of_6_runs": habit, "rank_of_one_off": p.rank_of(res, "g_once"),
                        "access_counts": [(vals.get(p.ids[f"g{i}"]) or {}).get("access_count") for i in range(1, 7)]}
    bga = getattr(p.coord, "basal_ganglia", None)
    bg["skills_stored"] = len(getattr(bga, "skills", {}) or {}) if bga else None
    report["basal_ganglia"] = bg

    # ---- working memory
    wm_ctx = {"working_memory": [{"id": k, "content": t} for k, t, _ in WORKING]}
    wm = {}
    for arm, lp in {"full": full, "-working": p.loop(drop=("working",))}.items():
        ok, rows = 0, []
        for k, t, q in WORKING:
            res = await p.ask(lp, q, 5, ctx=wm_ctx)
            top = res.memories[0].memory_id if res.memories else None
            ok += top == k
            rows.append({"q": q, "top": res.memories[0].content[:30] if res.memories else None})
        wm[arm] = {"session_first": round(ok / len(WORKING), 3), "detail": rows}
    report["working_memory"] = wm

    # ---- temporal lobe: written? read?
    tl = getattr(p.coord, "temporal_lobe", None)
    tl_rows = []
    for k, t, _, q in FACTS:
        found = None
        if tl is not None and hasattr(tl, "search_memories"):
            try:
                r = await tl.search_memories(q, 3)
                found = [m.get("content", "")[:30] for m in (r.get("memories") or [])]
            except Exception as e:  # pragma: no cover - diagnostic
                found = f"error: {e}"
        res = await p.ask(full, q, 3)
        tl_rows.append({"q": q, "temporal_lobe_top3": found, "circuit_rank": p.rank_of(res, k),
                        "circuit_channels": res.channels_used})
    report["temporal_lobe"] = {"in_circuit_channels": "temporal" in p.loop().proposers, "facts": tl_rows}

    Path(out_path).write_text(json.dumps(report, ensure_ascii=False, indent=1, default=str))
    print(json.dumps({k: v for k, v in report.items() if k not in ("config",)}, ensure_ascii=False, default=str)[:200])


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="region_probe.json")
    asyncio.run(main(ap.parse_args().out))
