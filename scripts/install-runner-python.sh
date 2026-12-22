#!/usr/bin/env bash
set -euo pipefail

version=$(cat "$1")
lock=$2
[[ "$version" =~ ^3\.[0-9]+\.[0-9]+$ ]]
release=$(jq -er '.release' "$lock")
[[ "$release" =~ ^[0-9]{8}$ ]]
machine=$(uname -m)
case "$machine" in
  x86_64) arch=x64 ;;
  aarch64) arch=arm64 ;;
  *) echo "Unsupported runner architecture: $machine" >&2; exit 1 ;;
esac
sha256=$(jq -er --arg machine "$machine" '.sha256[$machine]' "$lock")
[[ "$sha256" =~ ^[0-9a-f]{64}$ ]]
asset="cpython-$version%2B$release-$machine-unknown-linux-gnu-install_only_stripped.tar.gz"
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
curl --silent --show-error --fail --location --proto '=https' --proto-redir '=https' --tlsv1.2 \
  --connect-timeout 20 --max-time 180 --retry 3 --retry-all-errors \
  --output "$scratch/$asset" "https://github.com/astral-sh/python-build-standalone/releases/download/$release/$asset"
printf '%s  %s\n' "$sha256" "$scratch/$asset" | sha256sum --check --strict

prefix="/opt/python-$version"
install -d "$prefix"
tar -xzf "$scratch/$asset" --strip-components=1 -C "$prefix"
"$prefix/bin/python" -c 'import platform, sys; assert platform.python_implementation() == "CPython"; assert platform.python_version() == sys.argv[1] and sys.version_info.releaselevel == "final"' "$version"
"$prefix/bin/python" -m ensurepip --default-pip
"$prefix/bin/python" -m pip --disable-pip-version-check install --no-cache-dir --require-hashes --only-binary=:all: -r "$3"
"$prefix/bin/python" -c 'import keyring, yaml; print("PyYAML", yaml.__version__)'

cache="/opt/hostedtoolcache/Python/$version"
install -d "$cache"
ln -s "$prefix" "$cache/$arch"
touch "$cache/$arch.complete"
for executable in python python3 pip pip3; do
  ln -s "$prefix/bin/$executable" "/usr/local/bin/$executable"
done
