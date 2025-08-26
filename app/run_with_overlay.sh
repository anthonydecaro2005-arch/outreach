#!/usr/bin/env bash
set -Eeuo pipefail

# Usage: app/run_with_overlay.sh "https://example.com" "slug-optional"
URL="${1:?URL required}"

# If no scheme is present, default to https://
if [[ "$URL" != http*://* ]]; then
  URL="https://$URL"
fi

SLUG="${2:-$(echo "$URL" | sed 's~https\?://~~; s~/.*~~; s/^www\.//; s/\./-/g; s/[^a-z0-9-]/-/g; s/-\{2,\}/-/g' | cut -c1-50)}"
RUN_TS="$(date +%Y%m%d%H%M%S)"

TALKING_HEAD="/app/assets/talking_head.mp4"
HEAD="${TALKING_HEAD_PATH:-$TALKING_HEAD}"
POS="${OVERLAY_POS:-bl}"

CAP_DIR="/data/captures"
FIN_DIR="/data/finals"
# Run capture and grab the actual output path it printed
CAPTURE_LOG="$(python3 -m capture --url "$URL" --out /dev/null 2>&1 | tee /dev/stderr)"
TMP_BG="$(printf "%s\n" "$CAPTURE_LOG" | sed -n 's@^\[2/4\] Capture site -> \(.*\)$@\1@p')"
if [[ -z "$TMP_BG" ]]; then
  echo "ERROR: Could not parse capture output path" >&2
  exit 1
fi
OUT="${FIN_DIR}/${SLUG}_${RUN_TS}_final.mp4"

# --- DEBUG LOGS ---
echo "DEBUG: SLUG=${SLUG}" >&2
echo "DEBUG: URL=${URL}" >&2
echo "DEBUG: TMP_BG=${TMP_BG}" >&2
echo "DEBUG: OUT=${OUT}" >&2
echo "DEBUG: TMP_BG=${TMP_BG}" >&2

mkdir -p "$CAP_DIR" "$FIN_DIR"

echo "[1/4] Preload head: $HEAD"
test -s "$HEAD" || { echo "ERROR: head file missing/empty: $HEAD"; exit 1; }

# Probe confirms stream is readable
ffprobe -v error -select_streams v:0 -show_entries stream=codec_name,width,height \
  -of default=nokey=1:noprint_wrappers=1 "$HEAD" >/dev/null

# Decode a fraction of a second to warm cache and ensure clean decode (real preload)
ffmpeg -v error -nostdin -y -i "$HEAD" -map 0:v:0 -t 0.25 -f null - >/dev/null

# Hard check: at least 1 video frame is readable near t≈0
FRAMES="$(ffprobe -v error -read_intervals 0%+0.05 -count_frames -select_streams v:0 \
  -show_entries stream=nb_read_frames -of default=nk=1:nw=1 "$HEAD" || echo 0)"
if [ "${FRAMES:-0}" -lt 1 ]; then
  echo "ERROR: could not read first frame(s) from head at t≈0"; exit 2
fi

echo "[2/4] Capture site -> $TMP_BG"
python3 -m capture --url "$URL" --out "$TMP_BG"

echo "[3/4] Overlay -> $OUT  (pos=$POS)"
python3 -m overlay --bg "$TMP_BG" --out "$OUT" --pos "$POS"

echo "[4/4] Done: $OUT"
#make copy for deployer
mkdir -p /srv/render-outs
cp -f "$OUT" "/srv/render-outs/${SLUG}.mp4"
echo "DEBUG: COPIED_FOR_DEPLOY=/srv/render-outs/${SLUG}.mp4" >&2

# ---------------- GIF (first 5s loop) ----------------
GIF_W="${GIF_WIDTH:-480}"
GIF_MAX_BYTES="${GIF_MAX_BYTES:-2500000}"
PALETTE="/data/tmp_palette.png"
TMP_GIF="/data/tmp_preview.gif"

rm -f "$PALETTE" "$TMP_GIF"

try_gif () {
  local fps="$1"
  # 15% of the final GIF width for the PNG overlay
  local ovw="$(( GIF_W * 15 / 100 ))"

  # Palette from first 5 seconds only
  ffmpeg -v error -y -ss 0 -t 5 -i "$OUT" \
    -vf "fps=${fps},scale=${GIF_W}:-1:flags=lanczos,palettegen=stats_mode=full" \
    "$PALETTE"

  # Apply palette to first 5 seconds only + center PNG overlay at 15% width
  ffmpeg -v error -y -ss 0 -t 5 -i "$OUT" -i /app/assets/Playbutton_with_shadow_1.png -i "$PALETTE" \
    -lavfi "fps=${fps},scale=${GIF_W}:-1:flags=lanczos [base]; \
            [1:v] scale=${ovw}:-1 [btn]; \
            [base][btn] overlay=(main_w-overlay_w)/2:(main_h-overlay_h)/2 [ol]; \
            [ol][2:v] paletteuse=new=1:diff_mode=rectangle" \
    -loop 0 "$TMP_GIF"
}

make_gif_under_cap () {
  # Try descending FPS; if still too large, gently step down width
  local fps_opts=("12" "10" "8" "6" "5" "4")
  local width="$GIF_W"
  local attempt

  for attempt in {1..4}; do
    for f in "${fps_opts[@]}"; do
      try_gif "$f" || continue
      local sz
      sz="$(stat -c%s "$TMP_GIF" 2>/dev/null || echo 999999999)"
      if [ "$sz" -le "$GIF_MAX_BYTES" ]; then
        echo "GIF OK at ${f} fps, width=${width}, size=${sz} bytes"
        return 0
      fi
    done
    # reduce width ~12% and try again
    width=$(( width * 88 / 100 ))
    if [ "$width" -lt 240 ]; then break; fi
    GIF_W="$width"
  done
  return 1
}

GIF_PATH="${FIN_DIR}/${SLUG}.gif"
if make_gif_under_cap; then
  mv -f "$TMP_GIF" "$GIF_PATH"
else
  echo "WARN: could not fit GIF under ${GIF_MAX_BYTES} bytes; skipping GIF."
  GIF_PATH=""
fi
rm -f "$PALETTE" "$TMP_GIF"

# ---------------- Upload to S3 (presigned URLs, 30 days) ----------------
# Requires: AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_REGION, AWS_S3_BUCKET
export OUT_ENV="$OUT"
export GIF_ENV="${GIF_PATH:-}"
export SLUG_ENV="$SLUG"
export RUN_TS_ENV="$RUN_TS"

python3 - <<'PY'
import os, sys, boto3, mimetypes

bucket = os.environ.get('AWS_S3_BUCKET')
region = os.environ.get('AWS_REGION', 'us-east-1')
out    = os.environ['OUT_ENV']
gif    = os.environ.get('GIF_ENV') or ''
slug   = os.environ['SLUG_ENV']
ts     = os.environ['RUN_TS_ENV']

if not bucket:
    print("ERROR: AWS_S3_BUCKET not set", file=sys.stderr); sys.exit(3)

s3 = boto3.client('s3', region_name=region)

def up_and_sign(path, key):
    ct = mimetypes.guess_type(path)[0] or ('video/mp4' if path.endswith('.mp4') else 'application/octet-stream')
    s3.upload_file(path, bucket, key, ExtraArgs={'ContentType': ct})
    # 30 days = 2,592,000 seconds
    return s3.generate_presigned_url(
        ClientMethod='get_object',
        Params={'Bucket': bucket, 'Key': key},
        ExpiresIn=2592000
    )

# helper for clean public URL (not used when bucket is private/ACLs disabled)
def s3_url(bucket, key, region):
    if region == "us-east-1":
        host = f"{bucket}.s3.amazonaws.com"
    else:
        host = f"{bucket}.s3.{region}.amazonaws.com"
    return f"https://{host}/{key}"

# Upload MP4 (presigned)
mp4_key = f"videos/{slug}_{ts}_final.mp4"
mp4_url = up_and_sign(out, mp4_key)
print("VIDEO_URL:", mp4_url)

# Upload GIF (NO ACL). Return presigned URL.
if gif and os.path.exists(gif):
    gif_key = f"gifs/{slug}_{ts}.gif"
    gif_url = up_and_sign(gif, gif_key)
    print("GIF_URL:", gif_url)
PY

deploy_slug() {
  local slug="$1"
  local mp4_path="$2"
  local host_domain="$3"

  local out
  out=$(
    /usr/local/bin/deploy_one.sh "$slug" "$mp4_path" "$host_domain" 2>&1 \
    | tee /dev/stderr \
    | sed -n 's~.*\(https\?://[^[:space:]]*/v/[^[:space:]]*/\).*~\1~p'
  )
  if [[ -z "$out" ]]; then
    echo "ERROR: Deploy failed, no URL found." >&2
    return 1
  fi
  echo "$out"
}
