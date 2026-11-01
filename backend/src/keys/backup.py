"""Back up the master key before anything is encrypted with it (review G6), and prove the backup works.

Losing CLAIMGUARD_MASTER_KEY means losing every encrypted record, so keep a backup apart from
the database backups, and run the drill after every backup and every restore.

    python -m keys.backup export  --out key-backup.json      # encrypted with a passphrase
    python -m keys.backup drill   --in key-backup.json       # decrypts the backup, then a real record with it
    python -m keys.backup split   --in key-backup.json --shares 5 --threshold 3   # any 3 of 5 rebuild it
    python -m keys.backup combine --share a.json --share b.json --share c.json --out key-backup.json

The passphrase comes from CLAIMGUARD_BACKUP_PASSPHRASE, or is asked for. Split custody: give each
share to a different keeper (or safe). The split is Shamir's secret sharing over GF(256), byte by
byte: any `threshold` shares rebuild the backup, and fewer reveal nothing about it. The default
is two shares, both needed.

The same file format serves as CLAIMGUARD_MASTER_KEY_FILE (keys.provider): the app opens it at
start with CLAIMGUARD_MASTER_KEY_PASSPHRASE, so the master key is never in the environment.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import os
import secrets
import sys
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from audit.checkpoint import checkpoint_key

from .provider import MASTER_KEY_ENV, PREVIOUS_MASTER_KEY_ENV, LocalKeyProvider, provider_from_environment
from .vault import is_sealed, seal, unseal

FORMAT = "claimguard-key-backup/1"
SHARE_FORMAT = "claimguard-key-share/2"
SCRYPT = {"n": 2**17, "r": 8, "p": 1}


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _passphrase(confirm: bool) -> bytes:
    given = os.getenv("CLAIMGUARD_BACKUP_PASSPHRASE")
    if given:
        phrase = given
    else:
        phrase = getpass.getpass("Backup passphrase: ")
        if confirm and getpass.getpass("Again: ") != phrase:
            raise SystemExit("The passphrases differ.")
    if len(phrase) < 16:
        raise SystemExit("Use a passphrase of at least 16 characters.")
    return phrase.encode("utf-8")


def _kdf(passphrase: bytes, salt: bytes, params: dict) -> bytes:
    return hashlib.scrypt(passphrase, salt=salt, n=params["n"], r=params["r"], p=params["p"], dklen=32,
                          maxmem=2 * 128 * params["n"] * params["r"] + 16 * 1024 * 1024)


def export_backup(master: str, previous: str | None, passphrase: bytes) -> dict:
    provider = LocalKeyProvider(master.encode(), previous.encode() if previous else None)
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
    secret = json.dumps({"master": master, "previous": previous}).encode("utf-8")
    header = {"format": FORMAT, "kdf": "scrypt", **SCRYPT, "salt": _b64(salt), "nonce": _b64(nonce),
              "kek_id": provider.kek_id, "root_public_key": provider.root_public_hex()}
    aad = json.dumps(header, sort_keys=True).encode("utf-8")  # the header cannot be changed unnoticed
    ciphertext = AESGCM(_kdf(passphrase, salt, header)).encrypt(nonce, secret, aad)
    return {**header, "ciphertext": _b64(ciphertext)}


def open_backup(backup: dict, passphrase: bytes) -> dict:
    if backup.get("format") != FORMAT:
        raise SystemExit("Not a ClaimGuard key backup.")
    header = {key: value for key, value in backup.items() if key != "ciphertext"}
    aad = json.dumps(header, sort_keys=True).encode("utf-8")
    key = _kdf(passphrase, base64.b64decode(backup["salt"]), backup)
    try:
        secret = AESGCM(key).decrypt(base64.b64decode(backup["nonce"]), base64.b64decode(backup["ciphertext"]), aad)
    except Exception:
        raise SystemExit("The backup does not open: wrong passphrase, or the file was changed.") from None
    return json.loads(secret)


def drill(backup: dict, passphrase: bytes, database_url: str | None) -> list[str]:
    """Open the backup, rebuild the keys from it and prove they decrypt; the report lines."""
    secret = open_backup(backup, passphrase)
    restored = LocalKeyProvider(secret["master"].encode(), (secret["previous"] or "").encode() or None)
    report = [f"backup opens: KEK {restored.kek_id}, audit root {restored.root_public_hex()[:16]}..."]
    if restored.kek_id != backup["kek_id"] or restored.root_public_hex() != backup["root_public_key"]:
        raise SystemExit("The backup's keys do not match its own header.")
    probe = {"drill": secrets.token_hex(8)}
    if unseal(seal(probe, "drill/probe", restored), "drill/probe", restored) != probe:
        raise SystemExit("The restored keys cannot encrypt and decrypt.")
    report.append("restored keys encrypt and decrypt a probe record")
    live = provider_from_environment()
    if live is not None:
        if live.kek_id != restored.kek_id:
            report.append(f"WARNING: the running key ({live.kek_id}) is not the one in this backup ({restored.kek_id})")
        else:
            report.append("the backup holds the key the app runs with")
    if database_url:
        from db.sql import Sql

        row = Sql(database_url).query_one("SELECT claim_id, claim FROM claims ORDER BY seq LIMIT 1")
        if row is None or not is_sealed(json.loads(row[1])):
            report.append("no encrypted claim in the database yet to decrypt")
        else:
            unseal(json.loads(row[1]), f"claims/{row[0]}/claim", restored)
            report.append(f"the backup decrypts stored claim {row[0]}")
    return report


def _gf_mul(a: int, b: int) -> int:
    """Multiplication in GF(256) with the AES polynomial."""
    product = 0
    while b:
        if b & 1:
            product ^= a
        a = ((a << 1) ^ 0x11B) if a & 0x80 else a << 1
        b >>= 1
    return product


def _gf_inverse(a: int) -> int:
    result, power, exponent = 1, a, 254  # a^254 = a^-1 in GF(256)
    while exponent:
        if exponent & 1:
            result = _gf_mul(result, power)
        power = _gf_mul(power, power)
        exponent >>= 1
    return result


def split(backup: dict, shares: int = 2, threshold: int = 2) -> list[dict]:
    """Shamir shares of the backup: any `threshold` of the `shares` rebuild it (review G6)."""
    if not 2 <= threshold <= shares <= 255:
        raise SystemExit("Need 2 <= threshold <= shares <= 255.")
    raw = json.dumps(backup, sort_keys=True).encode("utf-8")
    fingerprint = hashlib.sha256(raw).hexdigest()[:16]
    outputs = [bytearray() for _ in range(shares)]
    for byte in raw:
        coefficients = [byte, *secrets.token_bytes(threshold - 1)]  # a random polynomial with f(0) = byte
        for index in range(shares):
            x, y = index + 1, 0
            for coefficient in reversed(coefficients):  # Horner
                y = _gf_mul(y, x) ^ coefficient
            outputs[index].append(y)
    return [{"format": SHARE_FORMAT, "share": index + 1, "threshold": threshold, "of": fingerprint, "data": _b64(bytes(data))}
            for index, data in enumerate(outputs)]


def combine(*shares: dict) -> dict:
    """The backup from at least `threshold` distinct shares of it (Lagrange interpolation at 0)."""
    if (not shares or any(share.get("format") != SHARE_FORMAT for share in shares)
            or len({share["of"] for share in shares}) != 1 or len({share["share"] for share in shares}) != len(shares)):
        raise SystemExit("These are not distinct shares of one backup.")
    if len(shares) < shares[0]["threshold"]:
        raise SystemExit(f"This backup needs {shares[0]['threshold']} shares; {len(shares)} given.")
    xs = [share["share"] for share in shares]
    weights = []
    for x in xs:
        weight = 1
        for other in xs:
            if other != x:
                weight = _gf_mul(weight, _gf_mul(other, _gf_inverse(other ^ x)))
        weights.append(weight)
    columns = [base64.b64decode(share["data"]) for share in shares]
    raw = bytes(_reduce_xor(_gf_mul(w, column[i]) for w, column in zip(weights, columns)) for i in range(len(columns[0])))
    if hashlib.sha256(raw).hexdigest()[:16] != shares[0]["of"]:
        raise SystemExit("The shares do not rebuild the backup.")
    return json.loads(raw)


def _reduce_xor(values) -> int:
    total = 0
    for value in values:
        total ^= value
    return total


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m keys.backup", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("export").add_argument("--out", required=True, type=Path)
    run = sub.add_parser("drill")
    run.add_argument("--in", dest="source", required=True, type=Path)
    run.add_argument("--database-url", default=os.getenv("DATABASE_URL"))
    divide = sub.add_parser("split")
    divide.add_argument("--in", dest="source", required=True, type=Path)
    divide.add_argument("--shares", type=int, default=2)
    divide.add_argument("--threshold", type=int, default=2)
    joined = sub.add_parser("combine")
    joined.add_argument("--share", action="append", required=True, type=Path)
    joined.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)

    if args.command == "export":
        master = os.getenv(MASTER_KEY_ENV, "")
        if not checkpoint_key(master, MASTER_KEY_ENV):
            raise SystemExit(f"Set {MASTER_KEY_ENV} first.")
        backup = export_backup(master.strip(), os.getenv(PREVIOUS_MASTER_KEY_ENV, "").strip() or None, _passphrase(True))
        args.out.write_text(json.dumps(backup, indent=2), encoding="utf-8")
        print(f"Wrote {args.out}. Store it apart from the database backups, then run the drill.")
    elif args.command == "drill":
        for line in drill(json.loads(args.source.read_text(encoding="utf-8")), _passphrase(False), args.database_url):
            print(line)
    elif args.command == "split":
        backup = json.loads(args.source.read_text(encoding="utf-8"))
        for share in split(backup, args.shares, args.threshold):
            path = args.source.with_name(f"{args.source.stem}.share{share['share']}.json")
            path.write_text(json.dumps(share, indent=2), encoding="utf-8")
            print(f"Wrote {path}: give it to one keeper only.")
    else:
        shares = [json.loads(path.read_text(encoding="utf-8")) for path in args.share]
        args.out.write_text(json.dumps(combine(*shares), indent=2), encoding="utf-8")
        print(f"Rebuilt {args.out}. Run the drill on it.")


if __name__ == "__main__":
    sys.exit(main())
