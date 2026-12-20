"""Run GPTScan Detection, paired Reporting and SCAR Evaluation."""

import argparse
import fcntl
import importlib.metadata
import shutil
import subprocess
import sys
import threading
import time
import uuid
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from tempfile import TemporaryDirectory

from . import dataset, detection, metrics, reporting, scar
from .artifacts import (
    current,
    paired,
    current_prediction,
    reporting_history,
    restore_rewrites,
    write_prediction,
)
from .common import digest, fingerprint, read, reason, require, under, write
from .journal import Journal
from .oauth import Reporter
from .reporting import VARIANTS, Rewrite

REPOS = 4
FINDINGS = 3
WORKFLOW = "detection-reporting-v2"


class TerminalProgress:
    def __init__(self, stream=None):
        self.stream = stream
        self.inline = stream is not None and stream.isatty()
        self.line_width = 0

    def update(self, line, *, finished=False):
        if self.inline:
            if not finished:
                line = line[:max(1, shutil.get_terminal_size().columns - 1)]
            print(
                "\r" + line.ljust(self.line_width),
                file=self.stream, end="\n" if finished else "", flush=True,
            )
            self.line_width = 0 if finished else len(line)
        elif finished and self.stream is not None:
            print(line, file=self.stream, flush=True)

    def repos(self, phase, done, total, failed):
        detail = f"{done}/{total} repos finished, {failed} need recovery"
        if total == 0:
            detail = "no repos queued"
        self.update(f"{phase} | {detail}", finished=done == total)

    def close(self):
        if self.line_width:
            print(file=self.stream, flush=True)
            self.line_width = 0


def failure_summaries(status):
    for key, repo in status["repos"].items():
        if error := repo.get("preparation_error"):
            yield f"Preparation failed ({key}): {error}"
        if error := repo.get("detection_error"):
            yield f"Detection failed ({key}): {error}"
        elif repo.get("detection_status") == "completed_with_errors":
            count = repo["detection_error_count"]
            yield f"Detection needs recovery ({key}): {count} error(s) in trace"
        for variant in VARIANTS:
            item = repo.get(variant, {})
            if item.get("status") == "failed":
                yield f"Reporting failed ({key}, {variant}): {item['error']}"
    if "error" not in status:
        for variant, item in status["evaluation"].items():
            if item.get("status") == "failed":
                yield f"Evaluation failed ({variant}): {item['error']}"


def configuration(source, selected, model, judge_model, rules, static_backend):
    package = Path(__file__).parent
    src = package.parent
    analyzer = {"falcon": "falcon-analyzer", "slither": "slither-analyzer"}[static_backend]
    return dict(
        workflow=WORKFLOW,
        selection=selected,
        model=model,
        judge_model=judge_model,
        scar_revision=scar.REVISION,
        archive_validator_revision=scar.ARCHIVE_REVISION,
        ground_truth={
            key: digest((source / scar.TRUTH / f"{key}.json").read_bytes())
            for key in selected
        },
        judge=scar.JUDGE,
        rules=rules,
        rule_order=list(reporting.RULES),
        reporting_prompt_sha256=digest(reporting.INSTRUCTIONS.encode()),
        detection_prompt_sha256=digest(detection.INSTRUCTIONS.encode()),
        implementation={
            p.relative_to(src).as_posix(): digest(p.read_bytes())
            for pattern in (
                "*.py",
                "baseline/*.py",
                "antlr4helper/*.py",
                "jars/*.jar",
                "*whitelist.json",
            )
            for p in sorted(src.glob(pattern))
        },
        static_backend=static_backend,
        falcon_revision=detection.FALCON_REVISION if static_backend == "falcon" else None,
        detection_dependencies={
            dist.metadata["Name"]: dist.version
            for dist in importlib.metadata.distributions()
            if dist.metadata["Name"]
            in (analyzer, "crytic-compile", "antlr4-python3-runtime")
        },
        detection_repo_concurrency=detection.REPOS,
        detection_function_concurrency=detection.FUNCTIONS,
        detection_request_concurrency=detection.REQUESTS_PER_FUNCTION,
        auth_mode="oauth",
        sdk=importlib.metadata.version("openai"),
        max_retries=0,
        timeout="SDK default",
        reporting_repo_concurrency=REPOS,
        reporting_finding_concurrency=FINDINGS,
    )


def rewrites(job, rows, reporter, records, session, native_hash):
    lock = threading.Lock()
    successful = {r["index"]: r for r in records if r["status"] == "completed"}
    require(
        len(successful) == sum(r["status"] == "completed" for r in records),
        "duplicate successful request",
    )

    journal = None
    if len(successful) < len(rows):
        journal = Journal(
            session / "reporting/llm/traces" / f"{job.repo_id}.jsonl",
            phase="reporting",
            native_sha256=native_hash,
            repo_id=job.repo_id,
            session=session.name,
        )

    def one(index):
        if index in successful:
            return Rewrite.model_validate_json(successful[index]["response"])
        try:
            result = reporter.rewrite(reporting.payload(job, rows[index]))
        except Exception as exc:
            result = dict(
                status="failed",
                request_sent=False,
                error=reason(exc),
                request_duration_seconds=0,
                usage=None,
            )
        with lock:
            attempt = 1 + sum(r["index"] == index for r in records)
            result.update(
                repo_id=job.repo_id,
                stage="rewrite",
                index=index,
                attempt=attempt,
                session=session.name,
                finding_id=reporting.identity(index, rows[index])["finding_id"],
                event="request",
            )
            journal.append(**result)
            records.append(result)
        return (
            Rewrite.model_validate_json(result["response"])
            if result["status"] == "completed"
            else None
        )

    with ThreadPoolExecutor(max_workers=FINDINGS) as pool:
        texts = list(pool.map(one, range(len(rows))))
    require(None not in texts, "incomplete rewrite; see trace")
    return texts


def report_repo(work, state, *, out, session, model, schema, impacts, reporter):
    job, native = work
    key, rows = job.repo_id, native["results"]
    native_hash = fingerprint(native)
    for variant in VARIANTS:
        info = state.setdefault(variant, {})
        if current_prediction(out, info, native_hash):
            continue
        started = time.perf_counter()
        try:
            if variant == "template":
                texts = [reporting.template(row, impacts) for row in rows]
            else:
                texts = rewrites(
                    job,
                    rows,
                    reporter,
                    state["requests"],
                    session,
                    native_hash,
                )
            case = reporting.assemble(key, variant, model, rows, texts, schema)
            artifact = write_prediction(out, session, variant, key, case)
            status = dict(status="completed", native_sha256=native_hash, **artifact)
        except Exception as exc:
            status = dict(status="failed", error=reason(exc))
        if variant == "llm":
            records = sorted(
                state["requests"], key=lambda r: (r["index"], r["attempt"])
            )
            status.update(
                trace_sha256=fingerprint(records),
                request_count=len(records),
                sessions=sorted({r["session"] for r in records}),
            )
        state[variant] = dict(
            status, seconds=info.get("seconds", 0) + time.perf_counter() - started
        )
    state["status"] = (
        "completed"
        if all(state[v]["status"] == "completed" for v in VARIANTS)
        else "needs_recovery"
    )


def judge(out, session, source, status, config, credential, paths, session_record, progress):
    states = dict.fromkeys(VARIANTS, "pending")

    def show_progress(*, finished=False):
        detail = ", ".join(f"{variant} {state}" for variant, state in states.items())
        progress.update(f"Evaluation | {detail}", finished=finished)

    for variant in VARIANTS:
        key = fingerprint(
            {
                repo: (state[variant]["sha256"], state[variant]["native_sha256"])
                for repo, state in status["repos"].items()
            }
        )
        previous = status["evaluation"].get(variant, {})
        if previous.get("input_sha256") == key and previous.get("report"):
            try:
                report = under(out, previous["report"])
                if current(report, previous):
                    scar.check_report(report.parent, config["selection"])
                    if scar.artifact_hashes(report.parent) == previous["artifacts"]:
                        states[variant] = "reused"
                        continue
            except (OSError, ValueError, KeyError, TypeError):
                pass

        dest = out / "evaluation" / variant / session.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        session_record["evaluation"][variant] = {
            "status": "started",
            "input_sha256": key,
        }
        write(session / "session.json", session_record)
        states[variant] = "running"
        show_progress()
        try:
            with TemporaryDirectory(dir=out, prefix=".evaluation-") as temp:
                predictions = Path(temp) / variant / "predictions"
                predictions.mkdir(parents=True)
                for repo, path in paths[variant].items():
                    shutil.copyfile(path, predictions / f"{repo}.json")
                stage = Path(temp) / "result"
                scar.evaluate(
                    source,
                    predictions,
                    stage,
                    config["selection"],
                    config["judge_model"],
                    credential,
                )
                scores = scar.check_report(stage, config["selection"])
                artifacts = scar.artifact_hashes(stage)
                report_sha = digest((stage / "report.json").read_bytes())
                stage.rename(dest)
            info = dict(
                status="completed",
                session=session.name,
                report=(dest / "report.json").relative_to(out).as_posix(),
                sha256=report_sha,
                scores=scores,
                artifacts=artifacts,
            )
        except Exception as exc:
            info = dict(status="failed", session=session.name, error=reason(exc))
        status["evaluation"][variant] = dict(info, input_sha256=key)
        session_record["evaluation"][variant] = status["evaluation"][variant]
        write(session / "session.json", session_record)
        write(out / "run_status.json", status)
        states[variant] = info["status"]
    show_progress(finished=True)


def prepare_jobs(checkout, source, selected, requested, provenance, status):
    jobs, states = {}, {}
    for key, name in selected.items():
        before = time.perf_counter()
        old = status["repos"].get(key, {})
        known = provenance["inputs"].get(key)
        try:
            job = dataset.prepare(checkout, source, key, name)
        except Exception as exc:
            require(known is None, f"{key} previously verified inputs are unavailable")
            states[key] = dict(
                status="failed",
                preparation_error=reason(exc),
                preparation_seconds=time.perf_counter() - before,
            )
            continue
        require(
            known is None or known == job.provenance,
            f"{key} inputs changed; use a new run",
        )
        if known is None and requested and key not in requested:
            states[key] = old
            continue
        provenance["inputs"][key] = job.provenance
        elapsed = time.perf_counter() - before
        previous = old.get("preparation_seconds", 0)
        states[key] = dict(
            old, preparation_seconds=previous if known else previous + elapsed
        )
        states[key].pop("preparation_error", None)
        jobs[key] = job
    return jobs, states


def public_state(state):
    return {
        key: value
        for key, value in state.items()
        if key
        not in (
            "detection",
            "detection_attempts",
            "requests",
            "previous_reporting_attempts",
        )
    }


def prepare_reporting(out, key, report, state):
    native_hash = fingerprint(report) if report is not None else None
    records, previous = [], []
    for signature, request in reporting_history(out, key):
        (records if signature == native_hash else previous).append(request)
    state["previous_reporting_attempts"] = previous
    if report is None:
        return False
    if state.get("native_sha256") not in (None, native_hash):
        for variant in VARIANTS:
            state.pop(variant, None)
    state.update(native_sha256=native_hash, native_findings=len(report["results"]))
    state["requests"] = restore_rewrites(records, key, state["native_findings"], state)
    return not all(
        current_prediction(out, state.get(v, {}), native_hash) for v in VARIANTS
    )


def execute(
    checkout,
    out,
    source,
    requested,
    recovery,
    model,
    judge_model,
    credential,
    save_prompts,
    progress,
    static_backend,
):
    started = time.perf_counter()
    status_file, provenance_file = out / "run_status.json", out / "provenance.json"
    provenance = read(provenance_file) if recovery else {"inputs": {}}
    if recovery:
        require(
            provenance["config"]["workflow"] == WORKFLOW,
            "older output layout; recover using the original runner",
        )
    if static_backend is None:
        static_backend = (
            provenance["config"].get("static_backend", "falcon")
            if recovery else detection.DEFAULT_STATIC_BACKEND
        )
    selection = list(provenance["config"]["selection"]) if recovery else requested
    selected = dataset.select(checkout, selection)
    require(
        set(requested) <= selected.keys() and len(set(requested)) == len(requested),
        "invalid recovery selection",
    )
    impacts, hashes = reporting.templates()
    schema = scar.prediction_model(source)
    config = configuration(source, selected, model, judge_model, hashes, static_backend)
    status = {"repos": {}, "evaluation": {}, "wall_clock_seconds": 0}
    if recovery:
        require(config == provenance["config"], "configuration changed; use a new run")
        if status_file.exists():
            status = read(status_file)
    else:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=Path(__file__).parent,
            capture_output=True,
            text=True,
        ).stdout.strip()
        provenance.update(config=config, git_head=head)
    session = out / "sessions" / (uuid.uuid4().hex if recovery else "initial")
    session.mkdir(parents=True)
    session_record = {
        "session": session.name,
        "mode": "recovery" if recovery else "run",
        "requested_repos": list(requested or selected),
        "status": "started",
        "evaluation": {},
        "save_prompts": save_prompts,
    }
    write(session / "session.json", session_record)
    jobs, states = prepare_jobs(
        checkout, source, selected, requested, provenance, status
    )
    session_record["preparation"] = {
        key: {
            "status": "completed" if key in jobs else "failed",
            "error": states[key].get("preparation_error"),
        }
        for key in selected
        if key in jobs or "preparation_error" in states[key]
    }
    write(session / "session.json", session_record)
    write(provenance_file, provenance)
    status["status"] = "needs_recovery"
    status.pop("error", None)

    def publish():
        status["repos"] = {key: public_state(state) for key, state in states.items()}
        write(status_file, status)

    publish()
    prepared = time.perf_counter()
    failed = sum(
        item["status"] == "failed" for item in session_record["preparation"].values()
    )
    progress.update(f"Preparation | {len(jobs)} repos ready, {failed} failed", finished=True)
    reporter = Reporter(scar.provider(source, credential), model)
    reports, pending = {}, {}

    def accept(key, report, trace):
        item = states[key]
        if report is not None:
            if item.get("native_sha256") not in (None, fingerprint(report)):
                for evaluation in status["evaluation"].values():
                    evaluation["status"] = "needs_recovery"
            reports[key] = report
            item["detection"] = trace
        else:
            item["status"] = trace["status"]
        item["detection_status"] = trace["status"]
        item["detection_attempt"] = trace["attempt"]
        item["detection_error"] = trace.get("error")
        item["detection_error_count"] = len(trace["errors"])

    for key, job in jobs.items():
        item = states[key]
        saved = detection.active(out, job, item.get("detection_checkpoint"), impacts)
        if saved:
            accept(key, *saved)
        else:
            item.pop("detection_checkpoint", None)
            if not requested or key in requested:
                pending[key] = job
            else:
                item["status"] = "needs_recovery"
    session_record["detection_repos"] = list(pending)
    write(session / "session.json", session_record)

    progress.repos("Detection", 0, len(pending), 0)
    if pending:
        failed = 0
        with ThreadPoolExecutor(max_workers=detection.REPOS) as pool:
            tasks = {
                pool.submit(
                    detection.run, job, out, session, reporter, impacts, save_prompts,
                    backend=static_backend,
                ): key
                for key, job in pending.items()
            }
            for done, task in enumerate(as_completed(tasks), 1):
                key = tasks[task]
                report, trace, marker = task.result()
                states[key]["detection_checkpoint"] = marker
                accept(key, report, trace)
                publish()
                failed += trace["status"] != "completed"
                progress.repos("Detection", done, len(pending), failed)
    detected = time.perf_counter()

    to_report = {}
    for key, job in jobs.items():
        item = states[key]
        item["detection_attempts"], item["unreadable_detection_attempts"] = (
            detection.history(out, job)
        )
        report = reports.get(key)
        needs_reporting = prepare_reporting(out, key, report, item)
        if report is not None:
            if needs_reporting:
                item["status"] = "needs_recovery"
                if not requested or key in requested:
                    to_report[key] = job, report
            else:
                item["status"] = "completed"
    session_record["reporting_repos"] = list(to_report)
    write(session / "session.json", session_record)
    publish()

    def process(key):
        report_repo(
            to_report[key],
            states[key],
            out=out,
            session=session,
            model=model,
            schema=schema,
            impacts=impacts,
            reporter=reporter,
        )

    progress.repos("Reporting", 0, len(to_report), 0)
    if to_report:
        failed = 0
        with ThreadPoolExecutor(max_workers=REPOS) as pool:
            tasks = {pool.submit(process, key): key for key in to_report}
            for done, task in enumerate(as_completed(tasks), 1):
                key = tasks[task]
                task.result()
                status["repos"][key] = public_state(states[key])
                write(status_file, status)
                failed += states[key]["status"] != "completed"
                progress.repos("Reporting", done, len(to_report), failed)
    try:
        paths = paired(out, status["repos"], model, schema)
    except Exception as exc:
        status["error"] = reason(exc)
    # Freeze all baseline accounting before either Judge. A Judge-only retry never
    # updates measurements, even if validation or the external process takes time.
    if pending or to_report or not recovery or not (out / "run_summary.json").exists():
        finished = time.perf_counter()
        status["wall_clock_seconds"] += finished - started
        phases = status.setdefault(
            "phase_seconds",
            {"preparation": 0, "detection": 0, "reporting_and_validation": 0},
        )
        phases["preparation"] += prepared - started
        phases["detection"] += detected - prepared
        phases["reporting_and_validation"] += finished - detected
        summary = metrics.summarize(states, status["wall_clock_seconds"])
        summary["phase_seconds"] = phases
        summary["evaluation_status_file"] = "run_status.json"
        write(out / "run_summary.json", summary)
    write(status_file, status)
    if "error" not in status:
        judge(out, session, source, status, config, credential, paths, session_record, progress)
        if all(status["evaluation"][v]["status"] == "completed" for v in VARIANTS):
            status["status"] = "completed"
    else:
        progress.update(f"Evaluation | skipped ({status['error']})", finished=True)
    write(status_file, status)
    session_record["status"] = status["status"]
    session_record["error"] = status.get("error")
    write(session / "session.json", session_record)
    return status


def run(
    *,
    scar_dir: Path,
    output_dir: Path,
    repo_ids=(),
    mode="run",
    model=scar.MODEL,
    judge_model=scar.MODEL,
    oauth_credential_file=None,
    save_prompts=False,
    progress=None,
    static_backend=None,
):
    require(
        mode in ("run", "recovery") and model.strip() and judge_model.strip(),
        "invalid options",
    )
    require(static_backend is None or static_backend in detection.STATIC_BACKENDS,
            "invalid static backend")
    checkout, out = (Path(p).resolve() for p in (scar_dir, output_dir))
    credential = (
        Path(oauth_credential_file).resolve() if oauth_credential_file else None
    )
    require(
        not credential or credential.name not in (".env", ".env.local"),
        "invalid credential path",
    )
    repo_ids = list(repo_ids)
    if progress is None:
        progress = TerminalProgress()
    progress.update("Preparation | verifying inputs")
    with scar.snapshot(checkout) as source:
        if mode == "run":
            dataset.select(checkout, repo_ids)
            out.mkdir(parents=True, exist_ok=False)
        with (out / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return execute(
                checkout,
                out,
                source,
                repo_ids,
                mode == "recovery",
                model,
                judge_model,
                credential,
                save_prompts,
                progress,
                static_backend,
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("scar-dir", "output-dir"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--repo-id", action="append", dest="repo_ids", default=[])
    parser.add_argument("--mode", choices=["run", "recovery"], default="run")
    parser.add_argument("--model", default=scar.MODEL)
    parser.add_argument("--judge-model", default=scar.MODEL)
    parser.add_argument(
        "--static-backend",
        choices=detection.STATIC_BACKENDS,
        help=f"New runs default to {detection.DEFAULT_STATIC_BACKEND}; recovery uses the recorded backend",
    )
    parser.add_argument("--oauth-credential-file", type=Path)
    parser.add_argument(
        "--save-prompts",
        action="store_true",
        help="Save exact Detection prompt text by SHA-256",
    )
    args = parser.parse_args()
    progress = TerminalProgress(sys.stderr)
    try:
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore", message=r"^pkg_resources is deprecated as an API\.",
                category=UserWarning, module=r"^falcon\.utils\.output$",
            )
            status = run(**vars(args), progress=progress)
    except KeyboardInterrupt:
        progress.close()
        progress.update("Run interrupted", finished=True)
        return 130
    except Exception as exc:
        progress.close()
        progress.update(f"Run failed: {reason(exc)}", finished=True)
        return 2
    if status["status"] != "completed":
        for message in failure_summaries(status):
            progress.update(" ".join(message.split()), finished=True)
        progress.update(f"Run status | {args.output_dir / 'run_status.json'}", finished=True)
    print(status["status"])
    return 0 if status["status"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
