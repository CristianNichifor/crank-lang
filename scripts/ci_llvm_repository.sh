#!/usr/bin/env bash
# Adds LLVM's signed apt repository and refreshes the package lists; shared by
# ci_bootstrap.sh and ci_tool_versions.sh. Only inside a GitHub-hosted Ubuntu 24.04 runner.
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_OS:-} == Linux ]]
source /etc/os-release
[[ $ID == ubuntu && $VERSION_ID == 24.04 ]]
key=$(mktemp)
trap 'rm -f "$key"' EXIT
# Use curl backoff so a brief outage does not exhaust every retry in six seconds.
# Retry interrupted transfers too (curl exit 92 is not retried by --retry alone).
curl --fail --location --http1.1 --retry 7 --retry-all-errors \
  --connect-timeout 30 --max-time 300 --retry-max-time 900 --proto '=https' --tlsv1.2 \
  https://apt.llvm.org/llvm-snapshot.gpg.key --output "$key"
fingerprint=$(gpg --batch --show-keys --with-colons "$key" | awk -F: '$1 == "fpr" {print $10; exit}')
[[ $fingerprint == 6084F3CF814B57C1CF12EFD515CF4D18AF4F7421 ]]
sudo install -m 644 "$key" /usr/share/keyrings/unified-llvm.asc
printf '%s\n' 'deb [signed-by=/usr/share/keyrings/unified-llvm.asc] https://apt.llvm.org/noble/ llvm-toolchain-noble-22 main' \
  | sudo tee /etc/apt/sources.list.d/unified-llvm.list >/dev/null
bash scripts/ci_apt_update.sh
