# test-mpv

Headless A/B benchmark for Windows mpv builds, run on GitHub Actions (`windows-latest`).
It is intended to compare **different compilation pipelines** (for example the GCC/mcfthread
build from `HedioKojima/mpv-win64` against the MSYS2 Clang64 build from
`HedioKojima/media-autobuild_suite`) in the same job on the same runner.

## Run

Actions → **Benchmark mpv** → Run workflow. Each build is described by one spec string:

| Spec | Meaning |
|---|---|
| `release://owner/repo/tag/asset` | Public GitHub Release asset, downloaded via `github.com/.../releases/download/...` |
| `artifact://owner/repo/run_id/artifact_name` | GitHub Actions artifact uploaded by a workflow run (requires repo secret `BENCH_GH_TOKEN`) |
| `https://...` | Direct public download URL |

Examples:

- Baseline: `release://HedioKojima/mpv-win64/bleeding_edge-x86-64-v3/All-in-One-MPV-git-20261222.7z` (`GCC + mcfthread`)
- Candidate: `release://HedioKojima/test-mpv/fixtures/mpv-x64-clang64-20261222_1228.7z` (`Clang64`)
- Or directly from a run: `artifact://HedioKojima/media-autobuild_suite/51054150880/mpv-x64-clang64-20261222_1228.7z`

`baseline_label` / `candidate_label` set the display names used in the report. `rounds`
(default `7`) and `warmup` (default `1`) control the paired runs.

### Artifact access (`BENCH_GH_TOKEN`)

Release assets and direct URLs need no secret. Downloading another repository's Actions
artifact needs a fine-grained PAT stored as repository secret `BENCH_GH_TOKEN` with at least
**Actions: Read** (and **Contents: Read**) on the source repository. The artifact archive is
downloaded as an outer zip and may contain a nested `.7z`, which the workflow extracts.

Results are written to the job summary and uploaded as the `mpv-bench-results` artifact
(`summary.md`, `results.json`, `sub_stress.ass`).

## Scope

Benchmarks only CPU paths: software decode (H.264 / HEVC / AV1 / VP9 1080p), swscale Lanczos
upscale to 4K, and libass subtitle rendering. Hosted Windows runners have no GPU, so hardware
decoding and `vo=gpu-next` performance are not measured.

Each workload runs with `vo=null --audio=no --hwdec=no --untimed`, after warmup, in alternating
A/B order. The report gives per-workload fps, paired speedup (baseline time / candidate time;
median and min–max), CPU ms/frame, binary size, and the geometric mean across paired workloads.

Before measuring, every workload is probed on both builds with a few frames:

- both builds fail → listed under skipped workloads;
- only one build supports it (for example AV1 when the GCC build lacks dav1d) → listed in a
  separate **single-build support** table and excluded from the paired speedup;
- both support it → included in the paired comparison and geometric mean.