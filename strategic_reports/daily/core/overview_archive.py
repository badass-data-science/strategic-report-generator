"""
Persists each run's cross-topic synthesis overview into the tracking
database, linked to run_id.

pipeline.synthesize_cross_topic() produces this narrative, but it's
otherwise rendered only into index.html and lost the moment output_dir is
wiped on the next run (see renderer.render_report). record_overview()
gives it the same durability as articles, bullets, and community
summaries — the source rdf_export.py reads to build the RDF knowledge
graph.
"""

from datetime import UTC, datetime

from .db import get_connection

# The `topic` under which overview bullets' sources are kept in bullet_sources.
OVERVIEW_TOPIC = "Strategic Overview"


def record_overview(
    database_url: str,
    run_id: str,
    bullets: list[str],
    sources: list[list[str]] | None = None,
) -> None:
    """
    Insert this run's cross-topic synthesis bullets into the database, and the
    article links behind each one (sources[i] for bullets[i]) if given.
    """
    now = datetime.now(UTC).isoformat()
    with get_connection(database_url) as conn:
        conn.cursor().executemany(
            "INSERT INTO cross_topic_overviews "
            "(run_id, created_at, bullet_index, bullet_text) VALUES (%s, %s, %s, %s)",
            [(run_id, now, i, bullet) for i, bullet in enumerate(bullets)],
        )
        conn.commit()

    source_rows = [
        (run_id, now, OVERVIEW_TOPIC, i, link)
        for i, links in enumerate(sources or [])
        for link in links
    ]
    # A separate transaction, so a problem here can't cost the run its overview.
    if source_rows:
        with get_connection(database_url) as conn:
            conn.cursor().executemany(
                "INSERT INTO bullet_sources "
                "(run_id, created_at, topic, bullet_index, article_link) "
                "VALUES (%s, %s, %s, %s, %s)",
                source_rows,
            )
            conn.commit()
