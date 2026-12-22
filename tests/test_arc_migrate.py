"""Deterministic contracts for the shared ARC migration evidence and plan."""

import importlib.util
import hashlib
import io
import json
import subprocess
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "arc_migrate", ROOT / "scripts/arc-migrate.py"
)
migration = importlib.util.module_from_spec(SPEC)


def signature_status(signer, primary=None):
    record = f"[GNUPG:] VALIDSIG {signer} 2026-12-01 1796083200 0 4 0 1 8 00"
    return record if primary is None else record + " " + primary


class ArcMigrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SPEC.loader.exec_module(migration)

    def setUp(self):
        self.addCleanup(patch.stopall)
        self.external = patch.object(
            subprocess, "run", side_effect=AssertionError("unmocked external command")
        ).start()
        self.target = {
            "account": "123456789012",
            "region": "us-east-1",
            "cluster": "synthetic",
            "arn": "arn:aws:eks:us-east-1:123456789012:cluster/synthetic",
            "uid": "864f9f55-12bc-452b-a74c-81c0903f0bc7",
            "context": "synthetic-context",
            "kubernetes": "1.35",
            "source_sha": "a" * 40,
        }
        self.pilots = migration.pilot_releases()
        self.historical = "example-historical/legacy"
        self.runners = {
            key: {
                "min": 1,
                "max": 3,
                "identity": migration.digest(key),
                "values": migration.digest([key, "original values"]),
                "consumers": ["github-repository:100"],
            }
            for key in [*self.pilots, self.historical]
        }
        self.names = [f"synthetic-{i}.actions.github.com" for i in range(4)]
        self.old = {name: migration.digest([name, "old"]) for name in self.names}
        self.new = {name: migration.digest([name, "new"]) for name in self.names}
        self.manifest = {
            "binding": self.target,
            "controller": "example-controllers/controller",
            "runners": self.runners,
            "batches": [[self.historical]],
            "crds": {"old": self.old, "new": self.new},
            "artifacts": {
                name: migration.digest(name) for name in migration.RECOVERY_ASSETS
            },
        }
        self.seal = migration.digest(self.manifest)

    def test_target_checks_sts_arn_endpoint_ca_and_uid_before_inventory(self):
        replies = [
            self.target["source_sha"],
            "",
            {"Account": self.target["account"]},
            {
                "cluster": {
                    "name": self.target["cluster"],
                    "arn": self.target["arn"],
                    "version": "1.35",
                    "status": "ACTIVE",
                    "endpoint": "https://synthetic.example",
                    "certificateAuthority": {"data": "Y2E="},
                }
            },
            "synthetic-config-cluster",
            {
                "server": "https://synthetic.example",
                "certificate-authority-data": "Y2E=",
            },
            {"metadata": {"uid": self.target["uid"]}},
        ]
        commands = Mock(side_effect=replies)
        migration.bind_target(
            self.target,
            Path("/explicit/kubeconfig"),
            commands,
            cache_dir=Path("/isolated"),
        )
        calls = [call.args[0] for call in commands.call_args_list]
        self.assertEqual(
            calls[2][:5], ["aws", "--profile", "sso", "--region", "us-east-1"]
        )
        for command in calls[4:]:
            self.assertIn("--kubeconfig", command)
            self.assertIn("/explicit/kubeconfig", command)
            self.assertIn("synthetic-context", command)
            self.assertIn("/isolated", command)
        for index, wrong in (
            (0, "b" * 40),
            (1, " M scripts/arc-migrate.py"),
            (2, {"Account": "000000000000"}),
            (3, {"cluster": {"arn": "foreign"}}),
            (
                5,
                {
                    "server": "https://foreign.example",
                    "certificate-authority-data": "Y2E=",
                },
            ),
            (
                5,
                {
                    "server": "https://synthetic.example",
                    "certificate-authority-data": "Y2I=",
                },
            ),
            (
                5,
                {
                    "server": "https://synthetic.example",
                    "certificate-authority-data": "Y2E=",
                    "insecure-skip-tls-verify": True,
                },
            ),
            (6, {"metadata": {"uid": "foreign"}}),
        ):
            with self.subTest(index=index, wrong=wrong):
                overrides = list(replies)
                overrides[index] = wrong
                refused = Mock(side_effect=overrides)
                with self.assertRaises(migration.Blocked):
                    migration.bind_target(
                        self.target, Path("/explicit/kubeconfig"), refused
                    )
                self.assertEqual(refused.call_count, index + 1)

    def runner(self):
        return {
            "metadata": {
                "name": "synthetic-scale-set",
                "namespace": "example-historical",
                "labels": {"helm.sh/chart": "gha-rs-0.14.2"},
                "annotations": {
                    "meta.helm.sh/release-name": "legacy",
                    "meta.helm.sh/release-namespace": "example-historical",
                },
            },
            "spec": {
                "githubConfigUrl": "https://github.com/synthetic/example",
                "githubConfigSecret": "arc-github-app",
                "runnerScaleSetName": "synthetic-label",
                "minRunners": 1,
                "maxRunners": 3,
                "template": {
                    "spec": {
                        "nodeSelector": {"runner-profile": "socketless"},
                        "imagePullSecrets": [{"name": "ghcr-pull"}],
                        "containers": [
                            {
                                "name": "runner",
                                "image": "example.test/runner@sha256:" + "a" * 64,
                            }
                        ],
                    }
                },
            },
        }

    def test_inspect_only_lists_arc_and_retains_historical_identity(self):
        controller = {
            "metadata": {
                "namespace": "example-controllers",
                "labels": {"helm.sh/chart": "gha-rs-controller-0.14.2"},
                "annotations": {
                    "meta.helm.sh/release-name": "controller",
                    "meta.helm.sh/release-namespace": "example-controllers",
                },
            },
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "manager",
                                "image": "example.test/controller:0.14.2",
                            }
                        ],
                    }
                }
            },
        }
        crd = {
            "metadata": {"name": "autoscalingrunnersets.actions.github.com"},
            "spec": {
                "group": "actions.github.com",
                "scope": "Namespaced",
                "names": {"plural": "autoscalingrunnersets"},
                "versions": [{"name": "v1alpha1", "served": True}],
            },
        }
        read = Mock(
            side_effect=[
                {"items": [crd]},
                {"items": [controller]},
                {"items": [self.runner()]},
            ]
        )
        observed = migration.inspect_arc(read)
        runner = observed["runners"][self.historical]
        self.assertEqual((runner["min"], runner["max"]), (1, 3))
        self.assertEqual(runner["scale_set"], "synthetic-label")
        self.assertEqual(runner["secret_ref"], "arc-github-app")
        self.assertEqual(runner["pull_refs"], ["ghcr-pull"])
        self.assertFalse(runner["maintained"])
        self.assertEqual(
            [call.args[0] for call in read.call_args_list],
            [
                "get",
                "get",
                "get",
            ],
        )
        self.assertNotIn("secret", str(read.call_args_list).lower())
        self.assertNotIn("helm", str(read.call_args_list).lower())

    def test_maintained_inventory_applies_eks_capacity_overrides(self):
        config = json.loads((ROOT / "arc/repositories/xcsh.yaml").read_text())
        inventory = migration.maintained_configs()
        overrides = [item for item in config["scale_sets"] if "aws_max_runners" in item]
        self.assertTrue(overrides)
        for item in overrides:
            key = f"{item['namespace']}/{item['release']}"
            with self.subTest(release=item["release"]):
                repository, observed = inventory[key]
                self.assertEqual(repository, config["repository"])
                self.assertEqual(observed["max_runners"], item["aws_max_runners"])

    def test_deprecated_pod_service_account_matches_canonical_name(self):
        template = self.runner()["spec"]["template"]
        spec = template["spec"]
        spec["serviceAccountName"] = "example-runner"
        spec["serviceAccount"] = "example-runner"
        report = migration.pod_projection(template)
        self.assertEqual(report["template_sha256"], migration.digest(template))

        spec["serviceAccount"] = "different-runner"
        with self.assertRaisesRegex(migration.Blocked, "alias differs"):
            migration.pod_projection(template)
        del spec["serviceAccountName"]
        with self.assertRaisesRegex(migration.Blocked, "alias differs"):
            migration.pod_projection(template)

    def test_inline_auth_and_unknown_runner_fields_refused(self):
        for field, value in (
            ("githubConfigSecret", {"github_token": "synthetic-token"}),
            ("customCredentials", "synthetic-token"),
            ("githubConfigUrl", "https://synthetic-token@github.com/synthetic/example"),
            (
                "template",
                {
                    "spec": {
                        "containers": [
                            {
                                "name": "runner",
                                "image": "img",
                                "env": [
                                    {"name": "SOME_KEY", "value": "synthetic-token"}
                                ],
                            }
                        ]
                    }
                },
            ),
        ):
            with self.subTest(field=field):
                runner = self.runner()
                runner["spec"][field] = value
                with self.assertRaises(migration.Blocked) as raised:
                    migration.inspect_runner(runner, {})
                self.assertNotIn("synthetic-token", str(raised.exception))

    def archive(self, members):
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w:gz") as archive:
            for name, content in members.items():
                member = tarfile.TarInfo(name)
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
        return output.getvalue()

    def test_helm_signature_and_bytes_are_checked_before_any_binary_execution(self):
        archive = self.archive({"linux-amd64/helm": b"synthetic-helm"})
        signer = "A" * 40
        pin = {
            "archive_sha256": hashlib.sha256(archive).hexdigest(),
            "signer_fingerprint": signer,
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, content in {
                "helm.tgz": archive,
                "helm.asc": b"synthetic-signature",
                "keyring.gpg": b"synthetic-key",
                "helm": b"synthetic-helm",
            }.items():
                (root / name).write_bytes(content)
            helm, package, signature, keyring = (
                root / name for name in ("helm", "helm.tgz", "helm.asc", "keyring.gpg")
            )
            for status in (
                "",
                signature_status("B" * 40),
                "[GNUPG:] BADSIG " + signer,
                "[GNUPG:] VALIDSIG " + signer,
                signature_status(signer).removesuffix("00") + "01",
                signature_status(signer) + "\n[GNUPG:] REVKEYSIG " + signer,
            ):
                with self.subTest(status=status):
                    with self.assertRaises(migration.Blocked):
                        migration.verify_helm(
                            helm,
                            package,
                            signature,
                            keyring,
                            pin,
                            Mock(return_value=status),
                        )
            verified = Mock(return_value=signature_status("B" * 40, signer))
            self.assertEqual(
                migration.verify_helm(helm, package, signature, keyring, pin, verified),
                hashlib.sha256(b"synthetic-helm").hexdigest(),
            )
            verified.assert_called_once_with(
                [
                    "gpgv",
                    "--status-fd",
                    "1",
                    "--keyring",
                    str(keyring),
                    str(signature),
                    "-",
                ],
                as_json=False,
                input_data=archive,
            )
            helm.write_bytes(b"replacement")
            with self.assertRaises(migration.Blocked):
                migration.verify_helm(helm, package, signature, keyring, pin, verified)
            scratch = root / "stage"
            scratch.mkdir(mode=0o700)
            with self.assertRaisesRegex(
                migration.Blocked, "changed after verification"
            ):
                migration.stage_helm(
                    helm, hashlib.sha256(b"synthetic-helm").hexdigest(), scratch
                )
            self.assertFalse((scratch / "helm").exists())
            package.write_bytes(b"replacement")
            verified.reset_mock()
            with self.assertRaises(migration.Blocked):
                migration.verify_helm(helm, package, signature, keyring, pin, verified)
            verified.assert_not_called()

    def test_crd_diff_uses_chart_bytes_bound_to_oci_manifest(self):
        chart_name = "gha-runner-scale-set-controller"

        def chart(version, schema_values):
            members = {
                f"{chart_name}/Chart.yaml": migration.canonical(
                    {"name": chart_name, "version": version}
                )
            }
            for name, value in schema_values.items():
                members[f"{chart_name}/crds/{name}.yaml"] = migration.canonical(
                    {
                        "apiVersion": "apiextensions.k8s.io/v1",
                        "kind": "CustomResourceDefinition",
                        "metadata": {"name": name},
                        "spec": {
                            "group": "actions.github.com",
                            "scope": "Namespaced",
                            "names": {"plural": name.split(".")[0]},
                            "versions": [{"name": value}],
                        },
                    }
                )
            package = self.archive(members)
            oci = migration.canonical(
                {
                    "schemaVersion": 2,
                    "layers": [
                        {
                            "mediaType": "application/vnd.cncf.helm.chart.content.v1.tar+gzip",
                            "digest": "sha256:" + hashlib.sha256(package).hexdigest(),
                            "size": len(package),
                        }
                    ],
                }
            )
            return package, oci, "sha256:" + hashlib.sha256(oci).hexdigest(), version

        old_inputs = chart("0.14.2", dict.fromkeys(self.names, "v1"))
        new_inputs = chart("0.15.1", dict.fromkeys(self.names, "v2"))
        old = migration.chart_crds(*old_inputs, load_yaml=migration.strict_json)
        new = migration.chart_crds(*new_inputs, load_yaml=migration.strict_json)
        self.assertEqual(migration.changed_crds(old, new), set(self.names))
        with self.assertRaises(migration.Blocked):
            migration.chart_crds(
                b"foreign", *old_inputs[1:], load_yaml=migration.strict_json
            )
        with self.assertRaises(migration.Blocked):
            migration.chart_crds(
                old_inputs[0],
                new_inputs[1],
                *old_inputs[2:],
                load_yaml=migration.strict_json,
            )

    def test_seal_source_artifacts_and_explicit_batches_are_required(self):
        migration.validate_manifest(
            self.manifest, self.seal, self.target, self.manifest["artifacts"]
        )
        for manifest, binding, artifacts in (
            (
                {**self.manifest, "controller": "different/controller"},
                self.target,
                self.manifest["artifacts"],
            ),
            (
                self.manifest,
                {**self.target, "source_sha": "b" * 40},
                self.manifest["artifacts"],
            ),
            (self.manifest, self.target, {}),
        ):
            with self.subTest(binding=binding, artifacts=artifacts):
                with self.assertRaises(migration.Blocked):
                    migration.validate_manifest(manifest, self.seal, binding, artifacts)
        for changes in (
            {"batches": []},
            {
                "runners": {
                    key: row
                    for key, row in self.runners.items()
                    if key not in self.pilots
                }
            },
            {
                "crds": {
                    "old": self.old,
                    "new": {**self.old, self.names[0]: self.new[self.names[0]]},
                }
            },
        ):
            invalid = {**self.manifest, **changes}
            with self.assertRaises(migration.Blocked):
                migration.validate_manifest(
                    invalid,
                    migration.digest(invalid),
                    self.target,
                    invalid["artifacts"],
                )

    def test_hold_requires_pinned_signature_exact_fleet_coverage_and_expiry(self):
        self.runners[self.historical]["consumers"] = ["github-repository:200"]
        census = {key: row["consumers"] for key, row in self.runners.items()}
        hold = {
            "kind": "arc-admission-hold-v1",
            "seal": migration.digest(self.manifest),
            "start": 10,
            "end": 20,
            "consumers": census,
        }
        signer = "A" * 40
        with tempfile.TemporaryDirectory() as directory:
            signature = Path(directory) / "hold.sig"
            keyring = Path(directory) / "keyring.gpg"
            signature.touch()
            keyring.touch()

            def verify(receipt, observed_census=None):
                return migration.verify_admission_hold(
                    migration.canonical(receipt),
                    signature,
                    keyring,
                    self.manifest,
                    census if observed_census is None else observed_census,
                )

            with patch.object(migration, "run") as gpgv:
                with self.assertRaisesRegex(migration.Blocked, "no reviewed"):
                    verify(hold)
                gpgv.assert_not_called()
            with (
                patch.dict(
                    migration.TOOLCHAIN, {"admission": {"signer_fingerprint": signer}}
                ),
                patch.object(
                    migration, "run", return_value=signature_status(signer)
                ) as gpgv,
                patch.object(migration.time, "time", return_value=10) as clock,
            ):
                self.assertEqual(verify(hold), 20)
                self.assertEqual(
                    gpgv.call_args.kwargs["input_data"], migration.canonical(hold)
                )
                for invalid in (
                    {**hold, "seal": "b" * 64},
                    {**hold, "start": 11},
                    {**hold, "end": 10},
                    {**hold, "start": True},
                    {**hold, "kind": "offline-synthetic"},
                    {**hold, "consumers": {key: census[key] for key in self.pilots}},
                    {
                        **hold,
                        "consumers": {
                            **census,
                            self.historical: ["github-repository:100"],
                        },
                    },
                    {
                        **hold,
                        "consumers": {
                            **census,
                            self.historical: census[self.historical] * 2,
                        },
                    },
                    {
                        **hold,
                        "consumers": {
                            **census,
                            "foreign/release": ["github-repository:100"],
                        },
                    },
                ):
                    with (
                        self.subTest(hold=invalid),
                        self.assertRaises(migration.Blocked),
                    ):
                        verify(invalid)
                with self.assertRaises(migration.Blocked):
                    verify(hold, {key: census[key] for key in self.pilots})
                clock.return_value = 20
                with self.assertRaisesRegex(migration.Blocked, "expired"):
                    verify(hold)
                clock.return_value = 11
                gpgv.return_value = signature_status("B" * 40)
                with self.assertRaisesRegex(migration.Blocked, "pinned signer"):
                    verify(hold)
                gpgv.return_value = ""
                with self.assertRaisesRegex(migration.Blocked, "signature"):
                    verify(hold)

    def test_drain_uses_both_sources_and_aborts_at_one_hour(self):
        clock = Mock(side_effect=[0, 0, 30, 30, 3600])
        observe = Mock(
            side_effect=[
                {"queued": 1, "running": 0, "active_arc": 0},
                {"queued": 0, "running": 0, "active_arc": 1},
            ]
        )
        sleep = Mock()
        with self.assertRaisesRegex(migration.Blocked, "60 minutes"):
            migration.wait_for_quiet(observe, clock, sleep)
        self.assertEqual(
            [call.args for call in observe.call_args_list], [(3600,), (3570,)]
        )
        self.assertEqual(sleep.call_args_list[0].args, (30,))
        migration.wait_for_quiet(
            lambda budget: {"queued": 0, "running": 0, "active_arc": 0},
            lambda: 0,
            Mock(),
        )
        with self.assertRaises(migration.Blocked):
            migration.wait_for_quiet(
                lambda budget: {"queued": 0, "running": 0}, lambda: 0, Mock()
            )

    def test_hold_does_not_replace_independent_rehearsal_coverage(self):
        rehearsal = {"seal": self.seal, "interruptions": list(migration.INTERRUPTIONS)}
        migration.check_rehearsal(rehearsal, self.seal)
        with self.assertRaisesRegex(migration.Blocked, "reviewed rehearsal"):
            migration.check_rehearsal(
                {**rehearsal, "interruptions": rehearsal["interruptions"][:-1]},
                self.seal,
            )

    def test_helm_metadata_uses_isolated_read_only_command(self):
        helm = Path("/scratch/helm")
        kubeconfig = Path("/explicit/kubeconfig")
        row = {
            "namespace": "example-historical",
            "name": "legacy",
            "revision": "2",
            "chart": "gha-runner-scale-set-0.14.2",
            "status": "deployed",
            "app_version": "ignored",
        }
        with patch.object(migration, "run", return_value=[row]) as command:
            self.assertEqual(
                migration.helm_release_metadata(
                    helm, kubeconfig, self.target["context"]
                ),
                {self.historical: (row["chart"], "deployed", "2")},
            )
            command.assert_called_once_with(
                [
                    str(helm),
                    "list",
                    "--kubeconfig",
                    str(kubeconfig),
                    "--kube-context",
                    self.target["context"],
                    "--all-namespaces",
                    "--max",
                    "0",
                    "--output",
                    "json",
                ],
                helm_home=Path("/scratch/helm-home"),
            )
            for rows in (None, [row, row], [{**row, "revision": "0"}]):
                with self.subTest(rows=rows), self.assertRaises(migration.Blocked):
                    command.return_value = rows
                    migration.helm_release_metadata(
                        helm, kubeconfig, self.target["context"]
                    )

    def test_helm_command_ignores_inherited_target_driver_and_plugins(self):
        with patch.dict(
            migration.os.environ,
            {
                "HELM_KUBEAPISERVER": "https://foreign.example",
                "HELM_DRIVER": "memory",
                "HELM_KUBECONTEXT": "foreign",
                "HELM_KUBEINSECURE_SKIP_TLS_VERIFY": "true",
                "HELM_PLUGINS": "/foreign/plugins",
                "HELM_DEBUG": "1",
            },
        ):
            self.external.side_effect = None
            self.external.return_value = subprocess.CompletedProcess([], 0, b"[]", b"")
            migration.run(
                ["/scratch/helm", "list"], helm_home=Path("/scratch/helm-home")
            )
        kwargs = self.external.call_args.kwargs
        self.assertTrue(kwargs["capture_output"])
        self.assertEqual(
            {
                key: value
                for key, value in kwargs["env"].items()
                if key.startswith("HELM_")
            },
            {
                "HELM_DRIVER": "secret",
                "HELM_NO_PLUGINS": "1",
                "HELM_CACHE_HOME": "/scratch/helm-home/cache",
                "HELM_CONFIG_HOME": "/scratch/helm-home/config",
                "HELM_DATA_HOME": "/scratch/helm-home/data",
            },
        )

    def test_helm_inventory_requires_deployed_exact_versions_including_historical(self):
        controller = self.manifest["controller"]
        inventory = {"controller": {controller: {}}, "runners": self.runners}
        releases = dict.fromkeys(
            self.runners, ("gha-runner-scale-set-0.14.2", "deployed", "1")
        )
        releases[controller] = (
            "gha-runner-scale-set-controller-0.14.2",
            "deployed",
            "3",
        )
        self.assertEqual(
            migration.match_helm_inventory(
                {**releases, "other/other": ("other-1", "pending-install", "1")},
                inventory,
            ),
            releases,
        )
        for rows in (
            {key: value for key, value in releases.items() if key != self.historical},
            {**releases, "older/orphan": releases[self.historical]},
            {
                **releases,
                self.historical: (
                    "gha-runner-scale-set-0.14.2",
                    "pending-upgrade",
                    "2",
                ),
            },
            {**releases, self.historical: ("foreign-0.14.2", "deployed", "1")},
            {
                **releases,
                controller: ("gha-runner-scale-set-controller-0.15.1", "deployed", "4"),
            },
        ):
            with self.subTest(rows=rows), self.assertRaises(migration.Blocked):
                migration.match_helm_inventory(rows, inventory)

    def test_order_pilots_batches_and_original_caps(self):
        plan = migration.upgrade_plan(self.manifest)
        steps = [op["step"] for op in plan]
        self.assertEqual(steps[0], "prove-quiet")
        self.assertEqual(steps[1:4], ["uninstall-runner"] * 3)
        self.assertEqual(
            steps[4:8],
            ["prove-cleanup", "uninstall-controller", "remove-crds", "install-crds"],
        )
        self.assertEqual(
            steps[8:16],
            [
                "install-controller",
                "install-runner",
                "install-runner",
                "verify-pilots",
                "install-runner",
                "verify-batch",
                "verify-fleet",
                "restore-bounds",
            ],
        )
        installed = [op for op in plan if op["step"] == "install-runner"]
        self.assertEqual(
            [op["release"] for op in installed], [*self.pilots, self.historical]
        )
        for operation in installed:
            row = self.runners[operation["release"]]
            self.assertEqual(operation["runner"], {**row, "min": 0})
        restored = {
            op["release"]: op["runner"] for op in plan if op["step"] == "restore-bounds"
        }
        self.assertEqual(restored, self.runners)
        self.assertEqual(steps[-1], "prove-original-bounds")

    def checkpoint(self, plan, index):
        return {
            "seal": self.seal,
            "completed": [migration.digest(action) for action in plan[:index]],
            "owner": "synthetic-exclusive-owner",
            "epoch": "synthetic-lease-epoch",
        }

    def test_cleanup_and_crd_gates_require_exact_state_and_no_leftovers(self):
        plan = migration.upgrade_plan(self.manifest)
        index = next(
            i for i, action in enumerate(plan) if action["step"] == "remove-crds"
        )
        receipt = self.checkpoint(plan, index)
        observation = {
            "releases": {},
            "runners": {},
            "crds": self.old,
            "arc_objects": 0,
            "registrations": 0,
            "finalizers": 0,
            "partial": False,
            "unexpected_arc": 0,
            "checkpoint_owner": receipt["owner"],
            "checkpoint_epoch": receipt["epoch"],
        }
        action = migration.next_step(
            self.manifest, index, "teardown", observation, receipt
        )
        self.assertEqual(action["step"], "remove-crds")
        for changes in (
            {"arc_objects": 1},
            {"registrations": 1},
            {"finalizers": 1},
            {"partial": True},
            {"unexpected_arc": 1},
            {"checkpoint_owner": "another-owner"},
            {"checkpoint_epoch": "stale"},
            {"crds": {**self.old, "unexpected.actions.github.com": "x"}},
            {"releases": {self.historical: "0.14.2"}},
        ):
            with self.subTest(changes=changes):
                with self.assertRaises(migration.Blocked):
                    migration.next_step(
                        self.manifest,
                        index,
                        "teardown",
                        {**observation, **changes},
                        receipt,
                    )
        with self.assertRaises(migration.Blocked):
            migration.next_step(self.manifest, index, "reinstall", observation, receipt)
        with self.assertRaises(migration.Blocked):
            migration.next_step(
                self.manifest,
                index,
                "teardown",
                observation,
                self.checkpoint(plan, index - 1),
            )

    def test_batch_refuses_missing_pilot_qualification_or_runner_drift(self):
        plan = migration.upgrade_plan(self.manifest)
        index = next(
            i
            for i, action in enumerate(plan)
            if action.get("release") == self.historical
            and action["step"] == "install-runner"
        )
        receipt = self.checkpoint(plan, index)
        observation = {
            "releases": dict.fromkeys(
                [self.manifest["controller"], *self.pilots], "0.15.1"
            ),
            "runners": {key: {**self.runners[key], "min": 0} for key in self.pilots},
            "crds": self.new,
            "partial": False,
            "unexpected_arc": 0,
            "checkpoint_owner": receipt["owner"],
            "checkpoint_epoch": receipt["epoch"],
            "qualified": {
                key: {"job": "success", "deregistered": True} for key in self.pilots
            },
        }
        self.assertEqual(
            migration.next_step(
                self.manifest, index, "reinstall", observation, receipt
            )["release"],
            self.historical,
        )
        for changes in (
            {"qualified": {}},
            {"qualified": {self.pilots[0]: {"job": "success", "deregistered": True}}},
            {
                "runners": {
                    **observation["runners"],
                    self.pilots[0]: {**self.runners[self.pilots[0]], "max": 4},
                }
            },
        ):
            with self.subTest(changes=changes):
                with self.assertRaises(migration.Blocked):
                    migration.next_step(
                        self.manifest,
                        index,
                        "reinstall",
                        {**observation, **changes},
                        receipt,
                    )

    def test_rollback_uses_old_charts_at_each_known_boundary(self):
        for stage, releases, crds in (
            ("runners-removed", {self.manifest["controller"]: "0.14.2"}, self.old),
            ("controller-removed", {}, self.old),
            ("crds-removed", {}, {}),
            ("crds-replaced", {}, self.new),
        ):
            with self.subTest(stage=stage):
                plan = migration.recovery_plan(self.manifest, releases, crds)
                self.assertNotIn("helm-rollback", [op["step"] for op in plan])
                self.assertEqual(
                    [op["step"] for op in plan].count("install-crds"),
                    int(crds != self.old),
                )
                controllers = [op for op in plan if op["step"] == "install-controller"]
                self.assertEqual(len(controllers), int(not releases))
                if controllers:
                    self.assertEqual(controllers[0]["version"], "0.14.2")
                self.assertEqual(
                    {
                        op["release"]: op["runner"]
                        for op in plan
                        if op["step"] == "install-runner"
                    },
                    self.runners,
                )
        with self.assertRaises(migration.Blocked):
            migration.recovery_plan(
                self.manifest, {}, {self.names[0]: "unrecognized-schema"}
            )

    def test_inspect_cli_prints_counts_without_creating_a_bundle(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target, kubeconfig, bundle = (
                root / name for name in ("target.json", "kubeconfig", "bundle.json")
            )
            target.write_text(json.dumps(self.target))
            target.chmod(0o600)
            kubeconfig.touch(mode=0o600)
            (root / "helm").write_bytes(b"synthetic-helm")
            argv = [
                "inspect",
                "--target",
                str(target),
                "--kubeconfig",
                str(kubeconfig),
                "--bundle",
                str(bundle),
                "--helm",
                str(root / "helm"),
                "--helm-archive",
                str(root / "archive"),
                "--helm-signature",
                str(root / "signature"),
                "--helm-keyring",
                str(root / "keyring"),
            ]
            report = {
                "controller": {"example/manager": {}},
                "runners": {self.historical: {"maintained": False}},
                "maintained_not_observed": [],
                "crds": self.old,
            }
            releases = {
                "example/manager": (
                    "gha-runner-scale-set-controller-0.14.2",
                    "deployed",
                    "1",
                ),
                self.historical: ("gha-runner-scale-set-0.14.2", "deployed", "1"),
            }
            with (
                patch.object(
                    migration,
                    "verify_helm",
                    return_value=hashlib.sha256(b"synthetic-helm").hexdigest(),
                ) as verify,
                patch.object(migration, "bind_target") as bind,
                patch.object(migration, "inspect_arc", return_value=report) as survey,
                patch.object(
                    migration, "helm_release_metadata", return_value=releases
                ) as helm_list,
                redirect_stdout(io.StringIO()) as output,
            ):
                self.assertEqual(migration.main(argv), 0)
            verify.assert_called_once()
            self.assertEqual(bind.call_args.args[:2], (self.target, kubeconfig))
            survey.assert_called_once_with(bind.return_value)
            self.assertEqual(helm_list.call_count, 2)
            staged, config, context = helm_list.call_args.args
            self.assertEqual((config, context), (kubeconfig, self.target["context"]))
            self.assertNotEqual(staged, root / "helm")
            self.assertFalse(staged.exists())
            result = json.loads(output.getvalue())
            self.assertEqual(
                result,
                {
                    "status": "survey-only",
                    "acceptance": "blocked",
                    "arc_crds": 4,
                    "controllers": 1,
                    "historical_runner_sets": 1,
                    "runner_sets": 1,
                    "maintained_not_observed": 0,
                },
            )
            self.assertNotIn(self.target["account"], output.getvalue())
            self.assertNotIn(self.historical, output.getvalue())
            self.assertFalse(bundle.exists())
            with (
                patch.object(
                    migration,
                    "verify_helm",
                    return_value=hashlib.sha256(b"synthetic-helm").hexdigest(),
                ),
                patch.object(migration, "bind_target"),
                patch.object(migration, "inspect_arc", return_value=report),
                patch.object(
                    migration,
                    "helm_release_metadata",
                    side_effect=[
                        releases,
                        {
                            **releases,
                            self.historical: (
                                releases[self.historical][0],
                                "deployed",
                                "2",
                            ),
                        },
                    ],
                ),
                redirect_stdout(io.StringIO()) as output,
                redirect_stderr(io.StringIO()) as errors,
            ):
                self.assertEqual(migration.main(argv), 1)
                self.assertIn("changed during", errors.getvalue())
                self.assertEqual(output.getvalue(), "")
            self.assertFalse(bundle.exists())
        self.external.assert_not_called()

    def test_cli_mutating_phases_never_execute_commands_with_fabricated_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "target.json"
            target.write_text(json.dumps(self.target))
            target.chmod(0o600)
            for phase in (
                "snapshot",
                "drain",
                "teardown",
                "reinstall",
                "verify",
                "resume",
                "rollback",
            ):
                with (
                    self.subTest(phase=phase),
                    redirect_stderr(io.StringIO()) as errors,
                ):
                    self.assertEqual(
                        migration.main(
                            [
                                phase,
                                "--target",
                                str(target),
                                "--bundle",
                                str(root / "bundle.json"),
                                "--helm",
                                str(root / "helm"),
                                "--kubeconfig",
                                str(root / "kubeconfig"),
                            ]
                        ),
                        1,
                    )
                    self.assertIn("blocked", errors.getvalue())
            self.assertFalse((root / "bundle.json").exists())
        self.external.assert_not_called()


if __name__ == "__main__":
    unittest.main()
