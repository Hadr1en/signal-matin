import datetime as dt

from signal_matin.curation import select_stories
from signal_matin.models import NewsItem, SourceRef


def test_local_selection_filters_by_age_topic_and_duplicate_titles():
    now = dt.datetime(2027, 1, 1, 8, tzinfo=dt.timezone.utc)

    def item(title, source, hours=0):
        return NewsItem(
            title=title, summary="Résumé de l'article.",
            source=SourceRef(name=source, published_at=now - dt.timedelta(hours=hours)),
        )

    stories = select_stories([
        item("OpenAI lance un outil de recherche", "A"),
        item("OpenAI lance son outil de recherche", "B", 1),
        item("Analyse : le coût de Gemini", "A"),
        item("Analyse : la réglementation de Claude", "A", 2),
        item("Bons plans pour ChatGPT", "B"),
        item("Linux publie une mise à jour de sécurité", "C"),
        item("DeepSeek lance un modèle", "C", 25),
        item("Météo à Paris", "D"),
    ], now)

    assert [story.title for story in stories] == [
        "OpenAI lance un outil de recherche",
        "Analyse : le coût de Gemini",
        "Linux publie une mise à jour de sécurité",
    ]
    assert all(story.selection_reason for story in stories)
