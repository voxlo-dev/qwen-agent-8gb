# Performance

Where the generation speed comes from, how much of the hardware it already uses, and which
optimizations were tried and rejected. [`dev.md`](dev.md) explains each shipped setting;
this file explains the ceiling above them.

Everything below was measured on the reference machine: RTX 4060 Ti 8 GB, WSL2, the pinned
fork and model, `dedicated` profile (64k context, K `q8_0` / V `q4_0`); the last section, on
Qwen3.8-Flash, natively.

## What the numbers actually are

A single "35 tok/s" hides most of the picture. Decode throughput over 169 turns of a real
localagent run (`slot print_timing` lines in `server.log`):

| | tok/s |
| --- | --- |
| max (short context) | 35.2 |
| p90 | 34.2 |
| **median, real agent use** | **30.6** |
| p10 | 27.3 |
| min (~40k context) | 25.1 |

The headline number is the best case. What an agent session feels like is the median, and
the spread is almost entirely context length: throughput falls monotonically as the window
fills, because the KV cache is re-read on every token.

## The roofline

Decode is memory-bound, not compute-bound. Every generated token reads the full weight set
once: 5,395 MiB = 5.66 GB. The arithmetic around it is trivial by comparison - 27B parameters
at two FLOP each is ~54 GFLOP per token, so 36 tok/s is ~1.9 TFLOP/s against the card's ~22
TFLOPS. That is 9 % of the compute and ~72 % of the bandwidth, which settles which one is the
limit.

Bandwidth available:

| | GB/s |
| --- | --- |
| Spec (128-bit, 18 Gbps GDDR6) | 288 |
| **Actual, measured** (P2 state, 8751 MHz) | **280** |
| Realistically attainable (~90 % of peak) | ~252 |

The card does not run at its rated clock under CUDA load. `nvidia-smi` reports performance
state P2 at 8751 MHz instead of the P0 9001 MHz, which is NVIDIA's standard downclock for
compute workloads, not a fault. `SW Power Cap` also shows as active at the 160 W limit, but
that throttles the core, and the core is not the constraint.

Measured traffic against that ceiling:

| Context | tok/s | Bytes read per token | Effective | of 280 GB/s |
| --- | --- | --- | --- | --- |
| short | 35.2 | 5.71 GB | 201 GB/s | 72 % |
| ~40k | 25.1 | 6.72 GB | 169 GB/s | 60 % |

Against the ~252 GB/s a GDDR6 part actually sustains, the short-context case is **~80 %
utilized**. For a llama.cpp GEMV decode kernel that is normal-to-good. There is no meaningful
headroom left at the short end, and no setting in this repo can create any.

### Where the KV number comes from

The per-token KV traffic follows from the architecture and matches the measured figure, which
is worth recording because it makes the long-context behaviour predictable. `qwen35` has 64
blocks, of which every 4th is full attention - 16 layers, 4 KV heads at 256 dims - while the
rest are Gated DeltaNet with a fixed-size recurrent state that does not grow with context.

So per token: 16 × 4 × 256 = 16,384 elements each for K and V. At `q8_0` (8.5 bit) and `q4_0`
(4.5 bit) that is 17,408 + 9,216 = **26,624 bytes per token**, or 25.4 MiB per 1k - the 26 MiB
in [VRAM budget](bonsai.md#vram-budget).

### The long-context gap

At 40k, KV traffic is 1.07 GB per token, 16 % of the total. If efficiency held at the
short-context 72 %, that would still give ~30 tok/s; the measured value is 25.1. About 13 % is
missing.

It is **not** the flash-attention kernel for mixed cache types, which was the working assumption
here. A same-type `q8_0`/`q8_0` cache gains only 2.7 % at 43k (26.4 against 25.7 tok/s), and
`q4_0`/`q4_0`, with 30 % fewer KV bytes, is *slower* (24.3). So the KV bytes are not the lever in
either direction, and the cause of the gap is open
([context-window.md](context-window.md#bonsai-windows-on-8-gb)). It sits in a kernel, not in
configuration.

## Speculative decoding: tried, rejected

The PrismML fork carries speculative decoding types that need **no draft model and no extra
VRAM** - `ngram-simple`, `ngram-map-k`, `ngram-map-k4v`, `ngram-mod`, `ngram-cache`, selected
with `--spec-type`. Unlike anything else here, these can beat the roofline, because one weight
read is amortized over several accepted tokens.

They do not pay off on this workload. Three independent measurements, each more realistic than
the last, and the result gets worse as the realism goes up.

**1. Synthetic benchmark** (greedy, 400 tokens, `runs/T-017-spec-decoding/`). Two workloads: one
inventing prose and code, one reproducing a file from the prompt with two methods renamed.

| Variant | invent | reproduce | Acceptance | Output identical |
| --- | --- | --- | --- | --- |
| none | 36.2 | 36.0 | - | - |
| `ngram-mod` | 36.0 (1.00x) | **57.0 (1.59x)** | 100 % | yes |
| `ngram-simple` | 35.0 (0.97x) | 60.2 (1.67x) | 100 % | no |
| `ngram-cache` | 31.0 (0.86x) | 22.9 (0.63x) | 11 % | no |
| `ngram-map-k`, `-k4v` | 1.00x | 1.00x | never drafted | yes |

`ngram-mod` looked ideal: no drafting where it cannot help, 1.59x where it can, byte-identical
output, and VRAM equal to the baseline down to the MiB. That conclusion was wrong, because the
"reproduce" workload was a pure copy job - written to suit the mechanism rather than to
resemble the agent.

**2. Practice run** (real pi, no workflow, the T-013 todo-cli task, `runs/T-017-spec-practice/`).
Only **1 of 9 turns drafted at all**, reaching 37.6 tok/s against ~34.4 interpolated for the
baseline at equal context, at 53.5 % acceptance. The other eight cost ~2 %. Net: neutral.

Comparing the two runs directly is invalid - at `temp 1.0` the model did three times as much
work in one run as in the other (10,938 vs 3,414 generated tokens), and the longer run sat at
higher context throughout. Only a context-paired comparison says anything.

**3. Replay benchmark** (the nine real turns re-sent as identical prompts, so config is the only
variable). This is the decisive one:

| Config | `n_match` | `temp 1.0` | `temp 0.7` | Acceptance |
| --- | --- | --- | --- | --- |
| none | - | **35.9** | **35.9** | - |
| `ngram-mod` default | 24 | 35.7 (0.99x) | 35.4 (0.99x) | 0-7 % |
| `ngram-mod` | 12 | 35.0 (0.97x) | 35.1 (0.98x) | 6-11 % |
| `ngram-mod` | 8 | 33.6 (0.94x) | 33.8 (0.94x) | 7-10 % |
| `ngram-map-k4v`, `size_n` 6 | - | 33.8 (0.94x) | 34.3 (0.96x) | 18-20 % |

**No configuration beats the baseline.** Loosening the trigger produces more drafts, not more
accepted ones, so it is strictly slower.

The economics are simple: every drafted token costs verification. At ~10 % acceptance you pay
for nine rejected tokens per useful one, and break-even is somewhere above 50 %. Acceptance was
100 % greedy, 53.5 % in one real turn, and 6-20 % across real turns. The default `n_match=24` is
strict for a good reason - it only fires when a match is nearly certain, which makes the mode
harmless and also pointless.

Why the gap: a real agent turn is mostly thinking and freshly worded prose, where n-gram lookup
finds nothing while verification still runs. pi also edits with targeted replacements rather
than re-emitting whole files, so the verbatim repetition the synthetic benchmark assumed is
rare in practice.

**Temperature is not a speed knob.** Baseline 35.92 at `temp 1.0` vs 35.89 at 0.7 - identical
within noise. Acceptance does not improve reliably either (6→11 % in one config, 10→7 % in
another). The jump to 100 % only appears near `temp 0`, which this model must not run at; see
[Sampling](bonsai.md#sampling).

Caveat for anyone revisiting this: the replay reconstructs prompts up to ~3.1k tokens, while the
real session reached 18k. More context means more material for n-gram matching, so the effect
could be somewhat better there. The practice run *was* at real context and still came out
neutral, so the direction is consistent - but that is the gap to close if the question is
reopened.

### MTP: no head for this GGUF

Multi-token prediction is a different mechanism from n-gram speculation: a trained head drafts
from the model's own hidden state. On Qwen3.6-35B-A3B it adds 33-54 % on natural output
([qwen36.md](qwen36.md#what-it-decides)). For Bonsai it is not available as shipped. The official GGUF
has no MTP block (its tensors end at `blk.63`). The only head is a community one,
`ProCreations/Ternary-Bonsai-2-27B-MTP`, trained against the PQ2_0 packing and shipped inside a
7.66 GB PQ2_0 bundle that does not fit on 8 GB. Using it would take a merged PTQ1_0 file and a fork
pin past PrismML-Eng/llama.cpp#205 (2026-09-21), which made in-file MTP loadable at all. That was
decided against for now (T-035). A separate `-md` sidecar is no way around it: it duplicates the
248k x 5 120 vocabulary, and #205 measured that as a net loss (5.2 against 16.6 tok/s).

## What is left

Nothing on the card. Memory overclocking was the last candidate - decode scales linearly with
bandwidth, so it is the one lever that works regardless of workload - and it was measured on the
reference machine, host-side under Windows because under WSL2 the Windows driver owns the GPU:

| Setting | tok/s | vs. reference |
| --- | --- | --- |
| `nvidia-smi -lmc 9001` (P0 lock) | 35.68 | reference |
| Power limit 160 → 175 W (109 %) | 35.69 | ±0 |
| Memory offset +100 MHz | 35.96 | +0.8 % |
| **Memory offset +200 MHz** | **36.44** | **+2.1 %** |
| Memory offset +300 MHz | 36.28 | +1.7 % |

**+2 %, about 0.76 tok/s.** The gain tracks the clock almost exactly - +2.2 % clock for +2.1 %
throughput - which is the cleanest confirmation in this file that decode is bandwidth-bound and
nothing else. It is also the whole story: this part accepts roughly +200 MHz, not the four-digit
offsets GDDR6 sometimes takes, and a linear law on a small offset gives a small number.

For a host-side setting that has to be re-applied after driver updates and cannot live in this
repo, +2 % is not worth planning around. Leaving it set does no harm.

**The power limit does nothing.** 160 → 175 W moved the number by 0.01 tok/s. The `SW Power Cap`
that shows as active throttles the core, and the core is at 9 % utilization - it was never the
constraint. Locking the memory clock to P0 produced no measurable change either; whether the lock
does not take effect through WSL2 or the 2.8 % simply does not materialize was not separated,
because at this size it does not matter.

Method note for anyone repeating this: the GDDR6 error-replay wall was **never reached**. Above
~+250 MHz Afterburner stops applying the offset, so the dip at +300 is the offset not arriving,
not memory errors. The caution still stands on a board that allows more - error replay degrades
throughput silently instead of crashing, so an offset that looks stable can still be slower, and
every step needs a measurement rather than an absence of crashes.

The other honest answer is that **the setting with the largest effect on wall-clock time is not a
speed setting at all**. A compaction costs a summarization call plus a full prompt reprocess of
~33k tokens, and prompt processing runs at 340-450 tok/s. Keeping the context budget right is
worth more minutes than any decode tuning discussed here - see
[Context budget](agent.md#context-budget).

## Qwen3.8-Flash: experts on the CPU

Everything above is Bonsai, fully on the card. Flash keeps its routed experts in system RAM and
decodes at 18.7-19.6 tok/s short, natively with every expert cached
([qwen38-flash.md](qwen38-flash.md#native-linux-every-expert-cached)). What limits it (T-051,
2026-10-16, 7800X3D, 64 GB DDR5):

- **RAM bandwidth is not the wall.** A read kernel over 2 GiB gets 60.2 GB/s at 8 threads, 57.0
  at 16: the read limit of one Zen 4 CCD's Infinity Fabric link, so faster DIMMs or FCLK buy
  little. The experts draw ~39 GB/s effective.
- **The token splits ~31 ms CPU experts, ~27 ms the rest.** Overriding
  `qwen4exp.expert_used_count` from 10 to 7 and 5 (a probe, it changes the output) gave +19 % and
  +37 %, linear at ~3.1 ms per active expert: the CPU time scales with the expert bytes read, at
  least with these IQ3_S/IQ4_NL kernels. Prompts scale too, 92 → 111 → 148 tok/s on a 5k prompt.
- **Thread pinning does nothing.** `--cpu-mask 0xFF --cpu-strict 1`, with and without
  `--poll 100`: inside the spread of two baseline runs.
- **The depth loss was the attention, and is patched**: the sparse attention ran dense over the
  cache at decode, +27 % at 64k and +36 % at 110k with `patches/qwen38-flash/` (on b11160)
  ([qwen38-flash.md](qwen38-flash.md#decode-at-depth)).

**A smaller quant is the lever left for short decode.** From the GGUF headers and the split
above: UD-IQ3_XXS (experts 45.3 GiB, 82 % of the bytes per token) predicts ~22-23 tok/s short,
UD-Q2_K_XL (42.9 GiB) ~24, if their IQ2 kernels stay bandwidth-bound on 8 cores. Neither quality
is measured for this model; the campaign's tier 1 measured ISTA-DASLab's GSQ quants instead (`docs/bench.md`).

## Quant formats against speed

Does a quant's format cost speed beyond its size, so that a larger or simpler one (Q8_0) could be
faster? Measured on Qwen3.5-4B (dense, `qwen35`), every file quantized from one BF16 source with
`--pure` so every tensor is the named type (in IQ2_XXS `token_embd`, the tied output head, is
Q2_K: it has no imatrix entry), `llama-bench -ngl 99 -fa 1 -p 512 -n 128 -d 0,8192 -r 3` on
Unsloth's tree (b11681-mix), the same commit on both cards. `T-092`, 2026-11-23, run
`runs/T-092-quant-ladder/` on each machine. Sources: `unsloth/Qwen3.5-4B-GGUF` BF16 at
`e87f176`, the imatrix `bartowski/Qwen_Qwen3.5-4B-GGUF` at `4168f45`. Kept apart per card as
`bench/README.md#cards` keeps runs apart; the last two columns are
tg128 at depth 0 times the file size, against the card's bandwidth. Quality is not measured here.

### RTX 4060 Ti

Natively, against the measured 280 GB/s. F16 and BF16 (8 GB) do not fit.

| Type | MiB | pp512 d0 · d8k | tg128 d0 · d8k | tg x size GB/s | of 280 GB/s |
| --- | --- | --- | --- | --- | --- |
| IQ2_XXS | 1080 | 5804 · 5137 | 151.0 · 131.1 | 171 | 61 % |
| Q2_K | 1319 | 4135 · 3759 | 133.6 · 118.0 | 185 | 66 % |
| IQ4_XS | 2133 | 5878 · 5153 | 97.7 · 89.2 | 219 | 78 % |
| MXFP4 | 2133 | 5623 · 4947 | 96.9 · 88.5 | 217 | 77 % |
| NVFP4 | 2259 | 4880 · 4382 | 93.1 · 85.4 | 221 | 79 % |
| Q4_0 | 2259 | 5889 · 5160 | 93.3 · 85.6 | 221 | 79 % |
| Q4_K | 2259 | 5466 · 4819 | 92.8 · 85.1 | 220 | 79 % |
| Q6_K | 3293 | 4908 · 4377 | 68.0 · 63.7 | 235 | 84 % |
| Q8_0 | 4264 | 5442 · 4803 | 54.4 · 51.7 | 243 | 87 % |

Spread at most 6.1 % (IQ2_XXS), otherwise under 4 %.

- **Decode follows size.** From 4 bit up every type sits at 77-87 % of the bandwidth, rising
  with size: no format here has a slow decode path, and Q8_0 buys nothing per byte that a 4-bit
  type does not. At 2 bit the bandwidth share drops to 61-66 %, so the halved bytes give +40-60 %
  decode, not +100 %.
- **Prefill is where formats differ**: Q2_K (-30 % against Q4_0), NVFP4 and Q6_K (-17 %) are the
  slow ones; IQ4_XS and Q4_0 the fastest.
- **Quantizing with an imatrix is not bit-reproducible across machines**: the six imatrix types
  differ in sha256 from the same quantization on another box (same sizes to the byte), the three
  without one (MXFP4, NVFP4, Q8_0) are identical.

### V100 32 GB

The card otherwise empty (checked every 5 s; a first run with another server on it was
discarded), against the nominal 900 GB/s:

| Type | MiB | pp512 d0 · d8k | tg128 d0 · d8k | tg x size GB/s | of 900 GB/s |
| --- | --- | --- | --- | --- | --- |
| IQ2_XXS | 1080 | 3746 · 3026 | 142.8 · 135.8 | 162 | 18 % |
| Q2_K | 1319 | 4736 · 3573 | 153.8 · 145.7 | 213 | 24 % |
| IQ4_XS | 2133 | 4431 · 3389 | 150.6 · 143.3 | 337 | 37 % |
| MXFP4 | 2133 | 4451 · 3411 | 138.7 · 132.1 | 310 | 34 % |
| NVFP4 | 2259 | 1299 · 1190 | 119.2 · 114.5 | 282 | 31 % |
| Q4_0 | 2259 | 4467 · 3417 | 145.6 · 138.5 | 345 | 38 % |
| Q4_K | 2259 | 4443 · 3404 | 149.0 · 141.4 | 353 | 39 % |
| Q6_K | 3293 | 4696 · 3554 | 117.8 · 113.1 | 407 | 45 % |
| Q8_0 | 4264 | 5077 · 3762 | 104.8 · 101.1 | 469 | 52 % |
| BF16 | 8023 | 1521 · 1375 | 77.5 · 75.5 | 652 | 72 % |
| F16 | 8023 | 5944 · 4214 | 77.6 · 75.6 | 653 | 73 % |

- **Decode has a floor**, ~150 tok/s (~6.5 ms per token) for this 4B: below 2.3 GB the size
  does not matter, IQ2_XXS is no faster than Q4_K. Size bites from Q6_K up; only 16 bit gets
  near the bandwidth.
- **No hardware, no speed**: Volta has no FP4 and no BF16. NVFP4 prefills at 29 % of Q4_K and
  decodes 20 % slower; BF16 prefills at 26 % of F16 (decode equal, both bandwidth-bound). MXFP4,
  also FP4, runs as fast as Q4_0.
- Q8_0, the int8 case, prefills fastest of the quants (+14 % over Q4_K); F16 fastest of all
  (tensor cores through cuBLAS).
- **The prefill column is the dequantize kernel, not MMQ** (read from the source, `T-095`). On an
  NVIDIA card with FP16 tensor cores but no Turing MMA, Volta, a dense matmul of 64 columns or more
  dequantizes the weights to F16 and runs cuBLAS (`ggml_cuda_should_use_mmq`,
  `MMQ_DP4A_MAX_BATCH_SIZE` 64), so pp512 here ranks each type's dequantize kernel; NVFP4's
  launches a 32-thread block per 64 values. It does not say how fast a type's MMQ is, which is
  what MoE experts run on Unsloth's trees from b12631 (they add `|| n_experts > 0`; b11681, this
  ladder's tree, sends experts past 64 columns to cuBLAS as well). Decode is MMVQ on both paths,
  so the tg column stands.

### Both cards

- **The same format ranks differently per card.** NVFP4 costs 11 % of prefill on Ada and 71 % on
  Volta; Q2_K is Ada's slowest prefill and Volta's fastest of the small types. A format choice
  measured on one card does not carry to the other.
- **Below 4 bit pays only on the small card.** The 4060 Ti, bandwidth-bound, decodes IQ2_XXS 60 %
  faster than Q4_K; the V100 does not decode it faster at all: its floor is per-token overhead,
  not bytes. So the question the ticket started from (would Q8_0 save conversion compute) answers
  no on both: decode is bandwidth or overhead, never the format's arithmetic, except FP4 and BF16
  on Volta.
- **For the configurations:** the Q4_K, IQ4_XS and Q4_0 types the 8 GB rows use have no slow path
  on either card. NVFP4 is the one to avoid on the V100 for dense weights, and Inkling 2 Mini cannot
  avoid it: its experts are NVFP4 in every published quant
  (`docs/bench-v100.md#inkling-2-mini-profiled`). Its expert MMQ is 13 % behind MXFP4
  and 40 % behind Q4_0 (`docs/bench-v100.md#engine-levers`).

## Reproducing

The harnesses are kept under `runs/` (gitignored, not versioned):

- `runs/T-017-spec-decoding/run.sh [variant...]` - synthetic benchmark, greedy, output-hash
  checked against the baseline
- `runs/T-017-spec-practice/run.sh <none|ngram-mod>` - full pi run on the T-013 task
- `runs/T-017-spec-practice/replay.py [config...]` - replay of recorded turns, the instrument to
  use for anything this small
- `runs/T-092-quant-ladder/ladder.sh quantize|bench DIR [TYPES...]` and `summarize.py PEAK_GBS
  bench-*.jsonl` - the quant ladder

Both a roofline figure and an acceptance rate are needed to interpret a result here. tok/s alone
is not comparable across runs, because at `temp 1.0` the model decides how much work to do.
