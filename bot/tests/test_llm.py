import pytest

from lib import llm


class FakeResponse:
    def __init__(self, content, status_code=200):
        self.status_code = status_code
        self._content = content
        self.text = str(content)

    def json(self):
        if self.status_code >= 400:
            return {"error": self._content}
        return {"choices": [{"message": {"content": self._content}}]}


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls += 1
        return self.responses.pop(0)


SCHEMA = {
    "type": "object",
    "required": ["title"],
    "properties": {"title": {"type": "string"}},
}


def test_validate_reports_missing_required():
    errors = llm._validate({}, SCHEMA)
    assert any("missing required property" in error for error in errors)


def test_validate_accepts_matching_object():
    assert llm._validate({"title": "ok"}, SCHEMA) == []


def test_chat_requires_api_key(monkeypatch):
    monkeypatch.delenv("ZAI_API_KEY", raising=False)
    with pytest.raises(llm.LLMError, match="ZAI_API_KEY"):
        llm.chat([{"role": "user", "content": "hi"}])


def test_get_key_reads_environment(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    assert llm.get_key() == "test-key"


def test_get_key_returns_none_when_unset(monkeypatch):
    monkeypatch.delenv("ZAI_API_KEY", raising=False)
    assert llm.get_key() is None


def test_chat_returns_plain_text_without_schema(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    client = FakeClient([FakeResponse("hello")])
    assert llm.chat([{"role": "user", "content": "hi"}], client=client) == "hello"
    assert client.calls == 1


def test_chat_retries_once_on_invalid_json(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    client = FakeClient([FakeResponse("not json"), FakeResponse('{"title": "ok"}')])

    result = llm.chat([{"role": "user", "content": "hi"}], SCHEMA, client=client)

    assert result == {"title": "ok"}
    assert client.calls == 2


def test_chat_retries_once_on_schema_mismatch(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    client = FakeClient([FakeResponse("{}"), FakeResponse('{"title": "ok"}')])

    result = llm.chat([{"role": "user", "content": "hi"}], SCHEMA, client=client)

    assert result == {"title": "ok"}
    assert client.calls == 2


def test_chat_raises_after_two_invalid_replies(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    client = FakeClient([FakeResponse("nope"), FakeResponse("still nope")])

    with pytest.raises(llm.LLMError):
        llm.chat([{"role": "user", "content": "hi"}], SCHEMA, client=client)
    assert client.calls == 2
