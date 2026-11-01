# Deploying ClaimGuard securely

What to do, in order, to run ClaimGuard on a server rather than a laptop. The controls themselves
are described in [SECURITY_NOTE.md](SECURITY_NOTE.md) and [AUDIT_LOG.md](AUDIT_LOG.md).

## 1. The server

- A supported Linux with automatic security updates (`unattended-upgrades` on Debian/Ubuntu).
- Disk encryption for the volume that holds Docker's data (LUKS, or the cloud provider's
  encrypted volumes): database files, backups and secrets volumes all live there.
- Firewall: open 80 and 443 only (and SSH from your own address). Everything else in
  `docker-compose.yml` already listens on 127.0.0.1 or on internal Docker networks.
- SSH with keys only: `PasswordAuthentication no`, `PermitRootLogin no`.

## 2. Start it behind HTTPS

```bash
CG_DOMAIN=claims.example.org \
CG_PUBLIC_URL=https://claims.example.org \
CG_PUBLIC_API_URL=https://claims.example.org \
docker compose --profile tls up -d --build
```

The `proxy` service (Caddy, `deploy/Caddyfile`) gets and renews the certificate, adds HSTS,
limits request bodies to 6 MB, sets timeouts, and sends `/api` to the API and the rest to the
web app. Over HTTPS the session cookie is `Secure`; the API trusts `X-Forwarded-*` only from the
proxy's fixed address. Remove the `127.0.0.1` port mappings of `backend` and `frontend` if
nothing on the server itself needs them.

## 3. Secrets and keys

On the first start the `secrets` service writes random secrets into two volumes: `owner-secrets`
(database superuser and schema owner, mounted only by the database and the one-shot `migrate`
service) and `app-secrets` (what the API needs). To manage them yourself, set them in `.env`:
`CG_SUPERUSER_PASSWORD`, `CG_OWNER_PASSWORD`, `CG_APP_PASSWORD`, `CG_CHECKPOINT_KEY`,
`CG_MASTER_KEY`, `CG_INVITATION_KEY`, `CG_ADMIN_PASSWORD`. Keys must be random:
`python -c "import secrets; print(secrets.token_urlsafe(48))"`.

Then, before any real data arrives:

1. **Back up the master key** and prove the backup works (review G6):
   ```bash
   docker compose exec backend python docker/start.py run keys.backup export --out /tmp/key-backup.json
   docker compose exec backend python docker/start.py run keys.backup drill --in /tmp/key-backup.json
   docker compose exec backend python docker/start.py run keys.backup split --in /tmp/key-backup.json
   ```
   Give the two shares to two different people, copy them off the server, delete the files.
   With more keepers, `split --shares 5 --threshold 3`: any three rebuild it, two reveal nothing.
   To keep the master key out of the environment altogether, give the app the exported file
   itself: `CLAIMGUARD_MASTER_KEY_FILE` plus `CLAIMGUARD_MASTER_KEY_PASSPHRASE_FILE`.
2. **Pin the audit root**: the first start writes it to `root_public_key.txt` in the
   audit-digests volume and refuses any other master key after that. On a server, also set
   `CLAIMGUARD_AUDIT_ROOT_PUBLIC_KEY` to it (`python -m audit.epochs root`), so the pin does not
   live only on the server it protects.
3. Read the first administrator's password once
   (`docker compose exec backend cat /run/claimguard/admin_password`), sign in, change it.

## 4. Upgrading a database created before this version

Migrations 0002 to 0005 apply automatically and move existing claims into `app.claims`. Then
encrypt what was stored before encryption existed, as the app's login, after the key backup:

```bash
docker compose exec backend python docker/start.py run keys.reencrypt
```

It works in small batches while the app runs; run it again after any interruption (tested: a
run killed half-way finishes the rest the second time). `--decrypt` is the way back. When it has
finished, set `CLAIMGUARD_REQUIRE_SEALED=true`, so a plaintext row is refused instead of read.

**The database's own settings changed in this version** (P3.1): TLS with a certificate the
`secrets` service makes, `backend/docker/pg_hba.conf` (only `cg_app` and `cg_owner`, only from
the internal network, only over TLS), and connection and schema-change logging. An existing
volume has no certificate yet: `docker compose up` creates one; if the database refuses to
start, recreate the volumes (`docker compose down -v`) or run the `secrets` service once. A Compose database volume created before this version has a superuser schema
owner and its old passwords: either start fresh (`docker compose down -v`), or put the old
passwords in `.env` (`CG_OWNER_PASSWORD`, `CG_APP_PASSWORD`, `CG_SUPERUSER_PASSWORD=` the old
owner's) and make the owner an ordinary role by hand:
`ALTER ROLE cg_owner NOSUPERUSER NOBYPASSRLS CREATEROLE;` as the superuser.

## 5. Backups

With Docker Compose: `docker compose --profile backup up -d` adds the `backup` service. Every
`CG_BACKUP_EVERY_HOURS` (24) it writes an encrypted dump to the `db-backups` volume, checks that
it decrypts, removes ones older than `CG_BACKUP_KEEP_DAYS` (30), and sends an alert if it fails.
Copy that volume off the server, or mount an off-site folder and set
`CLAIMGUARD_BACKUP_OFFSITE_DIR`.

Without Compose, daily, encrypted, kept 30 days, with a copy somewhere else:

```bash
# cron, as a user that can run docker. /etc/claimguard/backup.env (mode 600, owned by that user)
# holds CLAIMGUARD_MASTER_KEY and MIGRATION_DATABASE_URL: secrets never go in the crontab itself.
0 2 * * * cd /srv/claimguard/backend && set -a && . /etc/claimguard/backup.env && set +a && \
  PYTHONPATH=src python -m db.backup create --out /srv/backups --container claimguard-db-1 --offsite /mnt/offsite-bucket
```

Use an off-site target that refuses deletion for the retention period (object lock / WORM
storage). After each backup run `python -m db.backup check --in <file>`, and once a month a real
restore (`decrypt`, then `backend/scripts/restore_drill.ps1` or `pg_restore` with
`PGOPTIONS="-c claimguard.role=system"`). The master key's backup (step 3) is kept apart from
these files: one without the other is useless.

## 6. Watching it

Set `CG_ALERT_WEBHOOK` (a chat channel's incoming webhook, an on-call service): the API posts an
alert when the audit history does not verify, a break-glass token is used, an address reaches the
sign-in limit, an epoch ends without its closing stamp, refused requests burst
(`CLAIMGUARD_ALERT_REFUSED_BURST`, 100 per window) or a backup fails; at most one per kind every
15 minutes, with counts and hashes only. Set `CG_AUDIT_DIGEST_WEBHOOK` too: each finished day's
audit digest is written to the audit-digests volume and posted there, so a copy lives off the
server.

Also alert on these log lines (the API logs to stdout; ship them to your log system):

| Log | Means |
|---|---|
| `Audit chain verification FAILED` | History was changed; writes are now refused. Follow the recovery steps in AUDIT_LOG.md |
| `Break-glass token ... used` | An emergency token was used |
| `claimguard.access` with many `"status":401/403/429` from one `client` | Guessing or probing |
| audit events `login_rate_limited`, `requests_refused`, `login_failed_summary` | The same, in the audit trail |
| `Encrypted data could not be read` | Wrong master key, or a ciphertext was moved |
| `The app's clock is ... away from the database's` | Stamps would carry a wrong time; fix the server's time sync |
| audit event `ai_model_calls` jumping | A leaked model key or a runaway loop (review E6) |
| PostgreSQL `connection authorized` / `disconnection` lines, `statement:` DDL lines | Who connected, and every schema change (P3.1) |

For a full statement audit in PostgreSQL, use an image with the `pgaudit` extension, add
`-c shared_preload_libraries=pgaudit -c pgaudit.log=write,ddl,role` to the `db` command, and
`CREATE EXTENSION pgaudit;` once as the superuser. The default image does not include it, so the
default setup logs connections and DDL only.

Each access line carries a `request_id` (also returned as `X-Request-ID`) and no personal data.
Publish the daily audit digest (`python -m audit.epochs digest --day YYYY-MM-DD`) to a place the
server cannot edit, every day.

## 7. The AI provider

Explanations and rule drafting send pseudonymised finding data to `OPENAI_BASE_URL`, which must
be on `CLAIMGUARD_AI_ALLOWED_HOSTS` and use HTTPS. With real patient data, use a provider under a
data-processing agreement with no retention and no training on your data, set a monthly spend
cap with the provider, or point both features at a model on your own network
(`CLAIMGUARD_AI_ALLOWED_HOSTS=models.internal`). The app works without any model.
`CG_AI_MAX_CALLS_PER_HOUR` (500) is the app's own cap: past it, explanations fall back to the
engine's text and drafting stops until the hour is over. Every five minutes the number of calls by
feature and model goes into the audit log as `ai_model_calls`.

**Uploaded documents.** PDFs are parsed in their own process with time, memory and CPU limits and
no network. To scan them for malware too, run a ClamAV container on the backend network
(`clamav/clamav`, port 3310) and set `CG_CLAMAV_HOST=clamav:3310`: an infected file is refused
and audited, and while the scanner is down uploads are refused rather than accepted unscanned.

## Limits on connections

nginx allows each address 20 open connections and 20 requests a second (bursts of 60), and takes
the client's address from the TLS proxy only. Each API process handles `CG_MAX_CONCURRENCY` (100)
requests at once and answers 503 past that; idle keep-alive connections close after 5 seconds.
The request budgets per caller and per address (`api_app/rate_limits.py`) apply on top.

## Signed images

On every push to `main`, CI pushes both images to `ghcr.io/<owner>/<repo>-backend` and
`-frontend` and signs them with Sigstore keyless signing (`.github/workflows/security.yml`). Before
deploying an image, check it came from this repository's CI:

```bash
cosign verify ghcr.io/OWNER/REPO-backend@sha256:<digest> \
  --certificate-identity-regexp 'https://github.com/OWNER/REPO/.github/workflows/security.yml@refs/heads/main' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

Branch protection on `main` (reviews, required checks) and signed commits are repository
settings on GitHub; turn them on there.

## 8. Keeping it patched

CI runs `pip-audit`, `npm audit`, `gitleaks` and `trivy` on every push and weekly; Dependabot
proposes updates weekly. After merging a Python update, regenerate `backend/requirements.lock`
(the command is at its top). Install the pre-commit hook once per clone
(`pip install pre-commit && pre-commit install`) so a secret never reaches a commit.
