#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tikhd — grab the highest-bitrate rendition of a TikTok post, no overlay.

Pure stdlib (no pip installs). ffprobe/ffmpeg optional but recommended.

    python3 tikhd.py https://www.tiktok.com/@user/video/7300000000000000000
    python3 tikhd.py https://vm.tiktok.com/ZMxxxxxxx/ -o clip.mp4
    python3 tikhd.py <url> --list              # show every rendition, download nothing
    python3 tikhd.py <url> --codec h264        # keep to H.264 (compat) if a feed exists
    python3 tikhd.py <url> --sort bitrate      # raw bitrate first instead of resolution
    python3 tikhd.py <url> --print-url         # just dump the best CDN URL
    python3 tikhd.py <url> --fallback auto     # opt in to tikwm.com if CDN 403s
    python3 tikhd.py <url> --interpolate-60    # synthesize 60 fps (ffmpeg, slow)

Stuck-IP options for the page fetch:
    --backend curl          uses curl_cffi Chrome TLS (pip install curl_cffi)
    --cookie "..."          logged-in browser cookie header
    --proxy http://host:port
    --backend reader        renders the page via r.jina.ai (3rd party, opt-in:
                            the post URL is sent to r.jina.ai)

How it picks: TikTok ships a `bitrateInfo` array per post (one entry per
rendition: 540p/720p/1080p, h264 or bytevc1/HEVC, each with its own bitrate and
CDN URL). This tool parses it out of the video page, dedupes, and takes the
largest frame, then the highest bitrate within it (`--sort bitrate` flips that
to raw bitrate first). Those CDN URLs are the clean feeds; the watermarked one
lives at `downloadAddr` and is never selected.
"""

from __future__ import annotations

import argparse
import gzip
import http.cookiejar
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass, field

# --------------------------------------------------------------------------- #
# constants
# --------------------------------------------------------------------------- #

UA_WEB = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
UA_WEB_MOBILE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"
)
UA_APP = (
    "com.zhiliaoapp.musically/2023005030 (Linux; U; Android 12; en; Pixel 5; "
    "Build/SQ3A.220705.004; Cronet/58.0.2991.0)"
)

# mobile feed endpoints; tried in order when --mobile is passed. These usually
# want an X-Gorgon signature from a real device, so treat this as best-effort.
MOBILE_HOSTS = [
    "https://api16-normal-c-useast1a.tiktokv.com",
    "https://api22-normal-c-useast2a.tiktokv.com",
    "https://api19-normal-c-useast1a.tiktokv.com",
]

SCRIPT_RE = re.compile(
    r'<script[^>]+id="(__UNIVERSAL_DATA_FOR_REHYDRATION__|SIGI_STATE)"[^>]*>(.*?)</script>',
    re.S,
)
ID_RE = re.compile(r"/(?:video|photo|v|embed/v2)/(\d{6,})")
BARE_ID_RE = re.compile(r"^\s*(\d{15,25})\s*$")
SLUG_RE = re.compile(r"[^\w.@-]+", re.UNICODE)


def die(msg: str, code: int = 1):
    print(f"tikhd: {msg}", file=sys.stderr)
    raise SystemExit(code)


def human(n: int | None) -> str:
    if not n:
        return "?"
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024.0
    return "?"


def mbps(b: int | None) -> str:
    return f"{b / 1e6:.2f} Mbps" if b else "?"


# --------------------------------------------------------------------------- #
# http
# --------------------------------------------------------------------------- #


class Http:
    """Cookie-aware opener with retries; Accept-Encoding: identity so we never
    have to think about brotli."""

    def __init__(self, ua: str = UA_WEB, cookie: str | None = None, timeout: int = 30,
                 proxy: str | None = None):
        self.ua = ua
        self.cookie = cookie or ""
        self.timeout = timeout
        handlers = [urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())]
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        self.opener = urllib.request.build_opener(*handlers)

    def headers(self, extra: dict | None = None) -> dict:
        h = {
            "User-Agent": self.ua,
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "identity",
        }
        if self.cookie:
            h["Cookie"] = self.cookie
        if extra:
            h.update({k: v for k, v in extra.items() if v is not None})
        return h

    def _decode(self, raw: bytes, hdrs: dict) -> bytes:
        enc = (hdrs.get("Content-Encoding") or "").lower()
        if enc == "gzip" and raw[:2] == b"\x1f\x8b":
            return gzip.decompress(raw)
        if enc == "deflate":
            try:
                return zlib.decompress(raw)
            except zlib.error:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
        return raw

    def get(self, url: str, extra=None, retries: int = 3, timeout: int | None = None):
        """-> (final_url, body_bytes, headers_dict)"""
        err = None
        for attempt in range(retries):
            try:
                req = urllib.request.Request(url, headers=self.headers(extra))
                with self.opener.open(req, timeout=timeout or self.timeout) as r:
                    hdrs = dict(r.headers)
                    return r.geturl(), self._decode(r.read(), hdrs), hdrs
            except urllib.error.HTTPError as e:
                err = e
                if e.code in (400, 401, 403, 404, 410):
                    raise
                time.sleep(1.2 * (attempt + 1))
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                err = e
                time.sleep(1.2 * (attempt + 1))
        raise RuntimeError(f"GET {url} failed: {err}")

    def open(self, url: str, extra=None, timeout: int = 60):
        req = urllib.request.Request(url, headers=self.headers(extra))
        return self.opener.open(req, timeout=timeout)


# --------------------------------------------------------------------------- #
# link handling
# --------------------------------------------------------------------------- #


def resolve(url: str, http: Http) -> str:
    """Follow vm.tiktok.com / /t/ short links to the canonical video URL."""
    url = url.strip()
    if BARE_ID_RE.match(url):
        return url
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url
    short = ("vm.tiktok.com" in url) or ("vt.tiktok.com" in url) or re.search(
        r"tiktok\.com/(t|v)/", url
    )
    if short:
        try:
            final, _, _ = http.get(url, extra={"Accept": "text/html,*/*"}, retries=2)
            return final
        except Exception:
            return url
    return url


def parse_id(url: str) -> str | None:
    m = BARE_ID_RE.match(url or "")
    if m:
        return m.group(1)
    m = ID_RE.search(url or "")
    if m:
        return m.group(1)
    if "tiktok.com" in (url or ""):
        # last-resort: a long digit run in the path
        tail = urllib.parse.urlparse(url).path
        m = re.search(r"(\d{15,25})", tail)
        if m:
            return m.group(1)
    return None


# --------------------------------------------------------------------------- #
# metadata extraction
# --------------------------------------------------------------------------- #


def _json_scripts(html: str):
    for m in SCRIPT_RE.finditer(html):
        try:
            blob = json.loads(m.group(2))
        except json.JSONDecodeError:
            continue
        yield m.group(1), blob


def item_from_page(html: str, aweme_id: str | None) -> dict | None:
    for sid, blob in _json_scripts(html):
        if sid == "__UNIVERSAL_DATA_FOR_REHYDRATION__":
            scope = blob.get("__DEFAULT_SCOPE__") or {}
            detail = scope.get("webapp.video-detail") or {}
            code = detail.get("statusCode")
            if code not in (0, None):
                raise LookupError(_status_text(int(code)))
            item = (detail.get("itemInfo") or {}).get("itemStruct")
            if item:
                return item
        elif sid == "SIGI_STATE":
            mod = blob.get("ItemModule") or {}
            if aweme_id and aweme_id in mod:
                return mod[aweme_id]
            if mod:
                return next(iter(mod.values()))
    return None


def _status_text(code: int) -> str:
    table = {
        10204: "post deleted, region-locked or never existed",
        10216: "post is private",
        10221: "age-restricted / login required",
        10222: "post is private",
    }
    return table.get(code, f"page returned statusCode={code}")


def item_from_mobile(aweme_id: str, http: Http) -> dict | None:
    params = {
        "aweme_id": aweme_id,
        "aid": "1988",
        "app_name": "trill",
        "version_code": "290100",
        "device_platform": "android",
        "os_version": "12",
        "device_type": "Pixel 5",
        "channel": "googleplay",
        "device_id": "0",
        "iid": "0",
    }
    q = urllib.parse.urlencode(params)
    for host in MOBILE_HOSTS:
        try:
            _, body, _ = http.get(
                f"{host}/aweme/v1/feed/?{q}",
                extra={"User-Agent": UA_APP, "Accept": "application/json"},
                retries=1,
                timeout=15,
            )
            data = json.loads(body)
            lst = data.get("aweme_list") or []
            if lst:
                return lst[0]
        except Exception:
            continue
    return None


# --------------------------------------------------------------------------- #
# page fetch backends
# --------------------------------------------------------------------------- #
#
# TikTok puts the full item JSON (including bitrateInfo) into the video page
# HTML. From residential IPs a plain GET gets it. From datacenter/VPS IPs the
# edge serves an anti-bot "Please wait..." shell instead, so there are three
# ways in:
#   direct  - plain urllib (+ cookies / proxy)            zero deps, default
#   curl    - curl_cffi with Chrome TLS fingerprint       pip install curl_cffi
#   reader  - r.jina.ai renders the page and returns HTML explicit opt-in, 3rd party
#   mobile  - app feed endpoint (needs X-Gorgon signing)  rarely works unsigned
#
# `auto` stays local: direct -> curl_cffi (if installed). It never contacts a
# third-party service on its own; `reader` must be requested explicitly.
# --------------------------------------------------------------------------- #


def _has_curl_cffi() -> bool:
    import importlib.util

    return importlib.util.find_spec("curl_cffi") is not None


def fetch_html_direct(url: str, http: Http) -> str:
    _, body, _ = http.get(url, extra={"Accept": "text/html,application/xhtml+xml"})
    return body.decode("utf-8", "replace")


def fetch_html_curl(url: str, impersonate: str = "chrome124", timeout: int = 30) -> str:
    from curl_cffi import requests as creq  # type: ignore

    r = creq.get(
        url,
        impersonate=impersonate,
        timeout=timeout,
        headers={"Accept-Language": "en-US,en;q=0.9", "Accept": "text/html,application/xhtml+xml"},
    )
    r.raise_for_status()
    return r.text


def fetch_html_reader(url: str, http: Http) -> str:
    _, body, _ = http.get(
        "https://r.jina.ai/" + url,
        extra={"X-Return-Format": "html", "Accept": "text/html"},
        retries=2,
        timeout=60,
    )
    return body.decode("utf-8", "replace")


def page_backends(final_url: str, aweme_id: str, http: Http, backend: str, impersonate: str):
    page_url = final_url if final_url.startswith("http") else (
        f"https://www.tiktok.com/@_/video/{aweme_id}"
    )
    out = []
    if backend in ("auto", "direct"):
        out.append(("direct", lambda: fetch_html_direct(page_url, http)))
    if backend in ("auto", "curl") and _has_curl_cffi():
        out.append(("curl_cffi", lambda: fetch_html_curl(page_url, impersonate, http.timeout)))
    if backend == "reader":
        out.append(("reader", lambda: fetch_html_reader(page_url, http)))
    return out


# --------------------------------------------------------------------------- #
# third-party fallback
# --------------------------------------------------------------------------- #

TIKWM_API = "https://www.tikwm.com/api/"


def tikwm_variants(post_url: str, http: Http, width: int = 0, height: int = 0) -> list[Variant]:
    """Resolve through tikwm.com. Only used when every CDN link from the page
    returns 403 (happens when the page was fetched through a proxy in another
    region, or when TikTok signs the link for someone else's IP)."""
    post_url = post_url.split("#")[0].split("?")[0]
    q = urllib.parse.urlencode({"url": post_url})
    _, body, _ = http.get(
        TIKWM_API + "?" + q,
        extra={"Accept": "application/json", "Referer": "https://www.tikwm.com/"},
        retries=2,
        timeout=25,
    )
    data = json.loads(body)
    if data.get("code") not in (0, None):
        raise RuntimeError(str(data.get("msg") or "tikwm отказал"))
    d = data.get("data") or {}
    out: list[Variant] = []
    for key, tag in (("hdplay", "hd"), ("play", "sd")):
        u = d.get(key)
        if not u:
            continue
        if u.startswith("/"):
            u = "https://www.tikwm.com" + u
        out.append(
            Variant(
                urls=[u], width=width, height=height, bitrate=0,
                size=int(d.get("hd_size") or d.get("size") or 0),
                codec="", gear=f"tikwm:{tag}", origin="tikwm",
            )
        )
    return out


# --------------------------------------------------------------------------- #
# renditions
# --------------------------------------------------------------------------- #


@dataclass
class Variant:
    urls: list[str] = field(default_factory=list)
    width: int = 0
    height: int = 0
    bitrate: int = 0
    size: int = 0
    codec: str = ""
    gear: str = ""
    origin: str = ""

    @property
    def pixels(self) -> int:
        return self.width * self.height

    def is_hevc(self) -> bool:
        c = self.codec.lower()
        return any(k in c for k in ("bytevc1", "h265", "hevc", "hvc1", "hev1"))

    def is_h264(self) -> bool:
        c = self.codec.lower()
        return any(k in c for k in ("h264", "avc", "avc1"))

    def res(self) -> str:
        if not self.width or not self.height:
            return "?"
        short, long_ = sorted((self.width, self.height))
        return f"{short}x{long_}"

    def describe(self) -> str:
        return (
            f"{self.res():>9}  {mbps(self.bitrate):>9}  {human(self.size):>9}  "
            f"{(self.codec or '?'):<7}  {self.gear or self.origin}"
        )


def _urls(*candidates) -> list[str]:
    out: list[str] = []
    for c in candidates:
        if not c:
            continue
        if isinstance(c, str):
            out.append(c)
        elif isinstance(c, dict):
            for u in c.get("UrlList") or c.get("url_list") or []:
                out.append(u)
        elif isinstance(c, (list, tuple)):
            out.extend(u for u in c if isinstance(u, str))
    seen, uniq = set(), []
    for u in out:
        if u and u not in seen:
            seen.add(u)
            uniq.append(u)
    return uniq


def variants_from_item(item: dict, origin: str = "page") -> list[Variant]:
    v = item.get("video") or {}
    base_w = int(v.get("width") or 0)
    base_h = int(v.get("height") or 0)
    out: list[Variant] = []

    # web page shape: video.bitrateInfo[] with PlayAddr{Width,Height,UrlList}
    for b in v.get("bitrateInfo") or []:
        pa = b.get("PlayAddr") or b.get("play_addr") or {}
        urls = _urls(pa)
        if not urls:
            continue
        out.append(
            Variant(
                urls=urls,
                width=int(pa.get("Width") or pa.get("width") or base_w or 0),
                height=int(pa.get("Height") or pa.get("height") or base_h or 0),
                bitrate=int(b.get("Bitrate") or b.get("bit_rate") or 0),
                size=int(b.get("DataSize") or pa.get("DataSize") or 0),
                codec=str(b.get("CodecType") or b.get("codec_type") or ""),
                gear=str(b.get("GearName") or b.get("gear_name") or ""),
                origin=origin,
            )
        )

    # app/api shape: video.bit_rate[]
    for b in v.get("bit_rate") or []:
        pa = b.get("play_addr") or b.get("PlayAddr") or {}
        urls = _urls(pa)
        if not urls:
            continue
        codec = "bytevc1" if b.get("is_h265") else "h264"
        out.append(
            Variant(
                urls=urls,
                width=int(pa.get("width") or pa.get("Width") or base_w or 0),
                height=int(pa.get("height") or pa.get("Height") or base_h or 0),
                bitrate=int(b.get("bit_rate") or b.get("Bitrate") or 0),
                size=int(pa.get("data_size") or pa.get("DataSize") or 0),
                codec=codec,
                gear=str(b.get("gear_name") or ""),
                origin=origin,
            )
        )

    # plain play address (usually the same 720p/1080p feed, useful as a floor)
    plain = _urls(v.get("playAddr"), v.get("play_addr"))
    if plain:
        # some posts carry no bitrateInfo/bit_rate arrays at all; the legacy
        # fields at video.* still describe that one rendition
        codec = str(v.get("codecType") or v.get("codec_type") or "")
        if not codec and v.get("isH265"):
            codec = "bytevc1"
        out.append(
            Variant(
                urls=plain,
                width=base_w,
                height=base_h,
                bitrate=int(v.get("bitrate") or 0),
                size=int(v.get("size") or 0),
                codec=codec,
                gear=str(v.get("definition") or v.get("ratio") or "play_addr"),
                origin=origin,
            )
        )
    return out


def dedupe(vs: list[Variant]) -> list[Variant]:
    buckets: dict[tuple, Variant] = {}
    for v in vs:
        key = (v.bitrate // 1000, v.width, v.height, v.codec.lower(), v.size // 4096)
        cur = buckets.get(key)
        if cur is None:
            buckets[key] = v
        else:
            for u in v.urls:
                if u not in cur.urls:
                    cur.urls.append(u)
            cur.size = cur.size or v.size
    return list(buckets.values())


def pick(vs: list[Variant], prefer: str = "auto", sort: str = "resolution") -> Variant:
    pool = vs
    if prefer == "h264":
        pool = [v for v in vs if v.is_h264()] or vs
    elif prefer == "hevc":
        pool = [v for v in vs if v.is_hevc()] or vs
    if sort == "bitrate":
        key = lambda v: (v.bitrate or 0, v.pixels, v.size)  # noqa: E731
    else:
        key = lambda v: (v.pixels, v.bitrate or 0, v.size)  # noqa: E731
    return max(pool, key=key)


# --------------------------------------------------------------------------- #
# download
# --------------------------------------------------------------------------- #


def download(
    http: Http,
    var: Variant,
    dest: str,
    resume: bool = True,
    quiet: bool = False,
    on_progress=None,
    error_sink: list | None = None,
) -> bool:
    part = dest + ".part"
    os.makedirs(os.path.dirname(os.path.abspath(dest)) or ".", exist_ok=True)
    attempts = []
    for u in var.urls:
        attempts.append((u, {"Referer": "https://www.tiktok.com/", "Accept": "*/*"}))
        attempts.append((u, {"Accept": "*/*"}))  # some CDN hosts reject a Referer
    errs: list[str] = []
    for url, extra in attempts:
        try:
            offset = os.path.getsize(part) if resume and os.path.exists(part) else 0
            if offset:
                extra["Range"] = f"bytes={offset}-"
            r = http.open(url, extra=extra)
            mode = "ab" if (offset and getattr(r, "status", 200) == 206) else "wb"
            if mode == "wb":
                offset = 0
            total = int(r.headers.get("Content-Length") or 0) + offset
            got, t0, last = offset, time.time(), 0.0
            with open(part, mode) as f:
                while True:
                    chunk = r.read(1 << 16)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    now = time.time()
                    if now - last > 0.15 or got == total:
                        last = now
                        speed = (got - offset) / max(now - t0, 1e-6)
                        if on_progress:
                            on_progress(got, total, speed)
                        if quiet:
                            continue
                        if total:
                            pct = 100.0 * got / total
                            sys.stderr.write(
                                f"\r  {human(got)} / {human(total)}  {pct:5.1f}%  "
                                f"{human(int(speed))}/s   "
                            )
                        else:
                            sys.stderr.write(f"\r  {human(got)}  {human(int(speed))}/s   ")
                        sys.stderr.flush()
            if not quiet:
                sys.stderr.write("\n")
            if total and got != total:
                raise IOError(f"short read: {got}/{total}")
            os.replace(part, dest)
            return True
        except Exception as e:
            errs.append(f"{e.__class__.__name__}: {e}")
            if error_sink is not None:
                error_sink.append(str(e))
            continue
    if not quiet and errs:
        sys.stderr.write(f"  ! all {len(errs)} mirror attempt(s) failed: {errs[0]}\n")
    return False


# --------------------------------------------------------------------------- #
# media inspection / post-processing
# --------------------------------------------------------------------------- #


def ffprobe(path: str) -> dict | None:
    exe = shutil.which("ffprobe")
    if not exe:
        return None
    try:
        raw = subprocess.run(
            [exe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path],
            capture_output=True,
            text=True,
            timeout=180,
            check=True,
        ).stdout
        return json.loads(raw)
    except Exception:
        return None


def _fps(s: str | None) -> float:
    if not s or "/" not in s:
        return 0.0
    num, den = s.split("/", 1)
    try:
        return float(num) / float(den) if float(den) else 0.0
    except ValueError:
        return 0.0


def report(path: str, probe: bool = True) -> None:
    st = os.path.getsize(path) if os.path.exists(path) else 0
    print(f"\nsaved  {path}")
    print(f"size   {human(st)}")
    info = ffprobe(path) if probe else None
    if not info:
        return
    v = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    fmt = info.get("format") or {}
    dur = float(fmt.get("duration") or 0)
    if v:
        print(
            f"video  {v.get('codec_name')}  {v.get('width')}x{v.get('height')}  "
            f"{_fps(v.get('avg_frame_rate') or v.get('r_frame_rate')):.3f} fps  "
            f"{mbps(int(v.get('bit_rate') or 0))}"
        )
    if dur:
        print(f"length {dur:.2f} s")
    ob = int(fmt.get("bit_rate") or 0)
    if ob:
        print(f"mux    {mbps(ob)} overall")


def remux(src: str, dest: str) -> bool:
    ff = shutil.which("ffmpeg")
    if not ff:
        return False
    try:
        subprocess.run(
            [ff, "-y", "-v", "error", "-i", src, "-c", "copy", "-movflags", "+faststart", dest],
            check=True,
            timeout=600,
        )
        return True
    except Exception:
        return False


def interpolate_60(src: str, dest: str) -> bool:
    ff = shutil.which("ffmpeg")
    if not ff:
        return False
    print("interpolating to 60 fps (minterpolate mci/aobmc — this is slow and synthetic)")
    try:
        subprocess.run(
            [
                ff, "-y", "-v", "warning", "-i", src,
                "-vf", "minterpolate=fps=60:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1",
                "-c:v", "libx264", "-preset", "slow", "-crf", "16",
                "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", dest,
            ],
            check=True,
            timeout=6 * 3600,
        )
        return True
    except Exception as e:
        print(f"  ffmpeg failed: {e}", file=sys.stderr)
        return False


# --------------------------------------------------------------------------- #
# cli
# --------------------------------------------------------------------------- #


def default_name(item: dict, var: Variant) -> str:
    author = item.get("author") or {}
    uid = author.get("uniqueId") or author.get("unique_id") or "tiktok"
    aid = str(item.get("id") or item.get("aweme_id") or "video")
    short = min(var.width, var.height) if var.width and var.height else 0
    tag = f"{short}p" if short else "best"
    return SLUG_RE.sub("_", f"@{uid}_{aid}_{tag}") + ".mp4"


def download_slideshow(item: dict, dest_dir: str, http: Http) -> int:
    imgs = ((item.get("imagePost") or {}).get("images")) or []
    if not imgs:
        return 0
    os.makedirs(dest_dir, exist_ok=True)
    n = 0
    for i, img in enumerate(imgs, 1):
        urls = _urls(img.get("imageURL"), img.get("image_url"))
        if not urls:
            continue
        path = os.path.join(dest_dir, f"{i:02d}.jpg")
        if download(http, Variant(urls=urls), path, quiet=True):
            n += 1
    music = _urls((item.get("music") or {}).get("playUrl"))
    if music:
        download(http, Variant(urls=music), os.path.join(dest_dir, "audio.mp3"), quiet=True)
    return n


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="tikhd",
        description="Fetch the highest-bitrate, overlay-free rendition of a TikTok post.",
        epilog="web UI:  tikhd serve --port 8787      (tikhd serve --help for server flags)",
    )
    ap.add_argument("url", help="video URL, short link (vm.tiktok.com/...) or bare aweme id")
    ap.add_argument("-o", "--output", help="output file (default: @user_id_NNNp.mp4)")
    ap.add_argument("--list", action="store_true", help="list all renditions and exit")
    ap.add_argument("--codec", choices=("auto", "h264", "hevc"), default="auto",
                    help="codec preference; falls back if no rendition uses it")
    ap.add_argument("--sort", choices=("resolution", "bitrate"), default="resolution",
                    help="resolution: biggest frame, then bitrate (default). "
                         "bitrate: raw bitrate first, resolution breaks ties")
    ap.add_argument("--mobile", action="store_true",
                    help="also query the app feed endpoint (usually needs request signing)")
    ap.add_argument("--backend", choices=("auto", "direct", "curl", "reader", "mobile"),
                    default="direct",
                    help="how to fetch the page: direct (default)|auto(direct, then curl_cffi)|"
                         "curl(curl_cffi)|reader(r.jina.ai, 3rd party)|mobile")
    ap.add_argument("--impersonate", default="chrome124",
                    help="curl_cffi TLS profile (default chrome124)")
    ap.add_argument("--proxy", help="http(s) proxy for page/CDN requests, e.g. http://127.0.0.1:8080")
    ap.add_argument("--fallback", choices=("auto", "off"), default="off",
                    help="if every CDN mirror 403s, retry via tikwm.com (3rd party, default off)")
    ap.add_argument("--cookie", help='raw Cookie header, e.g. "tt_webid_v2=...; ..."')
    ap.add_argument("--user-agent", default=None, help="override User-Agent")
    ap.add_argument("--no-resume", action="store_true", help="ignore .part files")
    ap.add_argument("--no-probe", action="store_true", help="skip ffprobe verification")
    ap.add_argument("--print-url", action="store_true", help="print the chosen CDN URL only")
    ap.add_argument("--interpolate-60", action="store_true",
                    help="synthesize 60 fps with ffmpeg after download")
    ap.add_argument("--remux", action="store_true",
                    help="rewrap into clean mp4 with faststart after download (no re-encode)")
    ap.add_argument("--timeout", type=int, default=30)
    ap.add_argument("-q", "--quiet", action="store_true")
    args = ap.parse_args(argv)

    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

    http = Http(ua=args.user_agent or UA_WEB, cookie=args.cookie,
                timeout=args.timeout, proxy=args.proxy)

    final = resolve(args.url, http)
    aweme_id = parse_id(final) or parse_id(args.url)
    if not aweme_id:
        die("could not find an aweme id in that link")

    item, used, notes = None, None, []
    for name, fn in page_backends(final, aweme_id, http, args.backend, args.impersonate):
        try:
            html = fn()
        except Exception as e:
            notes.append(f"{name}: {e.__class__.__name__}")
            continue
        try:
            item = item_from_page(html, aweme_id)
        except LookupError as e:
            die(str(e))
        if item:
            used = name
            break
        # retry once with a mobile-web UA before giving up on this backend
        if name == "direct":
            try:
                http.ua = UA_WEB_MOBILE
                html = fn()
                item = item_from_page(html, aweme_id)
            except Exception:
                pass
            finally:
                http.ua = args.user_agent or UA_WEB
            if item:
                used = name + "+mobile-ua"
                break
        notes.append(f"{name}: anti-bot shell")

    if item is None and (args.mobile or args.backend == "mobile"):
        item = item_from_mobile(aweme_id, http)
        used = "mobile-api" if item else used

    if item is None:
        die(
            "could not read post metadata. " + "; ".join(notes) +
            "\n  this IP got TikTok's anti-bot wall. try one of:\n"
            "    --backend curl          (needs: pip install curl_cffi)\n"
            "    --cookie 'tt_webid_v2=...; ...'   (from a logged-in browser)\n"
            "    --proxy http://residential-proxy:port\n"
            "    --backend reader        (r.jina.ai, third party: sends the post URL to r.jina.ai)"
        )
    if not args.quiet and used not in ("direct", None):
        print(f"  metadata via {used}", file=sys.stderr)

    variants = variants_from_item(item, "page")
    if not variants:
        variants = variants_from_item(item, "api")
    variants = dedupe([v for v in variants if v.urls])
    if not variants:
        if (item.get("imagePost") or {}).get("images"):
            d = args.output or SLUG_RE.sub("_", str(item.get("id") or aweme_id))
            n = download_slideshow(item, d, http)
            print(f"slideshow: {n} image(s) -> {d}/")
            return 0
        die("post has no downloadable video rendition")

    variants.sort(key=lambda v: (v.pixels, v.bitrate, v.size), reverse=True)
    best = pick(variants, args.codec, args.sort)

    if args.list:
        print(f"{'res':>9}  {'bitrate':>9}  {'size':>9}  {'codec':<7}  gear")
        for v in variants:
            mark = " *" if v is best else "  "
            print(mark + v.describe())
        print(f"\nbest: {best.res()} {mbps(best.bitrate)} {best.codec or '?'}")
        return 0
    if not args.quiet:
        print(f"picked {best.res()}  {mbps(best.bitrate)}  {best.codec or '?'}  "
              f"({len(variants)} rendition(s) seen)")

    if args.print_url:
        print("\n".join(best.urls))
        return 0

    dest = args.output or default_name(item, best)
    if not args.quiet:
        print(f"-> {dest}")
    ok = download(http, best, dest, resume=not args.no_resume, quiet=args.quiet)

    if not ok and args.fallback != "off":
        post_url = final if final.startswith("http") else f"https://www.tiktok.com/@_/video/{aweme_id}"
        try:
            fb = tikwm_variants(post_url, http, best.width, best.height)
        except Exception as e:
            fb = []
            if not args.quiet:
                print(f"  fallback unavailable: {e}", file=sys.stderr)
        if fb:
            if not args.quiet:
                print(f"  CDN returned 403 — retrying via tikwm.com ({fb[0].gear})",
                      file=sys.stderr)
            for cand in fb:
                if download(http, cand, dest, resume=False, quiet=args.quiet):
                    best = cand
                    ok = True
                    break

    if not ok:
        die(
            "all mirrors failed for that rendition.\n"
            "  CDN links from the page can be signed for another IP (happens when the page "
            "came through a reader/proxy).\n"
            "  try: --backend direct --cookie '...'  (links signed for your own IP)\n"
            "       --fallback auto                 (retry via tikwm.com; sends URL to a 3rd party)\n"
            "       --list                          (see what renditions exist)"
        )

    report(dest, probe=not args.no_probe)

    if args.remux:
        out = os.path.splitext(dest)[0] + ".remux.mp4"
        if remux(dest, out):
            print(f"remuxed -> {out}")
        else:
            print("remux skipped (ffmpeg missing or failed)", file=sys.stderr)

    if args.interpolate_60:
        out = os.path.splitext(dest)[0] + "_60fps.mp4"
        if interpolate_60(dest, out):
            print(f"60 fps -> {out}")

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        sys.stderr.write("\ninterrupted\n")
        raise SystemExit(130)
