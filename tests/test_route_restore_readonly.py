from unittest import TestCase
from unittest.mock import patch

from app import route_checks


class RestoreTest(TestCase):
    def test_persistent_restart_does_not_replay_successes(self):
        with patch.object(route_checks.router, "health_tracker") as tracker, patch.object(route_checks.db, "db") as db:
            tracker.persistent = True
            route_checks.restore()
            tracker.refresh.assert_called_once_with()
            tracker.outcome.assert_not_called()
            db.assert_not_called()
