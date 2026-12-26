#!/usr/bin/env python3
"""Build the deterministic AGPL Corresponding Source tarball.

Stdlib-only so it can run during a minimal Docker image build.
"""

from __future__ import annotations

import argparse
import gzip
import os
import tarfile
from pathlib import Path

REQUIRED_PATHS = ("LICENSE", "pyproject.toml", "src")
INCLUDED_ROOTS = (
    "LICENSE",
    "pyproject.toml",
    "README.md",
    "alembic.ini",
    "Dockerfile",
    "docker-compose.yml",
    ".dockerignore",
    ".env.example",
    "src",
    "deploy",
    "docs",
    "scripts",
)
EXCLUDED_DIRS = {
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".venv",
    "venv",
    "dist",
    "build",
    "data",
}
EXCLUDED_SUFFIXES = (
    ".pyc",
    ".db",
    ".db-wal",
    ".db-shm",
    ".pem",
    ".key",
)


def _is_under(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def is_excluded(relative: Path, output: Path, source_dir: Path) -> bool:
    parts = relative.parts
    name = relative.name
    posix = relative.as_posix()

    if any(part in EXCLUDED_DIRS or part.endswith(".egg-info") for part in parts):
        return True
    if name == output.name and (source_dir / relative).resolve() == output.resolve():
        return True
    if posix in {".env.example", "deploy/.env.prod.example"}:
        return False
    if name == ".env" or name.startswith(".env."):
        return True
    if posix.startswith("data/") or posix.startswith("deploy/data/"):
        return True
    return name.endswith(EXCLUDED_SUFFIXES)


def included_paths(source_dir: Path, output: Path) -> list[Path]:
    missing = [path for path in REQUIRED_PATHS if not (source_dir / path).exists()]
    if missing:
        raise ValueError(f"required source paths missing: {', '.join(missing)}")

    paths: list[Path] = []
    for root_name in INCLUDED_ROOTS:
        root = source_dir / root_name
        if not root.exists():
            continue
        if root.is_symlink() and not _is_under(root, source_dir):
            continue
        if root.is_file() or root.is_symlink():
            if not is_excluded(root.relative_to(source_dir), output, source_dir):
                paths.append(root)
            continue
        for current, dirnames, filenames in os.walk(root, followlinks=False):
            current_path = Path(current)
            kept_dirs = []
            for dirname in sorted(dirnames):
                directory = current_path / dirname
                relative = directory.relative_to(source_dir)
                if directory.is_symlink() and not _is_under(directory, source_dir):
                    continue
                if not is_excluded(relative, output, source_dir):
                    kept_dirs.append(dirname)
            dirnames[:] = kept_dirs
            for filename in sorted(filenames):
                path = current_path / filename
                if path.is_symlink() and not _is_under(path, source_dir):
                    continue
                relative = path.relative_to(source_dir)
                if not is_excluded(relative, output, source_dir):
                    paths.append(path)
    return sorted(set(paths), key=lambda path: path.relative_to(source_dir).as_posix())


def build_tarball(source_dir: Path, output: Path) -> int:
    source_dir = source_dir.resolve()
    output = output.resolve()
    paths = included_paths(source_dir, output)
    if not paths:
        raise ValueError("no source files selected for tarball")

    output.parent.mkdir(parents=True, exist_ok=True)
    with (
        output.open("wb") as raw_file,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw_file, mtime=0) as gzip_file,
        tarfile.open(fileobj=gzip_file, mode="w", format=tarfile.PAX_FORMAT) as archive,
    ):
        for path in paths:
            relative = path.relative_to(source_dir).as_posix()
            info = archive.gettarinfo(str(path), arcname=relative)
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            if info.isfile():
                info.mode = 0o644
                with path.open("rb") as fileobj:
                    archive.addfile(info, fileobj)
            elif info.issym():
                archive.addfile(info)
    return len(paths)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    try:
        count = build_tarball(args.source_dir, args.output)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"error: {exc}\n")
    print(f"wrote {count} source file(s) to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
