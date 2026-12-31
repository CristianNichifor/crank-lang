#!/usr/bin/env bash
# GitHub-hosted Linux dispatch only. The caller collects the JSON artifact.
set -euo pipefail
[[ "$GITHUB_ACTIONS" == true && "$GITHUB_EVENT_NAME" == workflow_dispatch ]]
[[ "$RUNNER_OS" == Linux ]]
windows=1
shards=1
pairs=1
case "${1:-scale}" in
    scale)
        [[ "$CRANK_SCALE_RUNNER" == github-hosted && "$CRANK_SERVER_SCALE" == 1 ]]
        report="$RUNNER_TEMP/scale/report.json"
        ;;
    http)
        [[ "$CRANK_SERVICE_RUNNER" == github-hosted && "$CRANK_HTTP_OCCUPANCY" == true ]]
        report="$RUNNER_TEMP/http-occupancy/report.json"
        ;;
    readers)
        [[ "$CRANK_SERVICE_RUNNER" == github-hosted && "$CRANK_HTTP_READERS" == true ]]
        windows=${CRANK_READER_WINDOWS:-1}
        [[ "$windows" == 1 || "$windows" == 8 || "$windows" == drivers ]]
        shards=${CRANK_READER_SHARDS:-1}
        [[ "$shards" == 1 || ( "$windows" == 1 && ( "$shards" == 2 || "$shards" == 4 ) ) ]]
        pairs=${CRANK_READER_PAIRS:-1}
        [[ "$pairs" == 1 || ( "$shards" != 1 && ( "$pairs" == 2 || "$pairs" == 4 ) ) ]]
        report="$RUNNER_TEMP/http-readers/report.json"
        ;;
    *) exit 2 ;;
esac
[[ "$(id -u)" != 0 ]]
parent=$(readlink /proc/self/ns/net)
# Only system tools run with privileges. Start a private network namespace,
# bring up its loopback interface and set the inherited per-process limit.
# Drop privileges before running anything from the checkout or Python setup.
sudo -n /usr/bin/unshare --net -- /bin/sh -eu -c '
    test "$(/usr/bin/readlink /proc/self/ns/net)" != "$3"
    /usr/bin/env PATH=/usr/sbin:/usr/bin:/sbin:/bin ip link set lo up
    uid=$1 gid=$2 parent=$3 home=$4 path=$5 libs=$6 run=$9 attempt=${10}
    if [ "${11}" = http ]; then
        hard=100200
        set -- CRANK_HTTP_OCCUPANCY=true CRANK_SERVICE_RUNNER=github-hosted \
            "$7" -m tools.bench.server_http_occupancy --output "$8"
    elif [ "${11}" = readers ]; then
        hard=100200
        set -- CRANK_HTTP_READERS=true CRANK_SERVICE_RUNNER=github-hosted \
            "$7" -m tools.bench.server_http_readers --output "$8" --windows "${12}" --shards "${13}" --pairs "${14}"
    else
        hard=1000200
        set -- CRANK_SERVER_SCALE=1 CRANK_SCALE_RUNNER=github-hosted \
            "$7" -m tools.bench.server_scale --output "$8" \
            --sizes 10000 50000 100000 250000 500000 1000000
    fi
    exec /usr/bin/prlimit --nofile=65536:$hard -- /usr/bin/setpriv \
        --reuid="$uid" --regid="$gid" --clear-groups --no-new-privs \
        /usr/bin/env -i HOME="$home" PATH="$path" LD_LIBRARY_PATH="$libs" \
        CRANK_PARENT_NETNS="$parent" GITHUB_ACTIONS=true RUNNER_OS=Linux \
        GITHUB_EVENT_NAME=workflow_dispatch GITHUB_RUN_ID="$run" GITHUB_RUN_ATTEMPT="$attempt" PYTHONUNBUFFERED=1 \
        "$@"
' scale "$(id -u)" "$(id -g)" "$parent" "$HOME" "$PATH" "${LD_LIBRARY_PATH:-}" \
    "$(command -v python)" "$report" "$GITHUB_RUN_ID" "$GITHUB_RUN_ATTEMPT" "${1:-scale}" "$windows" "$shards" "$pairs"
