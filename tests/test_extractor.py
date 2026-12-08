"""Metadata extraction from TikTok's embedded page data (video and photo posts).

The fixtures are real page payloads captured from tiktok.com, so these tests fail if
the parser drifts from the live structure.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest

from app.extractor.base import ExtractorError, PostNotFound, PostUnavailable
from app.extractor.composite import CompositeExtractor
from app.extractor.tiktok_page import TikTokPageExtractor
from app.extractor.ytdlp import YtDlpExtractor

VIDEO_ID = "7106594312292453675"
PHOTO_ID = "7467226363544554770"


@pytest.fixture()
def video_item(fixtures_dir):
    data = json.loads((fixtures_dir / "video_page_hydration.json").read_text(encoding="utf-8"))
    return data["__DEFAULT_SCOPE__"]["webapp.video-detail"]["itemInfo"]["itemStruct"]


@pytest.fixture()
def photo_item(fixtures_dir):
    return json.loads((fixtures_dir / "photo_item.json").read_text(encoding="utf-8"))


@pytest.fixture()
def extractor():
    return TikTokPageExtractor(user_agent="TokVault/test", max_retries=0)


class TestVideoParsing:
    def test_core_metadata(self, extractor, video_item):
        post = extractor.parse_post(video_item, VIDEO_ID, "https://www.tiktok.com/@tiktok/video/" + VIDEO_ID)
        assert post.post_id == VIDEO_ID
        assert post.post_type == "video"
        assert post.description.startswith("how many frogs did you find? 🐸")
        assert "Minecraft" in post.description  # caption preserved verbatim
        assert post.posted_at == datetime(2022, 6, 7, 20, 15, 29, tzinfo=timezone.utc)
        assert post.region == "US"
        assert post.language == "en"
        assert not post.is_ad and not post.is_aigc

    def test_stats(self, extractor, video_item):
        post = extractor.parse_post(video_item, VIDEO_ID, "u")
        assert (post.view_count, post.like_count, post.comment_count, post.share_count, post.save_count) == (599100, 99000, 1270, 520, 59198)

    def test_hashtags_and_mentions_come_from_tiktok(self, extractor, video_item):
        post = extractor.parse_post(video_item, VIDEO_ID, "u")
        assert [h["name"] for h in post.hashtags] == ["minecraft"]
        assert post.hashtags[0]["id"] == "7654"
        assert [(m["username"], m["user_id"]) for m in post.mentions] == [("gorilloyt", "6821528796420703237")]

    def test_creator_profile_and_stats(self, extractor, video_item):
        creator = extractor.parse_post(video_item, VIDEO_ID, "u").creator
        assert creator.user_id == "107955"
        assert creator.username == "tiktok"
        assert creator.display_name == "TikTok"
        assert creator.is_verified is True
        assert creator.is_private is False
        assert creator.follower_count == 97500000
        assert creator.heart_count == 471500000
        assert creator.bio == "Your next discovery is waiting on TikTok."
        assert creator.avatar_url.startswith("https://")

    def test_sound_metadata(self, extractor, video_item):
        sound = extractor.parse_post(video_item, VIDEO_ID, "u").sound
        assert sound.sound_id == "7106594280055130923"
        assert sound.title == "original sound"
        assert sound.is_original is True
        assert sound.original_creator_username == "TikTok"
        assert sound.original_creator_user_id == "107955"
        assert sound.duration_seconds == pytest.approx(24.451)
        assert sound.play_url.startswith("https://")
        assert sound.original_url.endswith("-7106594280055130923")

    def test_best_video_is_highest_resolution_and_clean(self, extractor, video_item):
        post = extractor.parse_post(video_item, VIDEO_ID, "u")
        best = post.best_video
        assert (best.width, best.height) == (1080, 1920)
        assert best.watermarked is False
        assert best.size_bytes == 3360445
        # The watermarked download URL is kept only as a fallback.
        assert post.watermarked_fallback is not None
        assert post.watermarked_fallback.watermarked is True
        assert len(post.video_candidates) == len({c.url for c in post.video_candidates})  # de-duplicated

    def test_covers_and_duration(self, extractor, video_item):
        post = extractor.parse_post(video_item, VIDEO_ID, "u")
        assert post.cover_url and post.origin_cover_url
        assert post.duration_seconds == 24
        assert post.subtitles == []

    def test_content_labels(self, extractor, video_item):
        post = extractor.parse_post(video_item, VIDEO_ID, "u")
        assert "Video Games" in post.content_labels


class TestPhotoParsing:
    def test_carousel_images_in_order(self, extractor, photo_item):
        post = extractor.parse_post(photo_item, PHOTO_ID, "u")
        assert post.post_type == "photo"
        assert len(post.images) == 6
        assert [(i.width, i.height) for i in post.images] == [(1080, 1920)] * 6
        assert all(i.url.startswith("https://") for i in post.images)
        assert len({i.url.split("?")[0] for i in post.images}) == 6  # six distinct images

    def test_photo_post_has_no_video_candidates(self, extractor, photo_item):
        post = extractor.parse_post(photo_item, PHOTO_ID, "u")
        assert post.video_candidates == []
        assert post.best_video is None

    def test_photo_post_keeps_music(self, extractor, photo_item):
        sound = extractor.parse_post(photo_item, PHOTO_ID, "u").sound
        assert sound.sound_id == "6936242947046246402"
        assert sound.title == "you not the same"
        assert sound.author_name == "tilekid"
        assert sound.is_original is False
        assert sound.play_url.startswith("https://")

    def test_photo_cover_and_caption(self, extractor, photo_item):
        post = extractor.parse_post(photo_item, PHOTO_ID, "u")
        assert post.image_cover_url.startswith("https://")
        assert post.description == "#founderstory #datingapps"


class TestRobustness:
    def test_missing_fields_do_not_crash(self, extractor):
        post = extractor.parse_post({"id": "1", "author": {}, "video": {}, "music": {}}, "1", "u")
        assert post.post_id == "1"
        assert post.creator.user_id == ""
        assert post.sound is None
        assert post.view_count is None
        assert post.hashtags == []

    def test_stats_as_strings(self, extractor):
        post = extractor.parse_post(
            {"id": "1", "author": {"id": "2"}, "statsV2": {"playCount": "10", "diggCount": "5", "collectCount": "3"}}, "1", "u"
        )
        assert (post.view_count, post.like_count, post.save_count) == (10, 5, 3)

    def test_parse_hydration_requires_script(self, extractor):
        with pytest.raises(ExtractorError):
            extractor.parse_hydration("<html><body>no data</body></html>")

    def test_parse_hydration_rejects_bad_json(self, extractor):
        with pytest.raises(ExtractorError):
            extractor.parse_hydration('<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">{not json}</script>')


def _html_for(item: dict | None, status_code: int | None = None, status_msg: str = "") -> str:
    detail: dict = {"itemInfo": {"itemStruct": item} if item else {}}
    if status_code is not None:
        detail["statusCode"] = status_code
        detail["statusMsg"] = status_msg
    payload = {"__DEFAULT_SCOPE__": {"webapp.video-detail": detail}}
    return '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">' + json.dumps(payload) + "</script>"


class TestFetchPost:
    def _extractor(self, handler):
        return TikTokPageExtractor(user_agent="TokVault/test", max_retries=0, transport=httpx.MockTransport(handler))

    def test_fetch_returns_parsed_post(self):
        item = {"id": VIDEO_ID, "desc": "hello", "author": {"id": "1", "uniqueId": "u"}, "video": {}, "stats": {"playCount": 1}}

        def handler(request):
            return httpx.Response(200, text=_html_for(item))

        post = self._extractor(handler).fetch_post(VIDEO_ID, "u")
        assert post.description == "hello"
        assert post.extractor_name == "tiktok_page"

    def test_missing_post_raises_not_found(self):
        def handler(request):
            return httpx.Response(200, text=_html_for(None, 10204, "item doesn't exist"))

        with pytest.raises(PostNotFound):
            self._extractor(handler).fetch_post("1", "u")

    def test_private_post_raises_unavailable(self):
        def handler(request):
            return httpx.Response(200, text=_html_for(None, 10216, "private item"))

        with pytest.raises(PostUnavailable):
            self._extractor(handler).fetch_post("1", "u")

    def test_http_404_is_not_found(self):
        with pytest.raises(PostNotFound):
            self._extractor(lambda request: httpx.Response(404)).fetch_post("1", "u")

    def test_server_error_is_extractor_error(self):
        with pytest.raises(ExtractorError):
            self._extractor(lambda request: httpx.Response(503)).fetch_post("1", "u")

    def test_page_without_data_is_extractor_error(self):
        with pytest.raises(ExtractorError):
            self._extractor(lambda request: httpx.Response(200, text="<html></html>")).fetch_post("1", "u")

    def test_comment_login_wall_is_recorded_not_raised(self):
        item = {"id": "1", "desc": "x", "author": {"id": "2"}, "video": {}, "stats": {"commentCount": 5}}

        def handler(request):
            if "/api/comment/list" in str(request.url):
                return httpx.Response(200, text="")  # what TikTok returns to anonymous callers
            return httpx.Response(200, text=_html_for(item))

        post = self._extractor(handler).fetch_post("1", "u")
        assert post.comments_available is False
        assert "login" in (post.comments_unavailable_reason or "").lower()
        assert post.comments == []
        assert post.total_comments_at_capture == 5

    def test_comments_are_parsed_when_available(self):
        item = {"id": "1", "desc": "x", "author": {"id": "2"}, "video": {}, "stats": {"commentCount": 2}}
        comments = {
            "comments": [
                {"cid": "c1", "text": "top", "digg_count": 10, "create_time": 1654632929, "user": {"uid": "9", "unique_id": "alice", "nickname": "Alice"}},
                {"cid": "c2", "text": "reply", "reply_id": "c1", "digg_count": 1, "user": {"uid": "2", "unique_id": "creator"}},
            ]
        }

        def handler(request):
            if "/api/comment/list" in str(request.url):
                return httpx.Response(200, json=comments)
            return httpx.Response(200, text=_html_for(item))

        post = self._extractor(handler).fetch_post("1", "u")
        assert post.comments_available is True
        assert [c.comment_id for c in post.comments] == ["c1", "c2"]
        assert post.comments[0].username == "alice"
        assert post.comments[1].parent_comment_id == "c1"
        assert post.comments[1].is_creator is True  # uid matches the post author


class TestYtDlpFallback:
    def test_parse_info(self):
        info = {
            "id": VIDEO_ID,
            "description": "caption #tag @someone",
            "uploader": "tiktok",
            "channel_id": "MS4wLjABAAAA",
            "timestamp": 1654632929,
            "view_count": 10,
            "like_count": 2,
            "duration": 24,
            "track": "original sound",
            "formats": [
                {"format_id": "h264_540p", "url": "https://a/540", "width": 576, "height": 1024, "vcodec": "h264", "filesize": 1},
                {"format_id": "bytevc1_1080p", "url": "https://a/1080", "width": 1080, "height": 1920, "vcodec": "h265", "filesize": 3},
                {"format_id": "download", "url": "https://a/wm", "width": 1080, "height": 1920, "vcodec": "h264", "format_note": "watermarked"},
                {"format_id": "audio", "url": "https://a/audio", "vcodec": "none"},
            ],
        }
        post = YtDlpExtractor.parse_info(info, VIDEO_ID, "u")
        assert post.post_type == "video"
        assert post.creator.username == "tiktok"
        assert post.hashtags == [{"name": "tag", "id": None}]
        assert post.mentions[0]["username"] == "someone"
        assert post.best_video.url == "https://a/1080"
        assert post.watermarked_fallback.url == "https://a/wm"
        assert len(post.video_candidates) == 3  # audio-only format excluded


class TestComposite:
    def test_uses_first_working_source(self):
        class Good:
            name = "good"

            def fetch_post(self, post_id, username=None):
                from app.extractor.base import PostData

                return PostData(post_id=post_id, post_type="video", original_url="u", extractor_name="good")

        class Broken:
            name = "broken"

            def fetch_post(self, post_id, username=None):
                raise ExtractorError("down")

        result = CompositeExtractor([Broken(), Good()]).fetch_post_with_report("1")
        assert result.post.extractor_name == "good"
        assert [a["status"] for a in result.attempts] == ["error", "ok"]

    def test_definitive_answer_is_not_second_guessed(self):
        class Gone:
            name = "gone"

            def fetch_post(self, post_id, username=None):
                raise PostNotFound("nope")

        class NeverCalled:
            name = "other"

            def fetch_post(self, post_id, username=None):  # pragma: no cover
                raise AssertionError("should not be called")

        with pytest.raises(PostNotFound):
            CompositeExtractor([Gone(), NeverCalled()]).fetch_post("1")

    def test_all_sources_failing_raises_last_error(self):
        class Broken:
            name = "broken"

            def fetch_post(self, post_id, username=None):
                raise ExtractorError("still down")

        with pytest.raises(ExtractorError, match="still down"):
            CompositeExtractor([Broken()]).fetch_post("1")
