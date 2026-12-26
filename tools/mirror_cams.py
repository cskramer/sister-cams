#!/usr/bin/env python3
"""Turn every camera source in config/cams.json into one baseline JPEG per place.

For each place the sources are tried in order and the first one that produces a
valid picture wins. A place whose sources all fail keeps its previous picture
(until it is more than MAX_AGE_H old, then the file is removed so devices fall
back to the camera's own address). Writes <out>/<id>.jpg and <out>/status.json.

usage: mirror_cams.py CONFIG OUT_DIR
"""
import base64, io, json, os, shutil, subprocess, sys, tempfile, time
import requests
import urllib3
from PIL import Image, ImageStat

MAX_AGE_H = 24
MAX_SIDE = 1280          # downscale only; the device resizes to 800x480 itself
MAX_BYTES = 600_000      # the device buffer is 900 KB, stay well under
MIN_W, MIN_H = 320, 180
UA = "Mozilla/5.0 (X11; Linux x86_64) weather-cam-mirror"
HTTP_TIMEOUT = 20
VIDEO_TIMEOUT = 45
FLAT_SHARE = 0.93        # a frame with this share of one color is blank; the darkest real night view so far had 0.84


def flat_share(im) -> float:
    """Share of the picture (0..1) that is one and the same color, ignoring the top and
    bottom strips where cameras print their name and time. About 1.0 for a blue, gray or
    black "no signal" screen, with or without a line of text on it."""
    small = im.convert("RGB").resize((160, 96), Image.BOX).crop((0, 12, 160, 84))
    raw = small.tobytes()
    px = list(zip(raw[0::3], raw[1::3], raw[2::3]))
    buckets = {}
    for p in px:
        buckets.setdefault((p[0] >> 3, p[1] >> 3, p[2] >> 3), []).append(p)
    top = max(buckets.values(), key=len)
    mid = [sum(c) / len(top) for c in zip(*top)]
    return sum(all(abs(a - b) <= 5 for a, b in zip(p, mid)) for p in px) / len(px)


def to_jpeg(raw: bytes) -> bytes:
    """Decode any picture Pillow knows (jpg/png/webp) and re-encode as baseline JPEG."""
    im = Image.open(io.BytesIO(raw))
    im.load()
    im = im.convert("RGB")
    if im.width < MIN_W or im.height < MIN_H:
        raise ValueError(f"picture too small ({im.width}x{im.height})")
    if max(im.size) > MAX_SIDE:
        s = MAX_SIDE / max(im.size)
        im = im.resize((round(im.width * s), round(im.height * s)), Image.LANCZOS)
    if max(ImageStat.Stat(im.convert("L")).extrema[0][1], 0) < 4:
        raise ValueError("picture is completely black")
    share = flat_share(im)
    if share >= FLAT_SHARE:
        raise ValueError(f"picture is blank ({share:.0%} one color)")
    for q in (88, 80, 70, 60):
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=q, progressive=False, optimize=False)
        if buf.tell() <= MAX_BYTES:
            return buf.getvalue()
    raise ValueError("picture too large even at low quality")


def grab_still(src):
    h = {"User-Agent": UA}
    if src.get("referer"):
        h["Referer"] = src["referer"]
    verify = not src.get("insecure")   # "insecure": true skips certificate checks (broken camera certificates)
    if not verify:
        urllib3.disable_warnings()
    r = requests.get(src["url"], headers=h, timeout=HTTP_TIMEOUT, verify=verify)
    r.raise_for_status()
    return to_jpeg(r.content)


def grab_txdot(src):
    """Texas DOT traffic camera: "district" (e.g. SAT) and "camera" (e.g. "LP 1604 at Bandera")."""
    r = requests.get("https://its.txdot.gov/its/DistrictIts/GetCctvSnapshotByIcdId",
                     params={"icdId": src["camera"], "districtCode": src["district"]},
                     headers={"User-Agent": UA}, timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    return to_jpeg(base64.b64decode(r.json()["snippet"]))


def ffmpeg_frame(url, referer=None):
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "f.jpg")
        cmd = ["ffmpeg", "-y", "-loglevel", "error"]
        if url.startswith("http"):          # http-only options
            cmd += ["-user_agent", UA]
            if referer:
                origin = "/".join(referer.split("/")[:3])
                cmd += ["-headers", f"Referer: {referer}\r\nOrigin: {origin}\r\n"]
        cmd += ["-i", url, "-frames:v", "1", "-q:v", "3", out]
        subprocess.run(cmd, check=True, timeout=VIDEO_TIMEOUT, capture_output=True)
        with open(out, "rb") as f:
            return to_jpeg(f.read())


def grab_hls(src):
    return ffmpeg_frame(src["url"], src.get("referer"))


def grab_youtube(src):
    # YouTube needs a JavaScript runtime for some streams (GitHub's runners have node), and
    # often blocks datacenter addresses outright. Try with node first, then plain.
    last = None
    for extra in (["--js-runtimes", "node"], []):
        try:
            r = subprocess.run(
                ["yt-dlp", "-g", "-f", "best[height<=720]/best", "--no-warnings", *extra, src["url"]],
                check=True, timeout=VIDEO_TIMEOUT, capture_output=True, text=True)
            lines = [l for l in r.stdout.splitlines() if l.strip()]
            if not lines:
                raise ValueError("yt-dlp returned no stream address")
            return ffmpeg_frame(lines[0])
        except Exception as e:
            last = e
    raise last


def grab_page(src):
    """Open a web page (e.g. a video player's embed address) in a headless browser and
    screenshot it. For players that only work inside a page. Options: wait (seconds to let
    the video start, default 10), selector (screenshot just that element, e.g. "video"),
    clip ([x, y, width, height] of the 1280x720 page to keep, e.g. without a player's toolbar)."""
    from playwright.sync_api import sync_playwright
    wait = float(src.get("wait", 10))
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--autoplay-policy=no-user-gesture-required", "--mute-audio"])
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 720}, user_agent=UA)
            page.goto(src["url"], wait_until="domcontentloaded", timeout=30000,
                      referer=src.get("referer"))
            el = None
            if src.get("selector"):
                el = page.wait_for_selector(src["selector"], timeout=15000)
                el.scroll_into_view_if_needed()      # lazy-loaded players start when visible
            page.wait_for_timeout(int(wait * 1000))
            clip = src.get("clip")
            if clip:
                clip = dict(zip(("x", "y", "width", "height"), clip))
            png = el.screenshot() if el else page.screenshot(clip=clip)
        finally:
            browser.close()
    return to_jpeg(png)


GRABBERS = {"still": grab_still, "hls": grab_hls, "youtube": grab_youtube, "page": grab_page, "txdot": grab_txdot}


def main(cfg_path, out_dir):
    cfg = json.load(open(cfg_path))
    os.makedirs(out_dir, exist_ok=True)
    status_path = os.path.join(out_dir, "status.json")
    try:
        old = json.load(open(status_path))
    except Exception:
        old = {}
    now = int(time.time())
    status, ok_n, total = {}, 0, 0
    for group, places in cfg["groups"].items():
        for p in places:
            pid, srcs = p["id"], p.get("sources", [])
            jpg_path = os.path.join(out_dir, pid + ".jpg")
            if not srcs:                               # camera was taken off the list: drop its old picture too
                if os.path.exists(jpg_path):
                    os.remove(jpg_path)
                continue
            total += 1
            errors, used = [], None
            for i, src in enumerate(srcs):
                t = src.get("type", "still")
                try:
                    data = GRABBERS[t](src)
                    tmp = jpg_path + ".tmp"
                    with open(tmp, "wb") as f:
                        f.write(data)
                    os.replace(tmp, jpg_path)
                    used = i
                    status[pid] = {"ok": True, "source": i, "type": t, "bytes": len(data), "last_ok": now}
                    break
                except Exception as e:  # keep going: next source
                    msg = getattr(e, "stderr", None)
                    if isinstance(msg, bytes):
                        msg = msg.decode(errors="replace")
                    errors.append(f"source {i} ({t}): {type(e).__name__}: {(msg or str(e))[:160]}".strip())
            if used is None:
                prev = old.get(pid, {})
                last_ok = prev.get("last_ok", 0)
                stale = (now - last_ok) > MAX_AGE_H * 3600
                if stale and os.path.exists(jpg_path):
                    os.remove(jpg_path)
                status[pid] = {"ok": False, "last_ok": last_ok, "errors": errors,
                               "removed_stale": bool(stale)}
                print(f"FAIL {pid}: " + " | ".join(errors))
            else:
                ok_n += 1
                print(f"ok   {pid}: source {used} ({status[pid]['type']}), {status[pid]['bytes']} bytes")
                for e in errors:                       # earlier sources that failed before this one worked
                    print(f"       skipped: {e}")
    status["_run"] = {"time": now, "ok": ok_n, "total": total}
    with open(status_path, "w") as f:
        json.dump(status, f, indent=1)
    print(f"{ok_n}/{total} cameras updated")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1], sys.argv[2]))
