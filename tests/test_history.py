"""Tests for history.py -- leaving excluded sources out of historical tag data."""

import re

import pytest
from strategic_reports.daily.core.article_archive import record_articles
from strategic_reports.daily.core.db import record_run
from strategic_reports.daily.core.history import excluded_link_pattern
from strategic_reports.daily.core.models import ArticleSummary, TopicConfig, TopicResult
from strategic_reports.daily.core.systems_signals import load_tag_rate_series
from strategic_reports.daily.core.tag_graph import build_graph_data
from strategic_reports.daily.core.tag_tracking import load_tag_rate_history, record_tags


@pytest.mark.parametrize(
    ("link", "excluded"),
    [
        ("https://www.defenseworld.net/2027/01/01/a.html", True),
        ("http://DefenseWorld.net", True),
        ("https://notdefenseworld.net/a", False),
        ("https://defenseworld.net.example.com/a", False),
        ("https://example.com/?u=https://defenseworld.net/", False),
    ],
)
def test_excluded_link_pattern(link: str, excluded: bool) -> None:
    assert bool(re.search(excluded_link_pattern(), link, re.IGNORECASE)) is excluded


def _article(link: str, tags: list[str]) -> ArticleSummary:
    return ArticleSummary(
        title=link,
        link=link,
        publish_date="2027-01-01T00:00:00",
        summary=["A.", "B.", "C."],
        tags=tags,
    )


def test_history_leaves_out_excluded_source(
    database_url: str, sample_topic_config: TopicConfig
) -> None:
    """Counts and article totals are as if the excluded article never existed."""
    results = [
        TopicResult(
            config=sample_topic_config,
            articles=[
                _article("https://example.com/a", ["drone", "navy", "t1", "t2", "t3"]),
                _article(
                    "https://www.defenseworld.net/b",
                    ["drone", "moving average", "s1", "s2", "s3"],
                ),
            ],
        )
    ]
    record_run(database_url, "run-1", 2)
    record_articles(database_url, "run-1", results)
    record_tags(database_url, "run-1", build_graph_data(results))

    history = load_tag_rate_history(database_url)
    assert history["drone"] == [1.0]
    assert history["navy"] == [1.0]
    assert "moving average" not in history

    _, series = load_tag_rate_series(database_url)
    assert series["drone"] == [1.0]
    assert "moving average" not in series
