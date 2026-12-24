"""Shared pytest fixtures for brain-wiki tests."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

REAL_VAULT_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def tmp_vault(tmp_path: Path) -> Path:
    """Create an isolated temporary vault mirroring the real vault layout."""
    vault = tmp_path / "vault"
    subdirs = [
        "active",
        "tasks",
        "projects",
        "knowledge",
        "raw",
        "_index/graphify-out",
        "_schema/templates",
        "_schema/connectors/hermes",
    ]
    for subdir in subdirs:
        (vault / subdir).mkdir(parents=True, exist_ok=True)

    for schema_file in ("agents.yaml", "BRAIN_PROTOCOL.md"):
        src = REAL_VAULT_ROOT / "_schema" / schema_file
        shutil.copy2(src, vault / "_schema" / schema_file)

    return vault
