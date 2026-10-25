"""Local secrets for docker-compose.yml: random values written once to two Docker volumes.

Run by the one-shot `secrets` service before anything else starts. Each secret is a file. The
owner volume is mounted only by the database and the one-shot `migrate` service; the API itself
mounts only the app volume, so a takeover of the API finds no owner or superuser password.

A value given in the environment (CG_OWNER_PASSWORD and so on, from a .env file next to
docker-compose.yml) is written as given; otherwise an existing file is kept, and a missing one
gets a new random value. Nothing is printed.

    owner volume:
      superuser_password   PostgreSQL's bootstrap superuser (used only on the first start)
      owner_password       the schema owner (cg_owner): migrations only
      server.crt, server.key   the database's TLS certificate (self-signed, for "db"; plan P3.1)
    app volume:
      app_password         the API's database login (cg_app)
      checkpoint_key       signs the audit chain's head (CLAIMGUARD_AUDIT_CHECKPOINT_KEY)
      master_key           encryption at rest, keyed hashes, audit root (CLAIMGUARD_MASTER_KEY)
      invitation_key       encrypts invitation links in the outbox (INVITATION_OUTBOX_KEY, a Fernet key)
      admin_password       the first administrator's password (read it with the command in docs/RUNNING.md)
"""

import base64
import os
import secrets
import sys
from pathlib import Path

OWNER_SECRETS = {
    "superuser_password": ("CG_SUPERUSER_PASSWORD", lambda: secrets.token_urlsafe(32)),
    "owner_password": ("CG_OWNER_PASSWORD", lambda: secrets.token_urlsafe(32)),
}
APP_SECRETS = {
    "app_password": ("CG_APP_PASSWORD", lambda: secrets.token_urlsafe(32)),
    "checkpoint_key": ("CG_CHECKPOINT_KEY", lambda: secrets.token_urlsafe(48)),
    "master_key": ("CG_MASTER_KEY", lambda: secrets.token_urlsafe(48)),
    "invitation_key": ("CG_INVITATION_KEY", lambda: base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()),
    "admin_password": ("CG_ADMIN_PASSWORD", lambda: secrets.token_urlsafe(18)),
}


def write(folder: Path, wanted: dict) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o755)
    for name, (variable, generate) in wanted.items():
        path = folder / name
        given = os.getenv(variable, "").strip()
        if given or not path.exists():
            if path.exists():
                os.chmod(path, 0o644)
            path.write_text(given or generate(), encoding="utf-8")
        # Readable by the database's and the API's own users; each volume is mounted only where needed.
        os.chmod(path, 0o444)


POSTGRES_UID = 999  # the postgres user in the database image; it must own its TLS key


def write_tls(folder: Path) -> None:
    """A self-signed certificate for the database, made once. Connections inside the stack are
    encrypted with it (sslmode=require); put a CA-issued one in its place for a real server."""
    key_path, cert_path = folder / "server.key", folder / "server.crt"
    if key_path.exists() and cert_path.exists():
        return
    from datetime import datetime, timedelta, timezone

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "db")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=825))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("db")]), critical=False)
            .sign(key, hashes.SHA256()))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    os.chown(key_path, POSTGRES_UID, POSTGRES_UID)
    os.chmod(key_path, 0o600)  # PostgreSQL refuses a key others can read
    os.chmod(cert_path, 0o444)


def main(owner_folder: Path, app_folder: Path) -> None:
    write(owner_folder, OWNER_SECRETS)
    write_tls(owner_folder)
    write(app_folder, APP_SECRETS)
    print("local secrets ready", flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "/secrets/owner"),
         Path(sys.argv[2] if len(sys.argv) > 2 else "/secrets/app"))
