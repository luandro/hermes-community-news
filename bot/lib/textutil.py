"""Text normalisation, title similarity and theme keyword matching."""

from __future__ import annotations

import difflib
import re
import unicodedata

_PUNCT_RE = re.compile(r"[^\w\s]+", re.UNICODE)
_SPACE_RE = re.compile(r"\s+")


def strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalize_title(title: str | None) -> str:
    """Lowercase, strip accents and punctuation, collapse whitespace."""
    if not title:
        return ""
    text = strip_accents(str(title)).lower()
    text = _PUNCT_RE.sub(" ", text)
    text = _SPACE_RE.sub(" ", text)
    return text.strip()


def similarity(a: str | None, b: str | None) -> float:
    """Similarity of two normalised titles in the range 0..1.

    ``difflib.SequenceMatcher`` is good enough for near-duplicate headlines
    ("... cai 30%" vs "... cai 30%, diz INPE") and needs no dependencies.
    """
    na, nb = normalize_title(a), normalize_title(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


def theme_match(text: str | None, keywords: list[str]) -> float:
    """Return a 0..1 match score for ``keywords`` in ``text``.

    Each distinct keyword hit is worth 0.5; two or more hits saturate at 1.0.
    Matching is accent- and case-insensitive.  ``haystack`` is already
    normalized (accents and punctuation removed, whitespace collapsed).  Short
    keywords (three characters or fewer, e.g. "sul", "PIB") are matched on word
    boundaries only, so "sul" no longer hits inside "resultado"; longer
    keywords keep substring matching so Portuguese inflections
    ("desmatamento"/"desmatamentos") still match.
    """
    haystack = normalize_title(text)
    if not haystack:
        return 0.0
    needles = {normalize_title(k) for k in keywords}
    needles.discard("")
    # Longest first; text already claimed by a longer hit cannot count again
    # ("mulheres" must not also hit "mulher"; "gênero"/"genero" are one needle).
    claimed: list[tuple[int, int]] = []
    hits = 0
    for needle in sorted(needles, key=lambda n: (-len(n), n)):
        if len(needle) <= 3:
            pattern = rf"\b{re.escape(needle)}\b"
        else:
            pattern = re.escape(needle)
        found = False
        for m in re.finditer(pattern, haystack):
            if any(m.start() < e and s < m.end() for s, e in claimed):
                continue
            claimed.append((m.start(), m.end()))
            found = True
        if found:
            hits += 1
    return min(1.0, 0.5 * hits)


def strip_html(text: str | None) -> str:
    """Remove tags/entities from feed summaries (best effort, stdlib only)."""
    if not text:
        return ""
    import html

    text = re.sub(r"<[^>]+>", " ", str(text))
    text = html.unescape(text)
    return _SPACE_RE.sub(" ", text).strip()
