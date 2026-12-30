"""Credits enforcement tests with a fake Supabase transport.

The fake mirrors the SQL RPC contract (append-only ledger, idempotency keys,
balance = sum of deltas) so these tests cover the backend logic without a
live Supabase project. Run: python3 -m unittest discover -s tests -v
"""
import os
import unittest

os.environ.update({
    "SUPABASE_URL": "https://example.supabase.co",
    "SUPABASE_SERVICE_ROLE_KEY": "service-key",
    "SUPABASE_ANON_KEY": "anon-key",
    "CREDITS_ENFORCEMENT": "1",
    "CREDITS_PER_CLIP": "10",
    "FREE_CREDITS": "100",
})

from app import credits  # noqa: E402


class FakeSupabase:
    def __init__(self):
        self.rows = []  # dicts: user_id, email, delta, idempotency_key
        self.calls = []

    def balance(self, user_id, email):
        return sum(r["delta"] for r in self.rows
                   if (user_id and r["user_id"] == user_id)
                   or (email and r["email"] == email.lower()))

    def __call__(self, method, url, headers, body=None):
        self.calls.append((method, url, headers, body))
        if url.endswith("/auth/v1/user"):
            if headers.get("Authorization") == "Bearer good-token":
                return 200, {"id": "user-1", "email": "User@Example.com"}
            return 401, {"message": "invalid"}
        assert headers["apikey"] == "service-key", "RPCs must use service role"
        if url.endswith("/rpc/grant_credits"):
            if any(r["idempotency_key"] == body["p_idempotency_key"] for r in self.rows):
                return 200, {"ok": True, "granted": False,
                             "balance": self.balance(body["p_user_id"], body["p_email"])}
            self.rows.append({"user_id": body["p_user_id"], "email": body["p_email"],
                              "delta": body["p_amount"],
                              "idempotency_key": body["p_idempotency_key"]})
            return 200, {"ok": True, "granted": True,
                         "balance": self.balance(body["p_user_id"], body["p_email"])}
        if url.endswith("/rpc/deduct_credits"):
            key = "deduct:" + body["p_job_id"]
            bal = self.balance(body["p_user_id"], body["p_email"])
            if any(r["idempotency_key"] == key for r in self.rows):
                return 200, {"ok": True, "already_charged": True, "balance": bal}
            if bal < body["p_amount"]:
                return 200, {"ok": False, "balance": bal, "required": body["p_amount"]}
            self.rows.append({"user_id": body["p_user_id"], "email": body["p_email"],
                              "delta": -body["p_amount"], "idempotency_key": key})
            return 200, {"ok": True, "already_charged": False, "balance": bal - body["p_amount"]}
        if url.endswith("/rpc/credit_balance"):
            return 200, self.balance(body["p_user_id"], body["p_email"])
        raise AssertionError(url)


class CreditsTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeSupabase()
        credits._transport_override = self.fake
        os.environ["CREDITS_ENFORCEMENT"] = "1"

    def tearDown(self):
        credits._transport_override = None

    def test_requires_sign_in(self):
        with self.assertRaises(credits.CreditError) as ctx:
            credits.charge_for_job("", 3, "job-a")
        self.assertEqual(ctx.exception.status, 401)
        with self.assertRaises(credits.CreditError) as ctx:
            credits.charge_for_job("Bearer bad", 3, "job-a")
        self.assertEqual(ctx.exception.status, 401)

    def test_deducts_per_clip_with_free_grant_once(self):
        charge = credits.charge_for_job("Bearer good-token", 3, "job-1")
        self.assertEqual(charge["credits_charged"], 30)  # 3 clips x 10
        self.assertEqual(charge["balance"], 70)          # 100 free - 30
        charge = credits.charge_for_job("Bearer good-token", 2, "job-2")
        self.assertEqual(charge["balance"], 50)          # free grant not repeated
        grants = [r for r in self.fake.rows if r["idempotency_key"].startswith("free:")]
        self.assertEqual(len(grants), 1)

    def test_same_job_not_double_charged(self):
        credits.charge_for_job("Bearer good-token", 3, "job-1")
        again = credits.charge_for_job("Bearer good-token", 3, "job-1")
        self.assertTrue(again["already_charged"])
        self.assertEqual(again["balance"], 70)

    def test_insufficient_credits_402_and_no_deduction(self):
        with self.assertRaises(credits.CreditError) as ctx:
            credits.charge_for_job("Bearer good-token", 11, "job-big")  # 110 > 100
        self.assertEqual(ctx.exception.status, 402)
        self.assertEqual(ctx.exception.detail["code"], "insufficient_credits")
        self.assertEqual(ctx.exception.detail["required"], 110)
        self.assertEqual(self.fake.balance("user-1", "user@example.com"), 100)

    def test_refund_is_idempotent(self):
        charge = credits.charge_for_job("Bearer good-token", 3, "job-1")
        credits.refund_charge(charge, "job-1")
        credits.refund_charge(charge, "job-1")
        self.assertEqual(self.fake.balance("user-1", "user@example.com"), 100)

    def test_checkout_grant_by_email_merges_with_account(self):
        self.assertTrue(credits.grant_checkout("user@example.com", 1000, "chk-1"))
        self.assertTrue(credits.grant_checkout("user@example.com", 1000, "chk-1"))
        user = credits.verify_user("Bearer good-token")
        self.assertEqual(credits.balance(user), 1100)  # 1000 purchased + 100 free, once

    def test_enforcement_off_allows_anonymous(self):
        os.environ["CREDITS_ENFORCEMENT"] = "0"
        self.assertIsNone(credits.charge_for_job("", 3, "job-x"))

    def test_auto_mode_enforces_only_when_configured(self):
        os.environ["CREDITS_ENFORCEMENT"] = "auto"
        self.assertTrue(credits.enforcement_enabled())
        saved = os.environ.pop("SUPABASE_SERVICE_ROLE_KEY")
        try:
            self.assertFalse(credits.enforcement_enabled())
            os.environ["CREDITS_ENFORCEMENT"] = "1"
            with self.assertRaises(credits.CreditError) as ctx:
                credits.charge_for_job("Bearer good-token", 1, "job-y")
            self.assertEqual(ctx.exception.status, 503)  # fail closed
        finally:
            os.environ["SUPABASE_SERVICE_ROLE_KEY"] = saved


class ApiTest(unittest.TestCase):
    """Job endpoints enforce credits before queueing work."""

    def setUp(self):
        self.fake = FakeSupabase()
        credits._transport_override = self.fake
        os.environ["CREDITS_ENFORCEMENT"] = "1"
        from fastapi.testclient import TestClient
        from app.main import app
        self.client = TestClient(app, raise_server_exceptions=False)

    def tearDown(self):
        credits._transport_override = None

    def test_url_job_401_without_token_402_when_broke_200_when_paid(self):
        payload = {"url": "https://example.com/v.mp4", "clips": 3}
        r = self.client.post("/jobs/url", json=payload)
        self.assertEqual(r.status_code, 401)
        r = self.client.post("/jobs/url", json={**payload, "clips": 11},
                             headers={"Authorization": "Bearer good-token"})
        self.assertEqual(r.status_code, 402)
        self.assertEqual(r.json()["detail"]["code"], "insufficient_credits")
        r = self.client.post("/jobs/url", json=payload,
                             headers={"Authorization": "Bearer good-token"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["credits"]["credits_charged"], 30)
        self.assertEqual(r.json()["credits"]["balance"], 70)

    def test_balance_endpoint(self):
        r = self.client.get("/api/credits/balance",
                            headers={"Authorization": "Bearer good-token"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["balance"], 100)
        self.assertEqual(r.json()["credits_per_clip"], 10)
        self.assertEqual(self.client.get("/api/credits/balance").status_code, 401)

    def test_health_reports_enforcement(self):
        body = self.client.get("/health").json()
        self.assertTrue(body["credits_enforcement"])
        self.assertEqual(body["credits_per_clip"], 10)


if __name__ == "__main__":
    unittest.main()
