#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tikhd-web — local web UI for tikhd.py.

    python3 tikhd_web.py                 # http://127.0.0.1:8787
    python3 tikhd_web.py --port 9000 --open

Paste a TikTok link, pick a rendition, download it. Files land in ~/.tikhd.
Pure stdlib; ffprobe/ffmpeg optional (for the stats line and --remux).
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import uuid
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tikhd  # noqa: E402

BACKENDS = ("auto", "direct", "curl", "reader", "mobile")
QUIET = False


# --------------------------------------------------------------------------- #
# state
# --------------------------------------------------------------------------- #


class Store:
    def __init__(self, outdir: str):
        self.lock = threading.Lock()
        self.resolved: dict[str, dict] = {}
        self.jobs: dict[str, dict] = {}
        self.order: list[str] = []
        self.outdir = outdir
        os.makedirs(outdir, exist_ok=True)

    def add_resolved(self, rec: dict) -> str:
        key = uuid.uuid4().hex[:12]
        with self.lock:
            self.resolved[key] = rec
            # keep the cache bounded
            if len(self.resolved) > 64:
                for k in list(self.resolved)[:16]:
                    self.resolved.pop(k, None)
        return key

    def add_job(self, job: dict) -> None:
        with self.lock:
            self.jobs[job["id"]] = job
            self.order.insert(0, job["id"])

    def drop_job(self, jid: str) -> None:
        with self.lock:
            job = self.jobs.pop(jid, None)
            if jid in self.order:
                self.order.remove(jid)
        if not job:
            return
        for p in (job.get("path"), (job.get("path") or "") + ".part"):
            try:
                if p and os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass


# --------------------------------------------------------------------------- #
# metadata
# --------------------------------------------------------------------------- #


def resolve_meta(url: str, backend: str, cookie: str | None, impersonate: str):
    """-> (item, http, backend_used)"""
    http = tikhd.Http(cookie=cookie, timeout=30)
    final = tikhd.resolve(url, http)
    aweme_id = tikhd.parse_id(final) or tikhd.parse_id(url)
    if not aweme_id:
        raise ValueError("в ссылке нет id видео — проверь, что это ссылка на пост TikTok")

    item, used, notes = None, None, []
    for name, fn in tikhd.page_backends(final, aweme_id, http, backend, impersonate):
        try:
            html = fn()
        except Exception as e:
            notes.append(f"{name}: {e.__class__.__name__}")
            continue
        try:
            item = tikhd.item_from_page(html, aweme_id)
        except LookupError as e:
            raise ValueError(str(e))
        if item:
            used = name
            break
        notes.append(f"{name}: антибот-заглушка")

    if item is None and backend == "mobile":
        item = tikhd.item_from_mobile(aweme_id, http)
        if item:
            used = "mobile-api"

    if item is None:
        raise RuntimeError(
            "не удалось прочитать страницу: " + ", ".join(notes) + ". "
            "Попробуй cookie из залогиненного браузера, бэкенд curl или "
            "явно выбери reader (r.jina.ai — сторонний сервис, ссылка уйдёт наружу)."
        )
    return item, http, used


def probe_summary(path: str) -> dict | None:
    info = tikhd.ffprobe(path)
    if not info:
        return None
    v = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    fmt = info.get("format") or {}
    out = {"duration": float(fmt.get("duration") or 0)}
    if v:
        fps = tikhd._fps(v.get("avg_frame_rate") or v.get("r_frame_rate"))
        out.update(
            codec=v.get("codec_name"),
            width=v.get("width"),
            height=v.get("height"),
            fps=round(fps, 2),
            bitrate=int(v.get("bit_rate") or 0) or int(fmt.get("bit_rate") or 0),
        )
    return out


# --------------------------------------------------------------------------- #
# jobs
# --------------------------------------------------------------------------- #


def job_json(j: dict) -> dict:
    keys = ("id", "label", "status", "got", "total", "speed", "error", "probe",
            "size", "filename", "note", "kind")
    return {k: j.get(k) for k in keys}


def run_job(store: Store, job: dict) -> None:
    job["status"] = "running"
    try:
        if job["kind"] == "slideshow":
            d = os.path.join(store.outdir, job["id"] + "_images")
            n = tikhd.download_slideshow(job["item"], d, job["http"])
            zp = os.path.join(store.outdir, job["id"] + ".zip")
            with zipfile.ZipFile(zp, "w", zipfile.ZIP_STORED) as z:
                for f in sorted(os.listdir(d)):
                    z.write(os.path.join(d, f), arcname=f)
            job["path"] = zp
            job["size"] = os.path.getsize(zp)
            job["filename"] = job["label"] + ".zip"
            job["note"] = f"{n} изображений"
            job["status"] = "done"
            return

        def cb(got: int, total: int, speed: float) -> None:
            job["got"], job["total"], job["speed"] = got, total, speed

        ok = tikhd.download(
            job["http"], job["variant"], job["path"],
            quiet=True, on_progress=cb, error_sink=job["errors"],
        )
        if not ok and job.get("fallback") and job.get("url"):
            try:
                v = job.get("variant")
                fb = tikhd.tikwm_variants(
                    job["url"], job["http"],
                    getattr(v, "width", 0) or 0, getattr(v, "height", 0) or 0,
                )
            except Exception:
                fb = []
            for cand in fb:
                job["got"], job["total"], job["speed"] = 0, 0, 0.0
                if tikhd.download(job["http"], cand, job["path"], resume=False,
                                  quiet=True, on_progress=cb, error_sink=job["errors"]):
                    ok = True
                    job["note"] = "через tikwm.com"
                    break
        if not ok:
            job["status"] = "error"
            job["error"] = (job["errors"][0] if job["errors"] else "все CDN-зеркала отказали")
            return
        if job.get("remux"):
            tmp = job["path"] + ".remux.mp4"
            if tikhd.remux(job["path"], tmp):
                os.replace(tmp, job["path"])
        job["size"] = os.path.getsize(job["path"])
        job["probe"] = probe_summary(job["path"])
        job["status"] = "done"
    except Exception as e:
        job["status"] = "error"
        job["error"] = f"{type(e).__name__}: {e}"


# --------------------------------------------------------------------------- #
# http handler
# --------------------------------------------------------------------------- #


class Handler(BaseHTTPRequestHandler):
    server_version = "tikhd-web"
    store: Store

    # -- plumbing ---------------------------------------------------------- #

    def log_message(self, fmt, *args):  # noqa: A003
        if not QUIET:
            sys.stderr.write("  %s\n" % (fmt % args))

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _err(self, msg: str, code: int = 400):
        self._json({"error": msg}, code)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        raw = self.rfile.read(n)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise ValueError("bad json")
        if not isinstance(data, dict):
            raise ValueError("bad json")
        return data

    # -- routes ------------------------------------------------------------ #

    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                return self._send(200, HTML.encode("utf-8"), "text/html; charset=utf-8")
            if path == "/api/jobs":
                with self.store.lock:
                    jobs = [job_json(self.store.jobs[i]) for i in self.store.order
                            if i in self.store.jobs]
                return self._json({"jobs": jobs})
            m = re.fullmatch(r"/api/jobs/([0-9a-f]{6,20})", path)
            if m:
                job = self.store.jobs.get(m.group(1))
                if not job:
                    return self._err("нет такой загрузки", 404)
                return self._json(job_json(job))
            m = re.fullmatch(r"/api/jobs/([0-9a-f]{6,20})/file", path)
            if m:
                job = self.store.jobs.get(m.group(1))
                if not job or job.get("status") != "done" or not job.get("path"):
                    return self._err("файл ещё не готов", 404)
                return self._send_file(job["path"], job.get("filename") or "video.mp4")
            return self._err("not found", 404)
        except BrokenPipeError:
            pass
        except Exception as e:
            try:
                self._err(f"{type(e).__name__}: {e}", 500)
            except Exception:
                pass

    do_HEAD = do_GET

    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path
        try:
            body = self._body()
            if path == "/api/resolve":
                return self._json(api_resolve(self.store, body))
            if path == "/api/jobs":
                return self._json(api_new_job(self.store, body))
            return self._err("not found", 404)
        except ValueError as e:
            self._err(str(e), 400)
        except RuntimeError as e:
            self._err(str(e), 502)
        except Exception as e:
            self._err(f"{type(e).__name__}: {e}", 500)

    def do_DELETE(self):  # noqa: N802
        m = re.fullmatch(r"/api/jobs/([0-9a-f]{6,20})", urlparse(self.path).path)
        if not m:
            return self._err("not found", 404)
        self.store.drop_job(m.group(1))
        self._json({"ok": True})

    # -- file streaming ---------------------------------------------------- #

    def _send_file(self, path: str, name: str):
        size = os.path.getsize(path)
        ctype = "application/zip" if path.endswith(".zip") else "video/mp4"
        start, end, partial = 0, size - 1, False
        rng = self.headers.get("Range")
        if rng:
            mm = re.match(r"bytes=(\d*)-(\d*)", rng.strip())
            if mm and (mm.group(1) or mm.group(2)):
                if mm.group(1):
                    start = int(mm.group(1))
                if mm.group(2):
                    end = min(int(mm.group(2)), size - 1)
                partial = True
                if start > end:
                    return self._err("bad range", 416)
        length = end - start + 1
        safe = re.sub(r"[^\w.@-]", "_", name)
        disp = f"attachment; filename=\"{safe}\"; filename*=UTF-8''{quote(name)}"
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Content-Disposition", disp)
        self.send_header("Accept-Ranges", "bytes")
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(1 << 16, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)


# --------------------------------------------------------------------------- #
# api
# --------------------------------------------------------------------------- #


def api_resolve(store: Store, body: dict) -> dict:
    url = str(body.get("url") or "").strip()
    if not url:
        raise ValueError("вставь ссылку")
    backend = body.get("backend") if body.get("backend") in BACKENDS else "direct"
    cookie = (body.get("cookie") or "").strip() or None
    sort = body.get("sort") if body.get("sort") in ("resolution", "bitrate") else "resolution"
    codec = body.get("codec") if body.get("codec") in ("auto", "h264", "hevc") else "auto"

    item, http_client, used = resolve_meta(url, backend, cookie, "chrome124")
    variants = tikhd.dedupe([v for v in tikhd.variants_from_item(item) if v.urls])
    variants.sort(key=lambda v: (v.pixels, v.bitrate, v.size), reverse=True)

    video = item.get("video") or {}
    author = (item.get("author") or {})
    desc = (item.get("desc") or "").strip()
    cover = video.get("cover") or video.get("originCover") or ""

    if not variants:
        images = (item.get("imagePost") or {}).get("images") or []
        if not images:
            raise ValueError("в посте нет ни видео, ни картинок")
        key = store.add_resolved({"kind": "slideshow", "item": item, "http": http_client,
                                  "variants": [], "url": url})
        return {
            "key": key, "backend": used, "kind": "slideshow",
            "author": author.get("uniqueId") or "", "desc": desc, "cover": cover,
            "duration": float(video.get("duration") or 0),
            "best": 0, "renditions": [{"i": 0, "res": "images", "bitrate": 0,
                                       "size": 0, "codec": "", "gear": f"{len(images)} файлов",
                                       "url": ""}],
        }

    best = tikhd.pick(variants, codec, sort)
    renditions = []
    for i, v in enumerate(variants):
        renditions.append({
            "i": i, "res": v.res(), "bitrate": v.bitrate, "size": v.size,
            "codec": v.codec, "gear": v.gear, "url": v.urls[0],
        })
    key = store.add_resolved({"kind": "video", "item": item, "http": http_client,
                              "variants": variants, "url": url})
    return {
        "key": key, "backend": used, "kind": "video",
        "author": author.get("uniqueId") or "", "desc": desc, "cover": cover,
        "duration": float(video.get("duration") or 0),
        "best": variants.index(best), "renditions": renditions,
    }


def api_new_job(store: Store, body: dict) -> dict:
    key = str(body.get("key") or "")
    rec = store.resolved.get(key)
    if not rec:
        raise ValueError("сессия устарела — разбери ссылку заново")
    idx = int(body.get("index") or 0)
    jid = uuid.uuid4().hex[:10]
    author = (rec["item"].get("author") or {}).get("uniqueId") or "tiktok"
    vid = str(rec["item"].get("id") or "video")
    base = tikhd.SLUG_RE.sub("_", f"@{author}_{vid}")
    job = {
        "id": jid, "status": "queued", "got": 0, "total": 0, "speed": 0.0,
        "error": None, "probe": None, "size": 0, "note": None,
        "http": rec["http"], "item": rec["item"], "errors": [],
        "url": rec.get("url"), "remux": bool(body.get("remux")),
        "fallback": bool(body.get("fallback")), "kind": rec["kind"],
    }

    if rec["kind"] == "slideshow":
        job["label"] = base
        job["filename"] = base + ".zip"
        job["path"] = os.path.join(store.outdir, jid + ".zip")
    else:
        if not rec["variants"]:
            raise ValueError("нет доступных рендишенов")
        idx = max(0, min(idx, len(rec["variants"]) - 1))
        v = rec["variants"][idx]
        short = min(v.width, v.height) if v.width and v.height else 0
        job["label"] = f"{base}_{short}p" if short else base
        job["filename"] = tikhd.SLUG_RE.sub("_", job["label"]) + ".mp4"
        job["variant"] = v
        job["path"] = os.path.join(store.outdir, jid + ".mp4")

    store.add_job(job)
    threading.Thread(target=run_job, args=(store, job), daemon=True).start()
    return job_json(job)


# --------------------------------------------------------------------------- #
# ui
# --------------------------------------------------------------------------- #

HTML = r"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>tikhd — локальный загрузчик</title>
<style>
  :root{
    --bg:#0c0d11; --card:#15171d; --card2:#1b1e26; --line:#262a34;
    --tx:#e9ecf2; --dim:#8b93a5; --acc:#25f4ee; --acc2:#fe2c55;
    --ok:#3ddc84; --bad:#ff5d6c;
  }
  *{box-sizing:border-box}
  html,body{margin:0;background:var(--bg);color:var(--tx);
    font:15px/1.45 ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif}
  .wrap{max-width:920px;margin:0 auto;padding:34px 18px 80px}
  header{display:flex;align-items:baseline;gap:12px;margin-bottom:22px;flex-wrap:wrap}
  .logo{font-size:26px;font-weight:700;letter-spacing:-.5px}
  .logo span{color:var(--acc2)}
  .sub{color:var(--dim);font-size:13px}
  .card{background:var(--card);border:1px solid var(--line);border-radius:16px;
    padding:16px;margin-bottom:16px}
  .row{display:flex;gap:10px}
  input,select,button{font:inherit;color:var(--tx);background:var(--card2);
    border:1px solid var(--line);border-radius:10px;padding:11px 13px;outline:none}
  input{flex:1;min-width:0}
  input:focus,select:focus{border-color:#3a4152}
  button{cursor:pointer;font-weight:600;transition:.15s}
  button:hover{border-color:#3a4152}
  button.primary{background:linear-gradient(100deg,var(--acc),#39d0ff);
    color:#041014;border:0}
  button.primary:hover{filter:brightness(1.08)}
  button.ghost{background:transparent}
  button:disabled{opacity:.45;cursor:default;filter:none}
  details{margin-top:12px}
  summary{cursor:pointer;color:var(--dim);font-size:13px;user-select:none}
  .grid{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:12px}
  .grid label{display:flex;flex-direction:column;gap:6px;font-size:12px;color:var(--dim)}
  .grid label.wide{grid-column:1/-1}
  .hint{color:var(--dim);font-size:12px;margin:10px 0 0}
  .err{color:var(--bad);font-size:13px;margin-top:10px;white-space:pre-wrap}
  .hidden{display:none!important}
  .meta{display:flex;gap:14px;align-items:flex-start;margin-bottom:14px}
  .meta img{width:86px;height:114px;object-fit:cover;border-radius:10px;
    background:var(--card2);flex:none}
  .author{font-weight:700}
  .desc{color:var(--dim);font-size:13px;margin-top:4px;max-height:62px;overflow:hidden}
  .stats{color:var(--dim);font-size:12px;margin-top:6px}
  .list{display:flex;flex-direction:column;gap:6px;margin:14px 0}
  .opt{display:flex;align-items:center;gap:12px;padding:10px 12px;border:1px solid var(--line);
    border-radius:10px;cursor:pointer;background:var(--card2)}
  .opt:hover{border-color:#3a4152}
  .opt.sel{border-color:var(--acc);box-shadow:0 0 0 1px var(--acc) inset}
  .opt input{flex:none;width:16px;height:16px;accent-color:var(--acc)}
  .res{font-weight:700;min-width:92px}
  .tag{font-size:11px;color:#041014;background:var(--dim);border-radius:5px;padding:1px 6px;
    font-weight:700;text-transform:uppercase}
  .tag.h264{background:#7ee787}.tag.h265{background:#b9a4ff}
  .opt .sp{flex:1}
  .opt .num{color:var(--dim);font-size:12px;font-variant-numeric:tabular-nums;
    text-align:right;min-width:92px}
  .actions{display:flex;align-items:center;gap:14px;flex-wrap:wrap}
  .chk{display:flex;align-items:center;gap:8px;color:var(--dim);font-size:13px}
  .chk input{width:16px;height:16px;accent-color:var(--acc);flex:none}
  video{width:100%;max-height:520px;margin-top:14px;border-radius:12px;background:#000}
  h2{font-size:13px;text-transform:uppercase;letter-spacing:.09em;color:var(--dim);
    margin:0 0 12px}
  .job{border:1px solid var(--line);border-radius:12px;padding:12px;margin-bottom:10px;
    background:var(--card2)}
  .job .top{display:flex;gap:10px;align-items:center}
  .job .name{flex:1;font-weight:600;font-size:13px;overflow:hidden;text-overflow:ellipsis;
    white-space:nowrap}
  .job .st{font-size:12px;color:var(--dim);font-variant-numeric:tabular-nums}
  .bar{height:6px;background:#0a0b0f;border-radius:99px;overflow:hidden;margin-top:10px}
  .bar i{display:block;height:100%;width:0;background:linear-gradient(90deg,var(--acc),#39d0ff);
    transition:width .3s}
  .job.done .bar i{background:var(--ok)}
  .job.err .bar i{background:var(--bad)}
  .job a{color:var(--acc);text-decoration:none;font-weight:600;font-size:13px}
  .job .why{color:var(--bad);font-size:12px;margin-top:8px;word-break:break-word}
  .job .fine{color:var(--dim);font-size:12px;margin-top:6px}
  .x{background:transparent;border:0;color:var(--dim);padding:4px 6px;font-size:16px}
  .x:hover{color:var(--bad)}
  footer{color:#5b6272;font-size:12px;text-align:center;margin-top:26px}
  @media(max-width:620px){.grid{grid-template-columns:1fr}.row{flex-direction:column}
    .res{min-width:auto}}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="logo">tikhd<span>.</span></div>
    <div class="sub">лучший рендишен без вотермарки · локально; сторонние сервисы только по явному выбору</div>
  </header>

  <section class="card">
    <div class="row">
      <input id="url" autofocus spellcheck="false"
             placeholder="https://www.tiktok.com/@user/video/7... или vm.tiktok.com/...">
      <button class="primary" id="go">Разобрать</button>
    </div>
    <details>
      <summary>настройки</summary>
      <div class="grid">
        <label>бэкенд
          <select id="backend">
            <option value="direct">direct — обычный запрос (по умолчанию)</option>
            <option value="auto">auto — direct, потом curl_cffi (если стоит)</option>
            <option value="curl">curl — TLS как у Chrome</option>
            <option value="reader">reader — через r.jina.ai (сторонний сервис)</option>
            <option value="mobile">mobile — app API</option>
          </select>
        </label>
        <label>приоритет
          <select id="sort">
            <option value="resolution">сначала разрешение</option>
            <option value="bitrate">сначала битрейт</option>
          </select>
        </label>
        <label class="wide">cookie (если страница не отдаётся)
          <input id="cookie" spellcheck="false" placeholder="tt_webid_v2=...; ttwid=...">
        </label>
      </div>
      <p class="hint">direct и auto не обращаются к сторонним сервисам. reader отправляет ссылку на r.jina.ai — выбирай его явно. cookie хранится только в этом браузере.</p>
    </details>
    <div class="err hidden" id="err"></div>
  </section>

  <section class="card hidden" id="result">
    <div class="meta">
      <img id="cover" alt="">
      <div style="min-width:0">
        <div class="author" id="author"></div>
        <div class="desc" id="desc"></div>
        <div class="stats" id="stats"></div>
      </div>
    </div>
    <div class="list" id="list"></div>
    <div class="actions">
      <button class="primary" id="dl">Скачать</button>
      <label class="chk"><input type="checkbox" id="remux"> перепаковать в чистый mp4</label>
      <label class="chk" title="При 403 от CDN ссылка на пост уйдёт на tikwm.com"><input type="checkbox" id="fallback"> при 403 — через tikwm.com (сторонний сервис)</label>
      <label class="chk"><input type="checkbox" id="autosave" checked> сразу в «Загрузки»</label>
      <span class="stats" id="via"></span>
    </div>
    <video id="player" class="hidden" controls playsinline></video>
  </section>

  <section class="card hidden" id="jobs">
    <h2>загрузки</h2>
    <div id="joblist"></div>
  </section>

  <footer>файлы в ~/.tikhd · поток с CDN идёт напрямую в этот процесс; r.jina.ai и tikwm.com — только по явному выбору</footer>
</div>

<script>
const $ = (id) => document.getElementById(id);
let current = null;
let selected = 0;
const autoPending = new Set();

const S = {
  backend: localStorage.getItem('tikhd.backend') || 'direct',
  sort: localStorage.getItem('tikhd.sort') || 'resolution',
  cookie: localStorage.getItem('tikhd.cookie') || '',
};

function save() {
  localStorage.setItem('tikhd.backend', $('backend').value);
  localStorage.setItem('tikhd.sort', $('sort').value);
  localStorage.setItem('tikhd.cookie', $('cookie').value);
}

function human(n) {
  if (!n) return '?';
  const u = ['B','KiB','MiB','GiB'];
  let i = 0, x = n;
  while (x >= 1024 && i < u.length - 1) { x /= 1024; i++; }
  return (i ? x.toFixed(1) : x) + ' ' + u[i];
}
const mbps = (b) => b ? (b/1e6).toFixed(2) + ' Мбит/с' : '?';

async function api(path, body) {
  const r = await fetch(path, body ? {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
  } : {});
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
  return j;
}

function showErr(msg) {
  const e = $('err');
  e.textContent = msg;
  e.classList.toggle('hidden', !msg);
}

function codecTag(c) {
  const l = (c || '').toLowerCase();
  const kind = l.includes('h265') || l.includes('hvc') || l.includes('hevc') ? 'h265'
             : l.includes('h264') || l.includes('avc') ? 'h264' : '';
  return '<span class="tag ' + kind + '">' + (kind || '?') + '</span>';
}

function render(d) {
  current = d;
  selected = d.best || 0;
  $('result').classList.remove('hidden');
  $('jobs').classList.remove('hidden');
  $('cover').src = d.cover || '';
  $('author').textContent = d.author ? '@' + d.author : 'пост';
  $('desc').textContent = d.desc || '';
  const dur = d.duration ? Math.round(d.duration) + ' сек · ' : '';
  $('stats').textContent = dur + d.renditions.length + ' рендишен(ов)';
  $('via').textContent = d.backend ? 'метаданные: ' + d.backend : '';

  $('list').innerHTML = d.renditions.map((r, idx) => `
    <label class="opt ${idx === selected ? 'sel' : ''}" data-i="${idx}">
      <input type="radio" name="r" ${idx === selected ? 'checked' : ''}>
      <span class="res">${r.res}</span>
      ${codecTag(r.codec)}
      <span class="sp"></span>
      <span class="num">${mbps(r.bitrate)}</span>
      <span class="num">${r.size ? human(r.size) : ''}</span>
      ${r.url ? '<span class="num" data-preview="' + idx + '" style="color:var(--acc);cursor:pointer">превью</span>' : ''}
    </label>`).join('');

  $('list').querySelectorAll('.opt').forEach(el => {
    el.addEventListener('click', (ev) => {
      if (ev.target.dataset.preview !== undefined) { preview(+ev.target.dataset.preview); return; }
      selected = +el.dataset.i;
      $('list').querySelectorAll('.opt').forEach(o => o.classList.toggle('sel', o === el));
    });
  });
  $('dl').disabled = false;
  $('dl').textContent = d.kind === 'slideshow' ? 'Скачать картинки' : 'Скачать';
}

function preview(i) {
  const r = current.renditions[i];
  const p = $('player');
  p.src = r.url;
  p.classList.remove('hidden');
  p.play().catch(() => {});
}

async function resolve() {
  const url = $('url').value.trim();
  if (!url) return;
  save();
  showErr('');
  $('go').disabled = true;
  $('go').textContent = 'Разбираю…';
  $('result').classList.add('hidden');
  try {
    const d = await api('/api/resolve', {
      url, backend: $('backend').value, sort: $('sort').value, cookie: $('cookie').value
    });
    render(d);
    $('player').classList.add('hidden');
    $('player').removeAttribute('src');
  } catch (e) {
    showErr(e.message);
  } finally {
    $('go').disabled = false;
    $('go').textContent = 'Разобрать';
  }
}

async function download() {
  if (!current) return;
  $('dl').disabled = true;
  try {
    const j = await api('/api/jobs', {
      key: current.key, index: selected, remux: $('remux').checked,
      fallback: $('fallback').checked
    });
    if ($('autosave').checked) autoPending.add(j.id);
    $('jobs').classList.remove('hidden');
    poll();
  } catch (e) {
    showErr(e.message);
  } finally {
    $('dl').disabled = false;
  }
}

function triggerSave(j) {
  const a = document.createElement('a');
  a.href = '/api/jobs/' + j.id + '/file';
  a.download = j.filename || 'video.mp4';
  document.body.appendChild(a);
  a.click();
  a.remove();
}

function jobHtml(j) {
  const pct = j.total ? Math.min(100, 100 * j.got / j.total) : (j.status === 'done' ? 100 : 4);
  const cls = j.status === 'done' ? 'done' : j.status === 'error' ? 'err' : '';
  let status = '';
  if (j.status === 'running' || j.status === 'queued')
    status = (j.total ? human(j.got) + ' / ' + human(j.total) : human(j.got)) +
             (j.speed ? ' · ' + human(j.speed) + '/с' : '');
  else if (j.status === 'done')
    status = human(j.size) + (j.note ? ' · ' + j.note : '');
  else status = 'ошибка';

  let fine = '';
  if (j.probe && j.probe.width) {
    fine = j.probe.width + '×' + j.probe.height + ' · ' + (j.probe.fps || '?') + ' fps · ' +
           (j.probe.codec || '?') + ' · ' + mbps(j.probe.bitrate);
  }
  const link = j.status === 'done'
    ? '<a href="/api/jobs/' + j.id + '/file">сохранить файл</a>' : '';
  return `<div class="job ${cls}">
    <div class="top">
      <span class="name">${j.filename || j.label || j.id}</span>
      <span class="st">${status}</span>
      ${link}
      <button class="x" data-drop="${j.id}" title="удалить">✕</button>
    </div>
    <div class="bar"><i style="width:${pct}%"></i></div>
    ${j.error ? '<div class="why">' + j.error + '</div>' : ''}
    ${fine ? '<div class="fine">' + fine + '</div>' : ''}
  </div>`;
}

async function poll() {
  try {
    const {jobs} = await api('/api/jobs');
    $('joblist').innerHTML = jobs.length ? jobs.map(jobHtml).join('') : '';
    $('joblist').querySelectorAll('[data-drop]').forEach(b => {
      b.onclick = async () => { await fetch('/api/jobs/' + b.dataset.drop, {method: 'DELETE'}); poll(); };
    });
    jobs.forEach(j => {
      if (j.status === 'error') autoPending.delete(j.id);
      if (j.status === 'done' && autoPending.has(j.id)) {
        autoPending.delete(j.id);
        triggerSave(j);
      }
    });
  } catch (e) {}
}

$('go').onclick = resolve;
$('url').addEventListener('keydown', e => { if (e.key === 'Enter') resolve(); });
$('dl').onclick = download;
['backend', 'sort', 'cookie'].forEach(id => {
  $(id).value = S[id];
  $(id).addEventListener('change', save);
});

setInterval(poll, 900);
poll();
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #


def main(argv=None) -> int:
    import argparse

    global QUIET
    ap = argparse.ArgumentParser(prog="tikhd serve", description="local web UI for tikhd")
    ap.add_argument("-H", "--host", default="127.0.0.1", help="bind address (default 127.0.0.1)")
    ap.add_argument("-p", "--port", type=int, default=8787, help="port (default 8787)")
    ap.add_argument("-o", "--out", default=os.path.expanduser("~/.tikhd"),
                    help="download directory (default ~/.tikhd)")
    ap.add_argument("--open", dest="open_browser", action="store_true", default=None,
                    help="open the browser (default: yes when run in a terminal)")
    ap.add_argument("--no-open", dest="open_browser", action="store_false",
                    help="never open the browser")
    ap.add_argument("-q", "--quiet", action="store_true", help="no request log")
    args = ap.parse_args(argv)

    QUIET = args.quiet
    store = Store(args.out)
    Handler.store = store

    try:
        srv = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as e:
        tikhd.die(f"не могу занять {args.host}:{args.port} — {e}. Возьми другой порт: --port 8788")

    url = f"http://{args.host}:{args.port}/"
    print(f"tikhd-web  {url}")
    print(f"файлы      {args.out}")
    print("ctrl-c чтобы остановить")
    want_open = args.open_browser
    if want_open is None:
        want_open = sys.stdout.isatty()
    if want_open:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nпока")
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
