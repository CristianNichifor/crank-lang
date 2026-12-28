#!/usr/bin/env bash
# Install the pinned native compiler releases used by the competitor ports.
set -euo pipefail

: "${RUNNER_TEMP:?RUNNER_TEMP is required}"
: "${GITHUB_ENV:?GITHUB_ENV is required}"

if [[ $(uname -sm) != "Linux x86_64" ]]; then
    echo "The pinned competitor compilers require a Linux x86-64 runner." >&2
    exit 1
fi

# glibc accounts for operating-system support for the CPU features as well.
loader=/lib64/ld-linux-x86-64.so.2
if ! "$loader" --help | grep -Eq '^ +x86-64-v3 \(supported([,)]|$)'; then
    echo "The pinned Blood compiler requires x86-64-v3 support." >&2
    exit 1
fi

runner_temp=$(realpath -- "$RUNNER_TEMP")
ports=$(mktemp -d "$runner_temp/crank-competitor-ports.XXXXXX")

# Only cache compressed releases. Each job verifies the pinned digest on
# every use and unpacks a clean compiler directory for its workload group.
source "$(dirname "${BASH_SOURCE[0]}")/ci_reference_archives.sh"
install_release() {
    local tool=$1 url=$2 sha256=$3
    local archive="$runner_temp/competitor-port-archives/$tool-$sha256.tar.gz"
    mkdir -- "$ports/$tool"
    fetch_reference_archive "$url" "$sha256" "$archive"
    tar --extract --gzip --file "$archive" --directory "$ports/$tool" --no-same-owner
}

install_release blood \
    https://github.com/anomalyco/blood/releases/download/v0.0.25/blood-0.0.25-linux-x86_64.tar.gz \
    0c5e90877eda2a174500dbe02f37b35b0c5e771a7e60919b3eb42cb517fd7e84
install_release goose \
    https://github.com/aardappel/goose/releases/download/v2026.6/goose-v2026.6-linux-x64.tar.gz \
    76a4b32b72f8af6e2dbe117a7bcb39318a95781c1f0292e27bc946a83702640b

blood="$ports/blood/blood"
goose="$ports/goose/goose-v2026.6-linux-x64/goose"
if [[ ! -x "$blood" || ! -d "${blood%/*}/std-store" || ! -d "${blood%/*}/share" ]]; then
    echo "Blood archive is missing the compiler or its runtime directories." >&2
    exit 1
fi
if [[ ! -x "$goose" || ! -d "${goose%/*}/stdlib" || ! -d "${goose%/*}/tcclib" ]]; then
    echo "Goose archive is missing the compiler or its runtime directories." >&2
    exit 1
fi

printf 'CRANK_BLOOD=%s\nCRANK_GOOSE=%s\n' "$blood" "$goose" >> "$GITHUB_ENV"
