"""Text utilities: caption tokenisation, snapshot diffs, transcript formatting."""

from __future__ import annotations

import difflib
import html
import re
from dataclasses import dataclass, field

WORD_CHAR = r"\wÀ-￿"
# A hashtag or mention only starts at a word boundary, so "C#sharp" and "a@b" are
# left alone while "#tag" and "hi @user" are recognised.
HASHTAG_RE = re.compile(rf"(?<![{WORD_CHAR}])#([{WORD_CHAR}][{WORD_CHAR}\-]*)", re.UNICODE)
MENTION_RE = re.compile(r"(?<![A-Za-z0-9._])@([A-Za-z0-9._]{2,30})")


def parse_hashtags(text: str) -> list[str]:
    """Hashtags in order of first appearance, de-duplicated case-insensitively."""
    seen: dict[str, str] = {}
    for match in HASHTAG_RE.finditer(text or ""):
        name = match.group(1)
        seen.setdefault(name.lower(), name)
    return list(seen.values())


def parse_mentions(text: str) -> list[str]:
    seen: dict[str, str] = {}
    for match in MENTION_RE.finditer(text or ""):
        name = match.group(1).rstrip(".")
        seen.setdefault(name.lower(), name)
    return list(seen.values())


@dataclass
class TextToken:
    kind: str  # "text" | "hashtag" | "mention" | "newline"
    value: str


def tokenize_caption(text: str) -> list[TextToken]:
    """Split a caption into plain text, hashtags, mentions and line breaks.

    The concatenation of every token's ``value`` reproduces the caption exactly, so
    rendering never alters whitespace, emoji or line breaks.
    """
    tokens: list[TextToken] = []
    position = 0
    pattern = re.compile(rf"(?<![{WORD_CHAR}])(#[{WORD_CHAR}][{WORD_CHAR}\-]*)|(?<![A-Za-z0-9._])(@[A-Za-z0-9._]{{2,30}})|(\r?\n)")
    for match in pattern.finditer(text or ""):
        if match.start() > position:
            tokens.append(TextToken("text", text[position : match.start()]))
        if match.group(1):
            tokens.append(TextToken("hashtag", match.group(1)))
        elif match.group(2):
            value = match.group(2)
            # A trailing full stop is sentence punctuation, not part of the handle.
            stripped = value.rstrip(".")
            if stripped != value:
                tokens.append(TextToken("mention", stripped))
                tokens.append(TextToken("text", value[len(stripped) :]))
            else:
                tokens.append(TextToken("mention", value))
        else:
            tokens.append(TextToken("newline", match.group(3)))
        position = match.end()
    if position < len(text or ""):
        tokens.append(TextToken("text", text[position:]))
    return tokens


def linkify_caption(text: str, *, hashtag_url: str = "/t/{name}", mention_url: str = "/u/{username}") -> str:
    """HTML-escaped caption with hashtags and mentions linked. Preserves line breaks."""
    parts: list[str] = []
    for token in tokenize_caption(text):
        if token.kind == "hashtag":
            name = token.value[1:]
            href = hashtag_url.format(name=html.escape(name.lower(), quote=True))
            parts.append(f'<a class="tag" href="{href}">{html.escape(token.value)}</a>')
        elif token.kind == "mention":
            username = token.value[1:]
            href = mention_url.format(username=html.escape(username, quote=True))
            parts.append(f'<a class="mention" href="{href}">{html.escape(token.value)}</a>')
        elif token.kind == "newline":
            parts.append("<br>")
        else:
            parts.append(html.escape(token.value))
    return "".join(parts)


# --------------------------------------------------------------------------- diffs


@dataclass
class DiffOp:
    op: str  # "equal" | "insert" | "delete" | "replace"
    old: str
    new: str


@dataclass
class TextDiff:
    """Word-level diff between two versions of a text field."""

    changed: bool
    ops: list[DiffOp] = field(default_factory=list)
    added: int = 0
    removed: int = 0

    def to_dict(self) -> dict:
        return {
            "changed": self.changed,
            "added": self.added,
            "removed": self.removed,
            "ops": [{"op": o.op, "old": o.old, "new": o.new} for o in self.ops],
        }


_WORD_RE = re.compile(r"\s+|\w+|[^\w\s]", re.UNICODE)
_VISIBLE_RE = re.compile(r"\S", re.UNICODE)


def _split_words(text: str) -> list[str]:
    return _WORD_RE.findall(text or "")


def _count_visible(chunks: list[str]) -> int:
    """Count non-whitespace tokens, so the added/removed totals match what a reader sees."""
    return sum(1 for chunk in chunks if _VISIBLE_RE.search(chunk))


def diff_text(old: str, new: str) -> TextDiff:
    """Word-level diff. Whitespace-only changes are reported as changed only if
    the visible text differs, so re-capturing an untouched post never shows a diff."""
    if old == new:
        return TextDiff(changed=False)

    old_words = _split_words(old)
    new_words = _split_words(new)
    matcher = difflib.SequenceMatcher(a=old_words, b=new_words, autojunk=False)
    ops: list[DiffOp] = []
    added = removed = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        old_chunk = "".join(old_words[i1:i2])
        new_chunk = "".join(new_words[j1:j2])
        if tag == "equal":
            ops.append(DiffOp("equal", old_chunk, new_chunk))
        elif tag == "insert":
            ops.append(DiffOp("insert", "", new_chunk))
            added += _count_visible(new_words[j1:j2])
        elif tag == "delete":
            ops.append(DiffOp("delete", old_chunk, ""))
            removed += _count_visible(old_words[i1:i2])
        else:  # replace
            ops.append(DiffOp("replace", old_chunk, new_chunk))
            removed += _count_visible(old_words[i1:i2])
            added += _count_visible(new_words[j1:j2])
    return TextDiff(changed=True, ops=ops, added=added, removed=removed)


def diff_list(old: list[str], new: list[str]) -> dict:
    """Set diff for tags/mentions/labels: what was added and what was removed."""
    old_set = {v.lower() for v in old}
    new_set = {v.lower() for v in new}
    return {
        "added": [v for v in new if v.lower() not in old_set],
        "removed": [v for v in old if v.lower() not in new_set],
        "changed": old_set != new_set,
    }


def build_snapshot_diff(previous: dict, current: dict) -> dict:
    """Compare two snapshots' text metadata.

    ``previous`` / ``current`` are dicts with the keys: description, hashtags (list of
    names), mentions (list of usernames), content_labels, region, language, sound_title,
    sound_author. Returns a JSON-serialisable diff with ``changed`` plus per-field detail.
    """
    fields: dict[str, dict] = {}
    description_diff = diff_text(previous.get("description", ""), current.get("description", ""))
    fields["description"] = description_diff.to_dict()

    for key in ("hashtags", "mentions", "content_labels"):
        fields[key] = diff_list(list(previous.get(key) or []), list(current.get(key) or []))

    for key in ("region", "language", "sound_title", "sound_author"):
        old_value = previous.get(key) or ""
        new_value = current.get(key) or ""
        fields[key] = {"old": old_value, "new": new_value, "changed": old_value != new_value}

    changed = any(f.get("changed") for f in fields.values())
    return {"changed": changed, "fields": fields}


def render_diff_html(diff: dict) -> str:
    """Render a description diff as HTML with <ins>/<del> spans."""
    desc = (diff.get("fields") or {}).get("description") or {}
    if not desc.get("changed"):
        return ""
    parts: list[str] = []
    for op in desc.get("ops", []):
        kind = op["op"]
        if kind == "equal":
            parts.append(html.escape(op["old"]))
        elif kind == "insert":
            parts.append(f'<ins class="diff-add">{html.escape(op["new"])}</ins>')
        elif kind == "delete":
            parts.append(f'<del class="diff-del">{html.escape(op["old"])}</del>')
        else:
            parts.append(f'<del class="diff-del">{html.escape(op["old"])}</del>')
            parts.append(f'<ins class="diff-add">{html.escape(op["new"])}</ins>')
    return "".join(parts).replace("\n", "<br>")


# --------------------------------------------------------------------------- transcripts


def _srt_time(seconds: float) -> str:
    ms = int(round(max(seconds, 0) * 1000))
    hours, ms = divmod(ms, 3_600_000)
    minutes, ms = divmod(ms, 60_000)
    secs, ms = divmod(ms, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def _vtt_time(seconds: float) -> str:
    return _srt_time(seconds).replace(",", ".")


def _vtt_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def segments_to_srt(segments: list[dict]) -> str:
    lines: list[str] = []
    for index, seg in enumerate(segments, start=1):
        lines.append(str(index))
        lines.append(f"{_srt_time(seg.get('start', 0))} --> {_srt_time(seg.get('end', 0))}")
        lines.append((seg.get("text") or "").strip())
        lines.append("")
    return "\n".join(lines)


def segments_to_vtt(segments: list[dict]) -> str:
    lines = ["WEBVTT", ""]
    for seg in segments:
        lines.append(f"{_vtt_time(seg.get('start', 0))} --> {_vtt_time(seg.get('end', 0))}")
        lines.append(_vtt_escape((seg.get("text") or "").strip()))
        lines.append("")
    return "\n".join(lines)


def segments_to_text(segments: list[dict]) -> str:
    return "\n".join((seg.get("text") or "").strip() for seg in segments if (seg.get("text") or "").strip())


def parse_webvtt(text: str) -> list[dict]:
    """Parse a WebVTT or SRT file into [{start, end, text}] segments."""
    segments: list[dict] = []
    blocks = re.split(r"\r?\n\r?\n+", (text or "").replace("\r\n", "\n").strip())
    time_re = re.compile(
        r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})[.,](\d{3})\s*-->\s*(?:(\d{1,2}):)?(\d{1,2}):(\d{2})[.,](\d{3})"
    )

    def to_seconds(h: str | None, m: str, s: str, ms: str) -> float:
        return int(h or 0) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000

    for block in blocks:
        lines = [line for line in block.split("\n") if line.strip()]
        if not lines or lines[0].startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue
        for index, line in enumerate(lines):
            match = time_re.search(line)
            if match:
                start = to_seconds(match.group(1), match.group(2), match.group(3), match.group(4))
                end = to_seconds(match.group(5), match.group(6), match.group(7), match.group(8))
                body = " ".join(lines[index + 1 :]).strip()
                body = re.sub(r"<[^>]+>", "", body)
                body = html.unescape(body)
                if body:
                    segments.append({"start": start, "end": end, "text": body})
                break
    return segments
