import unittest
from pathlib import Path

CONF = (
    Path(__file__).resolve().parents[1]
    / "deploy"
    / "signin-panel-sandbox.conf"
)


def parse_unit(path):
    """Parse a systemd unit/drop-in into {section: {key: [values]}}.

    Comment and blank lines are ignored, so directives mentioned only in
    explanatory comments are not mistaken for active settings.
    """
    sections = {}
    current = None
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip()
            sections.setdefault(current, {})
            continue
        if current is None or "=" not in line:
            continue
        key, value = line.split("=", 1)
        sections[current].setdefault(key.strip(), []).append(value.strip())
    return sections


class SystemdSandboxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sections = parse_unit(CONF)
        cls.service = cls.sections.get("Service", {})

    def values(self, key):
        return self.service.get(key, [])

    def assert_single_value(self, key, expected):
        values = self.values(key)
        self.assertEqual(len(values), 1, f"{key} should be set exactly once")
        self.assertEqual(values[0], expected)

    def test_required_hardening_directives(self):
        expected = {
            "NoNewPrivileges": "true",
            "PrivateTmp": "true",
            "ProtectSystem": "strict",
            "ProtectHome": "true",
            "PrivateDevices": "true",
            "ProtectKernelTunables": "true",
            "ProtectKernelModules": "true",
            "ProtectControlGroups": "true",
            "ProtectHostname": "true",
            "ProtectClock": "true",
            "RestrictSUIDSGID": "true",
            "LockPersonality": "true",
            "RestrictRealtime": "true",
            "SystemCallArchitectures": "native",
            "CapabilityBoundingSet": "",
            "UMask": "0077",
        }
        for key, value in expected.items():
            with self.subTest(key=key):
                self.assert_single_value(key, value)

    def test_read_write_paths_cover_data_and_releases(self):
        tokens = []
        for value in self.values("ReadWritePaths"):
            tokens.extend(value.split())
        self.assertIn("/opt/signin-panel/data", tokens)
        self.assertIn("/opt/signin-panel-releases", tokens)
        self.assertEqual(
            set(tokens),
            {"/opt/signin-panel/data", "/opt/signin-panel-releases"},
        )

    def test_incompatible_sandbox_directives_are_absent(self):
        for key in (
            "PrivateUsers",
            "MemoryDenyWriteExecute",
            "SystemCallFilter",
        ):
            with self.subTest(key=key):
                self.assertNotIn(key, self.service)

    def test_unprivileged_user_and_writable_home(self):
        self.assert_single_value("User", "odai")
        self.assert_single_value("Group", "odai")
        self.assert_single_value("Environment", "HOME=/opt/signin-panel/data/home")

        rw_paths = []
        for value in self.values("ReadWritePaths"):
            rw_paths.extend(value.split())
        home = "/opt/signin-panel/data/home"
        self.assertTrue(
            any(home == path or home.startswith(path.rstrip("/") + "/") for path in rw_paths),
            f"HOME {home} must be inside ReadWritePaths {rw_paths}",
        )


if __name__ == "__main__":
    unittest.main()
