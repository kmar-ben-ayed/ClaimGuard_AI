"""T8 part D: how many claims one upload may carry, and what reading them back costs (finding 3, plan P1.2).

Before the fix: one 3.6 MB upload held 3,719 claims, after which GET /claims returned 38 MB and each
review action took 4.8 s. The targets below are the ones P1.2 will set: at most 1,000 claims per
upload, and GET /claims answering one page (at most 100 claims) with a cursor for the next."""

from tests.security.support import ApiTestCase, clean_claims, headers, numbered_copies

MAX_CLAIMS_PER_UPLOAD = 1_000
PAGE_SIZE = 100


class UploadSizeTests(ApiTestCase):
    def test_an_upload_over_the_claim_limit_is_refused(self):
        response = self.ingest(numbered_copies(clean_claims()[0], MAX_CLAIMS_PER_UPLOAD + 1))
        self.assertIn(response.status_code, (413, 422), response.text[:300])

    def test_the_claim_list_is_paged(self):
        self.assertEqual(self.ingest(numbered_copies(clean_claims()[0], PAGE_SIZE + 20)).status_code, 200)
        first = self.client.get("/api/v1/claims", headers=headers("rev1")).json()
        self.assertLessEqual(len(first["claims"]), PAGE_SIZE)
        self.assertTrue(first.get("next_cursor"), "the first page names where the next one starts")

    def test_an_oversized_request_body_is_refused(self):
        body = b"x" * (6 * 1024 * 1024)
        response = self.client.post(
            "/api/v1/ingest/jsonl", content=body, headers={**headers("rev1"), "Content-Type": "application/json"}
        )
        self.assertEqual(response.status_code, 413, response.text[:300])
