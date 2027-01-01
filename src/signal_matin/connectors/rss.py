"""Collecte RSS/Atom generique, sans dependance a un fournisseur."""
from __future__ import annotations

import datetime as dt
import html
import math
import re
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser

from ..models import DataSourceStatus, DataState, NewsItem, SourceRef


def _tag(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1].lower()


def _text(element: ET.Element, names: set[str]) -> str:
    for child in element:
        if _tag(child) in names:
            value = "".join(child.itertext())
            if value:
                return " ".join(value.split())
    return ""


def _link(element: ET.Element) -> str | None:
    for child in element:
        if _tag(child) == "link":
            return child.attrib.get("href") or (child.text or "").strip() or None
    return None


def _plain(value: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", html.unescape(value or "")).split())


class _ArticleText(HTMLParser):
    _blocks = {"p", "div", "br", "li", "blockquote", "pre", "figcaption",
               "h1", "h2", "h3", "h4", "h5", "h6", "tr", "hr"}
    _hidden = {"script", "style", "template"}

    def __init__(self) -> None:
        super().__init__()
        self.paragraphs: list[str] = []
        self._text: list[str] = []
        self._suppressed = 0

    def flush(self) -> None:
        paragraph = " ".join("".join(self._text).split())
        if paragraph:
            self.paragraphs.append(paragraph)
        self._text.clear()

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in self._hidden:
            self._suppressed += 1
        if not self._suppressed and tag in self._blocks:
            self.flush()

    def handle_endtag(self, tag: str) -> None:
        if tag in self._hidden and self._suppressed:
            self._suppressed -= 1
        if not self._suppressed and tag in self._blocks:
            self.flush()

    def handle_data(self, data: str) -> None:
        if not self._suppressed:
            self._text.append(data)


def _article_body(node: ET.Element, field: str, summary: str) -> list[str]:
    if field not in {"encoded", "content", "description", "summary"}:
        return []
    for child in node:
        if _tag(child) != field or child.get("src") or child.get("url"):
            continue
        parser = _ArticleText()
        markup = child.text or ""
        markup += "".join(ET.tostring(part, encoding="unicode") for part in child)
        parser.feed(markup)
        parser.close()
        parser.flush()
        paragraphs = parser.paragraphs
        end = " ".join(paragraphs[-3:])
        if re.search(r"\b(read full article|read the full article|lire la suite|abonnez-vous pour lire|continue reading)\b",
                     end, re.IGNORECASE):
            continue
        if len(" ".join(paragraphs)) < 300:
            continue
        if field in {"encoded", "content"} and " ".join(paragraphs) == summary:
            continue
        return paragraphs
    return []


def _date(element: ET.Element) -> dt.datetime | None:
    value = _text(element, {"pubdate", "published", "updated", "date"})
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        try:
            parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return parsed.astimezone() if parsed.tzinfo else parsed.astimezone()


def _payload(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "Signal-Matin/1.0"})
    with urllib.request.urlopen(request, timeout=12) as response:
        return response.read(2_000_000)


def collect_rss(
    feeds: list, now: dt.datetime, *, limit: int = 12, max_age_hours: int = 72,
    status_name: str = "Actualites",
    full_text_only: bool = False,
) -> tuple[list[NewsItem], DataSourceStatus]:
    if not feeds:
        return [], DataSourceStatus(
            name=status_name, state=DataState.DISABLED,
            detail="Aucun flux RSS configure.",
        )
    buckets: list[list[NewsItem]] = []
    seen: set[str] = set()
    cutoff = now - dt.timedelta(hours=max_age_hours)
    future_limit = now + dt.timedelta(hours=6)
    per_feed = max(2, math.ceil(limit / max(1, len(feeds))))
    errors = 0
    for entry in feeds:
        full_text_field = ""
        if isinstance(entry, str):
            name, category, url = "Source", "Actualites", entry
        elif isinstance(entry, dict):
            name = str(entry.get("name") or entry.get("nom") or "Source")
            category = str(entry.get("category") or entry.get("categorie") or "Actualites")
            url = str(entry.get("url") or "")
            full_text_field = str(entry.get("full_text_field") or "")
        else:
            continue
        if not url:
            continue
        try:
            payload = _payload(url)
            try:
                root = ET.fromstring(payload)
            except ET.ParseError:
                repaired = payload.decode("utf-8", errors="replace")
                repaired = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", repaired)
                repaired = re.sub(
                    r"&(?!#\d+;|#x[0-9A-Fa-f]+;|[A-Za-z][A-Za-z0-9]+;)",
                    "&amp;", repaired,
                )
                root = ET.fromstring(repaired)
            bucket: list[NewsItem] = []
            for node in (node for node in root.iter() if _tag(node) in {"item", "entry"}):
                title = _plain(_text(node, {"title"}))
                link = _link(node) or url
                key = (link or title).casefold()
                published = _date(node)
                if not title or key in seen:
                    continue
                if published and (published < cutoff or published > future_limit):
                    continue
                summary = _plain(_text(node, {"description", "summary", "content"}))
                body = _article_body(node, full_text_field, summary)
                if full_text_only and not body:
                    continue
                seen.add(key)
                bucket.append(NewsItem(
                    title=title,
                    category=category,
                    summary=(summary or (body[0] if body else "Resume non fourni par le flux."))[:1600],
                    expanded_summary=summary[:3200],
                    article_body=body,
                    source=SourceRef(name=name, url=link, published_at=published),
                ))
                if len(bucket) >= per_feed:
                    break
            if bucket:
                buckets.append(bucket)
        except Exception:
            errors += 1
    items: list[NewsItem] = []
    while len(items) < limit and any(buckets):
        for bucket in buckets:
            if bucket and len(items) < limit:
                items.append(bucket.pop(0))
    state = DataState.LIVE if items else DataState.UNAVAILABLE
    detail = f"{len(feeds) - errors}/{len(feeds)} flux lus"
    return items, DataSourceStatus(
        name=status_name, state=state, detail=detail, item_count=len(items),
    )
