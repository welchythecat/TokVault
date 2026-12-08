"""Citation generation for archived snapshots (APA, MLA, Chicago, BibTeX)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from html import escape


@dataclass
class CitationInput:
    creator_display_name: str
    creator_username: str
    posted_at: datetime | None
    caption: str
    original_url: str
    archive_url: str
    captured_at: datetime
    post_id: str
    site_name: str = "TokVault"
    post_type: str = "video"  # "video" | "photo"

    @property
    def media_label(self) -> str:
        """Bracketed description used by APA."""
        return "[Video]" if self.post_type == "video" else "[Photographs]"


def _excerpt(caption: str, limit: int = 60) -> str:
    """First sentence-ish chunk of the caption, with hashtags/mentions stripped."""
    text = re.sub(r"#[\w\-]+", "", caption or "")
    text = re.sub(r"@[\w.]+", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return "TikTok post"
    if len(text) <= limit:
        return text.rstrip(" .,;:")
    return text[:limit].rsplit(" ", 1)[0].rstrip(" .,;:") + "…"


def _name_parts(display_name: str, username: str) -> tuple[str, str]:
    """Split a creator name into (surname, given names) for citation styles.

    TikTok display names are frequently handles or brand names rather than personal
    names, and no reliable rule distinguishes "The Fitness Marshall" from a person.
    The split is therefore applied only to the unambiguous "First Last" form: exactly
    two words, both starting with a capital letter. Everything else is cited as a
    single name, which is how APA and MLA cite an organisation or a mononym. A
    three-part personal name is consequently cited unsplit; this is a deliberate,
    documented limitation rather than a guess.
    """
    name = (display_name or "").strip() or username
    parts = name.split()
    if len(parts) == 2 and all(part[:1].isupper() for part in parts):
        return parts[1], parts[0]
    return "", name


def _initials(given_names: str) -> str:
    """APA initials: "Mary Jane" -> "M. J." """
    return " ".join(f"{part[0]}." for part in given_names.split() if part)


def _apa_date(dt: datetime | None) -> str:
    if not dt:
        return "n.d."
    return f"{dt.year}, {dt.strftime('%B')} {dt.day}"


def _mla_date(dt: datetime | None) -> str:
    if not dt:
        return "n.d."
    return f"{dt.day} {dt.strftime('%b')}. {dt.year}"


def _chicago_date(dt: datetime | None) -> str:
    if not dt:
        return "n.d."
    return f"{dt.strftime('%B')} {dt.day}, {dt.year}"


def apa(c: CitationInput) -> str:
    last, first = _name_parts(c.creator_display_name, c.creator_username)
    author = f"{last}, {_initials(first)}" if last else f"{first}."
    title = _excerpt(c.caption)
    return (
        f"{author} ({_apa_date(c.posted_at)}). {title} {c.media_label}. TikTok. {c.original_url}. "
        f"Archived at {c.site_name}: {c.archive_url}"
    )


def mla(c: CitationInput) -> str:
    last, first = _name_parts(c.creator_display_name, c.creator_username)
    author = f"{last}, {first}" if last else first
    title = _excerpt(c.caption)
    return (
        f'{author}. "{title}." TikTok, {_mla_date(c.posted_at)}, {c.original_url}. '
        f"{c.site_name}, {c.archive_url}."
    )


def chicago(c: CitationInput) -> str:
    last, first = _name_parts(c.creator_display_name, c.creator_username)
    author = f"{last}, {first}" if last else first
    title = _excerpt(c.caption)
    return (
        f'{author}. "{title}." TikTok, {_chicago_date(c.posted_at)}. {c.original_url}. '
        f"Archived at {c.site_name}, {c.archive_url}."
    )


def bibtex(c: CitationInput) -> str:
    last, first = _name_parts(c.creator_display_name, c.creator_username)
    author = f"{last}, {first}" if last else first
    year = c.posted_at.year if c.posted_at else "n.d."
    key = f"tiktok_{c.post_id}_{c.captured_at.strftime('%Y%m%d')}"
    return "\n".join(
        [
            f"@misc{{{key},",
            f"  author = {{{author}}},",
            f"  title = {{{_excerpt(c.caption)}}},",
            "  howpublished = {TikTok},",
            f"  year = {{{year}}},",
            f"  url = {{{c.original_url}}},",
            f"  note = {{Archived at {c.site_name}: {c.archive_url} (captured {c.captured_at.date().isoformat()})}}",
            "}",
        ]
    )


def all_citations(c: CitationInput) -> dict[str, str]:
    return {"apa": apa(c), "mla": mla(c), "chicago": chicago(c), "bibtex": bibtex(c)}


def citation_html(c: CitationInput) -> dict[str, str]:
    return {k: escape(v) for k, v in all_citations(c).items()}
