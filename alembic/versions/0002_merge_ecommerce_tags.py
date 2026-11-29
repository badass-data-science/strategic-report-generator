"""Data migration: merge historical e-commerce tag variants into "e-commerce".

tag_normalizer._SYNONYMS now maps "e commerce" (which is also what
"e-commerce" became after the hyphen-to-space pass), "ecommerce", and
"electronic commerce" to "e-commerce". This rewrites rows persisted before
that change so the tracking history matches what the fixed normalizer
would have produced, rather than leaving emerging-tag z-scores and
Systems Signals to treat the old variants as separate tags.

Self-contained on purpose: the variant list is hardcoded here, not
imported from tag_normalizer, so later edits to the synonym map can't
retroactively change what this revision does.

Per table, each run's variant rows (plus any existing "e-commerce" rows)
are deleted and reinserted as one merged row per natural key:

  - tag_counts             one row per run, count summed
  - tag_topics             one row per (run, topic)
  - tag_edges              one row per (run, other tag), weight summed;
                           endpoints re-sorted with COLLATE "C" to match
                           Python's sorted() in tag_graph.build_graph_data
                           (byte order, not the database's locale
                           collation); a variant-to-variant edge would
                           become a self-loop and is dropped
  - article_tags           one row per article
  - community_summary_tags one row per (run, community); variants in
                           different communities the same run stay in
                           both, since that's the real membership
  - bridge_tags            one row per run, count summed, best rank kept
  - bridge_tag_topics      one row per (run, topic)
  - emerging_tag_alerts    renamed in place, rows kept as they are: each
                           is an audit record of an alert that fired with
                           those exact numbers, so they aren't recombined

Summing counts and weights is exact, not an approximation, as long as no
article carried two variants at once. Checked against production before
writing this: zero articles with two variants, zero variant-to-variant
edges. Each merged row takes the earliest created_at in its group (they
match within a run anyway). Row ids change for the rewritten rows;
nothing references these tables' ids by foreign key.

Running it twice is safe: a second run finds only "e-commerce" rows that
are already merged, and rewrites them unchanged. The downgrade does
nothing, since the merge can't be undone without the pre-merge spellings.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CANONICAL = "e-commerce"
VARIANTS = ["e commerce", "ecommerce", "electronic commerce"]


def _merge_simple(table: str, key_columns: list[str]) -> None:
    """Collapse rows to one per key_columns, for tables with no value to aggregate."""
    keys = ", ".join(key_columns)
    op.get_bind().execute(
        sa.text(
            f"""
            WITH old AS (
                DELETE FROM {table} WHERE tag = ANY(:tags)
                RETURNING {keys}, created_at
            )
            INSERT INTO {table} ({keys}, created_at, tag)
            SELECT {keys}, min(created_at), :canonical
            FROM old GROUP BY {keys}
            """
        ),
        {"tags": [CANONICAL, *VARIANTS], "canonical": CANONICAL},
    )


def upgrade() -> None:
    bind = op.get_bind()
    params = {"tags": [CANONICAL, *VARIANTS], "canonical": CANONICAL}

    bind.execute(
        sa.text(
            """
            WITH old AS (
                DELETE FROM tag_counts WHERE tag = ANY(:tags)
                RETURNING run_id, created_at, count
            )
            INSERT INTO tag_counts (run_id, created_at, tag, count)
            SELECT run_id, min(created_at), :canonical, sum(count)
            FROM old GROUP BY run_id
            """
        ),
        params,
    )

    bind.execute(
        sa.text(
            """
            WITH old AS (
                DELETE FROM tag_edges WHERE tag_a = ANY(:tags) OR tag_b = ANY(:tags)
                RETURNING
                    run_id,
                    created_at,
                    CASE WHEN tag_a = ANY(:tags) THEN :canonical ELSE tag_a END AS a,
                    CASE WHEN tag_b = ANY(:tags) THEN :canonical ELSE tag_b END AS b,
                    weight
            ),
            ordered AS (
                SELECT
                    run_id,
                    created_at,
                    LEAST(a COLLATE "C", b COLLATE "C") AS tag_a,
                    GREATEST(a COLLATE "C", b COLLATE "C") AS tag_b,
                    weight
                FROM old
                WHERE a <> b
            )
            INSERT INTO tag_edges (run_id, created_at, tag_a, tag_b, weight)
            SELECT run_id, min(created_at), tag_a, tag_b, sum(weight)
            FROM ordered GROUP BY run_id, tag_a, tag_b
            """
        ),
        params,
    )

    bind.execute(
        sa.text(
            """
            WITH old AS (
                DELETE FROM bridge_tags WHERE tag = ANY(:tags)
                RETURNING run_id, created_at, count, rank
            )
            INSERT INTO bridge_tags (run_id, created_at, tag, count, rank)
            SELECT run_id, min(created_at), :canonical, sum(count), min(rank)
            FROM old GROUP BY run_id
            """
        ),
        params,
    )

    _merge_simple("tag_topics", ["run_id", "topic"])
    _merge_simple("article_tags", ["article_id", "run_id"])
    _merge_simple("community_summary_tags", ["run_id", "community_id"])
    _merge_simple("bridge_tag_topics", ["run_id", "topic"])

    bind.execute(
        sa.text("UPDATE emerging_tag_alerts SET tag = :canonical WHERE tag = ANY(:tags)"),
        params,
    )


def downgrade() -> None:
    # Irreversible data merge: which spelling each row originally had isn't kept.
    pass
