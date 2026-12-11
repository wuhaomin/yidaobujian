import argparse
import json
import math
import os
import random
import shutil
import subprocess
import sys
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from threading import Event, Thread
from typing import Any, Callable, Dict, List, Optional


VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".flv", ".webm"}
NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
APP_DIR = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent


def get_binary(name: str) -> str:
    filename = f"{name}.exe" if sys.platform == "win32" else name
    locations = [APP_DIR, APP_DIR / "bin"]
    if hasattr(sys, "_MEIPASS"):
        locations.insert(0, Path(sys._MEIPASS) / "bin")
    locations.extend(Path(directory) for directory in os.get_exec_path() if directory)
    if sys.platform == "darwin":
        locations.extend((Path("/opt/homebrew/bin"), Path("/usr/local/bin")))
    elif sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        locations.append(Path(os.environ["LOCALAPPDATA"]) / "Microsoft" / "WinGet" / "Links")
    for directory in locations:
        candidate = shutil.which(str((directory / filename).absolute()))
        if candidate:
            return candidate
    raise FileNotFoundError(f"未检测到 {filename}")


def master_to_sliders(master_pct: float) -> Dict[str, Any]:
    """根据总强度 (0~100) 计算 6 个无极子滑块的联动推荐值"""
    t = max(0.0, min(100.0, float(master_pct))) / 100.0
    # 0% -> CQ 15, 40% -> CQ 16, 100% -> CQ 20 (始终保持较高可用画质)
    cq = int(round(15 + (t / 0.4) * 1.0)) if t <= 0.4 else int(round(16 + ((t - 0.4) / 0.6) * 4.0))
    # 0% -> 0%, 40% -> 5.0%, 100% -> 10.5%
    motion_crop_pct = round(t * 10.5 if t <= 0.4 else 4.2 + (t - 0.4) * 10.5, 1)
    if abs(master_pct - 40.0) < 0.5:
        motion_crop_pct = 5.0
    # 0% -> 0%, 40% -> 25%, 100% -> 85%
    color_light_pct = int(round(t * 62.5 if t <= 0.4 else 25 + (t - 0.4) * 100))
    # 0% -> 0%, 40% -> 4.0%, 100% -> 8.5%
    speed_ramp_pct = round(t * 10.0 if t <= 0.4 else 4.0 + (t - 0.4) * 7.5, 1)
    # 0% -> 0%, 40% -> 40%, 100% -> 95%
    audio_pct = int(round(t * 95)) if abs(master_pct - 40.0) >= 0.5 else 40
    # 音画偏移默认保守：<=50% 为 0ms（保口播），>50% 线性增加到 50ms
    audio_offset_ms = 0 if t <= 0.5 else int(round((t - 0.5) * 100))
    return {
        "cq": max(14, min(24, cq)),
        "motion_crop_pct": max(0.0, min(12.0, motion_crop_pct)),
        "color_light_pct": max(0, min(100, color_light_pct)),
        "speed_ramp_pct": max(0.0, min(10.0, speed_ramp_pct)),
        "audio_pct": max(0, min(100, audio_pct)),
        "audio_offset_ms": max(0, min(80, audio_offset_ms)),
    }


def check_ffmpeg() -> None:
    try:
        for binary in ("ffmpeg", "ffprobe"):
            get_binary(binary)
    except FileNotFoundError as exc:
        sys.exit(f"[错误] {exc}，请先安装 FFmpeg 并将其加入系统 PATH。")


def make_even(n: int) -> int:
    return max(2, n - (n % 2))


def probe_video(input_path: Path) -> Dict[str, Any]:
    cmd = [
        get_binary("ffprobe"),
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(input_path),
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
        check=True,
        **NO_WINDOW,
    )
    data = json.loads(res.stdout)

    v_stream = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    if not v_stream:
        raise ValueError(f"未找到视频流: {input_path}")

    a_stream = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)

    width = int(v_stream["width"])
    height = int(v_stream["height"])
    rotation = 0
    for side in v_stream.get("side_data_list", []):
        if "rotation" in side:
            rotation = abs(int(side["rotation"]))
    if rotation in (90, 270):
        width, height = height, width

    fps_str = v_stream.get("r_frame_rate") or v_stream.get("avg_frame_rate") or "30/1"
    try:
        fps = float(Fraction(fps_str))
    except Exception:
        fps = 30.0
    if fps <= 1.0 or fps > 240.0:
        fps = 30.0

    duration = float(data.get("format", {}).get("duration") or v_stream.get("duration") or 0.0)
    sample_rate = int(a_stream["sample_rate"]) if a_stream and a_stream.get("sample_rate") else 48000

    return {
        "width": width,
        "height": height,
        "fps": fps,
        "duration": duration,
        "has_audio": a_stream is not None,
        "sample_rate": sample_rate,
    }


def sample_params(
    meta: Dict[str, Any],
    seed: int,
    options: Dict[str, Any],
) -> Dict[str, Any]:
    rng = random.Random(seed)

    # 读取 6 个无极滑块参数
    cq = max(14, min(24, int(options.get("cq", 16))))
    motion_crop_pct = max(0.0, min(12.0, float(options.get("motion_crop_pct", 5.0))))
    color_light_pct = max(0.0, min(100.0, float(options.get("color_light_pct", 25.0))))
    speed_ramp_pct = max(0.0, min(10.0, float(options.get("speed_ramp_pct", 4.0))))
    audio_pct = max(0.0, min(100.0, float(options.get("audio_pct", 40.0))))
    audio_offset_ms = max(0, min(80, int(options.get("audio_offset_ms", 0))))

    force_9_16 = bool(options.get("force_9_16", True))
    allow_hflip = bool(options.get("allow_hflip", False))

    # 去水印区域：源片尺寸比例，界面框选后传入
    wm_region = options.get("wm_region")
    if not isinstance(wm_region, dict):
        wm_region = None

    fake_dt = datetime.now(timezone.utc) - timedelta(
        days=rng.randint(0, 30),
        hours=rng.randint(0, 23),
        minutes=rng.randint(0, 59),
        seconds=rng.randint(0, 59),
    )

    # 1. 裁剪与极缓稳定器运镜（杜绝晃动感与黑边）
    src_w, src_h = meta["width"], meta["height"]
    mc = motion_crop_pct / 100.0  # 0.00 ~ 0.12

    if mc >= 0.005:
        # 将大部分余量留给极缓慢平移，仅施加极微弱基础倾角与极微镜头畸变
        rotate_deg = round(rng.uniform(-0.35, 0.35) * (mc / 0.05), 3)
        rotate_deg = max(-0.7, min(0.7, rotate_deg))
        if abs(rotate_deg) < 0.05:
            rotate_deg = 0.0
        lens_k1 = round(rng.uniform(-0.006, 0.006) * min(1.5, mc / 0.05), 4)

        min_edge_crop = abs(lens_k1) * 1.65 + abs(rotate_deg) * 0.042 + 0.006
        crop_pct = round(max(mc, min_edge_crop + 0.012), 4)
        crop_pct = min(0.18, crop_pct)

        crop_w = make_even(int(src_w * (1.0 - crop_pct)))
        crop_h = make_even(int(src_h * (1.0 - crop_pct)))
        total_margin_x = max(0, (src_w - crop_w) // 2)
        total_margin_y = max(0, (src_h - crop_h) // 2)
        safe_edge_x = int(src_w * min_edge_crop / 2.0) + 2
        safe_edge_y = int(src_h * min_edge_crop / 2.0) + 2
        avail_pan_x = max(0, total_margin_x - safe_edge_x)
        avail_pan_y = max(0, total_margin_y - safe_edge_y)

        pan_amp_x = max(0, int(avail_pan_x * 0.78))
        pan_amp_y = max(0, int(avail_pan_y * 0.78))
        crop_x = total_margin_x
        crop_y = total_margin_y
    else:
        rotate_deg = 0.0
        lens_k1 = 0.0
        crop_pct = 0.0
        crop_w = make_even(src_w)
        crop_h = make_even(src_h)
        crop_x = 0
        crop_y = 0
        pan_amp_x = 0
        pan_amp_y = 0

    target_w = 1080 if force_9_16 else make_even(src_w)
    target_h = 1920 if force_9_16 else make_even(src_h)

    # 2. 色彩与轻度低频光影（0% 完全不偏色、不加暗角）
    cl = color_light_pct / 100.0
    if cl > 0.001:
        brightness = round(rng.uniform(-0.025, 0.025) * cl, 4)
        contrast = round(1.0 + rng.uniform(-0.040, 0.045) * cl, 4)
        saturation = round(1.0 + rng.uniform(-0.050, 0.060) * cl, 4)
        gamma = round(1.0 + rng.uniform(-0.035, 0.035) * cl, 4)
        hue_deg = round(rng.uniform(-6.0, 6.0) * cl, 2)
        cb_max = 0.028 * cl
        cb_rs = round(rng.uniform(-cb_max, cb_max), 4)
        cb_gs = round(rng.uniform(-cb_max, cb_max), 4)
        cb_bs = round(rng.uniform(-cb_max, cb_max), 4)
        cb_rm = round(rng.uniform(-cb_max, cb_max), 4)
        cb_gm = round(rng.uniform(-cb_max, cb_max), 4)
        cb_bm = round(rng.uniform(-cb_max, cb_max), 4)
        # 轻度低频光影漂移（最高控制在 0.28 以内，绝不压黑顶部）
        # 注意：FFmpeg 的 vignette 是「镜头圆锥」模型，中心一离开画面中心，
        # 落在锥体之外的区域会被直接乘成 0（纯黑）。原实现的漂移高达 0.144
        # （画面高度的 14%），必然在顶部压出一条黑边，因此这里把角度与漂移都压到安全区。
        vignette_angle = round((0.10 + 0.08 * cl) * rng.uniform(0.90, 1.10), 3)
        vignette_amp = round(0.01 + 0.02 * cl, 3)
        vignette_drift = round(0.01 + 0.03 * cl, 3)
        noise = 1 if cl < 0.45 else (2 if cl < 0.80 else 3)
        unsharp = round(0.08 + 0.22 * cl, 2)
    else:
        brightness = 0.0
        contrast = 1.0
        saturation = 1.0
        gamma = 1.0
        hue_deg = 0.0
        cb_rs = cb_gs = cb_bs = cb_rm = cb_gm = cb_bm = 0.0
        vignette_angle = 0.0
        vignette_amp = 0.0
        vignette_drift = 0.0
        noise = 0
        unsharp = 0.0

    # 3. 后台静默首尾微裁 + 3 段非线性变速（低幅度自然衔接）
    duration = meta["duration"]
    if duration > 3.0:
        head_trim = round(rng.uniform(0.06, 0.22), 3)
        tail_trim = round(rng.uniform(0.06, 0.22), 3)
    else:
        head_trim, tail_trim = 0.0, 0.0
    effective_dur = max(0.5, duration - head_trim - tail_trim)

    sr_dev = speed_ramp_pct / 100.0  # 0.00 ~ 0.10
    use_ramp = (sr_dev >= 0.005) and (effective_dur >= 3.0)
    if use_ramp:
        t1 = round(effective_dur * rng.uniform(0.28, 0.38), 3)
        t2 = round(effective_dur * rng.uniform(0.62, 0.74), 3)
        fast1 = round(1.0 + rng.uniform(sr_dev * 0.65, sr_dev), 4)
        slow_m = round(1.0 - rng.uniform(sr_dev * 0.65, sr_dev), 4)
        fast2 = round(1.0 + rng.uniform(sr_dev * 0.60, sr_dev * 0.95), 4)
        if rng.random() < 0.5:
            ramp_speeds = [fast1, slow_m, fast2]
        else:
            slow2 = round(1.0 - rng.uniform(sr_dev * 0.60, sr_dev * 0.95), 4)
            ramp_speeds = [slow_m, fast1, slow2]
        out_dur = (t1 / ramp_speeds[0]) + ((t2 - t1) / ramp_speeds[1]) + ((effective_dur - t2) / ramp_speeds[2])
        speed = 1.0
    else:
        t1, t2 = 0.0, 0.0
        speed = round(1.0 + rng.uniform(-sr_dev, sr_dev), 4) if sr_dev >= 0.002 else 1.0
        ramp_speeds = [speed, speed, speed]
        out_dur = effective_dur / speed

    # 后台静默帧率微抖动（零画质损耗）
    base_fps = meta["fps"]
    fps_delta = rng.uniform(-0.6, 1.2)
    target_fps = round(max(24.0, min(60.0, base_fps + fps_delta)), 2)

    # 4. 声纹微调强度（0% 完全保留原声）
    ap = audio_pct / 100.0
    if ap > 0.001:
        # 音高最大偏移 ±1.5%，防人声发尖发闷
        pitch_dev = 0.015 * ap
        pitch = round(1.0 + rng.uniform(-pitch_dev, pitch_dev), 4)
        highpass = int(round(25 + 45 * ap * rng.uniform(0.85, 1.15)))
        lowpass = int(round(19200 - 3000 * ap * rng.uniform(0.85, 1.15)))
        pink_noise_amp = round(0.0004 + 0.0018 * ap * rng.uniform(0.8, 1.2), 5)
        use_loudnorm = ap >= 0.50
    else:
        pitch = 1.0
        highpass = 0
        lowpass = 0
        pink_noise_amp = 0.0
        use_loudnorm = False

    # 后台静默 2x2 角落微点
    dot_corner = rng.choice(["tl", "tr", "bl", "br"])
    dot_x = 4 if "l" in dot_corner else target_w - 6
    dot_y = 4 if "t" in dot_corner else target_h - 6
    dot_color = f"{rng.randint(30, 225):02x}{rng.randint(30, 225):02x}{rng.randint(30, 225):02x}"

    return {
        "seed": seed,
        "creation_time": fake_dt.strftime("%Y-%m-%dT%H:%M:%S.000000Z"),
        "wm_region": wm_region,
        # 编码拓扑重洗（后台静默）
        "cq": cq,
        "gop": rng.randint(40, 78),
        "bf": rng.choice((1, 2, 3)),
        "refs": rng.choice((2, 3, 4)),
        "lookahead": rng.randint(10, 24),
        "me_method": rng.choice(("hex", "umh")),
        "subq": rng.randint(6, 8),
        "b_strategy": rng.choice((1, 2)),
        "audio_bitrate": rng.choice((160, 192)),
        # 空间域与极缓运镜
        "hflip": allow_hflip and (rng.random() < 0.5),
        "lens_k1": lens_k1,
        "rotate_deg": rotate_deg,
        "crop_pct": crop_pct,
        "crop_w": crop_w,
        "crop_h": crop_h,
        "crop_x": crop_x,
        "crop_y": crop_y,
        "pan_amp_x": pan_amp_x,
        "pan_amp_y": pan_amp_y,
        # 极低频 0.15~0.25 Hz，像稳定器慢推，不晃不晕
        "pan_freq_x": round(rng.uniform(0.15, 0.25), 3),
        "pan_freq_y": round(rng.uniform(0.14, 0.24), 3),
        "pan_phase_x": round(rng.uniform(0.0, 6.28), 3),
        "pan_phase_y": round(rng.uniform(0.0, 6.28), 3),
        "target_w": target_w,
        "target_h": target_h,
        # 色彩与光影
        "enable_color_light": cl > 0.001,
        "brightness": brightness,
        "contrast": contrast,
        "saturation": saturation,
        "gamma": gamma,
        "hue_deg": hue_deg,
        "cb_rs": cb_rs,
        "cb_gs": cb_gs,
        "cb_bs": cb_bs,
        "cb_rm": cb_rm,
        "cb_gm": cb_gm,
        "cb_bm": cb_bm,
        "vignette_angle": vignette_angle,
        "vignette_amp": vignette_amp,
        "vignette_drift": vignette_drift,
        "vignette_freq": round(rng.uniform(0.20, 0.40), 3),
        "noise": noise,
        "unsharp": unsharp,
        "dot_x": dot_x,
        "dot_y": dot_y,
        "dot_color": dot_color,
        # 时间域
        "speed": speed,
        "use_speed_ramp": use_ramp,
        "ramp_t1": t1,
        "ramp_t2": t2,
        "ramp_speeds": ramp_speeds,
        "head_trim": head_trim,
        "tail_trim": tail_trim,
        "effective_dur": round(effective_dur, 3),
        "out_dur": round(out_dur, 3),
        "target_fps": target_fps,
        # 音频
        "enable_audio_fx": ap > 0.001,
        "pitch": pitch,
        "highpass": highpass,
        "lowpass": lowpass,
        "pink_noise_amp": pink_noise_amp,
        "audio_offset_ms": audio_offset_ms,
        "use_loudnorm": use_loudnorm,
    }


def build_delogo_filter(meta: Dict[str, Any], region: Any) -> str:
    """生成 delogo 滤镜串。

    区域用「源片尺寸的比例」表示，这样同一套参数能套用到不同分辨率的素材上。
    delogo 要求区域完全落在画面内且四周留出插值余量，越界会直接报 Invalid argument。
    """
    if not isinstance(region, dict):
        return ""
    try:
        fx, fy = float(region["x"]), float(region["y"])
        fw, fh = float(region["w"]), float(region["h"])
    except (KeyError, TypeError, ValueError):
        return ""
    if not all(0.0 <= v <= 1.0 for v in (fx, fy, fw, fh)) or fw <= 0 or fh <= 0:
        return ""

    src_w, src_h = int(meta["width"]), int(meta["height"])
    x = max(1, int(round(fx * src_w)))
    y = max(1, int(round(fy * src_h)))
    w = min(int(round(fw * src_w)), src_w - x - 1)
    h = min(int(round(fh * src_h)), src_h - y - 1)
    if w < 8 or h < 8:
        return ""
    return f"delogo=x={x}:y={y}:w={w}:h={h}"


def build_ffmpeg_command(
    input_path: Path,
    output_path: Path,
    meta: Dict[str, Any],
    p: Dict[str, Any],
    encoder: str = "h264_nvenc",
) -> List[str]:
    cmd: List[str] = [get_binary("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error"]

    if p["head_trim"] > 0:
        cmd.extend(["-ss", f"{p['head_trim']:.3f}"])
    if p["tail_trim"] > 0 or p["head_trim"] > 0:
        cmd.extend(["-t", f"{p['effective_dur']:.3f}"])
    cmd.extend(["-i", str(input_path)])

    filter_parts: List[str] = []

    # 0. 去水印：必须作用在裁剪/运镜之前的源片上，否则水印会随平移漂出固定区域。
    #    在源片分辨率下处理，区域最小，放大后的插值痕迹也更轻。
    delogo_filter = build_delogo_filter(meta, p.get("wm_region"))
    if delogo_filter:
        filter_parts.append(f"[0:v]{delogo_filter}[v_clean]")
        src_label = "v_clean"
    else:
        src_label = "0:v"

    # 1. 时间域：3 段非线性变速或线性变速
    if p["use_speed_ramp"]:
        t1, t2 = p["ramp_t1"], p["ramp_t2"]
        s1, s2, s3 = p["ramp_speeds"]
        filter_parts.append(f"[{src_label}]split=3[vs1][vs2][vs3]")
        filter_parts.append(f"[vs1]trim=start=0:end={t1:.3f},setpts=(PTS-STARTPTS)/{s1:.4f}[vseg1]")
        filter_parts.append(f"[vs2]trim=start={t1:.3f}:end={t2:.3f},setpts=(PTS-STARTPTS)/{s2:.4f}[vseg2]")
        filter_parts.append(f"[vs3]trim=start={t2:.3f},setpts=(PTS-STARTPTS)/{s3:.4f}[vseg3]")
        filter_parts.append("[vseg1][vseg2][vseg3]concat=n=3:v=1:a=0[v_spd]")
        v_in_label = "v_spd"
    elif abs(p["speed"] - 1.0) > 1e-4:
        filter_parts.append(f"[{src_label}]setpts=PTS/{p['speed']:.4f}[v_spd]")
        v_in_label = "v_spd"
    else:
        v_in_label = src_label

    # 2. 空间域：极缓稳定器运镜 + 安全裁剪 + 轻度色彩光影
    v_filters: List[str] = []

    if abs(p["lens_k1"]) >= 0.001:
        v_filters.append(f"lenscorrection=cx=0.5:cy=0.5:k1={p['lens_k1']:.4f}:k2=0")

    if abs(p["rotate_deg"]) >= 0.05:
        rad = math.radians(p["rotate_deg"])
        v_filters.append(f"rotate={rad:.5f}:ow=iw:oh=ih:fillcolor=black")

    if p["pan_amp_x"] >= 2 and p["pan_amp_y"] >= 2:
        x_expr = f"{p['crop_x']}+{p['pan_amp_x']}*sin({p['pan_freq_x']:.3f}*t+{p['pan_phase_x']:.3f})"
        y_expr = f"{p['crop_y']}+{p['pan_amp_y']}*cos({p['pan_freq_y']:.3f}*t+{p['pan_phase_y']:.3f})"
        v_filters.append(f"crop={p['crop_w']}:{p['crop_h']}:'{x_expr}':'{y_expr}'")
    elif p["crop_pct"] > 0.0:
        v_filters.append(f"crop={p['crop_w']}:{p['crop_h']}:{p['crop_x']}:{p['crop_y']}")

    v_filters.append(
        f"scale={p['target_w']}:{p['target_h']}:force_original_aspect_ratio=increase:flags=lanczos"
    )
    v_filters.append(f"crop={p['target_w']}:{p['target_h']}")
    v_filters.append("setsar=1")

    if p["hflip"]:
        v_filters.append("hflip")

    if p["enable_color_light"]:
        v_filters.append(
            f"eq=brightness={p['brightness']:.4f}:contrast={p['contrast']:.4f}"
            f":saturation={p['saturation']:.4f}:gamma={p['gamma']:.4f}"
        )
        if abs(p["hue_deg"]) >= 0.1:
            v_filters.append(f"hue=h={p['hue_deg']:.2f}")
        v_filters.append(
            f"colorbalance=rs={p['cb_rs']:.4f}:gs={p['cb_gs']:.4f}:bs={p['cb_bs']:.4f}"
            f":rm={p['cb_rm']:.4f}:gm={p['cb_gm']:.4f}:bm={p['cb_bm']:.4f}"
        )
        if p["noise"] > 0:
            v_filters.append(f"noise=alls={p['noise']}:allf=t+u")
        if p["unsharp"] > 0:
            v_filters.append(f"unsharp=3:3:{p['unsharp']:.2f}:3:3:0.0")
        if p["vignette_angle"] >= 0.05:
            vf = p["vignette_freq"]
            dr = p["vignette_drift"]
            v_filters.append(
                f"vignette=angle='{p['vignette_angle']:.3f}+{p['vignette_amp']:.3f}*sin({vf:.3f}*t)'"
                f":x0='w/2+w*{dr:.3f}*sin({vf*0.8:.3f}*t)'"
                f":y0='h/2+h*{dr:.3f}*cos({vf*0.7:.3f}*t)':eval=frame"
            )

    # 后台静默：2x2 角落微点 + FPS 微抖动
    v_filters.append(
        f"drawbox=x={p['dot_x']}:y={p['dot_y']}:w=2:h=2:color=0x{p['dot_color']}@0.25:t=fill"
    )
    v_filters.append(f"fps={p['target_fps']:.2f}")
    v_filters.append("format=yuv420p")

    filter_parts.append(f"[{v_in_label}]{','.join(v_filters)}[vout]")

    # 3. 音频链（同步锁定）
    if meta["has_audio"]:
        sr = meta["sample_rate"]
        post_a: List[str] = []
        if p["enable_audio_fx"]:
            if p["highpass"] > 0:
                post_a.append(f"highpass=f={p['highpass']}")
            if p["lowpass"] > 0:
                post_a.append(f"lowpass=f={p['lowpass']}")
        if p["audio_offset_ms"] > 0:
            ms = p["audio_offset_ms"]
            post_a.append(f"adelay={ms}|{ms}")
        if p["use_loudnorm"]:
            post_a.append("loudnorm=I=-16:TP=-1.5:LRA=11")

        if p["use_speed_ramp"]:
            t1, t2 = p["ramp_t1"], p["ramp_t2"]
            s1, s2, s3 = p["ramp_speeds"]
            if p["enable_audio_fx"] and abs(p["pitch"] - 1.0) > 1e-4:
                inv_pitch = 1.0 / p["pitch"]
                filter_parts.append(
                    f"[0:a]asetrate={sr}*{p['pitch']:.5f},aresample={sr},atempo={inv_pitch:.5f},asplit=3[as1][as2][as3]"
                )
            else:
                filter_parts.append("[0:a]asplit=3[as1][as2][as3]")
            filter_parts.append(f"[as1]atrim=start=0:end={t1:.3f},asetpts=PTS-STARTPTS,atempo={s1:.4f}[aseg1]")
            filter_parts.append(f"[as2]atrim=start={t1:.3f}:end={t2:.3f},asetpts=PTS-STARTPTS,atempo={s2:.4f}[aseg2]")
            filter_parts.append(f"[as3]atrim=start={t2:.3f},asetpts=PTS-STARTPTS,atempo={s3:.4f}[aseg3]")
            tail_str = f",{','.join(post_a)}" if post_a else ""
            filter_parts.append(f"[aseg1][aseg2][aseg3]concat=n=3:v=0:a=1{tail_str}[a_main]")
        else:
            a_chain: List[str] = []
            if p["enable_audio_fx"] and abs(p["pitch"] - 1.0) > 1e-4:
                atempo = p["speed"] / p["pitch"]
                a_chain.extend([
                    f"asetrate={sr}*{p['pitch']:.5f}",
                    f"aresample={sr}",
                    f"atempo={atempo:.5f}",
                ])
            elif abs(p["speed"] - 1.0) > 1e-4:
                a_chain.append(f"atempo={p['speed']:.5f}")
            a_chain.extend(post_a)
            if not a_chain:
                a_chain.append("anull")
            filter_parts.append(f"[0:a]{','.join(a_chain)}[a_main]")

        if p["enable_audio_fx"] and p["pink_noise_amp"] > 0:
            noise_dur = p["out_dur"] + 2.5
            filter_parts.append(
                f"anoisesrc=color=pink:amplitude={p['pink_noise_amp']:.5f}:r={sr}:d={noise_dur:.2f}[a_noise]"
            )
            filter_parts.append("[a_main][a_noise]amix=inputs=2:duration=first:normalize=0[aout]")
        else:
            filter_parts.append("[a_main]anull[aout]")

    cmd.extend(["-filter_complex", ";".join(filter_parts)])
    cmd.extend(["-map", "[vout]"])
    if meta["has_audio"]:
        cmd.extend(["-map", "[aout]"])

    # 后台静默：剥离元数据 + 伪造时间
    # -map_metadata -1 去全局标签，-map_metadata:s -1 去流级标签，-map_chapters -1 删掉章节结构
    # （章节标题会被 -map_metadata -1 顺带清掉，但章节时间轴仍会残留，必须显式关掉）
    cmd.extend(["-map_metadata", "-1", "-map_metadata:s", "-1", "-map_chapters", "-1"])
    cmd.extend(["-metadata", f"creation_time={p['creation_time']}"])
    # 抹掉 FFmpeg / 编码器的版本指纹，只留下上面伪造的 creation_time
    cmd.extend(["-fflags", "+bitexact"])

    # 单次重编码（NVENC / libx264）
    if encoder == "libx264":
        cmd.extend([
            "-c:v", "libx264",
            "-preset", "medium",
            "-crf", str(p["cq"]),
            "-g", str(p["gop"]),
            "-bf", str(p["bf"]),
            "-refs", str(p["refs"]),
            "-me_method", p["me_method"],
            "-subq", str(p["subq"]),
            "-b_strategy", str(p["b_strategy"]),
            "-pix_fmt", "yuv420p",
            # 只在 libx264 上开 bitexact：去掉 x264 版本 SEI，NVENC 不保证支持该标志
            "-flags:v", "+bitexact",
        ])
    else:
        cmd.extend([
            "-c:v", "h264_nvenc",
            "-preset", "p4",
            "-cq", str(p["cq"]),
            "-g", str(p["gop"]),
            "-bf", str(p["bf"]),
            "-rc-lookahead", str(p["lookahead"]),
            "-spatial_aq", "1",
            "-temporal_aq", "1",
            "-pix_fmt", "yuv420p",
        ])

    if meta["has_audio"]:
        cmd.extend(["-c:a", "aac", "-b:a", f"{p['audio_bitrate']}k", "-flags:a", "+bitexact"])

    cmd.extend(["-movflags", "+faststart", str(output_path)])
    return cmd


def run_ffmpeg_with_progress(
    cmd: List[str], total_duration: float, on_progress: Callable[[float], None], stop_event: Event
) -> Dict[str, Any]:
    if stop_event.is_set():
        return {"status": "cancelled"}

    progress_cmd = [cmd[0], "-progress", "pipe:1", "-nostats", "-nostdin", *cmd[1:]]
    with subprocess.Popen(
        progress_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="ignore", **NO_WINDOW,
    ) as process:
        stderr_tail = deque(maxlen=40)
        finished = Event()

        def read_errors():
            for line in process.stderr:
                stderr_tail.append(line)

        def watch_stop():
            while not finished.is_set():
                if stop_event.wait(0.05):
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=0.3)
                        except subprocess.TimeoutExpired:
                            process.kill()
                    return

        stderr_reader = Thread(target=read_errors)
        stop_watcher = Thread(target=watch_stop)
        stderr_reader.start()
        stop_watcher.start()
        try:
            last_pct = 0.0
            for line in process.stdout:
                key, _, value = line.strip().partition("=")
                if key != "out_time_us" or total_duration <= 0:
                    continue
                try:
                    pct = min(99.0, int(value) / (total_duration * 10_000))
                except ValueError:
                    continue
                if pct > last_pct and not stop_event.is_set():
                    last_pct = pct
                    on_progress(pct)
            return_code = process.wait()
        finally:
            finished.set()
            if process.poll() is None:
                process.kill()
            stop_watcher.join()
            stderr_reader.join()

    if stop_event.is_set():
        return {"status": "cancelled"}
    if return_code:
        error = "".join(stderr_tail).strip()
        return {"status": "failed", "error": error or f"FFmpeg 退出码 {return_code}"}
    on_progress(100.0)
    return {"status": "ok"}


def process_one_task(task: Dict[str, Any]) -> Dict[str, Any]:
    input_path = Path(task["input_path"])
    output_path = Path(task["output_path"])
    seed = task["seed"]
    encoder = task["encoder"]
    options = task.get("options", {})

    t0 = time.time()
    meta = probe_video(input_path)
    params = sample_params(meta, seed, options)
    cmd = build_ffmpeg_command(input_path, output_path, meta, params, encoder=encoder)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
        **NO_WINDOW,
    )
    elapsed = round(time.time() - t0, 2)
    if res.returncode != 0:
        return {
            "output": str(output_path),
            "status": "failed",
            "elapsed_sec": elapsed,
            "error": res.stderr.strip(),
        }

    return {
        "output": str(output_path),
        "status": "ok",
        "elapsed_sec": elapsed,
    }


def collect_inputs(input_path: Path) -> List[Path]:
    if input_path.is_file():
        return [input_path]
    if input_path.is_dir():
        return sorted(
            p for p in input_path.iterdir()
            if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
        )
    raise FileNotFoundError(f"输入路径不存在: {input_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="一刀不剪 · 极速批量去重引擎 v4.0")
    parser.add_argument("-i", "--input", required=True, help="输入视频文件或文件夹")
    parser.add_argument("-o", "--output", required=True, help="输出文件夹")
    parser.add_argument("-s", "--strength", type=float, default=40.0, help="总去重强度 0~100 (默认 40)")
    parser.add_argument("-n", "--variants", type=int, default=1, help="单条裂变数")
    parser.add_argument("-w", "--workers", type=int, default=2, help="并发进程数")
    parser.add_argument("--encoder", choices=["h264_nvenc", "libx264"], default="h264_nvenc")
    parser.add_argument("--no-9-16", action="store_true", help="不强制 1080x1920")
    parser.add_argument("--allow-hflip", action="store_true", help="允许随机水平镜像")
    args = parser.parse_args()

    check_ffmpeg()
    in_path = Path(args.input).resolve()
    out_dir = Path(args.output).resolve()
    files = collect_inputs(in_path)
    if not files:
        sys.exit("[提示] 未找到可处理的视频文件。")

    options = master_to_sliders(args.strength)
    options["force_9_16"] = not args.no_9_16
    options["allow_hflip"] = args.allow_hflip

    base_seed = int(time.time() * 1000) % 10_000_000
    tasks = []
    idx = 0
    for f in files:
        for v in range(1, args.variants + 1):
            idx += 1
            tasks.append({
                "input_path": str(f),
                "output_path": str(out_dir / f"{f.stem}_u{v:02d}.mp4"),
                "seed": base_seed + idx * 7919,
                "encoder": args.encoder,
                "options": options,
            })

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = [pool.submit(process_one_task, t) for t in tasks]
        for fut in as_completed(futs):
            r = fut.result()
            name = Path(r["output"]).name
            if r["status"] == "ok":
                print(f"[OK] {name} ({r['elapsed_sec']}s)")
            else:
                print(f"[FAILED] {name} -> {r.get('error', '')}")


if __name__ == "__main__":
    main()
