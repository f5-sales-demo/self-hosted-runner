#!/usr/bin/env python3
"""Validate and normalize repository-scoped ARC configurations."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path, PurePosixPath

TOOLCHAIN_CANARY_PROFILE = "compute-toolchain-canary"
TOOLCHAIN_CANARY_POOL_PROFILE = "compute"
TOOLCHAIN_CANARY_REPOSITORY = "https://github.com/f5-sales-demo/terraform-provider-xcsh"
TOOLCHAIN_CANARY_LABEL = "terraform-provider-xcsh-toolchain-canary"

PROFILES = {
    "terraform",
    "socketless",
    "container-build",
    "compute",
    TOOLCHAIN_CANARY_PROFILE,
    "compute-16-vcpu-candidate",
    "compute-32-vcpu-density-candidate",
}
COMPUTE_PROFILES = {
    "compute",
    "compute-16-vcpu-candidate",
    "compute-32-vcpu-density-candidate",
    TOOLCHAIN_CANARY_PROFILE,
}
REQUIRED_PROFILES = {"socketless", "container-build"}
TOP_FIELDS = {"repository", "scale_sets"}
SCALE_SET_FIELDS = {
    "profile",
    "namespace",
    "release",
    "runner_scale_set_name",
    "values",
    "min_runners",
    "max_runners",
}
REPOSITORY_RE = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
DNS_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
DOCS_COHORT = {
    f"https://github.com/f5-sales-demo/{name}"
    for name in (
        "f5-sales-demo.github.io",
        "docs-builder",
        "docs-icons",
        "docs-theme",
        "i18n-core",
        "starlight-llms-txt",
    )
}
DOCS_SHARED_LABELS = {
    "socketless": "docs-socketless",
    "container-build": "docs-container-build",
}
MANAGED_COHORT = {
    f"https://github.com/f5-sales-demo/{name}"
    for name in (
        "administration",
        "api-protection",
        "api-specs",
        "api-specs-enriched",
        "apt-repo",
        "bot-advanced",
        "bot-standard",
        "canada",
        "cdn",
        "cdn-simulator",
        "console",
        "client-side-defense",
        "ddos",
        "demo-resource-template",
        "demo-resources",
        "devcontainer",
        "dns",
        "docs-control",
        "herdr",
        "html-to-markdown",
        "marketplace",
        "marketplace-claude-code",
        "multi-cloud-networking",
        "nginx",
        "observability",
        "origin-server",
        "starlight-mega-menu",
        "statistics",
        "prompt-charity",
        "ansible",
        "order-of-operations",
        "gitops",
        "certificate-management",
        "blindfold-contract",
        "terraform-provider-xcsh",
        "traffic-generator",
        "vscode-xcsh",
        "was",
        "webapp-api-protection",
        "xcsh-action",
        "xcsh-chrome-extension",
    )
}
MANAGED_SHARED_LABELS = {
    "socketless": "managed-socketless",
    "container-build": "managed-container-build",
}
# Repository limits are centrally recorded with live capacity evidence.
CAPACITY_POLICY = json.loads(
    (
        Path(__file__).resolve().parent.parent / "config/arc-calculated-capacity.json"
    ).read_text()
)
EXPECTED_CAPS = {
    repository: tuple(
        limits[profile]
        for profile in ("socketless", "container-build", "compute")
        if profile in limits
    )
    for repository, limits in CAPACITY_POLICY["repository_limits"].items()
}

CANDIDATE_CAPS = {
    "https://github.com/f5-sales-demo/xcsh": {
        "compute-16-vcpu-candidate": 1,
        "compute-32-vcpu-density-candidate": 1,
    },
    "https://github.com/f5-sales-demo/api-specs-enriched": {
        "compute-32-vcpu-density-candidate": 2,
    },
    "https://github.com/f5-sales-demo/terraform-provider-xcsh": {
        TOOLCHAIN_CANARY_PROFILE: 1,
        "compute-32-vcpu-density-candidate": 3,
    },
}


class ConfigError(ValueError):
    """A deterministic repository ARC configuration error."""


def strict_json(path: Path):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ConfigError(f"duplicate key in {path}: {key}")
            result[key] = value
        return result

    try:
        return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=pairs)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read ARC configuration {path}: {exc}") from exc


def validate_name(value, context):
    if not isinstance(value, str) or not DNS_NAME_RE.fullmatch(value):
        raise ConfigError(f"{context} must be a DNS-safe Kubernetes name")
    return value


def load_config(path: Path, repository_root: Path, *, aws: bool = False):
    raw = strict_json(path)
    if not isinstance(raw, dict) or set(raw) != TOP_FIELDS:
        raise ConfigError(f"configuration fields must equal {sorted(TOP_FIELDS)}")
    repository = raw["repository"]
    if not isinstance(repository, str) or not REPOSITORY_RE.fullmatch(repository):
        raise ConfigError("repository must be an exact HTTPS GitHub repository URL")
    if repository not in EXPECTED_CAPS:
        raise ConfigError(f"repository is outside the exact ARC fleet: {repository}")
    scale_sets = raw["scale_sets"]
    if not isinstance(scale_sets, list) or not 2 <= len(scale_sets) <= 5:
        raise ConfigError(
            "scale_sets must contain two required entries and at most three compute entries"
        )

    normalized = []
    unique = {"namespace": set(), "release": set(), "runner_scale_set_name": set()}
    seen_profiles = set()
    root = repository_root.resolve()
    for index, spec in enumerate(scale_sets):
        context = f"scale_sets[{index}]"
        if not isinstance(spec, dict) or not SCALE_SET_FIELDS.issubset(spec):
            raise ConfigError(f"{context} must define {sorted(SCALE_SET_FIELDS)}")
        profile = spec["profile"]
        if profile not in PROFILES or profile in seen_profiles:
            raise ConfigError(
                f"{context}.profile must uniquely select a supported profile"
            )
        seen_profiles.add(profile)
        aws_maximum = (
            CAPACITY_POLICY["aws_repository_limits"].get(repository, {}).get(profile)
        )
        fields = SCALE_SET_FIELDS | (
            {"aws_max_runners"} if aws_maximum is not None else set()
        )
        if set(spec) != fields:
            raise ConfigError(f"{context} fields must equal {sorted(fields)}")
        aws_release = f"{repository.rsplit('/', 1)[-1]}-{profile}"
        if aws_maximum is not None and (
            type(spec["aws_max_runners"]) is not int
            or spec["aws_max_runners"] != aws_maximum
            or spec["min_runners"] != 0
            or (spec["namespace"], spec["release"], spec["runner_scale_set_name"])
            != (f"arc-runners-{aws_release}", aws_release, aws_release)
        ):
            raise ConfigError(
                f"{context} must preserve the AWS runner identity and bounds"
            )
        if profile == TOOLCHAIN_CANARY_PROFILE and (
            repository != TOOLCHAIN_CANARY_REPOSITORY
            or spec["runner_scale_set_name"] != TOOLCHAIN_CANARY_LABEL
        ):
            raise ConfigError(
                "toolchain canary is reserved for the exact provider label"
            )
        compute_allowlist = {
            "https://github.com/f5-sales-demo/xcsh",
            "https://github.com/f5-sales-demo/api-specs-enriched",
            "https://github.com/f5-sales-demo/terraform-provider-xcsh",
        }
        if (
            profile == "terraform"
            and repository != "https://github.com/f5-sales-demo/gitops"
        ):
            raise ConfigError("terraform profile is reserved for GitOps")
        if profile in COMPUTE_PROFILES and repository not in compute_allowlist:
            raise ConfigError("compute profile is outside the exact approved allowlist")
        for field, seen_values in unique.items():
            value = validate_name(spec[field], f"{context}.{field}")
            if value in seen_values:
                raise ConfigError(f"{field} values must be unique")
            seen_values.add(value)
        minimum = spec["min_runners"]
        maximum = spec["max_runners"]
        if not isinstance(minimum, int) or isinstance(minimum, bool) or minimum < 0:
            raise ConfigError(f"{context}.min_runners must be a nonnegative integer")
        if not isinstance(maximum, int) or isinstance(maximum, bool) or maximum <= 0:
            raise ConfigError(f"{context}.max_runners must be a positive integer")
        if minimum > maximum:
            raise ConfigError(f"{context}.min_runners cannot exceed max_runners")
        values = spec["values"]
        if not isinstance(values, str):
            raise ConfigError(f"{context}.values must be a repository-local path")
        relative = PurePosixPath(values)
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or not values.startswith("arc/")
        ):
            raise ConfigError(f"{context}.values must be a repository-local arc path")
        resolved = (root / relative).resolve()
        if root not in resolved.parents or not resolved.is_file():
            raise ConfigError(f"{context}.values does not name an existing values file")
        expected_values = f"arc/{profile}-values.yaml"
        if (
            repository == "https://github.com/f5-sales-demo/gitops"
            and profile == "container-build"
        ):
            expected_values = "arc/gitops-container-build-values.yaml"
        if values != expected_values:
            raise ConfigError(f"{context}.values must equal {expected_values}")
        normalized.append({key: spec[key] for key in spec if key in SCALE_SET_FIELDS})
    if not REQUIRED_PROFILES.issubset(seen_profiles):
        raise ConfigError(
            "scale_sets must define socketless and container-build exactly once"
        )
    config = {"repository": repository, "scale_sets": normalized}
    for spec in normalized:
        label = spec["runner_scale_set_name"]
        minimum = spec["min_runners"]
        maximum = spec["max_runners"]
        contracts = (
            (DOCS_COHORT, DOCS_SHARED_LABELS, "documentation"),
            (MANAGED_COHORT, MANAGED_SHARED_LABELS, "managed"),
        )
        for cohort, shared_labels, name in contracts:
            if spec["profile"] in COMPUTE_PROFILES or spec["profile"] == "terraform":
                continue
            expected = shared_labels.get(spec["profile"])
            if repository in cohort and label != expected:
                raise ConfigError(
                    f"{repository} {spec['profile']} runner scale set name must equal {expected}"
                )
            if repository not in cohort and label in shared_labels.values():
                raise ConfigError(
                    f"{label} is reserved for the repository-scoped {name} cohort"
                )
        if repository in MANAGED_COHORT:
            name = repository.rsplit("/", 1)[1]
            # Preserve deployed Helm and Kubernetes identities across this rename.
            if name == "canada":
                name = "canada-topology"
            namespace_profile = (
                "32vcpu-candidate"
                if spec["profile"] == "compute-32-vcpu-density-candidate"
                else spec["profile"]
            )
            expected_namespace = f"arc-runners-{name}-{namespace_profile}"
            expected_release = (
                f"{name}-32vcpu-candidate"
                if spec["profile"] == "compute-32-vcpu-density-candidate"
                else f"{name}-{spec['profile']}"
            )
            if spec["namespace"] != expected_namespace:
                raise ConfigError(
                    f"{repository} {spec['profile']} namespace must equal {expected_namespace}"
                )
            if spec["release"] != expected_release:
                raise ConfigError(
                    f"{repository} {spec['profile']} release must equal {expected_release}"
                )
            expected_minimum = (
                1
                if repository
                == "https://github.com/f5-sales-demo/terraform-provider-xcsh"
                and spec["profile"] == "compute"
                else 0
            )
            if minimum != expected_minimum:
                raise ConfigError(
                    f"{repository} {spec['profile']} min_runners must equal {expected_minimum}"
                )
        if spec["profile"] in CANDIDATE_CAPS.get(repository, {}):
            expected_maximum = CANDIDATE_CAPS[repository][spec["profile"]]
            if maximum != expected_maximum:
                raise ConfigError(
                    f"{repository} {spec['profile']} max_runners must equal {expected_maximum}"
                )
            continue
        if spec["profile"] == "terraform" and label != "gitops-terraform":
            raise ConfigError("terraform runner label must equal gitops-terraform")
        limits = CAPACITY_POLICY["repository_limits"][repository]
        if spec["profile"] not in limits:
            raise ConfigError(
                f"{repository} is not approved for the {spec['profile']} profile"
            )
        expected_maximum = limits[spec["profile"]]
        if maximum != expected_maximum:
            raise ConfigError(
                f"{repository} {spec['profile']} max_runners must equal {expected_maximum}"
            )
    if aws:
        for spec in normalized:
            overrides = CAPACITY_POLICY["aws_repository_limits"].get(repository, {})
            spec["max_runners"] = overrides.get(spec["profile"], spec["max_runners"])
    return config


def validate_config_set(paths: list[Path], repository_root: Path):
    """Load configs and reject cross-repository identity collisions."""
    configs = [load_config(path, repository_root) for path in paths]
    repositories = set()
    identities = {
        "namespace": {},
        "release": {},
        "runner_scale_set_name": {},
    }
    for config in configs:
        repository = config["repository"]
        if repository in repositories:
            raise ConfigError(f"repository is configured more than once: {repository}")
        repositories.add(repository)
        for spec in config["scale_sets"]:
            for field, observed in identities.items():
                value = spec[field]
                previous = observed.get(value)
                if previous is None:
                    observed[value] = repository
                    continue
                shared_label_collision = field == "runner_scale_set_name" and any(
                    value == labels.get(spec["profile"])
                    and previous in cohort
                    and repository in cohort
                    for cohort, labels in (
                        (DOCS_COHORT, DOCS_SHARED_LABELS),
                        (MANAGED_COHORT, MANAGED_SHARED_LABELS),
                    )
                )
                if shared_label_collision:
                    continue
                raise ConfigError(
                    f"{field} value {value} collides between {previous} and {repository}"
                )
    candidate_16_vcpu_demand = sum(
        spec["max_runners"]
        for config in configs
        for spec in config["scale_sets"]
        if spec["profile"] == "compute-16-vcpu-candidate"
    )
    if candidate_16_vcpu_demand > 1:
        raise ConfigError(
            "dedicated 16-vCPU candidate demand exceeds one qualification runner"
        )
    return configs


def validate_complete_config_set(paths: list[Path], repository_root: Path):
    """Require the checked-in configuration set to cover the exact ARC fleet."""
    configs = validate_config_set(paths, repository_root)
    observed = {config["repository"] for config in configs}
    catalog = json.loads(
        (repository_root / "catalog/governed-repositories.json").read_text(
            encoding="utf-8"
        )
    )
    expected = {
        f"https://github.com/{repository}" for repository in catalog["repositories"]
    }
    if len(expected) != 48 or any(
        not repository.startswith("https://github.com/f5-sales-demo/")
        for repository in expected
    ):
        raise ConfigError(
            "governed repository catalog must contain exactly 48 unique f5-sales-demo repositories"
        )
    if observed != expected:
        raise ConfigError(
            "ARC configuration coverage mismatch: "
            f"missing={sorted(expected - observed)}, extra={sorted(observed - expected)}"
        )
    return configs


def enabled_config(
    config: dict,
    repository_root: Path,
    *,
    enable_compute_32_vcpu_candidate: bool = False,
    enable_toolchain_canary: bool = False,
) -> dict:
    """Return only scale sets backed by enabled runner pools."""
    contract = strict_json(repository_root / "terraform/runner-pools.json")
    pools = contract.get("pools")
    if not isinstance(pools, dict):
        raise ConfigError("runner-pool contract must contain a pools object")
    profiles = {
        pool.get("profile")
        for pool in pools.values()
        if isinstance(pool, dict) and pool.get("profile") in PROFILES
    }
    required_profiles = {
        TOOLCHAIN_CANARY_POOL_PROFILE
        if profile == TOOLCHAIN_CANARY_PROFILE
        else profile
        for profile in PROFILES - {"terraform"}
    }
    missing = required_profiles - profiles
    if missing:
        raise ConfigError(
            f"runner-pool contract is missing ARC profiles: {sorted(missing)}"
        )
    enabled = {
        pool["profile"]
        for pool in pools.values()
        if isinstance(pool, dict)
        and pool.get("profile") in PROFILES
        and pool.get("enabled") is True
    }
    if (
        enable_toolchain_canary
        and config["repository"] == TOOLCHAIN_CANARY_REPOSITORY
        and TOOLCHAIN_CANARY_POOL_PROFILE in enabled
    ):
        enabled.add(TOOLCHAIN_CANARY_PROFILE)
    if "socketless" in enabled:
        enabled.add("terraform")
    if enable_compute_32_vcpu_candidate and config["repository"] in {
        "https://github.com/f5-sales-demo/terraform-provider-xcsh",
        "https://github.com/f5-sales-demo/xcsh",
    }:
        enabled.add("compute-32-vcpu-density-candidate")
    return {
        **config,
        "scale_sets": [
            spec for spec in config["scale_sets"] if spec["profile"] in enabled
        ],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("configuration", type=Path, nargs="+")
    parser.add_argument(
        "--validate-set",
        action="store_true",
        help="validate cross-configuration identities and emit a normalized array",
    )
    parser.add_argument(
        "--enabled-only",
        action="store_true",
        help="emit only scale sets backed by enabled runner pools",
    )
    parser.add_argument(
        "--enable-compute-32-vcpu-candidate",
        action="store_true",
        help="include the AWS-only xcsh 32-vCPU candidate with --enabled-only",
    )
    parser.add_argument(
        "--enable-toolchain-canary",
        action="store_true",
        help="include the provider-only canary when the existing compute pool is enabled",
    )
    parser.add_argument(
        "--aws",
        action="store_true",
        help="select AWS runner caps for a single repository",
    )
    args = parser.parse_args(argv)
    if args.aws and args.validate_set:
        parser.error("--aws applies to a single repository")
    root = Path(__file__).resolve().parent.parent
    try:
        if args.validate_set:
            result = validate_complete_config_set(args.configuration, root)
        elif len(args.configuration) == 1:
            result = load_config(args.configuration[0], root, aws=args.aws)
        else:
            parser.error("multiple configurations require --validate-set")
        if args.enabled_only:
            if args.validate_set:
                result = [
                    enabled_config(
                        config,
                        root,
                        enable_compute_32_vcpu_candidate=args.enable_compute_32_vcpu_candidate,
                        enable_toolchain_canary=args.enable_toolchain_canary,
                    )
                    for config in result
                ]
            else:
                result = enabled_config(
                    result,
                    root,
                    enable_compute_32_vcpu_candidate=args.enable_compute_32_vcpu_candidate,
                    enable_toolchain_canary=args.enable_toolchain_canary,
                )
    except ConfigError as exc:
        print(f"ARC configuration error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
