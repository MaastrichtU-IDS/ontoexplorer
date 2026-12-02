"""Models for federated MOD-API catalogue results."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel


class SourceRef(BaseModel):
    """Attribution of a remote artefact to the peer that served it."""

    id: str
    label: str


class ArtefactRow(BaseModel):
    """One remote semantic artefact, normalised from a peer's MOD-API response."""

    iri: str
    acronym: str
    title: str
    description: str = ""
    publisher: str | None = None
    license: str | None = None
    homepage: str | None = None
    source_landing_url: str
    source: SourceRef
    remote: Literal[True] = True


class CatalogueStatus(BaseModel):
    """Per-peer outcome of a federated query (for the UI status strip)."""

    id: str
    label: str
    status: Literal["ok", "timeout", "error", "empty"]
    count: int = 0
    took_ms: int = 0


class CatalogueOverview(BaseModel):
    """One catalogue in the federation directory (the Sources tab): the local
    instance or a federated peer, with a cached health probe and artefact count.

    ``kind="local"`` carries ``status="local"`` (not probed). A federated peer's
    ``status`` is the probe outcome; ``total`` is its ``hydra:totalItems`` (or
    ``None`` when the peer doesn't report one or is unreachable)."""

    id: str
    label: str
    kind: Literal["local", "federated"]
    managed_by: Literal["config", "db"] = "config"
    adapter: str | None = None
    type_label: str | None = None
    base_url: str | None = None
    ui_url: str | None = None
    enabled: bool = True
    status: Literal["local", "ok", "empty", "timeout", "error", "unauthorized", "disabled", "pending"]
    took_ms: int = 0
    total: int | None = None
    checked_at: str | None = None
