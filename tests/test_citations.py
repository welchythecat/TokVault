"""Citation generation (APA, MLA, Chicago, BibTeX)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.citations import CitationInput, all_citations, apa, bibtex, chicago, mla


@pytest.fixture()
def citation():
    return CitationInput(
        creator_display_name="TikTok",
        creator_username="tiktok",
        posted_at=datetime(2022, 6, 7, 20, 15, tzinfo=timezone.utc),
        caption="how many frogs did you find? 🐸 check out #Minecraft community today! @Gorillo",
        original_url="https://www.tiktok.com/@tiktok/video/7106594312292453675",
        archive_url="https://tokvault.example/v/7106594312292453675/20261207T180000Z",
        captured_at=datetime(2026, 12, 7, 18, 0, tzinfo=timezone.utc),
        post_id="7106594312292453675",
    )


def test_apa(citation):
    text = apa(citation)
    assert text.startswith("TikTok. (2022, June 7).")
    assert "[Video]. TikTok." in text
    assert citation.original_url in text
    assert citation.archive_url in text


def test_mla(citation):
    text = mla(citation)
    assert text.startswith('TikTok. "how many frogs did you find?')
    assert "7 Jun. 2022" in text
    assert text.endswith(f"TokVault, {citation.archive_url}.")


def test_chicago(citation):
    text = chicago(citation)
    assert "June 7, 2022" in text
    assert f"Archived at TokVault, {citation.archive_url}." in text


def test_bibtex(citation):
    text = bibtex(citation)
    assert text.startswith("@misc{tiktok_7106594312292453675_20261207,")
    assert "author = {TikTok}," in text
    assert "year = {2022}," in text
    assert "howpublished = {TikTok}," in text
    assert citation.archive_url in text
    assert text.rstrip().endswith("}")


def test_caption_excerpt_strips_tags_and_mentions(citation):
    for text in (apa(citation), mla(citation), chicago(citation)):
        assert "#Minecraft" not in text.split("TikTok.")[0]
        assert "@Gorillo" not in text


def test_long_caption_is_truncated(citation):
    citation.caption = "word " * 100
    text = mla(citation)
    assert "…" in text
    assert len(text) < 400


def test_caption_of_only_tags(citation):
    citation.caption = "#a #b @c"
    assert "TikTok post" in apa(citation)


def test_multi_word_display_name(citation):
    citation.creator_display_name = "Ada Lovelace"
    assert apa(citation).startswith("Lovelace, A.")
    assert mla(citation).startswith("Lovelace, Ada.")


def test_two_word_name_with_middle_initial(citation):
    citation.creator_display_name = "Ada B Lovelace"
    # Not the unambiguous "First Last" form, so it is cited as a single name.
    assert apa(citation).startswith("Ada B Lovelace.")


@pytest.mark.parametrize("name", ["tiktok", "photoshoot.dating", "The Fitness Marshall", "Ada Lovelace PhD", "Mary Jane Watson"])
def test_handles_brand_names_and_ambiguous_names_are_not_split(name, citation):
    """Only "First Last" is split; handles, brands and longer names are cited whole."""
    citation.creator_display_name = name
    assert apa(citation).startswith(f"{name}.")
    assert mla(citation).startswith(f"{name}.")


def test_missing_display_name_falls_back_to_username(citation):
    citation.creator_display_name = ""
    assert apa(citation).startswith("tiktok.")


def test_missing_post_date(citation):
    citation.posted_at = None
    assert "(n.d.)" in apa(citation)
    assert "n.d." in mla(citation)
    assert "year = {n.d.}" in bibtex(citation)


def test_photo_posts_are_not_cited_as_video(citation):
    citation.post_type = "photo"
    assert "[Photographs]" in apa(citation)
    assert "[Video]" not in apa(citation)
    # MLA and Chicago carry no bracketed type, so they are unaffected by the post type.
    assert "[Video]" not in mla(citation) and "[Video]" not in chicago(citation)


def test_video_posts_keep_the_video_label(citation):
    assert "[Video]" in apa(citation)


def test_all_citations_keys(citation):
    result = all_citations(citation)
    assert set(result) == {"apa", "mla", "chicago", "bibtex"}


def test_snapshot_specific_archive_url(citation):
    citation.archive_url = "https://tokvault.example/v/1/20250101T000000Z"
    assert citation.archive_url in chicago(citation)
