"""make km the default reasoner profile

Dashboard submissions use the default profile, not DEFAULT_REASONER, so the two have to
change together. Versions keep the reasoner they have; only new submissions change. An
admin who already chose another default keeps it.

Revision ID: a1c7e4b92d63
Revises: 613c31d91d85
Create Date: 2026-12-29
"""
import sqlalchemy as sa
from alembic import op

revision = "a1c7e4b92d63"
down_revision = "613c31d91d85"
branch_labels = None
depends_on = None

_KM = "Consequence-based SROIQ/OWL 2 DL reasoner. rustdl takes over when km fails or is incomplete."


def _swap(new: str, old: str) -> bool:
    """Move the default from ``old`` to ``new`` if ``old`` has it and ``new`` is usable."""
    conn = op.get_bind()
    ready = conn.execute(sa.text(
        "SELECT count(*) FROM reasoner_profiles WHERE (id = :old AND is_default) "
        "OR (id = :new AND NOT archived)"), {"old": old, "new": new}).scalar()
    if ready != 2:
        return False
    conn.execute(sa.text("UPDATE reasoner_profiles SET is_default = false WHERE id = :old"),
                 {"old": old})
    conn.execute(sa.text("UPDATE reasoner_profiles SET is_default = true, "
                         "dashboard_selectable = true WHERE id = :new"), {"new": new})
    return True


def _rename(profile_id: str, old: str, new: str) -> None:
    op.get_bind().execute(sa.text(
        "UPDATE reasoner_profiles SET name = :new WHERE id = :id AND name = :old "
        "AND NOT EXISTS (SELECT 1 FROM reasoner_profiles WHERE name = :new)"),
        {"id": profile_id, "old": old, "new": new})


def upgrade() -> None:
    if _swap("seed-km", "seed-rustdl-default"):
        _rename("seed-rustdl-default", "rustdl (default)", "rustdl")
        _rename("seed-km", "km", "km (default)")
        op.get_bind().execute(sa.text(
            "UPDATE reasoner_profiles SET description = :d WHERE id = 'seed-km'"), {"d": _KM})


def downgrade() -> None:
    if _swap("seed-rustdl-default", "seed-km"):
        _rename("seed-km", "km (default)", "km")
        _rename("seed-rustdl-default", "rustdl", "rustdl (default)")
