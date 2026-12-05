#!/usr/bin/env bash
# Installs tools only inside an ephemeral GitHub-hosted Ubuntu runner.
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_OS:-} == Linux ]]
source /etc/os-release
[[ $ID == ubuntu && $VERSION_ID == 24.04 ]]
key=$(mktemp)
trap 'rm -f "$key"' EXIT
curl --fail --location --proto '=https' --tlsv1.2 \
  https://apt.llvm.org/llvm-snapshot.gpg.key --output "$key"
fingerprint=$(gpg --batch --show-keys --with-colons "$key" | awk -F: '$1 == "fpr" {print $10; exit}')
[[ $fingerprint == 6084F3CF814B57C1CF12EFD515CF4D18AF4F7421 ]]
sudo install -m 644 "$key" /usr/share/keyrings/unified-llvm.asc
printf '%s\n' 'deb [signed-by=/usr/share/keyrings/unified-llvm.asc] https://apt.llvm.org/noble/ llvm-toolchain-noble-22 main' \
  | sudo tee /etc/apt/sources.list.d/unified-llvm.list >/dev/null
sudo apt-get -o Acquire::Retries=3 update
sudo apt-get install --no-install-recommends -y clang-22 lld-22 libclang-rt-22-dev build-essential
ci_bin="$RUNNER_TEMP/unified-ci-bin"
mkdir -p "$ci_bin"
ln -sf /usr/bin/clang-22 "$ci_bin/clang"
ln -sf /usr/bin/wasm-ld-22 "$ci_bin/wasm-ld"
ln -sf /usr/bin/ld.lld-22 "$ci_bin/ld.lld"
printf '%s\n' "$ci_bin" >> "$GITHUB_PATH"
/usr/bin/wasm-ld-22 --help | grep -- '--no-growable-memory' >/dev/null
