#!/usr/bin/env python3
"""vimeo-dl — download a Vimeo lecture video to a playable .mp4.

Vimeo gates the player behind a TLS-fingerprint (JA3) check, so a plain
HTTP client is dropped before any headers are sent. vimeo-dl uses curl_cffi
browser impersonation to get past that gate: it loads the player page (with
the unlisted `?h=` hash), reads the inline `window.playerConfig`, then
downloads the media — HLS handed to ffmpeg, or DASH reconstructed
segment-by-segment — and muxes in subtitles and chapters.

For videos whose player page can't be loaded, `--manifest-url` takes a signed
CDN manifest URL copied from the browser and downloads it directly (no
subtitles/chapters on that path — they live in the config).
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse, parse_qs

PLAYER_BASE = "https://player.vimeo.com"
DEFAULT_REFERER = "https://elearning.mgm-tp.com"
CACHE_DIR = Path.home() / ".cache" / "vimeo-dl"


# ===========================================================================
# Pure logic (unit-tested)
# ===========================================================================

@dataclass
class Config:
    title: str
    duration: float
    chapters: list = field(default_factory=list)
    text_tracks: list = field(default_factory=list)
    hls_url: Optional[str] = None
    dash_url: Optional[str] = None


def parse_player_url(url: str) -> tuple[str, Optional[str]]:
    """Return (video_id, hash) from a Vimeo player URL.

    Accepts an optional ?h=<hash> for unlisted videos. Raises ValueError if
    the URL is not a recognizable Vimeo player/video URL.
    """
    m = re.search(r"vimeo\.com/(?:video/)?(\d+)", url)
    if not m:
        raise ValueError(f"Not a recognizable Vimeo player URL: {url!r}")
    video_id = m.group(1)
    h = None
    qs = parse_qs(urlparse(url).query)
    if "h" in qs and qs["h"]:
        h = qs["h"][0]
    return video_id, h


def sanitize_filename(title: str) -> str:
    """Make a title safe and readable as a filename component."""
    title = unicodedata.normalize("NFC", title)
    title = title.replace(":", " -")
    title = "".join(ch for ch in title if unicodedata.category(ch)[0] != "C")
    title = re.sub(r'[/\\<>:"|?*\x00]', "_", title)
    title = re.sub(r"\s+", " ", title).strip(" .")
    return title or "video"


def init_segment_is_url(s: str) -> bool:
    """An init_segment is a relative URL if it contains '.' or '?'.

    Otherwise it is inline base64.
    """
    return ("." in s) or ("?" in s)


def resolve_chain(master_url: str, *relatives: str) -> str:
    """Successively urljoin relative parts onto the master URL.

    The signed token lives in the master URL's path, so chaining relative
    base_urls preserves authentication.
    """
    url = master_url
    for rel in relatives:
        url = urljoin(url, rel or "")
    return url


def _video_quality_key(r: dict) -> float:
    w = r.get("width", 0) or 0
    h = r.get("height", 0) or 0
    rate = r.get("avg_bitrate") or r.get("bitrate") or 0
    return w * h * rate


def select_video_rendition(videos: list[dict]) -> dict:
    return max(videos, key=_video_quality_key)


def select_audio_rendition(audios: list[dict]) -> dict:
    return max(audios, key=lambda r: r.get("bitrate", 0) or 0)


def extract_inline_config(html: str) -> dict:
    """Extract the `window.playerConfig = {...}` JSON from a player page.

    Unlisted/restricted videos refuse the /config endpoint but serve the same
    config inline in the player page HTML (reachable with the ?h= hash). Uses
    string-aware brace matching so braces inside JSON strings don't end the
    object prematurely.
    """
    m = re.search(r"playerConfig\s*=\s*", html)
    if not m:
        raise ValueError("no window.playerConfig found in player page")
    start = html.index("{", m.end())
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(html)):
        c = html[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return json.loads(html[start:i + 1])
    raise ValueError("unbalanced playerConfig object in player page")


def parse_config(config: dict) -> Config:
    """Extract the bits we need from a Vimeo player config."""
    video = config.get("video", {}) or {}
    request = config.get("request", {}) or {}

    title = video.get("title", "video")
    duration = video.get("duration", 0)

    raw_chapters = video.get("chapters")
    if not raw_chapters:
        raw_chapters = (config.get("embed", {}) or {}).get("chapters")
    chapters = []
    for ch in raw_chapters or []:
        t = ch.get("time", ch.get("timecode"))
        if t is None:
            continue
        chapters.append({"title": ch.get("title", ""), "time": t})

    text_tracks = []
    for tt in request.get("text_tracks") or []:
        url = tt.get("url", "")
        text_tracks.append({
            "lang": tt.get("lang"),
            "kind": tt.get("kind"),
            "label": tt.get("label"),
            "url": urljoin(PLAYER_BASE, url) if url else url,
        })

    files = request.get("files", {}) or {}
    return Config(
        title=title,
        duration=duration,
        chapters=chapters,
        text_tracks=text_tracks,
        hls_url=_cdn_url(files.get("hls")),
        dash_url=_cdn_url(files.get("dash")),
    )


def _cdn_url(section: Optional[dict]) -> Optional[str]:
    if not section:
        return None
    cdns = section.get("cdns") or {}
    default = section.get("default_cdn")
    cdn = cdns.get(default) if default else None
    if cdn is None and cdns:
        cdn = next(iter(cdns.values()))
    if not cdn:
        return None
    return cdn.get("url") or cdn.get("avc_url")


def detect_manifest_kind(url: str) -> Optional[str]:
    """Classify a media manifest URL as 'hls', 'dash', or None."""
    path = urlparse(url).path.lower()
    if path.endswith(".m3u8"):
        return "hls"
    if path.endswith(".json") or path.endswith(".mpd"):
        return "dash"
    return None


def build_ffmetadata(chapters: list[dict], duration: float) -> str:
    """Build an ffmetadata file body for chapters. Empty if no chapters."""
    if not chapters:
        return ""
    lines = [";FFMETADATA1"]
    ordered = sorted(chapters, key=lambda c: c["time"])
    for i, ch in enumerate(ordered):
        start_ms = int(round(ch["time"] * 1000))
        if i + 1 < len(ordered):
            end_ms = int(round(ordered[i + 1]["time"] * 1000))
        else:
            end_ms = int(round(duration * 1000))
        lines += [
            "[CHAPTER]",
            "TIMEBASE=1/1000",
            f"START={start_ms}",
            f"END={end_ms}",
            f"title={ch['title']}",
        ]
    return "\n".join(lines) + "\n"


_LANG_3 = {"en": "eng", "de": "deu", "fr": "fra", "es": "spa", "it": "ita",
           "pt": "por", "nl": "nld", "ru": "rus", "ja": "jpn", "zh": "zho"}


def _iso3_lang(lang: str) -> str:
    """Map a (possibly tagged) lang like 'en-x-autogen' to an ISO-639-2 code."""
    base = (lang or "").split("-")[0].lower()
    return _LANG_3.get(base, base or "und")


def subtitle_sidecar_path(video_out: Path, lang: str, single: bool) -> Path:
    """Name a subtitle to match the video so media players auto-load it.

    A single track gets the video's exact stem (`Movie.vtt`); with multiple
    tracks each gets a clean 2-letter language infix (`Movie.en.vtt`).
    """
    if single:
        return video_out.with_suffix(".vtt")
    code = (lang or "und").split("-")[0].lower() or "und"
    stem = video_out.with_suffix("")
    return stem.with_name(f"{stem.name}.{code}.vtt")


# ===========================================================================
# Logging
# ===========================================================================

_VERBOSE = False


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def vlog(msg: str) -> None:
    if _VERBOSE:
        print(msg, file=sys.stderr)


def die(msg: str, code: int = 1) -> "None":
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


# ===========================================================================
# HTTP / environment
# ===========================================================================

class TokenExpired(Exception):
    pass


def require_ffmpeg() -> str:
    ff = shutil.which("ffmpeg")
    if not ff:
        die("ffmpeg not found on PATH. Install it with: brew install ffmpeg")
    return ff


def build_session(impersonate: str):
    """A curl_cffi session with browser impersonation (beats the JA3 gate).

    No cookies needed: the ?h= hash authorizes the player page on its own.
    """
    try:
        from curl_cffi import requests as creq  # type: ignore
    except ImportError:
        die("curl_cffi is required to get past Vimeo's TLS-fingerprint gate. "
            "Install it with: uv pip install 'curl_cffi>=0.10,<0.14'")
    return creq.Session(impersonate=impersonate)


def http_get_bytes(sess, url, headers=None):
    r = sess.get(url, headers=headers or {}, timeout=60)
    status = getattr(r, "status_code", 200)
    if status == 403:
        raise TokenExpired(url)
    if status != 200:
        raise RuntimeError(f"HTTP {status} for {url}")
    return r.content


# ===========================================================================
# Config fetch (player page -> inline playerConfig)
# ===========================================================================

def fetch_config(sess, args) -> Config:
    """Load the player page (with ?h= hash) and parse its inline config."""
    video_id, h = parse_player_url(args.url)
    page_url = f"{PLAYER_BASE}/video/{video_id}"
    if h:
        page_url += f"?h={h}"

    vlog(f"fetching player page: {page_url}")
    try:
        r = sess.get(page_url, headers={"Referer": args.referer}, timeout=30)
        status = getattr(r, "status_code", 200)
        if status != 200:
            raise RuntimeError(f"player page returned HTTP {status}")
        config = extract_inline_config(r.text)
    except Exception as e:  # noqa: BLE001
        hint = ""
        if not h:
            hint = (" The URL has no ?h=<hash> — unlisted videos need it; copy "
                    "the ?h= value from the player URL in your browser.")
        die(f"Could not load the player config: {e}.{hint}")
    return parse_config(config)


# ===========================================================================
# Media download
# ===========================================================================

def download_hls(master_url: str, ffmpeg: str, dest: Path) -> Path:
    """Hand the HLS master to ffmpeg (CDN, no impersonation needed)."""
    cmd = [ffmpeg, "-y", "-i", master_url, "-c", "copy",
           "-bsf:a", "aac_adtstoasc", str(dest)]
    vlog(" ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        if "403" in proc.stderr:
            die("HLS download got a 403 — the signed token likely expired. "
                "Re-run vimeo-dl.")
        die(f"ffmpeg failed to download HLS:\n{proc.stderr[-1500:]}")
    return dest


def download_dash(master_url: str, sess, tmpdir: Path, quality: str) -> tuple[Path, Optional[Path]]:
    """Reconstruct video+audio fragmented-MP4 from a DASH playlist.json."""
    top = json.loads(http_get_bytes(sess, master_url))
    top_base = top.get("base_url", "")

    videos = top.get("video", [])
    audios = top.get("audio", [])
    if not videos:
        raise RuntimeError("DASH playlist has no video renditions")

    if quality == "best" or "x" not in quality.lower():
        vrend = select_video_rendition(videos)
    else:
        vrend = _match_quality(videos, quality)
    arend = select_audio_rendition(audios) if audios else None

    vlog(f"video rendition {vrend.get('id')} "
         f"{vrend.get('width')}x{vrend.get('height')} "
         f"@ {vrend.get('avg_bitrate') or vrend.get('bitrate')}")

    video_path = _download_rendition(master_url, top_base, vrend, sess,
                                     tmpdir / "video.m4v", "video")
    audio_path = None
    if arend:
        audio_path = _download_rendition(master_url, top_base, arend, sess,
                                         tmpdir / "audio.m4a", "audio")
    return video_path, audio_path


def _match_quality(videos, quality):
    q = quality.lower()
    for v in videos:
        if f"{v.get('width')}x{v.get('height')}" == q:
            return v
    return select_video_rendition(videos)


def _download_rendition(master_url, top_base, rend, sess, dest: Path, label: str) -> Path:
    rend_base = rend.get("base_url", "")
    segments = rend.get("segments", [])
    init = rend.get("init_segment", "")

    init_bytes = b""
    if init:
        if init_segment_is_url(init):
            init_url = resolve_chain(master_url, top_base, rend_base, init)
            init_bytes = http_get_bytes(sess, init_url)
        else:
            init_bytes = base64.b64decode(init)

    total = len(segments)
    chunks: dict[int, bytes] = {}

    def fetch(idx_seg):
        idx, seg = idx_seg
        url = resolve_chain(master_url, top_base, rend_base, seg["url"])
        return idx, http_get_bytes(sess, url)

    with ThreadPoolExecutor(max_workers=8) as ex:
        done = 0
        for idx, data in ex.map(fetch, enumerate(segments)):
            chunks[idx] = data
            done += 1
            if done % 25 == 0 or done == total:
                log(f"  {label}: {done}/{total}")

    with open(dest, "wb") as f:
        f.write(init_bytes)
        for idx in range(total):
            f.write(chunks[idx])
    return dest


def download_subtitles(text_tracks, sess, video_out: Path, sub_langs: str) -> list[tuple[str, Path]]:
    """Download wanted text tracks as sidecars named to match the video.

    Sidecars sit next to the output video so players auto-load them; they are
    also embedded into the mp4 by the caller.
    """
    wanted = None if sub_langs == "all" else {s.strip() for s in sub_langs.split(",")}
    tracks = [tt for tt in text_tracks
              if tt.get("url") and (wanted is None or (tt.get("lang") or "und") in wanted)]
    single = len(tracks) == 1
    out = []
    for tt in tracks:
        lang = tt.get("lang") or "und"
        try:
            data = http_get_bytes(sess, tt["url"])
        except Exception as e:  # noqa: BLE001
            log(f"subtitle '{lang}' download failed: {e}")
            continue
        p = subtitle_sidecar_path(video_out, lang, single)
        p.write_bytes(data)
        out.append((lang, p))
        vlog(f"subtitle saved: {p.name}")
    return out


def mux_final(ffmpeg, av_path: Path, subs, chapters, duration, dest: Path, tmpdir: Path):
    """Mux video+audio with soft-subs (mov_text) and chapters via ffmpeg."""
    cmd = [ffmpeg, "-y", "-i", str(av_path)]
    for _lang, p in subs:
        cmd += ["-i", str(p)]

    ffmeta = build_ffmetadata(chapters, duration)
    meta_idx = None
    if ffmeta:
        meta_path = tmpdir / "ffmeta.txt"
        meta_path.write_text(ffmeta)
        meta_idx = 1 + len(subs)
        cmd += ["-i", str(meta_path)]

    cmd += ["-map", "0"]
    for i in range(len(subs)):
        cmd += ["-map", str(i + 1)]
    if meta_idx is not None:
        cmd += ["-map_metadata", str(meta_idx)]

    cmd += ["-c", "copy"]
    if subs:
        cmd += ["-c:s", "mov_text"]
        for i, (lang, _p) in enumerate(subs):
            cmd += [f"-metadata:s:s:{i}", f"language={_iso3_lang(lang)}"]
    cmd.append(str(dest))

    vlog(" ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        die(f"ffmpeg final mux failed:\n{proc.stderr[-1500:]}")


def _mux_av(ffmpeg, vpath: Path, apath: Optional[Path], av_path: Path) -> None:
    if apath is None:
        shutil.move(str(vpath), str(av_path))
        return
    proc = subprocess.run(
        [ffmpeg, "-y", "-i", str(vpath), "-i", str(apath), "-c", "copy", str(av_path)],
        capture_output=True, text=True)
    if proc.returncode != 0:
        die(f"ffmpeg mux of video+audio failed:\n{proc.stderr[-1500:]}")


# ===========================================================================
# Top-level flows
# ===========================================================================

def run_download(args, ffmpeg: str, video_id: str) -> bool:
    """Default flow: page + hash -> config -> media -> mux subs/chapters."""
    sess = build_session(args.impersonate)
    cfg = fetch_config(sess, args)
    out_path = render_output_path(args.output, video_id, cfg.title)

    if out_path.exists() and not args.force:
        log(f"output already exists: {out_path} (use --force to overwrite)")
        return True

    log(f"title: {cfg.title!r}  duration: {cfg.duration}s")
    vlog(f"manifest:{' HLS' if cfg.hls_url else ''}"
         f"{' DASH' if cfg.dash_url else ''}; "
         f"{len(cfg.text_tracks)} text tracks; {len(cfg.chapters)} chapters")

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=CACHE_DIR) as td:
        tmpdir = Path(td)
        av_path = tmpdir / "video_av.mp4"

        if cfg.hls_url:
            log("downloading via HLS")
            download_hls(cfg.hls_url, ffmpeg, av_path)
        elif cfg.dash_url:
            log("downloading via DASH reconstruction")
            try:
                vpath, apath = download_dash(cfg.dash_url, sess, tmpdir, args.quality)
            except TokenExpired:
                die("Signed token expired mid-download. Re-run vimeo-dl.")
            _mux_av(ffmpeg, vpath, apath, av_path)
        else:
            die("Config exposed neither an HLS nor a DASH manifest.")

        subs = []
        if not args.no_subs:
            subs = download_subtitles(cfg.text_tracks, sess, out_path, args.sub_langs)
        chapters = [] if args.no_chapters else cfg.chapters
        mux_final(ffmpeg, av_path, subs, chapters, cfg.duration, out_path, tmpdir)

    log(f"wrote {out_path}")
    for _lang, p in subs:
        log(f"wrote {p}")
    return True


def download_from_manifest(args, ffmpeg: str, manifest_url: str) -> bool:
    """Download directly from a signed CDN manifest URL copied from the browser.

    No subtitles/chapters on this path — they live in the config we never fetch.
    """
    kind = detect_manifest_kind(manifest_url)
    if kind is None:
        die("--manifest-url doesn't look like an HLS (.m3u8) or DASH "
            "(playlist.json/.mpd) manifest.")

    sess = build_session(args.impersonate)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=CACHE_DIR) as td:
        tmpdir = Path(td)
        av_path = tmpdir / "video_av.mp4"
        clip_id = "video"

        if kind == "hls":
            log("downloading via HLS manifest")
            download_hls(manifest_url, ffmpeg, av_path)
        else:
            log("downloading via DASH manifest reconstruction")
            try:
                top = json.loads(http_get_bytes(sess, manifest_url))
                clip_id = str(top.get("clip_id") or "video")
                vpath, apath = download_dash(manifest_url, sess, tmpdir, args.quality)
            except TokenExpired:
                die("Manifest URL returned 403 — the signed token expired. "
                    "Grab a fresh manifest URL from the browser and retry.")
            _mux_av(ffmpeg, vpath, apath, av_path)

        out_path = render_output_path(args.output, clip_id, title="video")
        if out_path.exists() and not args.force:
            log(f"output already exists: {out_path} (use --force to overwrite)")
            return True
        mux_final(ffmpeg, av_path, [], [], 0, out_path, tmpdir)
    log(f"wrote {out_path}")
    return True


# ===========================================================================
# CLI
# ===========================================================================

def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="vimeo-dl",
        description="Download a Vimeo player URL to an mp4 with embedded "
                    "subtitles and chapters, working around TLS-fingerprint "
                    "blocking.",
    )
    p.add_argument("url", nargs="?",
                   help="Vimeo player URL including its ?h=<hash> for unlisted "
                        "videos. Omit when using --manifest-url.")
    p.add_argument("--manifest-url",
                   help="Signed CDN manifest URL (playlist.json / .m3u8) copied "
                        "from the browser. Downloads directly (no subtitles/"
                        "chapters on this path).")
    p.add_argument("--referer", default=DEFAULT_REFERER)
    p.add_argument("--impersonate", default="safari",
                   help="curl_cffi impersonation target (e.g. safari, chrome)")
    p.add_argument("-o", "--output", default="%(title)s [%(id)s].%(ext)s",
                   help="Output path template")
    p.add_argument("--sub-langs", default="all", help='Comma list or "all"')
    p.add_argument("--no-subs", action="store_true")
    p.add_argument("--no-chapters", action="store_true")
    p.add_argument("--quality", default="best", help="best | WxH")
    p.add_argument("--force", action="store_true",
                   help="Overwrite output if it already exists")
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def render_output_path(template: str, video_id: str, title: str) -> Path:
    """Resolve yt-dlp-style %(title)s/%(id)s/%(ext)s placeholders."""
    name = (template
            .replace("%(title)s", sanitize_filename(title))
            .replace("%(id)s", video_id)
            .replace("%(ext)s", "mp4"))
    if not name.endswith(".mp4"):
        name += ".mp4"
    return Path(name).expanduser()


def main(argv=None) -> int:
    global _VERBOSE
    args = build_arg_parser().parse_args(argv)
    _VERBOSE = args.verbose

    ffmpeg = require_ffmpeg()

    if args.manifest_url:
        return 0 if download_from_manifest(args, ffmpeg, args.manifest_url) else 1

    if not args.url:
        die("Provide a Vimeo player URL (with its ?h= hash), or use "
            "--manifest-url <signed URL>.")
    video_id, _h = parse_player_url(args.url)
    return 0 if run_download(args, ffmpeg, video_id) else 1


if __name__ == "__main__":
    sys.exit(main())
