#!/usr/bin/env bash
# Installs tools only inside an ephemeral GitHub-hosted Ubuntu runner.
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_OS:-} == Linux ]]
source /etc/os-release
[[ $ID == ubuntu && $VERSION_ID == 24.04 ]]
key=$(mktemp)
trap 'rm -f "$key"' EXIT
# Retry interrupted transfers too (curl exit 92 is not retried by --retry alone).
curl --fail --location --http1.1 --retry 3 --retry-all-errors --retry-delay 2 \
  --connect-timeout 30 --max-time 300 --retry-max-time 900 --proto '=https' --tlsv1.2 \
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

# Reference compilers match the published config benchmark evidence. Archives and
# SHA-256 values come from ziglang.org/download/index.json, go.dev/dl/?mode=json,
# and static.rust-lang.org/dist/channel-rust-1.99.0.toml.
case $(uname -m) in
  x86_64)
    go_arch=amd64
    zig_sha=3581863e3cbcfd0fce0efc682ce7e9e93da96668a977791d356a26d2a7e9b17a
    go_sha=7226736c2339719cda28fbf3a54d71aa63bcefe376e98cef00034268dab24840
    rustc_sha=77171ba2a0345fdf2abc4fedda55d6de078dae7a68527c28be8c77dcc9604bd5
    rust_std_sha=3e58dff2d0b72196b5ea4e90536e174d400de88564a52694686b81e091169933
    ;;
  aarch64)
    go_arch=arm64
    zig_sha=a1546d5646eb184437918d6635ca6b762a0e889eac09cef720ee7a1ed3fe7795
    go_sha=3392582988a273a87ab5043ee1b2c9c17a2c3c00580bf9326c47a2e0aaaeac92
    rustc_sha=89c0f1a3a44df63c95e5d5f2ba093d0a12c5f5f57f8635f8a7a0ce50cf86600e
    rust_std_sha=1cf7e2ef58ed1cfa6f1adea18e155cbf254c1951f39e5f5e3376879f55fd64a4
    ;;
  *) echo 'unsupported reference compiler architecture' >&2; exit 1 ;;
esac
reference_dir="$RUNNER_TEMP/unified-reference-compilers"
mkdir -p "$reference_dir"
archive_cache="${REFERENCE_ARCHIVE_CACHE:-$RUNNER_TEMP/unified-reference-archives}"
mkdir -p "$archive_cache"
source scripts/ci_reference_archives.sh
# Verify every archive before extraction; never use the runner's mutable tools.
extract_reference() {
  local url=$1 checksum=$2 archive_name=$3 destination=$4
  local archive="$archive_cache/$archive_name"
  fetch_reference_archive "$url" "$checksum" "$archive"
  mkdir -p "$destination"
  tar -xf "$archive" --strip-components=1 -C "$destination"
}
extract_reference "https://ziglang.org/download/0.17.1/zig-$(uname -m)-linux-0.17.1.tar.xz" "$zig_sha" "zig-0.17.1-$(uname -m)-$zig_sha.tar.xz" "$reference_dir/zig"
extract_reference "https://go.dev/dl/go1.27.4.linux-$go_arch.tar.gz" "$go_sha" "go1.27.4-$go_arch-$go_sha.tar.gz" "$reference_dir/go"
for component in rustc rust-std; do
  if [[ $component == rustc ]]; then checksum=$rustc_sha; else checksum=$rust_std_sha; fi
  extract_reference "https://static.rust-lang.org/dist/2026-10-01/$component-1.99.0-$(uname -m)-unknown-linux-gnu.tar.xz" "$checksum" "$component-1.99.0-$(uname -m)-$checksum.tar.xz" "$reference_dir/$component"
  "$reference_dir/$component/install.sh" --prefix="$reference_dir/rust" --disable-ldconfig
  rm -rf "$reference_dir/$component"
done
ln -sf "$reference_dir/zig/zig" "$ci_bin/zig"
ln -sf "$reference_dir/go/bin/go" "$ci_bin/go"
ln -sf "$reference_dir/rust/bin/rustc" "$ci_bin/rustc"
"$ci_bin/zig" version
"$ci_bin/go" version
"$ci_bin/rustc" --version
