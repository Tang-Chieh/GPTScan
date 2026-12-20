"""Validate dataset provenance without compiling or scanning any source."""

import re
from dataclasses import dataclass
from pathlib import Path

from . import scar
from .common import digest, read, require, under

EXCLUDED = frozenset(
    """
.git node_modules out cache artifacts build dist coverage broadcast typechain-types
test tests testing __tests__ mock mocks __mocks__ fixture fixtures vendor vendors
third_party third-party
""".split()
)


def select(checkout: Path, requested=()) -> dict[str, str]:
    manifest = read(under(checkout, "dataset/scar/ground_truth_targets.json"))
    rows = manifest["repos"]
    require(
        isinstance(rows, list) and rows and len(rows) == manifest["repo_count"],
        "invalid repo count",
    )
    repos = {}
    for row in rows:
        key, name = row["repo_id"], row["repo_root"]
        require(
            isinstance(key, str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", key)
            and key not in repos,
            "invalid or duplicate repo ID",
        )
        require(
            name.startswith("candidate-repos/") and name not in repos.values(),
            "invalid repo root",
        )
        under(checkout, name)
        repos[key] = name
    require(
        len(requested) == len(set(requested)) and set(requested) <= repos.keys(),
        "invalid repo selection",
    )
    return {key: repos[key] for key in sorted(requested or repos)}


def validate_scope(root: Path, scope: dict) -> set[str]:
    entries = scope.get("include_paths")
    require(isinstance(entries, list) and entries, "missing scope")
    require(len(set(entries)) == len(entries), "duplicate scope")
    eligible = set()
    for entry in entries:
        directory = entry.endswith("/")
        path = under(root, entry.removesuffix("/"))
        if directory:
            require(path.is_dir(), "scope directory missing")
            paths = path.rglob("*.sol")
        else:
            require(path.is_file() and path.suffix == ".sol", "invalid scope file")
            paths = [path]
        for item in paths:
            relative = item.relative_to(root)
            if (
                item.is_symlink()
                or not item.is_file()
                or item.name.lower().endswith((".s.sol", ".t.sol"))
            ):
                continue
            if directory and any(
                part.casefold() in EXCLUDED for part in relative.parts[:-1]
            ):
                continue
            eligible.add(relative.as_posix())
    require(eligible, "no eligible sources")
    return eligible


@dataclass(frozen=True)
class DatasetJob:
    repo_id: str
    root: Path
    inventory: dict[str, str]
    sources: dict[str, str]
    provenance: dict
    archive: Path | None = None
    eligible: frozenset[str] = frozenset()

    def source(self, name: str) -> str:
        require(
            name.endswith(".sol") and name in self.inventory,
            "source missing from inventory",
        )
        return self.sources[name]


def archive_sources(archive, workdir, inventory):
    document = read(archive)
    project = Path(document["working_dir"])
    relative = Path(workdir)
    require(
        not relative.is_absolute() and ".." not in relative.parts,
        "invalid working directory",
    )
    base = project
    for part in reversed(relative.parts):
        require(base.name == part, "archive working directory mismatch")
        base = base.parent
    sources = {}
    for key, text in document["source_content"].items():
        path = Path(key.removeprefix("project:/"))
        require(".." not in path.parts, "unsafe source entry")
        candidates = {
            p.relative_to(base).as_posix()
            for p in (project / path, base / path)
            if p.is_relative_to(base)
        } & inventory.keys()
        if not candidates:
            continue
        require(len(candidates) == 1, "ambiguous archive source")
        name = candidates.pop()
        require(
            digest(text.encode()) == inventory[name], "archive source hash mismatch"
        )
        sources[name] = text
    require(sources.keys() == inventory.keys(), "incomplete archive source inventory")
    return sources


def prepare(checkout: Path, snapshot: Path, repo_id: str, name: str) -> DatasetJob:
    root = under(checkout, name)
    folder = under(checkout, f"dataset/repos/{repo_id}")
    build_path = under(folder, "build.json")
    build = read(build_path)
    require(
        build["repo_id"] == repo_id and build["source"]["repo_path"] == name,
        "build identity mismatch",
    )
    archive = under(folder, build["analysis_input"]["path"])
    require(
        archive.name.endswith("_export_archive.json") and archive.is_file(),
        "invalid archive",
    )
    manifest_path = archive.with_suffix(".manifest.json")
    manifest = read(manifest_path)
    scar.validate_archive(snapshot, folder)
    inventory = {row["path"]: row["sha256"] for row in manifest["source_inventory"]}
    scope_path = under(folder, "audit_scope.json")
    eligible = validate_scope(root, read(scope_path))
    sources = archive_sources(archive, build["source"]["working_directory"], inventory)
    require(eligible <= inventory.keys(), "eligible source missing from archive")
    # Local files are diagnostic only. Compile-only dependencies may be absent.
    missing, changed = [], []
    for path, expected in inventory.items():
        require(path.endswith(".sol"), "non-Solidity inventory entry")
        file = under(root, path)
        if not file.is_file():
            missing.append(path)
        elif digest(file.read_bytes()) != expected:
            changed.append(path)
    return DatasetJob(
        repo_id,
        root,
        inventory,
        sources,
        {
            "root": name,
            "source_commit": manifest["source_commit"],
            "archive_sha256": manifest["archive_sha256"],
            "build_sha256": digest(build_path.read_bytes()),
            "manifest_sha256": digest(manifest_path.read_bytes()),
            "scope_sha256": digest(scope_path.read_bytes()),
            "eligible_sources": len(eligible),
            "inventory_files": len(inventory),
            "missing_sources": missing,
            "changed_sources": changed,
            "reporting_source": "archive",
        },
        archive=archive,
        eligible=frozenset(eligible),
    )
