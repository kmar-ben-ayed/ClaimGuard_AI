"""Encrypted database backups with retention and an off-site copy (security plan Phase 7).

    python -m db.backup create --out backups/ [--container claimguard-db-1] [--keep-days 30] [--offsite D:/vault]
    python -m db.backup decrypt --in backups/claimguard-20261025-020000.dump.cg1 --out restore.dump
    python -m db.backup check  --in backups/claimguard-20261025-020000.dump.cg1

`create` runs pg_dump (custom format) as the schema owner, from MIGRATION_DATABASE_URL, either
with the local pg_dump or inside the database container, and encrypts the dump with AES-256-GCM
under the backup key derived from CLAIMGUARD_MASTER_KEY (keys.provider). The dump never touches
the disk unencrypted. Backups older than --keep-days are removed; --offsite copies the new file
to a second place (an immutable bucket mounted as a folder, a NAS, a removable disk).

Restore: `decrypt`, then the restore drill (backend/scripts/restore_drill.ps1) or pg_restore.
Run `check` after every backup: it proves the file decrypts and is a PostgreSQL dump. Keep the
master key's own backup (python -m keys.backup) apart from these files: one without the other
is useless, which is the point.

Schedule it daily: cron (`0 2 * * * cd /app && python -m db.backup create ...`) or the Windows
Task Scheduler. docs/DEPLOYMENT_SECURITY.md has the details.
"""

from __future__ import annotations

import argparse
import os
import secrets
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"CGBACKUP1"
SUFFIX = ".dump.cg1"


def _key() -> bytes:
    from keys.provider import provider_from_environment

    provider = provider_from_environment()
    if provider is None:
        raise SystemExit("Set CLAIMGUARD_MASTER_KEY: backups are encrypted with a key derived from it.")
    return provider.backup_key


def encrypt(dump: bytes, key: bytes, label: str) -> bytes:
    nonce = secrets.token_bytes(12)
    return MAGIC + nonce + AESGCM(key).encrypt(nonce, dump, label.encode("utf-8"))


def decrypt(blob: bytes, key: bytes, label: str) -> bytes:
    if not blob.startswith(MAGIC):
        raise SystemExit("Not a ClaimGuard encrypted backup.")
    nonce, sealed = blob[len(MAGIC):len(MAGIC) + 12], blob[len(MAGIC) + 12:]
    try:
        return AESGCM(key).decrypt(nonce, sealed, label.encode("utf-8"))
    except Exception:
        raise SystemExit("The backup does not decrypt: wrong master key, or the file was changed.") from None


# Row-level security is forced on every app table (migration 0004), even for their owner: the
# dump acts as the app's own "system" identity, which the policies let read every row, and asks
# pg_dump to apply the policies instead of refusing. A restore needs the same (see the docs).
BACKUP_IDENTITY = "-c claimguard.role=system -c claimguard.actor=backup"


def _pg_dump(url: str, container: str | None) -> bytes:
    parts = urlsplit(url)
    database = parts.path.lstrip("/")
    if container:
        command = ["docker", "exec", "-e", f"PGPASSWORD={unquote(parts.password or '')}",
                   "-e", f"PGOPTIONS={BACKUP_IDENTITY}", container,
                   "pg_dump", "-Fc", "--enable-row-security", "-U", unquote(parts.username or ""), "-d", database]
        env = None
    else:
        command = ["pg_dump", "-Fc", "--enable-row-security", "-d", url]
        env = {**os.environ, "PGOPTIONS": BACKUP_IDENTITY}
    result = subprocess.run(command, capture_output=True, env=env, check=False)
    if result.returncode != 0 or not result.stdout:
        raise SystemExit("pg_dump failed: " + result.stderr.decode("utf-8", "replace").strip()[:300])
    return result.stdout


def create(out: Path, url: str, container: str | None, keep_days: int, offsite: Path | None) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    name = f"claimguard-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}{SUFFIX}"
    target = out / name
    target.write_bytes(encrypt(_pg_dump(url, container), _key(), name))
    os.chmod(target, 0o600)
    if offsite is not None:
        offsite.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target, offsite / name)
    cutoff = time.time() - keep_days * 86400
    for old in out.glob("claimguard-*" + SUFFIX):
        if old != target and old.stat().st_mtime < cutoff:
            old.unlink()
    return target


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m db.backup", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    make = sub.add_parser("create")
    make.add_argument("--out", type=Path, default=Path("backups"))
    make.add_argument("--container", help="run pg_dump inside this database container")
    make.add_argument("--keep-days", type=int, default=30)
    make.add_argument("--offsite", type=Path)
    make.add_argument("--database-url", default=os.getenv("MIGRATION_DATABASE_URL"))
    plain = sub.add_parser("decrypt")
    plain.add_argument("--in", dest="source", required=True, type=Path)
    plain.add_argument("--out", required=True, type=Path)
    check = sub.add_parser("check")
    check.add_argument("--in", dest="source", required=True, type=Path)
    args = parser.parse_args(argv)

    if args.command == "create":
        if not args.database_url:
            raise SystemExit("Set MIGRATION_DATABASE_URL (the schema owner) or pass --database-url.")
        print(f"Backup written: {create(args.out, args.database_url, args.container, args.keep_days, args.offsite)}")
        return
    dump = decrypt(args.source.read_bytes(), _key(), args.source.name)
    if not dump.startswith(b"PGDMP"):
        raise SystemExit("The file decrypts, but it is not a PostgreSQL dump.")
    if args.command == "decrypt":
        args.out.write_bytes(dump)
        os.chmod(args.out, 0o600)
        print(f"Decrypted to {args.out}: restore it, then delete it.")
    else:
        print(f"{args.source.name}: decrypts, a PostgreSQL dump of {len(dump):,} bytes")


if __name__ == "__main__":
    sys.exit(main())
