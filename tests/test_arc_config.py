#!/usr/bin/env python3
from __future__ import annotations

import copy
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "arc_config", ROOT / "scripts/arc-config.py"
)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


CONFIG_DIR = ROOT / "arc/repositories"


class ArcConfigTests(unittest.TestCase):
    def test_repository_configs_are_exact(self) -> None:
        expected = {
            "xcsh.yaml": {
                "repository": "https://github.com/f5-sales-demo/xcsh",
                "socketless": ("arc-runners-xcsh-socketless", "xcsh-socketless", 0, 10),
                "container-build": (
                    "arc-runners-xcsh-container-build",
                    "xcsh-container-build",
                    0,
                    3,
                ),
                "compute": (
                    "arc-runners-xcsh-compute",
                    "xcsh-compute",
                    0,
                    4,
                ),
                "compute-16-vcpu-candidate": (
                    "arc-runners-xcsh-compute-16-vcpu-candidate",
                    "xcsh-compute-16-vcpu-candidate",
                    0,
                    1,
                ),
                "compute-32-vcpu-density-candidate": (
                    "arc-runners-xcsh-c32-density",
                    "xcsh-compute-32-vcpu-density-candidate",
                    0,
                    1,
                ),
            },
        }
        for filename, contract in expected.items():
            with self.subTest(filename=filename):
                config = MODULE.load_config(ROOT / "arc/repositories" / filename, ROOT)
                self.assertEqual(contract["repository"], config["repository"])
                profiles = {item["profile"]: item for item in config["scale_sets"]}
                expected_profiles = set(contract) - {"repository"}
                self.assertEqual(expected_profiles, set(profiles))
                for profile in expected_profiles:
                    item = profiles[profile]
                    self.assertEqual(
                        contract[profile],
                        (
                            item["namespace"],
                            item["runner_scale_set_name"],
                            item["min_runners"],
                            item["max_runners"],
                        ),
                    )
                    self.assertEqual(f"arc/{profile}-values.yaml", item["values"])

    def test_docs_repository_configs_are_exact(self) -> None:
        expected = {
            "f5-sales-demo.github.io": ("docs", 3, 1),
            "docs-builder": ("docs-builder", 4, 2),
            "docs-theme": ("docs-theme", 3, 1),
            "i18n-core": ("i18n-core", 3, 1),
            "starlight-llms-txt": ("starlight-llms-txt", 3, 1),
            "docs-icons": ("docs-icons", 3, 1),
        }
        for repository, (release_prefix, socketless_max, container_max) in expected.items():
            with self.subTest(repository=repository):
                config = MODULE.load_config(CONFIG_DIR / f"{repository}.yaml", ROOT)
                self.assertEqual(
                    f"https://github.com/f5-sales-demo/{repository}",
                    config["repository"],
                )
                profiles = {item["profile"]: item for item in config["scale_sets"]}
                for profile, maximum in (
                    ("socketless", socketless_max),
                    ("container-build", container_max),
                ):
                    item = profiles[profile]
                    self.assertEqual(
                        f"arc-runners-{release_prefix}-{profile}", item["namespace"]
                    )
                    self.assertEqual(f"{release_prefix}-{profile}", item["release"])
                    self.assertEqual(f"docs-{profile}", item["runner_scale_set_name"])
                    self.assertEqual(0, item["min_runners"])
                    self.assertEqual(maximum, item["max_runners"])

    def test_managed_repository_configs_are_exact(self) -> None:
        expected = {
            "docs-control": (8, 2),
            "api-specs": (6, 2),
            "api-specs-enriched": (6, 2),
            "terraform-provider-xcsh": (6, 2),
            "devcontainer": (4, 2),
            "console": (4, 1),
            "marketplace": (4, 1),
            "marketplace-claude-code": (4, 1),
            "multi-cloud-networking": (4, 1),
            "origin-server": (4, 1),
            "starlight-mega-menu": (4, 1),
            "vscode-xcsh": (4, 1),
            "xcsh-action": (4, 1),
            "xcsh-chrome-extension": (4, 1),
            "administration": (3, 1),
            "api-protection": (3, 1),
            "apt-repo": (3, 1),
            "bot-advanced": (3, 1),
            "bot-standard": (3, 1),
            "cdn": (3, 1),
            "cdn-simulator": (3, 1),
            "client-side-defense": (3, 1),
            "ddos": (3, 1),
            "demo-resource-template": (3, 1),
            "demo-resources": (3, 1),
            "dns": (3, 1),
            "herdr": (3, 1),
            "html-to-markdown": (3, 1),
            "canada": (3, 1),
            "nginx": (3, 1),
            "observability": (3, 1),
            "statistics": (3, 1),
            "prompt-charity": (3, 1),
            "ansible": (3, 1),
            "order-of-operations": (3, 1),
            "gitops": (3, 1),
            "certificate-management": (3, 1),
            "blindfold-contract": (3, 1),
            "traffic-generator": (3, 1),
            "was": (3, 1),
            "webapp-api-protection": (3, 1),
        }
        self.assertEqual(41, len(expected))
        self.assertEqual(
            {f"https://github.com/f5-sales-demo/{name}" for name in expected},
            MODULE.MANAGED_COHORT,
        )
        for repository, (socketless_max, container_max) in expected.items():
            with self.subTest(repository=repository):
                config = MODULE.load_config(CONFIG_DIR / f"{repository}.yaml", ROOT)
                self.assertEqual(
                    f"https://github.com/f5-sales-demo/{repository}",
                    config["repository"],
                )
                profiles = {item["profile"]: item for item in config["scale_sets"]}
                for profile, maximum in (
                    ("socketless", socketless_max),
                    ("container-build", container_max),
                ):
                    item = profiles[profile]
                    self.assertEqual(
                        f"arc-runners-{'canada-topology' if repository == 'canada' else repository}-{profile}", item["namespace"]
                    )
                    self.assertEqual(f"{'canada-topology' if repository == 'canada' else repository}-{profile}", item["release"])
                    self.assertEqual(
                        f"managed-{profile}", item["runner_scale_set_name"]
                    )
                    self.assertEqual(0, item["min_runners"])
                    self.assertEqual(maximum, item["max_runners"])

    def test_managed_compute_profiles_are_exact(self) -> None:
        expected = {"api-specs-enriched": (0, 2), "terraform-provider-xcsh": (1, 6)}
        for repository, (minimum, maximum) in expected.items():
            config = MODULE.load_config(CONFIG_DIR / f"{repository}.yaml", ROOT)
            compute = next(
                item for item in config["scale_sets"] if item["profile"] == "compute"
            )
            self.assertEqual(f"arc-runners-{repository}-compute", compute["namespace"])
            self.assertEqual(f"{repository}-compute", compute["release"])
            self.assertEqual(f"{repository}-compute", compute["runner_scale_set_name"])
            self.assertEqual(
                (minimum, maximum), (compute["min_runners"], compute["max_runners"])
            )

    def test_aws_caps_change_only_the_existing_xcsh_linux_releases(self) -> None:
        for path in CONFIG_DIR.glob("*.yaml"):
            with self.subTest(repository=path.name):
                expected = MODULE.load_config(path, ROOT)
                if path.name == "xcsh.yaml":
                    bounds = {"socketless": (10, 16), "compute": (4, 18), "container-build": (3, 9)}
                    for spec in expected["scale_sets"]:
                        if spec["profile"] in bounds:
                            base, aws = bounds[spec["profile"]]
                            self.assertEqual(base, spec["max_runners"])
                            self.assertEqual(0, spec["min_runners"])
                            spec["max_runners"] = aws
                self.assertEqual(expected, MODULE.load_config(path, ROOT, aws=True))

    def test_aws_cap_rejects_missing_foreign_and_malformed_overrides(self) -> None:
        original = json.loads((CONFIG_DIR / "xcsh.yaml").read_text())
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "xcsh.yaml"
            for invalid in (None, True, 4, 8, 10, "12", 13):
                with self.subTest(override=invalid):
                    config = copy.deepcopy(original)
                    compute = next(
                        spec
                        for spec in config["scale_sets"]
                        if spec["profile"] == "compute"
                    )
                    if invalid is None:
                        del compute["aws_max_runners"]
                    else:
                        compute["aws_max_runners"] = invalid
                    config_path.write_text(json.dumps(config))
                    with self.assertRaises(MODULE.ConfigError):
                        MODULE.load_config(config_path, ROOT, aws=True)
            original["scale_sets"][-1]["aws_max_runners"] = 16
            config_path.write_text(json.dumps(original))
            with self.assertRaises(MODULE.ConfigError):
                MODULE.load_config(config_path, ROOT, aws=True)

    def test_production_compute_caps_aggregate_to_twelve(self) -> None:
        expected = {
            "xcsh": 4,
            "api-specs-enriched": 2,
            "terraform-provider-xcsh": 6,
        }
        observed = {}
        for repository, maximum in expected.items():
            config = MODULE.load_config(CONFIG_DIR / f"{repository}.yaml", ROOT)
            compute = next(
                item for item in config["scale_sets"] if item["profile"] == "compute"
            )
            self.assertEqual(1 if repository == "terraform-provider-xcsh" else 0, compute["min_runners"])
            self.assertEqual(maximum, compute["max_runners"])
            observed[repository] = compute["max_runners"]
        self.assertEqual(12, sum(observed.values()))

    def test_candidate_compute_caps_preserve_azure_and_bound_xcsh_to_one(self) -> None:
        expected = {
            "xcsh": 1,
            "api-specs-enriched": 2,
            "terraform-provider-xcsh": 3,
        }
        observed = {}
        for repository, maximum in expected.items():
            config = MODULE.load_config(CONFIG_DIR / f"{repository}.yaml", ROOT)
            candidate = next(
                item
                for item in config["scale_sets"]
                if item["profile"] == "compute-32-vcpu-density-candidate"
            )
            self.assertEqual(0, candidate["min_runners"])
            self.assertEqual(maximum, candidate["max_runners"])
            self.assertEqual(
                (
                    "xcsh-compute-32-vcpu-density-candidate"
                    if repository == "xcsh"
                    else f"{repository}-32vcpu-candidate"
                ),
                candidate["runner_scale_set_name"],
            )
            observed[repository] = candidate["max_runners"]
        self.assertEqual(6, sum(observed.values()))

    def test_d16_candidate_demand_is_exactly_one_on_its_dedicated_pool(self) -> None:
        configs = MODULE.validate_complete_config_set(
            sorted(CONFIG_DIR.glob("*.yaml")), ROOT
        )
        candidate_demand = sum(
            spec["max_runners"]
            for config in configs
            for spec in config["scale_sets"]
            if spec["profile"] == "compute-16-vcpu-candidate"
        )
        self.assertEqual(1, candidate_demand)

    def test_enabled_config_omits_the_disabled_density_candidate(self) -> None:
        config = MODULE.load_config(CONFIG_DIR / "xcsh.yaml", ROOT)
        enabled = MODULE.enabled_config(config, ROOT)
        profiles = {spec["profile"] for spec in enabled["scale_sets"]}
        self.assertIn("compute-16-vcpu-candidate", profiles)
        self.assertNotIn("compute-32-vcpu-density-candidate", profiles)
        self.assertEqual(4, len(profiles))

    def test_aws_opt_in_enables_the_approved_density_candidates(self) -> None:
        config = MODULE.load_config(CONFIG_DIR / "xcsh.yaml", ROOT)
        enabled = MODULE.enabled_config(
            config, ROOT, enable_compute_32_vcpu_candidate=True
        )
        profiles = {spec["profile"] for spec in enabled["scale_sets"]}
        self.assertIn("compute-32-vcpu-density-candidate", profiles)
        self.assertEqual(5, len(profiles))
        provider = MODULE.load_config(
            CONFIG_DIR / "terraform-provider-xcsh.yaml", ROOT
        )
        provider_enabled = MODULE.enabled_config(
            provider, ROOT, enable_compute_32_vcpu_candidate=True
        )
        self.assertIn(
            "compute-32-vcpu-density-candidate",
            {spec["profile"] for spec in provider_enabled["scale_sets"]},
        )
        managed = MODULE.load_config(CONFIG_DIR / "api-specs-enriched.yaml", ROOT)
        managed_enabled = MODULE.enabled_config(
            managed, ROOT, enable_compute_32_vcpu_candidate=True
        )
        self.assertNotIn(
            "compute-32-vcpu-density-candidate",
            {spec["profile"] for spec in managed_enabled["scale_sets"]},
        )

    def test_deployment_helpers_default_to_enabled_profiles_with_candidate_opt_in(self) -> None:
        for relative in (
            "scripts/arc-deploy.sh",
            "scripts/arc-github-app-secret.sh",
            "scripts/arc-ghcr-pull-secret.sh",
        ):
            with self.subTest(relative=relative):
                source = (ROOT / relative).read_text()
                self.assertIn("--enabled-only", source)
                self.assertIn("--enable-compute-32-vcpu-candidate", source)

    def test_config_directory_exactly_covers_catalog(self) -> None:
        catalog = json.loads(
            (ROOT / "catalog/governed-repositories.json").read_text(encoding="utf-8")
        )
        expected = {
            repository.split("/", 1)[1] for repository in catalog["repositories"]
        }
        self.assertEqual(expected, {path.stem for path in CONFIG_DIR.glob("*.yaml")})
        self.assertEqual(48, len(expected))

    def test_all_configs_have_globally_safe_identities(self) -> None:
        paths = sorted(CONFIG_DIR.glob("*.yaml"))
        configs = MODULE.validate_complete_config_set(paths, ROOT)
        self.assertEqual(len(paths), len(configs))
        docs = [
            config for config in configs if config["repository"] in MODULE.DOCS_COHORT
        ]
        self.assertEqual(6, len(docs))
        managed = [
            config
            for config in configs
            if config["repository"] in MODULE.MANAGED_COHORT
        ]
        self.assertEqual(41, len(managed))
        self.assertEqual(48, len(configs))

    def test_complete_config_set_rejects_missing_repository(self) -> None:
        paths = sorted(CONFIG_DIR.glob("*.yaml"))
        with self.assertRaisesRegex(MODULE.ConfigError, "coverage mismatch"):
            MODULE.validate_complete_config_set(paths[:-1], ROOT)

    def test_cross_config_collisions_fail_closed(self) -> None:
        first = MODULE.load_config(CONFIG_DIR / "docs-icons.yaml", ROOT)
        second = MODULE.load_config(CONFIG_DIR / "xcsh.yaml", ROOT)
        mutations = []
        for field in ("namespace", "release", "runner_scale_set_name"):
            bad = copy.deepcopy(second)
            bad["scale_sets"][0][field] = first["scale_sets"][0][field]
            mutations.append(bad)
        duplicate_repository = copy.deepcopy(second)
        duplicate_repository["repository"] = first["repository"]
        mutations.append(duplicate_repository)
        with tempfile.TemporaryDirectory() as directory:
            first_path = Path(directory) / "first.json"
            second_path = Path(directory) / "second.json"
            first_path.write_text(json.dumps(first), encoding="utf-8")
            for config in mutations:
                second_path.write_text(json.dumps(config), encoding="utf-8")
                with self.subTest(config=config), self.assertRaises(MODULE.ConfigError):
                    MODULE.validate_config_set([first_path, second_path], ROOT)

    def test_shared_labels_cannot_escape_or_swap(self) -> None:
        escaped_docs = MODULE.load_config(CONFIG_DIR / "xcsh.yaml", ROOT)
        escaped_docs["scale_sets"][0]["runner_scale_set_name"] = "docs-socketless"
        escaped_managed = MODULE.load_config(CONFIG_DIR / "xcsh.yaml", ROOT)
        escaped_managed["scale_sets"][0]["runner_scale_set_name"] = "managed-socketless"
        swapped_docs = MODULE.load_config(CONFIG_DIR / "f5-sales-demo.github.io.yaml", ROOT)
        swapped_docs["scale_sets"][0]["runner_scale_set_name"] = "docs-container-build"
        swapped_docs["scale_sets"][1]["runner_scale_set_name"] = "docs-socketless"
        swapped_managed = MODULE.load_config(CONFIG_DIR / "administration.yaml", ROOT)
        swapped_managed["scale_sets"][0]["runner_scale_set_name"] = (
            "managed-container-build"
        )
        swapped_managed["scale_sets"][1]["runner_scale_set_name"] = "managed-socketless"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.json"
            for config in (
                escaped_docs,
                escaped_managed,
                swapped_docs,
                swapped_managed,
            ):
                path.write_text(json.dumps(config), encoding="utf-8")
                with self.subTest(config=config), self.assertRaises(MODULE.ConfigError):
                    MODULE.load_config(path, ROOT)

    def test_profile_values_are_repository_neutral(self) -> None:
        for profile in MODULE.PROFILES:
            values = (ROOT / f"arc/{profile}-values.yaml").read_text(encoding="utf-8")
            for forbidden in (
                "runnerScaleSetName:",
                "minRunners:",
                "maxRunners:",
                "xcsh",
            ):
                self.assertNotIn(forbidden, values)

    def test_malformed_configuration_fails_closed(self) -> None:
        baseline = MODULE.load_config(ROOT / "arc/repositories/xcsh.yaml", ROOT)
        mutations = []
        bad = copy.deepcopy(baseline)
        bad["repository"] = "git@github.com:f5-sales-demo/xcsh"
        mutations.append(bad)
        bad = copy.deepcopy(baseline)
        bad["extra"] = True
        mutations.append(bad)
        bad = copy.deepcopy(baseline)
        bad["scale_sets"][1]["profile"] = "socketless"
        mutations.append(bad)
        bad = copy.deepcopy(baseline)
        bad["scale_sets"][1]["namespace"] = bad["scale_sets"][0]["namespace"]
        mutations.append(bad)
        bad = copy.deepcopy(baseline)
        bad["scale_sets"][0]["release"] = "Not_DNS"
        mutations.append(bad)
        bad = copy.deepcopy(baseline)
        bad["scale_sets"][0]["min_runners"] = -1
        mutations.append(bad)
        bad = copy.deepcopy(baseline)
        bad["scale_sets"][0]["max_runners"] = 0
        mutations.append(bad)
        bad = copy.deepcopy(baseline)
        bad["scale_sets"][0]["max_runners"] = 9
        mutations.append(bad)
        bad = copy.deepcopy(baseline)
        bad["scale_sets"][0]["values"] = "../socketless-values.yaml"
        mutations.append(bad)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.json"
            for config in mutations:
                path.write_text(json.dumps(config), encoding="utf-8")
                with self.subTest(config=config), self.assertRaises(MODULE.ConfigError):
                    MODULE.load_config(path, ROOT)

    def test_compute_profile_allowlist_is_exact_and_socketless(self) -> None:
        xcsh = MODULE.load_config(CONFIG_DIR / "xcsh.yaml", ROOT)
        compute = next(
            item for item in xcsh["scale_sets"] if item["profile"] == "compute"
        )
        self.assertEqual("arc-runners-xcsh-compute", compute["namespace"])
        values = (ROOT / compute["values"]).read_text(encoding="utf-8")
        self.assertIn("runner-profile: compute", values)
        self.assertIn('cpu: "14"', values)
        self.assertIn("memory: 48Gi", values)
        self.assertIn('cpu: "15"', values)
        self.assertIn("memory: 56Gi", values)
        self.assertNotIn("privileged: true", values)
        self.assertNotIn("DOCKER_HOST", values)
        self.assertIn("name: RUNNER_PROFILE", values)
        self.assertIn("name: RUNNER_IMAGE_DIGEST", values)
        self.assertEqual(4, compute["max_runners"])

        unapproved = MODULE.load_config(CONFIG_DIR / "f5-sales-demo.github.io.yaml", ROOT)
        unapproved["scale_sets"].append(copy.deepcopy(compute))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.json"
            path.write_text(json.dumps(unapproved), encoding="utf-8")
            with self.assertRaisesRegex(MODULE.ConfigError, "approved allowlist"):
                MODULE.load_config(path, ROOT)

    def test_duplicate_json_keys_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "duplicate.json"
            path.write_text(
                '{"repository":"a","repository":"b","scale_sets":[]}', encoding="utf-8"
            )
            with self.assertRaises(MODULE.ConfigError):
                MODULE.load_config(path, ROOT)


if __name__ == "__main__":
    unittest.main()
