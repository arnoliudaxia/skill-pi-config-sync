import json
import sys
import tempfile
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))
import pi_sync  # noqa: E402


def src(value):
    if value is None:
        return pi_sync.Source()
    if isinstance(value, bytes):
        return pi_sync.Source(value)
    return pi_sync.Source(json.dumps(value, ensure_ascii=False).encode())


class SyncCoreTests(unittest.TestCase):
    def test_json_format_only_difference_is_unchanged(self):
        local = pi_sync.Source(b'{"a": 1, "b": [2]}')
        remote = pi_sync.Source(b'{\n  "b": [2], "a": 1\n}\n')
        plan = pi_sync.plan_file("models.json", local, remote)
        self.assertEqual(plan["action"], "unchanged")
        self.assertFalse(plan["automatic"])
        self.assertFalse(plan["conflicts"])

    def test_auth_newer_expiry_updates_older_side(self):
        local = src({"x": {"type": "oauth", "expires": 2000000000000, "access": "LOCAL_SECRET"}})
        remote = src({"x": {"type": "oauth", "expires": 1000000000000, "access": "REMOTE_SECRET"}})
        plan = pi_sync.plan_file("auth.json", local, remote)
        self.assertEqual(plan["automatic"][0]["action"], "update_remote")
        out_local, out_remote = pi_sync.compute_file_outputs("auth.json", local, remote, plan, {})
        self.assertEqual(json.loads(out_remote), json.loads(local.data))
        self.assertNotIn("LOCAL_SECRET", json.dumps(plan))
        self.assertNotIn("REMOTE_SECRET", json.dumps(plan))

    def test_auth_sentinel_is_conflict(self):
        local = src({"x": {"expires": pi_sync.EXPIRES_SENTINEL, "key": "LOCAL_SECRET"}})
        remote = src({"x": {"expires": 2000000000000, "key": "REMOTE_SECRET"}})
        plan = pi_sync.plan_file("auth.json", local, remote)
        self.assertEqual(len(plan["conflicts"]), 1)

    def test_settings_ignores_non_whitelist_and_union_list(self):
        local = src({"defaultModel": "a", "packages": ["one"], "theme": "local", "localOnly": 1})
        remote = src({"defaultModel": "a", "packages": ["two"], "theme": "remote", "remoteOnly": 2})
        plan = pi_sync.plan_file("settings.json", local, remote)
        ids = {x["id"] for x in plan["conflicts"]}
        self.assertIn("settings.json:field:packages", ids)
        self.assertNotIn("settings.json:field:theme", ids)
        out_local, out_remote = pi_sync.compute_file_outputs(
            "settings.json", local, remote, plan,
            {"settings.json:field:packages": "union"},
        )
        self.assertEqual(json.loads(out_local)["packages"], ["one", "two"])
        self.assertEqual(json.loads(out_remote)["packages"], ["one", "two"])
        self.assertEqual(json.loads(out_local)["theme"], "local")
        self.assertEqual(json.loads(out_remote)["theme"], "remote")

    def test_web_search_reports_types_only(self):
        local = src({"ssrf": True, "apiKey": "LOCAL_SECRET"})
        remote = src({"ssrf": False, "other": "x"})
        plan = pi_sync.plan_file("web-search.json", local, remote)
        serialized = json.dumps(plan, ensure_ascii=False)
        self.assertNotIn("LOCAL_SECRET", serialized)
        self.assertIn("apiKey", serialized)
        self.assertNotIn("True", serialized)

    def test_unresolved_conflict_rejected(self):
        local = src({"a": 1})
        remote = src({"a": 2})
        plan = pi_sync.plan_file("models.json", local, remote)
        with self.assertRaises(pi_sync.ConflictError):
            pi_sync.validate_resolutions([plan], {})

    def test_plan_contains_no_values_or_secrets(self):
        local = src({"p": {"apiKey": "TOP_SECRET", "models": []}})
        remote = src({"p": {"apiKey": "OTHER_SECRET", "models": []}})
        plan = pi_sync.plan_file("models.json", local, remote)
        text = json.dumps(plan, ensure_ascii=False)
        self.assertNotIn("TOP_SECRET", text)
        self.assertNotIn("OTHER_SECRET", text)


if __name__ == "__main__":
    unittest.main()
