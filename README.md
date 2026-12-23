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

- Baseline: `release://HedioKojima/mpv-win64/bleeding_edge-x86-64-v3/All-in-One-MPV-git-20261222.7z` (`我的 GCC mcfthread`, latest GCC/mcfthread build from `HedioKojima/mpv-win64` at the time of writing)
- Candidate: `release://Andarwinux/mpv-winbuild/2026-12-23-af4a2cd749/mpv-x86_64-v3-20261223-git-06749c4e69.7z` (`Andarwinux x86_64-v3 (PGO)`, latest optimized x86-64-v3 build from `Andarwinux/mpv-winbuild`)

`baseline_label` / `candidate_label` set the display names used in the report. `rounds`
(default `7`) controls the paired throughput runs, `playback_rounds` (default `3`) controls
the real-time playback CPU/memory runs, `lua_startup_rounds` (default `15`) controls the
Lua built-in script on/off startup runs, `lua_rounds` (default `7`) controls the Lua probe
microbenchmark runs, and `warmup` (default `1`) sets warmup passes.

### Artifact access (`BENCH_GH_TOKEN`)

Release assets and direct URLs need no secret. Downloading another repository's Actions
artifact needs a fine-grained PAT stored as repository secret `BENCH_GH_TOKEN` with at least
**Actions: Read** (and **Contents: Read**) on the source repository. The artifact archive is
downloaded as an outer zip and may contain a nested `.7z`, which the workflow extracts.

Results are written to the job summary and uploaded as the `mpv-bench-results` artifact
(`summary.md`, `results.json`, `sub_stress.ass`, `lua_probe.lua`).

## Scope

Benchmarks only CPU paths: software decode (H.264 / HEVC / AV1 / VP9 1080p), swscale Lanczos
upscale to 4K, libass subtitle rendering, and Lua script loading / LuaJIT / mpv Lua API /
timer responsiveness. Hosted Windows runners have no GPU, so hardware decoding and
`vo=gpu-next` performance are not measured; they also have no hardware power meter, so
playback CPU time/load and timer jitter are used as power/performance proxies.

## Throughput benchmark

Each workload runs with `vo=null --audio=no --hwdec=no --untimed`, after warmup, in alternating
A/B order. The report gives per-workload fps, paired speedup (baseline time / candidate time;
median and min–max), CPU ms/frame, binary size, and the geometric mean across paired workloads.

Note: `--load-scripts=no` only disables auto-loading user scripts from the config `scripts/`
directory; mpv built-in Lua scripts remain enabled unless their individual options are turned
off. The classic throughput/playback workloads therefore explicitly pass `--osc=no`,
`--ytdl=no`, `--load-stats-overlay=no`, `--load-console=no`, `--load-auto-profiles=no`,
`--load-select=no`, `--load-positioning=no`, `--load-commands=no`, and
`--load-context-menu=no` to measure a true **Lua scripts off** baseline.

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
## Lua script benchmark

A dedicated Lua suite runs in the same job:

1. **Startup / built-in script loading** (`lua_startup_rounds`): decode one frame with
   `--untimed`, once with all built-in Lua scripts explicitly disabled and once with the
   default set enabled (8 built-in scripts on Windows: osc, ytdl_hook, stats, console,
   auto_profiles, select, positioning, commands). Reports wall time, process CPU time and
   peak working set, plus the on−off delta and on/off ratio for each build.
2. **LuaJIT / mpv Lua API microbenchmark** (`lua_rounds`): `lua_probe.lua` runs fixed
   arithmetic, table, string and `mp.get_property` workloads, both with built-ins off and on.
   Reports script `os.clock()` timings and whole-process wall/CPU/memory. Probe output files
   are also kept in the artifact (`lua_probe_*.tsv`).
3. **Built-ins-enabled real-time playback** (`playback_rounds`): H.264 1080p, HEVC 4K and
   H.264 1080p + libass stress with default built-in Lua scripts on; plus H.264 1080p and
   HEVC 4K with an additional 5 ms periodic probe timer that queries `time-pos` on every
   tick. Reports CPU load, peak memory, callback count, gap mean/p95/max, missed-tick ratio
   and property-query latency. The report also compares built-ins on vs the classic
   playback rows (explicitly off) within each build.

The Windows `GetProcessTimes` / `GetProcessMemoryInfo` APIs and runner details are identical
to the classic playback benchmark.
