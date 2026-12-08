"""content reports

Adds the ``content_reports`` table: a flag from any visitor that an archived post may
be illegal or harmful. Separate from takedown requests, which are formal claims.

Revision ID: a4d2f1c9b7e3
Revises: 3f3a4fda4033
Create Date: 2026-12-07
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "a4d2f1c9b7e3"
down_revision: Union[str, None] = "3f3a4fda4033"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "content_reports",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("post_id", sa.String(length=32), nullable=False),
        sa.Column("snapshot_id", sa.String(length=36), nullable=True),
        sa.Column("category", sa.Enum("illegal", "csam", "harassment", "nonconsensual", "self_harm", "spam", "other", name="reportcategory"), nullable=False),
        sa.Column("details", sa.Text(), nullable=False, server_default=""),
        sa.Column("reporter_email", sa.String(length=320), nullable=True),
        sa.Column("reporter_key", sa.String(length=64), nullable=True),
        sa.Column("page_url", sa.String(length=500), nullable=True),
        sa.Column("status", sa.Enum("pending", "actioned", "dismissed", name="reportstatus"), nullable=False),
        sa.Column("resolution_note", sa.Text(), nullable=True),
        sa.Column("resolved_by_user_id", sa.String(length=36), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["resolved_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_content_reports_post_id", "content_reports", ["post_id"], unique=False)
    op.create_index("ix_content_reports_category", "content_reports", ["category"], unique=False)
    op.create_index("ix_content_reports_reporter_key", "content_reports", ["reporter_key"], unique=False)
    op.create_index("ix_content_reports_status", "content_reports", ["status"], unique=False)
    op.create_index("ix_content_reports_created_at", "content_reports", ["created_at"], unique=False)
    op.create_index("ix_content_reports_post_status", "content_reports", ["post_id", "status"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_content_reports_post_status", table_name="content_reports")
    op.drop_index("ix_content_reports_created_at", table_name="content_reports")
    op.drop_index("ix_content_reports_status", table_name="content_reports")
    op.drop_index("ix_content_reports_reporter_key", table_name="content_reports")
    op.drop_index("ix_content_reports_category", table_name="content_reports")
    op.drop_index("ix_content_reports_post_id", table_name="content_reports")
    op.drop_table("content_reports")
    # Drop the enum types last: PostgreSQL cannot drop a type still in use by a column.
    sa.Enum(name="reportstatus").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="reportcategory").drop(op.get_bind(), checkfirst=True)
