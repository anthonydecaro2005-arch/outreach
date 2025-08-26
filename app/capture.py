import os, subprocess, argparse, shutil, time
from pathlib import Path
from playwright.sync_api import sync_playwright
from urllib.parse import urlparse
import re, datetime

def build_output_path(url: str) -> str:
    p = urlparse(url)
    host = (p.netloc or "").lower()

    # Strip leading "www."
    if host.startswith("www."):
        host = host[4:]

    # Replace dots with dashes (including TLD)
    host_with_tld = host.replace(".", "-")

    # Sanitize and limit length
    base = re.sub(r"[^a-z0-9-]+", "-", host_with_tld).strip("-")  # Replace invalid chars
    base = re.sub(r"-{2,}", "-", base).strip("-")  # Collapse multiple dashes
    base = base[:50]  # Cap length to 50 characters

    # Add timestamp
    ts = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    return f"/data/captures/{base}_{ts}_final.mp4"

def sh(cmd): subprocess.run(cmd, check=True)

def env_i(name, default):
    try:    return int(os.getenv(name, str(default)))
    except: return default

def env_f(name, default):
    try:    return float(os.getenv(name, str(default)))
    except: return default

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--out", required=True)  # MP4 path
    args = ap.parse_args()

    # Viewport / timeouts
    W = env_i("SCROLL_VIEWPORT_W", 1280)
    H = env_i("SCROLL_VIEWPORT_H", 720)
    LOAD_TIMEOUT_MS = env_i("PAGE_LOAD_TIMEOUT_MS", 30000)

    # Tuning (env overrides)
    cfg = {
        "DOWN_SEC":            env_i("SCROLL_DOWN_SEC", 22),
        "MOMENTUM_PCT":        env_f("SCROLL_MOMENTUM_PCT", 82.5),
        "UP_SPEED_MULT":       env_f("SCROLL_UP_SPEED_MULT", 3.0),
        "BURST_MS":            env_i("SCROLL_BURST_MS", 1200),
        "CHUNK_MIN_VH":        env_i("SCROLL_CHUNK_MIN_VH", 60),
        "CHUNK_MAX_VH":        env_i("SCROLL_CHUNK_MAX_VH", 110),
        "INITIAL_HOLD_MS":     env_i("SCROLL_INITIAL_HOLD_MS", 800),
        "BOTTOM_HOLD_MS":      env_i("SCROLL_BOTTOM_HOLD_MS", 1000),
        "FINAL_HOLD_MS":       env_i("SCROLL_FINAL_HOLD_MS", 400),
    }

    out_mp4 = Path(build_output_path(args.url))
    print(f"[DEBUG] Output MP4 path: {out_mp4}", flush=True)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    tmp_webm = Path("/data/tmp_capture.webm")

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--autoplay-policy=no-user-gesture-required",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        context = browser.new_context(
            viewport={"width": W, "height": H},
            record_video_dir=str(tmp_webm.parent),
            record_video_size={"width": W, "height": H},
            user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome Safari",
        )
        page = context.new_page()
        t_rec = time.perf_counter()

        page.set_default_timeout(LOAD_TIMEOUT_MS)
        page.set_default_navigation_timeout(LOAD_TIMEOUT_MS)
        page.goto(args.url, timeout=LOAD_TIMEOUT_MS, wait_until="domcontentloaded")
        try:
            page.wait_for_load_state("networkidle", timeout=min(LOAD_TIMEOUT_MS, 15000))
        except Exception:
            print("WARN: networkidle wait timed out; continuing anyway", flush=True)
        page.wait_for_timeout(1500)
        t_ready = time.perf_counter()

        if cfg["INITIAL_HOLD_MS"] > 0:
            page.wait_for_timeout(cfg["INITIAL_HOLD_MS"])

        # SCROLLING SECTION
        page.evaluate('''
        (async () => {
          const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
          const scrollTo = y => window.scrollTo(0, y);
          const maxY = Math.max(0, document.documentElement.scrollHeight - window.innerHeight);

          // Initial pause
          await sleep(1200);

          // Downward scroll: 4 slow, then medium
          const scrollDown = [0.05, 0.15, 0.25, 0.35, 0.50, 0.65, 0.80, 0.92, 1.0];
          for (let i = 0; i < scrollDown.length; i++) {
            scrollTo(scrollDown[i] * maxY);
            await sleep(i < 4 ? 900 : 600 + Math.random() * 100);
          }

          // Bottom overscroll (show white bounce)
          scrollTo(maxY + 40);
          await sleep(300 + Math.random() * 100);

          // Upward scroll with gradual acceleration
          const cleanUp = [0.85, 0.65, 0.45, 0.25, 0.05, -0.08, 0.02, 0.00, 0.005, 0.00];
          const scrollUpSpeeds = [700, 550, 400, 300, 200, 100, 100, 80, 60, 60];
          for (let i = 0; i < cleanUp.length; i++) {
            scrollTo(cleanUp[i] * maxY);
            await sleep(scrollUpSpeeds[i] + Math.random() * 50);
          }

          // Top overscroll
          scrollTo(-40);
          await sleep(300 + Math.random() * 100);

          // Final pause at top
          await sleep(3000);
        })();
        ''')

        if cfg["FINAL_HOLD_MS"] > 0:
            page.wait_for_timeout(cfg["FINAL_HOLD_MS"])

        video = page.video
        page.close()
        try:
            video.save_as(str(tmp_webm))
        except Exception:
            tmp = video.path()
            shutil.copy(tmp, tmp_webm)
        context.close()
        browser.close()

    trim_pad_ms = int(os.getenv("CAPTURE_TRIM_PAD_MS", "0"))
    trim_sec = max(0.0, (t_ready - t_rec) + (trim_pad_ms / 1000.0))

    cmd = ["ffmpeg", "-y"]
    if trim_sec > 0.01:
        cmd += ["-ss", f"{trim_sec:.3f}"]

    # >>> ADD THESE TWO LINES *BEFORE* THE cmd += [...] BLOCK <<<
    out_mp4 = build_output_path(args.url)
    print(f"[2/4] Capture site -> {out_mp4}", flush=True)

    cmd += [
        "-i", str(tmp_webm),
        "-r", "30",
        "-map", "0:v:0",
        "-c:v", "libx264",
        "-preset", "medium",
        "-crf", "16",
        "-pix_fmt", "yuv420p",
        "-an",
        "-movflags", "+faststart",
        str(out_mp4),  # <-- single output path ONLY
    ]
    sh(cmd)

    try:
        tmp_webm.unlink()
    except Exception:
        pass

if __name__ == "__main__":
    main()
