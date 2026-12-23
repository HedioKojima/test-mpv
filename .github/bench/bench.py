#!/usr/bin/env python3
"""Headless A/B benchmark for Windows mpv builds (run on GitHub Actions).

Compares two extracted builds on the same runner, in one job.  Each workload is
run with vo=null / audio=no / untimed so the measurement covers demux + decode +
mpv filter chain (and libass for the subtitle workload), with no GPU involved.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# Options shared by every workload.  Keep builds isolated from user config and
# make mpv decode as fast as it can, without sleeping for real playback timing.
MPV_COMMON = [
    "--no-config",
    "--load-scripts=no",
    "--vo=null",
    "--audio=no",
    "--hwdec=no",
    "--untimed",
    "--framedrop=no",
    "--msg-level=all=error",
]

WORKLOADS = [
    {
        "id": "h264_1080p",
        "desc": "H.264 1080p 软解",
        "asset": "h264_1080p.mp4",
        "frames": 600,
        "extra": [],
    },
    {
        "id": "hevc_1080p",
        "desc": "HEVC 1080p 软解",
        "asset": "hevc_1080p.mp4",
        "frames": 300,
        "extra": [],
    },
    {
        "id": "av1_1080p",
        "desc": "AV1 1080p 软解",
        "asset": "av1_1080p.mp4",
        "frames": 240,
        "extra": [],
    },
    {
        "id": "vp9_1080p",
        "desc": "VP9 1080p 软解",
        "asset": "vp9_1080p.webm",
        "frames": 300,
        "extra": [],
    },
    {
        "id": "scale_lanczos",
        "desc": "1080p H.264 + swscale lanczos 放大到 4K",
        "asset": "h264_1080p.mp4",
        "frames": 300,
        "extra": ["--vf=scale=3840:2160:flags=lanczos"],
    },
    {
        "id": "libass_stress",
        "desc": "1080p H.264 + libass 字幕渲染",
        "asset": "h264_1080p.mp4",
        "frames": 240,
        "extra": ["--vf=sub", "--sub-file={ASS}"],
    },
]

# --------------------------------------------------------------------------
# Windows process CPU time (GetProcessTimes), optional but more stable than
# wall time when the runner is noisy.
# --------------------------------------------------------------------------

if os.name == "nt":
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    class _FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
    ]
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    def _open_process(pid: int):
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        return handle or None

    def _filetime_seconds(ft: _FILETIME) -> float:
        return ((ft.dwHighDateTime << 32) | ft.dwLowDateTime) / 10_000_000

    def _read_cpu_seconds(handle) -> float | None:
        if not handle:
            return None
        creation = _FILETIME()
        exit_time = _FILETIME()
        kernel = _FILETIME()
        user = _FILETIME()
        ok = _kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel),
            ctypes.byref(user),
        )
        if not ok:
            return None
        return _filetime_seconds(kernel) + _filetime_seconds(user)

    def _close_process(handle) -> None:
        if handle:
            _kernel32.CloseHandle(handle)

else:  # pragma: no cover - allows a dry run on Linux

    def _open_process(pid: int):
        return None

    def _read_cpu_seconds(handle) -> float | None:
        return None

    def _close_process(handle) -> None:
        return None


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def find_mpv(path: Path) -> Path:
    path = path.resolve()
    if path.is_file():
        return path
    hits = sorted(path.rglob("mpv.exe"), key=lambda p: (len(p.parts), str(p).lower()))
    if not hits:
        raise SystemExit(f"mpv.exe not found under: {path}")
    return hits[0]


def get_version(exe: Path) -> list[str]:
    try:
        proc = subprocess.run(
            [str(exe), "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
        )
    except Exception as exc:  # noqa: BLE001
        return [f"<failed to get version: {exc}>"]
    raw = (proc.stdout or b"") + (proc.stderr or b"")
    lines = [line.strip() for line in raw.decode("utf-8", "replace").splitlines() if line.strip()]
    return lines[:3]


def make_stress_ass(path: Path) -> None:
    """Generate a deterministic ASS file that exercises shaping and transforms."""
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 1920",
        "PlayResY: 1080",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        "Style: Default,Arial,56,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,0,0,0,0,100,100,0,0,1,3,2,2,20,20,20,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    def stamp(seconds: float) -> str:
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        secs = seconds % 60
        return f"{hours}:{minutes:02d}:{secs:05.2f}"

    for i in range(60):
        start = i * 0.5
        end = start + 2.5
        x1 = 80 + (i * 173) % 1500
        y1 = 80 + (i * 97) % 760
        x2 = 1840 - x1
        y2 = 980 - y1
        text = (
            r"{\an7\move(%d,%d,%d,%d)\fad(150,150)"
            r"\t(0,2500,\fscx125\fscy125\frz8\1c&H00FFFF&)}"
            r"Stress %02d: AV1 mpv 1234567890 !@#%%^&*() "
            r"\N{\r}ffi fl ligature — Latin Ελληνικά Кириллица 日本語"
        ) % (x1, y1, x2, y2, i)
        lines.append(
            f"Dialogue: 0,{stamp(start)},{stamp(end)},Default,,0,0,0,,{text}"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_once(exe: Path, args: list[str], cwd: Path, timeout_s: int = 180) -> dict:
    cmd = [str(exe), *args]
    started = time.perf_counter()
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    handle = _open_process(proc.pid)
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        _close_process(handle)
        raise RuntimeError(f"mpv timed out after {timeout_s}s: {' '.join(cmd)}")
    wall_s = time.perf_counter() - started
    cpu_s = _read_cpu_seconds(handle)
    _close_process(handle)

    if proc.returncode != 0:
        output = ((stdout or b"") + (stderr or b""))[-3000:].decode("utf-8", "replace")
        raise RuntimeError(
            f"mpv exited with code {proc.returncode}: {' '.join(cmd)}\n{output}"
        )
    return {"wall_s": wall_s, "cpu_s": cpu_s}


def median(values: list[float]) -> float:
    return float(statistics.median(values))


def fmt(value: float | None, digits: int = 2) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def build_workload_args(
    workload: dict, assets_dir: Path, ass_path: Path, frames: int | None = None
) -> list[str]:
    asset = (assets_dir / workload["asset"]).resolve()
    if not asset.is_file():
        raise SystemExit(f"Missing benchmark asset: {asset}")
    args = [
        *MPV_COMMON,
        f"--frames={workload['frames'] if frames is None else frames}",
    ]
    for extra in workload["extra"]:
        args.append(extra.replace("{ASS}", str(ass_path)))
    args.append(str(asset))
    return args


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True, help="基线构建目录或 mpv.exe")
    parser.add_argument("--candidate", required=True, help="候选构建目录或 mpv.exe")
    parser.add_argument("--assets", required=True, help="测试片目录")
    parser.add_argument("--rounds", type=int, default=7, help="配对轮数")
    parser.add_argument("--warmup", type=int, default=1, help="预热次数")
    parser.add_argument("--output", default="bench-results", help="结果输出目录")
    opts = parser.parse_args()
    if opts.rounds < 1:
        parser.error("--rounds must be >= 1")
    if opts.warmup < 0:
        parser.error("--warmup must be >= 0")

    assets_dir = Path(opts.assets).resolve()
    output_dir = Path(opts.output).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    baseline_exe = find_mpv(Path(opts.baseline))
    candidate_exe = find_mpv(Path(opts.candidate))
    exes = {"baseline": baseline_exe, "candidate": candidate_exe}

    ass_path = output_dir / "sub_stress.ass"
    make_stress_ass(ass_path)

    versions = {label: get_version(exe) for label, exe in exes.items()}
    sizes = {label: exe.stat().st_size for label, exe in exes.items()}

    workload_args = {
        w["id"]: build_workload_args(w, assets_dir, ass_path) for w in WORKLOADS
    }

    def brief_error(exc: Exception) -> str:
        lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
        return lines[-1][:300] if lines else "unknown error"

    # Probe with a few frames first.  A workload that both builds cannot run
    # (for example AV1 when FFmpeg was built without dav1d/libaom) is skipped
    # instead of aborting the whole comparison.
    active_workloads = []
    skipped: list[dict] = []
    for workload in WORKLOADS:
        probe_args = build_workload_args(
            workload, assets_dir, ass_path, frames=min(5, workload["frames"])
        )
        failures = {}
        for label in ("baseline", "candidate"):
            try:
                run_once(exes[label], probe_args, exes[label].parent, timeout_s=60)
            except RuntimeError as exc:
                failures[label] = exc
        if len(failures) == 2:
            reason = brief_error(failures["baseline"])
            skipped.append(
                {"id": workload["id"], "desc": workload["desc"], "reason": reason}
            )
            print(f"[skip] {workload['id']}: both builds failed: {reason}", flush=True)
        elif failures:
            label, exc = next(iter(failures.items()))
            raise RuntimeError(
                f"probe failed for {workload['id']} ({label}): {exc}"
            )
        else:
            active_workloads.append(workload)

    if not active_workloads:
        raise SystemExit("No benchmark workload could run on either build")

    # Warm up page cache, CPU frequency and mpv startup.  Results are discarded.
    for _ in range(opts.warmup):
        for workload in active_workloads:
            for label in ("baseline", "candidate"):
                run_once(exes[label], workload_args[workload["id"]], exes[label].parent)

    records = {
        w["id"]: {"baseline": [], "candidate": []} for w in active_workloads
    }
    for round_idx in range(opts.rounds):
        order = list(active_workloads)
        if round_idx % 2 == 1:
            order.reverse()
        for workload in order:
            labels = ["baseline", "candidate"]
            if round_idx % 2 == 1:
                labels.reverse()  # ABBA ordering cancels linear drift
            for label in labels:
                result = run_once(
                    exes[label], workload_args[workload["id"]], exes[label].parent
                )
                records[workload["id"]][label].append(result)
                print(
                    f"[{round_idx + 1}/{opts.rounds}] {workload['id']} "
                    f"{label}: {result['wall_s']:.3f}s"
                    + (
                        f" (cpu {result['cpu_s']:.3f}s)"
                        if result["cpu_s"] is not None
                        else ""
                    ),
                    flush=True,
                )

    summaries = []
    for workload in active_workloads:
        wid = workload["id"]
        frames = workload["frames"]
        base_runs = records[wid]["baseline"]
        cand_runs = records[wid]["candidate"]
        base_walls = [r["wall_s"] for r in base_runs]
        cand_walls = [r["wall_s"] for r in cand_runs]
        base_wall = median(base_walls)
        cand_wall = median(cand_walls)

        paired = sorted(b / c for b, c in zip(base_walls, cand_walls))
        paired_median = median(paired)

        base_cpu_list = [r["cpu_s"] for r in base_runs if r["cpu_s"] is not None]
        cand_cpu_list = [r["cpu_s"] for r in cand_runs if r["cpu_s"] is not None]
        base_cpu_ms = (
            median(base_cpu_list) / frames * 1000.0 if base_cpu_list else None
        )
        cand_cpu_ms = (
            median(cand_cpu_list) / frames * 1000.0 if cand_cpu_list else None
        )

        summaries.append(
            {
                "id": wid,
                "desc": workload["desc"],
                "frames": frames,
                "baseline": {
                    "fps": frames / base_wall,
                    "wall_s": base_walls,
                    "cpu_s": [r["cpu_s"] for r in base_runs],
                    "cpu_ms_per_frame": base_cpu_ms,
                },
                "candidate": {
                    "fps": frames / cand_wall,
                    "wall_s": cand_walls,
                    "cpu_s": [r["cpu_s"] for r in cand_runs],
                    "cpu_ms_per_frame": cand_cpu_ms,
                },
                "paired_speedup": {
                    "values": paired,
                    "median": paired_median,
                    "min": paired[0],
                    "max": paired[-1],
                },
            }
        )

    geomean = math.exp(
        sum(math.log(s["paired_speedup"]["median"]) for s in summaries)
        / len(summaries)
    )

    result = {
        "baseline_exe": str(baseline_exe),
        "candidate_exe": str(candidate_exe),
        "baseline_size": sizes["baseline"],
        "candidate_size": sizes["candidate"],
        "versions": versions,
        "rounds": opts.rounds,
        "warmup": opts.warmup,
        "workloads": summaries,
        "skipped": skipped,
        "geomean_speedup": geomean,
    }
    (output_dir / "results.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    md: list[str] = []
    md.append("## mpv A/B benchmark")
    md.append("")
    md.append(f"- Baseline: `{baseline_exe}` ({sizes['baseline']:,} bytes)")
    md.append(f"- Candidate: `{candidate_exe}` ({sizes['candidate']:,} bytes)")
    md.append(
        f"- {opts.rounds} paired rounds (+{opts.warmup} warmup), "
        "alternating A/B order; `vo=null --untimed --audio=no --hwdec=no`"
    )
    md.append("")
    md.append("```")
    md.append("baseline : " + " | ".join(versions["baseline"]))
    md.append("candidate: " + " | ".join(versions["candidate"]))
    md.append("```")
    md.append("")
    md.append(
        "加速比 = 基线耗时 / 候选耗时，> 1 表示候选更快；"
        "“配对区间”是逐轮配对加速比的最小–最大。"
    )
    md.append("")
    md.append(
        "| 场景 | 帧数 | 基线 fps | 候选 fps | 候选/基线（配对中位） | 配对区间 | 基线 CPU ms/帧 | 候选 CPU ms/帧 |"
    )
    md.append("|---|---:|---:|---:|---:|---:|---:|---:|")
    for s in summaries:
        pct = (s["paired_speedup"]["median"] - 1.0) * 100.0
        md.append(
            "| {desc} | {frames} | {bfps:.1f} | {cfps:.1f} | {speed:.3f}× ({pct:+.1f}%) | "
            "{lo:.3f}–{hi:.3f} | {bcpu} | {ccpu} |".format(
                desc=s["desc"],
                frames=s["frames"],
                bfps=s["baseline"]["fps"],
                cfps=s["candidate"]["fps"],
                speed=s["paired_speedup"]["median"],
                pct=pct,
                lo=s["paired_speedup"]["min"],
                hi=s["paired_speedup"]["max"],
                bcpu=fmt(s["baseline"]["cpu_ms_per_frame"]),
                ccpu=fmt(s["candidate"]["cpu_ms_per_frame"]),
            )
        )
    md.append("")
    md.append(
        f"**几何平均加速比：{geomean:.3f}× ({(geomean - 1.0) * 100.0:+.1f}%)**"
    )
    md.append("")
    if skipped:
        md.append("跳过的场景（两个构建都无法运行）：")
        md.append("")
        for item in skipped:
            md.append(f"- {item['desc']}: {item['reason']}")
        md.append("")

    summary_text = "\n".join(md)
    (output_dir / "summary.md").write_text(summary_text, encoding="utf-8")

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as fh:
            fh.write(summary_text)

    print()
    print(summary_text)
    return 0


if __name__ == "__main__":
    sys.exit(main())