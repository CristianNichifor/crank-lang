#!/usr/bin/env bash
# Fetch immutable compiler archives into a workflow cache after verifying them.
verify_reference_archive() {
  # The workflow has Python on every runner. Hash bytes directly so path
  # characters are never interpreted as checksum-list syntax.
  python3 - "$1" "$2" <<'PYTHON'
import hashlib
import sys

checksum, archive = sys.argv[1:]
try:
    with open(archive, "rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
except OSError:
    sys.exit(1)
sys.exit(0 if digest == checksum.lower() else 1)
PYTHON
}

fetch_reference_archive() {
  local url=$1 checksum=$2 archive=$3 temporary
  mkdir -p "$(dirname "$archive")"
  if [[ -f "$archive" && -s "$archive" ]]; then
    if verify_reference_archive "$checksum" "$archive"; then
      printf 'Using SHA-256 verified reference archive cache: %s\n' "$(basename "$archive")" >&2
      return 0
    fi
    printf 'Discarding invalid reference archive cache entry: %s\n' "$(basename "$archive")" >&2
    rm -f "$archive"
  fi

  temporary=$(mktemp "${archive}.download.XXXXXX")
  if ! curl --fail --location --http1.1 --retry 3 --retry-all-errors --retry-delay 2 \
      --connect-timeout 30 --max-time 300 --retry-max-time 900 \
      --proto '=https' --tlsv1.2 "$url" --output "$temporary"; then
    rm -f "$temporary"
    return 1
  fi
  if [[ ! -s "$temporary" ]] || ! verify_reference_archive "$checksum" "$temporary"; then
    printf 'Downloaded reference archive failed SHA-256 verification: %s\n' "$url" >&2
    rm -f "$temporary"
    return 1
  fi
  mv "$temporary" "$archive"
}
