"""Replay recorded Detection requests and compare Falcon and Slither offline."""

import argparse
from collections import Counter, defaultdict, deque
from concurrent.futures import ProcessPoolExecutor
from importlib.metadata import version
import multiprocessing
from pathlib import Path
from threading import Lock

from src.baseline import dataset, detection, reporting, scar
from src.baseline.common import Invalid, digest, fingerprint, read, reason, require, under, write
from src.baseline.journal import read_journal

TRACE_METADATA = {"event", "candidate_id", "candidate_seq", "context_id"}


def trace_payload(row):
    return {key: value for key, value in row.items() if key not in TRACE_METADATA}


def comparable_events(rows):
    return [
        {"event": row["event"], **trace_payload(row)}
        for row in rows
        if row["event"] in ("decision", "error")
    ]


def event_differences(expected, actual):
    """Report changed events without including saved LLM text or checker arguments."""
    old = Counter(map(fingerprint, expected))
    new = Counter(map(fingerprint, actual))
    rows = {fingerprint(row): row for row in [*expected, *actual]}
    return [
        {
            **{key: rows[key_hash][key] for key in
               ("event", "stage", "unit", "rule_id", "subject", "checker", "result",
                "outcome", "error", "finding_id")
               if key in rows[key_hash]},
            "sha256": key_hash,
            "recorded": old[key_hash],
            "replayed": new[key_hash],
        }
        for key_hash in sorted((old - new) | (new - old))
    ]


def replay(job, rows, saved_report_hash, impacts, backend):
    pending = defaultdict(deque)
    for row in rows:
        if row["event"] == "request":
            match = trace_payload(row)
            response = match.pop("request")
            pending[fingerprint(match)].append(response)

    lock = Lock()
    missed, events = [], []
    used = 0

    def request(prompt, stage, unit, **details):
        nonlocal used
        key = fingerprint(dict(stage=stage, unit=unit, prompt_sha256=digest(prompt.encode()), **details))
        with lock:
            if not pending.get(key):
                missed.append(dict(stage=stage, unit=unit, request_sha256=key))
                raise Invalid("no matching request in recorded trace")
            record = pending[key].popleft()
            used += 1
        require(record["status"] == "completed", "detection request failed")
        return record["response"]

    def event(stage, unit, **details):
        with lock:
            events.append(dict(event="decision", stage=stage, unit=unit, **details))

    def error(stage, unit, exc):
        with lock:
            events.append(dict(event="error", stage=stage, unit=unit, error=reason(exc)))

    result = {"backend": backend}
    try:
        report, candidates = detection.scan(job, request, error, event, backend=backend)
        detection.validate_report(job, report, impacts)
        detection.emit_findings(report, event)
        result.update(
            status="completed_with_errors" if any(e["event"] == "error" for e in events) else "completed",
            candidate_functions=candidates,
            findings=len(report["results"]),
            findings_match=fingerprint(report) == saved_report_hash,
        )
    except Exception as exc:
        result.update(status="failed", error=reason(exc), findings_match=False)

    expected, actual = comparable_events(rows), comparable_events(events)
    differences = event_differences(expected, actual)
    terminal = rows[-1]
    result.update(
        requests_replayed=used,
        unused_requests=sum(map(len, pending.values())),
        unmatched_requests=missed,
        comparisons=len(expected),
        static_comparisons=sum(
            e["stage"] in ("arguments", "static_confirmation") for e in expected
        ),
        checker_calls=dict(Counter(e["checker"] for e in actual if "checker" in e)),
        event_differences=differences,
    )
    result["matches"] = (
        result["status"] == terminal["status"]
        and result.get("candidate_functions") == terminal["candidate_functions"]
        and result["findings_match"]
        and not (result["unused_requests"] or missed or differences)
    )
    return result


def compare_repo(checkout, snapshot, run_dir, repo, name, inputs, checkpoint, impacts):
    job = dataset.prepare(checkout, snapshot, repo, name)
    require(job.provenance == inputs, "recorded repo inputs changed")
    path = under(run_dir, checkpoint["trace"])
    require(digest(path.read_bytes()) == checkpoint["trace_sha256"], "recorded trace changed")
    rows, torn = read_journal(path)
    require(
        not torn
        and rows[0] == dict(event="start", phase="detection", repo_id=repo,
                            session=checkpoint["session"], input_sha256=fingerprint(inputs))
        and rows[-1]["event"] == "finish"
        and rows[-1]["status"] in ("completed", "completed_with_errors"),
        "recorded trace is incomplete",
    )
    report = read(under(run_dir, checkpoint["report"]))
    report_hash = fingerprint(report)
    require(report_hash == checkpoint["native_sha256"] == rows[-1]["native_sha256"],
            "recorded native report changed")
    return {
        backend: replay(job, rows, report_hash, impacts, backend)
        for backend in detection.STATIC_BACKENDS
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("scar-dir", "run-dir", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--repo-id", action="append", default=[])
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()
    checkout, run_dir = args.scar_dir.resolve(), args.run_dir.resolve()
    require(not args.output.exists(), "comparison output already exists")
    states = read(run_dir / "run_status.json")["repos"]
    provenance = read(run_dir / "provenance.json")
    chosen = args.repo_id or [
        repo for repo, state in states.items()
        if state["detection_status"] in ("completed", "completed_with_errors")
    ]
    require(bool(chosen), "no complete traces selected")
    selected = dataset.select(checkout, chosen)
    impacts, hashes = reporting.templates()
    require(
        provenance["config"]["rules"] == hashes
        and provenance["config"]["detection_prompt_sha256"] == digest(detection.INSTRUCTIONS.encode()),
        "recorded rules or prompts changed",
    )
    comparison = dict(
        run=run_dir.name,
        dependencies={package: version(package) for package in
                      ("falcon-analyzer", "slither-analyzer", "crytic-compile")},
        repositories={},
    )
    with scar.snapshot(checkout) as snapshot, ProcessPoolExecutor(
        max_workers=args.workers, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        jobs = {
            repo: pool.submit(compare_repo, checkout, snapshot, run_dir, repo, name,
                              provenance["inputs"][repo], states[repo]["detection_checkpoint"], impacts)
            for repo, name in selected.items()
        }
        for repo, future in jobs.items():
            answers = future.result()
            comparison["repositories"][repo] = answers
            print(repo, *(f"{backend}={'match' if row['matches'] else 'diff'}"
                          for backend, row in answers.items()), flush=True)
    comparison["matches"] = all(
        row["matches"] for repo in comparison["repositories"].values() for row in repo.values()
    )
    write(args.output, comparison)
    return 0 if comparison["matches"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
