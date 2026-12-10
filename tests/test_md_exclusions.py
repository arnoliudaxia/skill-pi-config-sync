"""AGENTS.md 排除段落（Self-Improving / Proactivity）：不比较、不传输、不丢失。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import pi_sync


def src(text: str) -> pi_sync.Source:
    return pi_sync.Source(data=text.encode("utf-8"))


MISSING = pi_sync.Source()

SEC_LOCAL = "## Self-Improving（记忆分层）\n\nlocal rules\n\n"
SEC_REMOTE = "## Self-Improving（记忆分层）\n\nremote rules\nmore\n\n"
PRO_LOCAL = "## Proactivity（主动执行）\n\nbe proactive\n"


def resolve_all(plan, choice):
    return {unit["id"]: choice for unit in plan["units"]}


class MarkdownExclusionTests(unittest.TestCase):
    def test_section_only_difference_is_ignored(self):
        local = src("# T\n\n" + SEC_LOCAL + "tail\n")
        remote = src("# T\n\n" + SEC_REMOTE + "tail\n")
        plan = pi_sync.plan_file("AGENTS.md", local, remote)
        self.assertEqual(plan["action"], "unchanged")
        self.assertEqual(plan["units"], [])
        self.assertIn("## Self-Improving", plan["excluded"])
        out_local, out_remote = pi_sync.compute_file_outputs("AGENTS.md", local, remote, plan, {})
        self.assertEqual(out_local, local.data)
        self.assertEqual(out_remote, remote.data)

    def test_local_only_section_is_ignored(self):
        local = src("# T\n\ntail\n" + SEC_LOCAL + PRO_LOCAL)
        remote = src("# T\n\ntail\n")
        plan = pi_sync.plan_file("AGENTS.md", local, remote)
        self.assertEqual(plan["units"], [])
        out_local, out_remote = pi_sync.compute_file_outputs("AGENTS.md", local, remote, plan, {})
        self.assertEqual(out_local, local.data)
        self.assertEqual(out_remote, remote.data)

    def test_other_change_local_does_not_import_sections(self):
        local = src("# T\nLINE\n" + SEC_LOCAL)
        remote = src("# T\nline\n")
        plan = pi_sync.plan_file("AGENTS.md", local, remote)
        self.assertEqual(len(plan["units"]), 1)
        out_local, out_remote = pi_sync.compute_file_outputs(
            "AGENTS.md", local, remote, plan, resolve_all(plan, "local")
        )
        self.assertEqual(out_local, local.data)
        self.assertEqual(out_remote, b"# T\nLINE\n")  # 段落未带入云端
        self.assertNotIn(b"Self-Improving", out_remote)

    def test_other_change_remote_preserves_local_sections(self):
        local = src("# T\nLINE\n" + SEC_LOCAL)
        remote = src("# T\nline\n")
        plan = pi_sync.plan_file("AGENTS.md", local, remote)
        out_local, out_remote = pi_sync.compute_file_outputs(
            "AGENTS.md", local, remote, plan, resolve_all(plan, "remote")
        )
        self.assertEqual(out_remote, remote.data)
        self.assertIn(b"local rules", out_local)  # 本端段落保留
        self.assertIn(b"line\n", out_local)
        self.assertNotIn(b"LINE", out_local)

    def test_both_sections_plus_other_change(self):
        local = src("# T\nLINE\n" + SEC_LOCAL)
        remote = src("# T\nline\n" + SEC_REMOTE)
        plan = pi_sync.plan_file("AGENTS.md", local, remote)
        self.assertEqual(len(plan["units"]), 1)
        for choice in ("local", "remote", "skip"):
            out_local, out_remote = pi_sync.compute_file_outputs(
                "AGENTS.md", local, remote, plan, resolve_all(plan, choice)
            )
            self.assertIn(b"local rules", out_local)
            self.assertIn(b"remote rules", out_remote)
            self.assertNotIn(b"remote rules", out_local)
            self.assertNotIn(b"local rules", out_remote)
        out_local, out_remote = pi_sync.compute_file_outputs(
            "AGENTS.md", local, remote, plan, resolve_all(plan, "local")
        )
        self.assertIn(b"LINE", out_remote)

    def test_section_boundary_stops_at_next_h2(self):
        local = src("## Self-Improving\nA\n## Other\nkeep\n")
        remote = src("## Self-Improving\nB\n## Other\nKEEP\n")
        plan = pi_sync.plan_file("AGENTS.md", local, remote)
        self.assertEqual(len(plan["units"]), 1)
        unit = plan["units"][0]
        self.assertEqual(unit["local_lines"], [4, 4])  # 只有 keep 行成块
        out_local, _ = pi_sync.compute_file_outputs(
            "AGENTS.md", local, remote, plan, resolve_all(plan, "remote")
        )
        self.assertEqual(out_local, b"## Self-Improving\nA\n## Other\nKEEP\n")

    def test_whole_file_creation_strips_sections(self):
        local = src("# T\nbody\n" + SEC_LOCAL)
        plan = pi_sync.plan_file("AGENTS.md", local, MISSING)
        self.assertEqual(plan["action"], "update_remote")
        _, out_remote = pi_sync.compute_file_outputs(
            "AGENTS.md", local, MISSING, plan, resolve_all(plan, "local")
        )
        self.assertEqual(out_remote, b"# T\nbody\n")

    def test_whole_file_over_existing_sections_rejected(self):
        # 直接构造文件级单元模拟异常计划：目标端已有排除段落时拒绝整文件覆盖。
        local = src("# T\n" + SEC_LOCAL)
        remote = src("# T\n" + SEC_REMOTE)
        unit = {"id": "AGENTS.md:file", "kind": "file", "change": "modified",
                "allowed": ["local", "remote", "skip"]}
        with self.assertRaises(pi_sync.SyncError):
            pi_sync._merge_file_units("AGENTS.md", local, remote, [unit], {"AGENTS.md:file": "local"})

    def test_plan_round_trip_with_sections(self):
        local = src("# T\nLINE\n" + SEC_LOCAL)
        remote = src("# T\nline\n" + SEC_REMOTE)
        plan = pi_sync.plan_file("AGENTS.md", local, remote)
        stored = pi_sync.parse_json(pi_sync.canonical_json(plan), "AGENTS.md")
        self.assertEqual(pi_sync.plan_file("AGENTS.md", local, remote), stored)

    def test_non_excluded_markdown_diff_still_works(self):
        local = src("a\nb\nc\n")
        remote = src("a\nB\nc\n")
        plan = pi_sync.plan_file("AGENTS.md", local, remote)
        self.assertEqual(len(plan["units"]), 1)
        out_local, out_remote = pi_sync.compute_file_outputs(
            "AGENTS.md", local, remote, plan, resolve_all(plan, "remote")
        )
        self.assertEqual(out_local, remote.data)
        self.assertEqual(out_remote, remote.data)


if __name__ == "__main__":
    unittest.main()
