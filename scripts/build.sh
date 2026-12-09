#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Installs llama-server from the latest release of the model's source (LLAMA_SOURCE: mainline,
# unsloth, prism; models/trees/) into LLAMA_DIR, one install per source, patch set and backend.
# Without patches it unpacks the release's own binaries, checked against GitHub's sha256; with the
# model's PATCH_DIR it builds the release's source with them (CUDA or Vulkan, BACKEND). A release the
# patches refuse keeps the build there is, or falls back to PATCH_BASE when there is none. An
# install is kept until UPDATE=1 asks for the latest release; FORCE=1 reinstalls the same one.
# Writes build/.las-build, the record of what is installed that the bench keys its results by.
# See docs/setup.md#engines.
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

patches=()
[[ -n "$PATCH_DIR" ]] && mapfile -t patches < <(ls "$ROOT/$PATCH_DIR"/*.patch 2>/dev/null | sort)
patch_sum=none
((${#patches[@]})) && patch_sum="$(cat "${patches[@]}" | sha256sum | cut -c1-12)"
kind=release
((${#patches[@]})) && kind=source

stamp="$LLAMA_DIR/build/.las-build"
stamp_var() { [[ -f "$stamp" ]] && sed -n "s/^$1=//p" "$stamp" || true; }
have_tag="$(stamp_var tag)"
installed=false
[[ -x "$LLAMA_SERVER" && -n "$have_tag" && "$(stamp_var patches)" == "$patch_sum" ]] && installed=true
if $installed && [[ -z "${UPDATE:-}${FORCE:-}" ]]; then
  log "llama-server $LLAMA_SOURCE $have_tag ($BACKEND) installed - UPDATE=1 ./install.sh build for the latest release"
  exit 0
fi

sm="${CUDA_ARCH:-}"
[[ -n "$sm" ]] || sm="$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null | head -1 | tr -d '.')" || true

log "looking up the latest release of $LLAMA_REPO"
# $1 prebuilt or source, $2 a tag or the newest; sets tag, url, sha.
resolve() {
  local out
  out="$(CUDA_SM="$sm" LLAMA_REPO="$LLAMA_REPO" LLAMA_TAG_RE="$LLAMA_TAG_RE" BACKEND="$BACKEND" \
    LLAMA_ASSET_CUDA="$LLAMA_ASSET_CUDA" LLAMA_ASSET_VULKAN="$LLAMA_ASSET_VULKAN" \
    LLAMA_ASSET_SOURCE="${LLAMA_ASSET_SOURCE:-}" python3 "$ROOT/scripts/engine_release.py" "$@")" \
    || die "could not resolve a release of $LLAMA_REPO - check the network, or set GITHUB_TOKEN when the API's rate limit is hit"
  IFS=$'\t' read -r tag url sha <<<"$out"
}
resolve "$([[ $kind == release ]] && echo prebuilt || echo source)"
if $installed && [[ -z "${FORCE:-}" && "$tag" == "$have_tag" ]]; then
  log "llama-server $LLAMA_SOURCE $tag ($BACKEND) is the latest release"
  exit 0
fi

mkdir -p "$LLAMA_DIR/build"
# What is installed, the bench's record of the engine; config names a configuration update re-runs with.
write_stamp() {
  printf 'source=%s\ntag=%s\nkind=%s\nbackend=%s\npatches=%s\nconfig=%s\n' \
    "$LLAMA_SOURCE" "$1" "$kind" "$BACKEND" "$patch_sum" "$CONFIG" > "$stamp"
}

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
# The release asset at url, checked against sha and unpacked into $1.
fetch_tarball() {
  log "fetching ${url##*/}"
  curl -fL --retry 3 --progress-bar -o "$tmp/a.tar.gz" "$url" || die "could not download $url"
  local have; have="$(sha256sum "$tmp/a.tar.gz" | cut -d' ' -f1)"
  [[ "$have" == "$sha" ]] || die "${url##*/} has sha256 $have, GitHub states $sha - not unpacking it"
  rm -rf "$1"; mkdir -p "$1"
  tar xzf "$tmp/a.tar.gz" -C "$1"
  rm -f "$tmp/a.tar.gz"
}

if [[ $kind == release ]]; then
  # The archive is unpacked beside the old binaries and swapped in whole, so an interrupted update
  # leaves the old install running.
  fetch_tarball "$tmp/x"
  bin="$(dirname "$(find "$tmp/x" -name llama-server -type f | head -1)")"
  [[ -x "$bin/llama-server" ]] || die "${url##*/} holds no llama-server"
  "$bin/llama-server" --version >/dev/null 2>&1 \
    || die "the release's llama-server does not start here: $("$bin/llama-server" --version 2>&1 | head -1) - a CUDA build needs the CUDA 12 runtime (./install.sh deps, docs/setup.md#engines)"
  rm -rf "$LLAMA_DIR/build/bin.old"
  [[ -d "$LLAMA_DIR/build/bin" ]] && mv "$LLAMA_DIR/build/bin" "$LLAMA_DIR/build/bin.old"
  mv "$bin" "$LLAMA_DIR/build/bin"
  rm -rf "$LLAMA_DIR/build/bin.old"
  write_stamp "$tag"
  "$LLAMA_SERVER" --version 2>&1 | head -1
  exit 0
fi

case "$BACKEND" in
  cuda)   has nvcc  || die "nvcc not found - run ./install.sh deps, or install CUDA >= 12.4 yourself (docs/setup.md#toolchain)" ;;
  vulkan) has glslc || die "glslc not found - run ./install.sh deps, or install the Vulkan SDK yourself (docs/setup.md#toolchain)" ;;
esac

# The clean source of `tag` (resolved: a tarball where url is set, else the git tag) in src, every
# patch checked; returns 1 when one does not apply.
src="$LLAMA_DIR/src"
checkout() {
  if [[ -n "$url" ]]; then
    fetch_tarball "$tmp/src"
    rm -rf "$src"
    mv "$(find "$tmp/src" -mindepth 1 -maxdepth 1 -type d | head -1)" "$src"
  else
    log "fetching $LLAMA_REPO at $tag"
    mkdir -p "$src"
    [[ -d "$src/.git" ]] || { git -C "$src" init -q; git -C "$src" remote add origin "https://github.com/$LLAMA_REPO"; }
    git -C "$src" fetch -q --depth 1 origin "refs/tags/$tag" || die "could not fetch $tag from $LLAMA_REPO"
    git -C "$src" checkout -q --force FETCH_HEAD
    git -C "$src" clean -qfdx
  fi
  local p
  for p in "${patches[@]}"; do git -C "$src" apply --check "$p" 2>/dev/null || return 1; done
}
if ! checkout; then
  if $installed; then
    warn "$PATCH_DIR does not apply to $tag - keeping $have_tag; rebase the patches to move on (docs/setup.md#engines)"
    exit 0
  fi
  [[ -n "$PATCH_BASE" && "$tag" != "$PATCH_BASE" ]] \
    || die "$PATCH_DIR does not apply to $tag and there is no PATCH_BASE to fall back to - rebase the patches"
  warn "$PATCH_DIR does not apply to $tag - building $PATCH_BASE, the release it was written against"
  resolve source "$PATCH_BASE"
  checkout || die "$PATCH_DIR does not apply to its PATCH_BASE $tag either - rebase the patches"
fi
for p in "${patches[@]}"; do
  log "applying $PATCH_DIR/$(basename "$p")"
  git -C "$src" apply "$p"
done

launchers=()
has ccache && launchers=(-DCMAKE_CXX_COMPILER_LAUNCHER=ccache -DCMAKE_C_COMPILER_LAUNCHER=ccache)

# The shallow fetch counts one commit, so the build number comes from the tag: the web UI is fetched by it.
build_no="$(grep -o 'b[0-9]\+' <<<"$tag" | head -1)"
export HF_UI_VERSION="$build_no"
backend_flags=(-DLLAMA_BUILD_NUMBER="${build_no#b}")
[[ -n "$LLAMA_CMAKE_ARGS" ]] && read -ra extra <<<"$LLAMA_CMAKE_ARGS" && backend_flags+=("${extra[@]}")
case "$BACKEND" in
  cuda)
    arch="$sm"
    [[ "$arch" =~ ^[0-9]+$ ]] || arch=native

    # nvcc before 12.8 does not know Blackwell (sm_120, RTX 50xx) and fails mid-build
    nvcc_ver="$(nvcc_version)"
    if [[ "$arch" =~ ^[0-9]+$ ]] && ((arch >= 100)) && ! version_ge "$nvcc_ver" 12.8; then
      die "GPU arch sm_$arch needs CUDA >= 12.8, found nvcc $nvcc_ver - see docs/setup.md#toolchain"
    fi

    has ccache && launchers+=(-DCMAKE_CUDA_COMPILER_LAUNCHER=ccache)
    if has g++-13; then
      export CC=gcc-13 CXX=g++-13
      backend_flags+=(-DCMAKE_CUDA_HOST_COMPILER="$(command -v g++-13)")
    fi
    backend_flags+=(-DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES="$arch" -DGGML_CUDA_FA_ALL_QUANTS=ON)
    log "configuring $tag (CUDA arch $arch)"
    ;;
  vulkan)
    # The Vulkan flash attention takes mixed KV types as is; the shaders are compiled by glslc
    # at build time (vulkan-shaders-gen), which is where the patches from patches/vulkan land.
    backend_flags+=(-DGGML_VULKAN=ON)
    log "configuring $tag (Vulkan)"
    ;;
esac

cmake -S "$src" -B "$LLAMA_DIR/build" \
  -DCMAKE_BUILD_TYPE=Release \
  "${backend_flags[@]}" \
  -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=ON -DLLAMA_CURL=OFF \
  "${launchers[@]}" \
  >/dev/null

# One Vulkan shader unit (mul_mm.comp.cpp) peaks at 4.4 GB and the whole -j8 build at 5.7 GB,
# so on a machine with fewer GB than cores x 2 the default -j nproc is what runs it out of
# memory. Measured in docs/setup.md#ram-and-build-memory.
jobs="$BUILD_JOBS"
if [[ -z "$jobs" ]]; then
  cores="$(nproc)"
  avail_mb="$(awk '/^MemAvailable:/ { print int($2 / 1024) }' /proc/meminfo)"
  by_mem=$(( avail_mb / 2048 ))
  (( by_mem < 1 )) && by_mem=1
  jobs=$(( by_mem < cores ? by_mem : cores ))
  (( jobs < cores )) && warn "only ${avail_mb} MB free - building with -j$jobs instead of -j$cores"
fi

case "$BACKEND" in
  cuda)   est="10-30 minutes, and nvcc is quiet for long stretches" ;;
  vulkan) est="the shaders alone are ~4 minutes; the whole build 10-20" ;;
esac
log "building llama-server with -j$jobs ($est)"
nice -n "${NICE:-10}" cmake --build "$LLAMA_DIR/build" --target llama-server -j "$jobs"

write_stamp "$tag"
"$LLAMA_SERVER" --version 2>&1 | head -1
