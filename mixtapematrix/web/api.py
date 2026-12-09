"""
The operations the web builder performs, independent of HTTP.

A "draft" is the plain data of a matrix file while it is being edited. ConfigFile
stays the only authority on what is valid, and TagRouter's matching is what the
preview shows, so the builder cannot disagree with `mixtape run`.
"""

import hashlib
import os
import tempfile
from datetime import timedelta
from pathlib import Path
from typing import Any

import click
import yaml
from pydantic import ValidationError

from mixtapematrix.cache import parse_ttl
from mixtapematrix.config import SCHEMA_FILENAME, ConfigFile, MatrixConfig, Mp3Match
from mixtapematrix.routers.files import relative_exclusion_test
from mixtapematrix.routers.mp3_router import TagRouter, entry_matches

from .library import LibraryIndex

YAML_SUFFIXES = (".yaml", ".yml")
_MODELINE = "# yaml-language-server:"


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400, **details: Any):
        super().__init__(message)
        self.status = status
        self.details = details


def _problems(error: ValidationError) -> list[dict]:
    return [
        {"loc": list(e["loc"]), "message": e["msg"].removeprefix("Value error, ")}
        for e in error.errors()
    ]


def _revision(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _yaml_path(path: str) -> Path:
    if not path or Path(path).suffix.lower() not in YAML_SUFFIXES:
        raise ApiError("Matrix files must end in .yaml or .yml")
    return Path(path).expanduser().absolute()


def to_yaml(draft: dict) -> str:
    """
    The draft as it is written to disk. The draft's own data is dumped, not a model
    dump, so values keep the spelling the user chose (a ttl of 2d stays 2d).
    """

    def compact(matrix: Any) -> Any:
        if not isinstance(matrix, dict) or "mp3_files" not in matrix:
            return matrix
        # A rule with nothing in it yet matches nothing, so it is not written.
        return {**matrix, "mp3_files": [r for r in matrix["mp3_files"] if r != {}]}

    data = {**draft, "matrix": [compact(m) for m in draft.get("matrix", [])]}
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)


def load(path: str) -> dict:
    """The draft stored in a matrix file, which must be a valid config."""
    target = _yaml_path(path)
    try:
        content = target.read_bytes()
        draft = yaml.safe_load(content)
        ConfigFile.model_validate(draft)
    except FileNotFoundError:
        raise ApiError(f"{target} does not exist", status=404) from None
    except ValidationError as e:
        raise ApiError(
            f"{target.name} is not a valid matrix file", errors=_problems(e)
        ) from None
    except (OSError, yaml.YAMLError) as e:
        raise ApiError(f"Could not read {target}: {e}") from None
    return {"path": str(target), "draft": draft, "revision": _revision(content)}


def save(path: str, draft: dict, revision: str | None, overwrite: bool = False) -> dict:
    """
    Validate and write a draft atomically. An existing file is replaced only when
    `revision` shows the caller has seen its current content, or with `overwrite`.
    Comments cannot be preserved, so a file that has any is first copied to .bak.
    """
    target = _yaml_path(path)
    try:
        ConfigFile.model_validate(draft)
    except ValidationError as e:
        raise ApiError("Fix the problems before saving", errors=_problems(e)) from None

    real = Path(os.path.realpath(target))  # write through symlinks, keep the link
    existing = None
    try:
        if real.exists():
            existing = real.read_bytes()
            if not overwrite and revision != _revision(existing):
                raise ApiError(
                    f"{target.name} already exists or changed on disk",
                    status=409,
                    conflict=True,
                )
        lines = existing.decode(errors="replace").splitlines() if existing else []
        modeline = next((x for x in lines if x.startswith(_MODELINE)), None)
        if not lines and (real.parent / SCHEMA_FILENAME).exists():
            modeline = f"{_MODELINE} $schema=./{SCHEMA_FILENAME}"
        content = ((f"{modeline}\n" if modeline else "") + to_yaml(draft)).encode()

        backup = None
        if existing != content and any("#" in x for x in lines if x != modeline):
            backup = real.with_name(real.name + ".bak")
            backup.write_bytes(existing)
        _write_atomically(real, content)
    except OSError as e:
        raise ApiError(f"Could not save {target}: {e}") from None
    return {
        "path": str(target),
        "revision": _revision(content),
        "backup": str(backup) if backup else None,
    }


def _write_atomically(path: Path, content: bytes) -> None:
    if path.exists():
        mode = path.stat().st_mode & 0o777
    else:
        umask = os.umask(0)
        os.umask(umask)
        mode = 0o666 & ~umask
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def browse(path: str | None) -> dict:
    """Sub-directories and matrix files of a directory, for the file picker."""
    current = Path(path or os.getcwd()).expanduser().absolute()
    while not current.is_dir() and current != current.parent:
        current = current.parent
    directories, files = [], []
    try:
        with os.scandir(current) as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                if entry.is_dir():
                    directories.append(entry.name)
                elif entry.name.lower().endswith(YAML_SUFFIXES):
                    files.append(entry.name)
    except OSError as e:
        raise ApiError(f"Could not open {current}: {e}") from None
    return {
        "path": str(current),
        "parent": str(current.parent),
        "home": str(Path.home()),
        "directories": sorted(directories, key=str.casefold),
        "files": sorted(files, key=str.casefold),
    }


def make_directory(path: str) -> dict:
    """Create a destination folder from the picker."""
    if not path or not os.path.isabs(path):
        raise ApiError("A new folder needs an absolute path")
    try:
        os.mkdir(path)
    except OSError as e:
        raise ApiError(f"Could not create {path}: {e}") from None
    return {"path": path}


def _ttl(cache: Any) -> timedelta | None:
    """The draft's cache ttl, or None while it has no valid cache block."""
    try:
        return parse_ttl(cache["ttl"])
    except (KeyError, TypeError, ValueError):
        return None


def library(
    index: LibraryIndex,
    config_path: str,
    source_path: str,
    cache: Any = None,
    refresh: bool = False,
) -> dict:
    try:
        found = index.get(source_path, config_path, _ttl(cache), refresh)
    except (ValueError, OSError) as e:
        raise ApiError(str(e)) from None
    return {
        "root": found.root,
        "tracks": [[rel, *tags] for rel, tags in found.tracks],
    }


def _preview_matrix(
    index: LibraryIndex, config_path: str, matrix: dict, ttl: timedelta | None
) -> dict:
    """
    What one matrix would copy, as indexes into its library's tracks. Works on a
    half-filled matrix: only the source and the rules that are already valid count.

    O(tracks x rules) per call.
    """
    result: dict = {"matched": [], "excluded": [], "rules": [], "error": None}
    source = matrix.get("source_path")
    if not source:
        return result
    try:
        found = index.get(source, config_path, ttl)
        excludes = MatrixConfig(
            source_path=source,
            destination_path="",
            mp3_files=[],
            exclude_paths=matrix.get("exclude_paths", []),
        ).exclude_paths
        is_excluded = relative_exclusion_test(found.root, excludes)
    except ValidationError as e:
        result["error"] = _problems(e)[0]["message"]
        return result
    except (ValueError, OSError) as e:
        result["error"] = str(e)
        return result

    rules: list[Mp3Match | None] = []
    for raw in matrix.get("mp3_files", []):
        report = {"count": 0, "error": None}
        result["rules"].append(report)
        try:
            rule = Mp3Match.model_validate(raw)
            TagRouter(
                MatrixConfig(source_path=source, destination_path="", mp3_files=[rule])
            ).check_source()
        except ValidationError as e:
            report["error"] = _problems(e)[0]["message"]
            rule = None
        except ValueError as e:
            report["error"] = str(e)
            rule = None
        rules.append(rule)

    for i, (rel, tags) in enumerate(found.tracks):
        if is_excluded(rel):
            result["excluded"].append(i)
            continue
        path = os.path.join(found.root, rel)
        matched = False
        for rule, report in zip(rules, result["rules"], strict=True):
            if rule is not None and entry_matches(tags, path, rule):
                report["count"] += 1
                matched = True
        if matched:
            result["matched"].append(i)
    return result


def preview(index: LibraryIndex, config_path: str, draft: dict) -> dict:
    """Validation problems, path warnings, the YAML, and what each matrix matches."""
    errors: list[dict] = []
    warnings: list[str] = []
    try:
        config = ConfigFile.model_validate(draft)
    except ValidationError as e:
        errors = _problems(e)
    else:
        try:
            config.check_paths()
        except click.ClickException as e:
            warnings.append(e.message)
    ttl = _ttl(draft.get("cache"))
    return {
        "errors": errors,
        "warnings": warnings,
        "yaml": to_yaml(draft),
        "matrices": [
            _preview_matrix(index, config_path, matrix, ttl)
            for matrix in draft.get("matrix", [])
        ],
    }
