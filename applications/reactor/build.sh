#!/usr/bin/env bash
set -euo pipefail
out=$(realpath -m "${1:-outputs/reactor}")
cd "$(dirname "$0")"
mkdir -p "$out"
../../crank build worker.crk --native-artifact static --release --verify-ir -o "$out/crank"
(cd service && go build -mod=readonly -buildmode=c-archive -o "$out/service.a" .)
"${CC:-cc}" -std=c11 -O2 -Wall -Wextra -Werror -pthread -I"$out" -I"$out/crank" \
    server.c adapter.c "$out/crank/libmodule.a" "$out/service.a" -lm -ldl -o "$out/server"
