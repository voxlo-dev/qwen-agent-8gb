#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# A release of a llama.cpp source (models/trees/*.env) for scripts/build.sh, from GitHub's release
# API, stdlib only: `prebuilt` or `source`, the newest release or the tag given. Prints one line,
# tab-separated: the tag, then the asset's URL and sha256 - the binaries for the backend, or the
# source tarball where the tag's commit is not the release's source (LLAMA_ASSET_SOURCE); a source
# fetched by git tag prints the tag alone. Needs LLAMA_REPO, LLAMA_TAG_RE, BACKEND, the
# LLAMA_ASSET_* patterns ({tag} filled in; `unsloth-manifest` picks Unsloth's CUDA bundle for
# CUDA_SM); GITHUB_TOKEN raises the API's rate limit. See docs/setup.md#engines.
import json, os, re, sys, urllib.request

API = "https://api.github.com/repos"


def get(url):
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "las-build"})
    if os.environ.get("GITHUB_TOKEN"):
        req.add_header("Authorization", f"Bearer {os.environ['GITHUB_TOKEN']}")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def unsloth_asset(release, sm):
    """Unsloth's CUDA 12 bundle covering `sm`: the highest-ranked of its manifest, portable last."""
    url = next(a["browser_download_url"] for a in release["assets"] if a["name"] == "llama-prebuilt-manifest.json")
    fits = [a for a in get(url)["artifacts"] if a.get("install_kind") == "linux-cuda"
            and a.get("runtime_line") == "cuda12" and str(sm) in a.get("supported_sms", [])]
    fits.sort(key=lambda a: (a.get("coverage_class") != "portable", a.get("rank", 0)))
    return fits[-1]["asset_name"] if fits else None


def main():
    e = os.environ
    repo, tag_re, backend = e["LLAMA_REPO"], re.compile(e["LLAMA_TAG_RE"]), e["BACKEND"]
    if len(sys.argv) not in (2, 3) or sys.argv[1] not in ("prebuilt", "source"):
        sys.exit("usage: engine_release.py prebuilt|source [TAG]")
    prebuilt, want = sys.argv[1] == "prebuilt", sys.argv[2] if len(sys.argv) == 3 else None
    pattern = e.get(f"LLAMA_ASSET_{backend.upper()}" if prebuilt else "LLAMA_ASSET_SOURCE", "")
    if prebuilt and not pattern:
        sys.exit(f"{repo} ships no {backend} build this script knows (LLAMA_ASSET_{backend.upper()})")
    # Newest first; a release still uploading its assets is passed over for the one before it.
    releases = [get(f"{API}/{repo}/releases/tags/{want}")] if want else get(f"{API}/{repo}/releases?per_page=20")
    for rel in releases:
        tag = rel["tag_name"]
        if rel["draft"] or not tag_re.search(tag):
            continue
        if not pattern:
            print(tag)
            return
        name = unsloth_asset(rel, e["CUDA_SM"]) if pattern == "unsloth-manifest" else pattern.format(tag=tag)
        asset = next((a for a in rel["assets"] if a["name"] == name), None)
        if asset and (asset.get("digest") or "").startswith("sha256:"):
            print(f"{tag}\t{asset['browser_download_url']}\t{asset['digest'][7:]}")
            return
    sys.exit(f"no release of {repo} {want or 'among the last 20'} matches {tag_re.pattern} with its asset")


if __name__ == "__main__":
    main()
