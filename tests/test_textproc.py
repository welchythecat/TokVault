"""Caption parsing, snapshot diffs, and transcript formatting."""

from __future__ import annotations

import pytest

from app.textproc import (
    build_snapshot_diff,
    diff_list,
    diff_text,
    linkify_caption,
    parse_hashtags,
    parse_mentions,
    parse_webvtt,
    render_diff_html,
    segments_to_srt,
    segments_to_text,
    segments_to_vtt,
    tokenize_caption,
)


class TestCaptionParsing:
    def test_hashtags_deduplicated_case_insensitively(self):
        assert parse_hashtags("#Minecraft #minecraft #fyp") == ["Minecraft", "fyp"]

    def test_hashtags_with_unicode_and_underscores(self):
        assert parse_hashtags("#café #a_b #2024") == ["café", "a_b", "2024"]

    def test_mentions(self):
        assert parse_mentions("hi @alice and @bob.smith.") == ["alice", "bob.smith"]

    def test_hash_in_the_middle_of_a_word_is_not_a_hashtag(self):
        assert parse_hashtags("C#sharp") == []

    @pytest.mark.parametrize(
        "caption",
        [
            "how many frogs did you find? 🐸\ncheck out #Minecraft community! @Gorillo",
            "line one\r\nline two",
            "  leading and trailing spaces  ",
            "no tags at all",
            "emoji only 🎉🎉",
            "#tag",
            "@user",
            "",
        ],
    )
    def test_tokenising_round_trips_exactly(self, caption):
        assert "".join(t.value for t in tokenize_caption(caption)) == caption

    def test_linkify_preserves_text_and_escapes_html(self):
        html = linkify_caption('a <b> & #Tag @user\nnext')
        assert '<a class="tag" href="/t/tag">#Tag</a>' in html
        assert '<a class="mention" href="/u/user">@user</a>' in html
        assert "&lt;b&gt; &amp;" in html
        assert "<br>" in html
        assert "<b>" not in html.replace("&lt;b&gt;", "")

    def test_linkify_handles_script_injection(self):
        html = linkify_caption('<script>alert(1)</script> #x')
        assert "<script>" not in html
        assert "&lt;script&gt;" in html

    def test_trailing_full_stop_is_not_part_of_the_mention(self):
        tokens = tokenize_caption("thanks @alice.")
        assert [(t.kind, t.value) for t in tokens] == [("text", "thanks "), ("mention", "@alice"), ("text", ".")]


class TestTextDiff:
    def test_identical_text_has_no_diff(self):
        assert diff_text("same text", "same text").changed is False

    def test_insertion(self):
        result = diff_text("hello world", "hello brave world")
        assert result.changed
        assert result.added == 1 and result.removed == 0
        assert [o.op for o in result.ops] == ["equal", "insert", "equal"]
        assert result.ops[1].new == "brave "

    def test_deletion(self):
        result = diff_text("hello brave world", "hello world")
        assert result.removed == 1 and result.added == 0
        assert [o.op for o in result.ops] == ["equal", "delete", "equal"]

    def test_replacement(self):
        result = diff_text("the quick fox", "the slow fox")
        assert [o.op for o in result.ops] == ["equal", "replace", "equal"]
        # Only the changed word is replaced; the surrounding spaces stay in the equal runs.
        assert result.ops[1].old == "quick" and result.ops[1].new == "slow"
        assert result.ops[2].old == " fox"
        assert result.added == 1 and result.removed == 1
        assert "".join(o.old for o in result.ops) == "the quick fox"
        assert "".join(o.new for o in result.ops) == "the slow fox"

    def test_whitespace_only_tokens_are_not_counted(self):
        result = diff_text("a b", "a  b")
        assert result.added == 0 and result.removed == 0

    def test_emoji_change_is_detected(self):
        result = diff_text("frogs 🐸", "frogs 🐍")
        assert result.changed
        assert any(o.op == "replace" for o in result.ops)

    def test_line_break_change(self):
        result = diff_text("one two", "one\ntwo")
        assert result.changed

    def test_to_dict_is_json_ready(self):
        import json

        json.dumps(diff_text("a", "b").to_dict())

    def test_list_diff(self):
        assert diff_list(["a", "b"], ["b", "c"]) == {"added": ["c"], "removed": ["a"], "changed": True}
        assert diff_list(["A"], ["a"]) == {"added": [], "removed": [], "changed": False}


class TestSnapshotDiff:
    def _snap(self, **overrides):
        base = {
            "description": "caption #a",
            "hashtags": ["a"],
            "mentions": [],
            "content_labels": [],
            "region": "US",
            "language": "en",
            "sound_title": "sound",
            "sound_author": "author",
        }
        base.update(overrides)
        return base

    def test_unchanged(self):
        diff = build_snapshot_diff(self._snap(), self._snap())
        assert diff["changed"] is False
        assert all(not field["changed"] for field in diff["fields"].values())

    def test_description_edit(self):
        diff = build_snapshot_diff(self._snap(), self._snap(description="caption #a and more"))
        assert diff["changed"] is True
        assert diff["fields"]["description"]["changed"] is True
        assert diff["fields"]["hashtags"]["changed"] is False

    def test_hashtag_added(self):
        diff = build_snapshot_diff(self._snap(), self._snap(hashtags=["a", "b"]))
        assert diff["fields"]["hashtags"] == {"added": ["b"], "removed": [], "changed": True}

    def test_mention_removed(self):
        old = self._snap(mentions=["alice"])
        diff = build_snapshot_diff(old, self._snap())
        assert diff["fields"]["mentions"]["removed"] == ["alice"]

    def test_sound_change(self):
        diff = build_snapshot_diff(self._snap(), self._snap(sound_title="other sound"))
        assert diff["fields"]["sound_title"] == {"old": "sound", "new": "other sound", "changed": True}

    def test_region_change(self):
        diff = build_snapshot_diff(self._snap(), self._snap(region="GB"))
        assert diff["fields"]["region"]["changed"] is True

    def test_render_diff_html_marks_additions_and_removals(self):
        diff = build_snapshot_diff(self._snap(description="hello world"), self._snap(description="hello brave world"))
        html = render_diff_html(diff)
        assert '<ins class="diff-add">brave </ins>' in html
        assert "hello " in html

    def test_render_diff_html_escapes(self):
        diff = build_snapshot_diff(self._snap(description="a"), self._snap(description="<script>x</script>"))
        html = render_diff_html(diff)
        assert "<script>" not in html
        assert "&lt;script&gt;" in html

    def test_render_diff_html_empty_when_unchanged(self):
        assert render_diff_html(build_snapshot_diff(self._snap(), self._snap())) == ""


class TestTranscriptFormats:
    segments = [
        {"start": 0.0, "end": 1.5, "text": "Hello there"},
        {"start": 1.5, "end": 3.25, "text": "second line"},
        {"start": 3661.0, "end": 3662.0, "text": "over an hour"},
    ]

    def test_srt(self):
        srt = segments_to_srt(self.segments)
        assert srt.startswith("1\n00:00:00,000 --> 00:00:01,500\nHello there")
        assert "01:01:01,000 --> 01:01:02,000" in srt

    def test_vtt(self):
        vtt = segments_to_vtt(self.segments)
        assert vtt.startswith("WEBVTT")
        assert "00:00:00.000 --> 00:00:01.500" in vtt

    def test_vtt_escapes_markup(self):
        vtt = segments_to_vtt([{"start": 0, "end": 1, "text": "a <b> & c"}])
        assert "a &lt;b&gt; &amp; c" in vtt

    def test_text(self):
        assert segments_to_text(self.segments) == "Hello there\nsecond line\nover an hour"

    def test_round_trip_srt(self):
        assert parse_webvtt(segments_to_srt(self.segments)) == self.segments

    def test_round_trip_vtt(self):
        parsed = parse_webvtt(segments_to_vtt(self.segments))
        assert [(s["start"], s["end"], s["text"]) for s in parsed] == [(s["start"], s["end"], s["text"]) for s in self.segments]

    def test_parse_strips_caption_tags_and_unescapes(self):
        parsed = parse_webvtt("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n<v Speaker>hi &amp; bye</v>")
        assert parsed == [{"start": 1.0, "end": 2.0, "text": "hi & bye"}]

    def test_parse_ignores_notes_and_headers(self):
        parsed = parse_webvtt("WEBVTT\n\nNOTE something\n\n00:00:00.000 --> 00:00:01.000\nreal")
        assert [s["text"] for s in parsed] == ["real"]

    def test_parse_empty(self):
        assert parse_webvtt("") == []
        assert parse_webvtt("WEBVTT\n") == []
