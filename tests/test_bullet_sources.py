"""Tests for recording which articles each strategic bullet was drawn from."""

from pathlib import Path

from strategic_reports.daily.core.bullet_diff import append_bullet_run
from strategic_reports.daily.core.db import record_run
from strategic_reports.daily.core.models import (
    ArticleSummary,
    StrategicInsight,
    TopicConfig,
    TopicResult,
)
from strategic_reports.daily.core.pipeline import _source_links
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
