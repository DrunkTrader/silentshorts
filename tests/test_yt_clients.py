"""YouTube client selection shared by the download and the duration probe.

Measured 6-sep-2026 in the prod container, same static proxy, same video:
cookies + yt-dlp's authed defaults -> "Video unavailable" (no formats);
cookies + mweb with a PO token, or no cookies at all -> 1080p. The explicit
`default,mweb` list is what keeps those videos off the per-GB proxy.
"""
import pytest

yt_clients = pytest.importorskip("silentshorts.pipeline.yt_clients")


def test_hd_needs_a_pot_provider():
    assert yt_clients.hd_extractor_args("", "") is None


def test_hd_lists_default_and_mweb_with_the_provider():
    got = yt_clients.hd_extractor_args("", "/opt/gen.js")
    assert got["youtube"]["player_client"] == ["default", "mweb"]
    assert got["youtubepot-bgutilscript"] == {"script_path": ["/opt/gen.js"]}
    http = yt_clients.hd_extractor_args("http://pot:4416", "/opt/gen.js")
    assert http["youtubepot-bgutilhttp"] == {"base_url": ["http://pot:4416"]}
    assert "youtubepot-bgutilscript" not in http


def test_fallback_never_skips_the_webpage():
    # player_skip=webpage drops the account's Data Sync ID and mweb then
    # cannot get its PO token: only the 360p progressive format survives.
    for args in (yt_clients.fallback_extractor_args("", ""),
                 yt_clients.fallback_extractor_args("", "/opt/gen.js")):
        assert "player_skip" not in args["youtube"]
        assert "mweb" in args["youtube"]["player_client"]
        for dead in ("tv_embed", "android"):
            assert dead not in args["youtube"]["player_client"]


def test_fallback_keeps_the_provider_when_configured():
    assert "youtubepot-bgutilscript" in yt_clients.fallback_extractor_args("", "/x.js")
    assert "youtubepot-bgutilscript" not in yt_clients.fallback_extractor_args("", "")


def test_lists_are_copies():
    a = yt_clients.hd_extractor_args("", "/x.js")["youtube"]["player_client"]
    a.append("web_safari")
    assert yt_clients.hd_extractor_args("", "/x.js")["youtube"]["player_client"] == ["default", "mweb"]


def test_js_runtime_skips_a_broken_binary_on_path(monkeypatch, tmp_path):
    stub = tmp_path / "deno"
    stub.write_text("#!/bin/sh\nexit 1\n")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    yt_clients.js_runtimes.cache_clear()
    try:
        assert yt_clients.js_runtimes() == {}
    finally:
        yt_clients.js_runtimes.cache_clear()


# --- which failures of a free route justify the per-GB proxy ---------------

class TestStaticFailureWarrantsPaid:
    def test_ip_specific_failures_do(self):
        for err in ("ERROR: Sign in to confirm you're not a bot",
                    # fake on Decodo IPs: 5 videos "unavailable" on all three
                    # statics downloaded fine through the paid proxy (1-sep)
                    "ERROR: [youtube] BJW5gAgk4bg: Video unavailable",
                    "HTTP Error 403: Forbidden", "HTTP Error 429: Too Many Requests",
                    "ProxyError: Tunnel connection failed: 407",
                    "Unable to download webpage: The read operation timed out"):
            assert yt_clients.static_failure_warrants_paid(err), err

    def test_content_failures_do_not(self):
        for err in ("ERROR: Private video. Sign in if you've been granted access",
                    "This video has been removed by the uploader",
                    "Join this channel to get access to members-only content",
                    "no duration in metadata", "Premieres in 3 hours",
                    "Unsupported URL: https://shopee.vn/product", "Sign in to confirm your age",
                    # the paid pool exits from the same blocked countries: 5 of 6
                    # paid probes 3-5 sep 2026 failed with the identical error
                    "The uploader has not made this video available in your country"):
            assert not yt_clients.static_failure_warrants_paid(err), err

    def test_unknown_errors_stay_free(self):
        assert not yt_clients.static_failure_warrants_paid("something odd happened")
        assert not yt_clients.static_failure_warrants_paid("")
