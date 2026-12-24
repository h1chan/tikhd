# tikhd

Local TikTok downloader that grabs the best rendition TikTok actually serves —
highest available resolution and bitrate, no watermark, no fake fps.

Everything is pure Python standard library. `ffmpeg` / `ffprobe` and
`curl_cffi` are optional.

## Three ways to use it

| Mode | What it is | How files are saved |
|---|---|---|
| `tikhd <url>` | CLI, no browser | straight to the output path |
| `tikhd serve` | Local web UI on `http://127.0.0.1:8787` | button click, optional auto-save to browser Downloads |
| `tikhd.html` | Single file, open by double-click, no server | right-click → “Save video as…”, or copy the CDN link |

All three use the same selection rules.

## Files

- `tikhd` — launcher (`serve`, `page`, `--version`, otherwise CLI)
- `tikhd.py` — engine and CLI
- `tikhd_web.py` — local web server and UI
- `tikhd.html` — standalone browser version
- `LICENSE` — MIT

## Quick start

```bash
git clone https://github.com/h1chan/tikhd.git
cd tikhd
chmod +x tikhd

./tikhd 'https://www.tiktok.com/@user/video/7300000000000000000'
```

Optional: put `tikhd` on your `PATH`:

```bash
ln -s "$PWD/tikhd" ~/.local/bin/tikhd
```

Requires Python 3.9+.

## CLI examples

```bash
tikhd 'https://www.tiktok.com/@user/video/730...'   # download the best rendition
tikhd 'https://vm.tiktok.com/ZMxxx/' -o clip.mp4    # short links work too
tikhd <url> --list                                  # list renditions: res, bitrate, codec, size
tikhd <url> --sort bitrate                          # bitrate first, resolution breaks ties
tikhd <url> --codec h264                            # prefer H.264 if available
tikhd <url> --codec hevc                            # prefer HEVC/H.265 if available
tikhd <url> --print-url                             # print the chosen CDN URL only
tikhd <url> --remux                                 # remux to clean MP4 (no re-encode, needs ffmpeg)
tikhd <url> --interpolate-60                        # synthetic 60 fps (needs ffmpeg, slow)
tikhd <url> --no-resume                             # ignore existing .part files
tikhd <url> --no-probe                              # skip ffprobe report
tikhd <url> -q                                      # quiet
```

### Page backends

TikTok puts the post JSON inside the page HTML. From some IPs (datacenter/VPS,
or after rate limiting) TikTok serves an anti-bot page instead.

- `direct` — plain HTTP request with a browser User-Agent, plus optional
  `--cookie` / `--proxy`. **Default.** No third parties.
- `auto` — tries `direct`, then `curl_cffi` if it is installed. Still local-only.
- `curl` — `curl_cffi` with a Chrome TLS fingerprint. Install with
  `pip install curl_cffi`.
- `mobile` — app endpoint; usually requires request signing and rarely works
  unsigned.
- `reader` — renders the page through `r.jina.ai`. **Opt-in third party:** the
  post URL is sent to `r.jina.ai`.

Useful flags for blocked IPs:

```bash
tikhd <url> --cookie 'tt_webid_v2=...; ttwid=...'
tikhd <url> --proxy http://127.0.0.1:8080
tikhd <url> --backend reader
```

### 403 from the CDN

CDN links in the page are signed and can be tied to the requesting IP/region.
If every mirror returns 403, you can opt in to retrying through `tikwm.com`:

```bash
tikhd <url> --fallback auto     # 3rd party: post URL is sent to tikwm.com
tikhd <url> --fallback off      # default
```

In the web UI this is an unchecked checkbox; in `tikhd.html` there is no
tikwm integration.

## How quality is selected

`--list` shows every rendition TikTok exposes for the post. By default `tikhd`
picks:

1. largest frame (width × height),
2. highest bitrate,
3. largest file size.

`--sort bitrate` puts bitrate first. `--codec h264|hevc` filters the pool when
matching feeds exist, otherwise falls back to the full pool.

TikTok re-encodes uploads, so there is no hidden “original file” beyond the
renditions it serves. If a post only has one 540p rendition, that is the
maximum available. Frame rate is reported as-is and never faked; interpolation
only happens with `--interpolate-60`.

## Web UI

```bash
tikhd serve
tikhd serve -p 9000 -H 0.0.0.0 -o ~/Videos/tiktok --no-open
```

`serve` starts a local server. Paste a link, inspect renditions, choose one and
download. Downloads run in background threads; progress is polled by the
browser. Files land in `~/.tikhd` by default and are served with HTTP Range
support and `Content-Disposition` so the browser can save them.

The interface defaults to `direct`. `reader` (r.jina.ai) and the `tikwm.com`
403 fallback require an explicit choice and are labeled as third-party services
in the UI.

## Standalone HTML

Open `tikhd.html` directly, or run `tikhd page ['<url>']`.

Because the page is loaded from `file://`, the browser normally blocks direct
cross-origin requests to TikTok (CORS). Two ways to get the post data:

- enable the `r.jina.ai` checkbox in settings (opt-in third party — the post URL
  is sent to `r.jina.ai`), or
- open the post, press Ctrl+U, copy the HTML and paste it into the “paste page
  HTML manually” box (or drop a saved `.html` file). This always works and
  contacts nobody.

Preview plays through `<video>` with mirror fallback. Automatic file saving is
blocked by TikTok CDN CORS (`Access-Control-Allow-Origin: https://www.tiktok.com`
only), so saving is manual: right-click → Save video as…, or copy the CDN link
and fetch it with `curl -O`, `wget`, aria2 or similar.

## Limitations

- Only public renditions that TikTok sends to the page are available.
- CDN links expire; download soon after resolving.
- Metadata parsing can break if TikTok changes its page structure.
- Watermarked `downloadAddr` is never selected; only clean feeds are used.
- Slideshow posts are downloaded as a folder (CLI) or ZIP (web UI).
- `--interpolate-60` invents intermediate frames (`minterpolate`): slow, larger
  files, and visible artifacts on fast motion.

## Disclaimer

For personal use with content you are allowed to download. Respect TikTok’s
terms of service and copyright law. This project is not affiliated with TikTok,
`r.jina.ai` or `tikwm.com`; those third-party services are contacted only when
you explicitly enable them.

## License

MIT — see [LICENSE](LICENSE).
