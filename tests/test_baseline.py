import importlib.util
import json
import os
import sys
import threading
import time
from collections import Counter
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from types import SimpleNamespace as Obj

import pytest
from pydantic import ValidationError

from src.baseline import dataset, detection, metrics, oauth, reporting, runner, scar
from src.baseline.common import Invalid, digest, read, under, write
from src.baseline.journal import read_journal

SOURCE = """// contract A {}
contract A {
    string constant name = "}";
    /* } */
    function demo() public {}
}
contract Other {}
"""
TEXT = dict(
    title="Editorial",
    description="Description",
    impact="Possible impact",
    mitigation="Advice",
)


def job(key, root):
    return dataset.DatasetJob(
        key,
        root,
        {"A.sol": digest(SOURCE.encode())},
        {"A.sol": SOURCE},
        {"archive_sha256": "archive"},
    )


def native(count=1):
    return dict(
        success=True,
        results=[
            dict(
                code="first-deposit",
                title=str(i),
                severity="HIGH",
                description="Description",
                recommendation="Advice",
                affectedFiles=[
                    dict(
                        filePath="A.sol",
                        contract="A",
                        function="demo",
                        range={"start": {"line": 5}, "end": {"line": 5}},
                    )
                ],
            )
            for i in range(count)
        ],
    )


def event(text=None, status="completed", usage=None):
    return Obj(
        type="response." + status,
        response=Obj(id="r", status=status, output_text=text, usage=usage, error=None),
    )


class Provider:
    def __init__(self, create):
        self.responses = Obj(create=create)

    def get_client(self):
        return self


def test_manifest_and_scope(tmp_path):
    path = tmp_path / "dataset/scar/ground_truth_targets.json"
    row = dict(repo_id="a", repo_root="candidate-repos/a", target_contracts=["secret"])
    write(path, dict(repo_count=1, repos=[row]))
    expected = dataset.select(tmp_path)
    row["target_contracts"] = []
    write(path, dict(repo_count=1, repos=[row]))
    assert dataset.select(tmp_path) == expected == {"a": "candidate-repos/a"}
    for ids in (["b"], ["a", "a"]):
        with pytest.raises(Invalid):
            dataset.select(tmp_path, ids)
    write(path, dict(repo_count=2, repos=[row, row]))
    with pytest.raises(Invalid):
        dataset.select(tmp_path)
    for name in ("/abs", "../unsafe", "x/../y", "a//b", ""):
        with pytest.raises(Invalid):
            under(tmp_path, name)
    for name in (
        "src/test/Mock.sol",
        "src/Live.sol",
        "src/Fake.t.sol",
        "src/Deep/Nested.sol",
    ):
        file = tmp_path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(SOURCE)
    (tmp_path / "src/link.sol").symlink_to(tmp_path / "src/Live.sol")
    assert dataset.validate_scope(tmp_path, dict(include_paths=["src/"])) == {
        "src/Live.sol",
        "src/Deep/Nested.sol",
    }
    assert dataset.validate_scope(
        tmp_path, dict(include_paths=["src/test/Mock.sol"])
    ) == {"src/test/Mock.sol"}
    for entries in (
        [],
        ["src/link.sol"],
        ["src/test/"],
        ["src/Fake.t.sol"],
        ["../"],
        ["src/", "src/"],
    ):
        with pytest.raises(Invalid):
            dataset.validate_scope(tmp_path, dict(include_paths=entries))


def test_archive_identity(tmp_path):
    archive = tmp_path / "archive.json"
    write(
        archive,
        dict(
            working_dir="/work/example/source/src",
            source_content={"/work/example/source/src/A.sol": SOURCE},
        ),
    )
    inventory = {"src/A.sol": digest(SOURCE.encode())}
    assert dataset.archive_sources(archive, "src", inventory) == {"src/A.sol": SOURCE}
    for invalid in ({"src/B.sol": "bad"}, {"src/A.sol": "bad"}):
        with pytest.raises(Invalid):
            dataset.archive_sources(archive, "src", invalid)


def test_payload(tmp_path):
    data = native()
    locs = data["results"][0]["affectedFiles"]
    locs.extend(
        [
            locs[0],
            dict(
                filePath="A.sol",
                contract="Other",
                function="demo",
                range={"start": {"line": None}, "end": {"line": None}},
            ),
        ]
    )
    item = job("a", tmp_path)
    row = reporting.normalize(item, data)["results"][0]
    payload = reporting.payload(item, row)
    assert set(payload["finding"]) == {
        "title",
        "description",
        "recommendation",
        "affectedFiles",
    }
    assert len(payload["contracts"]) == 2
    contract = payload["contracts"][0]
    assert (contract["start_line"], contract["end_line"]) == (2, 6)
    assert "Other" not in contract["source"]
    assert len(reporting.templates()[0]) == 7
    with pytest.raises(Invalid):
        reporting.contract_source(SOURCE + SOURCE, "A")
    for kwargs in ({"extra": "x"}, {"title": " "}, {"mitigation": 2}):
        with pytest.raises(ValidationError):
            reporting.Rewrite.model_validate(TEXT | kwargs)


@pytest.mark.parametrize("start,end", [(0, 3), (4, None), (3, 1), (True, 4), (1, 100)])
def test_ranges(tmp_path, start, end):
    data = native()
    data["results"][0]["affectedFiles"][0]["range"] = {
        "start": {"line": start},
        "end": {"line": end},
    }
    with pytest.raises(Invalid):
        reporting.normalize(job("a", tmp_path), data)


def test_sidecar_and_pair(tmp_path):
    item = job("a", tmp_path)
    data = native(2)
    del data["results"][0]["affectedFiles"][0]["contract"]
    with pytest.raises(Invalid):
        reporting.normalize(item, data)
    rows = reporting.normalize(item, data, [[dict(contract="A", function="demo")]] * 2)[
        "results"
    ]
    schema = Obj(model_validate=lambda _: None)
    cases = {
        v: reporting.assemble(
            "a", v, "m", rows, [reporting.Rewrite(**TEXT)] * 2, schema
        )
        for v in reporting.VARIANTS
    }
    reporting.validate_pair("a", "m", rows, cases, schema)
    b = cases["llm"]["predictions"]
    b[1]["finding_id"] = b[0]["finding_id"]
    with pytest.raises(Invalid):
        reporting.validate_pair("a", "m", rows, cases, schema)
    b.pop()
    with pytest.raises(Invalid):
        reporting.validate_pair("a", "m", rows, cases, schema)


def test_upstream_report_handoff(tmp_path, monkeypatch):
    """Run the actual serializer against already-confirmed fixture results."""
    callgraph = ModuleType("antlr4helper.callgraph")
    callgraph.CallGraph = object
    rich = ModuleType("rich")
    rich.get_console = lambda: Obj(print=lambda table: None)
    table = ModuleType("rich.table")
    table.Table = lambda *args, **kwargs: Obj(add_row=lambda *row: None)
    for module in (callgraph, rich, table):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    spec = importlib.util.spec_from_file_location(
        "gptscan_output_fixture", Path(__file__).parents[1] / "src/utils.py"
    )
    serializer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(serializer)

    original = tmp_path / "upstream"
    original.mkdir()
    source_file = original / "A.sol"
    source_file.write_text(SOURCE)
    reported = {"StaticAnalysis": True}
    data = {
        str(source_file): {
            "A": {
                "demo": {
                    "__ONLY_FUNCTION__": {"wrong-order-interest": reported},
                    f"{source_file}!!!Other!!!example": {"first-deposit": reported},
                }
            }
        }
    }
    lines = {"demo": "5:1", "example": "7:1"}
    graph = Obj(
        get_function_detail=lambda file, contract, function: {
            "loc": {"start": lines[function], "end": lines[function]}
        }
    )
    rules = [
        {
            "name": name,
            "output": {
                "title": "Example: fixture",
                "description": "Text",
                "recommendation": "Advice",
            },
        }
        for name in ("first-deposit", "wrong-order-interest")
    ]
    default_report = serializer.convert_output(data, rules, graph, str(original))
    portable_report = serializer.convert_output(
        data, rules, graph, str(original), include_report_locations=True
    )
    assert default_report["results"][0]["affectedFiles"][0] == {
        "filePath": str(source_file),
        "range": {"start": {"line": 5}, "end": {"line": 5}},
        "highlights": [],
    }
    assert [row["code"] for row in portable_report["results"]] == [
        row["code"] for row in default_report["results"]
    ]
    expected_job = job("repo", tmp_path / "another-checkout")
    portable_report.update(repo_id=expected_job.repo_id, archive_sha256="archive")
    impacts, _ = reporting.templates()
    detection.validate_report(expected_job, portable_report, impacts)
    report = reporting.normalize(expected_job, portable_report)
    affected = report["results"][1]["affectedFiles"]
    assert [
        (loc["filePath"], loc["contract"], loc["function"]) for loc in affected
    ] == [
        ("A.sol", "A", "demo"),
        ("A.sol", "Other", "example"),
    ]
    portable_report["results"][1]["affectedFiles"][0]["source_sha256"] = "stale"
    with pytest.raises(Invalid, match="source hash mismatch"):
        detection.validate_report(expected_job, portable_report, impacts)


def test_detection_scope_keeps_caller_context(tmp_path, monkeypatch):
    pytest.importorskip("antlr4")
    from src import analyze_pipeline

    candidate, caller = (str(tmp_path / name) for name in ("A.sol", "B.sol"))
    Path(candidate).write_text("function reflect() internal {\n    return;\n}\n")
    Path(caller).write_text("function reflectCaller() public {\n    reflect();\n}\n")
    target = (candidate, "A", "reflect")
    context = (caller, "B", "reflectCaller")

    def detail(function, visibility):
        return {
            "name": function,
            "visibility": visibility,
            "loc": {"start": "1:1", "end": "3:1"},
        }

    functions = {
        target: detail("reflect", "internal"),
        context: detail("reflectCaller", "public"),
    }
    graph = Obj(
        files={
            file: {"subcontracts": [{"name": contract, "functions": [data]}]}
            for (file, contract, _), data in functions.items()
        },
        get_callers=lambda function: [context] if function == "reflect" else [],
        get_function_detail=lambda *unit: functions.get(unit),
    )
    monkeypatch.setattr(analyze_pipeline, "CallGraph", lambda *a, **kw: graph)
    calls = []

    def ask(prompt, stage, unit):
        calls.append((stage, unit))
        if len(unit) == 6:
            assert "reflectCaller" in prompt
        return '{"1": "Yes"}' if stage == "scenario" else "Yes"

    rules = [{"name": "fixture", "functions": ["reflect"], "property": ["one", "two"]}]
    result, _, meta = analyze_pipeline.ask_whether_has_vul_with_scenario_v9(
        str(tmp_path),
        rules,
        eligible={candidate},
        ask=ask,
        workers=3,
    )
    assert meta["candidate_functions"] == 1
    assert set(result) == {candidate}
    assert "!!!".join(context) in result[candidate]["A"]["reflect"]
    assert calls == [
        ("scenario", target),
        ("property", target),
        ("scenario", target + context),
        ("property", target + context),
    ]


def test_detection_journal_links_candidate_to_finding(tmp_path, monkeypatch):
    pytest.importorskip("antlr4")
    from src import analyze_pipeline, static_check

    source = "contract A {\nfunction demo(uint256 v) public pure returns (uint256) {\nreturn v;\n}\n}\n"
    archive = tmp_path / "archive.json"
    archive.write_text("synthetic")
    scan_job = replace(
        job("repo0", tmp_path),
        sources={"A.sol": source},
        inventory={"A.sol": digest(source.encode())},
        archive=archive,
        eligible=frozenset({"A.sol"}),
        provenance={"archive_sha256": digest(archive.read_bytes())},
    )
    detail = {
        "name": "demo",
        "visibility": "public",
        "loc": {"start": "2:1", "end": "4:1"},
    }
    monkeypatch.setattr(
        analyze_pipeline,
        "CallGraph",
        lambda root, **kwargs: Obj(
            files={
                str(Path(root) / "A.sol"): {
                    "subcontracts": [{"name": "A", "functions": [detail]}]
                }
            },
            get_callers=lambda _: [],
            get_function_detail=lambda *_: detail,
        ),
    )
    rule = {
        "name": "first-deposit",
        "functions": ["demo"],
        "property": ["first", "second"],
        "static": {
            "prompt": "Extract a value",
            "format": "json",
            "output_keys": ["value"],
            "rule": {"name": "fixture", "args": ["value"]},
        },
        "output": {
            "title": "Fixture",
            "description": "Fixture",
            "recommendation": "Fixture",
        },
    }
    monkeypatch.setattr(detection.reporting, "RULES", ["FirstDeposit"])
    monkeypatch.setattr(detection.yaml, "safe_load", lambda _: rule)
    monkeypatch.setattr(detection, "load_falcon", lambda _: None)

    def check(name, args, *_, emit_table):
        assert (name, args) == ("fixture", ["v"])
        assert not emit_table
        return True

    monkeypatch.setattr(static_check, "run_static_check", check)
    responses = iter(['{"1":"Yes"}', "Yes", '{"value":{"v":"defined input"}}'])
    reporter = oauth.Reporter(Provider(lambda **_: [event(next(responses))]), "fixture")
    out = tmp_path / "out"
    session = out / "sessions/initial"
    report, trace, marker = detection.run(
        scan_job, out, session, reporter, {"first-deposit": "impact"}, True,
        backend="falcon",
    )
    assert trace["status"] == "completed", trace
    assert len(report["results"]) == 1
    rows, torn = read_journal(out / marker["trace"])
    assert not torn
    candidate = [row for row in rows if "candidate_id" in row]
    assert len({row["candidate_id"] for row in candidate}) == 1
    assert [row["candidate_seq"] for row in candidate] == list(
        range(1, len(candidate) + 1)
    )
    assert candidate[0]["candidate"]["file"] == "A.sol"
    requests = [row for row in candidate if row["event"] == "request"]
    assert [row["stage"] for row in requests] == ["scenario", "property", "arguments"]
    assert requests[0]["questions"] == {"1": "first-deposit"}
    assert requests[1]["rule_id"] == "first-deposit"
    assert all(
        (out / "prompts" / f"{row['prompt_sha256']}.txt").is_file() for row in requests
    )
    assert any(row.get("checker_args") == ["v"] for row in candidate)
    assert any(row.get("outcome") == "accepted" for row in candidate)
    assert candidate[-1]["finding_id"] == "GPTSCAN-0001"


def test_stream_and_token_coverage():
    delta = Obj(type="response.output_text.delta", delta="partial")
    items = iter(
        [
            [delta],
            [event("{}", usage={"total_tokens": 7})],
            [event(status="incomplete")],
            [event(json.dumps(TEXT))],
            [Obj(type="error", code="insufficient_quota")],
        ]
    )
    adapter = oauth.Reporter(Provider(lambda **kw: next(items)), "m")
    rows = [adapter.rewrite({}) for _ in range(6)]
    assert [r["status"] for r in rows] == ["failed"] * 3 + [
        "completed",
        "failed",
        "failed",
    ]
    assert rows[0]["response"] == "partial"
    assert rows[3]["telemetry"]["first_byte_seconds"] is None
    assert rows[3]["telemetry"]["first_text_seconds"] is not None
    assert rows[-1]["error"] == "insufficient_quota" and not rows[-1]["request_sent"]
    counts = metrics.totals(rows)
    assert (
        counts["llm_calls"],
        counts["failed_calls"],
        counts["requests_without_usage"],
    ) == (5, 4, 4)
    assert counts["known_subtotal"]["total_tokens"] == 7
    assert counts["known_subtotal"]["input_tokens"] is None


def test_credential_latch():
    class OAuthCredentialError(Exception):
        pass

    def fail():
        raise OAuthCredentialError("do not persist this")

    reporter = oauth.Reporter(Obj(get_client=fail), "m")
    for _ in range(2):
        result = reporter.rewrite({})
        assert not result["request_sent"] and result["error"] == "OAuthCredentialError"
        assert "persist" not in str(result)


def test_timing_and_usage():
    calls = [
        dict(
            request_sent=True,
            status="completed",
            request_duration_seconds=t,
            usage=dict(
                total_tokens=10,
                input_tokens=8,
                output_tokens=2,
                input_tokens_details={"cached_tokens": 5},
                output_tokens_details={"reasoning_tokens": 1},
            ),
        )
        for t in [12, 8, 15]
    ]
    done = dict(status="completed", seconds=15)
    state = dict(
        requests=calls,
        preparation_seconds=1,
        template=done,
        llm=done,
        detection=dict(
            detection_seconds=7, requests=[calls[0] | {"usage": {"total_tokens": 100}}]
        ),
    )
    result = metrics.summarize({"a": state}, 15)
    assert result["wall_clock_seconds"] == 15
    assert result["llm_reporting_usage"]["cumulative_request_seconds"] == 35
    assert (
        result["repositories"]["a"]["template_usage"]["known_subtotal"]["total_tokens"]
        == 100
    )
    assert (
        result["repositories"]["a"]["llm_usage"]["known_subtotal"]["total_tokens"]
        == 130
    )
    assert result["total_consumed_usage"]["known_subtotal"]["total_tokens"] == 130
    assert result["active_result_usage"]["known_subtotal"]["total_tokens"] == 130


@pytest.fixture
def setup(tmp_path, monkeypatch):
    def make(count=2, repo_count=1):
        checkout = tmp_path / "scar"
        out = tmp_path / "out"
        rows, reports = [], {}
        for i in range(repo_count):
            key = f"repo{i}"
            rows.append(dict(repo_id=key, repo_root=f"candidate-repos/{key}"))
            write(
                checkout / scar.TRUTH / f"{key}.json", {"test": "Ground truth secret"}
            )
            report = native(count)
            for row in report["results"]:
                row["title"] = key + "-" + row["title"]
            report.update(repo_id=key, archive_sha256="archive")
            for finding in report["results"]:
                for location in finding["affectedFiles"]:
                    location["source_sha256"] = digest(SOURCE.encode())
            reports[key] = report
        write(
            checkout / "dataset/scar/ground_truth_targets.json",
            dict(repo_count=len(rows), repos=rows),
        )
        monkeypatch.setattr(scar, "snapshot", nullcontext)
        monkeypatch.setattr(
            scar, "prediction_model", lambda root: Obj(model_validate=lambda x: None)
        )
        monkeypatch.setattr(
            dataset, "prepare", lambda checkout, snapshot, key, name: job(key, tmp_path)
        )
        fake = Obj(
            calls=[], evaluations=[], fail=set(), judge_fail=set(), detections=[],
            detection_backends=[],
        )

        def scan(job, request, on_error, on_event, *, backend):
            fake.detections.append(job.repo_id)
            fake.detection_backends.append(backend)
            return reports[job.repo_id], count

        monkeypatch.setattr(detection, "scan", scan)

        def create(**kwargs):
            assert (
                kwargs["stream"]
                and not kwargs["store"]
                and kwargs["text"]["format"]["strict"]
            )
            payload = kwargs["input"][0]["content"]
            assert "Ground truth secret" not in payload and "finding_id" not in payload
            key = json.loads(payload)["finding"]["title"]
            fake.calls.append(key)
            if key in fake.fail:
                return [event(status="incomplete", usage=dict(total_tokens=5))]
            return [
                event(json.dumps(TEXT | {"title": key}), usage=dict(total_tokens=10))
            ]

        fake.provider = Provider(create)
        monkeypatch.setattr(scar, "provider", lambda *args: fake.provider)

        def judge(source, predictions, stage, selection, model, credential):
            variant = predictions.parent.name
            assert (out / "run_summary.json").exists()
            assert {path.stem for path in predictions.iterdir()} == set(selection)
            assert all(
                read(path)["repo_id"] == path.stem for path in predictions.iterdir()
            )
            fake.evaluations.append(variant)
            time.sleep(0.005)
            if variant in fake.judge_fail:
                raise RuntimeError("private")
            write(
                stage / "report.json",
                dict(
                    report_version="0.2",
                    corpus_metrics={"score": 0},
                    repositories=[{"repo_id": k} for k in selection],
                ),
            )
            write(stage / "judge_artifact.json", dict(usage={"total_tokens": 9999}))
            write(stage / "manifest.json", {})
            (stage / "report.md").write_text("ok")

        monkeypatch.setattr(scar, "evaluate", judge)
        fake.run = lambda **opts: runner.run(scar_dir=checkout, output_dir=out, **opts)
        fake.out = out
        fake.reports = reports
        return fake

    return make


def test_cli_progress_and_failure_summaries(setup, monkeypatch, capsys):
    fake = setup(1, 3)
    fake.fail.add("repo0-0")
    fake.reports["repo1"]["success"] = False
    prepare = dataset.prepare

    def prepare_with_missing_archive(checkout, snapshot, key, name):
        if key == "repo2":
            raise Invalid("missing archive")
        return prepare(checkout, snapshot, key, name)

    monkeypatch.setattr(dataset, "prepare", prepare_with_missing_archive)
    command = [
        "runner", "--scar-dir", str(fake.out.with_name("scar")),
        "--output-dir", str(fake.out),
    ]
    monkeypatch.setattr(sys, "argv", command)
    assert runner.main() == 1
    captured = capsys.readouterr()
    assert captured.out == "needs_recovery\n"
    for line in (
        "Preparation | 2 repos ready, 1 failed",
        "Detection | 2/2 repos finished, 1 need recovery",
        "Reporting | 1/1 repos finished, 1 need recovery",
        "Evaluation | skipped",
        "Preparation failed (repo2): missing archive",
        "Detection failed (repo1):",
        "Reporting failed (repo0, llm):",
        "run_status.json",
    ):
        assert line in captured.err
    assert "\r" not in captured.err
    status = read(fake.out / "run_status.json")
    trace = fake.out / status["repos"]["repo1"]["detection_checkpoint"]["trace"]
    assert read_journal(trace)[0][-1]["status"] == "failed"
    assert not list(fake.out.parent.rglob("*.console.log"))

    fake.fail.clear()
    fake.reports["repo1"]["success"] = True
    monkeypatch.setattr(dataset, "prepare", prepare)
    monkeypatch.setattr(sys, "argv", command + ["--mode", "recovery"])
    assert runner.main() == 0
    captured = capsys.readouterr()
    assert captured.out == "completed\n"
    assert "Evaluation | template completed, llm completed" in captured.err
    assert "failed (" not in captured.err
    assert Counter(fake.detections) == {"repo0": 1, "repo1": 2, "repo2": 1}


def test_recovery(setup):
    fake = setup()
    fake.fail.add("repo0-1")
    assert fake.run()["status"] == "needs_recovery"
    assert read(fake.out / "provenance.json")["config"]["static_backend"] == "slither"
    assert fake.detection_backends == ["slither"]
    assert not fake.evaluations
    assert not (
        fake.out / "sessions/initial/reporting/llm/predictions/repo0.json"
    ).exists()
    before = (
        fake.out / "sessions/initial/reporting/template/predictions/repo0.json"
    ).read_bytes()
    fake.fail.clear()
    fake.judge_fail.add("llm")
    first_recovery = fake.run(mode="recovery")
    assert first_recovery["status"] == "needs_recovery"
    assert fake.evaluations == ["template", "llm"]
    assert (
        fake.out / "sessions/initial/reporting/template/predictions/repo0.json"
    ).read_bytes() == before
    assert Counter(fake.calls) == {"repo0-0": 1, "repo0-1": 2}
    summary = read(fake.out / "run_summary.json")
    assert summary["total_consumed_usage"]["known_subtotal"]["total_tokens"] == 25
    assert summary["active_result_usage"]["known_subtotal"]["total_tokens"] == 20
    fake.judge_fail.clear()
    final = fake.run(mode="recovery")
    assert final["status"] == "completed"
    assert fake.evaluations == ["template", "llm", "llm"]
    assert final["evaluation"]["template"] == first_recovery["evaluation"]["template"]
    assert (
        final["evaluation"]["llm"]["session"]
        != final["evaluation"]["template"]["session"]
    )
    for variant, item in final["evaluation"].items():
        assert item["report"] == f"evaluation/{variant}/{item['session']}/report.json"
        assert (fake.out / item["report"]).is_file()
    judge_session = fake.out / "sessions" / final["evaluation"]["llm"]["session"]
    assert {path.name for path in judge_session.iterdir()} == {"session.json"}
    assert len(fake.calls) == 3
    assert read(fake.out / "run_summary.json") == summary
    assert "9999" not in str(summary["total_consumed_usage"]["known_subtotal"])
    with pytest.raises(Invalid):
        fake.run(mode="recovery", model="changed")
    assert fake.detections == ["repo0"]


def test_empty_and_failed_are_distinct(setup):
    fake = setup(0, 2)
    fake.reports["repo1"]["success"] = False
    result = fake.run(static_backend="falcon")
    assert result["repos"]["repo1"]["status"] == "failed"
    assert read(fake.out / "provenance.json")["config"]["static_backend"] == "falcon"
    assert (
        read(fake.out / "sessions/initial/reporting/llm/predictions/repo0.json")[
            "predictions"
        ]
        == []
    )
    assert not fake.calls and not fake.evaluations
    fake.reports["repo1"]["success"] = True
    with pytest.raises(Invalid, match="configuration changed"):
        fake.run(mode="recovery", static_backend="slither")
    recovered = fake.run(mode="recovery", repo_ids=["repo1"])
    assert recovered["status"] == "completed"
    assert (
        recovered["repos"]["repo0"]["llm"]["prediction"]
        == "sessions/initial/reporting/llm/predictions/repo0.json"
    )
    assert recovered["repos"]["repo1"]["llm"]["prediction"].split("/")[1] != "initial"
    assert not fake.calls
    assert fake.detection_backends == ["falcon"] * 3


def test_parallel_order_and_limits(setup):
    fake = setup(4, 5)
    gate = threading.Barrier(12, timeout=5)
    lock = threading.Lock()
    active = Counter()
    peak = []
    create = fake.provider.responses.create

    def delayed(**kwargs):
        key = json.loads(kwargs["input"][0]["content"])["finding"]["title"]
        repo, index = key.split("-")
        with lock:
            active[repo] += 1
            peak.append(
                (
                    sum(active.values()),
                    max(active.values()),
                    sum(n > 0 for n in active.values()),
                )
            )
            first = len(peak) <= 12
        if first:
            gate.wait()
        time.sleep(0.002 * (4 - int(index)))
        with lock:
            active[repo] -= 1
        return create(**kwargs)

    fake.provider.responses.create = delayed
    assert fake.run()["status"] == "completed"
    assert tuple(map(max, zip(*peak))) == (12, 3, 4)
    for i in range(5):
        case = read(
            fake.out / f"sessions/initial/reporting/llm/predictions/repo{i}.json"
        )
        assert [row["title"] for row in case["predictions"]] == [
            f"repo{i}-{n}" for n in range(4)
        ]


def test_pinned_scar_offline(tmp_path, monkeypatch):
    """Validate pinned archive metadata and run both real Judges with empty predictions."""
    checkout = os.environ.get("GPTSCAN_TEST_SCAR_DIR")
    if not checkout:
        pytest.skip("set GPTSCAN_TEST_SCAR_DIR for pinned SCAR integration")
    selection = dataset.select(Path(checkout))

    def scan(job, request, on_error, on_event, *, backend):
        return (
            native(0)
            | dict(
                repo_id=job.repo_id, archive_sha256=job.provenance["archive_sha256"]
            ),
            0,
        )

    monkeypatch.setattr(detection, "scan", scan)
    result = runner.run(
        scar_dir=checkout,
        output_dir=tmp_path / "out",
        oauth_credential_file=tmp_path / "unused.json",
    )
    assert result["status"] == "completed", result["repos"]
    assert set(result["repos"]) == selection.keys()
    assert set(result["evaluation"]) == set(reporting.VARIANTS)


def test_corrupt_trace_is_not_reused(setup):
    fake = setup()
    fake.fail.add("repo0-1")
    assert fake.run()["status"] == "needs_recovery"
    path = fake.out / "sessions/initial/reporting/llm/traces/repo0.jsonl"
    text = path.read_text()
    assert "repo0-0" in text
    path.write_text(text.replace("repo0-0", "tampered"))
    with pytest.raises(Invalid, match="trace contents changed"):
        fake.run(mode="recovery")
    assert len(fake.calls) == 2 and not fake.evaluations


def test_interrupted_publish_reuses_responses(setup, monkeypatch):
    fake = setup()
    original = runner.write_prediction

    def interrupt(out, session, variant, key, case):
        if variant == "llm":
            raise KeyboardInterrupt()
        return original(out, session, variant, key, case)

    monkeypatch.setattr(runner, "write_prediction", interrupt)
    with pytest.raises(KeyboardInterrupt):
        fake.run()
    assert len(fake.calls) == 2 and not fake.evaluations
    with (fake.out / "sessions/initial/reporting/llm/traces/repo0.jsonl").open(
        "ab"
    ) as trace:
        trace.write(b'{"event":"request"')
    monkeypatch.setattr(runner, "write_prediction", original)
    assert fake.run(mode="recovery")["status"] == "completed"
    assert len(fake.calls) == 2
    assert read(fake.out / "run_summary.json")["total_consumed_usage"]["llm_calls"] == 2


def test_bad_snapshot_or_unknown_rule_stops_reporting(setup):
    fake = setup(1, 2)
    fake.reports["repo0"]["archive_sha256"] = "different"
    fake.reports["repo1"]["results"][0]["code"] = "unknown"
    result = fake.run()
    assert {r["status"] for r in result["repos"].values()} == {"failed"}
    assert not fake.calls and not fake.evaluations


def test_judge_artifact_corruption(setup):
    fake = setup()
    assert fake.run()["status"] == "completed"
    cached = (fake.out / "run_summary.json").read_bytes()
    write(fake.out / "evaluation/template/initial/manifest.json", {"invalid": True})
    assert fake.run(mode="recovery")["status"] == "completed"
    assert fake.evaluations == ["template", "llm", "template"]
    assert (fake.out / "run_summary.json").read_bytes() == cached


def test_detection_attempts_are_counted_once_and_retried(setup, monkeypatch):
    fake = setup(1, 2)
    original = fake.provider.responses.create
    failing = {"repo1"}

    def create(**kwargs):
        if "text" not in kwargs:
            assert kwargs["instructions"] == detection.INSTRUCTIONS
            assert kwargs["stream"] and not kwargs["store"]
            key = kwargs["input"][0]["content"]
            if key in failing:
                return [event(status="incomplete", usage=dict(total_tokens=5))]
            return [event("No", usage=dict(total_tokens=100))]
        assert len(fake.detections) >= 2
        return original(**kwargs)

    def scan(job, request, on_error, on_event, *, backend):
        fake.detections.append(job.repo_id)
        try:
            request(job.repo_id, "property", ["A.sol", "A", "demo"])
        except Invalid as exc:
            on_error("property", ["A.sol", "A", "demo"], exc)
        return fake.reports[job.repo_id], 1

    fake.provider.responses.create = create
    monkeypatch.setattr(detection, "scan", scan)
    result = fake.run()
    assert result["repos"]["repo1"]["status"] == "completed_with_errors"
    assert not fake.evaluations
    assert (
        read(fake.out / "run_summary.json")["total_consumed_usage"]["known_subtotal"][
            "total_tokens"
        ]
        == 115
    )
    failing.clear()
    assert fake.run(mode="recovery", repo_ids=["repo1"])["status"] == "completed"
    assert Counter(fake.detections) == {"repo0": 1, "repo1": 2}
    summary = read(fake.out / "run_summary.json")
    assert summary["total_consumed_usage"]["known_subtotal"]["total_tokens"] == 225
    assert summary["active_result_usage"]["known_subtotal"]["total_tokens"] == 220
    assert (
        summary["repositories"]["repo1"]["template_usage"]["known_subtotal"][
            "total_tokens"
        ]
        == 100
    )
    assert (
        summary["repositories"]["repo1"]["llm_usage"]["known_subtotal"]["total_tokens"]
        == 110
    )


def test_detection_checkpoint_change_invalidates_both_variants(setup):
    fake = setup(1)
    assert fake.run()["status"] == "completed"
    folder = fake.out / "sessions/initial/detection/repo0"
    path = folder / "native_report.json"
    write(path, read(path) | {"archive_sha256": "corrupt"})
    fake.reports["repo0"]["results"][0]["title"] = "new result"
    result = fake.run(mode="recovery")
    assert result["status"] == "completed"
    assert fake.detections == ["repo0", "repo0"]
    assert fake.calls == ["repo0-0", "new result"]
    assert fake.evaluations == ["template", "llm", "template", "llm"]
    assert read(fake.out / "run_summary.json")["total_consumed_usage"]["llm_calls"] == 2


def test_telemetry_uses_transport_clock():
    now = 0

    class FakeSlots:
        def __enter__(self):
            nonlocal now
            now += 3

        def __exit__(self, *args):
            pass

    def init():
        nonlocal now
        now += 5
        return Provider(create)

    def create(**kwargs):
        nonlocal now
        now += 7
        return [event(json.dumps(TEXT))]

    reporter = oauth.Reporter(Obj(get_client=init), "m", clock=lambda: now)
    reporter.slots = FakeSlots()
    record = reporter.rewrite({})
    assert record["queue_wait_seconds"] == 3
    assert record["request_duration_seconds"] == 15
    assert record["telemetry"]["first_text_seconds"] == 7


def test_sdk_stream_over_mock_http():
    import httpx
    import openai

    class Chunks(httpx.SyncByteStream):
        def __iter__(self):
            for item in [
                {"type": "response.output_text.delta", "delta": json.dumps(TEXT)},
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_fake",
                        "status": "completed",
                        "usage": {
                            "input_tokens": 2,
                            "output_tokens": 3,
                            "total_tokens": 5,
                        },
                    },
                },
            ]:
                yield ("data: " + json.dumps(item) + "\n\n").encode()
            yield b"data: [DONE]\n\n"

    def handle(request):
        assert request.url.host == "example.invalid"
        assert json.loads(request.content)["text"]["format"]["strict"] is True
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=Chunks()
        )

    client = openai.OpenAI(
        api_key="test-credential",
        base_url="https://example.invalid",
        http_client=httpx.Client(transport=httpx.MockTransport(handle)),
        max_retries=0,
    )
    with client:
        result = oauth.Reporter(Obj(get_client=lambda: client), "model").rewrite(
            {"finding": "test"}
        )
    assert result["status"] == "completed" and result["response_id"] == "resp_fake"
    assert result["usage"]["total_tokens"] == 5
    assert "test-credential" not in str(result)
    telemetry = result["telemetry"]
    assert telemetry["byte_timing_available"]
    assert (
        telemetry["first_byte_seconds"]
        <= telemetry["first_text_seconds"]
        <= telemetry["last_byte_seconds"]
    )
