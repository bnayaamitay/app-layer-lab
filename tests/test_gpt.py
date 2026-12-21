# tests/test_gpt.py
"""
Tests for the GPT component (server.call_gpt) without a real API key and
without network: the Gemini client is replaced by a small fake.

Run (from the project root):
    python -m pytest tests/
"""
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import server  # noqa: E402


class FakeModels:
    """Stands in for client.models of google-genai. Remembers every call and
    answers with `text`, or raises `error` if one is set."""

    def __init__(self, text=None, error=None):
        self.text, self.error, self.calls = text, error, []

    def generate_content(self, *, model, contents, config=None):
        """Record the call; return an object with .text, or raise self.error."""
        self.calls.append({"model": model, "contents": contents})
        if self.error:
            raise self.error
        return SimpleNamespace(text=self.text)


@pytest.fixture
def fake_gemini(monkeypatch):
    """Install a fake Gemini client and a dummy key; return its FakeModels."""
    models = FakeModels(text="answer from gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key")
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.setattr(server, "_gemini_client", None)  # drop a client cached by another test
    monkeypatch.setattr(server, "_make_gemini_client",
                        lambda key: SimpleNamespace(models=models))
    return models


def gpt(prompt="hello"):
    """Send one gpt request through handle_request (no caching); return the response."""
    return server.handle_request(
        {"mode": "gpt", "data": {"prompt": prompt}, "options": {"cache": False}},
        server.LRUCache(8))


def test_without_key_the_stub_answers(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    response = gpt("abc")
    assert response["ok"] is True and response["result"].startswith("[GPT-STUB]")


def test_empty_key_counts_as_no_key(monkeypatch):
    # The .env file ships with an empty GEMINI_API_KEY= line.
    monkeypatch.setenv("GEMINI_API_KEY", "  ")
    assert gpt()["result"].startswith("[GPT-STUB]")


def test_with_key_the_prompt_goes_to_gemini(fake_gemini):
    response = gpt("כתוב תקציר קצר על רשת מחשבים")
    assert response["ok"] is True and response["result"] == "answer from gemini"
    assert fake_gemini.calls[0]["contents"] == "כתוב תקציר קצר על רשת מחשבים"
    assert fake_gemini.calls[0]["model"] == server.DEFAULT_GEMINI_MODEL


def test_model_can_be_chosen_in_env(fake_gemini, monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "some-other-model")
    gpt()
    assert fake_gemini.calls[0]["model"] == "some-other-model"


def test_api_failure_is_an_error_response_not_a_crash(fake_gemini):
    fake_gemini.error = RuntimeError("quota exceeded")
    response = gpt()
    assert response["ok"] is False and response["error"].startswith("GPT error:")
    assert "quota exceeded" in response["error"]


def test_api_failure_is_not_cached(fake_gemini):
    cache = server.LRUCache(8)
    request = {"mode": "gpt", "data": {"prompt": "hi"}, "options": {"cache": True}}
    fake_gemini.error = RuntimeError("temporary")
    assert server.handle_request(request, cache)["ok"] is False
    fake_gemini.error = None
    response = server.handle_request(request, cache)
    assert response["ok"] is True and response["meta"]["from_cache"] is False


def test_client_is_kept_alive_during_the_call(monkeypatch):
    """google-genai closes its HTTP connection when the Client object is
    garbage-collected. `make_client().models.generate_content(...)` drops the
    Client right after `.models`, so the real call failed with
    "client has been closed". This fake behaves the same way."""
    import gc

    class ClosingClient:
        """A fake client whose models stop working once the client object is
        garbage-collected, like the real google-genai Client."""

        def __init__(self):
            self.closed = [False]
            closed = self.closed

            class Models:
                def generate_content(self, *, model, contents, config=None):
                    gc.collect()
                    if closed[0]:
                        raise RuntimeError("Cannot send a request, as the client has been closed.")
                    return SimpleNamespace(text="ok")
            self.models = Models()

        def __del__(self):
            self.closed[0] = True

    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key")
    monkeypatch.setattr(server, "_gemini_client", None, raising=False)
    monkeypatch.setattr(server, "_make_gemini_client", lambda key: ClosingClient())
    assert gpt()["result"] == "ok"


def test_empty_answer_from_model_is_an_error(fake_gemini):
    fake_gemini.text = None   # e.g. the answer was blocked by a safety filter
    response = gpt()
    assert response["ok"] is False and response["error"].startswith("GPT error:")
