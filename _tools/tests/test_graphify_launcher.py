"""The launcher must make Graphify ask Ollama for JSON mode."""

from __future__ import annotations

from typing import Any

import pytest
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


def _call(client: _FakeClient) -> None:
    kwargs = {"model": "m", "messages": [{"role": "system", "content": "s"}, {}], "max_completion_tokens": 10}
    llm._call_ollama_native(client, "http://127.0.0.1:11434/v1", kwargs, "user", [])


def test_forcing_json_mode_twice_is_harmless(monkeypatch) -> None:
    monkeypatch.setattr(llm, "_call_ollama_native", llm._call_ollama_native)
    graphify_launcher.force_json_mode()
    graphify_launcher.force_json_mode()
    client = _FakeClient()

    _call(client)

    assert client.bodies[0]["format"] == "json"


def test_a_post_set_on_the_client_is_restored_even_when_the_request_fails(monkeypatch) -> None:
    monkeypatch.setattr(llm, "_call_ollama_native", llm._call_ollama_native)
    graphify_launcher.force_json_mode()
    client = _FakeClient()

    def failing_post(url: str, **options: Any) -> Any:
        raise RuntimeError("boom")

    client.post = failing_post  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        _call(client)

    assert vars(client)["post"] is failing_post


def test_a_format_chosen_by_graphify_is_kept(monkeypatch) -> None:
    def native(client: Any) -> None:
        client.post("url", body={"format": {"type": "object"}}, cast_to=object)

    monkeypatch.setattr(llm, "_call_ollama_native", native)
    graphify_launcher.force_json_mode()
    client = _FakeClient()

    llm._call_ollama_native(client)

    assert client.bodies[0]["format"] == {"type": "object"}
