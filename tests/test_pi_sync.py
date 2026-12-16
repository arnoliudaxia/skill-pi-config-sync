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
    if isinstance(value, str):
        return pi_sync.Source(value.encode("utf-8"))
    return pi_sync.Source(json.dumps(value, ensure_ascii=False).encode())


def ids(plan):
    return [unit["id"] for unit in plan["units"]]


class SyncCoreTests(unittest.TestCase):
    def test_json_format_only_difference_is_unchanged(self):
        local = pi_sync.Source(b'{"a": 1, "b": [2]}')
        remote = pi_sync.Source(b'{\n  "b": [2], "a": 1\n}\n')
        plan = pi_sync.plan_file("models.json", local, remote)
        self.assertEqual(plan["action"], "unchanged")
        self.assertFalse(plan["units"])

    def test_auth_newer_expiry_updates_older_side(self):
        local = src({"x": {"type": "oauth", "expires": 2000000000000, "access": "LOCAL_SECRET"}})
        remote = src({"x": {"type": "oauth", "expires": 1000000000000, "access": "REMOTE_SECRET"}})
        plan = pi_sync.plan_file("auth.json", local, remote)
        self.assertEqual(plan["units"][0]["auto"], "update_remote")
        self.assertEqual(plan["units"][0]["reason"], "newer_expires")
        out_local, out_remote = pi_sync.compute_file_outputs("auth.json", local, remote, plan, {})
        self.assertEqual(json.loads(out_remote), json.loads(local.data))
        self.assertNotIn("LOCAL_SECRET", json.dumps(plan))
        self.assertNotIn("REMOTE_SECRET", json.dumps(plan))

    def test_auth_sentinel_requires_explicit_decision(self):
        local = src({"x": {"expires": pi_sync.EXPIRES_SENTINEL, "key": "LOCAL_SECRET"}})
        remote = src({"x": {"expires": 2000000000000, "key": "REMOTE_SECRET"}})
        plan = pi_sync.plan_file("auth.json", local, remote)
        self.assertEqual(len(plan["units"]), 1)
        self.assertIsNone(plan["units"][0].get("auto"))
        with self.assertRaises(pi_sync.ConflictError):
            pi_sync.validate_resolutions([plan], {})

    def test_settings_ignores_non_whitelist_and_union_list(self):
        local = src({"defaultModel": "a", "packages": ["one"], "enabledModels": ["m1"],
                     "theme": "local", "localOnly": 1})
        remote = src({"defaultModel": "a", "packages": ["two"], "enabledModels": ["m2"],
                      "theme": "remote", "remoteOnly": 2})
        plan = pi_sync.plan_file("settings.json", local, remote)
        # packages 逐包成块；非白名单字段永不参与差异。
        self.assertEqual(ids(plan), ["settings.json:json:/enabledModels",
                                     "settings.json:pkg:one",
                                     "settings.json:pkg:two"])
        self.assertIn("union", plan["units"][0]["allowed"])
        out_local, out_remote = pi_sync.compute_file_outputs(
            "settings.json", local, remote, plan,
            {"settings.json:json:/enabledModels": "union",
             "settings.json:pkg:one": "skip",
             "settings.json:pkg:two": "skip"},
        )
        self.assertEqual(json.loads(out_local)["enabledModels"], ["m1", "m2"])
        self.assertEqual(json.loads(out_remote)["enabledModels"], ["m1", "m2"])
        self.assertEqual(json.loads(out_local)["packages"], ["one"])
        self.assertEqual(json.loads(out_remote)["packages"], ["two"])
        self.assertEqual(json.loads(out_local)["theme"], "local")
        self.assertEqual(json.loads(out_remote)["theme"], "remote")

    def test_models_provider_diff_is_fine_grained(self):
        local = src({"p1": {"baseURL": "https://a", "apiKey": "LOCAL_SECRET", "models": ["m1"]}})
        remote = src({"p1": {"baseURL": "https://b", "apiKey": "REMOTE_SECRET", "models": ["m2"]}})
        plan = pi_sync.plan_file("models.json", local, remote)
        self.assertEqual(
            ids(plan),
            ["models.json:json:/p1/apiKey", "models.json:json:/p1/baseURL", "models.json:json:/p1/models"],
        )
        # 单块覆盖：只对 baseURL 用本地值，others skip
        resolutions = {
            "models.json:json:/p1/apiKey": "skip",
            "models.json:json:/p1/baseURL": "local",
            "models.json:json:/p1/models": "remote",
        }
        out_local, out_remote = pi_sync.compute_file_outputs("models.json", local, remote, plan, resolutions)
        merged_local = json.loads(out_local)
        merged_remote = json.loads(out_remote)
        self.assertEqual(merged_local["p1"]["baseURL"], "https://a")
        self.assertEqual(merged_remote["p1"]["baseURL"], "https://a")
        self.assertEqual(merged_local["p1"]["models"], ["m2"])
        self.assertEqual(merged_remote["p1"]["apiKey"], "REMOTE_SECRET")

    def test_web_search_reports_types_only(self):
        local = src({"ssrf": True, "apiKey": "LOCAL_SECRET"})
        remote = src({"ssrf": False, "other": "x"})
        plan = pi_sync.plan_file("web-search.json", local, remote)
        serialized = json.dumps(plan, ensure_ascii=False)
        self.assertNotIn("LOCAL_SECRET", serialized)
        self.assertIn("apiKey", serialized)
        self.assertNotIn("True", serialized)

    def test_markdown_hunk_resolution(self):
        local = src("# T\n\nline a\nline b\nline c\n")
        remote = src("# T\n\nline a\nLINE B\nline c\n")
        plan = pi_sync.plan_file("AGENTS.md", local, remote)
        self.assertEqual(plan["action"], "conflict")
        self.assertEqual(len(plan["units"]), 1)
        unit = plan["units"][0]
        out_local, out_remote = pi_sync.compute_file_outputs(
            "AGENTS.md", local, remote, plan, {unit["id"]: "local"}
        )
        self.assertEqual(out_local, local.data)
        self.assertEqual(out_remote, local.data)
        out_local, out_remote = pi_sync.compute_file_outputs(
            "AGENTS.md", local, remote, plan, {unit["id"]: "skip"}
        )
        self.assertEqual(out_local, local.data)
        self.assertEqual(out_remote, remote.data)

    def test_markdown_multiple_hunks_are_independent(self):
        local = src("a\nb\nc\nd\ne\nf\ng\n")
        remote = src("A\nb\nc\nd\ne\nf\nG\n")
        plan = pi_sync.plan_file("AGENTS.md", local, remote)
        self.assertEqual(len(plan["units"]), 2)
        first, second = plan["units"]
        out_local, out_remote = pi_sync.compute_file_outputs(
            "AGENTS.md", local, remote, plan,
            {first["id"]: "local", second["id"]: "remote"},
        )
        self.assertEqual(out_local, b"a\nb\nc\nd\ne\nf\nG\n")
        self.assertEqual(out_remote, b"a\nb\nc\nd\ne\nf\nG\n")

    def test_unresolved_conflict_rejected(self):
        local = src({"a": 1})
        remote = src({"a": 2})
        plan = pi_sync.plan_file("models.json", local, remote)
        with self.assertRaises(pi_sync.ConflictError):
            pi_sync.validate_resolutions([plan], {})
        with self.assertRaises(pi_sync.SyncError):
            pi_sync.validate_resolutions([plan], {"models.json:json:/a": "union"})

    def test_plan_contains_no_values_or_secrets(self):
        local = src({"p": {"apiKey": "TOP_SECRET", "models": []}})
        remote = src({"p": {"apiKey": "OTHER_SECRET", "models": []}})
        plan = pi_sync.plan_file("models.json", local, remote)
        text = json.dumps(plan, ensure_ascii=False)
        self.assertNotIn("TOP_SECRET", text)
        self.assertNotIn("OTHER_SECRET", text)

    def test_rendered_diff_redacts_json_secrets(self):
        local = src({"p1": {"apiKey": "TOP_SECRET", "models": ["m1"]}})
        remote = src({"p1": {"apiKey": "OTHER_SECRET", "models": ["m2"]}})
        plan = pi_sync.plan_file("models.json", local, remote)
        rendered = pi_sync.format_plan(
            {"local_root": "/tmp", "base_url": "https://x/", "files": [plan]},
            {"models.json": local},
            {"models.json": remote},
        )
        self.assertNotIn("TOP_SECRET", rendered)
        self.assertNotIn("OTHER_SECRET", rendered)
        self.assertIn("sha=", rendered)
        self.assertIn("models.json:json:/p1/models", rendered)

    def test_rendered_diff_can_hide_all_values(self):
        local = src({"p1": {"baseURL": "https://a"}})
        remote = src({"p1": {"baseURL": "https://b"}})
        plan = pi_sync.plan_file("models.json", local, remote)
        rendered = pi_sync.format_plan(
            {"local_root": "/tmp", "base_url": "https://x/", "files": [plan]},
            {"models.json": local},
            {"models.json": remote},
            show_values=False,
        )
        self.assertNotIn("https://a", rendered)
        self.assertNotIn("https://b", rendered)
        self.assertIn("models.json:json:/p1/baseURL", rendered)

    def test_rendered_markdown_redacts_inline_secrets(self):
        local = src("配置\nWebDAV 密码：`LOCALPASSWORD123`\n")
        remote = src("配置\nWebDAV 密码：`REMOTEPASSWORD456`\n")
        plan = pi_sync.plan_file("AGENTS.md", local, remote)
        rendered = pi_sync.format_plan(
            {"local_root": "/tmp", "base_url": "https://x/", "files": [plan]},
            {"AGENTS.md": local},
            {"AGENTS.md": remote},
        )
        self.assertNotIn("LOCALPASSWORD123", rendered)
        self.assertNotIn("REMOTEPASSWORD456", rendered)

    def test_rendered_list_diff_shows_item_content(self):
        # 数组差异要展示具体条目内容（而非「共 N 项」笼统描述）
        local = src({"models": ["m1", "m2", {"id": "m3", "k": "same"}]})
        remote = src({"models": ["m1", "m2", {"id": "m4", "k": "same"}]})
        plan = pi_sync.plan_file("models.json", local, remote)
        rendered = pi_sync.format_plan(
            {"local_root": "/tmp", "base_url": "https://x/", "files": [plan]},
            {"models.json": local},
            {"models.json": remote},
        )
        self.assertIn("仅本地有（1 项）", rendered)
        self.assertIn("仅云端有（1 项）", rendered)
        self.assertIn('"id": "m3"', rendered)
        self.assertIn('"id": "m4"', rendered)
        self.assertIn("共同项: 2", rendered)

    def test_rendered_list_diff_expands_long_items_and_masks_secrets(self):
        big = {"id": "big", "nested": {"a": [1, 2, 3]}, "extra": {"k": "v" * 60}}
        local = src({"models": [big]})
        remote = src({"models": []})
        plan = pi_sync.plan_file("models.json", local, remote)
        rendered = pi_sync.format_plan(
            {"local_root": "/tmp", "base_url": "https://x/", "files": [plan]},
            {"models.json": local},
            {"models.json": remote},
        )
        self.assertIn('"id": "big"', rendered)
        self.assertIn('"nested"', rendered)
        self.assertNotIn("v" * 60, rendered)
        self.assertIn("sha=", rendered)

    def test_rendered_type_mismatch_shows_full_content(self):
        # 一边对象一边字符串时整块展开，仍脱敏
        local = src({"p": {"id": "x", "nested": {"a": [1, 2, 3]}, "long": "z" * 60}})
        remote = src({"p": "plain"})
        plan = pi_sync.plan_file("models.json", local, remote)
        rendered = pi_sync.format_plan(
            {"local_root": "/tmp", "base_url": "https://x/", "files": [plan]},
            {"models.json": local},
            {"models.json": remote},
        )
        self.assertIn('"id": "x"', rendered)
        self.assertIn('"nested"', rendered)
        self.assertIn('"plain"', rendered)
        self.assertNotIn("z" * 60, rendered)
        self.assertIn("sha=", rendered)

    def test_resolution_file_is_supported(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "resolutions.json"
            path.write_text('{"models.json:json:/a": "remote"}', encoding="utf-8")
            resolutions = pi_sync.collect_resolutions([], [], [str(path)])
        self.assertEqual(resolutions, {"models.json:json:/a": "remote"})

    def test_union_keeps_local_order_then_remote(self):
        # union 只对普通数组字段有效；packages 逐包成块且拒绝 union（见 test_package_units）。
        local = src({"enabledModels": ["a", "b"]})
        remote = src({"enabledModels": ["b", "c"]})
        plan = pi_sync.plan_file("settings.json", local, remote)
        out_local, _ = pi_sync.compute_file_outputs(
            "settings.json", local, remote, plan, {plan["units"][0]["id"]: "union"}
        )
        self.assertEqual(json.loads(out_local)["enabledModels"], ["a", "b", "c"])

    def test_plan_round_trip_matches_recomputed_plan(self):
        """apply 时的快照校验依赖 stored plan == 重算 plan。"""
        fixtures = {
            "AGENTS.md": (src("a\nb\nc\n"), src("a\nB\nc\n")),
            "auth.json": (src({"x": {"expires": 2000000000000}}), src({"x": {"expires": 1000000000000}})),
            "models.json": (src({"p": {"models": ["a"]}}), src({"p": {"models": ["b"]}})),
            "settings.json": (src({"packages": ["a"]}), src({"packages": ["b"]})),
            "presets-plus/config.json": (src({"a": 1}), src({"a": 2})),
            "web-search.json": (src({"ssrf": True}), src({"ssrf": False})),
        }
        for path, (local, remote) in fixtures.items():
            plan = pi_sync.plan_file(path, local, remote)
            stored = pi_sync.parse_json(pi_sync.canonical_json(plan), path)
            self.assertEqual(pi_sync.plan_file(path, local, remote), stored)

    def test_decision_template_prefills_suggestions(self):
        local = src({"p": {"models": ["a"]}})
        remote = src({"p": {"models": ["b"], "baseURL": "u"}})
        plan = pi_sync.plan_file("models.json", local, remote)
        template = pi_sync._decision_template({"files": [plan]})
        self.assertEqual(template["models.json:json:/p/baseURL"], "remote")
        self.assertEqual(template["models.json:json:/p/models"], "skip")
        # 模板原样传回时，带建议的块仍按建议执行
        self.assertEqual(
            pi_sync.compute_file_outputs("models.json", local, remote, plan, template)[0],
            pi_sync.compute_file_outputs(
                "models.json", local, remote, plan,
                {"models.json:json:/p/baseURL": "remote", "models.json:json:/p/models": "skip"},
            )[0],
        )

    def test_skip_keeps_both_sides_untouched(self):
        local = src({"p": {"baseURL": "https://a"}})
        remote = src({"p": {"baseURL": "https://b"}})
        plan = pi_sync.plan_file("models.json", local, remote)
        out_local, out_remote = pi_sync.compute_file_outputs(
            "models.json", local, remote, plan, {plan["units"][0]["id"]: "skip"}
        )
        self.assertEqual(out_local, local.data)
        self.assertEqual(out_remote, remote.data)

    def test_excluded_entry_only_diff_is_unchanged(self):
        local = src({"kimi-coding": {"type": "oauth", "expires": 2000000000000, "access": "LOCAL"}})
        remote = src({"kimi-coding": {"type": "oauth", "expires": 1000000000000, "access": "REMOTE"}})
        plan = pi_sync.plan_file("auth.json", local, remote)
        self.assertEqual(plan["action"], "unchanged")
        self.assertFalse(plan["units"])
        self.assertEqual(plan["excluded"], ["kimi-coding"])
        self.assertNotIn("LOCAL", json.dumps(plan))
        self.assertNotIn("REMOTE", json.dumps(plan))
        out_local, out_remote = pi_sync.compute_file_outputs("auth.json", local, remote, plan, {})
        self.assertEqual(out_local, local.data)
        self.assertEqual(out_remote, remote.data)

    def test_excluded_entry_never_enters_units(self):
        local = src({"kimi-coding": {"access": "LOCAL"}, "other": {"key": "a"}})
        remote = src({"kimi-coding": {"access": "REMOTE"}, "other": {"key": "b"}})
        plan = pi_sync.plan_file("auth.json", local, remote)
        self.assertEqual(ids(plan), ["auth.json:json:/other"])
        out_local, out_remote = pi_sync.compute_file_outputs(
            "auth.json", local, remote, plan, {"auth.json:json:/other": "local"}
        )
        # 被排除的条目两端各自保留原值，不跟随另一边移动
        self.assertEqual(json.loads(out_local)["kimi-coding"], {"access": "LOCAL"})
        self.assertEqual(json.loads(out_remote)["kimi-coding"], {"access": "REMOTE"})
        self.assertEqual(json.loads(out_remote)["other"], {"key": "a"})

    def test_exact_excluded_key_does_not_cover_prefix_siblings(self):
        # "=openai" 只排除 openai 精确同名条目，openai-codex 仍照常同步
        local = src({"openai": {"access": "LOCAL"}, "openai-codex": {"access": "L"}})
        remote = src({"openai": {"access": "REMOTE"}, "openai-codex": {"access": "R"}})
        plan = pi_sync.plan_file("auth.json", local, remote)
        self.assertEqual(ids(plan), ["auth.json:json:/openai-codex"])
        self.assertEqual(plan["excluded"], ["openai"])
        out_local, out_remote = pi_sync.compute_file_outputs(
            "auth.json", local, remote, plan, {"auth.json:json:/openai-codex": "local"}
        )
        self.assertEqual(json.loads(out_local)["openai"], {"access": "LOCAL"})
        self.assertEqual(json.loads(out_remote)["openai"], {"access": "REMOTE"})
        self.assertEqual(json.loads(out_remote)["openai-codex"], {"access": "L"})

    def test_exclusion_is_scoped_to_auth_json(self):
        # 其他文件里的同名键照常参与同步
        local = src({"kimi-coding": {"models": ["a"]}})
        remote = src({"kimi-coding": {"models": ["b"]}})
        plan = pi_sync.plan_file("models.json", local, remote)
        self.assertEqual(ids(plan), ["models.json:json:/kimi-coding/models"])
        self.assertNotIn("excluded", plan)


if __name__ == "__main__":
    unittest.main()
