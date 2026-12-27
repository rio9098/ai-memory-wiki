"""Run the Graphify CLI with Ollama's JSON output mode switched on.

Local models sometimes stop partway through their JSON and report success, which
drops every note in that request. Graphify has no setting for JSON mode, so this
wraps its private Ollama call. Run with PYTHONHASHSEED set: otherwise Graphify
restarts itself in a new process and the wrapper is lost.
"""

from __future__ import annotations

from typing import Any


def force_json_mode() -> None:
    """Patch Graphify so every native Ollama request asks for ``format: json``."""
    from graphify import llm

    original = llm._call_ollama_native

    def call_with_json_mode(client: Any, *args: Any, **kwargs: Any) -> Any:
        post = client.post

        def post_json(url: str, *, body: dict[str, Any], **options: Any) -> Any:
            return post(url, body={**body, "format": "json"}, **options)

        client.post = post_json
        try:
            return original(client, *args, **kwargs)
        finally:
            del client.post

    llm._call_ollama_native = call_with_json_mode


def main() -> None:
    from graphify.__main__ import main as graphify_main

    force_json_mode()
    graphify_main()


if __name__ == "__main__":
    main()
