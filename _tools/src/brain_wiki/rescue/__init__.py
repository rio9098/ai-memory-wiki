"""Read-only multi-agent session rescue adapters and hybrid fallback pipeline."""

from __future__ import annotations

from brain_wiki.rescue.antigravity import AntigravityAdapter
from brain_wiki.rescue.base import RawSessionExtract, RescueAdapter, trim_turns
from brain_wiki.rescue.claude import ClaudeCodeAdapter
from brain_wiki.rescue.kilocode import KiloCodeAdapter
from brain_wiki.rescue.pipeline import RescuePipeline, default_adapters

__all__ = [
    "AntigravityAdapter",
    "ClaudeCodeAdapter",
    "KiloCodeAdapter",
    "RawSessionExtract",
    "RescueAdapter",
    "RescuePipeline",
    "default_adapters",
    "trim_turns",
]
