"""Transport checks that also run on SQLite-only development machines."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import db, dot_bridge, oauth, pg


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
        sql, _ = pg.compile_sql(
            "SELECT l.* FROM gateway_usage_logs l JOIN odai_log_index idx ON idx.log_id=l.id "
            "WHERE json_extract(l.archive_json,'$.client.id')=?"
        )
        self.assertIn("idx.fields #>> '{client,id}'", sql)

    def test_db_path_redirect_does_not_leak_to_default_postgres_dir(self):
        with tempfile.TemporaryDirectory() as prod_root, tempfile.TemporaryDirectory() as test_root:
            prod_dir = Path(prod_root)
            test_dir = Path(test_root)
            (prod_dir / "postgres.required").touch()
            (prod_dir / "postgres.dsn").write_text("dbname=prod_live")
            with (
                patch.object(db, "_DEFAULT_DATA_DIR", prod_dir),
                patch.object(db, "_DEFAULT_DB_PATH", prod_dir / "panel.db"),
                patch.object(db, "DATA_DIR", prod_dir),
                patch.object(db, "DB_PATH", test_dir / "panel.db"),
            ):
                self.assertEqual(pg.config_dir(), test_dir)
                self.assertFalse(pg.configured())
                (test_dir / "postgres.required").touch()
                self.assertTrue(pg.configured())

    def test_oauth_and_dot_bridge_schema_guards_skip_ddl_on_postgres(self):
        class FakePgConn:
            postgres = True

            def execute(self, *_args, **_kwargs):
                raise AssertionError("SQLite DDL must not run on PostgreSQL")

            def executescript(self, *_args, **_kwargs):
                raise AssertionError("SQLite executescript must not run on PostgreSQL")

        conn = FakePgConn()
        oauth._ensure_oauth_tables(conn)
        dot_bridge.ensure_schema(conn)
