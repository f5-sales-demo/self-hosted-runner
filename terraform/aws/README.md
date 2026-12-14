# AWS EKS runner platform

This stack is independent from Azure. It uses the normal AWS SDK credential
chain and a local SSO session; no static access key, service principal,
GitHub OIDC apply workflow, or new operator role is created.

## Fixed architecture

- Account identity is explicit and the region is fixed at `us-east-1`.
- `10.42.0.0/16` is split across public NAT and private EKS subnets in
  `us-east-1a`, `us-east-1b`, and `us-east-1c`, with one NAT gateway per AZ.
- EKS 1.35 uses restricted public plus private API access, AL2023 release
  `1.35.7-20260911`, encrypted 128-GiB gp3 roots, IMDSv2, On-Demand capacity,
  API-only access entries, KMS secret encryption, and 30-day control-plane logs.
- The AWS compute pool keeps one warm node and supports up to 10 nodes while the
  AWS container-build maximum is 10 nodes; the independent Azure compute pool remains scale-to-zero with maximum 9. Normal
  enabled AWS capacity is 588 vCPUs including system nodes and requires a
  760-vCPU Standard On-Demand quota. The warm `m6a.4xlarge` costs about
  $0.6912/node-hour ($497.66 per 720 hours), before EKS and other service costs.
  Setting
  `enable_compute_32_vcpu_candidate=true` adds exactly one scale-to-zero
  `c6a.8xlarge` node group, raising maximum capacity to 620 vCPUs and the
  required quota floor to 800 vCPUs. The candidate remains opt-in.
- ECR repositories use immutable tags, scan on push, KMS encryption, and the
  node role's read-only ECR permissions.

## Bootstrap and state migration

Create ignored `terraform.tfvars` files in both roots. Do not create the
bootstrap `backend.hcl` until its local apply has created the state bucket and
KMS key. Backend files contain identifiers only. Never add credentials to
Terraform files.

Bootstrap starts with local mode-0600 state:

```sh
umask 077
export AWS_ACCOUNT_ID=123456789012 AWS_REGION=us-east-1
export RUNNER_PLATFORM_STACK=bootstrap
scripts/runner-platform.sh aws plan
scripts/runner-platform.sh aws show
scripts/runner-platform.sh aws apply
chmod 0600 terraform/aws/bootstrap/terraform.tfstate
cp terraform/aws/bootstrap/backend.hcl.example terraform/aws/bootstrap/backend.hcl
# Replace the bucket and KMS identifiers using the protected
# .plans/aws-bootstrap.outputs.json written by the apply command.
MIGRATE_STATE=yes scripts/runner-platform.sh aws init
```

The runner helper temporarily removes the tracked S3 backend declaration from
Terraform's input only while the bootstrap backend configuration is absent, so
the first saved plan and apply genuinely use local state. Confirm the migrated
key is exactly `aws/bootstrap.tfstate`. Then create the fleet `backend.hcl`;
its key is exactly `aws/runner-fleet.tfstate`.

## Reviewed saved-plan deployment

Request and wait for Elastic IP quota 8 before fleet planning. The preflight
also requires 760 Standard On-Demand vCPUs when the candidate is off, or 800
when it is on, three unused EIP slots, all required instance offerings
(including `c6a.8xlarge` in all three AZs when enabled), service-linked roles,
EKS/add-on/AMI availability, the expected account, and a non-overlapping VPC
CIDR.

```sh
unset RUNNER_PLATFORM_STACK
scripts/runner-platform.sh aws init
export TF_VAR_enable_compute_32_vcpu_candidate=true
scripts/runner-platform.sh aws plan
scripts/runner-platform.sh aws show
scripts/aws-preflight.sh .plans/aws-runner-fleet.tfplan
scripts/runner-platform.sh aws apply
scripts/runner-platform.sh aws plan
test "$(terraform -chdir=terraform/aws/runner-fleet plan -detailed-exitcode >/dev/null; echo $?)" = 0
export KUBECONFIG="$PWD/.aws-runner.kubeconfig"
scripts/runner-platform.sh aws kubeconfig
export EKS_CLUSTER_NAME="$(terraform -chdir=terraform/aws/runner-fleet output -raw cluster_name)"
scripts/aws-addons.sh install
```

The AWS apply helper suspends the `AZRebalance` process on every EKS managed
node-group Auto Scaling Group and verifies that state. This prevents an
availability-zone rebalancing event from terminating an in-flight ARC runner;
Cluster Autoscaler retains its explicit scale operations. The guard runs after
every saved-plan apply so replacement node-group Auto Scaling Groups receive
the same protection.

Keep `TF_VAR_enable_compute_32_vcpu_candidate=true` set while creating the xcsh
GitHub App/GHCR secrets and running
`scripts/arc-deploy.sh arc/repositories/xcsh.yaml`; the ARC helpers then include
the otherwise-disabled candidate only for xcsh.

The second saved plan must report no changes. Recreate the existing GitHub App
and any GHCR pull secrets manually after the cluster exists; Terraform never
receives those values. ECR images use node-role pull access and need no image
pull secret.

Mirror and verify the immutable runner manifest before ARC deployment:

```sh
scripts/mirror-runner-image.sh copy \
  ghcr.io/f5-sales-demo/self-hosted-runner@sha256:<digest> \
  "$AWS_ACCOUNT_ID.dkr.ecr.us-east-1.amazonaws.com/self-hosted-runner"
```

Use the same command with the `renovate` source and destination repositories to
populate the second ECR repository; the helper rejects cross-repository or
digest mismatches and compares the raw manifests byte for byte.

Then deploy ARC with the existing repository configs and run scale-from-zero,
scale-to-zero, socketless, compute, container-build, restart/OOM, CloudWatch,
and VPC-flow acceptance checks. Production remains serial and the candidate
scale set remains idle except during a monitored qualification campaign.

## Six-runner xcsh compute pilot

Track rollout and qualification in [issue #295](https://github.com/f5-sales-demo/self-hosted-runner/issues/295).
Wait for connected shared ARC migration acceptance in
[issue #289](https://github.com/f5-sales-demo/self-hosted-runner/issues/289) before
deploying the pilot. Verify the active cluster, the existing xcsh compute release,
the exact image, and operator ownership of the target and saved plan.

Recheck regional Standard On-Demand usage outside the fleet. The quota must be
at least 800 vCPUs and at least `ceil((620 + outside usage) / 0.8)`. At 19 outside vCPUs this requires 799 vCPUs
before the 800-vCPU floor. Three additional compute nodes can cost up to
$2.07 per hour at the quoted EC2 rate.

From Ubuntu, use the reviewed saved-plan procedure above with the fleet's
existing candidate setting and backend. Review the resource changes from
`terraform show -json` against the intended change. The sole resource update
must be `aws_eks_node_group.runner["compute"]` with `scaling_config[0].max_size`
changing from 7 to 10. Confirm the minimum stays at 1 and there are zero
creates, replacements, or destroys. Apply that saved plan, check the live AWS
node-group bounds, and confirm a fresh plan reports no changes. The autoscaler's
60-minute scale-down delay still applies.

Use the approved account, cluster and protected kubeconfig from the preceding
readback. The scoped mode requires ARC 0.15.1 for the existing xcsh compute
release, the new node maximum, and the approved quota. Helm reuses the
release's values and changes `maxRunners` to 6.

```sh
scripts/arc-deploy.sh arc/repositories/xcsh.yaml xcsh-compute-aws
```

Use this mode for AWS xcsh compute capacity changes. Generic repository
configuration continues to resolve the shared four-runner cap.

From Ubuntu, dispatch `compute-benchmark.yml` in xcsh with
`experiment=d16-burst`, `burst_slots=6`, a frozen source SHA, an explicit
cache state, and a pair ID from 1 to 5. Keep the immutable stable image fixed.
Use one measured burst at a time. Confirm the eligible compute node count
before each burst. Cold trials start after scale-down to the one-node
minimum. Warm trials start with enough ready compute nodes to host all
requested slots. Record node warmth independently of workload cache state.
Run a pair in each node condition, then repeat alongside two bounded jobs
on the other compute repositories' normal compute labels.

Use GitHub job creation and start timestamps, UTC ARC listener and ephemeral
runner events, and EKS scale and node-ready timestamps. Verify six distinct
runner names with overlapping job intervals, successful neighboring jobs,
and runner assignment p95 at most 20 seconds on warm nodes and 180 seconds
when nodes must scale up. Compare the first 100 post-pilot xcsh CI runs with
the baseline using the same creation-to-start measurement, requiring a
compute p95 at most ten minutes. During a quiet interval verify that xcsh
runner count returns to zero and excess nodes scale down.

If acceptance fails, drain active xcsh jobs before restoring the AWS xcsh
compute cap to four. Use the scoped ARC mode with reviewed source setting
both the repository override and its policy to four while the EKS maximum
is still ten. Verify the ARC readback. Once shared compute demand fits within
seven nodes, restore the previous AWS pool contract via a fresh reviewed
saved plan, then verify AWS readback and a no-change plan.

## One-runner `parallel=20` qualification

Keep both the node group and `xcsh-compute-32-vcpu-density-candidate` ARC scale
set at zero when idle. After the 660-vCPU Standard On-Demand quota request is
approved, review the saved AWS-only plan: only the candidate launch template,
node group, and autoscaler discovery tags may change, and there must be no Azure
provider or resource action. Apply that saved plan, deploy the candidate scale
set, and confirm one runner scales from zero onto a `c6a.8xlarge`, the node has
more than 30 allocatable CPUs, the pod is Guaranteed at 30 CPU/56 GiB, and both
ARC and the node group return to zero after the job.

Freeze one xcsh source SHA and one immutable ECR image digest. Dispatch exactly
one serial control with `file_workers=0` and one `f32-parallel` candidate with
`file_workers=20`. Promote production from its current value of 10 to
20 only when manifests and output inventory are identical, failures, OOMs,
evictions, and restarts are all zero, there is no memory or node pressure, and
both TypeScript and end-to-end critical-path durations are lower. Otherwise keep
production at 10 and roll the candidate back to 0. Record source/image identity,
run IDs, pod resources, approved quota, metrics, decision, and rollback in the
linked issue.
