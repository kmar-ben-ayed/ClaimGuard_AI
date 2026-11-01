"""Generate and load the synthetic evidence-retrieval demo documents.

  python src/load_demo_documents.py              load the committed demo PDFs into PostgreSQL (DATABASE_URL)
  python src/load_demo_documents.py --generate   regenerate PDFs + manifest first (needs reportlab)
  python src/load_demo_documents.py --verify     run all six scenarios end to end in a scratch database
                                                 (created and dropped through MIGRATION_DATABASE_URL)

All documents are fictional. Uploads go through the API, so they are validated and audited.
"""
import argparse
import base64
import json
import os
import secrets
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import paths  # noqa: F401
from dotenv import load_dotenv
from fastapi.testclient import TestClient

from api_app.main import create_app
from db.scratch import scratch_database
from api_app.security import Principal
from evidence_rag.demo_docs import pick_scenarios, render_pdf
from rule_engine.engine_core import config, load_jsonl

BACKEND_ROOT = Path(__file__).resolve().parents[1]
DEMO_DIR = BACKEND_ROOT / "data" / "demo_documents"
MANIFEST = DEMO_DIR / "manifest.json"
CLAIMS = BACKEND_ROOT / "data" / "development" / "claims.jsonl"
# The loader signs in to the in-process app with a one-off token that exists only for this run,
# so its uploads are audited under its own name like any reviewer's.
LOADER_TOKEN = secrets.token_urlsafe(32)
LOADER = {LOADER_TOKEN: Principal("demo-loader", "reviewer")}
SIGNED_IN = {"Authorization": f"Bearer {LOADER_TOKEN}"}


def generate() -> dict:
    scenarios = pick_scenarios(load_jsonl(CLAIMS), config(BACKEND_ROOT))
    entries = []
    for number, scenario in enumerate(scenarios, start=1):
        filename = f"{number:02d}_{scenario.key}.pdf"
        render_pdf(scenario, DEMO_DIR / filename)
        entries.append({
            "scenario": number,
            "key": scenario.key,
            "title": scenario.title,
            "claim_id": scenario.claim["claim_id"],
            "rule_id": scenario.rule_id,
            "attachment_id": scenario.attachment_id,
            "file": filename,
            "display_filename": scenario.filename,
            "expect_advisory": scenario.expect_advisory,
            "expect_status_hint": scenario.expect_status_hint,
            "expect_warning": scenario.expect_warning,
            "story": scenario.story,
        })
    manifest = {
        "notice": "All demo documents are synthetic and fictional. No real patient information.",
        "source_split": "development",
        "scenarios": entries,
    }
    MANIFEST.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Generated {len(entries)} demo PDFs in {DEMO_DIR}")
    return manifest


def load_manifest(regenerate: bool) -> dict:
    if regenerate or not MANIFEST.exists():
        return generate()
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def upload(client: TestClient, entry: dict) -> dict:
    data = (DEMO_DIR / entry["file"]).read_bytes()
    response = client.post(
        f"/api/v1/claims/{entry['claim_id']}/documents",
        json={"attachment_id": entry["attachment_id"], "filename": entry["display_filename"],
              "content_base64": base64.b64encode(data).decode("ascii")},
        headers=SIGNED_IN,
    )
    if response.status_code != 201:
        raise SystemExit(f"Upload failed for {entry['file']}: {response.status_code} {response.text}")
    return response.json()


def verify(manifest: dict) -> bool:
    claims = {claim["claim_id"]: claim for claim in load_jsonl(CLAIMS)}
    ok = True
    owner_url = os.getenv("MIGRATION_DATABASE_URL", "").strip()
    if not owner_url:
        print("--verify needs MIGRATION_DATABASE_URL to create its scratch database.", file=sys.stderr)
        return False
    with tempfile.TemporaryDirectory() as temp, scratch_database(owner_url, "demo_verify") as scratch_url:
        with patch.dict(os.environ, {
            "CLAIMGUARD_AUDIT_CHECKPOINT_KEY": secrets.token_urlsafe(48),  # a throwaway key for the scratch chain
            "CLAIMGUARD_AUDIT_CHECKPOINT_INITIALIZE": "true",
        }):
            app = create_app(audit_log_path=Path(temp) / "audit.jsonl", load_models_from_environment=False,
                             auth_tokens=LOADER, database_url=scratch_url)
            with TestClient(app, headers=SIGNED_IN) as client:
                def results(claim_id):
                    body = client.post("/api/v1/claims/evaluate", json={"claim": claims[claim_id]}).json()
                    return json.dumps(body["results"], sort_keys=True)

                for entry in manifest["scenarios"]:
                    claim = claims[entry["claim_id"]]
                    before = results(entry["claim_id"])
                    document = upload(client, entry)
                    body = client.post("/api/v1/claims/evidence", json={"claim": claim, "rule_id": entry["rule_id"]},
                                       ).json()
                    after = results(entry["claim_id"])
                    problems = [f"missing advisory {flag}" for flag in entry["expect_advisory"] if flag not in body["advisory"]]
                    hints = {p["signals"]["status_hint"] for p in body["passages"] if p["source"] == "pdf"}
                    if entry.get("expect_status_hint") and entry["expect_status_hint"] not in hints:
                        problems.append(f"status hint {entry['expect_status_hint']} not found (got {sorted(map(str, hints))})")
                    if entry.get("expect_warning") and entry["expect_warning"] not in document["warnings"] \
                            and document["method"] == "none":
                        problems.append(f"missing warning {entry['expect_warning']}")
                    if before != after:
                        problems.append("rule results changed")
                    ok = ok and not problems
                    print(f"{'PASS' if not problems else 'FAIL'}  {entry['scenario']}. {entry['title']:<44} "
                          f"{entry['claim_id']} {entry['rule_id']} {body['finding_status']:<17} "
                          f"advisory={body['advisory']} method={document['method']} warnings={document['warnings']}")
                    for problem in problems:
                        print(f"      - {problem}")
                verification = client.get("/api/v1/audit/verify").json()
                valid = verification.get("status") == "verified"
                print(f"Audit ledger verified: {valid}")
                ok = ok and valid
    return ok


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--generate", action="store_true", help="regenerate the PDFs and manifest (needs reportlab)")
    parser.add_argument("--verify", action="store_true", help="check every scenario in an isolated temporary app")
    args = parser.parse_args()
    manifest = load_manifest(args.generate)
    load_dotenv(BACKEND_ROOT / ".env", override=False)
    if args.verify:
        sys.exit(0 if verify(manifest) else 1)
    app = create_app(load_models_from_environment=False, auth_tokens=LOADER)
    with TestClient(app) as client:
        for entry in manifest["scenarios"]:
            document = upload(client, entry)
            state = "added" if document["created"] else "already present"
            print(f"{entry['scenario']}. {entry['title']}: {entry['claim_id']} / {entry['attachment_id']} ({state})")
    print("Demo documents loaded. Open a listed claim, select the rule's finding and see Supporting passages.")


if __name__ == "__main__":
    main()
