"""
Historical tag data with unwanted sources left out.

tag_counts, tag_edges, tag_topics and runs.article_count are per-run totals,
so a source that turns out to be noise is already mixed into them. Nothing is
deleted: each query below takes that source's contribution back out at read
time, recomputed from the article archive (articles + article_tags). A run
whose articles were never archived can't be corrected this way and is read
as stored.

Every query takes the regex from excluded_link_pattern() as the named
parameter `excluded`.
"""

import re

# Hosts (subdomains included) left out of historical tag and correlation
# analysis. defenseworld.net: stock-market filler filed under Defense, removed
# from the feeds 2027-01-01.
EXCLUDED_SOURCE_DOMAINS = ("defenseworld.net",)


def excluded_link_pattern(domains: tuple[str, ...] = EXCLUDED_SOURCE_DOMAINS) -> str:
    """Regex matching article URLs on any of `domains`, for Postgres `~*` or re."""
    hosts = "|".join(re.escape(d) for d in domains)
    return rf"^https?://([^/?#]*\.)?({hosts})([:/?#]|$)"


# (run_id, article_count)
RUN_ARTICLE_COUNTS = """
SELECT r.run_id, GREATEST(r.article_count - COALESCE(x.n, 0), 0) AS article_count
FROM runs r
LEFT JOIN (
    SELECT run_id, COUNT(*) AS n FROM articles WHERE link ~* %(excluded)s GROUP BY run_id
) x USING (run_id)
"""

# (run_id, created_at, tag, count), tags with nothing left omitted
TAG_COUNTS = """
SELECT tc.run_id, tc.created_at, tc.tag, tc.count - COALESCE(x.n, 0) AS count
FROM tag_counts tc
LEFT JOIN (
    SELECT a.run_id, t.tag, COUNT(DISTINCT a.id) AS n
    FROM articles a
    JOIN article_tags t ON t.article_id = a.id
    WHERE a.link ~* %(excluded)s
    GROUP BY a.run_id, t.tag
) x USING (run_id, tag)
WHERE x.n IS NULL OR tc.count > x.n
"""

# (run_id, tag_a, tag_b, weight), pairs with nothing left omitted.
# COLLATE "C" matches the code-point order tag_graph.build_graph_data uses to
# decide which tag of a pair is tag_a.
TAG_EDGES = """
SELECT e.run_id, e.tag_a, e.tag_b, e.weight - COALESCE(x.n, 0) AS weight
FROM tag_edges e
LEFT JOIN (
    SELECT a.run_id, t1.tag AS tag_a, t2.tag AS tag_b, COUNT(DISTINCT a.id) AS n
    FROM articles a
    JOIN article_tags t1 ON t1.article_id = a.id
    JOIN article_tags t2 ON t2.article_id = a.id AND t1.tag < t2.tag COLLATE "C"
    WHERE a.link ~* %(excluded)s
    GROUP BY a.run_id, t1.tag, t2.tag
) x USING (run_id, tag_a, tag_b)
WHERE x.n IS NULL OR e.weight > x.n
"""

# (run_id, tag, topic), omitting rows that only excluded articles produced
TAG_TOPICS = """
SELECT tt.run_id, tt.tag, tt.topic
FROM tag_topics tt
LEFT JOIN (
    SELECT a.run_id, t.tag, a.topic
    FROM articles a
    JOIN article_tags t ON t.article_id = a.id
    GROUP BY a.run_id, t.tag, a.topic
    HAVING bool_and(a.link ~* %(excluded)s)
) x USING (run_id, tag, topic)
WHERE x.run_id IS NULL
"""
