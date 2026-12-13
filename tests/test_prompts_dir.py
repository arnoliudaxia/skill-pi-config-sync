"""`prompts/` 目录同步的离线测试：只读临时目录与假 client，不联网、不读真实配置。"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import pi_sync  # noqa: E402

# 与 normalize_base_url 输出等价的 HTTPS 根：path 段逐个百分号编码、以 / 结尾。
BASE = "https://dav.example.com/dav/%E9%85%8D%E7%BD%AE%E5%90%8C%E6%AD%A5/pi/"


def src(value=None):
    if value is None:
        return pi_sync.Source()
    if isinstance(value, bytes):
        return pi_sync.Source(value)
    if isinstance(value, str):
        return pi_sync.Source(value.encode("utf-8"))
    return pi_sync.Source(json.dumps(value, ensure_ascii=False).encode())


def multistatus(entries):
    """entries: [(href, is_collection)] -> DAV multistatus 字节。"""
    parts = []
    for href, collection in entries:
        resource_type = (
            "<D:resourcetype><D:collection/></D:resourcetype>"
            if collection
            else "<D:resourcetype/>"
        )
        parts.append(
            "<D:response><D:href>" + href + "</D:href>"
            "<D:propstat><D:prop>" + resource_type + "</D:prop>"
            "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
        )
    return (
        '<?xml version="1.0" encoding="utf-8"?><D:multistatus xmlns:D="DAV:">'
        + "".join(parts)
        + "</D:multistatus>"
    ).encode("utf-8")


class FakeClient:
    """按目录返回已经归一化的 (相对路径, 是否目录) 列表；不发起任何请求。"""

    def __init__(self, listing=None, contents=None):
        self.listing = {key: list(value) for key, value in (listing or {}).items()}
        self.contents = dict(contents or {})
        self.propfind_calls = []

    def propfind(self, directory):
        self.propfind_calls.append(directory)
        return list(self.listing.get(directory, []))

    def get(self, path):
        if path not in self.contents:
            return pi_sync.Source()
        return pi_sync.Source(self.contents[path], f'"etag-{path}"')


class DiscoveryTests(unittest.TestCase):
    def test_local_discovery_is_recursive_sorted_and_skips_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "prompts" / "sub").mkdir(parents=True)
            (root / "prompts" / "b.md").write_text("b\n", encoding="utf-8")
            (root / "prompts" / "sub" / "a.md").write_text("a\n", encoding="utf-8")
            (root / "prompts" / "z.txt").write_text("z\n", encoding="utf-8")
            # prompts 外的文件不参与发现
            (root / "AGENTS.md").write_text("x\n", encoding="utf-8")
            linked = root / "prompts" / "link.md"
            created = True
            try:
                os.symlink(root / "AGENTS.md", linked)
            except (OSError, NotImplementedError):
                created = False
            found = pi_sync.discover_local_dir(root, "prompts")
            self.assertEqual(
                found,
                ["prompts/b.md", "prompts/sub/a.md", "prompts/z.txt"],
            )
            if created:
                self.assertNotIn("prompts/link.md", found)

    def test_local_discovery_missing_directory_is_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(pi_sync.discover_local_dir(Path(directory), "prompts"), [])

    def test_remote_discovery_recurses_and_sorts(self):
        client = FakeClient(
            {
                "prompts": [
                    ("prompts/z.md", False),
                    ("prompts/sub", True),
                ],
                "prompts/sub": [
                    ("prompts/sub/a.md", False),
                ],
            }
        )
        self.assertEqual(
            pi_sync.discover_remote_dir(client, "prompts"),
            ["prompts/sub/a.md", "prompts/z.md"],
        )
        self.assertEqual(sorted(client.propfind_calls), ["prompts", "prompts/sub"])

    def test_remote_discovery_rejects_too_deep_recursion(self):
        listing = {}
        for index in range(pi_sync.MAX_SYNC_DIR_DEPTH + 5):
            parent = "prompts" if index == 0 else f"prompts/d{index - 1}"
            listing[parent] = [(f"prompts/d{index}", True)]
        client = FakeClient(listing)
        with self.assertRaises(pi_sync.SyncError):
            pi_sync.discover_remote_dir(client, "prompts")

    def test_union_is_sorted_and_paths_prefix_matches_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "prompts").mkdir()
            (root / "prompts" / "b.md").write_text("b\n", encoding="utf-8")
            client = FakeClient({"prompts": [("prompts/a.md", False)]})
            self.assertEqual(
                pi_sync.discover_paths(root, client),
                ["prompts/a.md", "prompts/b.md"],
            )
            paths = pi_sync.sync_paths(root, client)
            self.assertEqual(paths[: len(pi_sync.FILES)], list(pi_sync.FILES))
            self.assertEqual(paths[len(pi_sync.FILES):], ["prompts/a.md", "prompts/b.md"])
            # 只查本地时也能用
            self.assertEqual(pi_sync.discover_paths(root), ["prompts/b.md"])


class PromptPlanTests(unittest.TestCase):
    def test_both_sides_present_is_unchanged_regardless_of_content(self):
        # prompts/ 只按文件名同步：两端都有即一致，不比较内容（md/json/其他一视同仁）。
        cases = [
            ("prompts/a.md", src("# t\na\nb\n"), src("# t\na\nB\n")),
            ("prompts/nested/config.json", src({"a": 1}), src({"a": 2})),
            ("prompts/logo.bin", src(b"\x00binary-local"), src(b"\x00binary-remote")),
        ]
        for path, local, remote in cases:
            with self.subTest(path=path):
                plan = pi_sync.plan_file(path, local, remote)
                self.assertEqual(plan["action"], "unchanged")
                self.assertEqual(plan["units"], [])
                self.assertEqual(
                    pi_sync.compute_file_outputs(path, local, remote, plan, {}),
                    (local.data, remote.data),
                )

    def test_local_only_file_suggests_copy_to_remote(self):
        local = src(b"only-local")
        remote = pi_sync.Source()
        plan = pi_sync.plan_file("prompts/logo.bin", local, remote)
        self.assertEqual(plan["units"][0]["change"], "local_only")
        self.assertEqual(plan["units"][0]["auto"], "update_remote")
        self.assertEqual(plan["action"], "update_remote")
        out_local, out_remote = pi_sync.compute_file_outputs(
            "prompts/logo.bin", local, remote, plan, {}
        )
        self.assertEqual(out_local, local.data)
        self.assertEqual(out_remote, local.data)

    def test_remote_only_file_suggests_copy_to_local(self):
        local = pi_sync.Source()
        remote = src(b"only-remote")
        plan = pi_sync.plan_file("prompts/logo.bin", local, remote)
        self.assertEqual(plan["units"][0]["change"], "remote_only")
        self.assertEqual(plan["units"][0]["auto"], "update_local")
        self.assertEqual(plan["action"], "update_local")
        out_local, out_remote = pi_sync.compute_file_outputs(
            "prompts/logo.bin", local, remote, plan, {}
        )
        self.assertEqual(out_local, remote.data)
        self.assertEqual(out_remote, remote.data)

    def test_paths_outside_whitelist_and_dirs_are_rejected(self):
        for path in ("mcp.json", "skills/x.md", "promptsx/a.md", "prompts/../x.md"):
            with self.subTest(path=path):
                with self.assertRaises(pi_sync.SyncError):
                    pi_sync.plan_file(path, src("a\n"), src("b\n"))

    def test_remote_file_url_accepts_prompts_subtree_only(self):
        self.assertTrue(pi_sync.remote_file_url(BASE, "prompts").startswith(BASE))
        self.assertTrue(pi_sync.remote_file_url(BASE, "prompts/sub/x.md").startswith(BASE))
        for path in ("mcp.json", "prompts/../x.md", "other/x.md"):
            with self.subTest(path=path):
                with self.assertRaises(pi_sync.SyncError):
                    pi_sync.remote_file_url(BASE, path)


class PropfindParsingTests(unittest.TestCase):
    def test_absolute_path_hrefs_are_decoded_and_relative(self):
        data = multistatus(
            [
                (pi_sync.quote("/dav/配置同步/pi/prompts/", safe="/"), True),
                (pi_sync.quote("/dav/配置同步/pi/prompts/a b.md", safe="/"), False),
                (pi_sync.quote("/dav/配置同步/pi/prompts/sub", safe="/"), True),
            ]
        )
        # 目录自身的 href 被跳过；百分号编码的路径与空格被 unquote。
        self.assertEqual(
            pi_sync.parse_propfind(data, BASE, "prompts"),
            [("prompts/a b.md", False), ("prompts/sub", True)],
        )

    def test_full_url_hrefs_and_trailing_slash_are_handled(self):
        data = multistatus(
            [
                (BASE + "prompts/", True),
                (BASE + "prompts/a.md", False),
                ("https://dav.example.com" + pi_sync.quote("/dav/配置同步/pi/prompts/b.md", safe="/"), False),
            ]
        )
        self.assertEqual(
            pi_sync.parse_propfind(data, BASE, "prompts"),
            [("prompts/a.md", False), ("prompts/b.md", False)],
        )

    def test_traversal_and_illegal_paths_are_rejected(self):
        cases = [
            "/dav/配置同步/pi/prompts/../secret.md",
            "/dav/配置同步/pi/prompts/%2E%2E/secret.md",
            "/dav/配置同步/pi/prompts//a.md",
            "/dav/配置同步/pi/prompts/a%5Cb.md",
            "/dav/配置同步/pi/prompts/a%01b.md",
        ]
        for href in cases:
            with self.subTest(href=href):
                with self.assertRaises(pi_sync.SyncError):
                    pi_sync.parse_propfind(multistatus([(href, False)]), BASE, "prompts")

    def test_href_outside_base_or_other_host_is_rejected(self):
        cases = [
            "/other/pi/prompts/a.md",
            "https://evil.example.com/dav/%E9%85%8D%E7%BD%AE%E5%90%8C%E6%AD%A5/pi/prompts/a.md",
            "http://dav.example.com/dav/%E9%85%8D%E7%BD%AE%E5%90%8C%E6%AD%A5/pi/prompts/a.md",
        ]
        for href in cases:
            with self.subTest(href=href):
                with self.assertRaises(pi_sync.SyncError):
                    pi_sync.parse_propfind(multistatus([(href, False)]), BASE, "prompts")

    def test_href_outside_requested_directory_is_rejected(self):
        data = multistatus([("/dav/配置同步/pi/AGENTS.md", False)])
        with self.assertRaises(pi_sync.SyncError):
            pi_sync.parse_propfind(data, BASE, "prompts")

    def test_invalid_xml_and_missing_href_are_rejected(self):
        with self.assertRaises(pi_sync.SyncError):
            pi_sync.parse_propfind(b"not xml", BASE, "prompts")
        with self.assertRaises(pi_sync.SyncError):
            pi_sync.parse_propfind(b'<D:multistatus xmlns:D="DAV:"><D:response/></D:multistatus>', BASE, "prompts")


class LoadPlanTests(unittest.TestCase):
    def write_plan(self, directory, paths):
        path = Path(directory) / "plan.json"
        payload = {
            "version": pi_sync.PLAN_VERSION,
            "local_root": str(Path(directory)),
            "base_url": BASE,
            "files": [{"path": item, "units": []} for item in paths],
        }
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_version_is_seven(self):
        self.assertEqual(pi_sync.PLAN_VERSION, 7)

    def test_valid_dynamic_plan_is_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = list(pi_sync.FILES) + ["prompts/a.md", "prompts/sub/b.json"]
            plan = pi_sync.load_plan(self.write_plan(directory, paths))
        self.assertEqual([item["path"] for item in plan["files"]], paths)

    def test_invalid_dynamic_paths_are_rejected(self):
        cases = {
            "unsorted": list(pi_sync.FILES) + ["prompts/b.md", "prompts/a.md"],
            "duplicate": list(pi_sync.FILES) + ["prompts/a.md", "prompts/a.md"],
            "outside_dir": list(pi_sync.FILES) + ["mcp.json"],
            "traversal": list(pi_sync.FILES) + ["prompts/../AGENTS.md"],
            "empty_segment": list(pi_sync.FILES) + ["prompts//a.md"],
            "missing_files": ["AGENTS.md"],
            "wrong_order": list(reversed(pi_sync.FILES)),
        }
        for name, paths in cases.items():
            with self.subTest(case=name):
                with tempfile.TemporaryDirectory() as directory:
                    with self.assertRaises(pi_sync.SyncError):
                        pi_sync.load_plan(self.write_plan(directory, paths))

    def test_old_version_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_plan(directory, list(pi_sync.FILES))
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["version"] = 6
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(pi_sync.SyncError):
                pi_sync.load_plan(path)


class ApplyDiscoveryTests(unittest.TestCase):
    def build(self, root, client):
        paths = pi_sync.sync_paths(root, client)
        local = pi_sync.read_all_local(root, paths)
        remote = pi_sync.read_all_remote(client, paths)
        plan = pi_sync.build_plan(root, BASE, local, remote)
        return paths, local, remote, plan

    def test_plan_starts_with_files_then_sorted_prompts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "prompts").mkdir()
            (root / "prompts" / "b.md").write_text("b\n", encoding="utf-8")
            client = FakeClient(
                {"prompts": [("prompts/a.md", False)]},
                {"prompts/a.md": b"a\n"},
            )
            paths, local, remote, plan = self.build(root, client)
            self.assertEqual(paths[len(pi_sync.FILES):], ["prompts/a.md", "prompts/b.md"])
            self.assertEqual([item["path"] for item in plan["files"]], paths)
            self.assertEqual(plan["version"], pi_sync.PLAN_VERSION)
            # 计划里只有元数据，不含 prompts 文件内容
            self.assertNotIn("b\\n", json.dumps(plan))

    def test_apply_accepts_unchanged_discovery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "prompts").mkdir()
            (root / "prompts" / "a.md").write_text("a\n", encoding="utf-8")
            client = FakeClient({"prompts": [("prompts/a.md", False)]},
                                {"prompts/a.md": b"a\n"})
            _, local, remote, plan = self.build(root, client)
            self.assertEqual(pi_sync.apply_plan(plan, root, BASE, {}, local, remote, client),
                             ([], None))

    def test_apply_rejects_new_remote_prompt_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "prompts").mkdir()
            (root / "prompts" / "a.md").write_text("a\n", encoding="utf-8")
            client = FakeClient({"prompts": [("prompts/a.md", False)]},
                                {"prompts/a.md": b"a\n"})
            _, local, remote, plan = self.build(root, client)
            client.listing["prompts"].append(("prompts/new.md", False))
            with self.assertRaises(pi_sync.SyncError):
                pi_sync.apply_plan(plan, root, BASE, {}, local, remote, client)

    def test_apply_rejects_new_local_prompt_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "prompts").mkdir()
            (root / "prompts" / "a.md").write_text("a\n", encoding="utf-8")
            client = FakeClient({"prompts": [("prompts/a.md", False)]},
                                {"prompts/a.md": b"a\n"})
            _, local, remote, plan = self.build(root, client)
            (root / "prompts" / "b.md").write_text("b\n", encoding="utf-8")
            with self.assertRaises(pi_sync.SyncError):
                pi_sync.apply_plan(plan, root, BASE, {}, local, remote, client)

    def test_apply_rejects_deleted_prompt_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "prompts").mkdir()
            (root / "prompts" / "a.md").write_text("a\n", encoding="utf-8")
            client = FakeClient({"prompts": [("prompts/a.md", False)]},
                                {"prompts/a.md": b"a\n"})
            _, local, remote, plan = self.build(root, client)
            client.listing["prompts"] = []
            with self.assertRaises(pi_sync.SyncError):
                pi_sync.apply_plan(plan, root, BASE, {}, local, remote, client)

    def test_apply_ignores_content_changes_between_plan_and_apply(self):
        # 两端都有的 prompts 文件在 plan 后内容被修改：不阻塞 apply，也不产生写入。
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "prompts").mkdir()
            (root / "prompts" / "a.md").write_text("a\n", encoding="utf-8")
            client = FakeClient({"prompts": [("prompts/a.md", False)]},
                                {"prompts/a.md": b"a\n"})
            paths = pi_sync.sync_paths(root, client)
            _, _, _, plan = self.build(root, client)
            # plan 之后两端内容都变了
            (root / "prompts" / "a.md").write_text("local-v2\n", encoding="utf-8")
            client.contents["prompts/a.md"] = b"remote-v2\n"
            local = pi_sync.read_all_local(root, paths)
            remote = pi_sync.read_all_remote(client, paths)
            self.assertEqual(
                pi_sync.apply_plan(plan, root, BASE, {}, local, remote, client),
                ([], None),
            )
            # 两端内容保持各自修改后的值
            self.assertEqual((root / "prompts" / "a.md").read_text("utf-8"), "local-v2\n")


if __name__ == "__main__":
    unittest.main()
