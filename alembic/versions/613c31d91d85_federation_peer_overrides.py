"""federation_peer_overrides — admin disable of a config peer (Phase 2)

Config peers (FEDERATION_PEERS_JSON) are immutable, but an admin may disable one
from the Sources tab. That single toggle is stored here, keyed by the config
peer_id. DB peers use FederationPeer.enabled instead.

Revision ID: 613c31d91d85
Revises: 712944246bf7
Create Date: 2026-12-02
"""
import sqlalchemy as sa
from alembic import op

revision = "613c31d91d85"
down_revision = "712944246bf7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "federation_peer_overrides",
        sa.Column("peer_id", sa.String(), nullable=False),
        sa.Column("disabled", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("updated_by", sa.String(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("peer_id"),
    )


def downgrade() -> None:
    op.drop_table("federation_peer_overrides")
