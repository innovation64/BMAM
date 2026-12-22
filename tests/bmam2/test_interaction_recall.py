"""Interaction-recall fast-path — design `interaction-recall-design.md`.

Tests cover the v1 contract:

  - keyword-only classifier (deterministic, replay-stable)
  - pure function `query_event_log` that filters
    `data/<scope>/events/events.jsonl` by metadata.type +
    metadata.interaction_type + time + text substring
  - templated answer presentation (no LLM)
  - end-to-end: seed greeting via process_user_input("hi"),
    then issue recall query "did I greet you today?" →
    interaction_recall fast-path fires, retrieval pipeline NOT
    entered, response cites the seeded date
  - trace privacy: hit text NOT in trace JSONL
  - replay stability: same input → byte-identical response
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List
from unittest.mock import AsyncMock

import pytest


from src.coordination.interaction_recall import (   # red until impl lands
    INTERACTION_RECALL_REASON,
    INTERACTION_RECALL_TAG,
    QueryHit,
    build_recall_result,
    format_recall_response,
    is_recall_intent,
    query_event_log,
)


# --------------------------------------------------------------------- #
# 1. Classifier                                                         #
# --------------------------------------------------------------------- #

class TestRecallIntentClassifier:
    @pytest.mark.parametrize('text', [
        'did I greet you today?',
        'Did I say hi this morning?',
        'have I ever talked to you about my dog',
        'do you remember when I asked about Melanie?',
        'remember when we talked yesterday',
        'did we discuss the weather earlier today',
        'was I friendly last week',
        'yesterday I think I asked something',
        '我有没有跟你打过招呼',
        '我是不是今天早上聊过',
        '你还记得那天我们说了什么',
        '还记得昨天我提到的事吗',
        '上次我们聊到什么',
        '今天早上我打过招呼了吗',
        '我跟你打过招呼',
    ])
    def test_positive_recall_phrases_match(self, text: str) -> None:
        assert is_recall_intent(text) is True

    @pytest.mark.parametrize('text', [
        'hi',
        'hello',
        'what is the weather today',
        "what's my favorite color",
        'tell me about Melanie',
        'how many children does Joanna have',
        'why is the sky blue',
        '为什么今天这么冷',
        '今天天气怎么样',  # no recall keyword
        '',
        '   ',
    ])
    def test_non_recall_inputs_rejected(self, text: str) -> None:
        assert is_recall_intent(text) is False

    @pytest.mark.parametrize('text', [
        # Negative override beats positive keyword: 'today' shows
        # up but 'what is' blocks the match.
        'what is on my schedule today',
        "what's on my agenda this morning",
        # 'did i' is positive but caller asked a fact
        # ('how many') so we let normal pipeline handle it.
        'how many times did I greet you',
    ])
    def test_negative_override_blocks_match(self, text: str) -> None:
        assert is_recall_intent(text) is False

    @pytest.mark.parametrize('text', [None, 1, 1.5, [], {}])
    def test_non_string_inputs_rejected(self, text) -> None:
        assert is_recall_intent(text) is False

    @pytest.mark.parametrize('text', [
        # The "What do you remember about me?" UI bug — substring
        # `do you remember` matched the recall keyword, so the fast
        # path short-circuited the brain and returned a generic
        # `Yes — N times. Most recently …` count template instead
        # of actual memory content. Leading `what` signals a
        # content request, so it must fall through to retrieval.
        'What do you remember about me?',
        'what do you remember about my favorite color',
        'what do you recall from yesterday',
        'tell me what you remember',
        # Other content-leading words. `did i / have i / was i`
        # are recall keywords, but the leading `who/where` makes
        # the question a content lookup, not yes/no.
        'who did i meet yesterday',
        'where did we meet earlier today',
        'list everything i told you yesterday',
        'show me my schedule from this morning',
        # Chinese content-questions previously misrouted because
        # `这周` / `今天早上` are recall keywords but the leading
        # `什么` / `谁` / `告诉` makes them content questions.
        '告诉我你还记得什么',
        '什么时候我们聊过这个',
        '谁在我们这周的对话里',
    ])
    def test_content_lead_word_blocks_recall_match(self, text: str) -> None:
        """Leading content word (what / who / where / tell / show /
        list / give / explain / 什么 / 谁 / 哪 / 告诉) signals
        a content lookup, NOT a yes/no or count-of-occurrences
        recall. interaction_recall must fall through so the brain
        retrieval pipeline can synthesize a real answer."""
        assert is_recall_intent(text) is False


# --------------------------------------------------------------------- #
# 2. query_event_log — pure file reader                                 #
# --------------------------------------------------------------------- #

def _write_event_line(
    fp,
    *,
    event_id: str,
    ts: float,
    text: str,
    md_type: str = 'interaction',
    interaction_type: str = 'greeting',
) -> None:
    e = {
        'event_id': event_id,
        'schema_version': 1,
        'scope': 'test',
        'ts': ts,
        'type': 'INGEST',
        'source': 'test',
        'idempotency_key': event_id,
        'content': {
            'text': text,
            'metadata': {
                'type': md_type,
                'interaction_type': interaction_type,
                'importance': 0.2,
                'timestamp': datetime.fromtimestamp(
                    ts, tz=timezone.utc,
                ).isoformat(),
            },
        },
    }
    fp.write(json.dumps(e) + '\n')


def _seed_events(tmp_path: Path) -> Path:
    events_root = tmp_path / 'events'
    events_root.mkdir(parents=True)
    f = events_root / 'events.jsonl'
    base = datetime(2026, 5, 8, 9, 0, 0, tzinfo=timezone.utc).timestamp()
    with f.open('w', encoding='utf-8') as fp:
        # 3 greetings spaced out
        _write_event_line(fp, event_id='g1', ts=base,
                          text='User: hi\nAssistant: Hi.')
        _write_event_line(fp, event_id='g2', ts=base + 3600,
                          text='User: hello\nAssistant: Hi.')
        _write_event_line(fp, event_id='g3', ts=base + 7200,
                          text='User: hey\nAssistant: Hi.')
        # 1 fact (different metadata.type)
        _write_event_line(
            fp, event_id='f1', ts=base + 9000,
            text='User: my color is blue\nAssistant: Got it.',
            md_type='fact', interaction_type=None,
        )
        # 1 conversation (legacy type)
        _write_event_line(
            fp, event_id='c1', ts=base + 10800,
            text='User: tell me\nAssistant: Sure.',
            md_type='conversation', interaction_type=None,
        )
    return events_root


class TestEventLogQuery:
    def test_default_filters_to_interaction_only(
        self, tmp_path: Path,
    ) -> None:
        events_root = _seed_events(tmp_path)
        hits = query_event_log(events_root)
        assert len(hits) == 3
        assert all(h.metadata.get('type') == 'interaction' for h in hits)

    def test_filter_by_interaction_type(self, tmp_path: Path) -> None:
        events_root = _seed_events(tmp_path)
        hits = query_event_log(
            events_root, interaction_type='greeting',
        )
        assert len(hits) == 3

        hits = query_event_log(
            events_root, interaction_type='nonexistent_type',
        )
        assert hits == []

    def test_filter_by_metadata_type_fact(self, tmp_path: Path) -> None:
        events_root = _seed_events(tmp_path)
        hits = query_event_log(
            events_root, metadata_type='fact', interaction_type=None,
        )
        assert len(hits) == 1
        assert hits[0].event_id == 'f1'

    def test_filter_by_time_range(self, tmp_path: Path) -> None:
        events_root = _seed_events(tmp_path)
        base = datetime(2026, 5, 8, 9, 0, 0, tzinfo=timezone.utc)
        # since=base+3000s catches g2 + g3 only
        hits = query_event_log(
            events_root, since=base + timedelta(seconds=3000),
        )
        ids = {h.event_id for h in hits}
        assert ids == {'g2', 'g3'}

    def test_filter_by_text_substring(self, tmp_path: Path) -> None:
        events_root = _seed_events(tmp_path)
        hits = query_event_log(events_root, text_substring='hello')
        assert len(hits) == 1
        assert hits[0].event_id == 'g2'

    def test_max_results_caps_returned(self, tmp_path: Path) -> None:
        events_root = _seed_events(tmp_path)
        hits = query_event_log(events_root, max_results=2)
        assert len(hits) == 2
        # Most-recent first (sort post-filter)
        assert hits[0].event_id == 'g3'
        assert hits[1].event_id == 'g2'

    def test_missing_scope_returns_empty(self, tmp_path: Path) -> None:
        # No events.jsonl at all
        hits = query_event_log(tmp_path / 'nonexistent')
        assert hits == []

    def test_malformed_lines_skipped(self, tmp_path: Path) -> None:
        events_root = tmp_path / 'events'
        events_root.mkdir(parents=True)
        f = events_root / 'events.jsonl'
        with f.open('w', encoding='utf-8') as fp:
            fp.write('not-json\n')
            _write_event_line(fp, event_id='g1', ts=1700000000.0,
                              text='User: hi\nAssistant: Hi.')
            fp.write('{"truncated": ...\n')  # also malformed
        hits = query_event_log(events_root)
        assert len(hits) == 1
        assert hits[0].event_id == 'g1'

    def test_query_hit_carries_locked_fields(
        self, tmp_path: Path,
    ) -> None:
        events_root = _seed_events(tmp_path)
        hits = query_event_log(events_root, max_results=1)
        h = hits[0]
        assert isinstance(h, QueryHit)
        assert h.event_id == 'g3'
        assert isinstance(h.emitted_at, datetime)
        assert h.scope == 'test'
        assert h.type == 'INGEST'
        assert h.metadata.get('type') == 'interaction'
        assert h.metadata.get('interaction_type') == 'greeting'
        assert h.text_excerpt.startswith('User: hey')


# --------------------------------------------------------------------- #
# 3. format_recall_response — deterministic templates                   #
# --------------------------------------------------------------------- #

def _make_hit(
    event_id: str, ts: float, text: str = 'User: hi\nAssistant: Hi.',
) -> QueryHit:
    return QueryHit(
        event_id=event_id,
        emitted_at=datetime.fromtimestamp(ts, tz=timezone.utc),
        scope='test',
        type='INGEST',
        metadata={'type': 'interaction', 'interaction_type': 'greeting'},
        text_excerpt=text[:120],
    )


class TestFormatRecallResponse:
    def test_zero_hits_english(self) -> None:
        r = format_recall_response('did I greet you today?', [])
        assert 'no record' in r.lower() or "don't have a record" in r.lower()

    def test_zero_hits_chinese(self) -> None:
        r = format_recall_response('我跟你打过招呼吗', [])
        assert '没有' in r and '记录' in r

    def test_one_hit_cites_date_and_time(self) -> None:
        h = _make_hit('g1', datetime(
            2026, 5, 7, 9, 42, tzinfo=timezone.utc,
        ).timestamp())
        r = format_recall_response('did I greet you?', [h])
        assert '2026-05-07' in r
        assert '09:42' in r

    def test_many_hits_cite_count_and_most_recent(self) -> None:
        h1 = _make_hit('g1', datetime(
            2026, 5, 6, 8, 0, tzinfo=timezone.utc,
        ).timestamp())
        h2 = _make_hit('g2', datetime(
            2026, 5, 7, 9, 42, tzinfo=timezone.utc,
        ).timestamp())
        h3 = _make_hit('g3', datetime(
            2026, 5, 8, 11, 15, tzinfo=timezone.utc,
        ).timestamp())
        r = format_recall_response('have I greeted you', [h1, h2, h3])
        assert '3' in r
        assert '2026-05-08' in r
        assert '11:15' in r
        # Most recent appears, not the earliest.
        assert '2026-05-06' not in r

    def test_response_is_deterministic(self) -> None:
        h = _make_hit('g1', 1700000000.0)
        a = format_recall_response('did I greet you?', [h])
        b = format_recall_response('did I greet you?', [h])
        assert a == b


# --------------------------------------------------------------------- #
# 4. build_recall_result — locked ProcessingResult shape                #
# --------------------------------------------------------------------- #

class TestBuildRecallResult:
    def test_locked_insights_shape(self) -> None:
        from src.coordination.brain_coordinator_refactored import ProcessingResult
        h = _make_hit('g1', 1700000000.0)
        r = build_recall_result(
            ProcessingResult=ProcessingResult,
            user_input='did I greet you?',
            hits=[h],
            started_at=10.0,
            ended_at=10.05,
        )
        assert isinstance(r, ProcessingResult)
        assert r.success is True
        assert r.memory_stored is False
        assert r.agents_involved == ['recall']
        assert r.insights['fast_path'] == INTERACTION_RECALL_TAG
        assert (
            r.insights['route_decision']['reasoning']
            == INTERACTION_RECALL_REASON
        )
        assert (
            r.insights['capability_decision']['source']
            == INTERACTION_RECALL_REASON
        )
        assert r.insights['capability_decision']['hit_count'] == 1
        assert r.insights['agent_dispatch'] == ['recall']

    def test_no_hits_response_is_no_record_template(self) -> None:
        from src.coordination.brain_coordinator_refactored import ProcessingResult
        r = build_recall_result(
            ProcessingResult=ProcessingResult,
            user_input='did I greet you yesterday?',
            hits=[],
            started_at=10.0, ended_at=10.0,
        )
        assert r.insights['capability_decision']['hit_count'] == 0
        assert 'information not available' not in r.response.lower()


# --------------------------------------------------------------------- #
# 5. Integration: seed greeting → recall returns its timestamp          #
# --------------------------------------------------------------------- #

class TestInteractionRecallIntegration:
    @pytest.mark.asyncio
    async def test_recall_after_seeded_greeting_bypasses_retrieval(
        self, monkeypatch,
    ) -> None:
        from src.coordination.brain_coordinator_refactored import (
            BrainInspiredCoordinator,
        )

        coord = BrainInspiredCoordinator()
        await coord.initialize()
        try:
            # Step 1: seed a greeting through the real pipeline so
            # an interaction event lands on events.jsonl.
            seed = await coord.process_user_input('hi')
            assert seed.insights.get('fast_path') == 'greeting'
            # Force flush of the bus so events.jsonl reader sees it.
            try:
                coord.event_bus.flush()
            except Exception:
                pass

            # Step 2: any retrieval entrypoint must NOT be called by
            # the recall path. Patch _analyze_query_features (the
            # impl-side gateway) to assert that.
            analyze = AsyncMock(side_effect=AssertionError(
                'recall must not enter retrieval impl'
            ))
            monkeypatch.setattr(
                coord, '_analyze_query_features', analyze,
            )

            # Step 3: issue a recall query.
            recall = await coord.process_user_input(
                'did I greet you earlier today?'
            )

            assert recall.success is True
            assert recall.insights.get('fast_path') == \
                INTERACTION_RECALL_TAG
            # The reply MUST NOT be the regularised fallback string.
            assert recall.response != 'Information not available.'
            assert 'no record' not in recall.response.lower()
            # At least one hit (the seeded greeting).
            assert recall.insights[
                'capability_decision'
            ]['hit_count'] >= 1
            # Plan markers locked.
            plan = coord.route_plan_log.read_all()[-1]
            assert plan.route_decision[
                'reasoning'
            ] == INTERACTION_RECALL_REASON
            assert plan.capability_decision[
                'source'
            ] == INTERACTION_RECALL_REASON
            assert plan.agent_dispatch == ['recall']
            analyze.assert_not_awaited()
        finally:
            await coord.stop()


# --------------------------------------------------------------------- #
# 6. Privacy — hit text not on the trace                                #
# --------------------------------------------------------------------- #

class TestPrivacy:
    @pytest.mark.asyncio
    async def test_trace_does_not_carry_hit_text(self) -> None:
        from src.coordination.brain_coordinator_refactored import (
            BrainInspiredCoordinator,
        )

        coord = BrainInspiredCoordinator()
        await coord.initialize()
        try:
            # Seed a uniquely-marked greeting so we can grep the
            # trace bytes for it.
            await coord.process_user_input('hi')
            try:
                coord.event_bus.flush()
            except Exception:
                pass
            # Recall query.
            await coord.process_user_input(
                'did I greet you earlier today?'
            )
            # Read the trace file bytes directly. The trace MUST
            # not embed the candidate excerpt — only ids +
            # timestamps. (The user-facing recall response itself
            # may quote a tiny excerpt; that's the response field
            # and doesn't go into the trace.)
            #
            # Per design §wiring: memories_retrieved is on the
            # ProcessingResult (for the UI) but NOT serialised
            # into trace. ExecutionTrace doesn't carry
            # memories_retrieved by schema, so this is enforced
            # already; we still pin it via a byte-grep so any
            # future schema change breaks loudly.
            trace_root = coord.trace_log.root
            hit = False
            for f in trace_root.rglob('traces.jsonl'):
                txt = f.read_text(encoding='utf-8')
                if 'User: hi' in txt:
                    hit = True
                    break
            # The user_input field on the trace IS the raw query
            # string. The greeting reply text could legitimately
            # appear there if it overlaps. So we only assert the
            # hit excerpt's "User: hi\nAssistant: ..." composite
            # form is NOT on the trace (that's what the recall
            # path emits).
            assert not hit, (
                'recall trace must not embed the joined hit excerpt'
            )
        finally:
            await coord.stop()


# --------------------------------------------------------------------- #
# 7. Replay stability — same input, same response                       #
# --------------------------------------------------------------------- #

class TestReplayStability:
    def test_deterministic_response_from_same_hits(self) -> None:
        h = _make_hit('g1', 1700000000.0)
        a = format_recall_response('did I greet you?', [h])
        b = format_recall_response('did I greet you?', [h])
        assert a == b

    def test_classifier_deterministic(self) -> None:
        for q in ('did I greet you', '我跟你打过招呼', 'what is X'):
            assert is_recall_intent(q) == is_recall_intent(q)
