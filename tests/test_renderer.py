"""
Tests for HTML rendering (renderer.py) — covers all TopicResult states and XSS.

WHAT WE'RE TESTING
-------------------
The renderer is a pure function: it takes data (list[TopicResult]) and writes
HTML files to disk. Tests verify:
  1. Correct files are created (or not created) based on result state
  2. Key data appears in the output HTML
  3. Malicious content is escaped (XSS prevention via Jinja2 autoescape)
  4. The output directory is created if it doesn't exist

THREE RESULT STATES
--------------------
TopicResult has three states that render differently:
  successful: strategy is not None, articles non-empty → full report section
  empty:      strategy is None, articles empty, error None → "No articles found"
  error:      error is not None → error message shown instead of strategy

Each state gets at least one test, plus a combined test to verify the renderer
handles a mixed list of states correctly.

TESTING XSS ESCAPING
----------------------
This is the most important security test in the suite. Article titles come from
RSS feeds we don't control — anyone who can publish an RSS feed could inject
<script> tags into their article title.

Jinja2's autoescape=True converts < to &lt; and > to &gt; automatically.
The test verifies that "<script>" does NOT appear in the rendered HTML, and
"&lt;script&gt;" DOES appear (the escaped version).

We test on the topic summaries page (ai_summaries.html) rather than index.html
because that's where article.title is rendered directly. The index page shows
strategy bullets (our own generated content, not raw feed content).

PATTERN: tmp_path FIXTURE
--------------------------
tmp_path is a pytest built-in that provides a fresh temporary directory for
each test. render_report writes its output there, and we read the files back
to verify content. tmp_path is automatically cleaned up after each test.

PATTERN: FIXTURE COMPOSITION IN TEST FILES
-------------------------------------------
Local fixtures (successful_result, error_result, empty_result) are defined
in this file because they're specific to renderer tests. They compose fixtures
from conftest.py (sample_topic_config, sample_article_summary, sample_strategy)
to avoid duplicating data setup.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest
from strategic_reports.daily.config.featured_reports import FeaturedReport
from strategic_reports.daily.core.db_status import DbStatusReport, RunGap, RunHealth
from strategic_reports.daily.core.models import (
    ArticleSummary,
    BulletDiff,
    CrossTopicSynthesis,
    StrategicInsight,
    TokenUsage,
    TopicConfig,
    TopicResult,
)
from strategic_reports.daily.core.renderer import (
    _dedupe_bidirectional_lag_zero,
    _select_for_featured,
    render_db_status,
    render_report,
)
from strategic_reports.daily.core.systems_signals import LaggedCorrelation


def _correlation(
    subject_a: str, subject_b: str, lag: int = 0, correlation: float = 0.9, q_value: float = 0.02
) -> LaggedCorrelation:
    return LaggedCorrelation(
        subject_a=subject_a,
        subject_b=subject_b,
        lag=lag,
        correlation=correlation,
        n=12,
        p_value=0.001,
        q_value=q_value,
    )


@pytest.fixture
def successful_result(
    sample_topic_config: TopicConfig,
    sample_article_summary: ArticleSummary,
    sample_strategy: StrategicInsight,
) -> TopicResult:
    """A TopicResult with articles and a completed strategy — the 'success' state."""
    return TopicResult(
        config=sample_topic_config,
        articles=[sample_article_summary],
        strategy=sample_strategy,
        token_usage=TokenUsage(total_tokens=1200),
    )


@pytest.fixture
def error_result(tmp_path: Path) -> TopicResult:
    """A TopicResult where ingestion failed — the 'error' state."""
    cfg = TopicConfig(slug="feeds_biotech", title="Biotechnology", feeds_file=tmp_path / "x.json")
    return TopicResult(config=cfg, error="Feed file not found")


@pytest.fixture
def empty_result(tmp_path: Path) -> TopicResult:
    """A TopicResult where no recent articles were found — the 'empty' state."""
    cfg = TopicConfig(slug="feeds_defense", title="Defense", feeds_file=tmp_path / "y.json")
    return TopicResult(config=cfg)


class TestReportJson:
    """report.json — index.html's content as data."""

    def _load(self, output_dir: Path) -> dict[str, Any]:
        data: dict[str, Any] = json.loads((output_dir / "report.json").read_text("utf-8"))
        return data

    def test_top_level_fields(self, tmp_path: Path, successful_result: TopicResult) -> None:
        render_report(
            [successful_result],
            output_dir=tmp_path,
            hours_cutoff=48,
            overview=CrossTopicSynthesis(bullets=["X 1.", "X 2.", "X 3."]),
            run_id="run-123",
        )
        data = self._load(tmp_path)
        assert set(data) == {
            "schema_version", "run_id", "generated_at", "hours_cutoff", "title",
            "disclaimer", "total_tokens", "strategic_overview", "topics",
        }
        assert data["schema_version"] == 1
        assert data["run_id"] == "run-123"
        assert data["hours_cutoff"] == 48
        assert data["total_tokens"] == 1200
        assert data["strategic_overview"] == {
            "bullets": ["X 1.", "X 2.", "X 3."],
            "bullet_sources": [],
        }

    def test_topic_states_keyed_by_anchor_id_in_report_order(
        self,
        tmp_path: Path,
        successful_result: TopicResult,
        error_result: TopicResult,
        empty_result: TopicResult,
    ) -> None:
        render_report([error_result, successful_result, empty_result], output_dir=tmp_path)
        topics = self._load(tmp_path)["topics"]
        ids = [
            r.config.slug.removeprefix("feeds_")
            for r in (error_result, successful_result, empty_result)
        ]
        assert list(topics) == ids
        error, ok, empty = (topics[i] for i in ids)

        assert successful_result.strategy is not None
        assert ok["status"] == "ok"
        assert ok["bullets"] == successful_result.strategy.bullets
        assert ok["urgency_score"] == successful_result.strategy.urgency_score
        assert ok["article_count"] == 1
        assert ok["summaries_page"] == f"{ids[1]}_summaries.html"
        assert (tmp_path / ok["summaries_page"]).exists()
        article = successful_result.articles[0]
        assert ok["articles"] == [
            {
                "title": article.title,
                "link": article.link,
                "publish_date": article.publish_date,
                "summary": article.summary,
                "tags": sorted(article.tags),
            }
        ]

        assert error["status"] == "error"
        assert error["error"] == "Feed file not found"
        assert empty["status"] == "no_articles"
        for topic in (error, empty):
            assert topic["bullets"] == []
            assert topic["urgency_score"] is None
            assert topic["changes"] is None
            assert topic["summaries_page"] is None
            assert topic["articles"] == []

    def test_changes_null_without_a_diff_and_lists_with_one(
        self, tmp_path: Path, successful_result: TopicResult
    ) -> None:
        topic_id = successful_result.config.slug.removeprefix("feeds_")
        render_report([successful_result], output_dir=tmp_path)
        assert self._load(tmp_path)["topics"][topic_id]["changes"] is None

        diffs = {successful_result.config.title: BulletDiff(new=["N."])}
        render_report([successful_result], output_dir=tmp_path, diffs=diffs)
        assert self._load(tmp_path)["topics"][topic_id]["changes"] == {
            "new": ["N."], "continued": [], "dropped": [],
        }

    def test_unknown_values_are_null(
        self, tmp_path: Path, successful_result: TopicResult
    ) -> None:
        render_report([successful_result], output_dir=tmp_path, token_usage_known=False)
        data = self._load(tmp_path)
        assert data["total_tokens"] is None
        assert data["strategic_overview"] is None

    def test_disclaimer_matches_index_html(
        self, tmp_path: Path, successful_result: TopicResult
    ) -> None:
        render_report([successful_result], output_dir=tmp_path)
        html = (tmp_path / "index.html").read_text()
        text = " ".join(re.sub(r"<[^>]+>", " ", html).split())
        assert self._load(tmp_path)["disclaimer"] in text


class TestIndexPage:
    """Tests for index.html — the main strategic report page."""

    def test_index_html_created(self, tmp_path: Path, successful_result: TopicResult) -> None:
        """index.html must always be created, regardless of topic states."""
        render_report([successful_result], output_dir=tmp_path)
        assert (tmp_path / "index.html").exists()

    def test_contains_topic_title(self, tmp_path: Path, successful_result: TopicResult) -> None:
        """The topic title must appear so the reader can identify each section."""
        render_report([successful_result], output_dir=tmp_path)
        html = (tmp_path / "index.html").read_text()
        assert "Artificial Intelligence" in html

    def test_contains_strategy_bullets(
        self, tmp_path: Path, successful_result: TopicResult
    ) -> None:
        """All strategy bullet points must appear in the index page."""
        render_report([successful_result], output_dir=tmp_path)
        html = (tmp_path / "index.html").read_text()
        # Verify every bullet from the strategy fixture appears in the HTML.
        assert successful_result.strategy is not None  # guaranteed by the fixture
        for bullet in successful_result.strategy.bullets:
            assert bullet in html

    def test_contains_source_link(self, tmp_path: Path, successful_result: TopicResult) -> None:
        """
        The index page should link to the per-topic summaries page.
        slug "feeds_ai" → file "ai_summaries.html" (removeprefix("feeds_")).
        """
        render_report([successful_result], output_dir=tmp_path)
        html = (tmp_path / "index.html").read_text()
        assert "ai_summaries.html" in html

    def test_error_state_shown(self, tmp_path: Path, error_result: TopicResult) -> None:
        """Error topics must show the error message (not crash silently)."""
        render_report([error_result], output_dir=tmp_path)
        html = (tmp_path / "index.html").read_text()
        assert "Feed file not found" in html
        assert "Biotechnology" in html

    def test_empty_state_shown(self, tmp_path: Path, empty_result: TopicResult) -> None:
        """Empty topics must show a 'no articles' message (not crash silently)."""
        render_report([empty_result], output_dir=tmp_path)
        html = (tmp_path / "index.html").read_text()
        assert "Defense" in html
        assert "No articles found" in html

    def test_token_count_in_footer(self, tmp_path: Path, successful_result: TopicResult) -> None:
        """Token usage (1200) should appear somewhere on the index page."""
        render_report([successful_result], output_dir=tmp_path)
        html = (tmp_path / "index.html").read_text()
        assert "1200" in html

    def test_all_three_states_together(
        self,
        tmp_path: Path,
        successful_result: TopicResult,
        error_result: TopicResult,
        empty_result: TopicResult,
    ) -> None:
        """
        Renderer must handle a mixed list of result states in one call.
        All three topic titles should appear in the single index.html file.
        """
        render_report([successful_result, error_result, empty_result], output_dir=tmp_path)
        html = (tmp_path / "index.html").read_text()
        assert "Artificial Intelligence" in html
        assert "Biotechnology" in html
        assert "Defense" in html

    def test_xss_escaping_in_title(self, tmp_path: Path, sample_topic_config: TopicConfig) -> None:
        """
        SECURITY TEST: article titles from RSS feeds must be HTML-escaped.

        Jinja2's autoescape=True converts special HTML characters automatically:
          < → &lt;
          > → &gt;
          & → &amp;
          " → &#34;

        If autoescape were False (the dangerous default in some Jinja2 setups),
        the raw <script> tag would be injected into the HTML and execute in browsers.

        We test the topic summaries page because that's where article.title is
        rendered — it comes directly from the RSS feed content.
        """
        malicious = ArticleSummary(
            title='<script>alert("xss")</script>',
            link="https://example.com",
            publish_date="2026-06-27",
            summary=["A.", "B.", "C."],
            tags=["a", "b", "c", "d", "e"],
        )
        result = TopicResult(
            config=sample_topic_config,
            articles=[malicious],
            strategy=StrategicInsight(
                bullets=["Insight 1.", "Insight 2.", "Insight 3."], urgency_score=0.4
            ),
        )
        render_report([result], output_dir=tmp_path)
        topic_html = (tmp_path / "ai_summaries.html").read_text()
        # The raw tag must NOT appear (that would be a XSS vulnerability).
        assert "<script>" not in topic_html
        # The escaped version MUST appear (that's what Jinja2 should produce).
        assert "&lt;script&gt;" in topic_html

    def test_output_dir_created_if_missing(self, tmp_path: Path) -> None:
        """
        render_report should create the output directory if it doesn't exist.
        mkdir(parents=True, exist_ok=True) handles nested missing directories.
        """
        nested = tmp_path / "deep" / "nested" / "output"
        # Note: nested doesn't exist yet — render_report must create it.
        result = TopicResult(
            config=TopicConfig(slug="feeds_ai", title="AI", feeds_file=tmp_path / "x.json")
        )
        render_report([result], output_dir=nested)
        assert (nested / "index.html").exists()


class TestTopicSummaryPage:
    """Tests for {topic}_summaries.html pages — per-topic article detail pages."""

    def test_summaries_file_created(self, tmp_path: Path, successful_result: TopicResult) -> None:
        """feeds_ai slug → ai_summaries.html (after removeprefix("feeds_"))."""
        render_report([successful_result], output_dir=tmp_path)
        assert (tmp_path / "ai_summaries.html").exists()

    def test_no_summaries_file_for_empty_topic(
        self, tmp_path: Path, empty_result: TopicResult
    ) -> None:
        """
        Topics with no articles should NOT produce a summaries file.
        There's nothing to link to, so the file shouldn't exist.
        """
        render_report([empty_result], output_dir=tmp_path)
        assert not (tmp_path / "defense_summaries.html").exists()

    def test_no_summaries_file_for_error_topic(
        self, tmp_path: Path, error_result: TopicResult
    ) -> None:
        """Topics with errors also don't get a summaries file."""
        render_report([error_result], output_dir=tmp_path)
        assert not (tmp_path / "biotech_summaries.html").exists()

    def test_contains_article_title(self, tmp_path: Path, successful_result: TopicResult) -> None:
        """The article title from the fixture must appear in the summaries page."""
        render_report([successful_result], output_dir=tmp_path)
        html = (tmp_path / "ai_summaries.html").read_text()
        assert "LLMs Keep Improving" in html

    def test_contains_article_link(self, tmp_path: Path, successful_result: TopicResult) -> None:
        """The article URL must appear as a link in the summaries page."""
        render_report([successful_result], output_dir=tmp_path)
        html = (tmp_path / "ai_summaries.html").read_text()
        assert "example.com/llms" in html

    def test_contains_sorted_tags(self, tmp_path: Path, successful_result: TopicResult) -> None:
        """At least one tag from the fixture should appear in the summaries page."""
        render_report([successful_result], output_dir=tmp_path)
        html = (tmp_path / "ai_summaries.html").read_text()
        assert "artificial intelligence" in html

    def test_back_link_to_index(self, tmp_path: Path, successful_result: TopicResult) -> None:
        """The summaries page should have a link back to index.html for navigation."""
        render_report([successful_result], output_dir=tmp_path)
        html = (tmp_path / "ai_summaries.html").read_text()
        assert "index.html" in html

    def test_jsonld_article_markup(self, tmp_path: Path, successful_result: TopicResult) -> None:
        """
        SECURITY/STRUCTURED-DATA TEST: each article gets a schema:Article
        JSON-LD entry with the same headline/url/datePublished fields
        rdf_export.py maps onto schema:Article.
        """
        render_report([successful_result], output_dir=tmp_path)
        html = (tmp_path / "ai_summaries.html").read_text()

        marker = '<script type="application/ld+json">'
        start = html.index(marker) + len(marker)
        end = html.index("</script>", start)
        payload = json.loads(html[start:end])

        assert len(payload) == 1
        entry = payload[0]
        assert entry["@type"] == "Article"
        assert entry["headline"] == "LLMs Keep Improving"
        assert entry["url"] == "https://example.com/llms"
        assert entry["datePublished"] == "2026-06-27T09:00:00"

    def test_jsonld_xss_escaping(self, tmp_path: Path, sample_topic_config: TopicConfig) -> None:
        """
        A malicious article title containing "</script>" must not be able to
        break out of the JSON-LD <script> block — it should appear as an
        escaped \\u003c...\\u003e sequence inside the JSON string instead.
        """
        malicious = ArticleSummary(
            title="</script><script>alert(1)</script>",
            link="https://example.com",
            publish_date="2026-06-27",
            summary=["A.", "B.", "C."],
            tags=["a", "b", "c", "d", "e"],
        )
        result = TopicResult(
            config=sample_topic_config,
            articles=[malicious],
            strategy=StrategicInsight(
                bullets=["Insight 1.", "Insight 2.", "Insight 3."], urgency_score=0.4
            ),
        )
        render_report([result], output_dir=tmp_path)
        html = (tmp_path / "ai_summaries.html").read_text()

        assert "<script>alert(1)</script>" not in html
        assert "\\u003cscript\\u003ealert(1)\\u003c/script\\u003e" in html

    def test_slug_strip_prefix(self, tmp_path: Path) -> None:
        """
        Verify the slug → filename mapping works for multi-word slugs.
        feeds_data_science → data_science_summaries.html

        This tests the str.removeprefix("feeds_") call in renderer.py.
        """
        feeds_file = tmp_path / "feeds_data_science.json"
        feeds_file.write_text('{"feeds": []}')
        result = TopicResult(
            config=TopicConfig(
                slug="feeds_data_science",
                title="Data Science",
                feeds_file=feeds_file,
            ),
            articles=[
                ArticleSummary(
                    title="Data Trends",
                    link="https://x.com",
                    publish_date="2026-06-27",
                    summary=["A.", "B.", "C."],
                    tags=["a", "b", "c", "d", "e"],
                )
            ],
            strategy=StrategicInsight(bullets=["X.", "Y.", "Z."], urgency_score=0.4),
        )
        render_report([result], output_dir=tmp_path)
        assert (tmp_path / "data_science_summaries.html").exists()


class TestDedupeBidirectionalLagZero:
    """Tests for renderer._dedupe_bidirectional_lag_zero (display-only, not systems_signals.py)."""

    def test_lag_zero_mirror_pair_collapses_to_one(self) -> None:
        a_to_b = _correlation("Energy", "Forex", lag=0)
        b_to_a = _correlation("Forex", "Energy", lag=0)
        assert _dedupe_bidirectional_lag_zero([a_to_b, b_to_a]) == [a_to_b]

    def test_lag_greater_than_zero_keeps_both_directions(self) -> None:
        a_to_b = _correlation("Energy", "Forex", lag=1)
        b_to_a = _correlation("Forex", "Energy", lag=1)
        assert _dedupe_bidirectional_lag_zero([a_to_b, b_to_a]) == [a_to_b, b_to_a]

    def test_unrelated_pairs_all_kept(self) -> None:
        c1 = _correlation("Energy", "Forex", lag=0)
        c2 = _correlation("Defense", "Genomics", lag=0)
        assert _dedupe_bidirectional_lag_zero([c1, c2]) == [c1, c2]

    def test_empty_list(self) -> None:
        assert _dedupe_bidirectional_lag_zero([]) == []


class TestSystemsSignalsJson:
    """Tests for systems_signals.json, which replaced index.html's Systems Signals section."""

    def _load(self, tmp_path: Path) -> dict[str, Any]:
        data: dict[str, Any] = json.loads((tmp_path / "systems_signals.json").read_text())
        return data

    def test_written_with_ok_status_when_no_signals(
        self, tmp_path: Path, successful_result: TopicResult
    ) -> None:
        render_report([successful_result], output_dir=tmp_path, run_id="run-123")
        data = self._load(tmp_path)
        assert data["status"] == "ok"
        assert data["error"] is None
        assert data["run_id"] == "run-123"
        assert data["topic_signals"] == []
        assert data["tag_signals"] == []
        assert data["generated_at"]

    def test_failed_status_records_error(
        self, tmp_path: Path, successful_result: TopicResult
    ) -> None:
        render_report(
            [successful_result],
            output_dir=tmp_path,
            systems_signals_error="RuntimeError('db down')",
        )
        data = self._load(tmp_path)
        assert data["status"] == "failed"
        assert data["error"] == "RuntimeError('db down')"
        assert data["topic_signals"] == []

    def test_signals_serialized_with_all_fields(
        self, tmp_path: Path, successful_result: TopicResult
    ) -> None:
        topic = _correlation("Energy", "Forex", lag=0, correlation=0.92, q_value=0.002)
        tag = _correlation("derivatives", "market", lag=1, correlation=0.99, q_value=0.01)
        render_report(
            [successful_result], output_dir=tmp_path, topic_signals=[topic], tag_signals=[tag]
        )
        data = self._load(tmp_path)
        assert data["topic_signals"] == [
            {
                "subject_a": "Energy",
                "subject_b": "Forex",
                "lag": 0,
                "correlation": 0.92,
                "n": 12,
                "p_value": 0.001,
                "q_value": 0.002,
            }
        ]
        assert data["tag_signals"][0]["subject_a"] == "derivatives"
        assert data["tag_signals"][0]["lag"] == 1

    def test_bidirectional_lag_zero_pair_written_once(
        self, tmp_path: Path, successful_result: TopicResult
    ) -> None:
        render_report(
            [successful_result],
            output_dir=tmp_path,
            topic_signals=[
                _correlation("Energy", "Forex", lag=0),
                _correlation("Forex", "Energy", lag=0),
            ],
        )
        assert len(self._load(tmp_path)["topic_signals"]) == 1

    def test_section_no_longer_in_index_html(
        self, tmp_path: Path, successful_result: TopicResult
    ) -> None:
        render_report(
            [successful_result],
            output_dir=tmp_path,
            topic_signals=[_correlation("Energy", "Forex")],
        )
        html = (tmp_path / "index.html").read_text()
        assert "Systems Signals" not in html
        assert "systems-signals" not in html


class TestRenderDbStatus:
    """
    render_db_status() is a pure function over a DbStatusReport -- no
    database needed, unlike db_status.py's own tests (load_db_status).
    """

    def test_writes_html_file_with_summary_fields(self, tmp_path: Path) -> None:
        report = DbStatusReport(
            total_runs=3,
            first_run_at="2026-08-01T00:00:00+00:00",
            last_run_at="2026-08-26T00:00:00+00:00",
            stale=False,
            stale_after_hours=36.0,
            gaps=[],
            runs=[
                RunHealth(
                    run_id="run-3",
                    created_at="2026-08-26T00:00:00+00:00",
                    article_count=10,
                    table_rows={"articles": 10},
                    flags=[],
                ),
            ],
        )
        output_path = tmp_path / "status.html"

        render_db_status(report, output_path)

        html = output_path.read_text()
        assert "Total runs" in html
        assert ">3<" in html
        assert "run-3" in html

    def test_creates_missing_parent_directories(self, tmp_path: Path) -> None:
        report = DbStatusReport(
            total_runs=0,
            first_run_at=None,
            last_run_at=None,
            stale=False,
            stale_after_hours=36.0,
            gaps=[],
            runs=[],
        )
        output_path = tmp_path / "nested" / "dir" / "status.html"

        render_db_status(report, output_path)

        assert output_path.exists()

    def test_flags_a_run_with_anomalies(self, tmp_path: Path) -> None:
        report = DbStatusReport(
            total_runs=1,
            first_run_at="2026-08-26T00:00:00+00:00",
            last_run_at="2026-08-26T00:00:00+00:00",
            stale=False,
            stale_after_hours=36.0,
            gaps=[],
            runs=[
                RunHealth(
                    run_id="run-1",
                    created_at="2026-08-26T00:00:00+00:00",
                    article_count=5,
                    table_rows={"articles": 0},
                    flags=["empty_articles"],
                ),
            ],
        )
        output_path = tmp_path / "status.html"

        render_db_status(report, output_path)

        html = output_path.read_text()
        assert "empty_articles" in html
        assert 'class="flagged"' in html

    def test_shows_stale_warning_and_gaps(self, tmp_path: Path) -> None:
        report = DbStatusReport(
            total_runs=2,
            first_run_at="2026-08-01T00:00:00+00:00",
            last_run_at="2026-08-01T00:00:00+00:00",
            stale=True,
            stale_after_hours=36.0,
            gaps=[RunGap(after_run_id="run-1", before_run_id="run-2", hours=48.0)],
            runs=[],
        )
        output_path = tmp_path / "status.html"

        render_db_status(report, output_path)

        html = output_path.read_text()
        assert "pipeline may be stalled" in html
        assert "48.0h between run-1 and run-2" in html

    def test_xss_escaping_in_run_id(self, tmp_path: Path) -> None:
        """run_id is a generated_run_id UUID-shaped string, but treat it as untrusted anyway."""
        report = DbStatusReport(
            total_runs=1,
            first_run_at="2026-08-26T00:00:00+00:00",
            last_run_at="2026-08-26T00:00:00+00:00",
            stale=False,
            stale_after_hours=36.0,
            gaps=[],
            runs=[
                RunHealth(
                    run_id="<script>alert(1)</script>",
                    created_at="2026-08-26T00:00:00+00:00",
                    article_count=1,
                    table_rows={},
                    flags=[],
                ),
            ],
        )
        output_path = tmp_path / "status.html"

        render_db_status(report, output_path)

        html = output_path.read_text()
        assert "<script>alert(1)</script>" not in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def _topic(tmp_path: Path, slug: str, title: str) -> TopicResult:
    return TopicResult(
        config=TopicConfig(slug=slug, title=title, feeds_file=tmp_path / f"{slug}.json"),
        strategy=StrategicInsight(
            bullets=[f"{title} one.", f"{title} two.", f"{title} three."], urgency_score=0.3
        ),
    )


class TestFeaturedReports:
    """
    Featured reports re-order the same results to lead with one topic, with
    the cross-topic overview last. Written next to index.html.
    """

    RETAIL_FIRST = FeaturedReport(
        filename="retail-report.html",
        heading="Retail Report",
        page_title="Retail Report",
        featured_topics=("feeds_retail",),
        related_topics=("feeds_economics",),
    )

    @pytest.fixture
    def results(self, tmp_path: Path) -> list[TopicResult]:
        return [
            _topic(tmp_path, "feeds_ai", "Artificial Intelligence"),
            _topic(tmp_path, "feeds_economics", "Economics"),
            _topic(tmp_path, "feeds_defense", "Defense"),
            _topic(tmp_path, "feeds_retail", "Retail"),
        ]

    @pytest.fixture
    def overview(self) -> CrossTopicSynthesis:
        return CrossTopicSynthesis(bullets=["Cross A.", "Cross B.", "Cross C."])

    def test_only_listed_topics_in_listed_order(self, results: list[TopicResult]) -> None:
        selected = _select_for_featured(results, ("feeds_retail", "feeds_economics"))
        assert [r.config.slug for r in selected] == ["feeds_retail", "feeds_economics"]

    def test_skips_unknown_slug(self, results: list[TopicResult]) -> None:
        selected = _select_for_featured(results, ("feeds_nonexistent", "feeds_retail"))
        assert [r.config.slug for r in selected] == ["feeds_retail"]

    def test_file_written_with_hyphenated_name(
        self, tmp_path: Path, results: list[TopicResult]
    ) -> None:
        out = tmp_path / "out"
        render_report(results, output_dir=out, featured_reports=[self.RETAIL_FIRST])
        assert (out / "retail-report.html").exists()
        assert (out / "index.html").exists()

    def test_sections_in_featured_order_with_overview_last(
        self, tmp_path: Path, results: list[TopicResult], overview: CrossTopicSynthesis
    ) -> None:
        out = tmp_path / "out"
        render_report(
            results, output_dir=out, overview=overview, featured_reports=[self.RETAIL_FIRST]
        )
        html = (out / "retail-report.html").read_text()
        assert html.index('<section id="retail"') < html.index('<section id="economics"')
        # No Strategic Overview on featured reports -- body or TOC.
        assert "strategic-overview" not in html
        assert "Cross A." not in html
        # Unlisted topics are left out entirely -- sections and TOC alike.
        assert '<section id="ai"' not in html
        assert '<section id="defense"' not in html
        assert 'href="#ai"' not in html
        assert "Artificial Intelligence" not in html
        assert "<h1>Retail Report" in html
        assert '<section id="retail" class="featured">' in html
        # No link back to the main report; links the RDF export and a contact
        # mailto instead.
        assert 'href="index.html"' not in html
        assert 'href="knowledge_graph.ttl"' in html
        assert '<a href="mailto:emw314159@gmail.com">emw314159@gmail.com</a>' in html

    def test_index_unchanged_order_and_links_to_featured(
        self, tmp_path: Path, results: list[TopicResult], overview: CrossTopicSynthesis
    ) -> None:
        out = tmp_path / "out"
        render_report(
            results, output_dir=out, overview=overview, featured_reports=[self.RETAIL_FIRST]
        )
        html = (out / "index.html").read_text()
        assert html.index('id="strategic-overview"') < html.index('<section id="ai"')
        assert html.index('<section id="ai"') < html.index('<section id="retail"')
        assert 'href="retail-report.html"' in html
        assert 'class="featured"' not in html

    def test_no_featured_reports_writes_none(
        self, tmp_path: Path, results: list[TopicResult]
    ) -> None:
        out = tmp_path / "out"
        render_report(results, output_dir=out, featured_reports=[])
        assert not list(out.glob("*-report.html"))
        assert "Featured Reports" not in (out / "index.html").read_text()

    def test_default_config_renders_every_configured_report(
        self, tmp_path: Path, results: list[TopicResult]
    ) -> None:
        # Reads filenames from the live config rather than hard-coding one, so
        # renaming a report in featured_reports.py can't break this test.
        from strategic_reports.daily.config.featured_reports import featured_reports

        out = tmp_path / "out"
        render_report(results, output_dir=out)
        assert featured_reports
        for report in featured_reports:
            assert (out / report.filename).exists(), report.filename

    def test_featured_then_graph_then_related_in_toc_and_body(
        self, tmp_path: Path, overview: CrossTopicSynthesis
    ) -> None:
        report = FeaturedReport(
            filename="retail-report.html",
            heading="Retail Report",
            page_title="Retail Report",
            featured_topics=("feeds_retail", "feeds_fashion"),
            related_topics=("feeds_economics", "feeds_ai"),
        )
        results = [
            _topic(tmp_path, "feeds_ai", "Artificial Intelligence"),
            _topic(tmp_path, "feeds_economics", "Economics"),
            _topic(tmp_path, "feeds_fashion", "Fashion"),
            _topic(tmp_path, "feeds_retail", "Retail"),
        ]
        out = tmp_path / "out"
        render_report(results, output_dir=out, overview=overview, featured_reports=[report])
        html = (out / "retail-report.html").read_text()

        toc = html[html.index('<nav class="toc">'):html.index("</nav>")]
        toc_order = [
            toc.index("Featured Topics"),
            toc.index('href="#retail"'),
            toc.index('href="#fashion"'),
            toc.index('href="#tag-network"'),
            toc.index("Related Topics"),
            toc.index('href="#economics"'),
            toc.index('href="#ai"'),
        ]
        assert "Strategic Overview" not in toc
        assert toc_order == sorted(toc_order)

        body_order = [
            html.index('<section id="retail"'),
            html.index('<section id="fashion"'),
            html.index('<section id="tag-network"'),
            html.index('<section id="economics"'),
            html.index('<section id="ai"'),
        ]
        assert "strategic-overview" not in html
        assert body_order == sorted(body_order)

        # Every featured topic is highlighted; related topics aren't.
        assert '<section id="retail" class="featured">' in html
        assert '<section id="fashion" class="featured">' in html
        assert '<section id="economics">' in html
        assert '<section id="ai">' in html

        # Contact line sits in the header, above the TOC, not in the footer.
        mailto = html.index('<a href="mailto:emw314159@gmail.com">')
        assert html.index("Questions? Comments?") < mailto < html.index('<nav class="toc">')
        assert html.count("Questions? Comments?") == 1

    def test_token_total_counts_only_report_topics(self, tmp_path: Path) -> None:
        def with_tokens(slug: str, title: str, tokens: int) -> TopicResult:
            r = _topic(tmp_path, slug, title)
            return r.model_copy(update={"token_usage": TokenUsage(total_tokens=tokens)})

        report = FeaturedReport(
            filename="retail-report.html", heading="Retail", page_title="Retail",
            featured_topics=("feeds_retail",),
            related_topics=("feeds_economics",),
        )
        results = [
            with_tokens("feeds_ai", "Artificial Intelligence", 5000),  # not in the report
            with_tokens("feeds_retail", "Retail", 300),
            with_tokens("feeds_economics", "Economics", 200),
        ]
        out = tmp_path / "out"
        render_report(results, output_dir=out, featured_reports=[report])
        assert "Total tokens used: 500<" in (out / "retail-report.html").read_text()
        # index.html still reports the whole run.
        assert "Total tokens used: 5500<" in (out / "index.html").read_text()

    def test_filename_heading_and_page_title_are_independent(
        self, tmp_path: Path, results: list[TopicResult]
    ) -> None:
        report = FeaturedReport(
            filename="custom-name.html",
            heading="The Big Heading",
            page_title="Short Tab Title",
            featured_topics=("feeds_retail",),
        )
        out = tmp_path / "out"
        render_report(results, output_dir=out, featured_reports=[report])

        html = (out / "custom-name.html").read_text()  # exact filename, nothing appended
        assert not list(out.glob("*-report.html"))
        assert "<title>Short Tab Title — " in html
        assert "<h1>The Big Heading — " in html
        assert "<title>The Big Heading" not in html and "<h1>Short Tab Title" not in html
        # index.html links to the exact filename, labelled with the heading.
        index = (out / "index.html").read_text()
        assert '<a href="custom-name.html">The Big Heading</a>' in index

    def test_report_without_related_topics_omits_that_toc_part(
        self, tmp_path: Path, results: list[TopicResult]
    ) -> None:
        report = FeaturedReport(
            filename="solo-report.html", heading="Solo", page_title="Solo",
            featured_topics=("feeds_retail",),
        )
        out = tmp_path / "out"
        render_report(results, output_dir=out, featured_reports=[report])
        html = (out / "solo-report.html").read_text()
        assert "Featured Topics" in html
        assert "Related Topics" not in html


class TestRenderFromDbHooks:
    """generated_at / write_systems_signals exist for `render-from-db`."""

    def test_generated_at_sets_report_date(
        self, tmp_path: Path, successful_result: TopicResult
    ) -> None:
        from datetime import UTC, datetime

        stamp = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
        render_report([successful_result], output_dir=tmp_path, generated_at=stamp)
        local_date = str(stamp.astimezone().date())
        assert f"Strategic Review — {local_date}" in (tmp_path / "index.html").read_text()

    def test_write_systems_signals_false_skips_file(
        self, tmp_path: Path, successful_result: TopicResult
    ) -> None:
        render_report([successful_result], output_dir=tmp_path, write_systems_signals=False)
        assert not (tmp_path / "systems_signals.json").exists()
        assert (tmp_path / "index.html").exists()


class TestFeaturedReportTagGraph:
    """Inline tag network in each featured report, over that report's topics only."""

    REPORT = FeaturedReport(
        filename="retail-report.html",
        heading="Retail Report",
        page_title="Retail Report",
        featured_topics=("feeds_retail",),
        related_topics=("feeds_economics",),
    )

    @staticmethod
    def _with_articles(slug: str, title: str, tags: list[str]) -> TopicResult:
        return TopicResult(
            config=TopicConfig(slug=slug, title=title, feeds_file=Path(f"{slug}.json")),
            articles=[
                ArticleSummary(
                    title=f"{title} {i}", link=f"https://x.com/{slug}/{i}",
                    publish_date="2026-11-11", summary=["A.", "B.", "C."], tags=tags,
                )
                for i in range(3)
            ],
            strategy=StrategicInsight(bullets=["X.", "Y.", "Z."], urgency_score=0.4),
        )

    def _render(self, tmp_path: Path, results: list[TopicResult]) -> str:
        out = tmp_path / "out"
        render_report(
            results,
            output_dir=out,
            overview=CrossTopicSynthesis(bullets=["C1.", "C2.", "C3."]),
            featured_reports=[self.REPORT],
        )
        return (out / "retail-report.html").read_text()

    def test_graph_between_featured_and_related_with_only_report_tags(
        self, tmp_path: Path
    ) -> None:
        html = self._render(tmp_path, [
            self._with_articles("feeds_ai", "Artificial Intelligence",
                                ["llm", "gpu", "agents", "inference", "chips"]),
            self._with_articles("feeds_retail", "Retail",
                                ["stores", "shoppers", "pricing", "loyalty", "holiday"]),
            self._with_articles("feeds_economics", "Economics",
                                ["pricing", "inflation", "rates", "labor", "gdp"]),
        ])
        # Featured (Retail) -> graph -> related (Economics); no overview.
        assert (
            html.index('<section id="retail"')
            < html.index('<section id="tag-network"')
            < html.index('<section id="economics"')
        )
        assert "strategic-overview" not in html
        assert 'href="#tag-network"' in html
        assert "mountTagGraph(" in html and "topicToggle: true" in html
        # Featured reports open fitted to the panel (the standalone
        # tag_graph.html doesn't opt in -- see TestWriteTagGraphHtml).
        assert "fitToView: true" in html
        # Opens at a readable zoom (readableView), with a taller panel than
        # the shared 560px default.
        assert "readableView(0)" in html
        assert "#tag-graph-root .tg-canvas { height: 700px; }" in html
        assert '"topic_order": ["Retail", "Economics"]' in html
        assert '"id": "pricing"' in html
        assert '"id": "llm"' not in html  # AI isn't in this report

    def test_per_report_thresholds_prune_graph_and_set_sliders(self, tmp_path: Path) -> None:
        # One article each: every tag has count 1 and every pair weight 1, so
        # the default 2/3 thresholds draw nothing while 1/1 draws them all.
        def one_article(slug: str, title: str, tags: list[str]) -> TopicResult:
            r = self._with_articles(slug, title, tags)
            return r.model_copy(update={"articles": r.articles[:1]})

        retail_tags = ["stores", "shoppers", "pricing", "loyalty", "holiday"]
        econ_tags = ["pricing", "inflation", "rates", "labor", "wages"]
        results = [
            one_article("feeds_retail", "Retail", retail_tags),
            one_article("feeds_economics", "Economics", econ_tags),
        ]
        out = tmp_path / "out"
        loose = FeaturedReport(
            filename="loose-report.html", heading="Loose", page_title="Loose",
            featured_topics=("feeds_retail",),
            related_topics=("feeds_economics",), min_co_occurrences=1, min_article_count=1,
        )
        default = FeaturedReport(
            filename="default-report.html", heading="Default", page_title="Default",
            featured_topics=("feeds_retail",),
            related_topics=("feeds_economics",),
        )
        render_report(results, output_dir=out, featured_reports=[loose, default])

        loose_html = (out / "loose-report.html").read_text()
        assert '"min_count": 1' in loose_html and '"min_weight": 1' in loose_html
        assert '"id": "inflation"' in loose_html and "mountTagGraph(" in loose_html

        default_html = (out / "default-report.html").read_text()
        assert "Not enough tag co-occurrence" in default_html
        assert "mountTagGraph(" not in default_html

    def test_tag_text_cannot_break_out_of_script(self, tmp_path: Path) -> None:
        evil = "</script><script>alert(1)</script>"
        html = self._render(tmp_path, [
            self._with_articles("feeds_retail", "Retail", [evil, "a", "b", "c", "d"]),
        ])
        assert evil not in html
        assert "\\u003c/script\\u003e" in html

    def test_no_cooccurrence_shows_note_and_no_viewer(self, tmp_path: Path) -> None:
        out = tmp_path / "out"
        render_report(
            [_topic(tmp_path, "feeds_retail", "Retail")],
            output_dir=out,
            featured_reports=[self.REPORT],
        )
        html = (out / "retail-report.html").read_text()
        assert "Not enough tag co-occurrence" in html
        assert "mountTagGraph(" not in html
