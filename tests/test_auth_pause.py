import time
from unittest.mock import patch
from test_gateway_regressions import Base
from app import db, gateway_db, gateway_router, service, chat


class AuthPause(Base):
    def setUp(self):
        super().setUp()
        self.aid = self.make_account(app="workbuddy")
        self.group, _, _, _ = self.make_group_key(self.aid)

    def probe(self, status="failed", message="登录态已失效（HTTP 401），请重新登录", kind="chat", duration=0):
        return db.insert_run(self.aid,kind,"schedule",status,"ERROR" if status=="failed" else "OK",message,{},duration)

    def paused(self):
        with db.db() as c:
            value = db.dispatch_paused(c,self.aid)
            self.assertEqual(value,db.dispatch_paused_many(c,[self.aid])[self.aid])
        self.assertEqual(gateway_db.get_group(self.group)["members"][0]["_paused"], value)
        return value

    def test_first_failure_persists_until_verified(self):
        self.assertTrue(self.probe()["auth_paused"])
        self.assertTrue(self.paused())
        self.probe("success","ok","image")
        self.probe("success","ok","checkin")
        self.probe("success","ok","test")
        self.probe("success","ok",duration=120000)
        self.assertTrue(self.paused())
        self.probe("success","ok")
        self.assertFalse(self.paused())

    def test_no_false_positives_and_migration(self):
        for _ in range(3):
            self.probe(message="ConnectTimeout")
            self.assertFalse(self.paused())
        self.probe(message="ConnectTimeout")
        self.assertTrue(self.paused())
        self.probe("success","ok")
        self.probe()
        with db.db() as c:
            c.execute("DROP TABLE chat_auth_holds")
        db.init_db()
        self.assertTrue(self.paused())
        self.probe("success","ok")
        db.init_db()
        self.assertFalse(self.paused())

    def test_gateway_auth_vs_network(self):
        for status in (403,429,503):
            self.assertFalse(db.note_chat_auth_error(self.aid,gateway_router.GatewayError("blocked",status_code=status)))
        self.assertFalse(self.paused())
        self.assertTrue(db.note_chat_auth_error(self.aid,gateway_router.GatewayError("expired",status_code=401)))
        self.assertTrue(self.paused())
        self.probe("success","ok")
        self.assertFalse(self.paused())

    def test_auth_during_model_lookup_is_red(self):
        db.save_settings({"test_rule": {"test_type": "model"}})
        with patch.object(chat,"fetch_models_for_account",side_effect=chat.ChatError("登录态已失效（HTTP 401），请重新登录")):
            run=service.run_account_job(self.aid,"test","schedule")
        self.assertEqual((run["kind"],run["status"]),("chat","failed"))
        self.assertTrue(self.paused())
