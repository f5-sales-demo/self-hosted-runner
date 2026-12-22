from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "aws_plan_preflight", ROOT / "scripts/aws-plan-preflight.py"
)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def plan(
    resource_type="aws_vpc",
    actions=None,
    values=None,
    provider="registry.terraform.io/hashicorp/aws",
):
    return {
        "configuration": {"provider_config": {"aws": {"full_name": provider}}},
        "resource_changes": [
            {
                "address": f"{resource_type}.test",
                "type": resource_type,
                "change": {"actions": actions or ["create"]},
            }
        ],
        "planned_values": {
            "root_module": {
                "resources": [
                    {
                        "address": f"{resource_type}.test",
                        "mode": "managed",
                        "type": resource_type,
                        "values": values or {},
                    }
                ]
            }
        },
    }


class AwsPlanPreflightTests(unittest.TestCase):
    def test_accepts_approved_create(self) -> None:
        MODULE.validate_plan(plan())

    def test_ignores_read_only_aws_data_sources(self) -> None:
        value = plan()
        value["resource_changes"].append(
            {
                "address": "data.aws_caller_identity.current",
                "mode": "data",
                "type": "aws_caller_identity",
                "change": {"actions": ["read"]},
            }
        )
        MODULE.validate_plan(value)

    def test_rejects_azure_provider_and_foreign_resources(self) -> None:
        with self.assertRaisesRegex(MODULE.PlanError, "Azure"):
            MODULE.validate_plan(
                plan(provider="registry.terraform.io/hashicorp/azurerm")
            )
        with self.assertRaisesRegex(MODULE.PlanError, "outside"):
            MODULE.validate_plan(plan(resource_type="aws_lambda_function"))

    def test_rejects_delete_replacement_public_and_spot(self) -> None:
        with self.assertRaisesRegex(MODULE.PlanError, "replacement"):
            MODULE.validate_plan(plan(actions=["delete", "create"]))
        with self.assertRaisesRegex(MODULE.PlanError, "public"):
            MODULE.validate_plan(plan(values={"map_public_ip_on_launch": True}))
        with self.assertRaisesRegex(MODULE.PlanError, "Spot"):
            MODULE.validate_plan(plan(values={"capacity_type": "SPOT"}))
        with self.assertRaisesRegex(MODULE.PlanError, "open"):
            MODULE.validate_plan(plan(values={"public_access_cidrs": ["0.0.0.0/0"]}))

    def test_destroy_requires_explicit_mode(self) -> None:
        MODULE.validate_plan(plan(actions=["delete"]), allow_destroy=True)

    def test_rejects_unpinned_node_release_and_image(self) -> None:
        with self.assertRaisesRegex(MODULE.PlanError, "AL2023 release"):
            MODULE.validate_plan(plan(values={"release_version": "latest"}))
        with self.assertRaisesRegex(MODULE.PlanError, "unpinned image"):
            MODULE.validate_plan(
                plan(values={"image": "example.invalid/runner:latest"})
            )
        with self.assertRaisesRegex(MODULE.PlanError, "add-on"):
            MODULE.validate_plan(
                plan(values={"addon_name": "coredns", "addon_version": "latest"})
            )

    def test_ignores_provider_identity_metadata(self) -> None:
        value = plan(
            resource_type="aws_eks_addon",
            values={
                "addon_name": "eks-pod-identity-agent",
                "addon_version": "v1.3.8-eksbuild.2",
            },
        )
        value["planned_values"]["root_module"]["resources"][0]["identity"] = {
            "account_id": "123456789012",
            "addon_name": "eks-pod-identity-agent",
            "cluster_name": "github-actions-runners",
            "region": "us-east-1",
        }
        MODULE.validate_plan(value)

    def test_candidate_only_rejects_unrelated_changes(self) -> None:
        with self.assertRaisesRegex(MODULE.PlanError, "outside the AWS candidate"):
            MODULE.validate_plan(plan(), candidate_only=True)

    def test_candidate_only_accepts_candidate_node_group_changes(self) -> None:
        value = plan(resource_type="aws_eks_node_group")
        value["resource_changes"][0]["address"] = (
            'aws_eks_node_group.runner["compute_32_vcpu_density_candidate"]'
        )
        MODULE.validate_plan(value, candidate_only=True)

    def test_candidate_only_accepts_candidate_template_resource_tag(self) -> None:
        value = plan(resource_type="aws_autoscaling_group_tag")
        value["resource_changes"][0]["address"] = (
            "aws_autoscaling_group_tag.candidate_template_ephemeral_storage[0]"
        )
        MODULE.validate_plan(value, candidate_only=True)

    def test_arm64_ami_allowed_only_for_the_dedicated_node_group(self) -> None:
        value = plan(
            resource_type="aws_eks_node_group",
            values={"ami_type": "AL2023_ARM_64_STANDARD"},
        )
        with self.assertRaisesRegex(MODULE.PlanError, "pinned AL2023"):
            MODULE.validate_plan(value)

        value["resource_changes"][0]["address"] = MODULE.ARM64_NODE_GROUP_ADDRESS
        resource = value["planned_values"]["root_module"]["resources"][0]
        resource["address"] = MODULE.ARM64_NODE_GROUP_ADDRESS
        MODULE.validate_plan(value, arm64_container_build_only=True)

        resource["values"]["ami_type"] = "AL2023_x86_64_STANDARD"
        with self.assertRaisesRegex(MODULE.PlanError, "pinned AL2023"):
            MODULE.validate_plan(value, arm64_container_build_only=True)

    def test_arm64_scope_accepts_only_the_dedicated_maximum_update(self) -> None:
        value = plan(resource_type="aws_eks_node_group", actions=["update"])
        resource_change = value["resource_changes"][0]
        resource_change["address"] = MODULE.ARM64_NODE_GROUP_ADDRESS
        before = {
            "scaling_config": [{"min_size": 0, "desired_size": 1, "max_size": 1}],
            "ami_type": "AL2023_ARM_64_STANDARD",
        }
        after = {**before, "scaling_config": [{**before["scaling_config"][0], "max_size": 4}]}
        resource_change["change"].update(before=before, after=after)
        MODULE.validate_plan(value, arm64_container_build_only=True)

        for updated in (
            {**after, "ami_type": "AL2023_x86_64_STANDARD"},
            {**after, "scaling_config": [{**after["scaling_config"][0], "desired_size": 4}]},
            {**after, "scaling_config": [{**after["scaling_config"][0], "min_size": 1}]},
            {**after, "scaling_config": [{**after["scaling_config"][0], "max_size": None}]},
        ):
            with self.subTest(updated=updated):
                resource_change["change"]["after"] = updated
                with self.assertRaisesRegex(MODULE.PlanError, "outside the ARM64"):
                    MODULE.validate_plan(value, arm64_container_build_only=True)

        resource_change["change"].update(
            after=after,
            after_unknown={"scaling_config": [{"max_size": True}]},
        )
        with self.assertRaisesRegex(MODULE.PlanError, "outside the ARM64"):
            MODULE.validate_plan(value, arm64_container_build_only=True)

    def test_shared_capacity_scope_accepts_only_shared_pool_maximum_updates(self) -> None:
        value = plan(resource_type="aws_eks_node_group", actions=["update"])
        resource_change = value["resource_changes"][0]
        change = resource_change["change"]
        before = {"scaling_config": [{"min_size": 1, "desired_size": 16, "max_size": 16}]}
        change.update(before=before, after={"scaling_config": [{"min_size": 1, "desired_size": 16, "max_size": 20}]})
        for pool in ("compute", "container_build"):
            resource_change["address"] = f'aws_eks_node_group.runner["{pool}"]'
            MODULE.validate_plan(value, shared_capacity_only=True)

        resource_change["address"] = MODULE.ARM64_NODE_GROUP_ADDRESS
        with self.assertRaisesRegex(MODULE.PlanError, "outside the shared AWS"):
            MODULE.validate_plan(value, shared_capacity_only=True)
        resource_change["address"] = 'aws_eks_node_group.runner["compute"]'
        change["after"]["scaling_config"][0]["desired_size"] = 20
        with self.assertRaisesRegex(MODULE.PlanError, "outside the shared AWS"):
            MODULE.validate_plan(value, shared_capacity_only=True)

    def test_arm64_scope_rejects_unrelated_changes(self) -> None:
        with self.assertRaisesRegex(MODULE.PlanError, "outside the ARM64"):
            MODULE.validate_plan(plan(), arm64_container_build_only=True)


if __name__ == "__main__":
    unittest.main()
