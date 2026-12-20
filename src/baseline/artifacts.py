"""Session predictions, reporting journals, and cross-session validation."""

from . import reporting
from .common import digest, fingerprint, read, require, under, write
from .journal import read_journal
from .reporting import VARIANTS, Rewrite


def current(path, info):
    return (
        info.get("status") == "completed"
        and path.is_file()
        and not path.is_symlink()
        and digest(path.read_bytes()) == info["sha256"]
    )


def current_prediction(out, info, native_hash):
    path = info.get("prediction")
    return (
        info.get("native_sha256") == native_hash
        and path is not None
        and current(under(out, path), info)
    )


def write_prediction(out, session, variant, key, case):
    path = session / "reporting" / variant / "predictions" / f"{key}.json"
    write(path, case)
    return dict(
        prediction=path.relative_to(out).as_posix(), sha256=digest(path.read_bytes())
    )


def reporting_history(out, key):
    for path in sorted((out / "sessions").glob(f"*/reporting/llm/traces/{key}.jsonl")):
        rows, _ = read_journal(path)
        session = path.parents[3].name
        head = rows[0]
        require(
            head["phase"] == "reporting"
            and head["repo_id"] == key
            and head["session"] == session,
            "invalid reporting trace header",
        )
        for row in rows[1:]:
            require(
                row["event"] == "request" and row["session"] == session,
                "invalid reporting trace row",
            )
            yield head["native_sha256"], row


def restore_rewrites(records, key, count, state):
    ordered = sorted(records, key=lambda r: (r["index"], r["attempt"]))
    saved = state.get("llm", {})
    if "trace_sha256" in saved:
        published = [r for r in ordered if r["session"] in saved["sessions"]]
        require(
            len(published) == saved["request_count"]
            and fingerprint(published) == saved["trace_sha256"],
            "reporting trace history changed",
        )
    attempts, finished = {}, set()
    for row in ordered:
        index = row["index"]
        require(
            row["repo_id"] == key
            and row["stage"] == "rewrite"
            and type(index) is int
            and 0 <= index < count
            and index not in finished
            and row["attempt"] == attempts.get(index, 0) + 1,
            "invalid trace identity",
        )
        attempts[index] = row["attempt"]
        if row["status"] == "completed":
            require(row["request_sent"] is True, "unsent successful response")
            Rewrite.model_validate_json(row["response"])
            finished.add(index)
    return ordered


def paired(out, repos, model, schema):
    require(
        all(s["status"] == "completed" for s in repos.values()),
        "unfinished repositories",
    )
    paths = {variant: {} for variant in VARIANTS}
    for key, state in repos.items():
        marker = state["detection_checkpoint"]
        report = read(under(out, marker["report"]))
        native_hash = fingerprint(report)
        require(marker["native_sha256"] == native_hash, "native report changed")
        cases = {}
        for variant in VARIANTS:
            info = state[variant]
            require(
                current_prediction(out, info, native_hash),
                "prediction input or output changed",
            )
            path = under(out, info["prediction"])
            paths[variant][key] = path
            cases[variant] = read(path)
        reporting.validate_pair(key, model, report["results"], cases, schema)
    return paths
