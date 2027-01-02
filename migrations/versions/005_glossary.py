"""Source-specific glossary entries."""
from alembic import op
import sqlalchemy as sa

revision = "005"
down_revision = "004"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "glossary",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("created", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("source_id", sa.Uuid(), sa.ForeignKey("sources.id"), nullable=False),
        sa.Column("term", sa.String(), nullable=False),
        sa.UniqueConstraint("source_id", "term"),
        sa.Column("expansion", sa.String(), nullable=False),
    )


def downgrade():
    op.drop_table("glossary")
