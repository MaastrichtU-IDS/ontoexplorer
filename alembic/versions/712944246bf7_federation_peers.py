"""federation_peers — admin-added federated MOD-API peers (Phase 2)

Runtime-managed peers for the /ontologies Sources tab. Config peers
(FEDERATION_PEERS_JSON) stay in env; this table holds only admin-added peers.
Secrets are never stored — auth_secret_ref is the NAME of an env var (Vault→VSO).

Revision ID: 712944246bf7
Revises: c7e3a91d5f20
Create Date: 2026-12-01
"""
import sqlalchemy as sa
from alembic import op

revision = "712944246bf7"
down_revision = "c7e3a91d5f20"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "federation_peers",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("peer_id", sa.String(), nullable=False),
        sa.Column("label", sa.String(), nullable=False),
        sa.Column("base_url", sa.String(), nullable=False),
        sa.Column("mod_path", sa.String(), nullable=False, server_default="/mod"),
        sa.Column("adapter", sa.String(), nullable=False, server_default="mod"),
        sa.Column("ui_url", sa.String(), nullable=True),
        sa.Column("timeout_ms", sa.Integer(), nullable=False, server_default="8000"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("auth_kind", sa.String(), nullable=True),
        sa.Column("auth_secret_ref", sa.String(), nullable=True),
        sa.Column("auth_name", sa.String(), nullable=True),
        sa.Column("created_by", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("peer_id", name="uq_federation_peers_peer_id"),
    )


def downgrade() -> None:
    op.drop_table("federation_peers")
