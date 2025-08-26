# overlay.py — QT-safe sharp: lanczos + unsharp + CRF 14 (yuv420p)
import os, subprocess, argparse
from pathlib import Path

def run(cmd): subprocess.run(cmd, check=True)
def out(cmd): return subprocess.check_output(cmd, text=True).strip()

def env_i(name, default):
    try: return int(os.getenv(name, str(default)))
    except: return default

def probe_h(path):
    return int(out([
        "ffprobe","-v","error","-select_streams","v:0",
        " -show_entries","stream=height","-of","csv=p=0", path
    ]).split()[-1])

def first_keyframe_sec(path):
    try:
        s = out([
            "ffprobe","-v","error","-select_streams","v:0",
            "-skip_frame","nokey",
            "-show_entries","frame=pkt_pts_time",
            "-of","csv=p=0",
            "-read_intervals","%+#5",
            path
        ]).splitlines()[0].strip()
        return max(0.0, float(s))
    except Exception:
        return 0.0

def round_even(n):
    n = int(n); return n - (n % 2)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bg", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--pos", choices=["tr","tl","br","bl"], default="bl")
    args = ap.parse_args()

    head = os.getenv("TALKING_HEAD_PATH", "/data/talking_head.mp4")
    if not Path(head).exists():
        raise SystemExit(f"TALKING_HEAD_PATH missing: {head}")

    margin    = env_i("OVERLAY_MARGIN", 24)
    scale_pct = float(os.getenv("OVERLAY_SCALE_H_PCT", "0.33"))

    # dimensions
    # NOTE: safer probe to avoid odd parser issues from some ffprobe builds
    bg_h = int(out([
        "ffprobe","-v","error","-select_streams","v:0",
        "-show_entries","stream=height","-of","csv=p=0", args.bg
    ]).strip())
    head_h = max(2, round_even(int(bg_h * scale_pct)))

    # corner coords
    if args.pos == "bl":
        x, y = f"{margin}", f"main_h - h - {margin}"
    elif args.pos == "br":
        x, y = f"main_w - w - {margin}", f"main_h - h - {margin}"
    elif args.pos == "tl":
        x, y = f"{margin}", f"{margin}"
    else:
        x, y = f"main_w - w - {margin}", f"{margin}"

    # If head’s first keyframe is late, clone first decodable frame to t=0
    pad_sec = first_keyframe_sec(head)
    pad_expr = f",tpad=start_mode=clone:start_duration={pad_sec:.3f}" if pad_sec > 0.0005 else ""

    # scaling & sharpen: pure yuv420p pipeline for maximal QT compatibility
    sws = "lanczos+accurate_rnd+full_chroma_int"
    unsharp = "unsharp=5:5:0.9:5:5:0.0"

    fc = (
        f"[0:v]setpts=PTS-STARTPTS[bg];"
        f"[1:v]setpts=PTS-STARTPTS{pad_expr},scale=-2:{head_h}:flags={sws},{unsharp}[head];"
        f"[bg][head]overlay=x={x}:y={y}:format=auto[v]"
    )

    cmd = [
        "ffmpeg", "-y",
        "-thread_queue_size", "1024", "-i", args.bg,
        "-thread_queue_size", "1024", "-i", head,
        "-filter_complex", fc,
        "-map", "[v]",
        "-map", "1:a?",
        "-af", "asetpts=PTS-STARTPTS",
        "-c:v", "libx264", "-preset", "medium", "-crf", "16", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-shortest",
        "-movflags", "+faststart",
        args.out
    ]
    run(cmd)

if __name__ == "__main__":
    main()
