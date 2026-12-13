#!/usr/bin/env bash
# Updates the package lists of an ephemeral GitHub-hosted Ubuntu runner.
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_OS:-} == Linux ]]
# The runner image lists a Microsoft repository. CI installs nothing from it, and
# an error of that server would fail the update.
for list in /etc/apt/sources.list.d/*; do
  if [[ -f $list ]] && grep -q 'packages\.microsoft\.com' "$list"; then sudo rm -f "$list"; fi
done
sudo apt-get -o Acquire::Retries=3 update
