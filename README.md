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

- Baseline: `release://zhongfly/mpv-winbuild/2026-12-22-af4a2cd749/mpv-x86_64-v3-20261222-git-af4a2cd749.7z` (`zhongfly (Clang v3)`, the latest zhongfly release at the time of writing)
- Candidate: `release://HedioKojima/test-mpv/fixtures/mpv-x64-clang64-20261222_1228.7z` (`我的 clang64`, mirrored from `media-autobuild_suite` clang64 run 51054150880)
- Or directly from a run: `artifact://HedioKojima/media-autobuild_suite/51054150880/mpv-x64-clang64-20261222_1228.7z`

`baseline_label` / `candidate_label` set the display names used in the report. `rounds`
(default `7`) controls the paired throughput runs, `playback_rounds` (default `3`) controls
the real-time playback CPU/memory runs, and `warmup` (default `1`) sets warmup passes.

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

## Throughput benchmark

Each workload runs with `vo=null --audio=no --hwdec=no --untimed`, after warmup, in alternating
A/B order. The report gives per-workload fps, paired speedup (baseline time / candidate time;
median and min–max), CPU ms/frame, binary size, and the geometric mean across paired workloads.

## Real-time playback CPU / memory benchmark

The same two builds also play short clips at normal speed (without `--untimed`) with
`vo=null --audio=no --hwdec=no --framedrop=no`:

- H.264 1080p (10 s)
- H.264 4K (300 frames, 5 s at 60 fps; Jellyfin 4K AVC 40M sample)
- HEVC 1080p (10 s)
- HEVC 4K (300 frames, 5 s at 60 fps; Jellyfin 4K HEVC 8-bit 40M sample)
- H.264 1080p + libass stress subtitles (10 s)

For each run, Windows `GetProcessTimes` (CPU time) and `GetProcessMemoryInfo` (peak working
set) are read from the mpv process. CPU load is reported as a percentage of all logical CPUs
(Task Manager style) and as single-core percentage; memory is reported as peak MiB. Comparisons
use candidate / baseline, where `<1` means lower usage by the candidate.

Before measuring, every workload is probed on both builds with a few frames:

- both builds fail → listed under skipped workloads;
- only one build supports it (for example AV1 when the GCC build lacks dav1d) → listed in a
  separate **single-build support** table and excluded from the paired speedup;
- both support it → included in the paired comparison and geometric mean.