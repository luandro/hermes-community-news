"""Vision captions: no-key / no-image grace, Z.AI image_url request shape."""

from __future__ import annotations

import json

from lib import vision


class FakeResponse:
    def __init__(self, content="Uma casa simples.", status_code=200):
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
        self.calls = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "json": json})
        return self.responses.pop(0)


def test_caption_images_without_key_returns_none(monkeypatch):
    monkeypatch.delenv("ZAI_API_KEY", raising=False)
    client = FakeClient([FakeResponse()])
    article = {"images": json.dumps(["https://example.test/a.jpg"])}

    assert vision.caption_images(article, client=client) is None
    assert client.calls == []


def test_caption_images_without_images_returns_none(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    client = FakeClient([FakeResponse()])

    assert vision.caption_images({"images": None}, client=client) is None
    assert client.calls == []


def test_caption_images_posts_image_url_and_returns_captions(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    monkeypatch.delenv("CN_VISION_MODEL", raising=False)
    client = FakeClient([FakeResponse("Uma praça com pessoas.")])
    article = {"images": json.dumps(["https://example.test/a.jpg"])}

    captions = vision.caption_images(article, client=client)

    assert captions == ["Uma praça com pessoas."]
    sent = client.calls[0]["json"]
    assert sent["model"] == "glm-4.6v"
    content = sent["messages"][0]["content"]
    assert any(part["type"] == "image_url" for part in content)
    assert content[-1]["image_url"]["url"] == "https://example.test/a.jpg"
    text = content[0]["text"].lower()
    assert "blind" in text
    assert "brazilian portuguese" in text


def test_caption_images_model_error_returns_none(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    client = FakeClient([FakeResponse("boom", status_code=500)])
    article = {"images": json.dumps(["https://example.test/a.jpg"])}

    assert vision.caption_images(article, client=client) is None


def test_caption_images_uses_configured_model(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    monkeypatch.setenv("CN_VISION_MODEL", "glm-custom-v")
    client = FakeClient([FakeResponse("ok")])

    vision.caption_images(
        {"images": json.dumps(["https://example.test/a.jpg"])}, client=client
    )

    assert client.calls[0]["json"]["model"] == "glm-custom-v"
