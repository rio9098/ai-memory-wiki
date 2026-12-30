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
    if getattr(original, "_forces_json_mode", False):
        return

    def call_with_json_mode(client: Any, *args: Any, **kwargs: Any) -> Any:
        post = client.post
        own_post = vars(client).get("post")

        def post_json(url: str, *, body: dict[str, Any], **options: Any) -> Any:
            # A format Graphify sets itself (a stricter schema, say) wins.
            return post(url, body={"format": "json", **body}, **options)

        client.post = post_json
        try:
            return original(client, *args, **kwargs)
        finally:
            if own_post is None:
                del client.post
            else:
                client.post = own_post

    call_with_json_mode._forces_json_mode = True  # type: ignore[attr-defined]
    llm._call_ollama_native = call_with_json_mode


def main() -> None:
    from graphify.__main__ import main as graphify_main

    force_json_mode()
    graphify_main()


if __name__ == "__main__":
    main()
