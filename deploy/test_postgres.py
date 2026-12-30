"""Run existing isolated unittest fixtures against a disposable PostgreSQL schema per case."""
import contextlib
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app import community_api, db, gateway_db, notices, oauth, pg, platform_db, reconciliation, route_checks
from deploy.migrate_postgres import migrate


def run(dsn, names):
    original_init = db.init_db
    original_path = db.DB_PATH
    original_data_dir = db.DATA_DIR
    with psycopg.connect(dsn, autocommit=True) as admin:
        if not admin.info.dbname.endswith(('_test', '_trial')):
            raise ValueError('Use a dedicated _test or _trial database')

        def prepare():
            temp_root = Path(tempfile.gettempdir()).resolve()
            cfg_dir = pg.config_dir().resolve()
            if (
                db.DB_PATH == original_path
                or cfg_dir == Path(original_data_dir).resolve()
                or not Path(db.DB_PATH).resolve().is_relative_to(temp_root)
                or not cfg_dir.is_relative_to(temp_root)
            ):
                raise RuntimeError("Refusing to touch a non-fixture database")
            if pg.configured():
                return original_init()
            original_init()
            gateway_db.ensure_tables()
            platform_db.ensure_tables()
            notices.init()
            route_checks.init()
            reconciliation.init()
            with contextlib.closing(sqlite3.connect(db.DB_PATH)) as src:
                oauth._ensure_oauth_tables(src)
                src.commit()
            schema = "test_" + secrets.token_hex(10)
            admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            def cleanup():
                pg.close_pools()
                admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
            stack.callback(cleanup)
            trial = make_conninfo(dsn, options="-c search_path=" + schema)
            with contextlib.closing(sqlite3.connect(db.DB_PATH)) as src, psycopg.connect(trial) as dst:
                with contextlib.closing(sqlite3.connect(":memory:")) as community:
                    community_api.schema(community)
                    migrate(src, dst, community)
            config = cfg_dir / 'postgres.dsn'
            config.touch(mode=0o600, exist_ok=False)
            config.write_text(trial)
            original_init()

        suite = unittest.defaultTestLoader.loadTestsFromNames(names)
        class Result(unittest.TextTestResult):
            def startTest(self, test):
                stack.enter_context(patch.object(db, "init_db", prepare))
                super().startTest(test)

            def stopTest(self, test):
                stack.close()
                super().stopTest(test)

        with contextlib.ExitStack() as stack:
            return unittest.TextTestRunner(resultclass=Result, verbosity=2).run(suite).wasSuccessful()


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tests'))
    raise SystemExit(0 if run(Path(sys.argv[1]).read_text().strip(), sys.argv[2:]) else 1)
