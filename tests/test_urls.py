"""URL parsing, normalisation and short-link resolution."""

from __future__ import annotations

import httpx
import pytest

from app.urls import (
    ParsedTikTokURL,
    TikTokURLError,
    build_canonical_url,
    is_short_link,
    parse_tiktok_url,
    parse_username,
    resolve_short_link,
)

VIDEO_ID = "7106594312292453675"
PHOTO_ID = "7467226363544554770"


class TestCanonicalURLs:
    def test_video_url(self):
        parsed = parse_tiktok_url(f"https://www.tiktok.com/@tiktok/video/{VIDEO_ID}")
        assert parsed.post_id == VIDEO_ID
        assert parsed.username == "tiktok"
        assert parsed.kind == "video"
        assert parsed.canonical_url == f"https://www.tiktok.com/@tiktok/video/{VIDEO_ID}"
        assert not parsed.was_short_link

    def test_photo_url_keeps_kind_but_canonicalises_to_video_path(self):
        parsed = parse_tiktok_url(f"https://www.tiktok.com/@user.name/photo/{PHOTO_ID}")
        assert parsed.post_id == PHOTO_ID
        assert parsed.username == "user.name"
        assert parsed.kind == "photo"
        # TikTok only server-renders post data on the /video/ path.
        assert parsed.canonical_url == f"https://www.tiktok.com/@user.name/video/{PHOTO_ID}"

    @pytest.mark.parametrize("host", ["m.tiktok.com", "tiktok.com", "www.tiktok.com"])
    def test_mobile_and_bare_hosts(self, host):
        parsed = parse_tiktok_url(f"https://{host}/@user/video/{VIDEO_ID}")
        assert parsed.post_id == VIDEO_ID
        assert parsed.username == "user"

    def test_tracking_parameters_are_stripped(self):
        parsed = parse_tiktok_url(
            f"https://www.tiktok.com/@u/video/{VIDEO_ID}/?utm_source=ig&_r=1&_t=ZT-abc&is_from_webapp=1&keep=me"
        )
        assert parsed.post_id == VIDEO_ID
        assert "utm_source" not in parsed.input_url
        assert "_r=1" not in parsed.input_url
        assert "keep=me" in parsed.input_url

    def test_missing_scheme(self):
        assert parse_tiktok_url(f"tiktok.com/@u/video/{VIDEO_ID}").post_id == VIDEO_ID

    def test_url_embedded_in_text(self):
        parsed = parse_tiktok_url(f"look at this https://vm.tiktok.com/ZMabcdefg/ via TikTok")
        assert parsed.was_short_link and is_short_link(parsed)

    def test_bare_id_path(self):
        parsed = parse_tiktok_url(f"https://www.tiktok.com/video/{VIDEO_ID}")
        assert parsed.post_id == VIDEO_ID
        assert parsed.username is None
        assert parsed.canonical_url == build_canonical_url(None, VIDEO_ID)

    def test_trailing_punctuation_is_not_part_of_the_url(self):
        parsed = parse_tiktok_url(f"https://www.tiktok.com/@u/video/{VIDEO_ID}.")
        assert parsed.post_id == VIDEO_ID


class TestShortLinks:
    @pytest.mark.parametrize(
        "url",
        [
            "https://vm.tiktok.com/ZMabcdefg/",
            "https://vt.tiktok.com/ZS8abc/",
            "https://www.tiktok.com/t/ZTabc123/",
        ],
    )
    def test_recognised(self, url):
        parsed = parse_tiktok_url(url)
        assert parsed.was_short_link
        assert is_short_link(parsed)
        assert parsed.post_id == ""

    def test_resolve_follows_one_redirect(self):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.host == "vm.tiktok.com"
            return httpx.Response(302, headers={"Location": f"https://www.tiktok.com/@tiktok/video/{VIDEO_ID}"})

        parsed = parse_tiktok_url("https://vm.tiktok.com/ZMabcdefg/")
        resolved = resolve_short_link(parsed, transport=httpx.MockTransport(handler))
        assert resolved.post_id == VIDEO_ID
        assert resolved.username == "tiktok"
        assert resolved.was_short_link
        assert resolved.input_url == parsed.input_url

    def test_resolve_keeps_photo_kind(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(301, headers={"Location": f"https://www.tiktok.com/@u/photo/{PHOTO_ID}?share_id=x"})

        resolved = resolve_short_link(parse_tiktok_url("https://vm.tiktok.com/ZMabcdefg/"), transport=httpx.MockTransport(handler))
        assert resolved.post_id == PHOTO_ID
        assert resolved.kind == "photo"

    def test_resolve_follows_chained_short_links(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "vm.tiktok.com":
                return httpx.Response(302, headers={"Location": "https://vt.tiktok.com/second/"})
            return httpx.Response(302, headers={"Location": f"https://www.tiktok.com/@u/video/{VIDEO_ID}"})

        resolved = resolve_short_link(parse_tiktok_url("https://vm.tiktok.com/first/"), transport=httpx.MockTransport(handler))
        assert resolved.post_id == VIDEO_ID

    def test_resolve_rejects_redirect_to_non_post(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"Location": "https://www.tiktok.com/@someuser"})

        with pytest.raises(TikTokURLError):
            resolve_short_link(parse_tiktok_url("https://vm.tiktok.com/ZMabcdefg/"), transport=httpx.MockTransport(handler))

    def test_resolve_reports_network_failure(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("boom", request=request)

        with pytest.raises(TikTokURLError):
            resolve_short_link(parse_tiktok_url("https://vm.tiktok.com/ZMabcdefg/"), transport=httpx.MockTransport(handler))

    def test_non_short_link_is_returned_unchanged(self):
        parsed = parse_tiktok_url(f"https://www.tiktok.com/@u/video/{VIDEO_ID}")
        assert resolve_short_link(parsed) is parsed


class TestRejections:
    @pytest.mark.parametrize(
        "url",
        [
            "",
            "not a url",
            "https://youtube.com/watch?v=abc",
            "https://evil.com/@u/video/7106594312292453675",
            "https://www.tiktok.com/@tiktok",
            "https://www.tiktok.com/",
            "https://www.tiktok.com/search?q=cats",
            "https://www.tiktok.com/tag/minecraft",
            "https://www.tiktok.com/music/original-sound-7106594280055130923",
            "https://www.tiktok.com/@u/video/123",
            "https://www.tiktok.com/@u/live/123",
            "ftp://www.tiktok.com/@u/video/7106594312292453675",
        ],
    )
    def test_rejected(self, url):
        with pytest.raises(TikTokURLError):
            parse_tiktok_url(url)

    def test_profile_url_message_is_helpful(self):
        with pytest.raises(TikTokURLError, match="profile"):
            parse_tiktok_url("https://www.tiktok.com/@tiktok")


class TestUsernames:
    @pytest.mark.parametrize(
        "raw,expected",
        [("tiktok", "tiktok"), ("@tiktok", "tiktok"), ("https://www.tiktok.com/@tiktok", "tiktok"), (" user.name ", "user.name")],
    )
    def test_valid(self, raw, expected):
        assert parse_username(raw) == expected

    @pytest.mark.parametrize("raw", ["", "a b", "@" + "x" * 40, "https://www.tiktok.com/@u/video/123"])
    def test_invalid(self, raw):
        with pytest.raises(TikTokURLError):
            parse_username(raw)


def test_parsed_url_is_immutable():
    parsed = parse_tiktok_url(f"https://www.tiktok.com/@u/video/{VIDEO_ID}")
    assert isinstance(parsed, ParsedTikTokURL)
    with pytest.raises(Exception):
        parsed.post_id = "x"  # type: ignore[misc]
