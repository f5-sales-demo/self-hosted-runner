#!/usr/bin/env python3
"""Fail-closed inspection of an AWS runner-platform Terraform plan JSON."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ALLOWED_TYPES = {
    "aws_autoscaling_group_tag",
    "aws_cloudwatch_log_group",
    "aws_ecr_repository",
    "aws_eip",
    "aws_eks_access_entry",
    "aws_eks_access_policy_association",
    "aws_eks_addon",
    "aws_eks_cluster",
    "aws_eks_node_group",
    "aws_eks_pod_identity_association",
    "aws_flow_log",
    "aws_iam_role",
    "aws_iam_role_policy",
    "aws_iam_role_policy_attachment",
    "aws_internet_gateway",
    "aws_kms_alias",
    "aws_kms_key",
    "aws_launch_template",
    "aws_nat_gateway",
    "aws_route_table",
    "aws_route_table_association",
    "aws_s3_bucket",
    "aws_s3_bucket_policy",
    "aws_s3_bucket_public_access_block",
    "aws_s3_bucket_server_side_encryption_configuration",
    "aws_s3_bucket_versioning",
    "aws_subnet",
    "aws_vpc",
    "aws_cloudtrail",
}
PINNED_ADDONS = {
    "vpc-cni": "v1.20.4-eksbuild.2",
    "coredns": "v1.12.4-eksbuild.1",
    "kube-proxy": "v1.35.0-eksbuild.2",
    "eks-pod-identity-agent": "v1.3.8-eksbuild.2",
}
CANDIDATE_ADDRESS_PREFIXES = (
    'aws_launch_template.node["compute_32_vcpu_density_candidate"]',
    'aws_eks_node_group.runner["compute_32_vcpu_density_candidate"]',
    'aws_autoscaling_group_tag.runner_discovery["compute_32_vcpu_density_candidate:',
    "aws_autoscaling_group_tag.candidate_template_ephemeral_storage",
)

SHARED_CAPACITY_ADDRESSES = {
    'aws_eks_node_group.runner["compute"]',
    'aws_eks_node_group.runner["container_build"]',
}
ARM64_NODE_GROUP_ADDRESS = 'aws_eks_node_group.runner["container_build_arm64"]'
ARM64_ADDRESS_PREFIXES = (
    ARM64_NODE_GROUP_ADDRESS,
    'aws_launch_template.node["container_build_arm64"]',
    'aws_autoscaling_group_tag.runner_discovery["container_build_arm64:',
)


class PlanError(ValueError):
    pass


def strict_json(path: Path) -> dict:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise PlanError(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    try:
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=pairs)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PlanError(f"invalid Terraform plan JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise PlanError("Terraform plan must be one JSON object")
    return value


def walk(value):
    if isinstance(value, dict):
        yield value
        for nested in value.values():
            yield from walk(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from walk(nested)


def planned_resources(module):
    yield from module.get("resources", [])
    for child in module.get("child_modules", []):
        yield from planned_resources(child)


def node_group_maximum_only(change: dict) -> bool:
    before, after = change.get("before"), change.get("after")
    if not isinstance(before, dict) or not isinstance(after, dict):
        return False
    if any(
        value is True
        for item in walk(change.get("after_unknown", {}))
        for value in item.values()
    ):
        return False
    previous, following = before.get("scaling_config"), after.get("scaling_config")
    if not all(
        isinstance(config, list) and len(config) == 1 and isinstance(config[0], dict)
        for config in (previous, following)
    ):
        return False

    old_maximum, new_maximum = previous[0].get("max_size"), following[0].get("max_size")
    if (
        type(old_maximum) is not int
        or type(new_maximum) is not int
        or min(old_maximum, new_maximum) < 1
        or old_maximum == new_maximum
    ):
        return False

    expected = {**before, "scaling_config": [{**previous[0], "max_size": new_maximum}]}
    return expected == after


def validate_plan(
    plan: dict,
    *,
    allow_destroy: bool = False,
    candidate_only: bool = False,
    arm64_container_build_only: bool = False,
    shared_capacity_only: bool = False,
) -> None:
    provider_config = plan.get("configuration", {}).get("provider_config", {})
    provider_names = {
        item.get("full_name", "")
        for item in provider_config.values()
        if isinstance(item, dict)
    }
    if any(name.endswith("/azurerm") for name in provider_names):
        raise PlanError("AWS plan contains an Azure provider")
    if not any(name.endswith("/aws") for name in provider_names):
        raise PlanError("plan does not contain the AWS provider")

    for change in plan.get("resource_changes", []):
        if change.get("mode") == "data":
            continue
        resource_type = change.get("type", "")
        address = change.get("address", "<unknown>")
        actions = change.get("change", {}).get("actions", [])
        if resource_type not in ALLOWED_TYPES:
            raise PlanError(f"resource outside approved AWS graph: {address}")
        if "delete" in actions and not allow_destroy:
            raise PlanError(f"delete or replacement is not allowed: {address}")
        if (
            candidate_only
            and actions != ["no-op"]
            and not address.startswith(CANDIDATE_ADDRESS_PREFIXES)
        ):
            raise PlanError(
                f"change is outside the AWS candidate node-group path: {address}"
            )

        if shared_capacity_only and actions != ["no-op"] and not (
            address in SHARED_CAPACITY_ADDRESSES
            and resource_type == "aws_eks_node_group"
            and actions == ["update"]
            and node_group_maximum_only(change["change"])
        ):
            raise PlanError(f"change is outside the shared AWS pool maximum update: {address}")

        if arm64_container_build_only and actions != ["no-op"]:
            creation = actions == ["create"] and address.startswith(ARM64_ADDRESS_PREFIXES)
            capacity_update = (
                actions == ["update"]
                and address == ARM64_NODE_GROUP_ADDRESS
                and resource_type == "aws_eks_node_group"
                and node_group_maximum_only(change["change"])
            )
            if not (creation or capacity_update):
                raise PlanError(
                    f"change is outside the ARM64 pool creation or maximum update: {address}"
                )

    root_module = plan.get("planned_values", {}).get("root_module", {})
    for resource in planned_resources(root_module):
        expected_ami = (
            "AL2023_ARM_64_STANDARD"
            if resource.get("address") == ARM64_NODE_GROUP_ADDRESS
            else "AL2023_x86_64_STANDARD"
        )
        for item in walk(resource.get("values", {})):
            if (
                item.get("map_public_ip_on_launch") is True
                or item.get("associate_public_ip_address") is True
            ):
                raise PlanError("public node/subnet addressing is forbidden")
            if "0.0.0.0/0" in item.get("public_access_cidrs", []):
                raise PlanError("the EKS public API cannot be open to the Internet")
            if item.get("capacity_type") == "SPOT":
                raise PlanError("Spot node capacity is forbidden")
            if "ami_type" in item and item["ami_type"] != expected_ami:
                raise PlanError("node groups must use pinned AL2023 images")
            if (
                "release_version" in item
                and item["release_version"] != "1.35.7-20260911"
            ):
                raise PlanError("node groups must use AL2023 release 1.35.7-20260911")
            addon_name = item.get("addon_name")
            if (
                addon_name in PINNED_ADDONS
                and item.get("addon_version") != PINNED_ADDONS[addon_name]
            ):
                raise PlanError(f"managed add-on is not pinned: {addon_name}")
            for key in ("image", "image_uri"):
                image = item.get(key)
                if isinstance(image, str) and "@sha256:" not in image:
                    raise PlanError(f"unpinned image reference in {key}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("plan_json", type=Path)
    parser.add_argument("--allow-destroy", action="store_true")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--candidate-only", action="store_true")
    scope.add_argument("--arm64-container-build-only", action="store_true")
    scope.add_argument("--shared-capacity-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        validate_plan(
            strict_json(args.plan_json),
            allow_destroy=args.allow_destroy,
            candidate_only=args.candidate_only,
            arm64_container_build_only=args.arm64_container_build_only,
            shared_capacity_only=args.shared_capacity_only,
        )
    except PlanError as exc:
        print(f"AWS plan rejected: {exc}", file=sys.stderr)
        return 1
    print("AWS plan passed the exact-scope safety checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
