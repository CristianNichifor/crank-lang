#!/usr/bin/env bash
# Writes docs-only=true to $GITHUB_OUTPUT when a pull request changes only
# documentation, so required jobs can report success without the heavy steps.
# Anything else (pushes, dispatches, an unexpected checkout shape) writes false
# and the full workflow runs. Needs a checkout of the pull-request merge commit
# with at least its first parent (fetch-depth: 2).
#
# SPEC.md counts as documentation: only its examples are read, and the job that
# runs this script runs them (crank test --docs).
set -euo pipefail

docs_only=false
if [[ ${GITHUB_EVENT_NAME:-} == pull_request ]] && git rev-parse -q --verify 'HEAD^2' >/dev/null; then
  changed=$(git diff --name-only 'HEAD^1' HEAD)
  if [[ -n $changed ]]; then
    docs_only=true
    while IFS= read -r path; do
      case $path in
        docs/* | *.md | LICENSE | LICENSE.* | .github/ISSUE_TEMPLATE/* | .github/PULL_REQUEST_TEMPLATE*) ;;
        *) docs_only=false; break ;;
      esac
    done <<< "$changed"
    printf 'changed paths:\n%s\n' "$changed"
  fi
fi
echo "docs-only=$docs_only"
echo "docs-only=$docs_only" >> "${GITHUB_OUTPUT:-/dev/null}"
