"""
Tests for alembic revision 0002 (merging e-commerce tag variants).

Seeds pre-fix variant rows at revision 0001, upgrades to head, and checks
the merged result. The 0002 downgrade does nothing, so stepping back to
0001 leaves the schema the rest of the suite expects.
"""

from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config

_CONFIG = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
_TS = "2026-08-01T00:00:00+00:00"


def _seed(conn: psycopg.Connection) -> None:
    conn.execute("INSERT INTO runs VALUES ('r1', %s, 10), ('r2', %s, 10)", (_TS, _TS))
    conn.execute(
        "INSERT INTO articles (run_id, created_at, topic, title, link, publish_date) VALUES "
        "('r1', %s, 'retail', 'a', 'l1', 'd'), ('r1', %s, 'retail', 'b', 'l2', 'd'), "
        "('r1', %s, 'tech', 'c', 'l3', 'd')",
        (_TS, _TS, _TS),
    )
    cur = conn.cursor()
    cur.executemany(
        "INSERT INTO tag_counts (run_id, created_at, tag, count) VALUES (%s, %s, %s, %s)",
        [
            ("r1", _TS, "e commerce", 1),
            ("r1", _TS, "ecommerce", 1),
            ("r1", _TS, "electronic commerce", 1),
            ("r1", _TS, "retail", 2),
            ("r2", _TS, "ecommerce", 4),
        ],
    )
    cur.executemany(
        "INSERT INTO tag_topics (run_id, created_at, tag, topic) VALUES (%s, %s, %s, %s)",
        [
            ("r1", _TS, "e commerce", "retail"),
            ("r1", _TS, "ecommerce", "retail"),
            ("r1", _TS, "electronic commerce", "tech"),
        ],
    )
    # Pre-fix sort order: "e commerce" < "retail", "ecommerce" < "retail",
    # but "amazon" < every variant, so the canonical side flips for some.
    cur.executemany(
        "INSERT INTO tag_edges (run_id, created_at, tag_a, tag_b, weight) "
        "VALUES (%s, %s, %s, %s, %s)",
        [
            ("r1", _TS, "e commerce", "retail", 1),
            ("r1", _TS, "ecommerce", "retail", 1),
            ("r1", _TS, "amazon", "electronic commerce", 1),
            ("r1", _TS, "amazon", "retail", 1),
            # Byte order puts "e-commerce" before "ecology"; a locale
            # collation like en_US (ignores the hyphen) puts it after.
            ("r1", _TS, "ecology", "ecommerce", 1),
        ],
    )
    cur.executemany(
        "INSERT INTO article_tags (article_id, run_id, created_at, tag) VALUES (%s, %s, %s, %s)",
        [(1, "r1", _TS, "e commerce"), (2, "r1", _TS, "ecommerce"), (3, "r1", _TS, "retail")],
    )
    cur.executemany(
        "INSERT INTO community_summary_tags (run_id, created_at, community_id, tag) "
        "VALUES (%s, %s, %s, %s)",
        [
            ("r1", _TS, 0, "e commerce"),
            ("r1", _TS, 0, "ecommerce"),
            ("r1", _TS, 1, "electronic commerce"),
        ],
    )
    cur.executemany(
        "INSERT INTO emerging_tag_alerts "
        "(run_id, created_at, tag, count, rate, mean, std, z_score) "
        "VALUES (%s, %s, %s, 1, 0.1, 0.01, 0.01, 9.0)",
        [("r1", _TS, "ecommerce"), ("r2", _TS, "electronic commerce")],
    )


def test_merges_variants_into_canonical_tag(database_url: str) -> None:
    command.downgrade(_CONFIG, "0001")
    with psycopg.connect(database_url) as conn:
        _seed(conn)
    command.upgrade(_CONFIG, "head")

    with psycopg.connect(database_url) as conn:
        assert conn.execute(
            "SELECT run_id, tag, count FROM tag_counts ORDER BY run_id, tag"
        ).fetchall() == [("r1", "e-commerce", 3), ("r1", "retail", 2), ("r2", "e-commerce", 4)]

        assert conn.execute("SELECT tag, topic FROM tag_topics ORDER BY topic").fetchall() == [
            ("e-commerce", "retail"),
            ("e-commerce", "tech"),
        ]

        assert conn.execute(
            "SELECT tag_a, tag_b, weight FROM tag_edges ORDER BY tag_a, tag_b"
        ).fetchall() == [
            ("amazon", "e-commerce", 1),
            ("amazon", "retail", 1),
            ("e-commerce", "ecology", 1),
            ("e-commerce", "retail", 2),
        ]

        assert conn.execute(
            "SELECT article_id, tag FROM article_tags ORDER BY article_id"
        ).fetchall() == [(1, "e-commerce"), (2, "e-commerce"), (3, "retail")]

        assert conn.execute(
            "SELECT community_id, tag FROM community_summary_tags ORDER BY community_id"
        ).fetchall() == [(0, "e-commerce"), (1, "e-commerce")]

        assert conn.execute(
            "SELECT run_id, tag FROM emerging_tag_alerts ORDER BY run_id"
        ).fetchall() == [("r1", "e-commerce"), ("r2", "e-commerce")]

    # Re-running is a no-op on already-merged data.
    command.downgrade(_CONFIG, "0001")
    command.upgrade(_CONFIG, "head")
    with psycopg.connect(database_url) as conn:
        assert conn.execute(
            "SELECT sum(count) FROM tag_counts WHERE tag = 'e-commerce'"
        ).fetchone() == (7,)
        assert conn.execute("SELECT sum(weight) FROM tag_edges").fetchone() == (5,)
