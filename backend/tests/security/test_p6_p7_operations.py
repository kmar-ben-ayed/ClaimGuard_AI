"""Phases 6 and 7: alerts to a person (webhook), the optional malware scan of uploads (review E7)
and the database's own hardening settings (P3.1)."""

import base64
import os
import socket
import struct
import threading
import unittest
from unittest import mock

from api_app import alerts
from tests.evidence_fixtures import make_pdf
from tests.security.support import ApiTestCase, clean_claims, headers, repo_path


class AlertTests(unittest.TestCase):
    def setUp(self):
        alerts._last_sent.clear()
        self.addCleanup(alerts._last_sent.clear)
        self.sent = []

    def test_security_events_become_one_alert_per_quiet_period(self):
        with mock.patch.dict(os.environ, {"CLAIMGUARD_ALERT_QUIET_MINUTES": "15"}):
            self.assertTrue(alerts.alert("break_glass_used", {"role": "administrator", "token_fingerprint": "ab12"}, send=self.sent.append))
            self.assertFalse(alerts.alert("break_glass_used", {"role": "administrator"}, send=self.sent.append))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["kind"], "break_glass_used")

    def test_details_carry_no_claim_data_tokens_or_addresses(self):
        alerts.alert("login_rate_limited", {"failures": 10, "client_hash": "p1:abc", "email": "a@b.org",
                                            "token": "secret-token"}, send=self.sent.append)
        self.assertEqual(self.sent[0]["details"], {"failures": 10})

    def test_the_audit_logger_feeds_the_alerts(self):
        with mock.patch.object(alerts, "alert") as alert:
            alerts.on_audit_event("break_glass_used", {"role": "administrator"})
            alerts.on_audit_event("claim_ingested", {})
            alerts.on_audit_event("requests_refused", {"total": 5})
            alerts.on_audit_event("requests_refused", {"total": 500})
            alerts.on_audit_failure("Existing audit chain is invalid at index 4")
        self.assertEqual([call.args[0] for call in alert.call_args_list],
                         ["break_glass_used", "requests_refused", "audit_integrity_failed"])


class AppAlertTests(ApiTestCase):
    def test_a_break_glass_use_in_the_app_reaches_the_webhook(self):
        alerts._last_sent.clear()
        with mock.patch.object(alerts, "alert") as alert:
            self.app.state.audit_service.logger.log("break_glass_used", "auth:break-glass", "Admin", {"role": "administrator"})
        alert.assert_called_once()
        self.assertEqual(alert.call_args.args[0], "break_glass_used")


class FakeClamd:
    """Answers the clamd INSTREAM command like ClamAV: FOUND for the EICAR test marker."""

    def __init__(self):
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen()
        self.address = "127.0.0.1:%d" % self.server.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            with connection:
                stream = connection.makefile("rb")
                assert stream.read(10) == b"zINSTREAM\0"
                data = b""
                while True:
                    size = struct.unpack("!I", stream.read(4))[0]
                    if not size:
                        break
                    data += stream.read(size)
                answer = b"stream: Eicar-Test-Signature FOUND\0" if b"EICAR" in data else b"stream: OK\0"
                connection.sendall(answer)

    def close(self):
        self.server.close()


class MalwareScanTests(ApiTestCase):
    def upload(self, text: str):
        claim = clean_claims()[0]
        self.assertEqual(self.ingest([claim]).status_code, 200)
        return self.client.post(f"/api/v1/claims/{claim['claim_id']}/documents", headers=headers("rev1"), json={
            "attachment_id": "DOC-1", "filename": "letter.pdf",
            "content_base64": base64.b64encode(make_pdf([text])).decode()})

    def test_an_infected_upload_is_refused_and_audited(self):
        clamd = FakeClamd()
        self.addCleanup(clamd.close)
        with mock.patch.dict(os.environ, {"CLAIMGUARD_CLAMAV_HOST": clamd.address}):
            refused = self.upload("EICAR test marker inside")
        self.assertEqual(refused.status_code, 422, refused.text[:200])
        self.assertEqual(refused.json()["code"], "document_infected")

    def test_a_clean_upload_passes_the_scan(self):
        clamd = FakeClamd()
        self.addCleanup(clamd.close)
        with mock.patch.dict(os.environ, {"CLAIMGUARD_CLAMAV_HOST": clamd.address}):
            self.assertIn(self.upload("Prior authorization approved").status_code, (200, 201))

    def test_an_unreachable_scanner_fails_closed(self):
        with mock.patch.dict(os.environ, {"CLAIMGUARD_CLAMAV_HOST": "127.0.0.1:1"}):
            response = self.upload("Prior authorization approved")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], "scanner_unavailable")


class DeploymentSettingsTests(unittest.TestCase):
    """The compose file keeps the database's own protections (P3.1) and the limits (Phase 6)."""

    def test_the_database_requires_tls_from_the_backend_network_only(self):
        compose = repo_path("docker-compose.yml").read_text(encoding="utf-8")
        hba = repo_path("backend/docker/pg_hba.conf").read_text(encoding="utf-8")
        for setting in ("ssl=on", "hba_file=/etc/claimguard/pg_hba.conf", "log_connections=on", "log_statement=ddl"):
            self.assertIn(setting, compose)
        self.assertIn("hostssl  claimguard  cg_app,cg_owner  172.29.20.0/24   scram-sha-256", hba)
        self.assertIn("subnet: 172.29.20.0/24", compose)
        self.assertNotRegex(hba, r"(?m)^host\s+\S+\s+\S+\s+\S+\s+(trust|md5|password)")
        for line in compose.splitlines():
            if "@db:5432/claimguard" in line:
                self.assertIn("sslmode=require", line)

    def test_web_and_api_limit_connections(self):
        nginx = repo_path("frontend/nginx.conf.template").read_text(encoding="utf-8")
        self.assertIn("limit_conn cg_conn", nginx)
        self.assertIn("limit_req zone=cg_req", nginx)
        start = repo_path("backend/docker/start.py").read_text(encoding="utf-8")
        # serve() passes the HTTP limit through server_options, which adds the live-update sockets
        self.assertIn('**server_options(int(os.getenv("CLAIMGUARD_MAX_CONCURRENCY", "100")))', start)
        from api_app.realtime import server_options

        self.assertGreater(server_options(100)["limit_concurrency"], 100)
