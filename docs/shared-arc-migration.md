# Shared ARC migration for issue #289

This checkout implements a read-only survey and deterministic phase checks for
the 0.14.2 to 0.15.1 migration. The CLI enables `inspect`. It refuses
`snapshot`, `drain`, `teardown`, `reinstall`, `verify`, `resume`, and
`rollback` before running any external command. The existing ordinary deployment
guard still rejects the cross-minor transition.

## Read-only survey

From a clean checkout at the reviewed feature SHA, an authorized operator can
supply these paths on Ubuntu amd64.

```sh
python3 scripts/arc-migrate.py inspect \
  --target /absolute/private/target.json \
  --kubeconfig /absolute/private/kubeconfig \
  --helm /absolute/operator-tools/helm \
  --helm-archive /absolute/operator-tools/helm-v4.3.2-linux-amd64.tar.gz \
  --helm-signature /absolute/operator-tools/helm-v4.3.2-linux-amd64.tar.gz.asc \
  --helm-keyring /absolute/operator-tools/release-keyring.gpg \
  --bundle /absolute/private/recovery.json
```

Supply a private JSON object with these exact fields. Values in the example are
synthetic. Use the UID of the target cluster's `kube-system` namespace and the
exact reviewed feature SHA for a real survey.

```json
{
  "account": "123456789012",
  "region": "us-east-1",
  "cluster": "synthetic",
  "arn": "arn:aws:eks:us-east-1:123456789012:cluster/synthetic",
  "uid": "864f9f55-12bc-452b-a74c-81c0903f0bc7",
  "context": "synthetic-context",
  "kubernetes": "1.35",
  "source_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
}
```

The survey verifies the Helm archive against the published SHA-256 and verifies
the detached signature against the pinned release signer using the supplied
keyring. It compares the explicit Helm binary byte-for-byte with the archive
member. Independently validate the publisher key before furnishing the keyring.
The command leaves the default Helm installation untouched. [Helm release and
signing fingerprint](https://github.com/helm/helm/releases/tag/v4.3.2)

The survey checks the AWS account through the existing `sso` profile. It matches
the EKS ARN, name, region, version and state, then compares the explicit kube
context's API endpoint and certificate authority with EKS before checking the
cluster UID. It reads Kubernetes ARC objects using an isolated temporary
discovery cache. It compares observed runner-set configuration with the
validated maintained inventory and includes historical runner sets when
their observed Helm ownership and scale-set configuration are explicit. Its
output contains counts and a survey status. The survey leaves the supplied
bundle path untouched.

The Kubernetes projection cannot establish that every Helm release is in a
completed state, identify a stored release without a matching workload, resolve
the exact GitHub App installation or consumer coverage, or prove a controller
tag's immutable image identity. Those facts require independent evidence.
The survey does not request Secret objects or execute Helm release commands.

## Evidence required to enable phases

| Gate | Required evidence and remaining implementation |
| --- | --- |
| Inventory and recovery snapshot | A supported source for paginated release identity, chart and revision state across all namespaces, including orphaned, historical and pending releases. It must provide a complete, recoverable, credential-free configuration for each release, including historical release values and App installation scope. Define how the approved Helm operations can use their internal release storage without exporting storage Secrets. Validate supported fields and render the recovered old and new values to compare them with live workloads. |
| Canonical private bundle | Seal the independently reviewed input inventory, recovery values, chart archives, schemas, images, source and tool digests into one operator-owned bundle. Use a `0700` directory and a `0600` file for private shared ARC recovery. Record the acceptance receipt, expiry 30 days after acceptance, and the release condition. Keep the release condition unmet until acceptance and authorized removal of the admission hold. This checkout does not write a bundle or assign an acceptance timestamp. |
| Artifacts and rehearsal | Obtain independently reviewed old OCI manifest pins and both old chart archives. Match new archives to the maintained OCI pins. Compare full old and new CRD inventories extracted from those exact archives, check the expected four changes, and reconcile API-defaulted schemas against the live group. Qualify the checksum and signature check on the actual Ubuntu Helm archive. Rehearse on task-owned kind 0.33.0 using the explicit Kubernetes 1.35.8 image in the toolchain file. Qualify interruption after runner removal, controller removal, CRD removal, and replacement. Keep credentials out of staging and remove owned rehearsal resources after use. |
| Maintenance, admission and ownership | Obtain the operator's maintenance window and a reviewed hold with exact consumer coverage throughout that window. Establish a trusted issuer and verification method for the window, hold, rehearsal, phase and acceptance receipts. Establish a target-scoped exclusive ownership mechanism honored by all migration and deployment writers. A local lock or an unsigned receipt cannot establish that guarantee. |
| Drain and teardown | Establish authoritative coverage for queued and running jobs and GitHub scale-set and runner registrations, including historical App scopes. Bind those reads and ARC workload readback to every checkpoint. Let jobs finish and abort if quiet cannot be proved in 60 minutes. The modeled sequence removes runner installations first, verifies cleanup, removes the controller, and requires the full ARC group to be empty before CRD removal. |
| Reinstall, verify and resume | Qualify both docs-control profiles with independently reviewed real jobs and deregistration before the first non-pilot batch. Verify each explicit batch and the full fleet. Read back every original limit and preserve the existing authentication scope, isolation, image identities and caches. Keep admission held until acceptance and exact restoration are proven. |
| Old-version recovery | Test reinstalls from the sealed old controller and runner charts and original CRD schemas at the interruption points. Reconcile unclear release operations before retrying. Acceptance requires real recovery evidence independently reviewed against the actual source and artifacts. |
| Protected checks and enrollment | Protected checks must pass on the delivered feature head. New repository enrollment remains blocked until the reviewed rehearsal, maintenance window, two live pilot jobs and deregistrations, full fleet acceptance, exact limit restoration and tested recovery are complete. |

If the reviewed comparison finds changed CRDs, GitHub's upgrade procedure calls
for removal of the `actions.github.com` CRD group after runner and controller
cleanup. The modeled plan uses the verified group inventory for removal and the
target chart's inventory for installation. Neither list is inferred from a
fixed set of names. [GitHub ARC upgrade procedure](https://docs.github.com/en/actions/how-tos/manage-runners/use-actions-runner-controller/deploy-runner-scale-sets#upgrading-arc)

Upgrade installs use the original maximum and a temporary zero minimum in the
model. Resume restores each recorded original minimum and maximum after fleet
acceptance. Recovery plans use original values on the old charts. Existing
authentication and pull Secret references are retained. New controller
rendering must reuse the existing `arc-controller-image` postrenderer.
[ARC 0.15.1 release](https://github.com/actions/actions-runner-controller/releases/tag/gha-runner-scale-set-0.15.1)
[Kind 0.33.0 release and Kubernetes 1.35.8 node image](https://github.com/kubernetes-sigs/kind/releases/tag/v0.33.0)

## Development result

- `scripts/arc-migrate.py` adds the survey, offline artifact checks, and
  deterministic phase and recovery checks.
- `tests/test_arc_migrate.py` exercises the source contract with mocked commands
  and synthetic evidence. The normal verification workflow already discovers
  `test_*.py`, so no workflow registration change was needed.
- `arc/migration-toolchain.json` records the public release pins.
- `docs/shared-arc-migration.md` records the interface, source results, and
  remaining acceptance gates.

The focused unittest run covered `tests.test_arc_migrate`,
`tests.test_arc_config`, and `tests.test_arc_release_preflight`. All 37 tests
passed, including 14 migration tests and 23 existing tests. Ruff lint and format
checks, JSON validation, and Git whitespace checks passed. The target was never
contacted during development. Real artifact qualification, rehearsal,
maintenance approval, live pilots, fleet acceptance, tested recovery, and
protected-head checks remain pending.
