"""Add bullet_sources: the articles each strategic bullet was drawn from.

Keyed on (run_id, topic, bullet_index) like `bullets`, and on the article's
link instead of articles.id, so a row doesn't depend on that article having
been archived.

Revision ID: 0003
Revises: 0002
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "bullet_sources",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column("run_id", sa.Text, sa.ForeignKey("runs.run_id"), nullable=False),
        sa.Column("created_at", sa.Text, nullable=False),
        sa.Column("topic", sa.Text, nullable=False),
        sa.Column("bullet_index", sa.Integer, nullable=False),
        sa.Column("article_link", sa.Text, nullable=False),
    )
    op.create_index("idx_bullet_sources_run", "bullet_sources", ["run_id", "topic"])


def downgrade() -> None:
    op.drop_table("bullet_sources")
