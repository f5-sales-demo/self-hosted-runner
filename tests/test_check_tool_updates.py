import importlib.util
import unittest
from unittest.mock import patch
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("check_tool_updates", ROOT / "scripts/check-tool-updates.py")
assert SPEC and SPEC.loader
updates = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(updates)


class CheckToolUpdatesTest(unittest.TestCase):
    def test_version_comparison_accepts_release_prefix(self):
        self.assertTrue(updates.newer("v2.3.4", "2.3.3"))
        self.assertFalse(updates.newer("v2.3.4", "2.3.4"))

    def test_report_includes_update_and_unmonitored_tool(self):
        original = updates.latest
        try:
            updates.latest = lambda tool, config: "2.0.0"
            report, errors, skipped, monitored = updates.check({"update_sources": {"runner": {"strategy": "node"}}, "tools": [{"name": "runner", "version": "1.0.0", "source": "test"}, {"name": "snapshot", "version": "1.0.0", "source": "test"}]})
            self.assertEqual([], errors)
            self.assertEqual("runner", report[0]["name"])
            self.assertEqual(1, monitored)
            self.assertEqual("snapshot", skipped[0]["name"])
        finally:
            updates.latest = original

    def test_antigravity_manifest_uses_the_official_version_field(self):
        original = updates.request_json
        try:
            updates.request_json = lambda url: {"version": "1.2.3"}
            self.assertEqual(
                "1.2.3",
                updates.latest(
                    {"version": "1.1.15"},
                    {
                        "strategy": "antigravity-manifest",
                        "manifest_url": "https://example.invalid/manifests/linux_amd64.json",
                    },
                ),
            )
        finally:
            updates.request_json = original


    def test_python_candidate_requires_all_distribution_channels(self):
        config = {
            "actions_platforms": [["linux", "24.04", "x64"]],
            "homebrew_bottles": ["arm64_tahoe", "arm64_golden_gate"],
            "uv_platforms": ["x86_64"],
        }
        release = [
            {"name": "Python 3.15.9", "is_published": True, "pre_release": False},
            {"name": "Python 3.15.10", "is_published": True, "pre_release": False},
            {"name": "Python 3.16.0rc1", "is_published": True, "pre_release": True},
            {"name": "Python 3.17.0", "is_published": False, "pre_release": False},
        ]
        asset = {
            "platform": "linux", "platform_version": "24.04", "arch": "x64",
            "download_url": "https://github.com/actions/python-versions/releases/download/test",
        }
        manifest = [{"version": "3.15.10", "stable": True, "files": [asset]}]
        digest = "a" * 64
        bottles = {name: {"sha256": digest} for name in config["homebrew_bottles"]}
        brew = {"versions": {"stable": "3.15.10"}, "bottle": {"stable": {"files": bottles}}}
        uv = {
            "cpython-3.15.10-linux-x86_64-gnu": {
                "url": "https://github.com/astral-sh/python-build-standalone/releases/download/test",
                "sha256": digest,
            }
        }
        inputs = [release, manifest, brew, {"tag_name": "0.14.0"}, uv]
        with patch.object(updates, "request_json", side_effect=inputs):
            self.assertEqual("3.15.10", updates.python_release(config, "3.15.3"))
        with patch.object(updates, "request_json", side_effect=[*inputs[:-1], {}]):
            with self.assertRaisesRegex(ValueError, "uv Linux x86_64"):
                updates.python_release(config, "3.15.3")


    def test_node_candidate_crosses_major_without_selecting_prereleases(self):
        config = {
            "actions_platforms": [["linux", "arm64"]],
            "homebrew_bottles": ["arm64_tahoe"],
            "image_variants": ["alpine"],
        }
        version = "27.0.0"
        releases = [{"version": value} for value in ("v28.0.0-alpha.1", "v26.15.10", "v27.0.0")]
        manifest = [{
            "version": version,
            "stable": True,
            "files": [{
                "platform": "linux",
                "arch": "arm64",
                "download_url": "https://github.com/actions/node-versions/releases/download/test",
            }],
        }]
        brew = {"versions": {"stable": version}, "bottle": {"stable": {"files": {
            "arm64_tahoe": {"sha256": "a" * 64},
        }}}}
        image = {"images": [
            {"architecture": arch, "os": "linux", "digest": "sha256:" + "a" * 64}
            for arch in ("amd64", "arm64")
        ]}
        archives = {f"node-v{version}-linux-{arch}.tar.xz" for arch in ("x64", "arm64")}
        with patch.object(updates, "signed_node_archives", return_value=archives):
            with patch.object(updates, "request_json", side_effect=[releases, manifest, brew, image]):
                self.assertEqual(version, updates.node_release(config, "26.15.1"))
            with patch.object(updates, "request_json", side_effect=[releases, manifest, brew, {}]):
                with self.assertRaisesRegex(ValueError, "container 27.0.0-alpine"):
                    updates.node_release(config, "26.15.1")
