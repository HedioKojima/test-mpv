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
import threading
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

# Real-time playback workloads: same options as MPV_COMMON but *without*
# --untimed, so mpv paces playback at normal speed.  Used to measure average
# CPU load and peak memory during playback.
PLAYBACK_COMMON = [
    "--no-config",
    "--load-scripts=no",
    "--vo=null",
    "--audio=no",
    "--hwdec=no",
    "--framedrop=no",
    "--msg-level=all=error",
]

PLAYBACK_WORKLOADS = [
    {
        "id": "playback_h264_1080p",
        "desc": "H.264 1080p 实时软解播放",
        "asset": "h264_1080p.mp4",
        "frames": 600,
        "extra": [],
    },
    {
        "id": "playback_h264_4k",
        "desc": "H.264 4K 实时软解播放",
        "asset": "h264_4k.mp4",
        "frames": 300,
        "extra": [],
    },
    {
        "id": "playback_hevc_1080p",
        "desc": "HEVC 1080p 实时软解播放",
        "asset": "hevc_1080p.mp4",
        "frames": 300,
        "extra": [],
    },
    {
        "id": "playback_hevc_4k",
        "desc": "HEVC 4K 实时软解播放",
        "asset": "hevc_4k.mp4",
        "frames": 300,
        "extra": [],
    },
    {
        "id": "playback_libass",
        "desc": "H.264 1080p + libass 实时字幕播放",
        "asset": "h264_1080p.mp4",
        "frames": 600,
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
    _psapi = ctypes.WinDLL("psapi", use_last_error=True)
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _PROCESS_VM_READ = 0x0010

    class _FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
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
    _psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
        wintypes.DWORD,
    ]
    _psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

    def _open_process(pid: int):
        access = _PROCESS_QUERY_LIMITED_INFORMATION | _PROCESS_VM_READ
        handle = _kernel32.OpenProcess(access, False, pid)
        if not handle:
            handle = _kernel32.OpenProcess(
                _PROCESS_QUERY_LIMITED_INFORMATION, False, pid
            )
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

    def _read_memory(handle) -> dict | None:
        if not handle:
            return None
        pmc = _PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        ok = _psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb)
        if not ok:
            return None
        return {
            "working_set_bytes": int(pmc.WorkingSetSize),
            "peak_working_set_bytes": int(pmc.PeakWorkingSetSize),
            "pagefile_bytes": int(pmc.PagefileUsage),
            "peak_pagefile_bytes": int(pmc.PeakPagefileUsage),
        }

    def _close_process(handle) -> None:
        if handle:
            _kernel32.CloseHandle(handle)

else:  # pragma: no cover - allows a dry run on Linux

    def _open_process(pid: int):
        return None

    def _read_cpu_seconds(handle) -> float | None:
        return None

    def _read_memory(handle) -> dict | None:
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
    return lines[:4]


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


def run_once(
    exe: Path,
    args: list[str],
    cwd: Path,
    timeout_s: int = 180,
    monitor_memory: bool = False,
) -> dict:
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

    stop_event = threading.Event()
    memory_samples: list[int] = []
    monitor_thread = None

    def _sample_memory() -> None:
        while not stop_event.is_set():
            info = _read_memory(handle)
            if info:
                memory_samples.append(info["working_set_bytes"])
            stop_event.wait(0.05)

    if monitor_memory and handle:
        monitor_thread = threading.Thread(target=_sample_memory, daemon=True)
        monitor_thread.start()

    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        stdout, stderr = proc.communicate()
    wall_s = time.perf_counter() - started
    stop_event.set()
    if monitor_thread is not None:
        monitor_thread.join(timeout=1.0)

    cpu_s = _read_cpu_seconds(handle)
    memory_final = _read_memory(handle) if monitor_memory else None
    _close_process(handle)

    if timed_out:
        raise RuntimeError(f"mpv timed out after {timeout_s}s: {' '.join(cmd)}")
    if proc.returncode != 0:
        output = ((stdout or b"") + (stderr or b""))[-3000:].decode("utf-8", "replace")
        raise RuntimeError(
            f"mpv exited with code {proc.returncode}: {' '.join(cmd)}\n{output}"
        )

    memory_peak = None
    if monitor_memory:
        candidates = []
        if memory_final:
            candidates.append(memory_final["peak_working_set_bytes"])
        if memory_samples:
            candidates.append(max(memory_samples))
        if candidates:
            memory_peak = max(candidates)

    return {
        "wall_s": wall_s,
        "cpu_s": cpu_s,
        "memory_peak_bytes": memory_peak,
    }


def median(values: list[float]) -> float:
    return float(statistics.median(values))


def fmt(value: float | None, digits: int = 2) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def md_cell(value: object) -> str:
    return str(value).replace("\n", " ").replace("|", "\\|")


def build_workload_args(
    workload: dict,
    assets_dir: Path,
    ass_path: Path,
    frames: int | None = None,
    common: list[str] | None = None,
) -> list[str]:
    asset = (assets_dir / workload["asset"]).resolve()
    if not asset.is_file():
        raise SystemExit(f"Missing benchmark asset: {asset}")
    args = [
        *(MPV_COMMON if common is None else common),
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
    parser.add_argument("--baseline-label", default="baseline", help="基线展示名称")
    parser.add_argument("--candidate-label", default="candidate", help="候选展示名称")
    parser.add_argument("--baseline-source", default="", help="基线来源说明")
    parser.add_argument("--candidate-source", default="", help="候选来源说明")
    parser.add_argument("--assets", required=True, help="测试片目录")
    parser.add_argument("--rounds", type=int, default=7, help="配对轮数")
    parser.add_argument(
        "--playback-rounds", type=int, default=3, help="实时播放资源测试轮数"
    )
    parser.add_argument("--warmup", type=int, default=1, help="预热次数")
    parser.add_argument("--output", default="bench-results", help="结果输出目录")
    opts = parser.parse_args()
    if opts.rounds < 1:
        parser.error("--rounds must be >= 1")
    if opts.playback_rounds < 1:
        parser.error("--playback-rounds must be >= 1")
    if opts.warmup < 0:
        parser.error("--warmup must be >= 0")

    assets_dir = Path(opts.assets).resolve()
    output_dir = Path(opts.output).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    baseline_exe = find_mpv(Path(opts.baseline))
    candidate_exe = find_mpv(Path(opts.candidate))
    exes = {"baseline": baseline_exe, "candidate": candidate_exe}
    labels = {
        "baseline": opts.baseline_label.strip() or "baseline",
        "candidate": opts.candidate_label.strip() or "candidate",
    }
    sources = {
        "baseline": opts.baseline_source.strip(),
        "candidate": opts.candidate_source.strip(),
    }

    ass_path = output_dir / "sub_stress.ass"
    make_stress_ass(ass_path)

    versions = {label: get_version(exe) for label, exe in exes.items()}
    sizes = {label: exe.stat().st_size for label, exe in exes.items()}

    workload_args = {
        w["id"]: build_workload_args(w, assets_dir, ass_path) for w in WORKLOADS
    }
    playback_args = {
        w["id"]: build_workload_args(
            w, assets_dir, ass_path, common=PLAYBACK_COMMON
        )
        for w in PLAYBACK_WORKLOADS
    }
    logical_cpus = os.cpu_count() or 1

    def brief_error(exc: Exception) -> str:
        lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
        return lines[-1][:300] if lines else "unknown error"

    # Probe with a few frames first.  A workload that both builds cannot run
    # (for example AV1 when both FFmpeg builds lack dav1d/libaom) is skipped.
    # If only one build supports a workload (common when comparing different
    # compilation pipelines), record it as a single-build result outside the
    # paired speedup instead of aborting the comparison.
    active_workloads = []
    skipped: list[dict] = []
    single_support: list[dict] = []
    for workload in WORKLOADS:
        probe_args = build_workload_args(
            workload, assets_dir, ass_path, frames=min(5, workload["frames"])
        )
        failures = {}
        for label in ("baseline", "candidate"):
            try:
                run_once(exes[label], probe_args, exes[label].parent, timeout_s=60)
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                failures[label] = exc
        if len(failures) == 2:
            reason = brief_error(failures["baseline"])
            skipped.append(
                {"id": workload["id"], "desc": workload["desc"], "reason": reason}
            )
            print(f"[skip] {workload['id']}: both builds failed: {reason}", flush=True)
        elif failures:
            failed_label, exc = next(iter(failures.items()))
            supported_label = (
                "candidate" if failed_label == "baseline" else "baseline"
            )
            reason = brief_error(exc)
            single_support.append(
                {
                    "workload": workload,
                    "supported": supported_label,
                    "unsupported": failed_label,
                    "reason": reason,
                }
            )
            print(
                f"[single] {workload['id']}: only {labels[supported_label]} supports it; "
                f"{labels[failed_label]} failed: {reason}",
                flush=True,
            )
        else:
            active_workloads.append(workload)

    if not active_workloads and not single_support:
        raise SystemExit("No benchmark workload could run on either build")

    # Warm up page cache, CPU frequency and mpv startup.  Results are discarded.
    for _ in range(opts.warmup):
        for workload in active_workloads:
            for label in ("baseline", "candidate"):
                run_once(exes[label], workload_args[workload["id"]], exes[label].parent)
        for item in single_support:
            label = item["supported"]
            run_once(
                exes[label],
                workload_args[item["workload"]["id"]],
                exes[label].parent,
            )
        for workload in PLAYBACK_WORKLOADS:
            for label in ("baseline", "candidate"):
                run_once(
                    exes[label],
                    playback_args[workload["id"]],
                    exes[label].parent,
                )

    records = {
        w["id"]: {"baseline": [], "candidate": []} for w in active_workloads
    }
    single_records = {
        item["workload"]["id"]: [] for item in single_support
    }
    for round_idx in range(opts.rounds):
        order = list(active_workloads)
        if round_idx % 2 == 1:
            order.reverse()
        for workload in order:
            labels_order = ["baseline", "candidate"]
            if round_idx % 2 == 1:
                labels_order.reverse()  # ABBA ordering cancels linear drift
            for label in labels_order:
                result = run_once(
                    exes[label], workload_args[workload["id"]], exes[label].parent
                )
                records[workload["id"]][label].append(result)
                print(
                    f"[{round_idx + 1}/{opts.rounds}] {workload['id']} "
                    f"{labels[label]}: {result['wall_s']:.3f}s"
                    + (
                        f" (cpu {result['cpu_s']:.3f}s)"
                        if result["cpu_s"] is not None
                        else ""
                    ),
                    flush=True,
                )
        for item in single_support:
            workload = item["workload"]
            label = item["supported"]
            result = run_once(
                exes[label], workload_args[workload["id"]], exes[label].parent
            )
            single_records[workload["id"]].append(result)
            print(
                f"[{round_idx + 1}/{opts.rounds}] {workload['id']} "
                f"{labels[label]} (single): {result['wall_s']:.3f}s"
                + (
                    f" (cpu {result['cpu_s']:.3f}s)"
                    if result["cpu_s"] is not None
                    else ""
                ),
                flush=True,
            )

    playback_records = {
        w["id"]: {"baseline": [], "candidate": []} for w in PLAYBACK_WORKLOADS
    }
    for round_idx in range(opts.playback_rounds):
        order = list(PLAYBACK_WORKLOADS)
        if round_idx % 2 == 1:
            order.reverse()
        for workload in order:
            labels_order = ["baseline", "candidate"]
            if round_idx % 2 == 1:
                labels_order.reverse()
            for label in labels_order:
                result = run_once(
                    exes[label],
                    playback_args[workload["id"]],
                    exes[label].parent,
                    monitor_memory=True,
                )
                playback_records[workload["id"]][label].append(result)
                cpu_pct = (
                    result["cpu_s"] / result["wall_s"] / logical_cpus * 100.0
                    if result["cpu_s"] is not None and result["wall_s"] > 0
                    else None
                )
                mem_mib = (
                    result["memory_peak_bytes"] / 1024 / 1024
                    if result["memory_peak_bytes"] is not None
                    else None
                )
                print(
                    f"[playback {round_idx + 1}/{opts.playback_rounds}] "
                    f"{workload['id']} {labels[label]}: "
                    f"wall {result['wall_s']:.2f}s, "
                    f"cpu {fmt(cpu_pct, 1)}% total, "
                    f"mem {fmt(mem_mib, 1)} MiB",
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

    single_results = []
    for item in single_support:
        workload = item["workload"]
        wid = workload["id"]
        frames = workload["frames"]
        supported = item["supported"]
        unsupported = item["unsupported"]
        runs = single_records[wid]
        walls = [r["wall_s"] for r in runs]
        wall = median(walls)
        cpu_list = [r["cpu_s"] for r in runs if r["cpu_s"] is not None]
        cpu_ms = median(cpu_list) / frames * 1000.0 if cpu_list else None
        single_results.append(
            {
                "id": wid,
                "desc": workload["desc"],
                "frames": frames,
                "supported": supported,
                "supported_label": labels[supported],
                "unsupported": unsupported,
                "unsupported_label": labels[unsupported],
                "unsupported_reason": item["reason"],
                "fps": frames / wall,
                "wall_s": walls,
                "cpu_s": [r["cpu_s"] for r in runs],
                "cpu_ms_per_frame": cpu_ms,
            }
        )

    def summarize_playback_side(runs: list[dict]) -> dict:
        walls = [r["wall_s"] for r in runs]
        cpu_cores_list = [
            r["cpu_s"] / r["wall_s"]
            for r in runs
            if r["cpu_s"] is not None and r["wall_s"] > 0
        ]
        mem_list = [
            r["memory_peak_bytes"]
            for r in runs
            if r["memory_peak_bytes"] is not None
        ]
        cpu_cores = median(cpu_cores_list) if cpu_cores_list else None
        mem_peak = median(mem_list) if mem_list else None
        return {
            "wall_s": walls,
            "wall_s_median": median(walls),
            "cpu_s": [r["cpu_s"] for r in runs],
            "cpu_cores": cpu_cores,
            "cpu_percent_total": (
                cpu_cores / logical_cpus * 100.0 if cpu_cores is not None else None
            ),
            "cpu_percent_single_core": (
                cpu_cores * 100.0 if cpu_cores is not None else None
            ),
            "memory_peak_bytes": mem_peak,
            "memory_peak_bytes_values": mem_list,
            "memory_peak_mib": (
                mem_peak / 1024.0 / 1024.0 if mem_peak is not None else None
            ),
        }

    playback_results = []
    for workload in PLAYBACK_WORKLOADS:
        wid = workload["id"]
        base_stats = summarize_playback_side(playback_records[wid]["baseline"])
        cand_stats = summarize_playback_side(playback_records[wid]["candidate"])
        cpu_ratio = (
            cand_stats["cpu_cores"] / base_stats["cpu_cores"]
            if cand_stats["cpu_cores"] is not None
            and base_stats["cpu_cores"] not in (None, 0)
            else None
        )
        memory_ratio = (
            cand_stats["memory_peak_bytes"] / base_stats["memory_peak_bytes"]
            if cand_stats["memory_peak_bytes"] is not None
            and base_stats["memory_peak_bytes"] not in (None, 0)
            else None
        )
        playback_results.append(
            {
                "id": wid,
                "desc": workload["desc"],
                "frames": workload["frames"],
                "baseline": base_stats,
                "candidate": cand_stats,
                "cpu_ratio": cpu_ratio,
                "memory_ratio": memory_ratio,
            }
        )

    geomean = (
        math.exp(
            sum(math.log(s["paired_speedup"]["median"]) for s in summaries)
            / len(summaries)
        )
        if summaries
        else None
    )

    result = {
        "baseline_exe": str(baseline_exe),
        "candidate_exe": str(candidate_exe),
        "baseline_label": labels["baseline"],
        "candidate_label": labels["candidate"],
        "baseline_source": sources["baseline"],
        "candidate_source": sources["candidate"],
        "baseline_size": sizes["baseline"],
        "candidate_size": sizes["candidate"],
        "versions": versions,
        "rounds": opts.rounds,
        "warmup": opts.warmup,
        "playback_rounds": opts.playback_rounds,
        "logical_cpus": logical_cpus,
        "workloads": summaries,
        "single_supported": single_results,
        "skipped": skipped,
        "playback": playback_results,
        "geomean_speedup": geomean,
    }
    (output_dir / "results.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    def fmt_playback_cpu(stats: dict) -> str:
        if stats["cpu_percent_total"] is None:
            return "-"
        return (
            f"{stats['cpu_percent_total']:.1f}% / "
            f"{stats['cpu_percent_single_core']:.1f}%"
        )

    def fmt_playback_mem(stats: dict) -> str:
        if stats["memory_peak_mib"] is None:
            return "-"
        return f"{stats['memory_peak_mib']:.1f} MiB"

    def fmt_ratio(ratio: float | None) -> str:
        if ratio is None:
            return "-"
        return f"{ratio:.3f}× ({(ratio - 1.0) * 100.0:+.1f}%)"

    md: list[str] = []
    md.append("## mpv A/B benchmark")
    md.append("")
    md.append(
        f"- 基线（{labels['baseline']}）: `{baseline_exe}` "
        f"({sizes['baseline']:,} bytes)"
    )
    if sources["baseline"]:
        md.append(f"  - 来源: `{sources['baseline']}`")
    md.append(
        f"- 候选（{labels['candidate']}）: `{candidate_exe}` "
        f"({sizes['candidate']:,} bytes)"
    )
    if sources["candidate"]:
        md.append(f"  - 来源: `{sources['candidate']}`")
    md.append(
        f"- {opts.rounds} paired rounds (+{opts.warmup} warmup), "
        "alternating A/B order; `vo=null --untimed --audio=no --hwdec=no`"
    )
    md.append("")
    md.append("```")
    md.append(f"{labels['baseline']}: " + " | ".join(versions["baseline"]))
    md.append(f"{labels['candidate']}: " + " | ".join(versions["candidate"]))
    md.append("```")
    md.append("")
    if summaries:
        md.append(
            "加速比 = 基线耗时 / 候选耗时，> 1 表示候选更快；"
            "“配对区间”是逐轮配对加速比的最小–最大。"
        )
        md.append("")
        md.append(
            "| 场景 | 帧数 | {b} fps | {c} fps | {c}/{b}（配对中位） | 配对区间 | "
            "{b} CPU ms/帧 | {c} CPU ms/帧 |".format(
                b=md_cell(labels["baseline"]),
                c=md_cell(labels["candidate"]),
            )
        )
        md.append("|---|---:|---:|---:|---:|---:|---:|---:|")
        for s in summaries:
            pct = (s["paired_speedup"]["median"] - 1.0) * 100.0
            md.append(
                "| {desc} | {frames} | {bfps:.1f} | {cfps:.1f} | {speed:.3f}× ({pct:+.1f}%) | "
                "{lo:.3f}–{hi:.3f} | {bcpu} | {ccpu} |".format(
                    desc=md_cell(s["desc"]),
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
    else:
        md.append("没有双方都能运行的场景，因此没有配对加速比。")
    md.append("")
    md.append(
        f"### 实时软解播放：CPU 占用与内存占用（{opts.playback_rounds} 轮中位，"
        f"+{opts.warmup} warmup）"
    )
    md.append("")
    md.append(
        "正常速度播放（不加 `--untimed`），"
        "`vo=null --audio=no --hwdec=no --framedrop=no`；"
        "CPU 占用 = mpv 进程 CPU 时间 / 墙钟时间，整机百分比按 "
        f"{logical_cpus} 个逻辑 CPU 计算，斜杠后为单核百分比；"
        "内存为进程峰值 Working Set。CPU/内存对比 = 候选 / 基线，<1 表示候选占用更低。"
    )
    md.append("")
    md.append(
        "| 场景 | 帧数 | {b} CPU（整机/单核） | {c} CPU（整机/单核） | CPU 对比 | "
        "{b} 内存峰值 | {c} 内存峰值 | 内存对比 |".format(
            b=md_cell(labels["baseline"]),
            c=md_cell(labels["candidate"]),
        )
    )
    md.append("|---|---:|---:|---:|---:|---:|---:|---:|")
    for s in playback_results:
        md.append(
            "| {desc} | {frames} | {bcpu} | {ccpu} | {cpu_ratio} | "
            "{bmem} | {cmem} | {mem_ratio} |".format(
                desc=md_cell(s["desc"]),
                frames=s["frames"],
                bcpu=fmt_playback_cpu(s["baseline"]),
                ccpu=fmt_playback_cpu(s["candidate"]),
                cpu_ratio=fmt_ratio(s["cpu_ratio"]),
                bmem=fmt_playback_mem(s["baseline"]),
                cmem=fmt_playback_mem(s["candidate"]),
                mem_ratio=fmt_ratio(s["memory_ratio"]),
            )
        )
    md.append("")
    if single_results:
        md.append("仅一个构建支持的场景（不参与加速比）：")
        md.append("")
        md.append("| 场景 | 支持构建 | fps | CPU ms/帧 | 不支持的构建 | 失败原因 |")
        md.append("|---|---|---:|---:|---|---|")
        for s in single_results:
            md.append(
                "| {desc} | {ok} | {fps:.1f} | {cpu} | {bad} | {reason} |".format(
                    desc=md_cell(s["desc"]),
                    ok=md_cell(s["supported_label"]),
                    fps=s["fps"],
                    cpu=fmt(s["cpu_ms_per_frame"]),
                    bad=md_cell(s["unsupported_label"]),
                    reason=md_cell(s["unsupported_reason"]),
                )
            )
        md.append("")
    if skipped:
        md.append("跳过的场景（两个构建都无法运行）：")
        md.append("")
        for item in skipped:
            md.append(f"- {md_cell(item['desc'])}: {md_cell(item['reason'])}")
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