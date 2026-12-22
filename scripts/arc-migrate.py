#!/usr/bin/env python3
"""Read-only ARC survey and migration phase contracts for issue #289."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import runpy
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GROUP = "actions.github.com"
TOOLCHAIN = json.loads((ROOT / "arc/migration-toolchain.json").read_bytes())
OLD = TOOLCHAIN["arc"]["from_version"]
NEW = TOOLCHAIN["arc"]["to_version"]
CONTROLLER_CHART = "gha-runner-scale-set-controller"
RUNNER_CHART = "gha-runner-scale-set"
CONTROLLER_WORKLOAD_LABEL = "gha-rs-controller"
RUNNER_WORKLOAD_LABEL = "gha-rs"
NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
SCOPE = re.compile(
    r"https://github\.com/(?:enterprises/)?[A-Za-z0-9_-]+(?:/[A-Za-z0-9_.-]+)?"
)
IMAGE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]*@sha256:[a-f0-9]{64}")
TAGGED_IMAGE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._/-]*:[a-zA-Z0-9._-]+")
SHA256 = re.compile(r"[0-9a-f]{64}")
FINGERPRINT = re.compile(r"(?:[0-9A-F]{40}|[0-9A-F]{64})")
CONSUMER = re.compile(r"github-repository:[1-9][0-9]{0,19}")
TARGET_FIELDS = {
    "account",
    "region",
    "cluster",
    "arn",
    "uid",
    "context",
    "kubernetes",
    "source_sha",
}
INTERRUPTIONS = (
    "runners-removed",
    "controller-removed",
    "crds-removed",
    "crds-replaced",
)
RECOVERY_ASSETS = (
    "old-controller-chart",
    "old-runner-chart",
    "new-controller-chart",
    "new-runner-chart",
    "helm-binary",
    "original-values",
    "old-crd-schemas",
    "new-crd-schemas",
    "image-identities",
    "consumer-inventory",
)
RUNNER_FIELDS = {
    "githubConfigUrl",
    "githubConfigSecret",
    "runnerGroup",
    "runnerScaleSetName",
    "runnerScaleSetLabels",
    "minRunners",
    "maxRunners",
    "template",
    "listenerTemplate",
}
POD_FIELDS = {
    "containers",
    "initContainers",
    "volumes",
    "imagePullSecrets",
    "nodeSelector",
    "tolerations",
    "affinity",
    "priorityClassName",
    "securityContext",
    "serviceAccount",
    "serviceAccountName",
    "automountServiceAccountToken",
    "restartPolicy",
    "terminationGracePeriodSeconds",
    "dnsPolicy",
    "schedulerName",
    "enableServiceLinks",
    "hostNetwork",
    "hostPID",
    "hostIPC",
}
ENV_PATHS = {
    "HOME",
    "RUNNER_RUNTIME_DIR",
    "RUNNER_TOOL_CACHE",
    "RUNNER_TEMP",
    "DOCKER_CERT_PATH",
    "SUPER_LINTER_SEED_RESULT",
}
ENV_IMAGES = {
    "RUNNER_IMAGE_DIGEST",
    "SUPER_LINTER_SEED_IMAGE",
    "CONTROLLER_MANAGER_CONTAINER_IMAGE",
}
ENV_LITERAL = {
    "RUNNER_PROFILE": NAME,
    "DOCKER_HOST": re.compile(r"unix:///[a-zA-Z0-9_./-]+"),
    "DOCKER_TLS_CERTDIR": re.compile(r"(?:/[a-zA-Z0-9_./-]+)?"),
    "DOCKER_TLS_VERIFY": re.compile(r"[01]"),
    "RUNNER_WAIT_FOR_DOCKER_IN_SECONDS": re.compile(r"[0-9]+"),
    "SUPER_LINTER_EXPECTED_ACTION_COMMIT": re.compile(r"[a-f0-9]{40}"),
    "SUPER_LINTER_EXPECTED_INDEX_DIGEST": re.compile(r"sha256:[a-f0-9]{64}"),
    "SUPER_LINTER_EXPECTED_MANIFEST_DIGEST": re.compile(r"sha256:[a-f0-9]{64}"),
}
CONTAINER_FIELDS = {
    "name",
    "image",
    "imagePullPolicy",
    "command",
    "args",
    "env",
    "resources",
    "securityContext",
    "volumeMounts",
    "startupProbe",
    "livenessProbe",
    "readinessProbe",
    "ports",
    "restartPolicy",
    "terminationMessagePath",
    "terminationMessagePolicy",
}


class Blocked(ValueError):
    """The available evidence does not authorize progress."""


def require(condition, reason):
    if not condition:
        raise Blocked(reason)


def canonical(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def strict_json(raw):
    def unique(pairs):
        obj = {}
        for key, value in pairs:
            require(key not in obj, "duplicate JSON field")
            obj[key] = value
        return obj

    def invalid_constant(_):
        raise Blocked("invalid JSON number")

    return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid_constant)


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def validate_target(target):
    require(
        isinstance(target, dict) and target.keys() == TARGET_FIELDS,
        "target fields are incomplete",
    )
    require(
        matches(re.compile(r"[0-9]{12}"), target["account"]), "invalid target account"
    )
    require(
        matches(re.compile(r"[a-z]{2}(?:-[a-z0-9]+)+-[0-9]+"), target["region"]),
        "invalid target region",
    )
    require(
        matches(NAME, target["cluster"]) and matches(NAME, target["context"]),
        "invalid cluster or context",
    )
    arn = f"arn:aws:eks:{target['region']}:{target['account']}:cluster/{target['cluster']}"
    require(
        target["arn"] == arn, "target ARN does not match its account, region and name"
    )
    require(
        isinstance(target["uid"], str)
        and str(uuid.UUID(target["uid"])) == target["uid"],
        "target cluster UID must be canonical",
    )
    require(
        target["kubernetes"] == "1.35",
        "target Kubernetes minor is outside this migration",
    )
    require(
        matches(re.compile(r"[0-9a-f]{40}"), target["source_sha"]),
        "missing exact source SHA",
    )


def run(command, *, as_json=True, input_data=None, helm_home=None):
    env = dict(os.environ)
    env["AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"] = "true"
    env["AWS_PAGER"] = ""
    if helm_home is not None:
        env = {key: value for key, value in env.items() if not key.startswith("HELM_")}
        env.update(
            HELM_DRIVER="secret",
            HELM_NO_PLUGINS="1",
            HELM_CACHE_HOME=str(helm_home / "cache"),
            HELM_CONFIG_HOME=str(helm_home / "config"),
            HELM_DATA_HOME=str(helm_home / "data"),
        )
    try:
        result = subprocess.run(
            command,
            cwd=ROOT,
            env=env,
            **(
                {"stdin": subprocess.DEVNULL}
                if input_data is None
                else {"input": input_data}
            ),
            capture_output=True,
            check=True,
            timeout=40,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise Blocked("read-only command failed") from None
    return (
        strict_json(result.stdout) if as_json else result.stdout.decode("utf-8").strip()
    )


def bind_target(target, kubeconfig, command, *, cache_dir=None):
    validate_target(target)
    require(
        command(
            ["git", "--no-optional-locks", "rev-parse", "--verify", "HEAD"],
            as_json=False,
        ).strip()
        == target["source_sha"],
        "checkout SHA differs from target",
    )
    require(
        not command(
            [
                "git",
                "--no-optional-locks",
                "status",
                "--porcelain=v1",
                "--untracked-files=all",
            ],
            as_json=False,
        ).strip(),
        "checkout has unsealed changes",
    )
    aws = [
        "aws",
        "--profile",
        "sso",
        "--region",
        target["region"],
        "--output",
        "json",
        "--no-cli-pager",
    ]
    require(
        command([*aws, "sts", "get-caller-identity"]).get("Account")
        == target["account"],
        "AWS account differs from target",
    )
    cluster = command(
        [*aws, "eks", "describe-cluster", "--name", target["cluster"]]
    ).get("cluster", {})
    require(
        all(
            cluster.get(key) == value
            for key, value in {
                "arn": target["arn"],
                "name": target["cluster"],
                "status": "ACTIVE",
                "version": target["kubernetes"],
            }.items()
        ),
        "EKS cluster differs from target or is not active",
    )
    endpoint = cluster.get("endpoint")
    ca = cluster.get("certificateAuthority", {}).get("data")
    require(
        matches(re.compile(r"https://[a-zA-Z0-9.-]+"), endpoint)
        and matches(re.compile(r"[A-Za-z0-9+/]+={0,2}"), ca),
        "EKS TLS identity is incomplete",
    )
    kube = [
        "kubectl",
        "--kubeconfig",
        str(kubeconfig),
        "--context",
        target["context"],
        "--request-timeout=30s",
    ]
    if cache_dir is not None:
        kube.extend(["--cache-dir", str(cache_dir)])
    config = [*kube, "config", "view", "--raw"]
    context = target["context"]
    cluster_name = command(
        [
            *config,
            "-o",
            f'jsonpath={{.contexts[?(@.name=="{context}")].context.cluster}}',
        ],
        as_json=False,
    )
    require(
        matches(NAME, cluster_name)
        or matches(re.compile(r"arn:aws:eks:[a-z0-9:/_-]+"), cluster_name),
        "kube context does not identify one cluster",
    )
    local = command(
        [*config, "-o", f'jsonpath={{.clusters[?(@.name=="{cluster_name}")].cluster}}']
    )
    require(
        local == {"server": endpoint, "certificate-authority-data": ca},
        "kube context server or TLS configuration differs from EKS",
    )

    def kubectl(*args):
        return command([*kube, *args, "-o", "json"])

    namespace = kubectl("get", "namespace", "kube-system")
    require(
        namespace.get("metadata", {}).get("uid") == target["uid"],
        "cluster UID differs from target",
    )
    return kubectl


def strict_list(document):
    require(
        isinstance(document, dict)
        and isinstance(document.get("items"), list)
        and not document.get("metadata", {}).get("continue"),
        "incomplete Kubernetes list",
    )
    return document["items"]


def maintained_configs():
    validator = runpy.run_path(str(ROOT / "scripts/arc-config.py"))
    inventory = {}
    for path in sorted((ROOT / "arc/repositories").glob("*.yaml")):
        config = validator["load_config"](path, ROOT, aws=True)
        for spec in config["scale_sets"]:
            key = spec["namespace"] + "/" + spec["release"]
            require(key not in inventory, "duplicate maintained release")
            inventory[key] = (config["repository"], spec)
    require(inventory, "maintained inventory is empty")
    return inventory


def pilot_releases():
    validator = runpy.run_path(str(ROOT / "scripts/arc-config.py"))
    config = validator["load_config"](ROOT / "arc/repositories/docs-control.yaml", ROOT)
    specs = {spec["profile"]: spec for spec in config["scale_sets"]}
    return [
        specs[profile]["namespace"] + "/" + specs[profile]["release"]
        for profile in ("socketless", "container-build")
    ]


def archive_member(archive, name):
    members = [member for member in archive.getmembers() if member.name == name]
    require(
        len(members) == 1 and members[0].isfile(),
        "archive member is missing, linked or duplicated",
    )
    require(
        members[0].size <= 128 * 1024 * 1024, "archive member exceeds supported size"
    )
    return archive.extractfile(members[0]).read()


def verify_signature(content, signature, keyring, fingerprint, command):
    """Verify the exact input bytes against a source-pinned OpenPGP signer."""
    require(matches(FINGERPRINT, fingerprint), "no reviewed evidence signer is pinned")
    for path in (signature, keyring):
        require(
            path.is_absolute() and path == path.resolve(strict=True) and path.is_file(),
            "explicit regular signature and keyring files are required",
        )
    status = command(
        ["gpgv", "--status-fd", "1", "--keyring", str(keyring), str(signature), "-"],
        as_json=False,
        input_data=content,
    )
    records = [
        line.split() for line in status.splitlines() if line.startswith("[GNUPG:] ")
    ]
    require(all(len(record) >= 2 for record in records), "invalid signature status")
    signatures = [record[2:] for record in records if record[1] == "VALIDSIG"]
    invalid = {
        "BADSIG",
        "ERRSIG",
        "EXPKEYSIG",
        "EXPSIG",
        "REVKEYSIG",
        "KEYEXPIRED",
        "SIGEXPIRED",
        "NO_PUBKEY",
        "FAILURE",
        "ERROR",
    }
    require(
        not any(record[1] in invalid for record in records)
        and len(signatures) == 1
        and len(signatures[0]) in {9, 10}
        and signatures[0][7] in {"8", "9", "10"}
        and signatures[0][8] == "00"
        and fingerprint in signatures[0][:1] + signatures[0][9:],
        "signature is missing or fails the pinned signer check",
    )


def verify_helm(helm, package, signature, keyring, pin, command):
    """Verify the publisher signature over the same bytes as the pinned checksum."""
    for path in (helm, package):
        require(
            path.is_absolute() and path == path.resolve(strict=True) and path.is_file(),
            "explicit regular toolchain files are required",
        )
    content = package.read_bytes()
    require(
        hashlib.sha256(content).hexdigest() == pin["archive_sha256"],
        "Helm archive checksum differs from the official pin",
    )
    verify_signature(content, signature, keyring, pin["signer_fingerprint"], command)
    with tarfile.open(fileobj=io.BytesIO(content), mode="r:gz") as archive:
        binary = archive_member(archive, pin.get("platform", "linux-amd64") + "/helm")
    require(
        helm.read_bytes() == binary, "Helm binary differs from the verified archive"
    )
    return hashlib.sha256(binary).hexdigest()


def stage_helm(helm, verified_sha256, directory):
    binary = helm.read_bytes()
    require(
        hashlib.sha256(binary).hexdigest() == verified_sha256,
        "Helm executable changed after verification",
    )
    executable = directory / "helm"
    with executable.open("xb") as stream:
        stream.write(binary)
        os.fchmod(stream.fileno(), 0o500)
    return executable


def helm_release_metadata(helm, kubeconfig, context):
    """Survey the latest decodable releases using Helm's secret storage driver."""
    rows = run(
        [
            str(helm),
            "list",
            "--kubeconfig",
            str(kubeconfig),
            "--kube-context",
            context,
            "--all-namespaces",
            "--max",
            "0",
            "--output",
            "json",
        ],
        helm_home=helm.parent / "helm-home",
    )
    require(isinstance(rows, list), "Helm release metadata is incomplete")
    releases = {}
    for row in rows:
        require(
            isinstance(row, dict)
            and matches(NAME, row.get("namespace"))
            and matches(re.compile(r"[a-z0-9][a-z0-9.-]{0,52}"), row.get("name"))
            and matches(re.compile(r"[1-9][0-9]{0,18}"), row.get("revision"))
            and isinstance(row.get("chart"), str)
            and row["chart"]
            and isinstance(row.get("status"), str),
            "Helm release metadata is malformed",
        )
        key = row["namespace"] + "/" + row["name"]
        require(key not in releases, "duplicate Helm release identity")
        releases[key] = (row["chart"], row["status"], row["revision"])
    return releases


def match_helm_inventory(releases, inventory):
    expected = dict.fromkeys(inventory["controller"], CONTROLLER_CHART + "-" + OLD)
    expected.update(dict.fromkeys(inventory["runners"], RUNNER_CHART + "-" + OLD))
    observed = {
        key: row
        for key, row in releases.items()
        if key in expected or row[0].startswith(RUNNER_CHART + "-")
    }
    require(
        {key: row[:2] for key, row in observed.items()}
        == {key: (chart, "deployed") for key, chart in expected.items()},
        "ARC Helm releases and observed workloads disagree or are incomplete",
    )
    return observed


def crd_identity(document):
    name, spec = document["metadata"]["name"], document["spec"]
    require(
        spec.get("group") == GROUP
        and spec.get("scope") == "Namespaced"
        and name == spec.get("names", {}).get("plural", "") + "." + GROUP
        and matches(NAME, name.split(".")[0]),
        "unexpected ARC CRD",
    )
    return name, digest(spec)


def chart_crds(chart, oci, manifest_pin, version, *, load_yaml):
    """Extract ARC schema digests from a reviewed OCI manifest and exact chart bytes."""
    require(
        "sha256:" + hashlib.sha256(oci).hexdigest() == manifest_pin,
        "OCI manifest digest mismatch",
    )
    manifest = strict_json(oci)
    layers = [
        layer
        for layer in manifest["layers"]
        if layer.get("mediaType")
        == "application/vnd.cncf.helm.chart.content.v1.tar+gzip"
    ]
    require(
        manifest.get("schemaVersion") == 2
        and len(layers) == 1
        and layers[0].get("size") == len(chart)
        and layers[0].get("digest") == "sha256:" + hashlib.sha256(chart).hexdigest(),
        "controller chart differs from reviewed OCI content",
    )
    prefix = CONTROLLER_CHART + "/crds/"
    result = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(chart), mode="r:gz") as archive:
            metadata = load_yaml(
                archive_member(archive, CONTROLLER_CHART + "/Chart.yaml")
            )
            require(
                metadata.get("name") == CONTROLLER_CHART
                and metadata.get("version") == version,
                "unexpected controller chart identity",
            )
            for member in archive.getmembers():
                if not member.name.startswith(prefix):
                    continue
                filename = member.name.removeprefix(prefix)
                require(
                    matches(re.compile(r"[a-z0-9._-]+\.ya?ml"), filename),
                    "unsupported file in controller CRD directory",
                )
                document = load_yaml(archive_member(archive, member.name))
                require(
                    document.get("apiVersion") == "apiextensions.k8s.io/v1"
                    and document.get("kind") == "CustomResourceDefinition",
                    "unexpected CRD document",
                )
                name, schema = crd_identity(document)
                require(name not in result, "duplicate ARC CRD in chart")
                result[name] = schema
    except (tarfile.TarError, OSError):
        raise Blocked("chart archive cannot be read") from None
    require(result, "controller chart has no supported ARC CRDs")
    return result


def changed_crds(old, new):
    changes = {key for key in old.keys() | new.keys() if old.get(key) != new.get(key)}
    require(
        len(changes) == TOOLCHAIN["arc"]["expected_changed_crds"],
        "artifact-derived CRD changes differ from the reviewed count",
    )
    return changes


def release_key(meta, chart):
    labels = meta.get("labels", {})
    annotations = meta.get("annotations", {})
    release = annotations.get("meta.helm.sh/release-name")
    namespace = meta.get("namespace")
    require(
        matches(NAME, namespace)
        and matches(NAME, release)
        and annotations.get("meta.helm.sh/release-namespace") == namespace
        and labels.get("helm.sh/chart") == chart + "-" + OLD
        and not meta.get("deletionTimestamp"),
        "unexpected or incomplete ARC installation",
    )
    require(
        not annotations.get("actions.github.com/cleanup-github-secret-name"),
        "chart-managed GitHub credentials are outside supported recovery",
    )
    return namespace + "/" + release


def pod_projection(template, *, tagged=False):
    require(
        isinstance(template, dict) and set(template) <= {"metadata", "spec"},
        "unsupported pod template",
    )
    spec = template["spec"]
    require(
        isinstance(spec, dict) and spec.keys() <= POD_FIELDS,
        "unsupported pod spec fields",
    )
    if "serviceAccount" in spec:
        require(
            matches(NAME, spec.get("serviceAccountName"))
            and spec["serviceAccount"] == spec["serviceAccountName"],
            "Kubernetes service account alias differs from the canonical name",
        )
    images = {}
    for field in ("containers", "initContainers"):
        for container in spec.get(field, []):
            require(
                container.keys() <= CONTAINER_FIELDS, "unsupported container fields"
            )
            name = container.get("name")
            require(
                matches(NAME, name) and field + "/" + name not in images,
                "invalid or duplicate container name",
            )
            image = container.get("image")
            require(
                image is None
                or matches(IMAGE, image)
                or (tagged and matches(TAGGED_IMAGE, image)),
                "container image is missing its qualified digest",
            )
            images[field + "/" + name] = image
            for env in container.get("env", []):
                name = env.get("name")
                value = env.get("value")
                if set(env) == {"name", "valueFrom"}:
                    require(isinstance(name, str), "invalid environment reference")
                    continue
                if name in ENV_PATHS:
                    valid = matches(re.compile(r"/[a-zA-Z0-9_./-]+"), value)
                elif name in ENV_IMAGES:
                    valid = matches(IMAGE, value) or (
                        tagged and matches(TAGGED_IMAGE, value)
                    )
                else:
                    valid = matches(ENV_LITERAL.get(name, re.compile(r"(?!)")), value)
                require(
                    set(env) == {"name", "value"} and valid,
                    "unsupported inline environment value",
                )
    refs = spec.get("imagePullSecrets", [])
    require(
        all(
            isinstance(ref, dict)
            and set(ref) == {"name"}
            and matches(NAME, ref["name"])
            for ref in refs
        ),
        "invalid image pull secret name",
    )
    # Keep arbitrary pod fields, including args, annotations and references, out of the survey.
    return {
        "images": images,
        "pull_refs": sorted(ref["name"] for ref in refs),
        "template_sha256": digest(template),
    }


def inspect_runner(item, maintained):
    meta = item["metadata"]
    key = release_key(meta, RUNNER_WORKLOAD_LABEL)
    spec = item["spec"]
    require(
        isinstance(spec, dict) and spec.keys() <= RUNNER_FIELDS,
        "unsupported ARC runner fields",
    )
    url = spec.get("githubConfigUrl")
    secret = spec.get("githubConfigSecret")
    scale_set = spec.get("runnerScaleSetName")
    minimum, maximum = spec.get("minRunners"), spec.get("maxRunners")
    group = spec.get("runnerGroup")
    labels = spec.get("runnerScaleSetLabels", [])
    require(
        matches(SCOPE, url) and matches(NAME, secret) and matches(NAME, scale_set),
        "runner scope, identity or named secret reference is missing or unsupported",
    )
    require(
        type(minimum) is int and type(maximum) is int and 0 <= minimum <= maximum,
        "runner bounds must be explicitly recoverable",
    )
    label = re.compile(r"[a-zA-Z0-9_.-]{1,255}")
    require(
        isinstance(labels, list)
        and all(matches(label, entry) for entry in labels)
        and (group is None or matches(label, group)),
        "invalid runner group or labels",
    )
    if key in maintained:
        expected_url, expected = maintained[key]
        require(
            (url, scale_set, minimum, maximum)
            == (
                expected_url,
                expected["runner_scale_set_name"],
                expected["min_runners"],
                expected["max_runners"],
            ),
            "maintained and observed runner identity or limits differ",
        )
    pod = pod_projection(spec["template"])
    require(
        pod["images"].get("containers/runner") is not None
        and all(pod["images"].values()),
        "runner template lacks digest-bound images",
    )
    listener = (
        pod_projection(spec["listenerTemplate"]) if "listenerTemplate" in spec else None
    )
    return key, {
        "url": url,
        "secret_ref": secret,
        "scale_set": scale_set,
        "min": minimum,
        "max": maximum,
        "group": group,
        "labels": sorted(labels),
        "maintained": key in maintained,
        **pod,
        "listener": listener,
    }


def inspect_arc(kube):
    schemas = {}
    for item in strict_list(
        kube("get", "customresourcedefinitions.apiextensions.k8s.io")
    ):
        name, spec = item["metadata"]["name"], item["spec"]
        if spec.get("group") != GROUP and not name.endswith("." + GROUP):
            continue
        require(
            spec.get("group") == GROUP
            and spec.get("scope") == "Namespaced"
            and name == spec.get("names", {}).get("plural", "") + "." + GROUP
            and matches(NAME, name.split(".")[0])
            and name not in schemas
            and not item["metadata"].get("deletionTimestamp"),
            "unexpected ARC CRD",
        )
        schemas[name] = digest(spec)
    require(
        "autoscalingrunnersets." + GROUP in schemas, "ARC CRD discovery is incomplete"
    )
    deployments = strict_list(
        kube(
            "get",
            "deployments.apps",
            "--all-namespaces",
            "--selector",
            f"app.kubernetes.io/part-of={CONTROLLER_WORKLOAD_LABEL}",
        )
    )
    require(len(deployments) == 1, "expected exactly one observed ARC controller")
    controller = deployments[0]
    key = release_key(controller["metadata"], CONTROLLER_WORKLOAD_LABEL)
    controller_pod = pod_projection(controller["spec"]["template"], tagged=True)
    require(
        controller_pod["images"].get("containers/manager"),
        "controller image is missing",
    )
    maintained = maintained_configs()
    runners, object_counts = {}, {}
    for name in sorted(schemas):
        objects = strict_list(kube("get", name, "--all-namespaces"))
        object_counts[name] = len(objects)
        if name != "autoscalingrunnersets." + GROUP:
            continue
        for item in objects:
            release, runner = inspect_runner(item, maintained)
            require(
                release not in runners,
                "multiple observed runner sets claim one release",
            )
            runners[release] = runner
    require(runners, "no runner sets were observed")
    return {
        "controller": {key: controller_pod},
        "runners": runners,
        "crds": schemas,
        "arc_object_counts": object_counts,
        "maintained_not_observed": sorted(maintained.keys() - runners.keys()),
    }


def validate_manifest(manifest, seal, binding, artifacts):
    """Validate the sealed model against independently observed inputs."""
    require(
        matches(SHA256, seal) and digest(manifest) == seal, "manifest seal mismatch"
    )
    require(manifest["binding"] == binding, "target, source or tool binding changed")
    require(
        set(artifacts) == set(RECOVERY_ASSETS)
        and all(matches(SHA256, value) for value in artifacts.values())
        and manifest["artifacts"] == artifacts,
        "recovery artifact evidence is incomplete or tampered",
    )
    pilots = set(pilot_releases())
    runners = manifest["runners"]
    require(
        pilots <= runners.keys() and manifest["controller"] not in runners,
        "exact two pilot installations and a distinct controller are required",
    )
    batches = manifest["batches"]
    entries = [release for batch in batches for release in batch]
    require(
        all(batches)
        and len(set(entries)) == len(entries)
        and set(entries) == runners.keys() - pilots,
        "batches must cover every non-pilot release once",
    )
    for row in runners.values():
        require(
            set(row) == {"min", "max", "identity", "values", "consumers"}
            and type(row["min"]) is int
            and type(row["max"]) is int
            and 0 <= row["min"] <= row["max"]
            and matches(SHA256, row["identity"])
            and matches(SHA256, row["values"])
            and isinstance(row["consumers"], list)
            and row["consumers"]
            and all(isinstance(item, str) and item for item in row["consumers"]),
            "runner identity, bounds or recovery values are incomplete",
        )
    old, new = manifest["crds"]["old"], manifest["crds"]["new"]
    require(
        old
        and new
        and all(
            key.endswith("." + GROUP)
            and matches(NAME, key.split(".")[0])
            and matches(SHA256, value)
            for schemas in (old, new)
            for key, value in schemas.items()
        ),
        "incomplete or foreign ARC CRD schema evidence",
    )
    changed_crds(old, new)


def consumer_coverage(census):
    require(
        isinstance(census, dict) and census, "consumer census is empty or malformed"
    )
    for consumers in census.values():
        require(
            isinstance(consumers, list)
            and consumers
            and all(matches(CONSUMER, value) for value in consumers)
            and len(set(consumers)) == len(consumers),
            "consumer census has invalid or duplicate repository identities",
        )
    return {release: sorted(consumers) for release, consumers in census.items()}


def verify_admission_hold(raw, signature, keyring, manifest, census):
    """Validate a signed hold against a freshly bound manifest and independent census."""
    require(len(raw) <= 1024 * 1024, "admission hold is too large")
    verify_signature(
        raw, signature, keyring, TOOLCHAIN["admission"]["signer_fingerprint"], run
    )
    hold = strict_json(raw)
    require(
        isinstance(hold, dict)
        and hold.keys() == {"kind", "seal", "start", "end", "consumers"}
        and hold["kind"] == "arc-admission-hold-v1"
        and hold["seal"] == digest(manifest),
        "admission hold does not bind this manifest",
    )
    expected = consumer_coverage(
        {release: row["consumers"] for release, row in manifest["runners"].items()}
    )
    require(
        consumer_coverage(census) == expected
        and consumer_coverage(hold["consumers"]) == expected,
        "admission hold must cover exactly every release and consumer, including historical releases",
    )
    require(
        type(hold["start"]) is int
        and type(hold["end"]) is int
        and hold["start"] <= time.time() < hold["end"],
        "admission hold is not active or has expired",
    )
    return hold["end"]


def check_rehearsal(receipt, seal):
    """Check the coverage of a separately authenticated rehearsal receipt."""
    interruptions = receipt.get("interruptions")
    require(
        receipt.get("seal") == seal
        and isinstance(interruptions, list)
        and sorted(interruptions) == sorted(INTERRUPTIONS),
        "independently reviewed rehearsal and recovery are required",
    )


def wait_for_quiet(observe, monotonic, sleep):
    deadline = monotonic() + 3600
    remaining = deadline - monotonic()
    while remaining > 0:
        state = observe(remaining)
        require(
            set(state) == {"queued", "running", "active_arc"}
            and all(type(count) is int and count >= 0 for count in state.values()),
            "authoritative drain evidence is incomplete",
        )
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        if not any(state.values()):
            return
        sleep(min(30, remaining))
        remaining = deadline - monotonic()
    raise Blocked("quiet was not established within 60 minutes")


def upgrade_plan(manifest):
    """Describe one operation per checkpoint. This function issues no commands."""
    controller = manifest["controller"]
    runners = manifest["runners"]
    pilots = pilot_releases()
    plan = [{"phase": "drain", "step": "prove-quiet"}]
    plan.extend(
        {"phase": "teardown", "step": "uninstall-runner", "release": key}
        for key in sorted(runners)
    )
    plan.extend(
        [
            {"phase": "teardown", "step": "prove-cleanup"},
            {
                "phase": "teardown",
                "step": "uninstall-controller",
                "release": controller,
            },
            {
                "phase": "teardown",
                "step": "remove-crds",
                "crds": manifest["crds"]["old"],
            },
            {
                "phase": "reinstall",
                "step": "install-crds",
                "crds": manifest["crds"]["new"],
            },
            {
                "phase": "reinstall",
                "step": "install-controller",
                "release": controller,
                "version": NEW,
            },
        ]
    )
    for index, batch in enumerate([pilots, *manifest["batches"]]):
        plan.extend(
            {
                "phase": "reinstall",
                "step": "install-runner",
                "release": key,
                "version": NEW,
                "runner": {**runners[key], "min": 0},
            }
            for key in batch
        )
        plan.append(
            {
                "phase": "verify",
                "step": "verify-pilots" if index == 0 else "verify-batch",
                "releases": batch,
            }
        )
    plan.append({"phase": "verify", "step": "verify-fleet"})
    plan.extend(
        {
            "phase": "resume",
            "step": "restore-bounds",
            "release": key,
            "runner": runners[key],
        }
        for key in sorted(runners)
    )
    plan.append({"phase": "resume", "step": "prove-original-bounds"})
    return plan


def next_step(manifest, cursor, phase, observation, checkpoint):
    """Check authenticated checkpoint claims and fresh readback. No commands run here."""
    plan = upgrade_plan(manifest)
    require(
        type(cursor) is int and 0 <= cursor < len(plan),
        "unknown or completed phase cursor",
    )
    current = plan[cursor]
    previous = plan[:cursor]
    require(
        current["phase"] == phase
        and checkpoint.get("seal") == digest(manifest)
        and checkpoint.get("completed") == [digest(action) for action in previous],
        "prior phase receipt is missing, incomplete or out of order",
    )
    owner, epoch = checkpoint.get("owner"), checkpoint.get("epoch")
    require(
        owner
        and epoch
        and observation.get("checkpoint_owner") == owner
        and observation.get("checkpoint_epoch") == epoch,
        "another migration owner or an expired ownership epoch was observed",
    )
    require(
        observation.get("partial") is False and observation.get("unexpected_arc") == 0,
        "incomplete operations or unexpected ARC resources were observed",
    )
    controller = manifest["controller"]
    runners = dict(manifest["runners"])
    releases = dict.fromkeys([controller, *runners], OLD)
    crds = manifest["crds"]["old"]
    qualified = set()
    for action in previous:
        step = action["step"]
        if step in {"uninstall-controller", "uninstall-runner"}:
            del releases[action["release"]]
            runners.pop(action["release"], None)
        elif step in {"install-controller", "install-runner"}:
            releases[action["release"]] = action["version"]
            if step == "install-runner":
                runners[action["release"]] = action["runner"]
        elif step == "restore-bounds":
            runners[action["release"]] = action["runner"]
        elif step == "remove-crds":
            crds = {}
        elif step == "install-crds":
            crds = action["crds"]
        elif step in {"verify-pilots", "verify-batch"}:
            qualified.update(action["releases"])
    require(
        observation.get("releases") == releases
        and observation.get("crds") == crds
        and observation.get("runners") == runners,
        "release identities, limits or ARC schemas drifted from the last verified checkpoint",
    )
    results = observation.get("qualified", {})
    require(
        all(
            results.get(key) == {"job": "success", "deregistered": True}
            for key in qualified
        ),
        "prior pilot or batch job and deregistration evidence is incomplete",
    )
    if current["step"] in {
        "prove-cleanup",
        "uninstall-controller",
        "remove-crds",
        "install-crds",
    }:
        require(
            all(
                type(observation.get(key)) is int and observation[key] == 0
                for key in ("arc_objects", "registrations", "finalizers")
            ),
            "ARC resources, registrations or finalizers have not cleared",
        )
    if current["step"] == "uninstall-runner":
        require(
            observation.get("quiet") == {"queued": 0, "running": 0, "active_arc": 0},
            "a fresh quiet observation is required before runner removal",
        )
    if current["phase"] == "resume":
        require(
            observation.get("fleet_accepted") is True,
            "reviewed fleet acceptance is required",
        )
    return current


def recovery_plan(manifest, releases, crds):
    """Describe old-version reinstall from a reconciled inventory."""
    controller = manifest["controller"]
    runners = manifest["runners"]
    old, new = manifest["crds"]["old"], manifest["crds"]["new"]
    require(
        releases.keys() <= {controller, *runners}
        and set(releases.values()) <= {OLD, NEW}
        and len(set(releases.values())) <= 1,
        "unknown, mixed or partially installed release",
    )
    require(
        any(
            all(version.get(name) == value for name, value in crds.items())
            for version in (old, new)
        ),
        "recovery requires recognized ARC schemas",
    )
    if releases:
        require(
            (set(releases.values()) == {OLD} and crds == old)
            or (set(releases.values()) == {NEW} and crds == new),
            "release and CRD versions disagree",
        )
    require(
        not (releases.keys() & runners.keys()) or controller in releases,
        "runner releases exist without their controller",
    )
    old_controller = releases.get(controller) == OLD
    plan = [{"step": "prove-quiet"}]
    if not old_controller:
        plan.extend(
            {"step": "uninstall-runner", "release": key}
            for key in sorted(releases.keys() & runners.keys())
        )
    plan.append(
        {"step": "prove-cleanup" if not old_controller else "prove-safe-old-controller"}
    )
    if controller in releases and not old_controller:
        plan.append({"step": "uninstall-controller", "release": controller})
    if crds != old:
        if crds:
            plan.append({"step": "remove-crds", "crds": crds})
        plan.append({"step": "install-crds", "crds": old})
    if not old_controller:
        plan.append(
            {"step": "install-controller", "release": controller, "version": OLD}
        )
    plan.extend(
        {
            "step": "install-runner",
            "release": key,
            "version": OLD,
            "runner": runners[key],
        }
        for key in sorted(runners)
        if not (old_controller and key in releases)
    )
    plan.append({"step": "prove-original-bounds"})
    return plan


def private_file(path):
    require(
        path.is_absolute() and path == path.resolve(strict=True),
        "explicit absolute file path required",
    )
    info = path.stat()
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) in {0o400, 0o600},
        "file must be private and operator-owned",
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phase",
        choices=[
            "inspect",
            "snapshot",
            "drain",
            "teardown",
            "reinstall",
            "verify",
            "resume",
            "rollback",
        ],
    )
    for arg in ("target", "bundle", "helm", "kubeconfig"):
        parser.add_argument("--" + arg, required=True, type=Path)
    for arg in ("helm-archive", "helm-signature", "helm-keyring"):
        parser.add_argument("--" + arg, type=Path)
    args = parser.parse_args(argv)
    try:
        require(
            all(
                path.is_absolute()
                for path in (args.target, args.bundle, args.helm, args.kubeconfig)
            ),
            "all input paths must be absolute",
        )
        if args.phase != "inspect":
            if args.phase == "snapshot":
                raise Blocked(
                    "snapshot requires complete release provenance and credential-free recovery values"
                )
            raise Blocked(
                "connected phases require a verified consumer hold, authoritative GitHub evidence "
                "and target ownership enforced for all writers"
            )
        private_file(args.target)
        private_file(args.kubeconfig)
        require(
            all((args.helm_archive, args.helm_signature, args.helm_keyring)),
            "inspect requires the pinned Helm archive, its signature and an explicit keyring",
        )
        helm_sha256 = verify_helm(
            args.helm,
            args.helm_archive,
            args.helm_signature,
            args.helm_keyring,
            TOOLCHAIN["helm"],
            run,
        )
        target = strict_json(args.target.read_bytes())
        with tempfile.TemporaryDirectory(prefix="arc-inspect-") as cache:
            scratch = Path(cache)
            helm = stage_helm(args.helm, helm_sha256, scratch)
            kube = bind_target(target, args.kubeconfig, run, cache_dir=scratch / "kube")
            before = helm_release_metadata(helm, args.kubeconfig, target["context"])
            inventory = inspect_arc(kube)
            after = helm_release_metadata(helm, args.kubeconfig, target["context"])
            require(
                match_helm_inventory(before, inventory)
                == match_helm_inventory(after, inventory),
                "ARC Helm release revisions changed during the survey",
            )
        print(
            json.dumps(
                {
                    "status": "survey-only",
                    "controllers": len(inventory["controller"]),
                    "runner_sets": len(inventory["runners"]),
                    "historical_runner_sets": sum(
                        not runner["maintained"]
                        for runner in inventory["runners"].values()
                    ),
                    "maintained_not_observed": len(
                        inventory["maintained_not_observed"]
                    ),
                    "arc_crds": len(inventory["crds"]),
                    "acceptance": "blocked",
                },
                sort_keys=True,
            )
        )
        return 0
    except Blocked as error:
        print(f"ARC migration blocked: {error}", file=sys.stderr)
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        tarfile.TarError,
    ):
        print(
            "ARC migration blocked: missing, inconsistent or malformed evidence",
            file=sys.stderr,
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())
