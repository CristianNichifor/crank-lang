#!/usr/bin/env bash
# GitHub-hosted Linux dispatch only. The caller collects the JSON artifact.
set -euo pipefail
[[ "$GITHUB_ACTIONS" == true && "$GITHUB_EVENT_NAME" == workflow_dispatch ]]
[[ "$RUNNER_OS" == Linux && "$CRANK_SCALE_RUNNER" == github-hosted && "$CRANK_SERVER_SCALE" == 1 ]]
[[ "$(id -u)" != 0 ]]
parent=$(readlink /proc/self/ns/net)
# Only system tools run with privileges. Start a private network namespace,
# bring up its loopback interface and set the inherited per-process limit.
# Drop privileges before running anything from the checkout or Python setup.
sudo -n /usr/bin/unshare --net -- /bin/sh -eu -c '
    test "$(/usr/bin/readlink /proc/self/ns/net)" != "$3"
    /usr/bin/env PATH=/usr/sbin:/usr/bin:/sbin:/bin ip link set lo up
    exec /usr/bin/prlimit --nofile=65536:1000200 -- /usr/bin/setpriv \
        --reuid="$1" --regid="$2" --clear-groups --no-new-privs \
        /usr/bin/env -i HOME="$4" PATH="$5" LD_LIBRARY_PATH="$6" \
        CRANK_PARENT_NETNS="$3" CRANK_SCALE_RUNNER=github-hosted \
        CRANK_SERVER_SCALE=1 GITHUB_ACTIONS=true RUNNER_OS=Linux \
        GITHUB_EVENT_NAME=workflow_dispatch GITHUB_RUN_ID="$9" GITHUB_RUN_ATTEMPT="${10}" PYTHONUNBUFFERED=1 \
        "$7" -m tools.bench.server_scale --output "$8" \
        --sizes 10000 50000 100000 250000 500000 1000000
' scale "$(id -u)" "$(id -g)" "$parent" "$HOME" "$PATH" "${LD_LIBRARY_PATH:-}" \
    "$(command -v python)" "$RUNNER_TEMP/scale/report.json" "$GITHUB_RUN_ID" "$GITHUB_RUN_ATTEMPT"
