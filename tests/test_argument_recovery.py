from types import SimpleNamespace

import pytest

from src import analyze_pipeline, tasks


def test_argument_json_retries_malformed_response():
    responses = iter(['{"variable":{"name()"":"bad quote"}}',
                      '```json\n{"variable":{"name()":"computed value"}}\n```'])
    prompts = []

    def ask(prompt):
        prompts.append(prompt)
        return next(responses)

    args, raw = analyze_pipeline.ask_for_static_json("prompt", "source", ["variable"], ask=ask)
    assert args == {"variable": "name()"}
    assert raw == {"variable": {"name()": "computed value"}}
    assert len(prompts) == 2
    assert prompts[0] == "prompt\nsource"
    assert "escaped quotes" in prompts[1]


def test_argument_json_leaves_unrecoverable_response_as_error():
    prompts = []

    def ask(prompt):
        prompts.append(prompt)
        return '{"variable":[]}'

    with pytest.raises(analyze_pipeline.InvalidArgumentResponse):
        analyze_pipeline.ask_for_static_json("prompt", "source", ["variable"], ask=ask)
    assert len(prompts) == 3


def test_description_rejection_preserves_candidate_and_caller_results(tmp_path):
    path = str(tmp_path / "Fixture.sol")
    (tmp_path / "Fixture.sol").write_text("candidate\ncaller\n")
    rule = {
        "name": "fixture",
        "static": {
            "format": "json",
            "prompt": "prompt",
            "output_keys": ["variable"],
            "rule": {"name": "fixture", "args": ["variable"]},
            "validate_description": {"variable": [["value"]]},
        },
    }
    caller = "!!!".join((path, "Fixture", "caller"))
    cases = {path: {"Fixture": {"candidate": {caller: {"data": [rule]}}}}}
    graph = SimpleNamespace(get_function_detail=lambda *args: {"loc": {"start": "1:1", "end": "1:1"}})
    responses = {
        "candidate": '{"variable":{"a":"count"}}',
        "caller": '{"variable":{"b":"computed value"}}',
    }
    checked, events, errors = [], [], []

    def check(checker, args, name, *unused, **kwargs):
        checked.append((checker, args, name))
        return True

    findings = tasks.confirm_findings(
        cases, graph, {"rules_types_for_static": set()}, None,
        ask=lambda *a, **kw: responses[kw["subject"]],
        on_error=lambda *a: errors.append(a),
        on_event=lambda stage, unit, **kw: events.append((stage, kw)),
        run_static_check=check,
    )
    assert not errors
    assert checked == [("fixture", ["b"], "caller")]
    assert findings[path]["Fixture"]["candidate"][caller]["fixture"]["StaticAnalysis"] is True
    assert ("arguments", dict(rule_id="fixture", subject="candidate",
                             outcome="rejected", reason="validate_description")) in events

    responses["caller"] = responses["candidate"]
    findings = tasks.confirm_findings(
        cases, graph, {"rules_types_for_static": set()}, None,
        ask=lambda *a, **kw: responses[kw["subject"]],
        on_error=lambda *a: errors.append(a),
        on_event=lambda stage, unit, **kw: events.append((stage, kw)),
        run_static_check=check,
    )
    assert not errors
    assert len(checked) == 1
    assert findings[path]["Fixture"]["candidate"][caller]["fixture"]["StaticAnalysis"] is False
    assert ("arguments", dict(rule_id="fixture", subject="caller",
                             outcome="rejected", reason="validate_description")) in events
