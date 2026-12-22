from __future__ import annotations

import json
import math
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class RunnerPlatformContractTests(unittest.TestCase):
    def test_shared_capacity_contract(self) -> None:
        contract = json.loads((ROOT / "terraform/runner-pools.json").read_text())
        pools = contract["pools"]
        enabled = sum(
            pool["maximum"] * pool["vcpus"]
            for pool in pools.values()
            if pool["enabled"]
        )
        all_pools = sum(pool["maximum"] * pool["vcpus"] for pool in pools.values())
        self.assertEqual(492, enabled)
        self.assertEqual(652, all_pools)
        self.assertEqual(615, contract["capacity"]["initial_quota_floor"])
        self.assertEqual(1, contract["capacity"]["aws_compute_minimum"])
        self.assertEqual(26, contract["capacity"]["aws_compute_maximum"])
        self.assertEqual(14, contract["capacity"]["aws_container_build_maximum"])
        self.assertEqual(
            5,
            pools["container_build"]["maximum"],
            "Azure build capacity stays unchanged",
        )
        self.assertEqual(908, contract["capacity"]["aws_initial_maximum_vcpus"])
        self.assertEqual(1160, contract["capacity"]["aws_initial_quota_floor"])
        self.assertEqual(940, contract["capacity"]["aws_candidate_maximum_vcpus"])
        self.assertEqual(1200, contract["capacity"]["aws_candidate_quota_floor"])
        self.assertEqual(815, contract["capacity"]["density_enabled_quota_floor"])
        self.assertEqual(1068, contract["capacity"]["aws_density_enabled_maximum_vcpus"])
        self.assertEqual(1335, contract["capacity"]["aws_density_enabled_quota_floor"])
        aws_initial = sum(
            (
                contract["capacity"]["aws_compute_maximum"]
                if name == "compute"
                else contract["capacity"]["aws_container_build_maximum"]
                if name == "container_build"
                else pool["maximum"]
            )
            * pool["vcpus"]
            for name, pool in pools.items()
            if pool["enabled"]
        )
        self.assertEqual(908, aws_initial)
        self.assertEqual(
            940, aws_initial + pools["compute_32_vcpu_density_candidate"]["vcpus"]
        )
        self.assertEqual(
            1068,
            aws_initial + 5 * pools["compute_32_vcpu_density_candidate"]["vcpus"],
        )
        self.assertLessEqual(math.ceil((aws_initial + 19) / 0.8), 1160)
        self.assertLessEqual(math.ceil((aws_initial + 32 + 19) / 0.8), 1200)
        self.assertEqual(
            9,
            pools["compute"]["maximum"],
            "Azure's shared pool contract stays unchanged",
        )
        self.assertEqual(0, pools["compute"]["minimum"], "Azure stays scale-to-zero")
        self.assertFalse(pools["compute_32_vcpu_density_candidate"]["enabled"])
        self.assertEqual(
            "compute-16-vcpu-candidate", pools["compute_16_vcpu_candidate"]["profile"]
        )

    def test_azure_and_aws_are_independent_roots(self) -> None:
        azure = (ROOT / "terraform/azure/runner-fleet/versions.tf").read_text()
        aws = (ROOT / "terraform/aws/runner-fleet/versions.tf").read_text()
        self.assertIn('backend "azurerm"', azure)
        self.assertNotIn('backend "s3"', azure)
        self.assertIn('backend "s3"', aws)
        self.assertNotIn("azurerm", aws)
        self.assertEqual(
            "aws/bootstrap.tfstate",
            self._backend_key("terraform/aws/bootstrap/backend.hcl.example"),
        )
        self.assertEqual(
            "aws/runner-fleet.tfstate",
            self._backend_key("terraform/aws/runner-fleet/backend.hcl.example"),
        )
        for relative in (
            "terraform/aws/bootstrap/backend.hcl.example",
            "terraform/aws/runner-fleet/backend.hcl.example",
        ):
            backend = (ROOT / relative).read_text()
            for forbidden in ("access_key", "secret_key", "profile", "role_arn"):
                self.assertNotIn(forbidden, backend)

    def test_bootstrap_stays_local_until_backend_identifiers_exist(self) -> None:
        helper = (ROOT / "scripts/runner-platform.sh").read_text()
        self.assertIn('if [[ "$stack" == bootstrap && ! -f "$backend" ]]', helper)
        self.assertIn(
            'mv -- "$backend_declaration" "$disabled_backend_declaration"', helper
        )
        self.assertIn("trap restore_backend_declaration EXIT", helper)
        self.assertIn('terraform -chdir="$root" init -reconfigure', helper)
        self.assertIn(
            'terraform -chdir="$root" init -migrate-state -force-copy', helper
        )
        self.assertIn('output -json >"$plan_dir/$cloud-$stack.outputs.json"', helper)
        self.assertIn('chmod 0600 "$plan_dir/$cloud-$stack.outputs.json"', helper)
        self.assertEqual(3, helper.count('terraform -chdir="$root" show -json "$plan"'))
        self.assertNotIn('      terraform show -json "$plan"', helper)
        readme = (ROOT / "terraform/aws/README.md").read_text()
        self.assertLess(
            readme.index("scripts/runner-platform.sh aws apply"),
            readme.index(
                "cp terraform/aws/bootstrap/backend.hcl.example "
                "terraform/aws/bootstrap/backend.hcl"
            ),
        )

    def test_aws_security_and_node_contract(self) -> None:
        source = (ROOT / "terraform/aws/runner-fleet/main.tf").read_text()
        for required in (
            'capacity_type   = "ON_DEMAND"',
            'ami_type        = "AL2023_x86_64_STANDARD"',
            'http_tokens                 = "required"',
            "volume_size           = 128",
            'volume_type           = "gp3"',
            "endpoint_private_access = true",
            "endpoint_public_access  = true",
            'enabled_cluster_log_types = ["api", "audit", "authenticator", "controllerManager", "scheduler"]',
            "retention_in_days = 30",
            'for_each = toset(["self-hosted-runner", "renovate"])',
            'image_tag_mutability = "IMMUTABLE"',
            "scan_on_push = true",
            'bootstrap_addon_names = toset(["vpc-cni", "eks-pod-identity-agent"])',
            "aws_eks_pod_identity_association.vpc_cni,",
            'resource "aws_eks_addon" "bootstrap"',
            'resource "aws_eks_addon" "node"',
        ):
            self.assertIn(required, source)
        self.assertNotIn("SPOT", source)
        self.assertNotIn("remote_access", source)
        self.assertIn(
            'key                 = "k8s.io/cluster-autoscaler/node-template/resources/ephemeral-storage"',
            source,
        )
        self.assertIn('value               = "100Gi"', source)
        preflight = (ROOT / "scripts/aws-preflight.sh").read_text()
        self.assertIn(
            "amazon-eks-node-al2023-x86_64-standard-1.35-v20260911", preflight
        )
        self.assertNotIn("recommended/release_version", preflight)
        self.assertIn('[[ "$plan_path" == /* ]]', preflight)
        self.assertIn(
            'terraform -chdir="$state_root" show -json "$plan_path"', preflight
        )
        self.assertNotIn('  terraform show -json "$1"', preflight)

    def test_aws_autoscaler_matches_kubernetes_minor_and_rbac(self) -> None:
        source = (ROOT / "scripts/aws-addons.sh").read_text()
        self.assertIn("autoscaler_chart_version=9.59.0", source)
        self.assertIn("autoscaler_tag=v1.35.0", source)
        self.assertIn(
            "--set-string extraArgs.expendable-pods-priority-cutoff=-1001", source
        )
        for resource in ("resourceclaims", "resourceslices", "deviceclasses"):
            self.assertIn(resource, source)

    def test_aws_runner_nodes_resist_az_rebalance_during_jobs(self) -> None:
        guard = (ROOT / "scripts/aws-runner-az-rebalance.sh").read_text()
        helper = (ROOT / "scripts/runner-platform.sh").read_text()
        self.assertIn("usage: $0 <verify|suspend>", guard)
        self.assertIn("autoscaling suspend-processes", guard)
        self.assertIn("--scaling-processes AZRebalance", guard)
        self.assertIn("AZRebalance must remain suspended", guard)
        self.assertIn('"$repo_root/scripts/aws-runner-az-rebalance.sh" suspend', helper)

    def test_registry_contract_accepts_only_immutable_approved_references(self) -> None:
        prepull = json.loads((ROOT / "arc/prepull/values.schema.json").read_text())
        renovate = json.loads((ROOT / "renovate-system/values.schema.json").read_text())
        for pattern in (
            prepull["properties"]["image"]["pattern"],
            renovate["properties"]["image"]["pattern"],
        ):
            self.assertIn("ghcr", pattern)
            self.assertIn("azurecr", pattern)
            self.assertIn("ecr", pattern)
            self.assertIn("sha256", pattern)

    def test_parallel_qualification_is_one_32_vcpu_pair_and_evidence_gated(
        self,
    ) -> None:
        contract = json.loads(
            (ROOT / "config/aws-parallel-qualification.json").read_text()
        )
        self.assertEqual(
            ("aws", "us-east-1", "c6a.8xlarge"),
            (contract["provider"], contract["region"], contract["instance_type"]),
        )
        self.assertEqual(
            "xcsh-compute-32-vcpu-density-candidate", contract["runner_label"]
        )
        self.assertEqual(20, contract["candidate_workers"])
        self.assertEqual(10, contract["production_workers"])
        self.assertEqual(0, contract["rollback_workers"])
        self.assertEqual(2, contract["max_concurrency"])
        self.assertFalse(contract["concurrent_flag_allowed"])
        self.assertEqual(1, contract["qualification"]["matched_pairs"])
        self.assertTrue(contract["qualification"]["source_and_image_frozen"])
        self.assertEqual(
            {"pod_resources", "manifest_digest", "output_inventory"},
            {
                field
                for field in contract["required_evidence"]
                if field in {"pod_resources", "manifest_digest", "output_inventory"}
            },
        )
        gates = contract["promotion_gates"]
        self.assertEqual(1, gates["matched_comparisons"])
        self.assertEqual(0.8, gates["maximum_memory_ratio"])
        self.assertFalse(gates["node_pressure_allowed"])
        self.assertTrue(gates["typescript_duration_must_decrease"])
        self.assertTrue(gates["critical_path_duration_must_decrease"])
        self.assertTrue(gates["byte_identical_output"])

    def test_aws_candidate_switch_is_isolated_from_azure(self) -> None:
        variables = (ROOT / "terraform/aws/runner-fleet/variables.tf").read_text()
        aws = (ROOT / "terraform/aws/runner-fleet/main.tf").read_text()
        azure = (ROOT / "terraform/azure/runner-fleet/main.tf").read_text()
        self.assertIn('variable "enable_compute_32_vcpu_candidate"', variables)
        self.assertIn("default     = false", variables)
        self.assertIn("maximum = 1", aws)
        self.assertIn("aws_candidate_quota_floor", aws)
        self.assertNotIn("enable_compute_32_vcpu_candidate", azure)

    @staticmethod
    def _backend_key(relative: str) -> str:
        for line in (ROOT / relative).read_text().splitlines():
            if line.strip().startswith("key"):
                return line.split("=", 1)[1].strip().strip('"')
        raise AssertionError("backend key missing")


if __name__ == "__main__":
    unittest.main()
