"""Primary extractor: reads the public post page and its embedded JSON.

TikTok server-renders the post data into ``__UNIVERSAL_DATA_FOR_REHYDRATION__``.
That payload contains everything needed for an archive of *public* content:
description, hashtags, mentions, stats, sound, creator profile + stats, cover
images, the clean (non-watermarked) video renditions, and for photo posts the
full-resolution carousel images.

Design notes
------------
* No credentials are ever sent. Only anonymous, publicly-issued visitor cookies
  are kept (TikTok refuses the video CDN without them).
* ``/photo/ID`` URLs are fetched through the ``/video/ID`` path because TikTok only
  server-renders the post data on that path; the post type is taken from the payload.
* Comments are attempted through the public comment endpoint. TikTok currently
  answers anonymous callers with an empty body (login wall); in that case the
  snapshot records ``comments_available=False`` and the reason, rather than failing.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

import httpx

from .base import (
    CommentData,
    CreatorData,
    Extractor,
    ExtractorError,
    ImageData,
    MediaCandidate,
    PostData,
    PostNotFound,
    PostUnavailable,
    SoundData,
    SubtitleTrack,
)

HYDRATION_RE = re.compile(
    r'<script[^>]+id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', re.S
)
# statusCode values TikTok returns inside webapp.video-detail
_STATUS_NOT_FOUND = {10204, 10215, 10217, 10222}  # item doesn't exist / author status / ...
_STATUS_UNAVAILABLE = {10216, 10221, 10223}  # private / friends-only / region


def _int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _first_url(obj: Any) -> str | None:
    """Pull the first usable URL out of TikTok's many URL shapes."""
    if not obj:
        return None
    if isinstance(obj, str):
        return obj or None
    if isinstance(obj, list):
        for item in obj:
            found = _first_url(item)
            if found:
                return found
        return None
    if isinstance(obj, dict):
        for key in ("urlList", "url_list", "UrlList", "url", "Url", "playUrl", "uri"):
            if key in obj:
                found = _first_url(obj[key])
                if found:
                    return found
    return None


def _epoch(value: Any) -> datetime | None:
    seconds = _int(value)
    if not seconds:
        return None
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


class TikTokPageExtractor(Extractor):
    name = "tiktok_page"
    version = "1"

    def __init__(
        self,
        *,
        user_agent: str,
        timeout: float = 30.0,
        max_retries: int = 2,
        transport: httpx.BaseTransport | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self.user_agent = user_agent
        self.timeout = timeout
        self.max_retries = max_retries
        self._owns_client = client is None
        self.client = client or httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            transport=transport,
            headers={
                "User-Agent": user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    @property
    def http_client(self) -> httpx.Client:
        """The cookie-carrying client, so media downloads reuse the visitor cookie."""
        return self.client

    # -- HTTP ----------------------------------------------------------------

    def _get(self, url: str, **kwargs: Any) -> httpx.Response:
        last: Exception | None = None
        for _ in range(self.max_retries + 1):
            try:
                response = self.client.get(url, **kwargs)
                if response.status_code in (429, 500, 502, 503, 504):
                    last = ExtractorError(f"TikTok returned HTTP {response.status_code}")
                    continue
                return response
            except httpx.HTTPError as exc:
                last = exc
        raise ExtractorError(f"Request to TikTok failed: {last}")

    # -- Parsing -------------------------------------------------------------

    @staticmethod
    def parse_hydration(html: str) -> dict:
        match = HYDRATION_RE.search(html)
        if not match:
            raise ExtractorError("TikTok page did not contain post data (layout may have changed).")
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError as exc:
            raise ExtractorError(f"TikTok page data was not valid JSON: {exc}") from exc

    @staticmethod
    def parse_post(item: dict, post_id: str, original_url: str) -> PostData:
        """Turn a TikTok ``itemStruct`` into the normalised PostData."""
        author = item.get("author") or {}
        stats = item.get("statsV2") or item.get("stats") or {}
        author_stats = item.get("authorStatsV2") or item.get("authorStats") or {}
        video = item.get("video") or {}
        music = item.get("music") or {}
        image_post = item.get("imagePost") or {}

        creator = CreatorData(
            user_id=str(author.get("id") or ""),
            username=author.get("uniqueId") or "",
            display_name=author.get("nickname"),
            sec_uid=author.get("secUid"),
            bio=author.get("signature"),
            bio_link=author.get("bioLink") or author.get("link") or None,
            avatar_url=_first_url(author.get("avatarLarger")) or _first_url(author.get("avatarMedium")),
            is_verified=bool(author.get("verified")),
            is_private=bool(author.get("privateAccount")),
            follower_count=_int(author_stats.get("followerCount")),
            following_count=_int(author_stats.get("followingCount")),
            heart_count=_int(author_stats.get("heartCount") or author_stats.get("heart")),
            video_count=_int(author_stats.get("videoCount")),
            created_at=_epoch(author.get("createTime")),
            raw=author,
        )

        sound = None
        if music.get("id"):
            precise = (music.get("preciseDuration") or {}).get("preciseDuration")
            sound = SoundData(
                sound_id=str(music.get("id")),
                title=music.get("title") or "",
                author_name=music.get("authorName"),
                is_original=bool(music.get("original")),
                duration_seconds=float(precise) if precise else _int(music.get("duration")),
                play_url=_first_url(music.get("playUrl")),
                cover_url=_first_url(music.get("coverLarge")) or _first_url(music.get("coverMedium")),
                original_creator_username=music.get("authorName") if music.get("original") else None,
                original_creator_user_id=str(author.get("id")) if music.get("original") else None,
                original_url=f"https://www.tiktok.com/music/{_slug(music.get('title') or 'sound')}-{music.get('id')}",
            )

        hashtags: list[dict] = []
        mentions: list[dict] = []
        for extra in item.get("textExtra") or []:
            if extra.get("hashtagName"):
                hashtags.append({"name": extra["hashtagName"], "id": extra.get("hashtagId")})
            elif extra.get("userUniqueId"):
                mentions.append(
                    {
                        "username": extra["userUniqueId"],
                        "user_id": extra.get("userId"),
                        "sec_uid": extra.get("secUid"),
                        "start": extra.get("start"),
                        "end": extra.get("end"),
                    }
                )
        for challenge in item.get("challenges") or []:
            name = challenge.get("title")
            if name and not any(h["name"].lower() == name.lower() for h in hashtags):
                hashtags.append({"name": name, "id": challenge.get("id")})

        is_photo = bool(image_post.get("images"))
        images: list[ImageData] = []
        for image in image_post.get("images") or []:
            url = _first_url(image.get("imageURL")) or _first_url(image.get("displayImage"))
            if url:
                images.append(ImageData(url=url, width=_int(image.get("imageWidth")), height=_int(image.get("imageHeight"))))

        candidates: list[MediaCandidate] = []
        seen: set[str] = set()
        for info in video.get("bitrateInfo") or []:
            addr = info.get("PlayAddr") or {}
            url = _first_url(addr.get("UrlList"))
            if not url or url in seen:
                continue
            seen.add(url)
            # GearName does not reliably identify the codec (e.g. "adapt_lowest_1080_1"
            # can be H.265). The true codec is recorded from ffprobe after download;
            # here we only carry whatever hint TikTok gives.
            gear = (info.get("GearName") or "").lower()
            codec = "h265" if ("bytevc1" in gear or "h265" in gear or "hevc" in gear) else None
            candidates.append(
                MediaCandidate(
                    url=url,
                    width=_int(addr.get("Width")),
                    height=_int(addr.get("Height")),
                    bitrate=_int(info.get("Bitrate")),
                    codec=codec,
                    watermarked=False,
                    size_bytes=_int(addr.get("DataSize")),
                    format_id=info.get("GearName"),
                )
            )
        play_addr = _first_url(video.get("playAddr"))
        if play_addr and play_addr not in seen and not candidates:
            candidates.append(
                MediaCandidate(
                    url=play_addr,
                    width=_int(video.get("width")),
                    height=_int(video.get("height")),
                    bitrate=_int(video.get("bitrate")),
                    codec="h264",
                    watermarked=False,
                    size_bytes=_int(video.get("size")),
                )
            )
        download_addr = _first_url(video.get("downloadAddr"))
        if download_addr and download_addr not in seen:
            candidates.append(
                MediaCandidate(
                    url=download_addr,
                    width=_int(video.get("width")),
                    height=_int(video.get("height")),
                    watermarked=True,
                    format_id="download",
                )
            )

        subtitles: list[SubtitleTrack] = []
        for sub in video.get("subtitleInfos") or []:
            url = _first_url(sub.get("Url") or sub.get("url") or sub)
            if url:
                subtitles.append(
                    SubtitleTrack(
                        url=url,
                        language=sub.get("LanguageCodeName") or sub.get("languageCodeName") or sub.get("Language"),
                        source="creator" if str(sub.get("Source") or sub.get("source")).lower() == "creator" else "tiktok_auto",
                        format=sub.get("Format") or "vtt",
                    )
                )

        labels: list[str] = []
        for key in ("diversificationLabels", "channelTags"):
            for label in item.get(key) or []:
                if isinstance(label, str) and label not in labels:
                    labels.append(label)
        for warn in item.get("warnInfo") or []:
            text = warn.get("text") if isinstance(warn, dict) else warn
            if text and text not in labels:
                labels.append(str(text))
        if item.get("IsAigc") or item.get("ShowAIGC"):
            labels.append("AI-generated content")

        description = item.get("desc") or ""
        if is_photo and image_post.get("title"):
            description = image_post["title"] if not description else description

        return PostData(
            post_id=str(item.get("id") or post_id),
            post_type="photo" if is_photo else "video",
            original_url=original_url,
            description=description,
            posted_at=_epoch(item.get("createTime")),
            creator=creator,
            sound=sound,
            hashtags=hashtags,
            mentions=mentions,
            region=item.get("locationCreated"),
            language=item.get("textLanguage"),
            content_labels=labels,
            is_ad=bool(item.get("isAd")),
            is_aigc=bool(item.get("IsAigc") or item.get("ShowAIGC")),
            view_count=_int(stats.get("playCount")),
            like_count=_int(stats.get("diggCount")),
            comment_count=_int(stats.get("commentCount")),
            share_count=_int(stats.get("shareCount")),
            save_count=_int(stats.get("collectCount")),
            repost_count=_int(stats.get("repostCount")),
            video_candidates=candidates,
            duration_seconds=_int(video.get("duration")) or None,
            images=images,
            image_cover_url=_first_url((image_post.get("cover") or {}).get("imageURL")),
            cover_url=_first_url(video.get("cover")),
            origin_cover_url=_first_url(video.get("originCover")),
            dynamic_cover_url=_first_url(video.get("dynamicCover")),
            subtitles=subtitles,
            total_comments_at_capture=_int(stats.get("commentCount")),
            extractor_name=TikTokPageExtractor.name,
            extractor_version=TikTokPageExtractor.version,
            raw={"video": {k: v for k, v in video.items() if k not in ("bitrateInfo", "PlayAddrStruct")}},
        )

    # -- Public API ----------------------------------------------------------

    def fetch_post(self, post_id: str, username: str | None = None) -> PostData:
        url = f"https://www.tiktok.com/@{username}/video/{post_id}" if username else f"https://www.tiktok.com/video/{post_id}"
        response = self._get(url)
        if response.status_code == 404:
            raise PostNotFound("TikTok returned 404 for this post.")
        if response.status_code >= 400:
            raise ExtractorError(f"TikTok returned HTTP {response.status_code}.")

        data = self.parse_hydration(response.text)
        scope = data.get("__DEFAULT_SCOPE__") or {}
        detail = scope.get("webapp.video-detail") or {}
        status_code = detail.get("statusCode")
        status_msg = (detail.get("statusMsg") or "").strip()
        item = (detail.get("itemInfo") or {}).get("itemStruct")

        if not item:
            if status_code in _STATUS_NOT_FOUND or "doesn't exist" in status_msg or "not exist" in status_msg:
                raise PostNotFound(status_msg or "TikTok says this post does not exist.")
            if status_code in _STATUS_UNAVAILABLE or "private" in status_msg.lower() or "author_status" in status_msg:
                raise PostUnavailable(status_msg or "This post is not publicly available.")
            if status_code:
                raise ExtractorError(f"TikTok returned status {status_code}: {status_msg or 'unknown'}")
            raise ExtractorError("TikTok page did not include post data.")

        original_url = f"https://www.tiktok.com/@{item.get('author', {}).get('uniqueId') or username or 'tiktok'}/{'photo' if item.get('imagePost') else 'video'}/{post_id}"
        post = self.parse_post(item, post_id, original_url)
        self._fetch_comments(post)
        return post

    def _fetch_comments(self, post: PostData) -> None:
        """Best-effort anonymous comment fetch. Never raises."""
        if not post.comment_count:
            post.comments_available = True
            post.comments_unavailable_reason = "Post has no comments."
            return
        try:
            response = self._get(
                "https://www.tiktok.com/api/comment/list/",
                params={
                    "aweme_id": post.post_id,
                    "count": 50,
                    "cursor": 0,
                    "aid": 1988,
                    "app_language": "en",
                    "app_name": "tiktok_web",
                    "browser_language": "en-US",
                    "browser_name": "Mozilla",
                    "browser_online": "true",
                    "browser_platform": "Win32",
                    "channel": "tiktok_web",
                    "cookie_enabled": "true",
                    "device_id": "0",
                    "device_platform": "web_pc",
                    "focus_state": "true",
                    "from_page": "video",
                    "history_len": "2",
                    "is_fullscreen": "false",
                    "is_page_visible": "true",
                    "os": "windows",
                    "region": "US",
                    "screen_height": "900",
                    "screen_width": "1280",
                    "tz_name": "America/New_York",
                    "webcast_language": "en",
                },
                headers={"Referer": post.original_url, "Accept": "application/json, text/plain, */*"},
            )
        except ExtractorError as exc:
            post.comments_available = False
            post.comments_unavailable_reason = f"Comment request failed: {exc}"
            return

        body = response.text.strip()
        if not body:
            post.comments_available = False
            post.comments_unavailable_reason = (
                "TikTok did not return comments to an anonymous visitor (login wall). "
                "TokVault never uses credentials, so comments could not be captured."
            )
            return
        try:
            payload = response.json()
        except json.JSONDecodeError:
            post.comments_available = False
            post.comments_unavailable_reason = "TikTok returned a comment response TokVault could not parse."
            return

        comments = payload.get("comments") or []
        creator_id = post.creator.user_id if post.creator else None
        for c in comments:
            user = c.get("user") or {}
            post.comments.append(
                CommentData(
                    comment_id=str(c.get("cid") or c.get("id") or ""),
                    text=c.get("text") or "",
                    username=user.get("unique_id") or user.get("uniqueId"),
                    display_name=user.get("nickname"),
                    user_id=str(user.get("uid") or user.get("id") or "") or None,
                    avatar_url=_first_url(user.get("avatar_thumb") or user.get("avatarThumb")),
                    like_count=_int(c.get("digg_count") or c.get("diggCount")) or 0,
                    reply_count=_int(c.get("reply_comment_total") or c.get("replyCommentTotal")) or 0,
                    is_creator=bool(creator_id and str(user.get("uid") or user.get("id") or "") == creator_id),
                    parent_comment_id=str(c.get("reply_id") or c.get("replyId")) or None if (c.get("reply_id") or c.get("replyId")) else None,
                    commented_at=_epoch(c.get("create_time") or c.get("createTime")),
                )
            )
        post.comments_available = True

    def fetch_creator(self, username: str) -> CreatorData:
        response = self._get(f"https://www.tiktok.com/@{username}")
        if response.status_code == 404:
            raise PostNotFound(f"No TikTok account named @{username}.")
        data = self.parse_hydration(response.text)
        detail = (data.get("__DEFAULT_SCOPE__") or {}).get("webapp.user-detail") or {}
        info = detail.get("userInfo") or {}
        user = info.get("user") or {}
        stats = info.get("statsV2") or info.get("stats") or {}
        if not user.get("id"):
            raise ExtractorError(f"Could not read the profile for @{username}.")
        return CreatorData(
            user_id=str(user.get("id")),
            username=user.get("uniqueId") or username,
            display_name=user.get("nickname"),
            sec_uid=user.get("secUid"),
            bio=user.get("signature"),
            bio_link=user.get("bioLink") or user.get("link") or None,
            avatar_url=_first_url(user.get("avatarLarger")) or _first_url(user.get("avatarMedium")),
            is_verified=bool(user.get("verified")),
            is_private=bool(user.get("privateAccount")),
            follower_count=_int(stats.get("followerCount")),
            following_count=_int(stats.get("followingCount")),
            heart_count=_int(stats.get("heartCount") or stats.get("heart")),
            video_count=_int(stats.get("videoCount")),
            created_at=_epoch(user.get("createTime")),
            raw=user,
        )

    def list_sound_posts(self, sound_id: str, limit: int = 30) -> list[str]:
        """Sound listing is not available to a plain HTTP client; see BrowserExtractor."""
        return []


def _slug(title: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", title).strip("-").lower()
    return cleaned or "sound"
