"""
Prompt layer: system messages + user-message builder functions.

DESIGN PATTERN — system/user split
-----------------------------------
Modern LLM APIs use a two-turn message structure for each call:

  system turn  — persistent role/persona description; sets "who the model is"
  user turn    — the specific request for this call

Keeping them separate is better than concatenating them into one string:
  - The system turn is cached by providers like Claude (prompt caching),
    reducing cost when you call the same system prompt repeatedly.
  - It matches what the model was trained to expect and improves reliability.
  - It's easy to swap out system prompts for A/B testing.

DESIGN PATTERN — constraints in Pydantic, not in prompts
----------------------------------------------------------
The original pipeline embedded schema instructions in the prompt:
  "Please respond in correct, validated JSON format with the schema: {...}"
  "Output MUST contain ONLY 3-5 bullet points."

Those are fragile: the model can ignore or misunderstand them.

In this refactor, structural constraints live in Pydantic Field definitions
(min_length, max_length on list fields in models.py). The model gets the
schema via instructor's automatic JSON schema injection. Prompts focus on
WHAT to do, not HOW to format the response.

DESIGN PATTERN — builder functions over template strings
---------------------------------------------------------
Builder functions take typed inputs and return formatted strings. This makes
them unit-testable (see test_prompts.py) — you can verify that a prompt
contains the right article titles, URLs, and counts without calling an LLM.

A plain f-string template would require string formatting at call time with
no structure, making it hard to add per-article formatting logic later.
"""

from typing import Any

from .models import (  # noqa: F401 (BulletDiff used by callers)
    ArticleSummary,
    BulletDiff,
    RawArticle,
    TopicResult,
)

# ---------------------------------------------------------------------------
# System messages — define the LLM's role for each stage
# ---------------------------------------------------------------------------

# The backslash at the end of the opening triple-quote prevents a leading
# newline in the string, which would waste tokens and look odd in logs.
SYSTEM_SUMMARIZER = """\
You are an expert at reading news articles and extracting their key points.
For every article you receive, produce a concise 3-bullet summary and a set
of descriptive tags. Tags must follow these rules exactly:
- Lowercase (e.g. "artificial intelligence", not "AI" or "Artificial Intelligence")
- Singular nouns (e.g. "strategy" not "strategies", "market" not "markets")
- Spell out all words — no abbreviations or acronyms (e.g. "artificial intelligence" not "AI", \
"machine learning" not "ML")
- Use spaces not hyphens for multi-word tags (e.g. "supply chain" not "supply-chain")
- Use American spelling (e.g. "defense" not "defence", "color" not "colour")\
"""

SYSTEM_STRATEGIST = """\
You are an expert strategic analyst specializing in business development,
entrepreneurship, and career strategy for senior technical professionals.
You read article summaries and extract the highest-leverage strategic
insights — opportunities, threats, and actionable positioning moves.
Do not quote source material directly; abstract and generalize.\
"""

SYSTEM_DIFF = """\
You compare two sets of strategic bullet points — yesterday's and today's — for the same topic area.
Classify each of today's bullets as either new (not present yesterday) or continued \
(semantically similar to a bullet from yesterday, even if worded differently).
Also identify any bullets from yesterday that no longer appear in today's output.
Be semantic, not literal: a bullet that makes the same strategic point with different wording \
counts as continued, not new.\
"""

SYSTEM_CROSS_TOPIC = """\
You are a senior strategic analyst with broad expertise across technology, economics,
geopolitics, healthcare, defense, and business. You read strategic insights drawn from
multiple domains and identify overarching themes, cross-domain connections, and emergent
patterns that would not be visible from any single domain alone. You think in systems
and surface the second-order implications of how trends in one domain affect another.

You may also be given a list of "bridge tags" — topics/entities that structurally
co-occurred across multiple domains' articles today. Treat these as candidate leads
worth investigating, not as themes to repeat verbatim: confirm each one actually
represents a substantive cross-domain connection in the strategic insights before
using it, and ignore any that turn out to be coincidental or superficial.\
"""

SYSTEM_COMMUNITY_SUMMARY = """\
You are a research analyst who writes crisp, informative summaries of clusters of
related news coverage. Given a set of article titles and summary bullets that share
common tags, write a short summary describing what this cluster of coverage is
actually about — the substance, not just the shared topic label. Ground every claim
in the provided material; do not speculate or add information beyond it.\
"""

SYSTEM_QUERY_TAGS = """\
You extract short, specific tags from a user's question, in the same style as this \
pipeline's own article tags: lowercase, singular nouns, spelled out (no abbreviations), \
American spelling. These tags are used to search an archive of tagged news coverage, \
so favor concrete entities and topics over generic words.\
"""

SYSTEM_ARCHIVE_ANSWER = """\
You are a research analyst answering a question using only a set of retrieved \
summaries of past news coverage, each dated and labeled by topic cluster. Ground \
your answer strictly in the provided material — cite which date/cluster supports \
each point. If the material doesn't actually address the question, say so plainly \
rather than speculating or filling gaps with outside knowledge.\
"""


# ---------------------------------------------------------------------------
# User-message builders — format typed data into the user turn
# ---------------------------------------------------------------------------

def build_summarize_prompt(articles: list[RawArticle]) -> str:
    """
    Format a batch of articles into the user message for summarization.

    Each article gets a clear delimiter (--- ARTICLE N ---) that makes it
    easy for the model to distinguish article boundaries, especially in large
    batches. Plain text with structure is more reliable than dumping raw JSON
    at the model, because the model was trained on human-written text, not
    on JSON blobs as input.

    We include title, URL, and publish date because:
    - title / URL are passed through to ArticleSummary (the model echoes them back)
    - publish date helps the model contextualize time-sensitive content
    """
    # Start with a count so the model knows how many articles to process.
    # This helps it avoid truncating the batch early.
    parts = [
        f"Summarize and tag each of the {len(articles)} articles below.\n"
    ]
    for i, article in enumerate(articles, 1):
        parts.append(
            f"--- ARTICLE {i} ---\n"
            f"Title: {article.title}\n"
            f"URL: {article.link}\n"
            f"Published: {article.publish_date.isoformat()}\n\n"
            f"{article.content}\n"
        )
    return "\n".join(parts)


def build_cross_topic_prompt(
    results: list[TopicResult],
    bridge_tags: list[dict[str, Any]] | None = None,
) -> str:
    """
    Format all per-topic strategic insights into the user message for cross-topic synthesis.

    Only topics that produced a strategy (no error, not empty) are included —
    error and empty topics have nothing to contribute to the synthesis.

    bridge_tags (from tag_graph.find_bridge_tags) are tags that structurally
    co-occurred across multiple topics' articles today — a graph-native
    signal, not an LLM guess. Listed before the per-topic insights so the
    model can weigh them as candidate leads while reading the rest.
    """
    successful = [r for r in results if r.strategy is not None]
    parts = [
        f"The following strategic insights were drawn from today's news across "
        f"{len(successful)} domains. Identify 3–4 high-level themes or connections "
        f"that cut across these domains.\n",
        "Each domain insight below is numbered. For every theme, list the numbers of the "
        "insights that support it.\n",
    ]
    if bridge_tags:
        parts.append(
            "Structural signal: these tags each appeared in articles across "
            "multiple domains today, which may point to a cross-cutting theme:"
        )
        for b in bridge_tags:
            parts.append(f"- {b['tag']} (appeared in: {', '.join(b['topics'])})")
        parts.append("")
    # Numbered across all domains, in the order of numbered_insights().
    number = 0
    for result in successful:
        parts.append(f"## {result.config.title}")
        assert result.strategy is not None  # guaranteed by the `successful` filter above
        for bullet in result.strategy.bullets:
            number += 1
            parts.append(f"- [{number}] {bullet}")
        parts.append("")
    return "\n".join(parts)


def build_community_summary_prompt(
    label: str, tags: list[str], articles: list[ArticleSummary]
) -> str:
    """
    Format one Louvain community's member tags and grounding articles into
    the user message for community-summary generation.

    articles should already be capped by the caller (see
    pipeline.summarize_communities) — this function doesn't limit prompt size.
    """
    parts = [
        f'This cluster is labeled "{label}" and covers the tags: {", ".join(tags)}.',
        f"It's drawn from {len(articles)} articles today. Here are their summaries:\n",
    ]
    for article in articles:
        parts.append(f"## {article.title}")
        for bullet in article.summary:
            parts.append(f"- {bullet}")
        parts.append("")
    parts.append("Write a 2-4 sentence summary of what this cluster of coverage is actually about.")
    return "\n".join(parts)


def build_query_tags_prompt(question: str) -> str:
    """Format a free-text archive question into the user message for tag extraction."""
    return (
        f'Question: "{question}"\n\n'
        f"Extract 3-8 short tags or phrases that capture the entities/topics this "
        f"question is asking about."
    )


def build_archive_answer_prompt(question: str, communities: list[dict[str, Any]]) -> str:
    """
    Format retrieved community summaries into the user message for
    archive-question answering.

    communities is archive_query.find_relevant_communities()'s output:
    [{"run_id", "created_at", "community_id", "label", "summary",
    "article_count"}, ...], already filtered/capped by the caller.
    """
    parts = [
        f'Question: "{question}"\n',
        f"Here are {len(communities)} retrieved summaries of past coverage that may be relevant:\n",
    ]
    for c in communities:
        date = c["created_at"].split("T")[0]
        parts.append(f'## {date} — "{c["label"]}" ({c["article_count"]} articles)')
        parts.append(c["summary"])
        parts.append("")
    parts.append("Answer the question using only the material above.")
    return "\n".join(parts)


def build_diff_prompt(topic: str, today: list[str], yesterday: list[str]) -> str:
    """
    Format today's and yesterday's strategic bullets for the diff LLM call.
    """
    today_lines = "\n".join(f"- {b}" for b in today)
    yesterday_lines = "\n".join(f"- {b}" for b in yesterday)
    return (
        f"Topic: {topic}\n\n"
        f"Yesterday's strategic bullets:\n{yesterday_lines}\n\n"
        f"Today's strategic bullets:\n{today_lines}\n\n"
        f"Classify today's bullets as new or continued relative to yesterday's, "
        f"and list any bullets from yesterday that dropped out today."
    )


def build_strategy_prompt(topic_title: str, summaries: list[ArticleSummary]) -> str:
    """
    Format article summaries into the user message for strategic synthesis.

    This is the second LLM call in the pipeline: the model has already
    summarized individual articles; now it reads all summaries for a topic
    and derives overarching strategic insights.

    We use Markdown formatting (###, bullet dashes) because models tend to
    produce better-structured output when the input has clear structure.
    The tags are included because they help the model understand thematic
    clusters across articles even when it doesn't re-read the full content.
    """
    # Never ask for more insights than there are articles to support them.
    count = len(summaries)
    if count == 1:
        source = "article summary"
        request = "exactly 1 strategic insight, the most important one"
    else:
        source = f"{count} article summaries"
        if count == 2:
            request = "no more than 2 strategic insights"
        elif count == 3:
            request = "the 3 most important strategic insights"
        else:
            request = f"the 3–{min(count, 5)} most important strategic insights"
    parts = [
        f"Based on the following {source} about **{topic_title}**, identify {request}.\n"
    ]
    parts.append(
        "Each article below is numbered. For every insight, list the numbers of the "
        "articles that support it.\n"
    )
    for number, summary in enumerate(summaries, start=1):
        # Format each bullet point with indented dash to distinguish them
        # from potential bullet points in the surrounding prompt text.
        bullets = "\n".join(f"  - {b}" for b in summary.summary)
        tags = ", ".join(summary.tags)
        parts.append(
            f"### [{number}] {summary.title}\n"
            f"Published: {summary.publish_date}\n"
            f"{bullets}\n"
            f"Tags: {tags}\n"
        )
    return "\n".join(parts)
