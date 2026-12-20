"""Load only the pinned SCAR components needed for reporting and scoring."""

import importlib.util
import io
import subprocess
import sys
import zipfile
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from .common import digest, read, require

REVISION = "98d914a8474ad45db86928ae96710882dfe8d3c0"
# The evaluation pin predates SCAR's v2 archive manifests.
ARCHIVE_REVISION = "7cca0285894f69e443742bc5c19023b15dc46d82"
TRUTH = "dataset/downstream-stage1/pilot-v1/ground_truth"
MODEL = "gpt-5.6-luna"
JUDGE = {
    "auth-mode": "oauth",
    "weight-profile": "end-to-end-v2",
    "batch-size": 10,
    "max-concurrency": 4,
    "temperature": 0,
    "dedup-threshold": 0.8,
}


@contextmanager
def snapshot(checkout: Path):
    with TemporaryDirectory(prefix="gptscan-scar-") as temp:
        root = Path(temp)
        for rev, paths in (
            (
                REVISION,
                ["src/__init__.py", "src/openai_auth", "src/benchmark_eval", TRUTH],
            ),
            (
                ARCHIVE_REVISION,
                ["scripts/docker_repo_runner.py", "src/analysis_scope.py"],
            ),
        ):
            data = subprocess.check_output(
                ["git", "-C", str(checkout), "archive", "--format=zip", rev, *paths]
            )
            with zipfile.ZipFile(io.BytesIO(data)) as files:
                for name in files.namelist():
                    if name.endswith((".py", ".json")):
                        files.extract(name, root)
        yield root


def _module(name: str, path: Path):
    alias = "_gptscan_scar_" + name + REVISION
    if alias not in sys.modules:
        spec = importlib.util.spec_from_file_location(alias, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[alias] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(alias, None)
            raise
    return sys.modules[alias]


def prediction_model(root: Path):
    return _module("contract", root / "src/benchmark_eval/contract.py").PredictionCase


def provider(root: Path, credential: Path | None):
    auth = _module("auth", root / "src/openai_auth/__init__.py")
    return auth.OpenAIClientProvider(
        auth_mode="oauth",
        max_retries=0,
        oauth_credential_file=str(credential.resolve()) if credential else None,
    )


def validate_archive(root: Path, repo: Path):
    # Isolated import. Only SCAR's read-only metadata and digest checks run.
    program = """
import json, sys
from pathlib import Path
from scripts.docker_repo_runner import validate_archive, selected_node_version
repo = Path(sys.argv[1])
build = json.loads((repo / 'build.json').read_bytes())
# PM_NODE_DEFAULT in the pinned SCAR Dockerfile.
node = selected_node_version(build, None) or "18.20.8"
check = validate_archive(build, repo, node_version=node)
print(check.reason)
"""
    result = subprocess.run(
        [sys.executable, "-E", "-B", "-c", program, str(repo.resolve())],
        cwd=root,
        capture_output=True,
        text=True,
    )
    require(result.returncode == 0, "SCAR archive validation failed")
    require(result.stdout.strip() == "archive_valid", result.stdout.strip())


def evaluate(root, predictions, destination, repos, model, credential):
    args = [
        sys.executable,
        "-E",
        "-B",
        "-m",
        "src.benchmark_eval",
        "--ground-truth-dir",
        str(root / TRUTH),
        "--predictions-dir",
        str(predictions.resolve()),
        "--output-dir",
        str(destination.resolve()),
        "--judge-model",
        model,
    ]
    for key, value in JUDGE.items():
        args.extend(["--" + key, str(value)])
    for repo in repos:
        args.extend(["--repo-id", repo])
    if credential:
        args.extend(["--oauth-credential-file", str(credential.resolve())])
    result = subprocess.run(
        args, cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    require(result.returncode == 0, "SCAR Judge failed")


def check_report(folder: Path, repos):
    report = read(folder / "report.json")
    require(
        report.get("report_version") == "0.2"
        and isinstance(report.get("corpus_metrics"), dict)
        and report["corpus_metrics"]
        and sorted(r["repo_id"] for r in report["repositories"]) == sorted(repos),
        "invalid SCAR report",
    )
    for name in ("report.md", "manifest.json", "judge_artifact.json"):
        path = folder / name
        require(path.is_file() and path.stat().st_size, "incomplete Judge artifacts")
    return report["corpus_metrics"]


def artifact_hashes(folder):
    # Treat Judge outputs as opaque bytes. Never extract provider usage.
    return {
        name: digest((folder / name).read_bytes())
        for name in ("report.md", "manifest.json", "judge_artifact.json")
    }
