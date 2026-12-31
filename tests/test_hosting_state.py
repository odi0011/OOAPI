import re
import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.hosting.schema import ACCOUNT_STATES, ensure_schema
from app.hosting.state import (
    LEGAL_TRANSITIONS,
    HostingStateError,
    can_transition,
    transition,
)


TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
INITIAL_TIME = "2026-01-01 00:00:00"
_DEFAULT_OWNER = object()

LEGAL_CASES = (
    ("draft", "pending", "owner", None),
    ("draft", "withdrawn", "owner", None),
    ("pending", "active", "admin", None),
    ("pending", "rejected", "admin", "资料不完整"),
    ("pending", "draft", "owner", None),
    ("pending", "withdrawn", "owner", None),
    ("active", "paused", "owner", None),
    ("active", "suspended", "admin", "违规使用"),
    ("active", "degraded", "system", None),
    ("active", "withdrawn", "owner", None),
    ("paused", "active", "owner", None),
    ("paused", "suspended", "admin", "风险控制"),
    ("paused", "withdrawn", "owner", None),
    ("suspended", "active", "admin", "复核通过"),
    ("suspended", "withdrawn", "owner", None),
    ("degraded", "active", "system", None),
    ("degraded", "paused", "owner", None),
    ("degraded", "suspended", "admin", "持续异常"),
    ("degraded", "withdrawn", "owner", None),
    ("rejected", "draft", "owner", None),
    ("rejected", "withdrawn", "owner", None),
    ("withdrawn", "draft", "owner", None),
)

TYPICAL_ILLEGAL = (
    ("draft", "active"),
    ("draft", "rejected"),
    ("pending", "paused"),
    ("active", "pending"),
    ("active", "draft"),
    ("active", "rejected"),
    ("paused", "pending"),
    ("paused", "degraded"),
    ("suspended", "paused"),
    ("degraded", "pending"),
    ("rejected", "active"),
    ("rejected", "pending"),
    ("withdrawn", "active"),
    ("withdrawn", "pending"),
)


class HostingStateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = sqlite3.connect(Path(tmp.name) / "hosting.db")
        self.addCleanup(self.conn.close)
        ensure_schema(self.conn)
        self.owner_id = 1001
        self.other_id = 1002
        self.admin_id = 1
        self.system_id = 0

    def _add_account(self, aid, state="draft", owner=_DEFAULT_OWNER):
        if owner is _DEFAULT_OWNER:
            owner = self.owner_id
        self.conn.execute(
            """INSERT INTO hosting_accounts(
                   aid, owner, state, created_at, updated_at
               ) VALUES (?, ?, ?, ?, ?)""",
            (aid, owner, state, INITIAL_TIME, INITIAL_TIME),
        )
        return aid

    def _account(self, aid):
        return self.conn.execute(
            "SELECT state, updated_at FROM hosting_accounts WHERE aid = ?", (aid,)
        ).fetchone()

    def _audit_rows(self, aid):
        return self.conn.execute(
            """SELECT from_state, to_state, actor, reason, created_at
                 FROM hosting_transitions
                WHERE aid = ?
                ORDER BY id""",
            (aid,),
        ).fetchall()

    def _actor_for_role(self, role, owner):
        if role == "owner":
            return owner
        if role == "admin":
            return self.admin_id
        return self.system_id

    def _reason_for(self, to_state, reason=None):
        if reason is not None:
            return reason
        if to_state in ("rejected", "suspended"):
            return "测试原因"
        return None

    def test_legal_transition_table_matches_spec(self):
        expected = {
            "draft": {"pending": "owner", "withdrawn": "owner"},
            "pending": {"active": "admin", "rejected": "admin", "draft": "owner", "withdrawn": "owner"},
            "active": {
                "paused": "owner",
                "suspended": "admin",
                "degraded": "system",
                "withdrawn": "owner",
            },
            "paused": {"active": "owner", "suspended": "admin", "withdrawn": "owner"},
            "suspended": {"active": "admin", "withdrawn": "owner"},
            "degraded": {
                "active": "system",
                "paused": "owner",
                "suspended": "admin",
                "withdrawn": "owner",
            },
            "rejected": {"draft": "owner", "withdrawn": "owner"},
            "withdrawn": {"draft": "owner"},
        }
        self.assertEqual(set(LEGAL_TRANSITIONS), set(ACCOUNT_STATES))
        self.assertEqual(LEGAL_TRANSITIONS, expected)
        self.assertEqual(
            sum(len(targets) for targets in LEGAL_TRANSITIONS.values()),
            len(LEGAL_CASES),
        )
        for from_state, targets in expected.items():
            for to_state in targets:
                self.assertTrue(can_transition(from_state, to_state), (from_state, to_state))
        for from_state in ACCOUNT_STATES:
            for to_state in ACCOUNT_STATES:
                allowed = to_state in expected[from_state]
                self.assertEqual(
                    can_transition(from_state, to_state),
                    allowed,
                    (from_state, to_state),
                )
        self.assertFalse(can_transition("unknown", "draft"))
        self.assertFalse(can_transition("draft", "unknown"))
        self.assertFalse(can_transition(None, "draft"))
        self.assertTrue(issubclass(HostingStateError, ValueError))

    def test_all_legal_transitions_update_state_and_write_audit(self):
        for index, (from_state, to_state, role, reason) in enumerate(LEGAL_CASES, 1):
            with self.subTest(from_state=from_state, to_state=to_state):
                aid = 100 + index
                owner = 2000 + index
                self._add_account(aid, from_state, owner=owner)
                actor_id = self._actor_for_role(role, owner)

                result = transition(
                    self.conn, aid, to_state, actor_id, role, reason=reason
                )

                self.assertEqual(result, to_state)
                state, updated_at = self._account(aid)
                self.assertEqual(state, to_state)
                self.assertNotEqual(updated_at, INITIAL_TIME)
                self.assertRegex(updated_at, TIMESTAMP_RE)

                rows = self._audit_rows(aid)
                self.assertEqual(len(rows), 1)
                audit_from, audit_to, actor, audit_reason, created_at = rows[0]
                self.assertEqual(audit_from, from_state)
                self.assertEqual(audit_to, to_state)
                self.assertEqual(actor, str(actor_id))
                self.assertEqual(audit_reason, reason)
                self.assertEqual(created_at, updated_at)
                self.assertRegex(created_at, TIMESTAMP_RE)

    def test_typical_illegal_transitions_are_rejected_without_side_effects(self):
        for index, (from_state, to_state) in enumerate(TYPICAL_ILLEGAL, 1):
            with self.subTest(from_state=from_state, to_state=to_state):
                aid = 300 + index
                self._add_account(aid, from_state)
                owner = self.owner_id
                required_role = LEGAL_TRANSITIONS[from_state].get(to_state)
                if required_role is None:
                    # Any role/actor must fail because the edge itself is illegal.
                    actor_id, role = owner, "owner"
                else:
                    actor_id = self._actor_for_role(required_role, owner)
                    role = required_role

                with self.assertRaises(HostingStateError):
                    transition(
                        self.conn,
                        aid,
                        to_state,
                        actor_id,
                        role,
                        reason=self._reason_for(to_state),
                    )

                self.assertEqual(
                    self._account(aid), (from_state, INITIAL_TIME)
                )
                self.assertEqual(self._audit_rows(aid), [])

        # Unknown destination and self-transition are also illegal.
        aid = self._add_account(350, "active")
        for to_state in ("unknown", "active"):
            with self.assertRaises(HostingStateError):
                transition(self.conn, aid, to_state, self.owner_id, "owner")
        self.assertEqual(self._account(aid), ("active", INITIAL_TIME))
        self.assertEqual(self._audit_rows(aid), [])

    def test_missing_account_is_rejected(self):
        with self.assertRaises(HostingStateError) as ctx:
            transition(self.conn, 9999, "pending", self.owner_id, "owner")
        self.assertIn("不存在", str(ctx.exception))
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM hosting_transitions").fetchone()[0],
            0,
        )

    def test_permission_matrix_rejects_wrong_roles(self):
        for index, (from_state, to_state, required_role, _) in enumerate(
            LEGAL_CASES, 1
        ):
            for wrong_role in ("owner", "admin", "system"):
                if wrong_role == required_role or (to_state == "withdrawn" and wrong_role == "admin"):
                    continue
                with self.subTest(
                    from_state=from_state,
                    to_state=to_state,
                    wrong_role=wrong_role,
                ):
                    aid = 500 + index * 10 + ("owner", "admin", "system").index(wrong_role)
                    self._add_account(aid, from_state)
                    owner = self.owner_id
                    actor_id = self._actor_for_role(wrong_role, owner)
                    with self.assertRaises(HostingStateError) as ctx:
                        transition(
                            self.conn,
                            aid,
                            to_state,
                            actor_id,
                            wrong_role,
                            reason=self._reason_for(to_state),
                        )
                    self.assertIn("权限", str(ctx.exception))
                    self.assertEqual(self._account(aid), (from_state, INITIAL_TIME))
                    self.assertEqual(self._audit_rows(aid), [])

        # Ordinary/unknown roles cannot impersonate admin or system.
        for index, (state, to_state) in enumerate(
            (
                ("pending", "active"),
                ("active", "suspended"),
                ("active", "degraded"),
                ("degraded", "active"),
            ),
            1,
        ):
            aid = 800 + index * 10
            self._add_account(aid, state)
            owner = self.owner_id
            for invalid_role in ("user", "viewer", "superadmin", ""):
                with self.assertRaises(HostingStateError):
                    transition(
                        self.conn,
                        aid,
                        to_state,
                        owner,
                        invalid_role,
                        reason=self._reason_for(to_state),
                    )
                self.assertEqual(self._account(aid), (state, INITIAL_TIME))
                self.assertEqual(self._audit_rows(aid), [])

    def test_owner_actions_require_account_owner_identity(self):
        owner_cases = [
            ("draft", "pending"),
            ("draft", "withdrawn"),
            ("pending", "draft"),
            ("pending", "withdrawn"),
            ("active", "paused"),
            ("active", "withdrawn"),
            ("paused", "active"),
            ("paused", "withdrawn"),
            ("suspended", "withdrawn"),
            ("degraded", "paused"),
            ("degraded", "withdrawn"),
            ("rejected", "draft"),
            ("rejected", "withdrawn"),
            ("withdrawn", "draft"),
        ]
        for index, (from_state, to_state) in enumerate(owner_cases, 1):
            with self.subTest(from_state=from_state, to_state=to_state):
                aid = 900 + index
                self._add_account(aid, from_state, owner=self.owner_id)
                with self.assertRaises(HostingStateError) as ctx:
                    transition(
                        self.conn, aid, to_state, self.other_id, "owner"
                    )
                self.assertIn("权限", str(ctx.exception))
                self.assertEqual(
                    self._account(aid), (from_state, INITIAL_TIME)
                )
                self.assertEqual(self._audit_rows(aid), [])

        # Missing actor identity and unowned rows are not allowed either.
        aid = self._add_account(950, "draft", owner=self.owner_id)
        for actor_id in (None, "", "   "):
            with self.assertRaises(HostingStateError):
                transition(self.conn, aid, "pending", actor_id, "owner")
        self._add_account(951, "draft", owner=None)
        self.assertIsNone(
            self.conn.execute(
                "SELECT owner FROM hosting_accounts WHERE aid = 951"
            ).fetchone()[0]
        )
        with self.assertRaises(HostingStateError):
            transition(self.conn, 951, "pending", None, "owner")
        with self.assertRaises(HostingStateError):
            transition(self.conn, 951, "pending", "None", "owner")
        self.assertEqual(self._account(950), ("draft", INITIAL_TIME))
        self.assertEqual(self._account(951), ("draft", INITIAL_TIME))
        self.assertEqual(self._audit_rows(950), [])
        self.assertEqual(self._audit_rows(951), [])

    def test_admin_actions_reject_owner_and_system_roles(self):
        admin_cases = [
            ("pending", "active"),
            ("pending", "rejected"),
            ("active", "suspended"),
            ("paused", "suspended"),
            ("suspended", "active"),
            ("degraded", "suspended"),
        ]
        for index, (from_state, to_state) in enumerate(admin_cases, 1):
            aid = 1000 + index
            self._add_account(aid, from_state)
            owner = self.owner_id
            for role, actor_id in (
                ("owner", owner),
                ("system", self.system_id),
            ):
                with self.subTest(
                    from_state=from_state, to_state=to_state, role=role
                ):
                    with self.assertRaises(HostingStateError):
                        transition(
                            self.conn,
                            aid,
                            to_state,
                            actor_id,
                            role,
                            reason=self._reason_for(to_state),
                        )
                    self.assertEqual(
                        self._account(aid), (from_state, INITIAL_TIME)
                    )
                    self.assertEqual(self._audit_rows(aid), [])

    def test_system_actions_reject_owner_and_admin_roles(self):
        for index, (from_state, to_state) in enumerate(
            (("active", "degraded"), ("degraded", "active")), 1
        ):
            aid = 1100 + index
            self._add_account(aid, from_state)
            owner = self.owner_id
            for role, actor_id in (
                ("owner", owner),
                ("admin", self.admin_id),
            ):
                with self.subTest(
                    from_state=from_state, to_state=to_state, role=role
                ):
                    with self.assertRaises(HostingStateError):
                        transition(self.conn, aid, to_state, actor_id, role)
                    self.assertEqual(
                        self._account(aid), (from_state, INITIAL_TIME)
                    )
                    self.assertEqual(self._audit_rows(aid), [])

    def test_reject_and_suspend_require_reason(self):
        target_cases = (
            ("pending", "rejected", "admin", self.admin_id),
            ("active", "suspended", "admin", self.admin_id),
            ("paused", "suspended", "admin", self.admin_id),
            ("degraded", "suspended", "admin", self.admin_id),
        )
        for index, (from_state, to_state, role, actor_id) in enumerate(
            target_cases, 1
        ):
            aid = 1200 + index
            self._add_account(aid, from_state)
            for bad_reason in (None, "", "   ", "\n\t"):
                with self.subTest(
                    from_state=from_state,
                    to_state=to_state,
                    reason=bad_reason,
                ):
                    with self.assertRaises(HostingStateError) as ctx:
                        transition(
                            self.conn, aid, to_state, actor_id, role,
                            reason=bad_reason,
                        )
                    self.assertIn("原因", str(ctx.exception))
                    self.assertEqual(
                        self._account(aid), (from_state, INITIAL_TIME)
                    )
                    self.assertEqual(self._audit_rows(aid), [])

        aid = 1250
        self._add_account(aid, "pending")
        transition(
            self.conn, aid, "rejected", self.admin_id, "admin",
            reason="  资料不完整  ",
        )
        rows = self._audit_rows(aid)
        self.assertEqual(rows[0][3], "资料不完整")

    def test_reason_is_optional_for_other_transitions_and_audited(self):
        aid = self._add_account(1300, "active")
        transition(
            self.conn, aid, "paused", self.owner_id, "owner",
            reason="号主主动暂停",
        )
        transition(self.conn, aid, "active", self.owner_id, "owner")

        rows = self._audit_rows(aid)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][:4], ("active", "paused", str(self.owner_id), "号主主动暂停"))
        self.assertEqual(rows[1][:4], ("paused", "active", str(self.owner_id), None))
        self.assertEqual(self._account(aid)[0], "active")

    def test_multiple_transitions_append_audit_history(self):
        aid = self._add_account(1400, "draft")
        chain = (
            ("pending", self.owner_id, "owner", None),
            ("active", self.admin_id, "admin", None),
            ("degraded", self.system_id, "system", None),
            ("suspended", self.admin_id, "admin", "系统降级后停用"),
            ("active", self.admin_id, "admin", "管理员复核恢复"),
        )
        for to_state, actor_id, role, reason in chain:
            self.assertEqual(
                transition(self.conn, aid, to_state, actor_id, role, reason=reason),
                to_state,
            )

        rows = self._audit_rows(aid)
        states = ["draft", "pending", "active", "degraded", "suspended", "active"]
        self.assertEqual(len(rows), len(chain))
        for row, (from_state, to_state) in zip(
            rows, zip(states, states[1:])
        ):
            self.assertEqual(row[0], from_state)
            self.assertEqual(row[1], to_state)
        self.assertEqual(
            [row[2] for row in rows],
            [str(item[1]) for item in chain],
        )
        self.assertEqual(
            [row[3] for row in rows],
            [item[3] for item in chain],
        )
        self.assertEqual(self._account(aid)[0], "active")
        self.assertEqual(self._account(aid)[1], rows[-1][4])

    def test_failed_transition_keeps_existing_audit_and_timestamp(self):
        aid = self._add_account(1500, "draft")
        transition(self.conn, aid, "pending", self.owner_id, "owner")
        state_before, updated_before = self._account(aid)
        audit_before = self._audit_rows(aid)

        with self.assertRaises(HostingStateError):
            transition(self.conn, aid, "paused", self.owner_id, "owner")
        with self.assertRaises(HostingStateError):
            transition(self.conn, aid, "rejected", self.owner_id, "owner")
        with self.assertRaises(HostingStateError):
            transition(self.conn, aid, "active", self.owner_id, "owner")

        self.assertEqual(self._account(aid), (state_before, updated_before))
        self.assertEqual(self._audit_rows(aid), audit_before)
        self.assertEqual(len(audit_before), 1)


if __name__ == "__main__":
    unittest.main()
