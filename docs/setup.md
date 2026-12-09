# Setup: build, toolchain, platforms

What `install.sh` needs and why its steps look the way they do, per platform, plus preflight and
troubleshooting. Each choice answers a failure seen on an RTX 4060 Ti 8 GB, under WSL2 first and
native Linux since 2026-09-29.

## Engines

No engine is pinned (the author's call, 2026-12-07): the engines release several times a week, so a
pin per model was stale within days, and moving one meant a rebuild per model. A model names where
its llama.cpp comes from, `LLAMA_SOURCE` in its file, and every model of that source shares one
install of its latest release:

| Source | Repository | Models |
| --- | --- | --- |
| `unsloth` (`models/trees/unsloth.env`) | `unslothai/llama.cpp`, `bNNNNN-mix-*` | most: Qwen, Inkling, LFM2.5, gemma-4, gpt-oss, Nemotron, Ornith |
| `mainline` (`models/trees/mainline.env`) | `ggml-org/llama.cpp`, `bNNNNN` | Flint, Kolibri-1, Qwen3.6 on Vulkan |
| `prism` (`models/trees/prism.env`) | `PrismML-Eng/llama.cpp`, `prism-bNNNNN-*` | Bonsai |

- **Release binaries where there is no patch.** `build` unpacks the release's own Linux build for
  the backend, checked against the sha256 GitHub states for it; Unsloth's CUDA bundle is the one
  its manifest names for the card's SM. They link the CUDA 12 runtime and cuBLAS from the system
  (`deps` installs the toolkit) and carry native `sm_89`. They are built without
  `GGML_CUDA_FA_ALL_QUANTS`: no configuration mixes K and V types, and one that does needs a source
  build (see [Build](#build)).
- **A source build where a model has patches** (`PATCH_DIR`): Qwen3.8-Flash's decode gather
  (`patches/qwen38-flash/`), Kolibri-1's architecture (`patches/kolibri1/`), Bonsai's Vulkan loader
  (`patches/vulkan/`), the V100's Inkling path (`patches/inkling2-volta/`). It builds the release's
  source - the git tag, or Unsloth's source tarball, whose tag points at another commit than the one
  the release is built from - with the patches applied. A release the patches refuse keeps the
  build there is (`build` warns); with none yet, `build` takes `PATCH_BASE`, the release they were
  written against. Rebasing a patch onto the latest release is what moves such a model on.
- **One install per source, patch set and backend** under `$LAS_HOME/engines/`
  (`unsloth-cuda`, `unsloth-qwen38-flash-cuda`, `mainline-kolibri1-vulkan`, ...).
- **Updating is a step of its own.** `build` keeps what is installed; `UPDATE=1 ./install.sh build`
  moves the configuration's engine to the latest release, `./install.sh update` every installed one,
  `FORCE=1` reinstalls the same release. A server keeps running on the build it started with.
- **Every result names its build.** `build` writes `build/.las-build` (source, tag, backend, patch
  set); the bench reads it, and Strata's installed version (`strata --version`), into each result
  (`build`) and into the fit and setup keys, so a result is reused only on the build that measured
  it and a number in `docs/` names its run, which names its build. Strata is used in whatever
  version is installed.

## Build

What a [source build](#engines) passes, and why.

- **Static** (`BUILD_SHARED_LIBS=OFF`): the binary carries its own ggml/llama code, so it cannot pick up another llama.cpp's shared libraries from the same directory. The release binaries are shared libraries resolved from their own directory (`$ORIGIN`).
- **The build number from the tag** (`LLAMA_BUILD_NUMBER`, `HF_UI_VERSION`): a shallow fetch counts one commit, and the build fetches the web UI by that number.
- **`GGML_CUDA_FA_ALL_QUANTS=ON`**: without it, CUDA flash attention only handles K and V of the *same* type. A mixed cache such as `q8_0`/`q4_0` then falls back to the CPU. Generation speed dropped from 34 to 20 tok/s at 2k context and down to 8 tok/s at 10k, with the GPU at 39 % load.
- **gcc-13 as CUDA host compiler**: Ubuntu's CUDA 12.4 `nvcc` refuses gcc newer than 13, and newer Ubuntu releases default to gcc 15.
- **`CMAKE_CUDA_ARCHITECTURES`** comes from `nvidia-smi` (`89` for Ada). Compiling for one architecture is much faster than for the default set.
- **No CCCL fetch since T-053.** Unsloth's b11160 pin needed `GGML_CUDA_CUB_3DOT2=ON` (CCCL v3.2.0 from GitHub at configure time), or Qwen3.8-Flash's top-k ran the CUDA pool out of the card at 19-48k (T-049). The b11681 pin has its own radix top-k and fills 110k flat on the toolkit's CCCL ([qwen38-flash.md](qwen38-flash.md)).
- **ccache** speeds up rebuilds and is used when present; the build works without it.
- OpenSSL is not needed: it only enables HTTPS model downloads inside llama-server, and `las serve` passes a local path.
- **Vulkan** (`BACKEND=vulkan`): `GGML_VULKAN=ON` and the patches from `patches/vulkan/` applied to
  the clean checkout, nothing else. There is no architecture to pick; the shaders are compiled by
  `glslc` at build time (`vulkan-shaders-gen`) and the driver specialises them. The Vulkan flash
  attention takes mixed KV types as is, so `FA_ALL_QUANTS` has no counterpart. The patches are
  applied to a clean source, after `git apply --check` of every one ([Engines](#engines)).

## Toolchain

`./install.sh deps` takes everything from apt, except an `nvcc` >= 12.4 that is already there,
which it keeps. What that means per system, as of a fresh native install on 2026-09-29 (T-004,
T-005, T-006):

- **Ubuntu 26.04:** `nvidia-cuda-toolkit` is CUDA 12.4; `deps` installs it. The reference machine
  (WSL2) runs this.
- **Ubuntu 24.04, and what is built on it** (Linux Mint 22.x, measured on 22.3 native): apt offers
  CUDA 12.0, whose `nvcc` accepts gcc up to 12, not the gcc-13 the build picks. `deps` and
  preflight check the candidate before installing anything and stop with the way out:
  [CUDA from NVIDIA's repository](#cuda-from-nvidias-repository). With that toolkit in place
  `./install.sh` runs through, and serves at 36.6 tok/s, the same as under WSL2.
- **Ubuntu 22.04** (CUDA 11.5, no `sm_89`, no `gcc-13`) and **Debian 13** (`nvidia-cuda-toolkit`
  only in `contrib`, which the image does not enable) are not run. They meet the same check: apt
  offers < 12.4 or nothing, so `deps` stops at once rather than deep in apt or nvcc. On 22.04 the
  NVIDIA route also needs `gcc-13` dropped from `deps`' list; nobody has asked for it.
- **RTX 50xx** (`sm_120`) needs CUDA >= 12.8, i.e. NVIDIA's own repository. `build.sh` stops
  early when the GPU is newer than the installed `nvcc`.
- **Native Linux next to a distro driver:** neither toolkit touches it. Simulated against
  `nvidia-driver-595-open` on 24.04: Ubuntu's `nvidia-cuda-toolkit` installs 93 packages and
  removes none, its `libcuda.so.1` dependency is met by the installed `libnvidia-compute-595`;
  NVIDIA's `cuda-toolkit-12-9` (71) and `13-4` (66) pull no driver package at all. The risk is
  elsewhere: NVIDIA's repository carries newer `dkms`, `nvidia-settings` and
  `libnvidia-egl-wayland1`, which a plain `apt upgrade` would take. Hence the pin below. Under
  WSL2 the question does not arise: `ldd llama-server` resolves `libcuda.so.1` to
  `/usr/lib/wsl/lib`, first in the loader path.
- **AMD through Vulkan** (`BACKEND=vulkan`): `deps` is tested on Debian 13 - `glslc`,
  `libvulkan-dev`, `mesa-vulkan-drivers`, `vulkan-tools`; the package names are the same on
  Ubuntu. It gates on a `/dev/dri/renderD*` node and on `vulkaninfo` seeing a device, which
  needs the user in the `render` group. **Mesa >= 25.2** is what the numbers were measured
  with; Debian 13 ships 25.0.7, which is 1.22x slower because `RADV_PERFTEST=nogttspill` is
  ignored there, and `deps` warns about it. `trixie-backports` has 26.x. The fork also carries
  ROCm/HIP and Metal kernels; untested. [Other GPU backends](bonsai.md#other-gpu-backends) has what
  Vulkan delivers and why.

**Node.js >= 22.19** is pi's requirement (`engines` in its `package.json`). Nothing here installs
pi on the host: the bench's image carries its own at `PI_VERSION`, so Node matters only to run a
pi of yours against `las harness pi`. It comes from apt on Ubuntu 26.04 only: 24.04 ships 18.19,
Debian 13 20.19. nvm is the tested source (v24.21 on Mint 22.3); it reaches only shells that read
`~/.bashrc`, so a distro Node left in `/usr/bin` still wins elsewhere.

Disk, measured: model 5.6 GB, `llama.cpp` checkout and build 1.3-1.9 GB, ccache ~0.25 GB. The toolkit: ~5.4 GB from apt, 7.3 GB for NVIDIA's `cuda-toolkit-12-9`, whose Nsight
tools also pull a Java runtime. The binary links `libcudart` and `libcublas` dynamically, so the
toolkit stays after the build. A fresh native install came to ~15 GB with NVIDIA's toolkit.

### CUDA from NVIDIA's repository

Where apt's CUDA is older than 12.4 (Ubuntu 24.04 and its derivatives), or for an RTX 50xx:

```bash
wget https://developer.download.nvidia.com/compute/cuda/repos/ubuntu2404/x86_64/cuda-keyring_1.1-1_all.deb
sudo dpkg -i cuda-keyring_1.1-1_all.deb
# Only for what Ubuntu does not have: keeps apt upgrade off NVIDIA's dkms and nvidia-settings
printf 'Package: *\nPin: origin developer.download.nvidia.com\nPin-Priority: 100\n' \
  | sudo tee /etc/apt/preferences.d/cuda-repo-pin
sudo apt-get update
sudo apt-get install -y cuda-toolkit-12-9
./install.sh
```

`cuda-toolkit-12-9`, not `cuda`: the metapackage brings NVIDIA's driver along, on top of the one
the distro installed. 12.9 rather than 13.x because every CUDA number here was measured on 12.x.
The toolkit lands in `/usr/local/cuda/bin`, which no shell has on its `PATH`; `lib.sh` adds it
when `nvcc` is not found otherwise, so no `~/.bashrc` edit is needed. With the pin,
`apt list --upgradable` stays empty of NVIDIA packages; without it, it listed four.

### Secure Boot

On native Linux with Secure Boot on, the kernel loads the NVIDIA module only if its signature
key is enrolled in the firmware (MOK). DKMS signs the module, but nothing enrolls the key, so
after an install the driver packages are all there, `dkms status` says `installed`, and
`nvidia-smi` only reports that it "couldn't communicate with the NVIDIA driver". preflight names
this case. `mokutil --test-key /var/lib/shim-signed/mok/MOK.der` says whether the key is enrolled.

Found on Linux Mint 22.3, where the key in `/var/lib/shim-signed/mok/` predated the install by
nearly nine months (`CN=localhost.localdomain`): it came with the image, so its private half is likely
the same on every install from it. Make a key of your own before enrolling one:

```bash
sudo mkdir -p /root/mok.iso && sudo mv /var/lib/shim-signed/mok/MOK.* /root/mok.iso/
sudo update-secureboot-policy --new-key
sudo dpkg-reconfigure nvidia-dkms-595-open      # rebuilds and signs with the new key
sudo mokutil --import /var/lib/shim-signed/mok/MOK.der
sudo reboot    # MOK Manager: Enroll MOK, Continue, Yes, the password (US layout), Reboot
```

An installer that probes the GPU, Unsloth Studio's among them, has to run after this: before it,
Unsloth saw only the iGPU and installed CPU torch and the Vulkan llama.cpp build.

## Windows

**Setting it up.** In PowerShell as administrator, `wsl --install -d Ubuntu`, reboot if it asks,
then open Ubuntu and work entirely inside it:

- **The NVIDIA driver belongs on the Windows side only.** WSL2 passes the GPU through; a Linux
  NVIDIA driver inside Ubuntu breaks the passthrough. `nvidia-smi` inside Ubuntu must work before
  anything else.
- **Keep the repo in the Linux filesystem**, under `~`, not in `/mnt/c/`: building across the
  boundary is several times slower.
- **Give WSL2 the RAM the model needs.** It sees half the Windows RAM by default: raise `memory=`
  in `%UserProfile%\.wslconfig`, then `wsl --shutdown`. Preflight checks it.
- AMD cards under WSL2 are untested; use native Linux for the Vulkan backend. Both Qwen models are
  30-50 % faster on native Linux than under WSL2 ([qwen36.md](qwen36.md#native-linux)).

**Native Windows is declined; WSL2 is the Windows path**, and it was the reference platform - every
CUDA number in these docs until 2026-09-29 was measured on Windows 11 + WSL2 + Ubuntu 26.04. So the question is not
whether Windows works, it is whether a second implementation would be worth keeping.

It would be a second implementation. The install is bash end to end, and the parts that would have
to be rewritten are the parts that are hard:

- **`deps` has no equivalent.** It is apt and dpkg. On Windows the toolchain is VS Build Tools plus
  the CUDA toolkit, or the LunarG SDK for `glslc` - installed by hand, or by taking a dependency on
  winget or chocolatey.
- **`preflight` would be written twice.** It reads `/proc/meminfo`, `/proc/version`,
  `/etc/os-release`, `/dev/dri/renderD*`, `df -P -BM` and `nproc`. Its first check already says
  "this is not Linux - under Windows use WSL2", which is the correct answer.
- **`build` picks gcc-13 as the CUDA host compiler** ([Toolchain](#toolchain)); under MSVC that
  branch, and the ccache launchers with it, mean something else.
- **`model` symlinks out of the Hugging Face cache**, which needs developer mode or an
  administrator.
- **The bench's server handling is the real cost.** `start_new_session` and the signal handling
  that make [Server lifecycle](agent.md#server-lifecycle) work have no Windows counterpart. It would
  be reinvented with job objects - the one piece of this repo where the failure modes were
  expensive to find, rebuilt on a platform where they would have to be found again.

Git Bash or MSYS2 is not the shortcut it looks like: `nvidia-smi` and cmake run there, `/proc`,
`flock` and `setsid` do not.

Against roughly 700 lines of PowerShell, a second test matrix and a second set of measurements,
the gain is that a Windows user does not run `wsl --install`. The one argument with substance is
speed - native would not pay the WSL2 passthrough. For Bonsai it is measured now and there is none:
36.6 tok/s on native Linux against 36 under WSL2. For the MoE models there is, 30-100 %, because
their experts are read from host memory ([qwen36.md](qwen36.md#native-linux)). That gap argues for
native Linux, which this repo already supports, not for a native Windows port, which is unmeasured
and would pay its own costs; it is what a measurement on native Windows would have to beat.

## RAM and build memory

Measured on the RX 570 box (8 cores, 24 GB, no swap, Mesa 26.1.2), Vulkan backend, T-009.
Raw samples and the build log: `runs/T-009-ram-and-build-memory/`.

**Serving is cheap; loading is not.**

| | RSS |
| --- | --- |
| llama-server peak while loading the model (`VmHWM`) | 5 841 MB |
| resident once loaded, idle | 468 MB |
| resident while generating | 622 MB |
| page cache holding the GGUF | ~6 300 MB, reclaimable |

The load peak is the 5.9 GB model file read through `mmap`; afterwards the pages are backed by
the file and the kernel drops them under pressure, so the process settles below 700 MB.
Generation adds ~150 MB and nothing grows with the context - the KV cache lives in VRAM. A
machine with **8 GB of RAM serves this model comfortably**, and the page cache is what uses
whatever is left over.

**Building is the memory-hungry part, not serving.**

| | |
| --- | --- |
| Peak across all compilers, `-j8`, ccache off | 5 735 MB |
| Largest single translation unit | 4 439 MB |
| Concurrent compilers at that peak | 4 |
| Wall clock, `-j8` | 218 s |

The 4.4 GB unit is `mul_mm.comp.cpp`, the generated Vulkan matmul shader permutations - its
object file is 29 MB, six times the next largest. The shader generation step before it spawns
up to 38 `glslc` processes at once, but they are small (430 MB together).

So the binding constraint is one heavy unit plus whatever else `make` starts next to it, which
is why `build.sh` no longer passes `-j $(nproc)` unconditionally: it allows ~2 GB per job and
takes the lower of that and the core count, overridable with `BUILD_JOBS`. On the 8-core box
with 16 GB free that is `-j7`; on an 8 GB machine it is `-j3`, where `-j8` would have put two
heavy units side by side with no room for them.

**In a VM, this model makes the guest look full.** The GGUF is read through `mmap`, so after a
load the guest holds ~6 GB of page cache it will happily keep forever - `MemAvailable` stays
high, but `MemFree` does not. A hypervisor without a balloon device in the guest cannot tell
page cache from live data and can never take a touched page back, so the VM's host-side
footprint ratchets up to whatever it was assigned and stays there. Measured on the RX 570 box:
15.1 GB backed before a build, 16.2 GB after, against 13.8 GB still available inside. A
management UI reporting the VM at 100 % of its RAM is therefore expected here and is not a
shortage. Give such a guest a balloon device, or size it to what this actually needs - the
5.8 GB load peak plus room for the build, so ~12 GB - rather than to the largest number that
fits, or the guests together can overcommit the host even when each one looks idle.

**Not measured:** the CUDA build. `nvcc` has a different memory profile from `g++` on generated
shader code, and no NVIDIA GPU is reachable from the machines this was run on - the numbers above
are the Vulkan path only. The box also had llama-server and the Docker inference node running
throughout, which is why guest-wide usage peaked at 15.1 GB while the build itself accounts for
5.7 GB of it.

## Preflight

`install.sh` runs [`scripts/preflight.sh`](../scripts/preflight.sh) before any step. It exists
because the two expensive steps come first and fail last: a CUDA build is 10 to 30 minutes and the
model 5.6 to 88 GB, so a missing driver, a full disk or a 6 GB card used to be discovered after half
an hour of work rather than before it.

It checks the distro (a derivative by its base, from `ID_LIKE` and `UBUNTU_CODENAME`), free disk
against what the named steps will actually write (a model in the Hugging Face cache costs
nothing, and of a split GGUF only the missing parts count), `MemAvailable`, the driver for `BACKEND` (on native Linux, a module that Secure Boot
kept out), the CUDA toolchain the run will use (the installed `nvcc`, or the version apt would
install), `cmake` and `git` for a build without `deps`, total and used VRAM, and whether something is already answering
on `PORT`. Three properties matter:

- **It reports every item and exits once.** A list of five problems takes one pass to fix; five
  runs that each die on the next one take five.
- **It checks only the steps being run.** `./install.sh model link` needs no GPU at all, which is
  how a server on another machine gets set up, so the driver checks are skipped there.
- **Warnings do not stop it.** Low RAM, an unmeasured distro, a busy port: these are things to
  know, not things to block on. Only a missing driver, too little disk, a CUDA older than 12.4, a
  missing build tool, or a card below 8 GB are hard failures.

`SKIP_PREFLIGHT=1` bypasses it. The failure message says so, because the checks encode what was
true on three machines and should not be the thing that stops a fourth.

It also says which configurations of the ramp the machine's RAM runs and which one it recommends:
`MemTotal` against each one's `MODEL_RAM_MB` plus ~2 GB, the same gate the selected configuration is
held to. The ramp is `RAMP` and `RAMP_ALSO` in `config.env`: the recommendation is the largest of
`RAMP` that fits, `RAMP_ALSO` is offered beside it and never recommended, and a configuration of a
model without `MODEL_SUPPORT=supported` is left out; it still installs when named
(`CONFIG=bonsai ./install.sh`). A Strata configuration fails here until the user has installed
Strata and run the `strata launch` preset its `STRATA_CONFIG` names; `install.sh` then
runs only `link` for it.
Before preflight, a first `./install.sh` without `CONFIG` shows the same list as a numbered question;
without a terminal it takes the recommendation. The answer is recorded in `$LAS_HOME/default.env`
only once preflight has passed, so a configuration the machine cannot hold never sticks
([README](../README.md#install-in-detail)). Both read the files with `config_var` in
`scripts/lib.sh`, a configuration's value first, then its model file's: `MODEL_RAM_MB`,
`MODEL_TITLE` and `MODEL_ROLE`.

VRAM in use above 400 MiB is a warning rather than a failure: it usually means a desktop is on the
card, which is what the `-display` configurations are for, but it can equally be another model server that will
be gone by the time this one starts. See [VRAM budget](bonsai.md#vram-budget).

## Troubleshooting

| Symptom | Cause · fix |
| --- | --- |
| `invalid ggml type 143` | Stock llama.cpp is running. Start through `las serve`. |
| Generation slows sharply as context grows, GPU load low | Mixed K/V cache types on release binaries, built without `FA_ALL_QUANTS`: give the model a source build ([Engines](#engines)) or use one type for both |
| `offloaded N/65 layers` with N < 65 | `--fit` is active or VRAM is taken. Check `nvidia-smi` and move the display to the iGPU. |
| Slower while a browser is visible | The browser renders on the RTX. Switch it to the iGPU in Windows graphics settings. |
| `sudo: a terminal is required` | Run `./install.sh deps` in a real terminal, not through an agent's shell. |
| `pi -p` hangs in scripts | pi waits on stdin without a TTY: add `< /dev/null`. |
| `pi` talks to another model, or ignores the budget | It reads your global config. Point it at the written one: `PI_CODING_AGENT_DIR=... pi` (`las harness pi CONFIG` prints it). |
| `las serve` exits during start | The engine's message is on the terminal; usually VRAM taken by another process, see `nvidia-smi`. |
| `las check` or a harness reaches the wrong server | Something else listens on `PORT`. Stop it or set another `PORT`, then `las harness` again. |
| Answer ends after exactly `MAX_TOKENS` | The output cap was hit. Raise `MAX_TOKENS` or lower `BUDGET`. |
| `stopReason: length` well below `MAX_TOKENS`, near a compaction | pi's output clamp: `BUDGET` too large for `RESERVE_TOKENS - 4096`. See [Context budget](agent.md#context-budget). |
| pi compacts every turn, most of the time goes into summarizing | `RESERVE_TOKENS`/`KEEP_RECENT_TOKENS` are unset or too large for `CTX`: `las harness pi CONFIG`. See [Context budget](agent.md#context-budget). |
| Vulkan: ~1.2x below the numbers here, GTT above 400 MiB at 16k | Mesa < 25.2: `RADV_PERFTEST=nogttspill` is ignored. `deps` warns; take `mesa-vulkan-drivers` from backports. See [Other GPU backends](bonsai.md#other-gpu-backends). |
| Vulkan, Qwen: the first request fast, every later one on the same cache ~2x slower, GTT grows | `GGML_VK_DISABLE_HOST_VISIBLE_VIDMEM` is unset, e.g. a server started by hand rather than through `las serve`. See [qwen36.md](qwen36.md#on-the-rx-570-vulkan). |
| Vulkan: VRAM reads a few MiB right after load | Normal. RADV moves the weights into VRAM on the first request. Judge by tok/s, and read VRAM and GTT together. |
| Vulkan: ~2x slower, VRAM ~20 MiB, GTT ~6 GB | `GGML_VK_PREFER_HOST_MEMORY` is set. It is checked for presence, so `=0` also turns it on: unset it. |
| `vulkaninfo` lists no device, `deps` dies on it | Your user is not in the `render` group: `usermod -aG render $USER`, log in again. |
| `nvidia-smi` "couldn't communicate with the NVIDIA driver", native Linux | Secure Boot refused the module: its key is not enrolled. See [Secure Boot](#secure-boot). |
| `apt offers CUDA 12.0 here` from `deps` or preflight | Ubuntu 24.04 or a derivative. Install [CUDA from NVIDIA's repository](#cuda-from-nvidias-repository), then `./install.sh`. |
| `cmake: command not found` in `build` | `deps` was skipped. Run it, or install `cmake` yourself; preflight now says so first. |
| `preflight: N problem(s)` | Each line above it says what and how. `SKIP_PREFLIGHT=1 ./install.sh` goes ahead anyway. |
| `preflight` warns that VRAM is already in use | A desktop or another server is on the card. Use the `-display` configuration, or free it. See [VRAM budget](bonsai.md#vram-budget). |
| `download failed` from `model` | Run `./install.sh model` again; `curl -C -` resumes from the `.part` file. |
| `does not apply to ... keeping` from `build` | The latest release refuses the model's `PATCH_DIR`; the install stays on its release. Rebase the patches, or delete them when upstream carries the change ([Engines](#engines)). |
| `could not resolve a release` from `build` | GitHub's API is unreachable or rate-limited (60 calls an hour without a token): set `GITHUB_TOKEN`. |

## Moving an existing data dir

Everything the install writes lives in `LAS_HOME`, default `~/.local/share/local-agent-suite`. A
data dir that sits elsewhere (for example `~/models/bonsai-local`) either moves there with `mv`,
or stays and is named in the environment, `export LAS_HOME=<dir>`, for `las`, the install steps and
`bench/run.py` alike. Nothing reads another name, and no `model.env` is read: write
`$LAS_HOME/default.env` (`CONFIG=<name>`) or set `CONFIG`.
