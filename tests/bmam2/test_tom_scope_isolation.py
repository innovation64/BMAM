"""ToM mental models must not cross tenant scopes (owner's private worries never reach a guest scope)."""
from src.agents.brain_regions import theory_of_mind_agent as tom_mod
from src.api import tenant_scope


def test_mental_model_is_per_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("BMAM_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(tom_mod, "_tom_agents", {})
    scope = {"v": "alice"}
    monkeypatch.setattr(tenant_scope, "current_scope_id", lambda: scope["v"])

    tom_mod.get_theory_of_mind_agent().record_mental_model_entry("小明", "fear", "私事：体检结果")
    scope["v"] = "people"
    assert tom_mod.get_theory_of_mind_agent().get_mental_model("小明") == []
    assert (tmp_path / "alice" / "tom_state.json").exists()
    assert not (tmp_path / "people" / "tom_state.json").exists()

    # reload from disk: the owner's entry comes back only in the owner's scope
    monkeypatch.setattr(tom_mod, "_tom_agents", {})
    scope["v"] = "alice"
    assert [e.content for e in tom_mod.get_theory_of_mind_agent().get_mental_model("小明")] == ["私事：体检结果"]
