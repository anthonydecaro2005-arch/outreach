import os, subprocess, argparse, shutil
from pathlib import Path
from playwright.sync_api import sync_playwright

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
        # down timing window still respected (how long we spend going down)
        "DOWN_SEC":            env_i("SCROLL_DOWN_SEC", 22),

        # momentum strength and up multiplier
        "MOMENTUM_PCT":        env_f("SCROLL_MOMENTUM_PCT", 82.5),  # 0–100, we use 82.5%
        "UP_SPEED_MULT":       env_f("SCROLL_UP_SPEED_MULT", 3.0),  # up = 3.0x down avg

        # legacy params kept for speed estimation
        "BURST_MS":            env_i("SCROLL_BURST_MS", 1200),
        "CHUNK_MIN_VH":        env_i("SCROLL_CHUNK_MIN_VH", 60),
        "CHUNK_MAX_VH":        env_i("SCROLL_CHUNK_MAX_VH", 110),

        # holds (ms)
        "INITIAL_HOLD_MS":     env_i("SCROLL_INITIAL_HOLD_MS", 800),
        "BOTTOM_HOLD_MS":      env_i("SCROLL_BOTTOM_HOLD_MS", 1000),
        "FINAL_HOLD_MS":       env_i("SCROLL_FINAL_HOLD_MS", 400),
    }

    out_mp4 = Path(args.out)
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
        page.goto(args.url, timeout=LOAD_TIMEOUT_MS, wait_until="networkidle")
        if cfg["INITIAL_HOLD_MS"] > 0:
            page.wait_for_timeout(cfg["INITIAL_HOLD_MS"])

        # Momentum both ways: continuous fast→slow pulses with no hard stops.
        page.evaluate("""
async (cfg) => {
  const clamp = (n,min,max)=>Math.min(Math.max(n,min),max);
  const sleep = ms => new Promise(r=>setTimeout(r, ms));
  const ease  = t => (t<0.5) ? 4*t*t*t : 1 - Math.pow(-2*t+2,3)/2;

  const {
    DOWN_SEC, MOMENTUM_PCT, UP_SPEED_MULT,
    BURST_MS, CHUNK_MIN_VH, CHUNK_MAX_VH,
    INITIAL_HOLD_MS, BOTTOM_HOLD_MS, FINAL_HOLD_MS
  } = cfg;

  const vh    = window.innerHeight;
  const doc   = document.documentElement;
  const total = Math.max(0, doc.scrollHeight - vh);

  // Estimate baseline down average speed from old down settings
  const chunkAvgVh = (CHUNK_MIN_VH + CHUNK_MAX_VH) / 2 / 100;      // e.g. ~0.85 * vh
  const downAvgPxPerSec = (chunkAvgVh * vh) / (BURST_MS / 1000) * 0.9; // easing fudge
  const momentumScale = Math.max(0.1, (MOMENTUM_PCT || 82.5) / 100);

  // ===== DESCENT (momentum) =====
  const targetDown = downAvgPxPerSec * momentumScale;     // apply 82.5%
  const cycleDown  = Math.max(35, BURST_MS);              // ms per pulse (down)
  let last = performance.now();
  const endDown = last + DOWN_SEC * 1000;

  while (performance.now() < endDown && window.scrollY < total - 2) {
    const now = performance.now();
    const dt  = now - last; last = now;

    const phase = (now % cycleDown) / cycleDown;           // 0..1 each pulse
    const s = 0.35 + 0.65 * (1 - Math.pow(phase, 0.85));   // fast→slow curve

    const dy = Math.max(1, Math.round((targetDown * s) * (dt / 1000)));
    window.scrollTo(0, Math.min(total, window.scrollY + dy));

    await new Promise(r => requestAnimationFrame(r));
  }
  window.scrollTo(0, Math.min(total, window.scrollY));

  // Bottom hold
  if (window.scrollY >= total - 2 && (BOTTOM_HOLD_MS||0) > 0) {
    await sleep(BOTTOM_HOLD_MS);
  }

  // ===== ASCENT (momentum, faster) =====
  const targetUp   = downAvgPxPerSec * Math.max(0.1, (UP_SPEED_MULT || 3.0)) * momentumScale;
  const cycleUp    = Math.max(30, Math.round(BURST_MS / Math.max(0.5, (UP_SPEED_MULT || 3.0)))); // tighter pulses
  last = performance.now();

  while (window.scrollY > 2) {
    const now = performance.now();
    const dt  = now - last; last = now;

    const phase = (now % cycleUp) / cycleUp;
    const s = 0.35 + 0.65 * (1 - Math.pow(phase, 0.85));

    const dy = Math.max(1, Math.round((targetUp * s) * (dt / 1000)));
    window.scrollTo(0, Math.max(0, window.scrollY - dy));

    await new Promise(r => requestAnimationFrame(r));
  }
  window.scrollTo(0, 0);

  // Final hold at top
  if ((FINAL_HOLD_MS||0) > 0) await sleep(FINAL_HOLD_MS);
}
""", cfg)

        # finalize and persist the recorded video
        video = page.video
        page.close()
        try:
            video.save_as(str(tmp_webm))
        except Exception:
            tmp = video.path()
            shutil.copy(tmp, tmp_webm)
        context.close()
        browser.close()

    # Transcode to MP4 for overlay pipeline (video-only, no audio in capture)
    if out_mp4.exists():
        out_mp4.unlink()
    sh([
        "ffmpeg","-y","-i", str(tmp_webm),
        "-r","30",
        "-map","0:v:0",
        "-c:v","libx264","-preset","veryfast","-crf","20","-pix_fmt","yuv420p",
        "-an",
        "-movflags","+faststart",
        str(out_mp4)
    ])
    try:
        tmp_webm.unlink()
    except Exception:
        pass

if __name__ == "__main__":
    main()
