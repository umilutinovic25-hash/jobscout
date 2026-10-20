"""Consistent SQLite backup/restore utilities for the local workflow stores.

SQLite's backup API is used instead of copying a live database file. Restore
refuses to overwrite an existing target, so an operator must choose an empty
directory explicitly and reconcile checkpoint/domain state before resuming.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path
from typing import Any


DB_NAMES = ("workflow.sqlite3", "checkpoints.sqlite3", "sandbox.sqlite3")
MANIFEST_NAME = "manifest.json"


class BackupError(RuntimeError):
    pass


def _integrity_check(conn: sqlite3.Connection) -> None:
    result = conn.execute("PRAGMA integrity_check").fetchone()
    if not result or result[0] != "ok":
        raise BackupError(f"SQLite integrity check failed: {result[0] if result else 'no result'}")


def backup_sqlite(source: str | Path, destination: str | Path) -> None:
    source_path, destination_path = Path(source), Path(destination)
    if not source_path.exists():
        raise BackupError(f"source database does not exist: {source_path}")
    if source_path.resolve() == destination_path.resolve():
        raise BackupError("source and destination must differ")
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    source_conn = sqlite3.connect(str(source_path), timeout=30)
    destination_conn = sqlite3.connect(str(destination_path), timeout=30)
    try:
        _integrity_check(source_conn)
        source_conn.backup(destination_conn)
        _integrity_check(destination_conn)
    finally:
        destination_conn.close()
        source_conn.close()


def backup_data_dir(data_dir: str | Path, output_dir: str | Path) -> dict[str, Any]:
    source_dir, destination_dir = Path(data_dir), Path(output_dir)
    destination_dir.mkdir(parents=True, exist_ok=True)
    files: list[str] = []
    for name in DB_NAMES:
        source = source_dir / name
        if not source.exists():
            continue
        backup_sqlite(source, destination_dir / name)
        files.append(name)
    if not files:
        raise BackupError(f"no workflow databases found in {source_dir}")
    manifest = {"format": 1, "databases": files}
    (destination_dir / MANIFEST_NAME).write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return manifest


def restore_data_dir(backup_dir: str | Path, data_dir: str | Path) -> dict[str, Any]:
    source_dir, destination_dir = Path(backup_dir), Path(data_dir)
    manifest_path = source_dir / MANIFEST_NAME
    if not manifest_path.exists():
        raise BackupError(f"backup manifest does not exist: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    names = manifest.get("databases")
    if manifest.get("format") != 1 or not isinstance(names, list) or not names:
        raise BackupError("invalid workflow backup manifest")
    destination_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        if name not in DB_NAMES or not (source_dir / name).exists():
            raise BackupError(f"invalid database in backup manifest: {name}")
        destination = destination_dir / name
        if destination.exists():
            raise BackupError(f"restore target already exists: {destination}")
        backup_sqlite(source_dir / name, destination)
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Consistent JobScout workflow SQLite backup/restore")
    subparsers = parser.add_subparsers(dest="command", required=True)
    backup_parser = subparsers.add_parser("backup")
    backup_parser.add_argument("--data-dir", type=Path, required=True)
    backup_parser.add_argument("--output-dir", type=Path, required=True)
    restore_parser = subparsers.add_parser("restore")
    restore_parser.add_argument("--backup-dir", type=Path, required=True)
    restore_parser.add_argument("--data-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "backup":
            result = backup_data_dir(args.data_dir, args.output_dir)
        else:
            result = restore_data_dir(args.backup_dir, args.data_dir)
    except (BackupError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
