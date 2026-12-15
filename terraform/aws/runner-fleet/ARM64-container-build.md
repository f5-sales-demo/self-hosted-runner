# xcsh ARM64 container-build pool

The optional EKS pool uses one `m7g.4xlarge` Graviton worker at maximum and scales to zero when idle. It shares the existing EKS cluster and capacity checks. The separately tainted node group and repository-scoped ARC scale set `xcsh-container-build-arm64` isolate the pod-local Docker daemon from the general compute runners.

## Prepare the rollout

1. Dispatch `verify-arm64-container-runner.yml` from `main` with `publish=true`. The native ARM64 job tests the image, checks the immutable GHCR digest against the image it tested, and attests that digest. Use the digest reference from the run summary.
2. Generate a saved Terraform plan in the existing runner-fleet state with `enable_xcsh_arm64_container_build=true`. Run `scripts/aws-preflight.sh .plans/aws-runner-fleet.tfplan` with the same Terraform variables. The scope check accepts only creation of the ARM64 launch template, node group, and autoscaler tags. The opt-in adds 16 maximum vCPUs and 20 vCPUs to the quota floor, preserving 20% headroom. Recalculate using current non-fleet regional usage if it exceeds the reserved margin.
3. Use the ARC release chart version and digest from `scripts/arc-deploy.sh` after confirming the installed controller matches that version. Create the dedicated namespace `arc-runners-xcsh-container-build-arm64` and provision its existing repository-scoped GitHub App secret through the runner platform's credential process.
4. Render `arc/container-build-arm64-values.yaml`, substituting the verified image digest for both instances of `ARM64_RUNNER_IMAGE_REQUIRED`. The ARC listener stays on the system nodes. The runner pod selects both the dedicated pool and `kubernetes.io/arch: arm64`.

## Qualify before routing

Run a trusted xcsh workflow on `xcsh-container-build-arm64`. Verify that the assignment resolves to a pod on the new node group, that the runner and Docker daemon report `aarch64`, and that the existing native marketplace container test passes. Confirm that the ephemeral runner exits and that its node group scales back toward zero. After this qualification, route the trusted ARM64 container build and GHCR publication jobs to the new scale set using the existing digest and provenance checks.
