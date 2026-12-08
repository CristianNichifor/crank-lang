#!/usr/bin/env bash
# Fetch immutable compiler archives into a workflow cache after verifying them.
fetch_reference_archive() {
  local url=$1 checksum=$2 archive=$3 temporary
  mkdir -p "$(dirname "$archive")"
  if [[ -f "$archive" && -s "$archive" ]]; then
    if printf '%s  %s\n' "$checksum" "$archive" | sha256sum --check --status; then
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
  if [[ ! -s "$temporary" ]] || ! printf '%s  %s\n' "$checksum" "$temporary" \
      | sha256sum --check --status; then
    printf 'Downloaded reference archive failed SHA-256 verification: %s\n' "$url" >&2
    rm -f "$temporary"
    return 1
  fi
  mv "$temporary" "$archive"
}
