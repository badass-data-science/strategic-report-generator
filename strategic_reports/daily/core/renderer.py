"""
HTML rendering layer — converts pipeline results into HTML files.

Uses Jinja2 templates instead of string concatenation. The old pipeline's
report_inator.py built HTML by doing things like:
    report += '## ' + title + '\\n'
    report += '\\n\\n'.join(lines) + '\\n'

Problems with that approach:
  1. Hard to read — the HTML structure is buried inside Python string operations.
  2. No XSS protection — user-supplied content (article titles from RSS feeds)
     is inserted as raw strings, allowing script injection.
  3. No separation of concerns — formatting logic mixed with data logic.

Jinja2 templates solve all three:
  1. The template IS the HTML — you can open it in an editor and see the layout.
  2. autoescape=True automatically escapes < > & " ' in all template variables,
     so {{ article.title }} containing <script> becomes &lt;script&gt; in HTML.
  3. Python code only handles data preparation; templates handle presentation.

Template inheritance:
  base.html.j2   — shared <head>, styles, <body> wrapper
  index.html.j2  — extends base; the main strategic report
  featured_report.html.j2 — extends base; featured topics, tag network,
                 related topics, overview (see config/featured_reports.py)
  topic.html.j2  — extends base; per-topic article summaries
  _macros.html.j2 — topic-section/overview macros shared by index and
                 featured_report, so the two can't drift apart

  {% extends "base.html.j2" %} + {% block body %} lets each template override
  only the parts that differ, without duplicating the boilerplate.
"""

import dataclasses
import json
import shutil
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

from ..config import featured_reports as _featured_reports_config
from ..config.featured_reports import FeaturedReport
from .db_status import DbStatusReport
from .models import ArticleSummary, BulletDiff, CrossTopicSynthesis, TokenUsage, TopicResult
from .systems_signals import LaggedCorrelation
from .tag_graph import (
    TAG_GRAPH_CSS,
    TAG_GRAPH_D3_URL,
    TAG_GRAPH_JS,
    build_subset_display_graph,
    script_safe_json,
)

# Resolved relative to this file (core/renderer.py -> daily/templates/), so
# this works regardless of where the package is installed.
_TEMPLATES_DIR = Path(__file__).parent.parent / "templates"

# Bump when report.json's shape changes incompatibly.
REPORT_JSON_SCHEMA_VERSION = 1

# Same wording as index.html.j2's warning (tests/test_renderer.py checks it).
_DISCLAIMER = (
    "Generated from recent industry news using LLM analysis. "
    "Apply judgement before acting on any recommendation. Caveat emptor!"
)


def _env() -> Environment:
    """
    Create a configured Jinja2 Environment.

    FileSystemLoader tells Jinja2 where to find template files.
    autoescape=True enables automatic HTML escaping for all {{ }} expressions.
    This is the most important security setting — without it, an article title
    containing <script>alert('xss')</script> would execute in the browser.

    We create a new Environment per call (rather than a module-level singleton)
    to keep the function pure and easy to test. The overhead is negligible since
    render_report is called once per pipeline run.
    """
    return Environment(
        loader=FileSystemLoader(str(_TEMPLATES_DIR)),
        autoescape=True,
    )


def _build_article_jsonld(articles: list[ArticleSummary]) -> str:
    """
    Build a JSON-LD array of schema:Article objects for a topic's articles —
    the same headline/url/datePublished fields rdf_export.py maps onto
    schema:Article, kept in sync for consistency.

    json.dumps() alone doesn't stop a string value like "</script>" from
    prematurely closing the surrounding <script> tag (the JSON spec allows
    literal < and > inside strings) — article titles come from RSS feeds we
    don't control, same threat model as the HTML escaping above. Escaping
    <, >, and & as \\uXXXX keeps the JSON semantically identical while
    making a breakout impossible.
    """
    payload = [
        {
            "@context": "https://schema.org",
            "@type": "Article",
            "headline": article.title,
            "url": article.link,
            "datePublished": article.publish_date,
        }
        for article in articles
    ]
    return (
        json.dumps(payload)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def _dedupe_bidirectional_lag_zero(
    correlations: list[LaggedCorrelation],
) -> list[LaggedCorrelation]:
    """
    At lag=0, (A, B) and (B, A) report the identical correlation --
    systems_signals.py deliberately computes and returns both, since
    direction only matters once lag > 0 (does A's value predict B's
    later, not just move with it). Displaying both as separate rows would
    just show the same finding twice, so this keeps one entry per
    undirected lag=0 pair and leaves every lag > 0 entry untouched --
    a display-only transform, not a correctness fix to the underlying
    (already validated) analysis.
    """
    seen_lag_zero_pairs: set[frozenset[str]] = set()
    deduped = []
    for c in correlations:
        if c.lag == 0:
            key = frozenset({c.subject_a, c.subject_b})
            if key in seen_lag_zero_pairs:
                continue
            seen_lag_zero_pairs.add(key)
        deduped.append(c)
    return deduped


def _select_for_featured(
    results: list[TopicResult], slugs: Sequence[str]
) -> list[TopicResult]:
    """
    Select results for a featured report: only the topics named in slugs,
    in that order -- topics not listed are left out entirely. A slug with
    no matching result is skipped rather than raising -- the report still
    renders with what's there.
    """
    by_slug = {r.config.slug: r for r in results}
    return [by_slug[s] for s in slugs if s in by_slug]


def render_report(
    results: list[TopicResult],
    output_dir: Path,
    hours_cutoff: int = 24,
    overview: CrossTopicSynthesis | None = None,
    diffs: dict[str, BulletDiff] | None = None,
    topic_signals: list[LaggedCorrelation] | None = None,
    tag_signals: list[LaggedCorrelation] | None = None,
    systems_signals_error: str | None = None,
    run_id: str | None = None,
    featured_reports: Sequence[FeaturedReport] | None = None,
    generated_at: datetime | None = None,
    write_systems_signals: bool = True,
    token_usage_known: bool = True,
) -> None:
    """
    Render all pipeline results to HTML files in output_dir.

    This is a pure rendering function: it takes data in, writes files out,
    and has no other side effects. It does not call the LLM, fetch feeds,
    or modify the results.

    topic_signals/tag_signals are systems_signals.py's
    topic_urgency_lagged_correlations()/tag_rate_lagged_correlations()
    output (already FDR-corrected and filtered at call time -- everything
    passed in here is treated as significant, there's no threshold logic
    left to apply here). They're written to systems_signals.json rather
    than index.html, so they can be reviewed independently of the report.
    systems_signals_error is the caller's repr() of the exception if
    computing them failed -- recorded as status "failed" so a failed scan
    is never mistaken for a scan that found nothing.

    featured_reports defaults to config/featured_reports.py, looked up at call
    time (not bound as a default argument) so tests can swap the config.

    generated_at sets the report's date/"Updated" stamp (default: now).
    write_systems_signals=False skips systems_signals.json entirely. Both
    exist for `render-from-db` (report_rebuild.py), which re-renders a past
    run: its date is the run's own timestamp, and Systems Signals can't be
    reconstructed for it, so writing an "ok, nothing found" file would be
    misleading. token_usage_known=False is the same case for token counts:
    report.json records null rather than a misleading 0.

    Output files:
      index.html              — main strategic report (one section per topic)
      report.json             — the same report as data (see _write_report_json)
      {name}-report.html      — one per featured_reports entry (see _select_for_featured),
                                with an inline tag network over just its topics
      {topic}_summaries.html  — per-topic article summaries (only if articles exist)
      systems_signals.json    — this run's Systems Signals (see _write_systems_signals_json)

    The slug → filename mapping strips the "feeds_" prefix:
      feeds_ai          → ai_summaries.html
      feeds_data_science → data_science_summaries.html
    """
    # Wipe any previous run's output before writing this run's files, so stale
    # pages (e.g. a topic's {slug}_summaries.html from a run where that topic
    # had articles, but this run doesn't) never linger alongside fresh ones.
    # mkdir(parents=True) then creates the directory fresh, including any
    # missing parent directories if it didn't exist at all.
    if featured_reports is None:
        featured_reports = _featured_reports_config.featured_reports

    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True)

    env = _env()
    now = (generated_at or datetime.now()).astimezone()
    date_str = str(now.date())                              # "2026-06-27"
    updated_str = now.strftime("%Y-%m-%d %H:%M:%S %Z")      # "2026-06-27 14:32:01 PDT"

    # Accumulate total token usage across all topics for the footer.
    total_usage = TokenUsage()
    for r in results:
        total_usage = total_usage + r.token_usage

    # env.get_template() loads and compiles the template file.
    # tmpl.render(**kwargs) substitutes the variables and returns the HTML string.
    # Path.write_text() writes the string to disk in one call.
    index_tmpl = env.get_template("index.html.j2")
    (output_dir / "index.html").write_text(
        index_tmpl.render(
            results=results,
            overview=overview,
            diffs=diffs or {},
            date=date_str,
            updated=updated_str,
            hours_cutoff=hours_cutoff,
            total_tokens=total_usage.total_tokens,
            featured_reports=featured_reports,
        )
    )

    _write_report_json(
        output_dir / "report.json",
        results=results,
        overview=overview,
        diffs=diffs or {},
        run_id=run_id,
        generated_at=now,
        hours_cutoff=hours_cutoff,
        total_tokens=total_usage.total_tokens if token_usage_known else None,
    )

    # Featured reports: featured topics, then an inline tag network over
    # featured + related topics, then related topics -- each list in its
    # configured order. No Strategic Overview (it's cross-topic; index.html
    # only). Written next to index.html -- no
    # extra LLM work.
    featured_tmpl = env.get_template("featured_report.html.j2")
    for report in featured_reports:
        featured = _select_for_featured(results, report.featured_topics)
        related = _select_for_featured(results, report.related_topics)
        # Legend lists only topics that contributed articles this run.
        tag_graph = build_subset_display_graph(
            featured + related,
            topic_order=[r.config.title for r in featured + related if r.articles],
            min_count=report.min_article_count,
            min_weight=report.min_co_occurrences,
        )
        (output_dir / report.filename).write_text(
            featured_tmpl.render(
                report=report,
                featured_results=featured,
                related_results=related,
                tag_graph=tag_graph,
                tag_graph_json=script_safe_json(tag_graph),
                tag_graph_css=TAG_GRAPH_CSS,
                tag_graph_js=TAG_GRAPH_JS,
                tag_graph_d3_url=TAG_GRAPH_D3_URL,
                diffs=diffs or {},
                date=date_str,
                updated=updated_str,
                hours_cutoff=hours_cutoff,
                # Only this report's topics, not the whole run's total.
                total_tokens=sum(r.token_usage.total_tokens for r in featured + related),
            )
        )

    if write_systems_signals:
        _write_systems_signals_json(
            output_dir / "systems_signals.json",
            topic_signals=topic_signals or [],
            tag_signals=tag_signals or [],
            error=systems_signals_error,
            run_id=run_id,
            generated_at=now,
        )

    # Per-topic summary pages — only written for topics that have articles.
    # Topics with errors or no news produce no summaries page, so the
    # template's source-material link only appears when there's something to link to.
    topic_tmpl = env.get_template("topic.html.j2")
    for result in results:
        if not result.articles:
            continue
        # str.removeprefix() (Python 3.9+) strips a prefix only if present.
        # "feeds_ai".removeprefix("feeds_") → "ai"
        # "other".removeprefix("feeds_")    → "other" (unchanged)
        slug = result.config.slug.removeprefix("feeds_")
        (output_dir / f"{slug}_summaries.html").write_text(
            topic_tmpl.render(
                result=result,
                date=date_str,
                updated=updated_str,
                article_jsonld=_build_article_jsonld(result.articles),
            )
        )


def _topic_json(
    result: TopicResult, diff: BulletDiff | None
) -> dict[str, object]:
    """
    One report.json topic entry. status follows the same branches as the
    topic_section macro (error, then strategy, then "no articles"), so the
    JSON and the HTML never disagree about a topic.
    """
    strategy = None if result.error else result.strategy
    status = "error" if result.error else "ok" if strategy else "no_articles"
    slug = result.config.slug.removeprefix("feeds_")
    return {
        "title": result.config.title,
        "status": status,
        "error": result.error or None,
        "bullets": strategy.bullets if strategy else [],
        # One list of article links per bullet, in the same order. Empty if
        # the run recorded none.
        "bullet_sources": strategy.sources if strategy else [],
        "urgency_score": strategy.urgency_score if strategy else None,
        # null means no comparison was made; empty lists mean one was.
        "changes": diff.model_dump() if strategy and diff else None,
        "article_count": len(result.articles),
        "summaries_page": f"{slug}_summaries.html" if result.articles else None,
        # Listed even when the topic errored, as the summaries page is.
        "articles": [
            {
                "title": a.title,
                "link": a.link,
                "publish_date": a.publish_date,
                "summary": a.summary,
                "tags": sorted(a.tags),
            }
            for a in result.articles
        ],
    }


def _write_report_json(
    path: Path,
    results: list[TopicResult],
    overview: CrossTopicSynthesis | None,
    diffs: dict[str, BulletDiff],
    run_id: str | None,
    generated_at: datetime,
    hours_cutoff: int,
    total_tokens: int | None,
) -> None:
    """
    Write index.html's content, plus each topic's article summaries (the
    {topic}_summaries.html material), as JSON. Topics are keyed by the same id as
    the HTML anchors ("feeds_ai" -> "ai"), inserted in report order.
    """
    payload = {
        "schema_version": REPORT_JSON_SCHEMA_VERSION,
        "run_id": run_id,
        "generated_at": generated_at.isoformat(),
        "hours_cutoff": hours_cutoff,
        "title": f"Strategic Review — {generated_at.date()}",
        "disclaimer": _DISCLAIMER,
        "total_tokens": total_tokens,
        "strategic_overview": (
            {"bullets": overview.bullets, "bullet_sources": overview.sources}
            if overview
            else None
        ),
        "topics": {
            r.config.slug.removeprefix("feeds_"): _topic_json(r, diffs.get(r.config.title))
            for r in results
        },
    }
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def _write_systems_signals_json(
    path: Path,
    topic_signals: list[LaggedCorrelation],
    tag_signals: list[LaggedCorrelation],
    error: str | None,
    run_id: str | None,
    generated_at: datetime,
) -> None:
    """
    Write this run's Systems Signals to a standalone JSON file.

    "status" distinguishes a scan that ran and found nothing significant
    ("ok", both lists empty) from one that never ran ("failed", with the
    error) -- the two looked identical when this lived in index.html.
    Lag-0 mirror pairs are deduped the same way the old HTML section did.
    Lives in output_dir, so it's overwritten every run like the rest of
    the report -- today's signals only, not a history.
    """
    payload = {
        "run_id": run_id,
        "generated_at": generated_at.isoformat(),
        "status": "failed" if error else "ok",
        "error": error,
        "topic_signals": [
            dataclasses.asdict(c) for c in _dedupe_bidirectional_lag_zero(topic_signals)
        ],
        "tag_signals": [
            dataclasses.asdict(c) for c in _dedupe_bidirectional_lag_zero(tag_signals)
        ],
    }
    path.write_text(json.dumps(payload, indent=2) + "\n")


def render_db_status(report: DbStatusReport, output_path: Path) -> None:
    """
    Render a `db status` report to a single standalone HTML file at
    output_path.

    Unlike render_report(), this writes one file, not a directory, and
    doesn't wipe/recreate anything: `db status` is an on-demand diagnostic
    (see db_status.py), not a directory of output regenerated every run.
    Creates output_path's parent directories if needed -- the same
    mkdir(parents=True, exist_ok=True) rdf_export.export_rdf() already
    does for its --output path, since Path.write_text() doesn't create
    missing parent directories on its own.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now().astimezone()
    tmpl = _env().get_template("db_status.html.j2")
    output_path.write_text(
        tmpl.render(
            report=report,
            generated_at=now.strftime("%Y-%m-%d %H:%M:%S %Z"),
        )
    )
