import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


class Invalid(ValueError):
    """A diagnostic safe to persist, with no untrusted input or provider messages."""


def require(condition, reason: str):
    if not condition:
        raise Invalid(reason)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fingerprint(value) -> str:
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def read(path: Path) -> dict:
    require(
        path.name not in (".env", ".env.local")
        and path.is_file()
        and not path.is_symlink(),
        f"missing or unsafe {path.name}",
    )
    data = json.loads(path.read_bytes())
    require(isinstance(data, dict), "expected JSON object")
    return data


def write(path: Path, data):
    write_bytes(
        path,
        (
            json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        ).encode(),
    )


def write_bytes(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def under(root: Path, name: str) -> Path:
    require(
        isinstance(name, str) and name and "\\" not in name, "invalid relative path"
    )
    rel = Path(name)
    require(
        not rel.is_absolute()
        and name == rel.as_posix()
        and rel.parts
        and not set(rel.parts).intersection({"..", ".env", ".env.local"}),
        "unsafe path",
    )
    path = root / rel
    require(path.resolve() == root.resolve() / rel, "symlink or path outside root")
    return path


def reason(error: Exception) -> str:
    return str(error) if isinstance(error, Invalid) else type(error).__name__
