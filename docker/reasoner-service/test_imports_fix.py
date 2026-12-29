"""Tests for imports_fix.strip_imports — the owl:imports marker stripping
shared by robot_backend and km_backend (the stored graph already holds the
import closure, so the markers are inert and must be dropped before reasoning).
"""
import sys, os

sys.path.insert(0, os.path.dirname(__file__))

from imports_fix import strip_imports


IMPORTS_P = "<http://www.w3.org/2002/07/owl#imports>"
SUBCLASS_P = "<http://www.w3.org/2000/01/rdf-schema#subClassOf>"


def test_removes_only_import_markers():
    nt = (
        f"<http://ex/O> {IMPORTS_P} <http://ex/dep1> .\n"
        f"<http://ex/O> {IMPORTS_P} <http://ex/dep2> .\n"
        f"<http://ex/A> {SUBCLASS_P} <http://ex/B> .\n"
    )
    out, removed = strip_imports(nt)
    assert removed == 2
    assert IMPORTS_P not in out
    assert "subClassOf" in out  # logical content preserved


def test_keeps_imports_iri_in_object_position():
    # The owl:imports IRI appearing as an OBJECT (not predicate) is not a marker
    # and must be kept — e.g. an annotation whose value is that IRI.
    line = f"<http://ex/A> <http://ex/note> {IMPORTS_P} .\n"
    out, removed = strip_imports(line)
    assert removed == 0
    assert IMPORTS_P in out


def test_keeps_subject_in_imports_iri():
    # A subject that merely starts the line is never the predicate; only the
    # middle term is matched, so an unrelated triple is untouched.
    line = f"<http://ex/A> {SUBCLASS_P} <http://ex/B> .\n"
    out, removed = strip_imports(line)
    assert removed == 0
    assert out.strip() == line.strip()


def test_empty():
    out, removed = strip_imports("")
    assert removed == 0
    assert out == "\n"


def test_unicode_line_separators_inside_a_literal_do_not_split_the_triple():
    """U+2028, U+0085 and similar are legal inside an N-Triples literal, but
    str.splitlines() splits at them."""
    nt = (f"<http://ex/O> {IMPORTS_P} <http://ex/dep> .\n"
          '<http://ex/A> <http://ex/note> "one\u2028two\x85three\x0bfour" .\n')
    out, removed = strip_imports(nt)
    assert removed == 1
    assert out == '<http://ex/A> <http://ex/note> "one\u2028two\x85three\x0bfour" .\n'
