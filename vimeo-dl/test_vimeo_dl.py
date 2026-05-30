"""Unit tests for the pure-logic parts of vimeo_dl.

Network, subprocess (yt-dlp/ffmpeg) and filesystem orchestration are not
covered here — those are integration concerns. We test the functions that
turn Vimeo's real data shapes into decisions.
"""

import vimeo_dl as v


# --- URL parsing -----------------------------------------------------------

def test_parse_player_url_basic():
    vid, h = v.parse_player_url("https://player.vimeo.com/video/1234567890")
    assert vid == "1234567890"
    assert h is None


def test_parse_player_url_with_hash():
    vid, h = v.parse_player_url("https://player.vimeo.com/video/1234567890?h=deadbeef12")
    assert vid == "1234567890"
    assert h == "deadbeef12"


def test_parse_player_url_trailing_slash():
    vid, h = v.parse_player_url("https://player.vimeo.com/video/999/")
    assert vid == "999"


def test_parse_player_url_rejects_garbage():
    import pytest
    with pytest.raises(ValueError):
        v.parse_player_url("https://example.com/not-a-vimeo-url")


# --- filename sanitization -------------------------------------------------

def test_sanitize_filename_strips_slash_and_control():
    # slash -> underscore (readable); control chars are removed entirely
    assert v.sanitize_filename("a/b\x00c") == "a_bc"


def test_sanitize_filename_keeps_readable():
    assert v.sanitize_filename("Lecture 3: Intro (Part 1)") == "Lecture 3 - Intro (Part 1)"


def test_sanitize_filename_empty_falls_back():
    assert v.sanitize_filename("   ") == "video"


# --- init segment discrimination -------------------------------------------

def test_init_segment_is_url_when_dot_or_query():
    assert v.init_segment_is_url("avf/abc.mp4?pathsig=x") is True
    assert v.init_segment_is_url("seg/init.mp4") is True


def test_init_segment_is_base64_otherwise():
    assert v.init_segment_is_url("AAAAGGZ0eXBpc29t") is False


# --- url chaining ----------------------------------------------------------

def test_resolve_chain_relative_base_urls():
    master = "https://vod-adaptive.akamaized.net/exp=1/clip/sep/video/playlist.json?tok=1"
    # top base_url relative, rendition base_url empty, segment relative
    out = v.resolve_chain(master, "../", "", "avf/abc.mp4?pathsig=y")
    assert out == "https://vod-adaptive.akamaized.net/exp=1/clip/sep/avf/abc.mp4?pathsig=y"


def test_resolve_chain_empty_rendition_base_resolves_to_master_dir():
    master = "https://cdn.example/clip/playlist.json?tok=1"
    out = v.resolve_chain(master, "", "", "seg1.mp4")
    assert out == "https://cdn.example/clip/seg1.mp4"


# --- rendition selection ---------------------------------------------------

def test_select_video_rendition_highest_pixels_times_bitrate():
    videos = [
        {"id": "low", "width": 640, "height": 360, "bitrate": 800000},
        {"id": "high", "width": 1920, "height": 1080, "avg_bitrate": 4000000},
        {"id": "mid", "width": 1280, "height": 720, "bitrate": 2000000},
    ]
    assert v.select_video_rendition(videos)["id"] == "high"


def test_select_audio_rendition_highest_bitrate():
    audios = [
        {"id": "a1", "bitrate": 128000},
        {"id": "a2", "bitrate": 256000},
    ]
    assert v.select_audio_rendition(audios)["id"] == "a2"


# --- config parsing --------------------------------------------------------

SAMPLE_CONFIG = {
    "video": {
        "title": "Intro/Lecture",
        "duration": 95,
        "chapters": [
            {"title": "Start", "time": 0},
            {"title": "Middle", "timecode": 30},
        ],
    },
    "request": {
        "text_tracks": [
            {"lang": "en", "kind": "subtitles", "label": "English",
             "url": "/texttrack/1.vtt?token=x"},
        ],
        "files": {
            "hls": {
                "default_cdn": "akfire_interconnect_quic",
                "cdns": {
                    "akfire_interconnect_quic": {
                        "url": "https://cdn/master.m3u8?tok=1",
                        "avc_url": "https://cdn/master_avc.m3u8?tok=1",
                    }
                },
            },
            "dash": {
                "default_cdn": "akfire_interconnect_quic",
                "cdns": {
                    "akfire_interconnect_quic": {
                        "url": "https://cdn/playlist.json?tok=1",
                    }
                },
            },
        },
    },
}


def test_parse_config_title_and_duration():
    c = v.parse_config(SAMPLE_CONFIG)
    assert c.title == "Intro/Lecture"
    assert c.duration == 95


def test_parse_config_chapters_normalized():
    c = v.parse_config(SAMPLE_CONFIG)
    assert c.chapters == [
        {"title": "Start", "time": 0},
        {"title": "Middle", "time": 30},
    ]


def test_parse_config_text_tracks_absolute_url():
    c = v.parse_config(SAMPLE_CONFIG)
    assert c.text_tracks[0]["url"] == "https://player.vimeo.com/texttrack/1.vtt?token=x"
    assert c.text_tracks[0]["lang"] == "en"


def test_parse_config_hls_url_preferred():
    c = v.parse_config(SAMPLE_CONFIG)
    assert c.hls_url == "https://cdn/master.m3u8?tok=1"


def test_parse_config_dash_url():
    c = v.parse_config(SAMPLE_CONFIG)
    assert c.dash_url == "https://cdn/playlist.json?tok=1"


def test_parse_config_missing_media_is_none():
    c = v.parse_config({"video": {"title": "x", "duration": 1}, "request": {}})
    assert c.hls_url is None
    assert c.dash_url is None
    assert c.chapters == []
    assert c.text_tracks == []


# --- inline player config extraction (player-page HTML) --------------------

def test_extract_inline_config_basic():
    html = ('<html><script>window.playerConfig = '
            '{"video": {"title": "T"}, "request": {}};</script></html>')
    cfg = v.extract_inline_config(html)
    assert cfg["video"]["title"] == "T"


def test_extract_inline_config_handles_braces_in_strings():
    # a closing brace inside a JSON string must not end the object early
    html = 'x window.playerConfig = {"a": {"b": "}{"}, "c": 1};\nmore'
    cfg = v.extract_inline_config(html)
    assert cfg["a"]["b"] == "}{"
    assert cfg["c"] == 1


def test_extract_inline_config_missing_raises():
    import pytest
    with pytest.raises(ValueError):
        v.extract_inline_config("<html>no config here</html>")


# --- manifest URL classification ------------------------------------------

def test_detect_manifest_kind_dash_playlist_json():
    assert v.detect_manifest_kind(
        "https://vod-adaptive-ak.vimeocdn.com/exp=1/clip/playlist.json?pathsig=x"
    ) == "dash"


def test_detect_manifest_kind_dash_mpd():
    assert v.detect_manifest_kind("https://cdn/clip/master.mpd?tok=1") == "dash"


def test_detect_manifest_kind_hls():
    assert v.detect_manifest_kind("https://cdn/clip/master.m3u8?tok=1") == "hls"


def test_detect_manifest_kind_player_url_is_none():
    assert v.detect_manifest_kind("https://player.vimeo.com/video/123") is None


# --- ffmetadata chapter file ----------------------------------------------

def test_build_ffmetadata_chapters():
    chapters = [
        {"title": "Start", "time": 0},
        {"title": "Middle", "time": 30},
    ]
    out = v.build_ffmetadata(chapters, duration=95)
    assert out.startswith(";FFMETADATA1")
    assert "[CHAPTER]" in out
    assert "TIMEBASE=1/1000" in out
    assert "START=0" in out
    assert "END=30000" in out  # next chapter start
    assert "END=95000" in out  # last chapter ends at duration
    assert "title=Start" in out
    assert "title=Middle" in out


def test_build_ffmetadata_no_chapters_is_empty():
    assert v.build_ffmetadata([], duration=95) == ""


# --- subtitle sidecar naming (must match the video for auto-load) ----------

def test_subtitle_sidecar_single_matches_video_stem():
    from pathlib import Path
    p = v.subtitle_sidecar_path(Path("/x/Movie [1].mp4"), "en-x-autogen", single=True)
    assert p == Path("/x/Movie [1].vtt")


def test_subtitle_sidecar_multi_uses_clean_lang():
    from pathlib import Path
    p = v.subtitle_sidecar_path(Path("/x/Movie [1].mp4"), "en-x-autogen", single=False)
    assert p == Path("/x/Movie [1].en.vtt")
    p2 = v.subtitle_sidecar_path(Path("/x/Movie [1].mp4"), "de", single=False)
    assert p2 == Path("/x/Movie [1].de.vtt")


# --- language code normalization ------------------------------------------

def test_iso3_lang_plain_and_tagged():
    assert v._iso3_lang("en") == "eng"
    assert v._iso3_lang("en-x-autogen") == "eng"
    assert v._iso3_lang("de") == "deu"


def test_iso3_lang_unknown_passthrough():
    assert v._iso3_lang("xx") == "xx"
    assert v._iso3_lang("") == "und"
