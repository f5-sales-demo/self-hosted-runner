#!/usr/bin/env bash
set -euo pipefail

version=$(cat "$1")
lock=$2
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
npm_version=$(jq -er .npm "$lock")
case "$(uname -m)" in
  x86_64) arch=x64 ;;
  aarch64) arch=arm64 ;;
  *) echo "Unsupported runner architecture: $(uname -m)" >&2; exit 1 ;;
esac

asset="node-v$version-linux-$arch.tar.xz"
digest=$(jq -er --arg arch "$arch" '.sha256[$arch]' "$lock")
[[ "$digest" =~ ^[0-9a-f]{64}$ ]]

scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
  --connect-timeout 20 --max-time 180 --retry 3 --retry-all-errors \
  --output "$scratch/$asset" "https://nodejs.org/dist/v$version/$asset"
printf '%s  %s\n' "$digest" "$scratch/$asset" | sha256sum --check --strict
tar --extract --xz --file "$scratch/$asset" --directory /opt

prefix="/opt/${asset%.tar.xz}"
cache="/opt/hostedtoolcache/node/$version"
test "$("$prefix/bin/node" --version)" = "v$version"
test "$("$prefix/bin/node" "$prefix/bin/npm" --version)" = "$npm_version"
install -d "$cache"
ln -s "$prefix" "$cache/$arch"
touch "$cache/$arch.complete"
for executable in node npm npx; do
  ln -s "$prefix/bin/$executable" "/usr/local/bin/$executable"
done
