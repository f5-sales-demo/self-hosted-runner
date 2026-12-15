# xcsh ARM64 container-build pool

The optional EKS pool uses up to four `m7g.4xlarge` Graviton workers and scales to zero when idle. It shares the existing EKS cluster and capacity checks. The separately tainted node group and repository-scoped ARC scale set `xcsh-container-build-arm64` isolate the pod-local Docker daemon from the general compute runners.

## Prepare the rollout

1. Dispatch `verify-arm64-container-runner.yml` from `main` with `publish=true`. The native ARM64 job tests the image, checks the immutable GHCR digest against the image it tested, and attests that digest. Use the digest reference from the run summary.
2. Generate a saved Terraform plan in the existing runner-fleet state with `enable_xcsh_arm64_container_build=true`. Run `scripts/aws-preflight.sh .plans/aws-runner-fleet.tfplan` with the same Terraform variables. The scope check accepts only creation of the ARM64 launch template, node group, and autoscaler tags. The four-worker pool adds 64 maximum vCPUs and 80 vCPUs to the quota floor, preserving 20% headroom. Recalculate using current non-fleet regional usage if it exceeds the reserved margin.
3. Verify the GHCR attestation and mirror the exact runner manifest into the
   existing AWS ECR runner repository. Use
   `scripts/mirror-runner-image.sh copy` with the immutable GHCR source digest
   and the matching ECR repository. Verify byte equality before deployment.
   The EKS worker role grants pull access to that ECR repository.
4. Confirm the live ARC controller version before installing the dedicated
   scale set. The maintained chart pins apply on ARC 0.15.1. For the scoped
   install on ARC 0.14.2, require the matching scale-set chart digest recorded
   in [rollout.md](../../../docs/rollout.md#order-of-operations-enrollment-on-arc-0142-293)
   and verify the target release is absent. The shared migration stays in #289.
5. Create the dedicated namespace `arc-runners-xcsh-container-build-arm64`
   and provision its repository-scoped GitHub App secret through the runner
   platform's credential process. Render `arc/container-build-arm64-values.yaml`
   using the immutable ECR reference in both `ARM64_RUNNER_IMAGE_REQUIRED`
   placeholders. The listener stays on system nodes and the pod selects
   both the dedicated pool and `kubernetes.io/arch: arm64`.

## Scale an enrolled pool

For an existing deployment, review a saved Terraform plan that changes only the ARM64 node group's
maximum. Run the same AWS preflight against that plan and apply it before updating ARC. Upgrade the
existing scale-set release with the chart version already paired with its controller. Pass
`--reuse-values --set minRunners=0,maxRunners=4` so Helm renders both bounds with the same numeric
type. Verify that the minimum remains zero and both maximums match `terraform/runner-pools.json`.

## Qualify before routing

Run a trusted xcsh workflow on `xcsh-container-build-arm64`. Verify that the assignment resolves to a pod on the new node group, that the runner and Docker daemon report `aarch64`, and that the existing native marketplace container test passes. Confirm that the ephemeral runner exits and that its node group scales back toward zero. After this qualification, route the trusted ARM64 container build and GHCR publication jobs to the new scale set using the existing digest and provenance checks.
