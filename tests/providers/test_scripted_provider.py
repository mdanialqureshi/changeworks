"""The scripted provider is core's ScriptedModel, re-exported (§4)."""

from changeworks.core.harness import model as core
from changeworks.core.harness.prompt import build_request
from changeworks.providers import scripted
from changeworks.providers.scripted import ScriptedProvider
from changeworks.state.runs import Usage


def test_the_core_names_are_re_exported_unchanged():
    assert scripted.ScriptedModel is core.ScriptedModel
    assert scripted.ScriptExhausted is core.ScriptExhausted
    assert scripted.load_turns is core.load_turns


def test_the_provider_package_exports_every_provider():
    from changeworks import providers

    for name in ("AnthropicModel", "ScriptedModel", "ScriptedProvider"):
        assert hasattr(providers, name)


def test_a_scripted_provider_loads_a_script_and_costs_nothing(tmp_path):
    script = tmp_path / "turns.jsonl"
    script.write_text(
        '{"text": "Reading.", "calls": [{"id": "c1", "name": "read_file",'
        ' "args": {"path": "a.py"}}]}\n\n{"text": "Done."}\n',
        encoding="utf-8",
    )
    model = ScriptedProvider.from_file(script)
    request = build_request("", [{"role": "user", "content": "go"}])
    assert model.complete(request).calls[0].name == "read_file"
    assert model.complete(request).text == "Done."
    assert model.usage == Usage()
    assert isinstance(model, core.ScriptedModel)
