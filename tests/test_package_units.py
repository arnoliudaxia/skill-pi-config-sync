"""逐包差异块（settings.json:pkg:<包标识>）的离线测试：只用假快照，不联网、不读真实配置。"""
import copy
import itertools
import json
import unittest
from pathlib import Path

from test_pi_sync import pi_sync, src, ids

LOCAL_ONLY = "https://github.com/gsanhueza/pi-token-speed"
REMOTE_ONLY = "git:github.com/HexRaysSA/ida-mcp@latest"
SHARED = "npm:shared"
EXCLUDED = "npm:@companion-ai/feynman"
ARRAY_UNIT = "settings.json:json:/packages"


def pkg_id(identity):
    return f"settings.json:pkg:{pi_sync.encode_package_id(identity)}"


def plan_of(local, remote):
    left, right = src(local), src(remote)
    return left, right, pi_sync.plan_file("settings.json", left, right)


def outputs(local, remote, resolutions):
    left, right, plan = plan_of(local, remote)
    result = pi_sync.compute_file_outputs("settings.json", left, right, plan, resolutions)
    return plan, tuple(json.loads(data) if data is not None else None for data in result)


def report(plan, left, right, **kwargs):
    return pi_sync.format_plan(
        {"local_root": "/fixture", "base_url": "https://fixture/", "files": [plan]},
        {"settings.json": left},
        {"settings.json": right},
        **kwargs,
    )


class PackagePlanTests(unittest.TestCase):
    def test_one_block_per_package_identity(self):
        local = {"packages": [SHARED, LOCAL_ONLY, {"source": "npm:obj", "skills": ["a"]}]}
        remote = {"packages": [SHARED, REMOTE_ONLY, {"source": "npm:obj", "skills": ["b"]}]}
        _, _, plan = plan_of(local, remote)
        self.assertEqual(ids(plan), [pkg_id(LOCAL_ONLY), pkg_id("npm:obj"), pkg_id(REMOTE_ONLY)])
        by_id = {unit["id"]: unit for unit in plan["units"]}
        self.assertEqual(by_id[pkg_id(LOCAL_ONLY)]["change"], "local_only")
        self.assertEqual(by_id[pkg_id(REMOTE_ONLY)]["change"], "remote_only")
        self.assertEqual(by_id[pkg_id("npm:obj")]["change"], "modified")
        for unit in plan["units"]:
            self.assertEqual(unit["kind"], "pkg")
            self.assertEqual(unit["allowed"], ["local", "remote", "skip"])
            self.assertNotIn("auto", unit)
            self.assertNotIn("reason", unit)

    def test_identical_entries_produce_no_block(self):
        entry = {"source": "npm:obj", "skills": ["same"]}
        _, _, plan = plan_of({"packages": [entry, SHARED]}, {"packages": [SHARED, entry]})
        self.assertEqual(plan["units"], [])
        self.assertEqual(plan["action"], "unchanged")

    def test_object_identity_uses_source_field_exactly(self):
        # 大小写敏感、无前缀/相似匹配；name 字段不参与标识
        local = {"packages": [{"source": "npm:Obj", "name": "npm:obj"}]}
        remote = {"packages": [{"source": "npm:obj"}]}
        _, _, plan = plan_of(local, remote)
        self.assertEqual(ids(plan), [pkg_id("npm:Obj"), pkg_id("npm:obj")])

    def test_packages_blocks_never_carry_suggestions_or_prefill(self):
        local = {"packages": [LOCAL_ONLY]}
        remote = {"packages": [REMOTE_ONLY]}
        _, _, plan = plan_of(local, remote)
        template = pi_sync._decision_template({"files": [plan]})
        self.assertEqual(template, {pkg_id(LOCAL_ONLY): "skip", pkg_id(REMOTE_ONLY): "skip"})
        self.assertEqual(plan["action"], "conflict")

    def test_plan_keeps_only_ids_not_entry_values(self):
        local = {"packages": [{"source": "npm:obj", "skills": ["LOCAL_PRIVATE"]}]}
        remote = {"packages": [{"source": "npm:obj", "skills": ["REMOTE_PRIVATE"]}]}
        _, _, plan = plan_of(local, remote)
        text = json.dumps(plan, ensure_ascii=False)
        self.assertNotIn("LOCAL_PRIVATE", text)
        self.assertNotIn("REMOTE_PRIVATE", text)
        self.assertIn("npm:obj", text)  # 标识只以差异块 ID 形式出现

    def test_other_files_and_fields_keep_whole_array_semantics(self):
        for path, field in [("models.json", "packages"), ("web-search.json", "packages"),
                            ("settings.json", "enabledModels")]:
            with self.subTest(path=path, field=field):
                _, _, plan = plan_of_path(path, {field: ["a"]}, {field: ["b"]})
                self.assertEqual(ids(plan), [f"{path}:json:/{field}"])
                self.assertNotIn("packages_fallback", plan)


def plan_of_path(path, local, remote):
    left, right = src(local), src(remote)
    return left, right, pi_sync.plan_file(path, left, right)


class PackageIdTests(unittest.TestCase):
    def test_ids_are_single_reversible_tokens(self):
        for identity in [
            "npm:@scope/name@1.2.3",
            "git:github.com/owner/repo@latest",
            "https://example.com/a b",
            "npm:range@>=1.0.0 <2.0.0",
            "weird=id%with#chars",
            "本地/包",
            "tab\tand\nnewline",
        ]:
            with self.subTest(identity=identity):
                token = pi_sync.encode_package_id(identity)
                self.assertEqual(pi_sync.decode_package_id(token), identity)
                self.assertFalse(any(ch.isspace() for ch in token))
                self.assertNotIn("=", token)
                self.assertTrue(token)

    def test_ids_cannot_collide_with_other_id_forms(self):
        # 中间段固定为 pkg，不可能与 :json:/:text:/:file 形式的 ID 相等。
        self.assertEqual(pkg_id("json:/packages"), "settings.json:pkg:json:/packages")
        for identity in ["json:/packages", "text:1", "file", "", "packages"]:
            with self.subTest(identity=identity):
                self.assertNotEqual(pkg_id(identity), ARRAY_UNIT)
                self.assertNotEqual(pkg_id(identity), "settings.json:text:1")
                self.assertNotEqual(pkg_id(identity), "settings.json:file")
                self.assertTrue(pkg_id(identity).startswith("settings.json:pkg:"))

    def test_decode_rejects_non_canonical_or_broken_escapes(self):
        for token in ["a%2", "a%zz", "a b", "a%2fb", "%FF"]:
            with self.subTest(token=token):
                with self.assertRaises(pi_sync.SyncError):
                    pi_sync.decode_package_id(token)

    def test_cli_parsing_accepts_escaped_ids(self):
        identity = "npm:@scope/name@>=1.0.0 <2.0.0"
        identity_id = pkg_id(identity)
        self.assertEqual(
            pi_sync.collect_resolutions([f"{identity_id}=local"], [], []),
            {identity_id: "local"},
        )
        self.assertEqual(
            pi_sync.collect_resolutions([], [identity_id], []),
            {identity_id: "skip"},
        )


class PackageDecisionTests(unittest.TestCase):
    def test_remote_only_package_survives_another_packages_local_decision(self):
        # 回归：整数组 local 会连带删除云端独有包；逐包后必须保留。
        local = {"packages": [SHARED, LOCAL_ONLY]}
        remote = {"packages": [SHARED, REMOTE_ONLY]}
        plan, (left, right) = outputs(local, remote, {
            pkg_id(LOCAL_ONLY): "local",
            pkg_id(REMOTE_ONLY): "skip",
        })
        self.assertEqual(ids(plan), [pkg_id(LOCAL_ONLY), pkg_id(REMOTE_ONLY)])
        self.assertIn(REMOTE_ONLY, right["packages"])
        self.assertIn(LOCAL_ONLY, right["packages"])
        self.assertEqual(left["packages"], [SHARED, LOCAL_ONLY])

    def test_local_only_package_skip_keeps_both_sides_untouched(self):
        local = {"packages": [SHARED, LOCAL_ONLY]}
        remote = {"packages": [SHARED]}
        left_source, right_source, plan = plan_of(local, remote)
        result = pi_sync.compute_file_outputs(
            "settings.json", left_source, right_source, plan, {pkg_id(LOCAL_ONLY): "skip"}
        )
        self.assertEqual(result, (left_source.data, right_source.data))

    def test_explicit_local_on_remote_only_package_deletes_only_that_package(self):
        local = {"packages": [SHARED]}
        remote = {"packages": [SHARED, REMOTE_ONLY, LOCAL_ONLY]}
        plan, (left, right) = outputs(local, remote, {
            pkg_id(REMOTE_ONLY): "local",
            pkg_id(LOCAL_ONLY): "skip",
        })
        self.assertEqual(right["packages"], [SHARED, LOCAL_ONLY])
        self.assertEqual(left["packages"], [SHARED])

    def test_local_installs_remote_side_and_remote_installs_local_side(self):
        local = {"packages": [LOCAL_ONLY]}
        remote = {"packages": [REMOTE_ONLY]}
        _, (left, right) = outputs(local, remote, {
            pkg_id(LOCAL_ONLY): "local",
            pkg_id(REMOTE_ONLY): "skip",
        })
        self.assertEqual(left["packages"], [LOCAL_ONLY])
        self.assertEqual(right["packages"], [REMOTE_ONLY, LOCAL_ONLY])
        _, (left, right) = outputs(local, remote, {
            pkg_id(LOCAL_ONLY): "skip",
            pkg_id(REMOTE_ONLY): "remote",
        })
        self.assertEqual(left["packages"], [LOCAL_ONLY, REMOTE_ONLY])
        self.assertEqual(right["packages"], [REMOTE_ONLY])

    def test_modified_package_takes_chosen_side_entry(self):
        local = {"packages": [{"source": "npm:obj", "skills": ["L"]}]}
        remote = {"packages": [{"source": "npm:obj", "skills": ["R"], "autoload": True}]}
        _, (left, right) = outputs(local, remote, {pkg_id("npm:obj"): "local"})
        self.assertEqual(left["packages"], [{"source": "npm:obj", "skills": ["L"]}])
        self.assertEqual(right["packages"], [{"source": "npm:obj", "skills": ["L"]}])
        _, (left, right) = outputs(local, remote, {pkg_id("npm:obj"): "remote"})
        self.assertEqual(left["packages"], [{"source": "npm:obj", "skills": ["R"], "autoload": True}])
        self.assertEqual(right["packages"], [{"source": "npm:obj", "skills": ["R"], "autoload": True}])

    def test_union_is_rejected_for_package_blocks(self):
        local = {"packages": [LOCAL_ONLY]}
        remote = {"packages": [REMOTE_ONLY]}
        left_source, right_source, plan = plan_of(local, remote)
        resolutions = {pkg_id(LOCAL_ONLY): "union", pkg_id(REMOTE_ONLY): "skip"}
        with self.assertRaises(pi_sync.SyncError) as caught:
            pi_sync.validate_resolutions([plan], resolutions)
        self.assertIn("union", str(caught.exception))
        with self.assertRaises(pi_sync.SyncError):
            pi_sync.compute_file_outputs("settings.json", left_source, right_source, plan, resolutions)

    def test_undecided_package_block_blocks_apply(self):
        local = {"packages": [LOCAL_ONLY]}
        remote = {"packages": [REMOTE_ONLY]}
        left_source, right_source, plan = plan_of(local, remote)
        with self.assertRaises(pi_sync.ConflictError) as caught:
            pi_sync.validate_resolutions([plan], {pkg_id(LOCAL_ONLY): "local"})
        self.assertIn(pkg_id(REMOTE_ONLY), str(caught.exception))
        with self.assertRaises(pi_sync.ConflictError):
            pi_sync.compute_file_outputs(
                "settings.json", left_source, right_source, plan, {pkg_id(LOCAL_ONLY): "local"}
            )

    def test_whole_array_decision_is_rejected(self):
        local = {"packages": [LOCAL_ONLY]}
        remote = {"packages": [REMOTE_ONLY]}
        left_source, right_source, plan = plan_of(local, remote)
        for choice in ["local", "remote", "union"]:
            with self.subTest(choice=choice):
                with self.assertRaises(pi_sync.SyncError) as caught:
                    pi_sync.validate_resolutions([plan], {ARRAY_UNIT: choice})
                message = str(caught.exception)
                self.assertIn("settings.json:pkg:", message)
                self.assertIn("逐包", message)

    def test_order_is_preserved_and_new_entries_are_appended(self):
        local = {"packages": ["a", "b", LOCAL_ONLY]}
        remote = {"packages": ["a", REMOTE_ONLY, "b"]}
        plan, (left, right) = outputs(local, remote, {
            pkg_id(LOCAL_ONLY): "local",
            pkg_id(REMOTE_ONLY): "remote",
        })
        self.assertEqual(left["packages"], ["a", "b", LOCAL_ONLY, REMOTE_ONLY])
        self.assertEqual(right["packages"], ["a", REMOTE_ONLY, "b", LOCAL_ONLY])

    def test_empty_result_keeps_field_only_when_it_existed(self):
        _, (left, right) = outputs({"packages": [LOCAL_ONLY]}, {}, {pkg_id(LOCAL_ONLY): "remote"})
        self.assertEqual(left, {"packages": []})
        self.assertEqual(right, {})
        _, (left, right) = outputs({}, {"packages": [REMOTE_ONLY]}, {pkg_id(REMOTE_ONLY): "local"})
        self.assertEqual(left, {})
        self.assertEqual(right, {"packages": []})

    def test_non_whitelisted_fields_stay_with_their_own_side(self):
        local = {"packages": [LOCAL_ONLY], "theme": "left", "localOnly": 1}
        remote = {"packages": [REMOTE_ONLY], "theme": "right", "remoteOnly": 2}
        _, (left, right) = outputs(local, remote, {
            pkg_id(LOCAL_ONLY): "local",
            pkg_id(REMOTE_ONLY): "skip",
        })
        self.assertEqual(left["theme"], "left")
        self.assertEqual(left["localOnly"], 1)
        self.assertEqual(right["theme"], "right")
        self.assertEqual(right["remoteOnly"], 2)

    def test_results_are_deterministic(self):
        local = {"packages": ["a", LOCAL_ONLY, {"source": "npm:obj", "skills": ["L"]}]}
        remote = {"packages": [REMOTE_ONLY, "a", {"source": "npm:obj", "skills": ["R"]}]}
        resolutions = {
            pkg_id(LOCAL_ONLY): "local",
            pkg_id(REMOTE_ONLY): "remote",
            pkg_id("npm:obj"): "skip",
        }
        first = outputs(local, remote, resolutions)
        second = outputs(copy.deepcopy(local), copy.deepcopy(remote), dict(resolutions))
        self.assertEqual(first, second)


class ExcludedPackageTests(unittest.TestCase):
    LOCAL_PRIVATE = {"source": EXCLUDED + "@1.2.3", "extensions": [], "skills": ["LOCAL_PRIVATE"]}
    REMOTE_PRIVATE = {"source": EXCLUDED + "@next", "prompts": ["REMOTE_PRIVATE"], "autoload": False}

    def excluded(self, items):
        return [item for item in items if pi_sync._is_excluded_package("settings.json", "packages", item)]

    def ordinary(self, items):
        return [item for item in items if not pi_sync._is_excluded_package("settings.json", "packages", item)]

    def test_excluded_entries_untouched_under_every_decision_combination(self):
        local = {"packages": ["one", self.LOCAL_PRIVATE, "two", EXCLUDED]}
        remote = {"packages": [self.REMOTE_PRIVATE, "three", "two"]}
        left_source, right_source, plan = plan_of(local, remote)
        # "two" 两端相同 → 不成块；只有 "one"（仅本地）与 "three"（仅云端）
        self.assertEqual(ids(plan), [pkg_id("one"), pkg_id("three")])
        for combo in itertools.product(["local", "remote", "skip"], repeat=2):
            with self.subTest(combo=combo):
                resolutions = dict(zip(ids(plan), combo))
                result = pi_sync.compute_file_outputs(
                    "settings.json", left_source, right_source, plan, resolutions
                )
                left, right = (json.loads(data) for data in result)
                self.assertEqual(self.excluded(left["packages"]), [self.LOCAL_PRIVATE, EXCLUDED])
                self.assertEqual(self.excluded(right["packages"]), [self.REMOTE_PRIVATE])
                self.assertNotIn("REMOTE_PRIVATE", json.dumps(left, ensure_ascii=False))
                self.assertNotIn("LOCAL_PRIVATE", json.dumps(right, ensure_ascii=False))

    def test_excluded_entries_never_enter_blocks_or_reports(self):
        local = {"packages": [self.LOCAL_PRIVATE, LOCAL_ONLY]}
        remote = {"packages": [self.REMOTE_PRIVATE, REMOTE_ONLY]}
        left_source, right_source, plan = plan_of(local, remote)
        text = report(plan, left_source, right_source)
        for private in [EXCLUDED, "LOCAL_PRIVATE", "REMOTE_PRIVATE", "1.2.3"]:
            self.assertNotIn(private, json.dumps(plan, ensure_ascii=False))
            self.assertNotIn(private, text)
        self.assertIn(LOCAL_ONLY, text)
        self.assertIn(REMOTE_ONLY, text)

    def test_excluded_only_arrays_still_compare_as_empty(self):
        _, _, plan = plan_of({"packages": [self.LOCAL_PRIVATE]}, {"packages": []})
        self.assertEqual(plan["units"], [])
        self.assertEqual(plan["action"], "unchanged")


class PackageFallbackTests(unittest.TestCase):
    def test_duplicate_identity_falls_back_to_whole_array_with_notice(self):
        local = {"packages": ["npm:dup", "npm:dup", LOCAL_ONLY]}
        remote = {"packages": ["npm:dup", REMOTE_ONLY]}
        left_source, right_source, plan = plan_of(local, remote)
        self.assertEqual(ids(plan), [ARRAY_UNIT])
        self.assertEqual(plan["packages_fallback"], "duplicate")
        unit = plan["units"][0]
        self.assertNotIn("auto", unit)
        self.assertNotIn("reason", unit)
        text = report(plan, left_source, right_source)
        self.assertIn("存在重复包，整数组成块，local/remote 可能连带删除另一端独有包", text)

    def test_whole_array_decision_is_accepted_only_in_fallback(self):
        local = {"packages": ["npm:dup", "npm:dup"]}
        remote = {"packages": ["npm:dup", REMOTE_ONLY]}
        plan, (left, right) = outputs(local, remote, {ARRAY_UNIT: "local"})
        self.assertEqual(left["packages"], ["npm:dup", "npm:dup"])
        self.assertEqual(right["packages"], ["npm:dup", "npm:dup"])
        pi_sync.validate_resolutions([plan], {ARRAY_UNIT: "local"})

    def test_duplicate_on_remote_side_also_falls_back(self):
        _, _, plan = plan_of({"packages": ["npm:x"]}, {"packages": ["npm:x", "npm:x"]})
        self.assertEqual(ids(plan), [ARRAY_UNIT])
        self.assertEqual(plan["packages_fallback"], "duplicate")

    def test_unidentifiable_entry_falls_back(self):
        for item in [{"name": "npm:x"}, {"source": 3}, "", None, 7]:
            with self.subTest(item=item):
                _, _, plan = plan_of({"packages": [item]}, {"packages": []})
                self.assertEqual(ids(plan), [ARRAY_UNIT])
                self.assertEqual(plan["packages_fallback"], "unidentifiable")

    def test_non_array_field_falls_back(self):
        for value in [None, "scalar", {"a": 1}]:
            with self.subTest(value=value):
                _, _, plan = plan_of({"packages": value}, {"packages": ["npm:x"]})
                self.assertEqual(ids(plan), [ARRAY_UNIT])
                self.assertEqual(plan["packages_fallback"], "non_array")

    def test_credential_shaped_identity_falls_back_without_leaking(self):
        secret = "https://x-access-token:SUPERSECRET@github.com/owner/repo"
        left_source, right_source, plan = plan_of({"packages": [secret]}, {"packages": []})
        self.assertEqual(ids(plan), [ARRAY_UNIT])
        self.assertEqual(plan["packages_fallback"], "credential")
        text = report(plan, left_source, right_source)
        self.assertNotIn("SUPERSECRET", json.dumps(plan, ensure_ascii=False))
        self.assertNotIn("SUPERSECRET", text)

    def test_fallback_plan_still_recomputes_identically(self):
        local = {"packages": ["npm:dup", "npm:dup"]}
        remote = {"packages": ["npm:dup", REMOTE_ONLY]}
        left_source, right_source, plan = plan_of(local, remote)
        stored = pi_sync.parse_json(pi_sync.canonical_json(plan), "settings.json")
        self.assertEqual(pi_sync.plan_file("settings.json", left_source, right_source), stored)


class PackageViewTests(unittest.TestCase):
    def test_view_lists_identity_presence_and_both_values(self):
        local = {"packages": [{"source": "npm:obj", "skills": ["L"]}]}
        remote = {"packages": [REMOTE_ONLY]}
        left_source, right_source, plan = plan_of(local, remote)
        text = report(plan, left_source, right_source)
        self.assertIn(pkg_id("npm:obj"), text)
        self.assertIn(pkg_id(REMOTE_ONLY), text)
        self.assertIn("仅本地有", text)
        self.assertIn("仅云端有", text)
        self.assertIn("包标识", text)
        self.assertIn("需你决定", text)
        self.assertIn("（不存在）", text)

    def test_view_can_hide_values(self):
        local = {"packages": [LOCAL_ONLY]}
        remote = {"packages": [REMOTE_ONLY]}
        left_source, right_source, plan = plan_of(local, remote)
        text = report(plan, left_source, right_source, show_values=False)
        self.assertNotIn("包标识:", text)
        self.assertIn(pkg_id(LOCAL_ONLY), text)

    def test_view_redacts_token_shaped_values(self):
        token = "A" * 20 + "1234567890123456"
        local = {"packages": [{"source": "npm:obj", "apiKey": token}]}
        remote = {"packages": [{"source": "npm:obj", "apiKey": token + "X"}]}
        left_source, right_source, plan = plan_of(local, remote)
        text = report(plan, left_source, right_source)
        self.assertNotIn(token, text)


class PackageConcurrencyTests(unittest.TestCase):
    def build(self, local_settings, remote_settings):
        local = {path: pi_sync.Source() for path in pi_sync.FILES}
        remote = copy.deepcopy(local)
        local["settings.json"] = src(local_settings)
        remote["settings.json"] = src(remote_settings)
        remote["settings.json"].etag = '"etag"'
        plan = pi_sync.build_plan(Path("/fixture"), "https://fixture/", local, remote)
        return local, remote, json.loads(pi_sync.plan_json_bytes(plan))

    def test_recomputed_plan_matches_stored_plan(self):
        local, remote, stored = self.build(
            {"packages": [LOCAL_ONLY, {"source": "npm:obj", "skills": ["L"]}]},
            {"packages": [REMOTE_ONLY, {"source": "npm:obj", "skills": ["R"]}]},
        )
        pi_sync._validate_snapshots(stored["files"], local, remote)

    def test_changed_package_invalidates_plan(self):
        local, remote, stored = self.build({"packages": [LOCAL_ONLY]}, {"packages": [REMOTE_ONLY]})
        original = local["settings.json"]
        local["settings.json"] = src({"packages": [LOCAL_ONLY, "npm:new"]})
        with self.assertRaises(pi_sync.SyncError):
            pi_sync._validate_snapshots(stored["files"], local, remote)
        local["settings.json"] = original
        remote["settings.json"].etag = '"changed"'
        with self.assertRaises(pi_sync.SyncError):
            pi_sync._validate_snapshots(stored["files"], local, remote)

    def test_tampered_package_plan_is_rejected(self):
        local, remote, stored = self.build({"packages": [LOCAL_ONLY]}, {"packages": [REMOTE_ONLY]})
        settings = next(item for item in stored["files"] if item["path"] == "settings.json")
        settings["units"] = pi_sync._json_units("settings.json", {"packages": [LOCAL_ONLY]}, {"packages": [REMOTE_ONLY]})
        with self.assertRaises(pi_sync.SyncError):
            pi_sync._validate_snapshots(stored["files"], local, remote)

    def test_mixed_package_and_array_units_are_rejected(self):
        local = {"packages": [LOCAL_ONLY]}
        remote = {"packages": [REMOTE_ONLY]}
        left_source, right_source, plan = plan_of(local, remote)
        tampered = copy.deepcopy(plan)
        tampered["units"].append({
            "id": ARRAY_UNIT,
            "kind": "json",
            "locator": "/packages",
            "change": "modified",
            "allowed": ["local", "remote", "skip"],
            "local_type": "array",
            "remote_type": "array",
        })
        with self.assertRaises(pi_sync.SyncError):
            pi_sync.compute_file_outputs(
                "settings.json", left_source, right_source, tampered,
                {pkg_id(LOCAL_ONLY): "local", pkg_id(REMOTE_ONLY): "skip", ARRAY_UNIT: "skip"},
            )

    def test_package_units_must_match_current_snapshot(self):
        local = {"packages": [LOCAL_ONLY]}
        remote = {"packages": [REMOTE_ONLY]}
        left_source, right_source, plan = plan_of(local, remote)
        tampered = copy.deepcopy(plan)
        tampered["units"].pop()
        with self.assertRaises(pi_sync.SyncError):
            pi_sync.compute_file_outputs(
                "settings.json", left_source, right_source, tampered, {pkg_id(LOCAL_ONLY): "local"}
            )


if __name__ == "__main__":
    unittest.main()
