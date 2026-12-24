"""Pydantic v2 data models for Obsidian vault notes and search hits."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

NoteType = Literal["active-task", "task", "project", "knowledge", "raw"]
TaskStatus = Literal["in-progress", "blocked", "handoff-ready", "completed", "abandoned", "superseded"]


class NoteFrontmatter(BaseModel):
    """YAML frontmatter schema permitting arbitrary user-added Obsidian properties."""

    model_config = ConfigDict(extra="allow")

    id: str
    title: str = ""
    type: NoteType = "knowledge"
    status: TaskStatus = "in-progress"
    project: str | None = None
    repo_path: str | None = None
    agents: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    created: datetime
    updated: datetime
    supersedes: str | None = None
    superseded_by: str | None = None
    rescued_from: str | None = None
    session_id: str | None = None


class NoteRecord(BaseModel):
    """Loaded representation of a single Markdown note inside the vault."""

    path: Path
    rel_path: str
    frontmatter: NoteFrontmatter
    body: str


class SearchHit(BaseModel):
    """Ranked search result produced by Tier 1 / Graphify / hybrid query backends."""

    note_id: str
    rel_path: str
    title: str
    note_type: NoteType
    status: str
    score: float
    snippet: str
    source: str = "tier1"
    links: list[str] = Field(default_factory=list)
