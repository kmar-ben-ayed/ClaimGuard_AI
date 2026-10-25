"""Phase 5: the web app's permission map (frontend/src/api/permissions.ts) says exactly what the
API allows each role. The app hides what a role cannot do; if the server's checks change, this
test fails until the map follows."""

import json
import re

from tests.security.support import ApiTestCase, headers, repo_path

ROLE_TOKENS = {"auditor": "auditor", "reviewer": "rev1", "administrator": "admin"}


def frontend_permissions() -> dict[str, list[str]]:
    source = repo_path("frontend/src/api/permissions.ts").read_text(encoding="utf-8")
    block = re.search(r"/\* permissions:begin \*/\s*export const PERMISSIONS = (\{.*?\}) as const;\s*/\* permissions:end \*/",
                      source, re.DOTALL)
    return json.loads(block.group(1))


class PermissionMapTests(ApiTestCase):
    def allowed(self, permission: str, role: str) -> bool:
        who = headers(ROLE_TOKENS[role])
        if permission == "read":
            response = self.client.get("/api/v1/audit/events?limit=1", headers=who)
        elif permission == "review":
            response = self.client.post("/api/v1/reviews", headers=who, json={
                "claim_id": "CG-TEST", "rule_id": "R001", "action": "confirm_issue", "reason": "checked",
                "created_at": "2026-10-25T00:00:00Z", "original_status": "FAIL"})
        else:
            response = self.client.get("/api/v1/users", headers=who)
        self.assertNotIn(response.status_code, (401, 500), response.text[:200])
        return response.status_code != 403

    def test_the_web_apps_map_matches_what_the_api_allows(self):
        permissions = frontend_permissions()
        self.assertEqual(set(permissions), {"read", "review", "administer"})
        for permission, roles in permissions.items():
            for role in ROLE_TOKENS:
                with self.subTest(permission=permission, role=role):
                    self.assertEqual(self.allowed(permission, role), role in roles)

    def test_admin_only_pages_need_the_administer_permission(self):
        source = repo_path("frontend/src/api/permissions.ts").read_text(encoding="utf-8")
        self.assertIn("admin: 'administer'", source)
        self.assertIn("ingest: 'review'", source)
