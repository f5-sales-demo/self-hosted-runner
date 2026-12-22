#!/usr/bin/env bash
set -euo pipefail

(($# > 0)) || {
  echo "usage: scripts/validate-arc.sh <repository-config> [...]" >&2
  exit 2
}
repo_root=$(git rev-parse --show-toplevel)
cd "$repo_root"
export HELM_PLUGINS="$repo_root/arc/helm-plugins"
command -v helm >/dev/null
test "$(helm version --short)" = "v4.3.2+g8346aaa"
python3 scripts/arc-config.py --validate-set "$@" >/dev/null

chart_version=0.15.1
controller_chart_digest=sha256:c2497a6dedaaa723322abfe9ea2f5a81b9b8fbb90b38e45d7835b6c7629a3aae
scale_set_chart_digest=sha256:2ae7e43db61047aa3c4182e73c8f58ace35e796fa07d41b64fb3c39e81e1f365
runner_image=ghcr.io/f5-sales-demo/self-hosted-runner@sha256:0000000000000000000000000000000000000000000000000000000000000000
seed_image=ghcr.io/f5-sales-demo/self-hosted-runner@sha256:2222222222222222222222222222222222222222222222222222222222222222
dind_image=$(jq -er '.base_images.docker_dind' catalog/tool-catalog.json)
[[ "$dind_image" =~ ^docker\.io/library/docker@sha256:[0-9a-f]{64}$ ]]
renovate_image=f5salesdemoarcca.azurecr.io/renovate@sha256:1111111111111111111111111111111111111111111111111111111111111111

tmpdir=$(mktemp -d)
trap 'rm -rf -- "$tmpdir"' EXIT
export HELM_REGISTRY_CONFIG="$tmpdir/helm-registry.json"
printf '{}\n' >"$HELM_REGISTRY_CONFIG"
chmod 0600 "$HELM_REGISTRY_CONFIG"
scripts/arc-registry-context.sh "$HELM_REGISTRY_CONFIG"

pull_chart() {
  local chart=$1 expected=$2 output actual
  output=$(helm pull "oci://ghcr.io/actions/actions-runner-controller-charts/$chart" \
    --version "$chart_version" --destination "$tmpdir" 2>&1)
  actual=$(sed -n 's/^Digest: //p' <<<"$output")
  if [[ "$actual" != "$expected" ]]; then
    echo "unexpected $chart digest: $actual" >&2
    return 1
  fi
}

pull_chart gha-runner-scale-set-controller "$controller_chart_digest"
pull_chart gha-runner-scale-set "$scale_set_chart_digest"
controller_chart="$tmpdir/gha-runner-scale-set-controller-$chart_version.tgz"
scale_set_chart="$tmpdir/gha-runner-scale-set-$chart_version.tgz"
helm lint "$controller_chart" -f arc/controller-values.yaml >/dev/null
helm template arc "$controller_chart" \
  --namespace arc-systems \
  -f arc/controller-values.yaml \
  --post-renderer arc-controller-image >"$tmpdir/controller.yaml"
grep -Fq 'ghcr.io/actions/gha-runner-scale-set-controller@sha256:4b51a20db717b194e2f3fa96cfe2ddcb21602811f79053c75fd1a383517b9f90' "$tmpdir/controller.yaml"

for profile in socketless compute-candidate container-build; do
  prepull_args=(
    --namespace arc-runner-cache
    --set-string "profile=$profile"
    --set-string "image=$runner_image"
    --set-string "seedImage="
    --set-string 'imagePullSecrets[0]=ghcr-pull'
    --set-string "nodeProfiles[0]=$profile"
  )
  if [[ "$profile" == socketless ]]; then
    prepull_args+=(--set-string "nodeProfiles[1]=compute")
    prepull_args+=(--set-string "renovateImage=$renovate_image")
  elif [[ "$profile" == compute-candidate ]]; then
    prepull_args+=(--set-string "nodeProfiles[0]=compute-16-vcpu-candidate")
    prepull_args+=(--set-string "nodeProfiles[1]=compute-32-vcpu-density-candidate")
  elif [[ "$profile" == container-build ]]; then
    prepull_args+=(--set-string "additionalImages[0]=$dind_image")
    prepull_args+=(--set-string "seedImage=$seed_image")
  fi
  helm lint arc/prepull "${prepull_args[@]}" >/dev/null
  helm template "runner-image-cache-$profile" arc/prepull "${prepull_args[@]}" >"$tmpdir/prepull-$profile.yaml"
  grep -Fq 'namespace: arc-runner-cache' "$tmpdir/prepull-$profile.yaml"
  grep -Fq "name: runner-image-prepull-$profile" "$tmpdir/prepull-$profile.yaml"
  grep -Fq 'name: "ghcr-pull"' "$tmpdir/prepull-$profile.yaml"
  if [[ "$profile" == socketless ]]; then
    grep -Fq "$renovate_image" "$tmpdir/prepull-$profile.yaml"
    grep -Fq 'name: pull-renovate' "$tmpdir/prepull-$profile.yaml"
  elif [[ "$profile" == container-build ]]; then
    grep -Fq "$seed_image" "$tmpdir/prepull-$profile.yaml"
    grep -Fq 'name: pull-super-linter-seed' "$tmpdir/prepull-$profile.yaml"
  fi
done

for config in "$@"; do
  config_json=$(python3 scripts/arc-config.py "$config")
  github_url=$(jq -er .repository <<<"$config_json")
  repository_name=${github_url##*/}
  while IFS= read -r spec; do
    profile=$(jq -er .profile <<<"$spec")
    namespace=$(jq -er .namespace <<<"$spec")
    release=$(jq -er .release <<<"$spec")
    scale_set_name=$(jq -er .runner_scale_set_name <<<"$spec")
    values=$(jq -er .values <<<"$spec")
    min_runners=$(jq -er .min_runners <<<"$spec")
    max_runners=$(jq -er .max_runners <<<"$spec")
    rendered_values="$tmpdir/$repository_name-$profile-values.yaml"
    rendered_manifest="$tmpdir/$repository_name-$profile.yaml"
    sed -e "s|RUNNER_IMAGE_REQUIRED|$runner_image|g" -e "s|SUPER_LINTER_SEED_IMAGE_REQUIRED|$seed_image|g" "$values" >"$rendered_values"
    helm lint "$scale_set_chart" \
      -f "$rendered_values" \
      --set-string githubConfigUrl="$github_url" \
      --set-string runnerScaleSetName="$scale_set_name" \
      --set minRunners="$min_runners" \
      --set maxRunners="$max_runners" >/dev/null
    helm template "$release" "$scale_set_chart" \
      --namespace "$namespace" \
      -f "$rendered_values" \
      --set-string githubConfigUrl="$github_url" \
      --set-string runnerScaleSetName="$scale_set_name" \
      --set minRunners="$min_runners" \
      --set maxRunners="$max_runners" >"$rendered_manifest"
    if grep -Eq '(RUNNER_IMAGE_REQUIRED|SUPER_LINTER_SEED_IMAGE_REQUIRED)' "$rendered_manifest"; then
      echo "$config $profile retained an immutable image placeholder" >&2
      exit 1
    fi
    grep -Fq "$github_url" "$rendered_manifest"
    grep -Fq "$scale_set_name" "$rendered_manifest"
    node_profile=$profile
    [[ "$profile" != terraform ]] || node_profile=socketless
    [[ "$profile" != compute-toolchain-canary ]] || node_profile=compute
    grep -Fq "runner-profile: $node_profile" "$rendered_manifest"
    grep -Fq 'name: RUNNER_PROFILE' "$rendered_manifest"
    grep -Fq 'name: RUNNER_IMAGE_DIGEST' "$rendered_manifest"
    grep -Fq 'name: ghcr-pull' "$rendered_manifest"
    if [[ "$profile" != container-build ]]; then
      if grep -Fq 'privileged: true' "$rendered_manifest"; then
        echo "$config socketless rendered a privileged container" >&2
        exit 1
      fi
      if grep -Fq 'DOCKER_HOST' "$rendered_manifest"; then
        echo "$config socketless rendered Docker access" >&2
        exit 1
      fi
    else
      grep -Fq "$dind_image" "$rendered_manifest"
      if [[ "$repository_name" != gitops ]]; then
        grep -Fq "$seed_image" "$rendered_manifest"
      fi
      grep -Fq 'privileged: true' "$rendered_manifest"
      grep -Fq 'DOCKER_HOST' "$rendered_manifest"
      dind_line=$(grep -n -m1 -- 'name: dind$' "$rendered_manifest" | cut -d: -f1 || true)
      seed_line=$(grep -n -m1 -- 'name: load-super-linter-seed$' "$rendered_manifest" | cut -d: -f1 || true)
      if [[ "$repository_name" == gitops ]]; then
        [[ -n "$dind_line" && -z "$seed_line" ]]
      elif [[ -z "$dind_line" || -z "$seed_line" ]]; then
        echo "$config $profile did not render the dind and seed-loader init containers" >&2
        exit 1
      fi
      if [[ "$repository_name" != gitops ]] && ((dind_line >= seed_line)); then
        echo "$config $profile rendered the seed loader before the restartable dind init container" >&2
        exit 1
      fi
      grep -Fq 'sizeLimit: 100Gi' "$rendered_manifest"
    fi

  done < <(jq -c '.scale_sets[]' <<<"$config_json")
done

# The ARM64 scale set is opt-in and has its own image and node group.
arm64_values="$tmpdir/xcsh-container-build-arm64-values.yaml"
arm64_manifest="$tmpdir/xcsh-container-build-arm64.yaml"
sed "s|ARM64_RUNNER_IMAGE_REQUIRED|$runner_image|g" arc/container-build-arm64-values.yaml >"$arm64_values"
helm lint "$scale_set_chart" -f "$arm64_values" >/dev/null
helm template xcsh-container-build-arm64 "$scale_set_chart" \
  --namespace arc-runners-xcsh-container-build-arm64 -f "$arm64_values" >"$arm64_manifest"
grep -Fq 'githubConfigUrl: https://github.com/f5-sales-demo/xcsh' "$arm64_manifest"
grep -Fq 'kubernetes.io/arch: arm64' "$arm64_manifest"
grep -Fq 'runner-profile: container-build-arm64' "$arm64_manifest"
arm64_maximum=$(jq -er '.capacity.aws_arm64_container_build_maximum' terraform/runner-pools.json)
grep -Eq "^  maxRunners: ${arm64_maximum}$" "$arm64_manifest"
grep -Fq 'name: listener' "$arm64_manifest"
grep -Eq '^ +subPath: home$' "$arm64_manifest"
grep -Fq 'subPath: home/_tmp' "$arm64_manifest"
grep -Fq 'value: /home/runner/_work/_tool' "$arm64_manifest"
grep -Fq '/usr/local/libexec/prepare-runner-tool-cache' "$arm64_manifest"
test "$(grep -Fc "$runner_image" "$arm64_manifest")" -eq 2
