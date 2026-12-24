# Shared ARC migration for issue #289

The 0.14.2 to 0.15.1 migration has a local synthetic rehearsal and a separate
connected read-only survey. The connected `scripts/arc-migrate.py` enables
`inspect` and refuses `snapshot`, `drain`, `teardown`, `reinstall`, `verify`,
`resume`, and `rollback` before running external commands. The ordinary
deployment guard rejects the cross-minor transition.

## Executable offline rehearsal

Run from the checkout with Python 3 on Linux and a local filesystem supporting
directory locks and durable atomic rename. No service access, credentials,
maintenance window, or admission hold is needed for this local model. The
companion uses the standard library and reads two source-local dependencies.
It checks the exact reviewed definitions in `scripts/arc-migrate.py` against
a pinned digest before compiling the JSON, CRD comparison, drain, upgrade,
and recovery helpers. The connected module's imports and CLI never run in
the rehearsal. The companion reads the ARC versions and expected CRD change
count from `arc/migration-toolchain.json`. The manifest seals both dependency
files and the companion source.

```sh
arc_offline() {
  python3 -I -B scripts/arc-offline-rehearsal.py "$@"
}
scratch_parent=$(mktemp -d "${ARC_OFFLINE_TASK_DIR:-${TMPDIR:-/tmp}}/arc-offline.XXXXXXXX")
arc_offline rehearse --root "$scratch_parent/example-full"
```

Set `ARC_OFFLINE_TASK_DIR` to the designated scratch parent when working under a
task-specific path restriction. Use an absolute path with real directory
components. The immediate parent must belong to the effective user and have
mode `0700`. `inspect` and `rehearse` create a fresh `example-*` directory with
mode `0700` and refuse any pre-existing path. Subsequent phases reopen that
exact root. Data files have mode `0600`. The companion accepts only its two
built-in fixtures and uses fixed filenames inside the root.

The default fixture has the docs-control pilot roles `socketless` and
`container-build`, plus three non-pilots in two ordered batches. All modeled
release, controller, job, and schema identities use `example-*` placeholders.
The five runner limits are deliberately varied, including nonzero original
minimums. One job starts queued and one starts running. The normal fixture
drains in 90 virtual seconds. Each version has four synthetic CRD identities.
Upgrade keeps every original cap, installs runners with zero minimums, verifies
both synthetic pilots before the first non-pilot batch, and verifies each batch
before the next. `resume` restores all original limits after synthetic fleet
verification. `rollback` restores original limits, identities, and old versions.

`rehearse` executes the whole upgrade and resume, reopening the durable
checkpoint at all four interruption points. It recovers the old version
separately from each point and exercises a drain that aborts at 3,600 virtual
seconds after 120 polls. The abort leaves the snapshot checkpoint intact.
Successful attempts are removed. The only retained file is
`example-full/summary.json`, a sealed synthetic receipt with the original runner
limits and identities, per-case comparisons with the original configuration
and versions, receipt counts, source and fixture digests, synthetic owner,
purpose, and release condition. Keep it until local source review is complete.
A failed attempt retains its local checkpoint for
diagnosis. Every JSON result identifies the mode as `offline-synthetic` and sets
`live_acceptance` to `false`.

### Run the phases individually

```sh
run="$scratch_parent/example-upgrade"
arc_offline inspect   --root "$run"
arc_offline snapshot  --root "$run"
arc_offline drain     --root "$run"
arc_offline teardown  --root "$run"
arc_offline reinstall --root "$run"
arc_offline verify    --root "$run"
arc_offline reinstall --root "$run"
arc_offline verify    --root "$run"
arc_offline reinstall --root "$run"
arc_offline verify    --root "$run"
arc_offline resume    --root "$run"
```

The phase result reports `next_phase`, the receipt count, and the current
interruption boundary when applicable. The consecutive reinstall and verify
pairs cover the pilots and then the two non-pilot batches. The final verify
also verifies the modeled fleet. A completed `resume` can be repeated without
new receipts or repeated steps.

Each individual run stores `manifest.json`, `snapshot.json`, `receipts.json`,
and `state.json`. The snapshot seals the full original synthetic inventory.
The checkpoint binds the selected root and ownership epoch, source, fixture,
phase receipts, and modeled state. Each receipt records a single ordered step.
The receipt log is atomically committed before state. If interrupted between
these writes, rerun the interrupted phase with the same root and options. The
companion verifies the snapshot and state seals and replays the journal. A
valid phase request reconciles a state exactly one receipt behind, discards
any partial write consistent with that checkpoint, and continues from the
committed step. After both files commit, continue with the next phase in the
sequence or request rollback at a recorded interruption boundary. An incomplete
`inspect` without a durable initial log requires a fresh root. The local
lock coordinates cooperating processes. The seals are unkeyed integrity
checks and depend on the operator's control of the scratch directory.

### Recover from each interruption

```sh
for boundary in runners-removed controller-removed crds-removed crds-replaced; do
  recovery="$scratch_parent/example-$boundary"
  arc_offline inspect --root "$recovery" || break
  arc_offline snapshot --root "$recovery" || break
  arc_offline drain --root "$recovery" || break
  if [ "$boundary" = crds-replaced ]; then
    arc_offline teardown --root "$recovery" || break
    arc_offline reinstall --root "$recovery" --stop-after crds-replaced || break
  else
    arc_offline teardown --root "$recovery" --stop-after "$boundary" || break
  fi
  arc_offline rollback --root "$recovery" || break
done
```

Retry an interrupted `rollback` with the same root. It uses the recorded
boundary to determine which old resources need reinstalling. To observe the
bounded drain failure directly, select the timeout fixture in a fresh root.

```sh
timeout_run="$scratch_parent/example-timeout"
arc_offline inspect --root "$timeout_run" --scenario drain-timeout
arc_offline snapshot --root "$timeout_run"
arc_offline drain --root "$timeout_run"
```

The last command exits with status 2. Manual runs retain their four checkpoint
files for inspection. Dispose of those task-owned roots after reviewing them.

## Future isolated Kubernetes CRD integration

An isolated Kubernetes exercise still needs the reviewed and pinned old and
new charts, the pinned Helm archive, and a task-owned Kubernetes 1.35.8
environment using kind 0.33.0. That exercise must test actual CRD schema
defaulting and replacement, object and finalizer cleanup, chart installation,
and recovery at the four interruption points. The offline model operates on
JSON records, so its results establish source readiness only.

## Connected read-only survey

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
  "account": "000000000000",
  "region": "us-east-1",
  "cluster": "example-cluster",
  "arn": "arn:aws:eks:us-east-1:000000000000:cluster/example-cluster",
  "uid": "864f9f55-12bc-452b-a74c-81c0903f0bc7",
  "context": "example-context",
  "kubernetes": "1.35",
  "source_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
}
```

The survey verifies the Helm archive against the published SHA-256 and verifies
the detached signature against the pinned release signer using the supplied
keyring. It compares the explicit Helm binary byte-for-byte with the archive
member. Independently validate the publisher key before furnishing the keyring.
The survey stages those verified bytes in an executable private temporary
directory and leaves the default Helm installation untouched. [Helm release and
signing fingerprint](https://github.com/helm/helm/releases/tag/v4.3.2)

The survey checks the AWS account through the existing `sso` profile. It matches
the EKS ARN, name, region, version and state, then compares the explicit kube
context's API endpoint and certificate authority with EKS before checking the
cluster UID. It reads Kubernetes ARC objects using an isolated temporary
discovery cache. It compares observed runner-set configuration with the
validated maintained inventory and includes historical runner sets when
their observed Helm ownership and scale-set configuration are explicit. Its
output contains counts and a survey status. The survey reads Helm release
metadata across all namespaces on either side of the ARC workload reads. It
requires exact agreement on the deployed old-version ARC release keys and
refuses revision drift during the survey. It includes visible historical and
orphaned releases in this comparison. Helm plugins are disabled, and Helm uses
its Secret storage driver with the explicit kubeconfig and context. The survey
keeps raw subprocess output private and leaves the bundle path untouched.
[Helm 4.3.2 list implementation](https://github.com/helm/helm/blob/v4.3.2/pkg/action/list.go)

Helm listing can omit undecodable records and unknown statuses. It reports the
latest decodable revision in supported states and cannot establish complete
storage coverage. The survey does not serialize Secret objects, Helm release
values, or workload bodies. The exact GitHub App installations, complete
consumer coverage, recoverable values, and immutable image behind a controller
tag still need independent evidence. [Helm 4.3.2 Secret driver](https://github.com/helm/helm/blob/v4.3.2/pkg/storage/driver/secrets.go)

## Connected admission hold

The connected migration has no scheduled maintenance window. An active admission
hold is the time gate. Its enforcement must cover all consumers of every observed
runner release, including historical releases and repositories able to route
work through shared scopes or groups. A quiet queue alone cannot establish a hold.

The source verifier checks a detached OpenPGP signature over the exact receipt
bytes against a signer fingerprint pinned in the reviewed toolchain file. It
requires the receipt kind `arc-admission-hold-v1`, `seal` matching the bound
manifest digest, and integer Unix timestamps `start` and `end` with `start <= now < end`.
`consumers` maps each `namespace/release` to its complete set of unique
`github-repository:<id>` identities. That mapping must match both the manifest and
a fresh independent census, including historical releases. The verifier takes
neither a maintenance window nor a caller-selected signer fingerprint.

The signer pin is unset because the project has no reviewed issuer or connected
consumer census. Before enabling any phase, establish an issuer that can attest
enforced admission and confirm current hold state or revocation. Recheck it
throughout drain and before each connected write, including recovery. Reserve any
pilot job exception for the separately authorized qualification path. Keep the
hold active through acceptance and exact restoration.

## Evidence required for connected acceptance

| Gate | Required evidence and remaining implementation |
| --- | --- |
| Inventory and recovery snapshot | Close the release storage coverage gap and obtain complete, recoverable, credential-free configuration, including historical release values and App installation scope. Validate supported fields and render the recovered old and new values to compare them with live workloads. |
| Canonical private bundle | Seal the independently reviewed input inventory, recovery values, chart archives, schemas, images, source and tool digests into one operator-owned bundle. Use a `0700` directory and a `0600` file for private shared ARC recovery. Record the acceptance receipt, expiry 30 days after acceptance, and the release condition. Keep the release condition unmet until acceptance and authorized removal of the admission hold. A connected bundle and acceptance timestamp are still pending. |
| Artifacts and rehearsal | Obtain independently reviewed old OCI manifest pins and both old chart archives. Match new archives to the maintained OCI pins. Compare full old and new CRD inventories extracted from those exact archives, check the expected four changes, and reconcile API-defaulted schemas against the live group. Qualify the checksum and signature check on the actual Ubuntu Helm archive. Rehearse on task-owned kind 0.33.0 using the explicit Kubernetes 1.35.8 image in the toolchain file. Qualify interruption after runner removal, controller removal, CRD removal, and replacement. Keep credentials out of staging and remove owned rehearsal resources after use. |
| Admission and ownership | Establish hold issuance and enforcement with complete consumer coverage, trusted rehearsal, phase and acceptance evidence, and a target-scoped exclusive ownership mechanism enforced for all ARC writers. The ordinary deploy preflight checks chart compatibility and does not participate in a shared migration fence. |
| Drain and teardown | Establish authoritative coverage for queued and running jobs and GitHub scale-set and runner registrations, including historical App scopes. Bind those reads and ARC workload readback to every checkpoint. Let jobs finish and abort if quiet cannot be proved in 60 minutes. The modeled sequence removes runner installations first, verifies cleanup, removes the controller, and requires the full ARC group to be empty before CRD removal. |
| Reinstall, verify and resume | Qualify both docs-control profiles with independently reviewed real jobs and deregistration before the first non-pilot batch. Verify each explicit batch and the full fleet. Read back every original limit and preserve the existing authentication scope, isolation, image identities and caches. Keep admission held until acceptance and exact restoration are proven. |
| Old-version recovery | Test reinstalls from the sealed old controller and runner charts and original CRD schemas at the interruption points. Reconcile unclear release operations before retrying. Acceptance requires real recovery evidence independently reviewed against the actual source and artifacts. |
| Protected checks and enrollment | Protected checks must pass on the delivered feature head. New repository enrollment remains blocked pending the reviewed rehearsal, verified admission hold, both live pilot jobs and deregistrations, full fleet acceptance, exact limit restoration and tested recovery. |

If the reviewed comparison finds changed CRDs, GitHub's upgrade procedure calls
for removal of the `actions.github.com` CRD group after runner and controller
cleanup. The modeled plan uses the verified group inventory for removal and the
target chart's inventory for installation. Neither list is inferred from a
fixed set of names. [GitHub ARC upgrade procedure](https://docs.github.com/en/actions/how-tos/manage-runners/use-actions-runner-controller/deploy-runner-scale-sets#upgrading-arc)

Connected implementation must preserve authentication and pull Secret
references. New controller rendering must reuse the existing
`arc-controller-image` postrenderer.
[ARC 0.15.1 release](https://github.com/actions/actions-runner-controller/releases/tag/gha-runner-scale-set-0.15.1)
[Kind 0.33.0 release and Kubernetes 1.35.8 node image](https://github.com/kubernetes-sigs/kind/releases/tag/v0.33.0)

The connected acceptance gates remain pending. The synthetic job and probe
results provide no evidence about real ARC jobs, GitHub runner registration,
credentials, image isolation, caches, or fleet behavior. Docs-control retains
ownership of its connected profile policy and pilot acceptance.
