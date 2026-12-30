"""Every provider the wiki offers must have what Graphify needs installed."""

from __future__ import annotations

import importlib

import pytest


# Graphify imports these lazily, so a missing one only shows up during `brain reindex`.
@pytest.mark.parametrize("package", ["openai", "anthropic"])
def test_graphify_backend_package_is_installed(package: str) -> None:
    assert importlib.import_module(package)
