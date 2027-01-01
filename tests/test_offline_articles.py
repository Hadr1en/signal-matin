import datetime as dt
import zipfile

from signal_matin.connectors import rss
from signal_matin.ereader import generer_epub
from signal_matin.pipeline import build_live
from signal_matin.renderer import render_html


def test_offline_edition_contains_publisher_text_and_skips_teasers(tmp_path, monkeypatch):
    now = dt.datetime(2027, 1, 1, 8, tzinfo=dt.timezone.utc)
    long_paragraph = "Une analyse sur les usages de l’IA dans la recherche. " * 120
    end = "Dernier paragraphe intégral."
    payload = f"""<rss xmlns:content="http://purl.org/rss/1.0/modules/content/">
    <channel><item><title>Analyse de la recherche en IA</title>
    <link>https://example.org/article</link><pubDate>Fri, 01 Jan 2027 07:00:00 GMT</pubDate>
    <description>Résumé.</description>
    <content:encoded><![CDATA[<p>{long_paragraph}</p><p>{end}</p>]]></content:encoded>
    </item><item><title>ChatGPT lance un outil</title><link>https://example.org/extrait</link>
    <pubDate>Fri, 01 Jan 2027 07:00:00 GMT</pubDate>
    <content:encoded><![CDATA[<p>{long_paragraph}</p><p>Read full article</p>]]></content:encoded>
    </item></channel></rss>""".encode()
    monkeypatch.setattr(rss, "_payload", lambda url: payload)
    config = {
        "curation": {"offline_articles": True},
        "modules": {"weather": False, "tech": False},
        "news": {"feeds": [{"name": "Source", "url": "https://example.org/feed",
                           "full_text_field": "encoded"}]},
    }
    edition = build_live(config, now=now)
    assert edition.news.lead.article_body == [long_paragraph.strip(), end]
    assert not edition.news.all_secondary()
    assert f"<p>{long_paragraph.strip()}</p><p>{end}</p>" in render_html(edition)

    path = generer_epub(edition, tmp_path / "edition.epub")
    with zipfile.ZipFile(path) as epub:
        chapter = epub.read("OEBPS/002-article-1.xhtml").decode("utf-8")
    assert f"<p>{long_paragraph.strip()}</p><p>{end}</p>" in chapter
    assert "https://example.org/article" not in chapter
