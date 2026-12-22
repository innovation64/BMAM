"""Agent LLM calls send exactly one system message, first: Qwen3-style templates 400 on a second one."""

from src.agents.base import BrainAgent


class _Agent(BrainAgent):
    async def process_message(self, message):
        return {}


def test_context_goes_into_the_single_leading_system_message():
    a = _Agent("hippocampus", "hippocampus", "You consolidate memories.")
    msgs = a._build_messages("summarise", {"episode": "tea at 10am"})
    assert [m["role"] for m in msgs] == ["system", "user"]
    assert msgs[0]["content"].startswith("You consolidate memories.")
    assert "tea at 10am" in msgs[0]["content"]


def test_no_context_keeps_the_plain_system_prompt():
    msgs = _Agent("x", "x", "S")._build_messages("p")
    assert msgs == [{"role": "system", "content": "S"}, {"role": "user", "content": "p"}]
