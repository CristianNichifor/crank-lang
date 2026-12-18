#!/usr/bin/env bash
# Prints the versions of the tools a correctness or benchmark job on this runner
# would install and use, without installing them: the runner image, the
# Python and Node set up before this script, the pinned Wasmtime, and every
# package apt would install for ci_bootstrap.sh (plus EXTRA_PACKAGES) with the
# installed version of each one that is already there.
# scripts/ci_reuse_tested_inputs.py hashes the output into each group key.
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_OS:-} == Linux ]]
packages=(clang-22 lld-22 libclang-rt-22-dev build-essential ${EXTRA_PACKAGES:-})
echo "image ${ImageOS:-unknown} ${ImageVersion:-unknown} $(uname -m)"
echo "python $(python --version 2>&1)"
echo "node $(node --version)"
grep -i '^wasmtime' scripts/ci_requirements.txt | head -1
bash scripts/ci_llvm_repository.sh >&2
apt-get install --simulate --no-install-recommends -y "${packages[@]}" 2>/dev/null | awk '$1 == "Inst" {print "install", $2, $3}' | sort
for package in "${packages[@]}" gcc g++ make libc6-dev binutils; do
  dpkg-query -W -f='installed ${Package} ${Version}\n' "$package" 2>/dev/null || echo "installed $package none"
done
