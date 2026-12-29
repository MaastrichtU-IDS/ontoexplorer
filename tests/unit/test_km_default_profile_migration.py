"""The migration that makes km the default reasoner profile."""
import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

PATH = Path(__file__).parents[2] / "alembic/versions/a1c7e4b92d63_km_default_reasoner_profile.py"


@pytest.fixture
def run():
    spec = importlib.util.spec_from_file_location("km_default", PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with sa.create_engine("sqlite://").connect() as conn:
        conn.execute(sa.text("CREATE TABLE reasoner_profiles (id TEXT, name TEXT, description TEXT, "
                             "dashboard_selectable BOOLEAN, is_default BOOLEAN, archived BOOLEAN)"))

        def _run(rows, *steps):
            for row in rows:
                conn.execute(sa.text("INSERT INTO reasoner_profiles VALUES (:i, :n, '', :s, :d, :a)"),
                             dict(zip("insda", row, strict=True)))
            with Operations.context(MigrationContext.configure(conn)):
                for step in steps:
                    getattr(module, step)()
            return {r.id: (r.name, bool(r.dashboard_selectable), bool(r.is_default)) for r in
                    conn.execute(sa.text("SELECT * FROM reasoner_profiles"))}
        yield _run


RUSTDL = ("seed-rustdl-default", "rustdl (default)", True, True, False)
KM = ("seed-km", "km", False, False, False)


def test_km_becomes_the_default(run):
    assert run([RUSTDL, KM], "upgrade") == {
        "seed-rustdl-default": ("rustdl", True, False), "seed-km": ("km (default)", True, True)}


def test_downgrade_restores_rustdl(run):
    after = run([RUSTDL, KM], "upgrade", "downgrade")
    assert after["seed-rustdl-default"] == ("rustdl (default)", True, True)
    assert after["seed-km"][0] == "km" and after["seed-km"][2] is False


@pytest.mark.parametrize("rows", [
    # An admin chose another default, or archived the km profile.
    [(*RUSTDL[:3], False, False), KM, ("mine", "mine", True, True, False)],
    [RUSTDL, (*KM[:4], True)],
])
def test_an_admins_choice_is_kept(run, rows):
    before = {r[0]: (r[1], r[2], r[3]) for r in rows}
    assert run(rows, "upgrade") == before
