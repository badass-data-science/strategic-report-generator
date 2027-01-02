"""Tests for recording which articles each strategic bullet was drawn from."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from strategic_reports.daily.core.article_archive import record_articles
from strategic_reports.daily.core.bullet_diff import append_bullet_run
from strategic_reports.daily.core.db import record_run
from strategic_reports.daily.core.models import (
    ArticleSummary,
    CitedOverview,
    CitedOverviewBullet,
    StrategicInsight,
    TopicConfig,
    TopicResult,
)
from strategic_reports.daily.core.overview_archive import record_overview
from strategic_reports.daily.core.pipeline import (
    _source_links,
    _strip_references,
    synthesize_cross_topic,
)
from strategic_reports.daily.core.rdf_export import BASE, STRATREP, build_graph
from strategic_reports.daily.core.report_rebuild import load_stored_run


def _summary(link: str) -> ArticleSummary:
    return ArticleSummary(
        title=link,
        link=link,
        publish_date="2027-01-01T00:00:00",
        summary=["A.", "B.", "C."],
        tags=["a", "b", "c", "d", "e"],
    )


def test_source_links_drops_unknown_and_repeated_numbers() -> None:
    summaries = [_summary("https://example.com/1"), _summary("https://example.com/2")]
    assert _source_links("AI", [2, 0, 3, -1, 2, 1], summaries) == [
        "https://example.com/2",
        "https://example.com/1",
    ]


def test_strip_references_removes_only_cited_numbers() -> None:
    text = "Rules apply (7, 44) by 2027 [53], as in the last crisis (2001) and (9)."
    assert _strip_references(text, [7, 44, 53]) == (
        "Rules apply by 2027, as in the last crisis (2001) and (9)."
    )


def test_strip_references_handles_labelled_forms() -> None:
    text = (
        "Labs (insight 3) and rules (insights 4 and 26) meet (Insights 1, 2, and 5) "
        "data (articles 7 & 8) under NATO (Article 5)."
    )
    assert _strip_references(text, [5, 7, 8]) == (
        "Labs and rules meet data under NATO (Article 5)."
    )


def test_sources_round_trip(database_url: str) -> None:
    """Sources are stored per bullet and come back aligned, including a bullet with none."""
    config = TopicConfig(
        slug="feeds_ai", title="Artificial Intelligence", feeds_file=Path("x.json")
    )
    strategy = StrategicInsight(
        bullets=["One.", "Two."],
        urgency_score=0.5,
        sources=[["https://example.com/1", "https://example.com/2"], []],
    )
    record_run(database_url, "run-1", 2)
    result = TopicResult(config=config, strategy=strategy)
    assert append_bullet_run(database_url, [result], "run-1") == 0

    stored = load_stored_run(database_url, "run-1")
    rebuilt = next(r for r in stored.results if r.config.title == config.title)
    assert rebuilt.strategy is not None
    assert rebuilt.strategy.sources == strategy.sources


def _topic(title: str, sources: list[list[str]]) -> TopicResult:
    return TopicResult(
        config=TopicConfig(slug=f"feeds_{title}", title=title, feeds_file=Path("x.json")),
        strategy=StrategicInsight(
            bullets=[f"{title} {i}." for i in range(len(sources))],
            urgency_score=0.5,
            sources=sources,
        ),
    )


async def test_overview_inherits_sources_of_cited_insights() -> None:
    """Insight numbers run across topics; unknown ones are ignored, repeats merged."""
    results = [_topic("A", [["u1"], ["u2"]]), _topic("B", [["u2", "u3"]])]
    client = MagicMock()
    client.complete_structured = AsyncMock(
        return_value=(
            CitedOverview(
                bullets=[
                    CitedOverviewBullet(text="One.", insights=[3, 1]),
                    CitedOverviewBullet(text="Two.", insights=[2, 3, 99]),
                    CitedOverviewBullet(text="Three."),
                ]
            ),
            None,
        )
    )
    overview = await synthesize_cross_topic(results, client)

    assert overview.bullets == ["One.", "Two.", "Three."]
    assert overview.sources == [["u2", "u3", "u1"], ["u2", "u3"], []]
    prompt = client.complete_structured.call_args.kwargs["prompt"]
    assert "[1] A 0." in prompt
    assert "[3] B 0." in prompt


def test_knowledge_graph_links_bullets_to_their_articles(database_url: str) -> None:
    link = "https://example.com/1"
    topic = _topic("AI", [[link]])
    topic.articles = [_summary(link)]
    record_run(database_url, "run-1", 1)
    record_articles(database_url, "run-1", [topic])
    append_bullet_run(database_url, [topic], "run-1")
    record_overview(database_url, "run-1", ["O1.", "O2."], [[link], []])

    graph = build_graph(database_url)

    for parent in (BASE["topic-run/run-1/ai"], BASE["overview/run-1"]):
        (bullet,) = graph.objects(parent, STRATREP.hasBullet)
        (article,) = graph.objects(bullet, STRATREP.supportedBy)
        assert str(article).startswith(str(BASE["article/"]))

    stored = load_stored_run(database_url, "run-1")
    assert stored.overview is not None
    assert stored.overview.sources == [[link], []]
