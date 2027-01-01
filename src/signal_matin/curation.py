"""Sélection locale à partir des titres et résumés RSS."""
from __future__ import annotations

import datetime as dt
import re
import unicodedata
from collections import Counter

from .models import NewsItem

_AI = r"\b(ia|ai|llm|chatgpt|openai|anthropic|claude|gemini|mistral|deepseek|machine learning|intelligence artificielle)\b"
_TECH = r"\b(logiciels?|software|linux|navigateur|browser|cloud|puces?|chips?|cybersecurite|cybersecurity|numerique|robotique|robotics|open source)\b"
_ANGLES = (
    ("Nouveauté à suivre", r"\b(lance|lancement|sortie|devoile|release[sd]?|launch(?:es|ed)?|introduc\w+|modeles?|models?|outils?|tools?|mise a jour|update)\b"),
    ("Effets concrets", r"\b(travail|emplois?|jobs?|workplace|prix|couts?|costs?|pricing|confidentialite|privacy|regulation|reglementation|users?|utilisateurs?|securite|security|droits?|rights?|lawsuits?|justice)\b"),
    ("Analyse et recherche", r"\b(analyse[sd]?|analysis|enquete|investigation|recherche|research|etude|study|benchmark|tests?|evaluat\w+|explained|comprendre|comment|pourquoi|why)\b"),
)
_FILLER = r"\b(bons plans?|promos?|codes? promo|deals?|soldes|black friday|meilleu\w+ prix|bonne annee|excellente annee|happy new year|horoscope|mangas?|concours)\b"
_STOP_WORDS = set("avec cette dans des est les leur notre pour ses sur une votre the and are for from has how its that their this what when will with you".split())


def _normalize(value: str) -> str:
    value = unicodedata.normalize("NFKD", value.casefold())
    return " ".join(re.findall(r"[a-z0-9]+", "".join(char for char in value if not unicodedata.combining(char))))


def select_stories(items: list[NewsItem], now: dt.datetime) -> list[NewsItem]:
    candidates = []
    cutoff = now - dt.timedelta(hours=24)
    for item in items:
        published = item.source.published_at
        if not published or not cutoff <= published <= now:
            continue
        title = _normalize(item.title)
        if re.search(_FILLER, title):
            continue
        summary = _normalize(item.summary[:500])
        ai_title = bool(re.search(_AI, title))
        ai = ai_title or bool(re.search(_AI, summary))
        scores = [
            2 if re.search(pattern, title) else int(bool(re.search(pattern, summary)))
            for _, pattern in _ANGLES
        ]
        points = sum(scores)
        if not ai and not (re.search(_TECH, f"{title} {summary}") and points):
            continue
        reason = _ANGLES[scores.index(max(scores))][0] if points else "Actualité IA"
        score = 4 * ai_title + 2 * ai + points
        words = {word for word in title.split() if len(word) >= 3} - _STOP_WORDS
        candidates.append((score, published, item, reason, words))

    selected = []
    source_counts: Counter[str] = Counter()
    seen_words: list[set[str]] = []
    seen_urls: set[str] = set()
    for _, _, item, reason, words in sorted(candidates, key=lambda row: row[:2], reverse=True):
        source = item.source.name.casefold()
        url = str(item.source.url or "").split("?", 1)[0].split("#", 1)[0].rstrip("/")
        if source_counts[source] >= 2 or (url and url in seen_urls):
            continue
        if any(words == earlier or (
            len(words & earlier) >= 3 and len(words & earlier) / len(words | earlier) >= 0.5
        ) for earlier in seen_words):
            continue
        selected.append(item.model_copy(update={"selection_reason": reason}))
        source_counts[source] += 1
        seen_words.append(words)
        seen_urls.add(url)
        if len(selected) == 6:
            break
    return selected
