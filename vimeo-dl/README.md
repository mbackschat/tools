# vimeo-dl

A single-file command-line downloader for Vimeo lecture videos. It downloads a player URL to a playable `.mp4` with subtitles and chapters embedded, working around Vimeo's TLS-fingerprint (JA3) blocking.

```
vimeo-dl 'https://player.vimeo.com/video/1234567890?h=abcdef1234'
```

## How it works

Vimeo drops requests whose TLS handshake doesn't look like a real browser (a JA3 fingerprint check), so a plain HTTP client never gets in — spoofing `User-Agent`/`Referer` doesn't help because that happens above TLS. vimeo-dl gets past this with [`curl_cffi`](https://github.com/lexiforest/curl_cffi) browser impersonation, then:

1. **Loads the player page** (`player.vimeo.com/video/<id>?h=<hash>`) and reads the inline `window.playerConfig`.
2. **Downloads the media** — the HLS master handed to `ffmpeg`, or, if only DASH is available, reconstructed segment-by-segment from `playlist.json`.
3. **Muxes** video + audio with embedded subtitles (`mov_text`) and chapters via `ffmpeg`.

The signed CDN URLs in the config authenticate on their token, not the fingerprint, so the media download itself needs no impersonation.

### The `?h=` hash is required for unlisted videos

Unlisted / embed-restricted videos return `403 PrivacyError` from Vimeo's `/config` endpoint — but the player **page** serves the same config inline once you include the unlisted **hash**. So you must pass the player URL *with* its `?h=<hash>`:

```
vimeo-dl 'https://player.vimeo.com/video/1234567890?h=abcdef1234'
```

Without the hash the tool prints a hint telling you to add it.

#### Getting the player URL (with hash) from the browser

The lecture is usually embedded in an e-learning page (an `<iframe>` pointing at Vimeo), so you won't see the player URL in the address bar — you extract it from the page. In **Safari** (enable the Develop menu via Settings → Advanced → *Show features for web developers* if needed), or **Chrome/Edge** (right-click → *Inspect*):

1. Open the page that contains the video and open **Web Inspector / DevTools**.
2. In the **Elements/DOM** tab, press `Cmd-F` and search for `player.vimeo.com`.
3. You'll find an iframe like `<iframe src="https://player.vimeo.com/video/1234567890?h=abcdef1234&app_id=…">`. Copy that `src`.
4. You only need up to and including `?h=<hash>` — the trailing `&…` parameters are optional. Pass it (quoted, because of the `?` and `&`) to vimeo-dl.

Alternative (**Network** tab): filter for `player.vimeo.com`, reload the page, click the `document`/HTML request to `/video/<id>`, and copy its URL. Either way the `?h=` value is the part that matters.

### Fallback: `--manifest-url`

If the player page can't be loaded at all, bypass it with a signed manifest URL copied from the browser (DevTools → Network → the `playlist.json` or `.m3u8` request to `*.vimeocdn.com`):

```
vimeo-dl --manifest-url '<playlist.json or .m3u8 URL>' -o '/path/out.mp4'
```

This downloads and muxes directly. Subtitles and chapters are **not** available on this path — they live in the config, which this route skips. Grab the URL fresh; its signed token expires within minutes.

## Requirements

- **Python 3.9+**
- **`ffmpeg`** on `PATH` — `brew install ffmpeg`
- **`curl_cffi`** (`>=0.10,<0.14`) — installed automatically via the project dependencies. `uv run` handles this; otherwise `uv pip install 'curl_cffi>=0.10,<0.14'`.

> Note: `curl_cffi` 0.14.0 ships a libcurl with broken DNS on some macOS setups — hence the `<0.14` pin.

## Run

```
uv run python vimeo_dl.py '<URL>'
# or, since it has a shebang:
./vimeo_dl.py '<URL>'
```

## Usage

```
vimeo-dl [OPTIONS] URL

  URL                    Vimeo player URL including its ?h=<hash>
                         (omit when using --manifest-url)

  --manifest-url URL     Signed CDN manifest (playlist.json/.m3u8) from the
                         browser; downloads directly, bypassing the page
  --referer URL          Default: https://elearning.mgm-tp.com
  --impersonate TARGET   curl_cffi target. Default: safari
  -o, --output TEMPLATE  Default: "%(title)s [%(id)s].%(ext)s"
  --sub-langs LANGS      Comma list or "all". Default: all
  --no-subs              Skip subtitles
  --no-chapters          Skip chapter embedding
  --quality {best,WxH}   Default: best
  --force                Overwrite an existing output file
  -v, --verbose          Verbose logging
```

Subtitles are both embedded into the mp4 and written as a sidecar `.vtt` next to it, named to match the video so media players auto-load it — a single track becomes `Movie.vtt`, multiple tracks `Movie.en.vtt`, `Movie.de.vtt`, etc.

### Common failures

- **`Could not load the player config`** — most often a missing `?h=` hash; add it (see above).
- **403 mid-download** — the signed CDN token expired (they last minutes); re-run.
- **`ffmpeg not found`** — `brew install ffmpeg`.

## Tests

```
uv run --with pytest pytest
```

Unit tests cover the pure logic (URL/config parsing, inline-config extraction, rendition selection, URL chaining, init-segment discrimination, ffmetadata, language normalization, manifest classification). The network + ffmpeg orchestration is exercised by running against a real video.
