from unittest.mock import patch
from fastapi.testclient import TestClient
from test_gateway_regressions import Base
from app import main, gateway_db, db


class Rejections(Base):
    def setUp(self):
        super().setUp()
        _, self.key, raw, _ = self.make_group_key(self.make_account(), smart_adapt=True)
        self.client = TestClient(main.app, headers={"Authorization": "Bearer "+raw})

    def test_bad_body_and_privacy(self):
        for i, data in enumerate([b'{', b'[]', b'{"model":"deepseek-flash","input":"secret","max_output_tokens":-1}'],1):
            r = self.client.post('/v1/responses', content=data)
            self.assertEqual(r.status_code, 400, r.text)
            logs = gateway_db.list_usage_logs(key_id=self.key['id'])
            self.assertEqual(len(logs), i)
            row = logs[0]
            self.assertEqual(row["request_id"], r.headers["x-request-id"])
            self.assertEqual((row["account_id"], row["cost_od"]), (None,0))
            self.assertNotIn("secret",str(row["price_snapshot"]))
            self.assertIn(row["request_id"],str(row["price_snapshot"]["route"]))
            self.assertNotIn('max_output_tokens',r.text)
            viewer = gateway_db.list_usage_logs(user_id=self.uid,is_superadmin=False)[0]
            self.assertNotIn("price_snapshot", viewer)
            self.assertNotIn("max_output_tokens",viewer["error"])

    def test_no_double_log(self):
        r = self.client.post('/v1/responses',json={"model":"not-permitted","input":"x"})
        self.assertGreaterEqual(r.status_code,400)
        self.assertEqual(len(gateway_db.list_usage_logs(key_id=self.key["id"])),1)
        self.client.post('/v1/responses',headers={"Authorization":"Bearer invalid"},content=b'{')
        self.assertEqual(len(gateway_db.list_usage_logs()),1)

    def test_image_errors_once(self):
        with patch.object(db,"official_keys_enabled",return_value=False):
            for n,prompt in enumerate(["","hello"],1):
                r=self.client.post("/v1/images/generations",json={"model":"deepseek-flash","prompt":prompt})
                self.assertEqual(r.status_code,400 if not prompt else 503)
                rows=gateway_db.list_usage_logs()
                self.assertEqual(len(rows),n)
                self.assertEqual(rows[0]["cost_od"],0)
                self.assertEqual(rows[0]["request_id"],r.headers["x-request-id"])
