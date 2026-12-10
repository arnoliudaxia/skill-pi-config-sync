"""Offline fixtures only: never read the user's config or access WebDAV."""
import copy
import json
import unittest
from pathlib import Path

from test_pi_sync import pi_sync, src, ids

PACKAGE = "npm:@companion-ai/feynman"
UNIT = "settings.json:json:/packages"
LOCAL = {"source": PACKAGE + "@1.2.3", "extensions": [], "skills": ["LOCAL_PRIVATE"]}
REMOTE = {"source": PACKAGE + "@next", "prompts": ["REMOTE_PRIVATE"], "autoload": False}


class PackageExclusionTests(unittest.TestCase):
    def outputs(self, local, remote, choice):
        left, right = src(local), src(remote)
        plan = pi_sync.plan_file("settings.json", left, right)
        resolutions = {unit["id"]: choice for unit in plan["units"]}
        result = pi_sync.compute_file_outputs("settings.json", left, right, plan, resolutions)
        return plan, tuple(json.loads(data) if data is not None else None for data in result)

    def test_only_excluded_differences_unchanged(self):
        fixtures = [({}, {"packages": [LOCAL]}),
                    ({"packages": []}, {"packages": [REMOTE]}),
                    ({"packages": [LOCAL]}, {"packages": [REMOTE, PACKAGE]}),
                    (None, {"packages": [LOCAL]}),
                    ({"packages": [REMOTE]}, None)]
        for local, remote in fixtures:
            with self.subTest(local=local, remote=remote):
                left, right = src(local), src(remote)
                plan = pi_sync.plan_file("settings.json", left, right)
                self.assertEqual(plan["action"], "unchanged")
                self.assertEqual(plan["units"], [])
                self.assertEqual(pi_sync.compute_file_outputs("settings.json", left, right, plan, {}),
                                 (left.data, right.data))

    def test_all_choices_preserve_each_sides_private_entries(self):
        local = {"packages": ["one", LOCAL, PACKAGE], "theme": "left"}
        remote = {"packages": [REMOTE, "two"], "theme": "right"}
        expected = {"local": (["one"], ["one"]), "remote": (["two"], ["two"]),
                    "skip": (["one"], ["two"])}
        for choice, ordinary in expected.items():
            with self.subTest(choice=choice):
                plan, (left, right) = self.outputs(local, remote, choice)
                self.assertEqual(ids(plan), ["settings.json:pkg:one", "settings.json:pkg:two"])
                for value, private, normal in [(left, [LOCAL, PACKAGE], ordinary[0]),
                                               (right, [REMOTE], ordinary[1])]:
                    items = value["packages"]
                    self.assertEqual([x for x in items if pi_sync._is_excluded_package("settings.json", "packages", x)], private)
                    self.assertEqual([x for x in items if not pi_sync._is_excluded_package("settings.json", "packages", x)], normal)
                self.assertEqual(left["theme"], "left")
                self.assertEqual(right["theme"], "right")
                if choice == "skip":
                    self.assertEqual((left, right), (local, remote))
        # union 对包块无效，且必须以清晰错误拒绝
        left_source, right_source = src(local), src(remote)
        plan = pi_sync.plan_file("settings.json", left_source, right_source)
        with self.assertRaises(pi_sync.SyncError) as caught:
            pi_sync.compute_file_outputs(
                "settings.json", left_source, right_source, plan,
                {"settings.json:pkg:one": "union", "settings.json:pkg:two": "skip"},
            )
        self.assertIn("union", str(caught.exception))

    def test_excluded_content_never_rendered_or_planned(self):
        local, remote = src({"packages": [LOCAL, "one"]}), src({"packages": [REMOTE, "two"]})
        plan = pi_sync.plan_file("settings.json", local, remote)
        report = pi_sync.format_plan({"local_root": "/fixture", "base_url": "https://fixture/", "files": [plan]},
                                    {"settings.json": local}, {"settings.json": remote})
        for text in [json.dumps(plan), report]:
            for private in [PACKAGE, "LOCAL_PRIVATE", "REMOTE_PRIVATE", "1.2.3"]:
                self.assertNotIn(private, text)
        self.assertIn('"one"', report)
        self.assertIn('"two"', report)

    def test_missing_fields_empty_arrays_and_missing_files_all_choices(self):
        for empty in [{}, {"packages": []}, None, {"packages": [LOCAL]}]:
            for reverse in [False, True]:
                for choice in ["local", "remote", "skip"]:
                    left, right = empty, {"packages": [REMOTE, "normal"]}
                    if reverse:
                        left, right = right, left
                    with self.subTest(empty=empty, reverse=reverse, choice=choice):
                        _, outputs = self.outputs(left, right, choice)
                        left_normal = ["normal"] if reverse else []
                        right_normal = [] if reverse else ["normal"]
                        expected = {"local": [left_normal, left_normal], "remote": [right_normal, right_normal],
                                    "skip": [left_normal, right_normal]}[choice]
                        for original, output, normal in zip([left, right], outputs, expected):
                            original_items = (original or {}).get("packages", [])
                            items = (output or {}).get("packages", [])
                            excluded = lambda xs: [x for x in xs if pi_sync._is_excluded_package("settings.json", "packages", x)]
                            self.assertEqual(excluded(items), excluded(original_items))
                            self.assertEqual([x for x in items if x not in excluded(items)], normal)
                        if choice == "skip":
                            self.assertEqual(outputs, (left, right))

    def test_missing_file_uses_whitelist_not_whole_file_copy(self):
        _, (left, right) = self.outputs(None, {"packages": [REMOTE, "normal"], "theme": "private", "defaultModel": "model"}, "remote")
        self.assertEqual(left, {"packages": ["normal"], "defaultModel": "model"})
        self.assertEqual(right["packages"], [REMOTE, "normal"])
        self.assertEqual(right["theme"], "private")

    def test_identity_version_object_and_no_prefix_false_positives(self):
        for source in [PACKAGE, PACKAGE + "@1.0.0", PACKAGE + "@^1.2", PACKAGE + "@latest"]:
            for item in [source, {"source": source, "extensions": []}]:
                self.assertTrue(pi_sync._is_excluded_package("settings.json", "packages", item))
        for item in [PACKAGE + "-extra", PACKAGE + "/child", PACKAGE + "@", PACKAGE.upper(),
                     "npm:@other/feynman", "npm:feynman", "./" + PACKAGE,
                     "git:github.com/companion-ai/feynman", {"name": PACKAGE}, {"source": None}, None]:
            with self.subTest(item=item):
                self.assertFalse(pi_sync._is_excluded_package("settings.json", "packages", item))
                plan = pi_sync.plan_file("settings.json", src({"packages": [item]}), src({"packages": []}))
                if isinstance(item, str):
                    # 普通包：逐包成块，ID 可逆且与 :json:/:text:/:file 不冲突
                    self.assertEqual(ids(plan), [f"settings.json:pkg:{pi_sync.encode_package_id(item)}"])
                    self.assertEqual(pi_sync.decode_package_id(ids(plan)[0].split(":pkg:", 1)[1]), item)
                else:
                    # 无法确定包标识：退回整数组块并标注
                    self.assertEqual(ids(plan), [UNIT])
                    self.assertEqual(plan["packages_fallback"], "unidentifiable")

    def test_scope_does_not_leak(self):
        for path, field in [("models.json", "packages"), ("web-search.json", "packages"),
                            ("settings.json", "enabledModels")]:
            local, remote = src({field: [PACKAGE]}), src({field: []})
            plan = pi_sync.plan_file(path, local, remote)
            self.assertTrue(plan["units"])
            result = pi_sync.compute_file_outputs(path, local, remote, plan, {plan["units"][0]["id"]: "local"})
            self.assertEqual(json.loads(result[1])[field], [PACKAGE])
        local, remote = src({"packages": [{"source": "normal", "skills": [PACKAGE]}]}), src({"packages": []})
        self.assertEqual(ids(pi_sync.plan_file("settings.json", local, remote)), ["settings.json:pkg:normal"])

    def test_roundtrip_recompute_and_concurrency_checks(self):
        local = {path: pi_sync.Source() for path in pi_sync.FILES}
        remote = copy.deepcopy(local)
        local["settings.json"] = src({"packages": [LOCAL, "one"]})
        remote["settings.json"] = src({"packages": [REMOTE, "two"]})
        remote["settings.json"].etag = '"etag"'
        plan = pi_sync.build_plan(Path("/fixture"), "https://fixture/", local, remote)
        stored = json.loads(pi_sync.plan_json_bytes(plan))
        pi_sync._validate_snapshots(stored["files"], local, remote)
        for side in [local, remote]:
            original = side["settings.json"]
            side["settings.json"] = src({"packages": [PACKAGE + "@9", "one"]})
            with self.assertRaises(pi_sync.SyncError):
                pi_sync._validate_snapshots(stored["files"], local, remote)
            side["settings.json"] = original
        remote["settings.json"].etag = '"changed"'
        with self.assertRaises(pi_sync.SyncError):
            pi_sync._validate_snapshots(stored["files"], local, remote)

    def test_unrelated_field_resolution_keeps_excluded_arrays_exact(self):
        local = {"packages": [LOCAL], "defaultModel": "left"}
        remote = {"packages": [REMOTE], "defaultModel": "right"}
        plan, (left, right) = self.outputs(local, remote, "local")
        self.assertEqual(ids(plan), ["settings.json:json:/defaultModel"])
        self.assertEqual(left, local)
        self.assertEqual(right, {"packages": [REMOTE], "defaultModel": "left"})

    def test_tampered_or_old_unfiltered_plan_is_rejected(self):
        local = {path: pi_sync.Source() for path in pi_sync.FILES}
        remote = copy.deepcopy(local)
        local["settings.json"] = src({"packages": [LOCAL]})
        remote["settings.json"] = src({"packages": [REMOTE]})
        plan = pi_sync.build_plan(Path("/fixture"), "https://fixture/", local, remote)
        stored = json.loads(pi_sync.plan_json_bytes(plan))
        settings = next(item for item in stored["files"] if item["path"] == "settings.json")
        settings["units"] = pi_sync._json_units("settings.json", {"packages": [LOCAL]}, {"packages": [REMOTE]})
        with self.assertRaises(pi_sync.SyncError):
            pi_sync._validate_snapshots(stored["files"], local, remote)

    def test_scalar_replacement_cannot_delete_private_entries(self):
        for reverse in [False, True]:
            left, right = {"packages": [LOCAL]}, {"packages": None}
            if reverse:
                left, right = right, left
            with self.assertRaises(pi_sync.SyncError):
                self.outputs(left, right, "local" if reverse else "remote")


if __name__ == "__main__":
    unittest.main()
