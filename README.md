# test-mpv

Headless A/B benchmark for `HedioKojima/mpv-win64` builds, run on GitHub Actions (`windows-latest`).

## Run

Actions → **Benchmark mpv** → Run workflow, for example:

- `source_repo`: `HedioKojima/mpv-win64`
- `baseline_tag`: `bleeding_edge-x86-64-v3`
- `baseline_asset`: `All-in-One-MPV-git-20261217.7z`
- `candidate_tag`: `bleeding_edge-x86-64-v3`
- `candidate_asset`: `All-in-One-MPV-git-20261222.7z`
- `rounds`: `7` (default)
- `warmup`: `1` (default)

Results are written to the job summary and uploaded as the `mpv-bench-results` artifact (`summary.md`, `results.json`, `sub_stress.ass`).

## Scope

Benchmarks only CPU paths: software decode (H.264 / HEVC / AV1 / VP9 1080p), swscale Lanczos upscale to 4K, and libass subtitle rendering. Hosted Windows runners have no GPU, so hardware decoding and `vo=gpu-next` performance are not measured.

Each workload runs with `vo=null --audio=no --hwdec=no --untimed`, after warmup, in alternating A/B order. The report gives per-workload fps, paired speedup (baseline time / candidate time; median and min–max), CPU ms/frame, binary size, and the geometric mean across workloads.