"""Transport checks that also run on SQLite-only development machines."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import db, pg


class PostgresAdapter(unittest.TestCase):
    def test_postgres_required_does_not_create_empty_sqlite_db(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            (path / "postgres.required").touch()
            with patch.object(db, "DATA_DIR", path), patch.object(db, "DB_PATH", path / "panel.db"):
                with self.assertRaises(RuntimeError):
                    with db.db():
                        self.fail("missing DSN accepted")
                self.assertFalse(db.DB_PATH.exists())

    def test_literals_and_comments_do_not_consume_parameters(self):
        query, auto = pg.compile_sql("SELECT '?', 'it''s 50%', ? /* ? */ -- ?")
        self.assertEqual(query, "SELECT '?', 'it''s 50%%', %s /* ? */ -- ?")
        self.assertFalse(auto)

    def test_transaction_exclusion_and_conflict_handling(self):
        self.assertIn("pg_advisory_xact_lock", pg.compile_sql("BEGIN IMMEDIATE")[0])
        query, auto = pg.compile_sql("INSERT OR IGNORE INTO runs(id) VALUES(?)")
        self.assertTrue(auto)
        self.assertTrue(query.endswith("ON CONFLICT DO NOTHING RETURNING id"))
        self.assertFalse(pg.compile_sql("INSERT INTO runs(id) VALUES(?) RETURNING id")[1])

    def test_log_facets_use_constant_json_paths(self):
        sql, _ = pg.compile_sql(
            "SELECT json_extract(l.archive_json,'$.client.id') FROM "
            "(SELECT fields AS archive_json FROM odai_log_index) l"
        )
        self.assertIn("#>> '{client,id}'", sql)
