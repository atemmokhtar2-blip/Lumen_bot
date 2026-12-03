"""Site-login vault + per-site grants (assistant layer, M1.2).

Revision ID: 20260903_0004
Revises: 20260827_0003
"""
from __future__ import annotations

from alembic import op

revision = "20260903_0004"
down_revision = "20260827_0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE IF NOT EXISTS site_vault (
        user_id BIGINT NOT NULL, host TEXT NOT NULL, sealed_blob TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL, updated_at DOUBLE PRECISION NOT NULL,
        last_used_at DOUBLE PRECISION NOT NULL DEFAULT 0, PRIMARY KEY (user_id, host))""")
    op.execute("""
    CREATE TABLE IF NOT EXISTS site_grant (
        user_id BIGINT NOT NULL, host TEXT NOT NULL, granted_at DOUBLE PRECISION NOT NULL,
        PRIMARY KEY (user_id, host))""")


    op.execute("""
    CREATE TABLE IF NOT EXISTS site_login_link (
        token_hash TEXT PRIMARY KEY, user_id BIGINT NOT NULL, host TEXT NOT NULL,
        expires_at DOUBLE PRECISION NOT NULL)""")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS site_login_link")
    op.execute("DROP TABLE IF EXISTS site_grant")
    op.execute("DROP TABLE IF EXISTS site_vault")
