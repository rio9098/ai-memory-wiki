"""The launcher must make Graphify ask Ollama for JSON mode."""

from __future__ import annotations

from typing import Any

from graphify import llm

from brain_wiki import graphify_launcher


class _FakeClient:
    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []

    def post(self, url: str, *, body: dict[str, Any], cast_to: type) -> dict[str, Any]:
        self.bodies.append(body)
        return {"message": {"content": "{}"}, "done_reason": "stop"}


def test_launcher_forces_json_mode_on_graphify_ollama_requests(monkeypatch) -> None:
    # Fails if a Graphify upgrade renames or reshapes the private function being patched.
    monkeypatch.setattr(llm, "_call_ollama_native", llm._call_ollama_native)
    graphify_launcher.force_json_mode()
    client = _FakeClient()
    kwargs = {"model": "m", "messages": [{"role": "system", "content": "s"}, {}], "max_completion_tokens": 10}

    llm._call_ollama_native(client, "http://127.0.0.1:11434/v1", kwargs, "user", [])
    llm._call_ollama_native(client, "http://127.0.0.1:11434/v1", kwargs, "user", [])

    assert [body["format"] for body in client.bodies] == ["json", "json"]
    assert "post" not in vars(client)  # the client is left as it was
