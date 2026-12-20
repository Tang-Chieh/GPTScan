"""Run GPTScan on a verified SCAR compilation snapshot."""

import threading
import time
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from ..query_template import SYSTEM_MESSAGE
from . import metrics, reporting
from .common import (
    Invalid,
    digest,
    fingerprint,
    read,
    reason,
    require,
    under,
    write,
    write_bytes,
)
from .journal import Journal, read_journal

REPOS = 2
FUNCTIONS = 3
# Each upstream stage consumes its response before issuing the next request.
REQUESTS_PER_FUNCTION = 1
FALCON_REVISION = "93c1be7914f24e5567ff17da45be6f87b506c069"
STATIC_BACKENDS = ("falcon", "slither")
DEFAULT_STATIC_BACKEND = "slither"
ESM = """**Audit ONLY for Economic State Manipulation Vulnerabilities in financially
sensitive smart-contract logic.**

- Economic state as protocol-level values and relationships whose integrity
  affects an operation's economic outcome.
  - ex: oracle and market prices, accounting-derived exchange rates and
    valuations, AMM balances and reserves, LP-related states
- ESM vulnerability exists when an adversary can induce or exploit a violation
  of an operation's economic-integrity requirements, yet the operation commits
  an economically relevant state transition. The outcome differs materially
  from an integrity-preserving execution of the same intended operation under
  equivalent external condition."""
INSTRUCTIONS = SYSTEM_MESSAGE + "\n\n" + ESM


def load_compilation(path):
    from crytic_compile import CryticCompile
    from crytic_compile.platform.archive import Archive

    compilation = CryticCompile(Archive(str(path)))
    ast_paths = {
        path for unit in compilation.compilation_units.values() for path in unit.asts
    }
    require(
        ast_paths and ast_paths <= compilation.src_content.keys(),
        "archive AST source coverage is incomplete",
    )
    return compilation


def load_falcon(path):
    from falcon import Falcon

    return Falcon(load_compilation(path), disallow_partial=True)


def load_slither(path, *, protected=frozenset(), on_compatibility=None):
    from slither import Slither
    from slither.solc_parsing.exceptions import ParsingError

    from . import slither_compat

    def strict(compilation):
        try:
            return Slither(compilation, disallow_partial=True), None
        except ParsingError as exc:
            return None, str(exc)

    analysis, initial_error = strict(load_compilation(path))
    if analysis is not None:
        return analysis
    compilation = load_compilation(path)
    renamed = slither_compat.disambiguate(compilation)
    if not renamed:
        raise ParsingError(initial_error)
    analysis, error = strict(compilation)
    excluded = []
    if analysis is None:
        del compilation
        compilation = load_compilation(path)
        removals = slither_compat.standalone_tests(compilation, protected)
        if not any(
            f"{filename.relative}#" in error or f"{filename.absolute}#" in error
            for filenames in removals.values() for filename in filenames
        ):
            raise ParsingError(error)
        excluded = slither_compat.exclude_standalone_tests(compilation, removals)
        renamed = slither_compat.disambiguate(compilation)
        analysis = Slither(compilation, disallow_partial=True)
    if on_compatibility is not None:
        on_compatibility(renamed, excluded)
    return analysis


def scan(job, request, on_error, on_event, *, backend=DEFAULT_STATIC_BACKEND):
    require(backend in STATIC_BACKENDS, "invalid static backend")
    run_static_check = None
    try:
        from .. import analyze_pipeline, tasks, utils

        if backend == "slither":
            from .. import slither_adapter, static_check

            run_static_check = partial(static_check.run_static_check, adapter=slither_adapter)
    except ImportError as exc:
        raise Invalid(f"Detection dependency unavailable ({exc.name})") from exc

    rules_dir = Path(__file__).parents[1] / "rules"
    rules = [
        yaml.safe_load((rules_dir / f"{name}.yml").read_bytes())
        for name in reporting.RULES
    ]
    with TemporaryDirectory(prefix="gptscan-detection-") as temp:
        work = Path(temp).resolve()
        source = work / "source"
        for name, content in job.sources.items():
            path = under(source, name)
            data = content.encode()
            require(
                digest(data) == job.inventory[name], "snapshot source hash mismatch"
            )
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

        require(job.archive is not None, "missing SCAR compilation archive")
        archived = job.archive.read_bytes()
        require(
            digest(archived) == job.provenance["archive_sha256"],
            "compilation archive changed",
        )
        local_archive = work / job.archive.name
        local_archive.write_bytes(archived)

        def archive_compatibility(renamed, excluded):
            require(not job.eligible.intersection(excluded), "excluded source is in audit scope")
            for name in excluded:
                if name in job.sources:
                    under(source, name).unlink()
            on_event("archive_compatibility", [], renamed_contracts=renamed, excluded_sources=excluded)

        try:
            if backend == "slither":
                analysis = load_slither(local_archive, protected=job.eligible,
                                        on_compatibility=archive_compatibility)
            else:
                analysis = load_falcon(local_archive)
        except Exception as exc:
            raise Invalid(f"{backend.title()} archive load failed ({reason(exc)})") from exc

        def relative_unit(unit):
            return [
                Path(part).relative_to(source).as_posix() if index % 3 == 0 else part
                for index, part in enumerate(unit)
            ]

        def ask(prompt, stage, unit, **details):
            unit = relative_unit(unit)
            candidate, caller = unit[:3], unit[3:]
            if stage == "arguments":
                inputs = [caller if details.get("subject") == "caller" else candidate]
            else:
                inputs = [caller, candidate] if caller else [candidate]
            return request(
                prompt,
                stage,
                unit,
                **details,
                source_refs=[
                    {"unit": ref, "source_sha256": job.inventory[ref[0]]}
                    for ref in inputs
                ],
            )

        def observe(stage, unit, **details):
            if stage == "selection":
                location = details.pop("location")
                path = relative_unit(unit)[0]
                details["candidate"] = {
                    **location,
                    "file": path,
                    "source_sha256": job.inventory[path],
                }
            on_event(stage, relative_unit(unit), **details)

        def error(stage, unit, exc):
            on_error(stage, relative_unit(unit), exc)

        try:
            intermediate, graph, metadata = (
                analyze_pipeline.ask_whether_has_vul_with_scenario_v9(
                    str(source),
                    rules,
                    eligible={str(source / name) for name in job.eligible},
                    callgraph_output=work / "callgraph.json",
                    ask=ask,
                    on_error=error,
                    on_event=observe,
                    workers=FUNCTIONS,
                    locate_overloads=backend == "slither",
                )
            )
        except (OSError, ValueError) as exc:
            raise Invalid(
                f"CallGraph or candidate preparation failed ({reason(exc)})"
            ) from exc
        findings = tasks.confirm_findings(
            intermediate,
            graph,
            metadata,
            analysis,
            ask=ask,
            on_error=error,
            on_event=observe,
            emit_table=False,
            run_static_check=run_static_check,
        )
        report = utils.convert_output(
            findings,
            rules,
            graph,
            str(source),
            include_report_locations=True,
            emit_table=False,
        )
    report.update(repo_id=job.repo_id, archive_sha256=job.provenance["archive_sha256"])
    return report, metadata["candidate_functions"]


def validate_report(job, report, impacts):
    require(report.get("repo_id") == job.repo_id, "native repo identity mismatch")
    require(
        report.get("archive_sha256") == job.provenance["archive_sha256"],
        "native snapshot mismatch",
    )
    reporting.normalize(job, report)
    for row in report["results"]:
        require(row["code"] in impacts, "unrecognized reporting rule")
        for location in row["affectedFiles"]:
            path = location["filePath"]
            require(
                path in job.inventory
                and location.get("source_sha256") == job.inventory[path],
                "native source identity mismatch",
            )


def emit_findings(report, event):
    for index, row in enumerate(report["results"]):
        unit = [
            location[key]
            for location in row["affectedFiles"]
            for key in ("filePath", "contract", "function")
        ]
        event(
            "finding",
            unit,
            rule_id=row["code"],
            finding_id=reporting.identity(index, row)["finding_id"],
        )


def read_trace(path, input_hash, repo_id, session):
    rows, torn = read_journal(path)
    header, last = rows[0], rows[-1]
    require(
        header
        == dict(
            event="start",
            phase="detection",
            repo_id=repo_id,
            session=session,
            input_sha256=input_hash,
        ),
        "detection trace input changed",
    )
    finished = last["event"] == "finish" and not torn
    state = last if finished else {"status": "interrupted"}
    return dict(
        **state,
        attempt=session,
        incomplete=torn,
        requests=[row["request"] for row in rows if row["event"] == "request"],
        errors=[row for row in rows if row["event"] == "error"],
    )


def history(out, job):
    requests, errors = [], []
    for path in sorted(
        (out / "sessions").glob(f"*/detection/{job.repo_id}/trace.jsonl")
    ):
        session = path.parents[2].name
        try:
            trace = read_trace(path, fingerprint(job.provenance), job.repo_id, session)
            requests.extend(trace["requests"])
            if trace["incomplete"]:
                errors.append(session)
        except (OSError, ValueError, TypeError, KeyError):
            errors.append(session)
    return requests, errors


def active(out, job, marker, impacts):
    if not marker:
        return None
    try:
        trace_path = under(out, marker["trace"])
        report_path = under(out, marker["report"])
        require(
            digest(trace_path.read_bytes()) == marker["trace_sha256"],
            "invalid detection trace checkpoint",
        )
        trace = read_trace(
            trace_path, fingerprint(job.provenance), job.repo_id, marker["session"]
        )
        report = read(report_path)
        require(
            trace["status"] == "completed"
            and trace["native_sha256"]
            == marker["native_sha256"]
            == fingerprint(report),
            "invalid detection report checkpoint",
        )
        validate_report(job, report, impacts)
        return report, trace
    except (OSError, ValueError, TypeError, KeyError):
        return None


def run(job, out, session, transport, impacts, save_prompts=False, *,
        backend=DEFAULT_STATIC_BACKEND):
    folder = session / "detection" / job.repo_id
    path = folder / "trace.jsonl"
    journal = Journal(
        path,
        phase="detection",
        repo_id=job.repo_id,
        session=session.name,
        input_sha256=fingerprint(job.provenance),
    )
    started = time.perf_counter()
    lock = threading.Lock()
    indices = {}
    requests, errors = [], []

    def event(stage, unit, *, kind="decision", **details):
        candidate_id = fingerprint(unit[:3])[:16]
        with lock:
            seq = indices.get(candidate_id, 0) + 1
            indices[candidate_id] = seq
            journal.append(
                event=kind,
                stage=stage,
                candidate_id=candidate_id,
                candidate_seq=seq,
                unit=unit,
                context_id=fingerprint(unit[3:])[:16] if len(unit) > 3 else "self",
                **details,
            )

    def request(prompt, stage, unit, **details):
        content = prompt.encode()
        prompt_sha256 = digest(content)
        if save_prompts:
            for data, checksum in (
                (content, prompt_sha256),
                (INSTRUCTIONS.encode(), digest(INSTRUCTIONS.encode())),
            ):
                target = out / "prompts" / f"{checksum}.txt"
                if not target.is_file():
                    write_bytes(target, data)
        begin = time.perf_counter() - started
        reply = transport.request(INSTRUCTIONS, prompt)
        record = dict(
            reply, start_seconds=begin, finish_seconds=time.perf_counter() - started
        )
        event(
            stage,
            unit,
            kind="request",
            prompt_sha256=prompt_sha256,
            request=record,
            **details,
        )
        with lock:
            requests.append(record)
        require(reply["status"] == "completed", "detection request failed")
        return reply["response"]

    def on_error(stage, unit, exc):
        error = reason(exc)
        event(stage, unit, kind="error", error=error)
        with lock:
            errors.append(error)

    report, native_path = None, None
    state = {}
    try:
        report, state["candidate_functions"] = scan(
            job, request, on_error, event, backend=backend
        )
        validate_report(job, report, impacts)
        state["status"] = "completed_with_errors" if errors else "completed"
        state["native_findings"] = len(report["results"])
        emit_findings(report, event)
        native_path = folder / (
            "partial_native_report.json" if errors else "native_report.json"
        )
        write(native_path, report)
        state["native_sha256"] = fingerprint(report)
    except Exception as exc:
        state.update(status="failed", error=reason(exc))
    state["detection_seconds"] = time.perf_counter() - started
    journal.append(event="finish", **state, execution_summary=metrics.totals(requests))
    marker = dict(
        session=session.name,
        trace=path.relative_to(out).as_posix(),
        trace_sha256=digest(path.read_bytes()),
    )
    if native_path is not None and "native_sha256" in state:
        marker.update(
            report=native_path.relative_to(out).as_posix(),
            native_sha256=state["native_sha256"],
        )
    state.update(attempt=session.name, requests=requests, errors=errors)
    return (report if state["status"] == "completed" else None), state, marker
