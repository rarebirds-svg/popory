# image_providers — 후보 표기 해석, 요청 본문(공식 문서 규격), 응답 해석, 단가, 이미지→영상 흐름. 네트워크 없이 돈다.
import base64

import pytest

from popory_content import image_providers as ip


class _R:
    def __init__(self, status=200, data=None, text="", content=b""):
        self.status_code, self._data, self.text, self.content = status, data, text, content

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data


def test_parse_spec_and_missing_key(monkeypatch):
    assert ip.parse_spec("gemini:gemini-nano-banana-2.1@2K") == ("gemini", "gemini-nano-banana-2.1", "2K")
    assert ip.parse_spec("fal:owner/app") == ("fal", "owner/app", "")
    with pytest.raises(ip.ImageProviderError):
        ip.parse_spec("nonsense")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    assert ip.missing_key("openai:gpt-image-2.5-flare") == "OPENAI_API_KEY"
    assert ip.missing_key("gemini:gemini-nano-banana-2.1") is None
    with pytest.raises(ip.ImageProviderError, match="모르는 종류"):
        ip.missing_key("midjourney:v9")


def test_cost_is_none_when_unknown_not_zero():
    assert ip.cost_usd("gemini:gemini-nano-banana-2.1") == 0.034        # 생략하면 1K
    assert ip.cost_usd("gemini:gemini-nano-banana-2.1@2K") == 0.05
    assert ip.cost_usd("openai:gpt-image-2.5-flare@medium", "square") == 0.013
    assert ip.cost_usd("openai:gpt-image-2.5-flare@medium", "landscape") == pytest.approx(0.0195)
    assert ip.cost_usd("fal:owner/app") is None                         # 모르면 0 이 아니라 None — 무료로 오해하지 않게
    assert ip.cost_usd("gemini:some-new-model") is None


def test_gemini_image_request_and_response(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    seen = {}

    def post(url, timeout=None, headers=None, json=None):
        seen.update(url=url, headers=headers, body=json)
        return _R(data={"candidates": [{"content": {"parts": [
            {"text": "here"}, {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(b"PNG").decode()}}]}}]})

    monkeypatch.setattr(ip.requests, "post", post)
    assert ip.generate("gemini:gemini-nano-banana-2.1@2K", "a desk", "portrait") == b"PNG"
    assert seen["url"].endswith("/v1/models/gemini-nano-banana-2.1:generateContent")
    assert seen["headers"] == {"x-goog-api-key": "k"}
    assert seen["body"]["generationConfig"]["imageConfig"] == {"aspectRatio": "2:3", "imageSize": "2K"}
    # 1K 고정 모델에는 imageSize 를 보내지 않는다
    ip.generate("gemini:gemini-3.1-flash-lite-image", "a desk")
    assert seen["body"]["generationConfig"]["imageConfig"] == {"aspectRatio": "3:2"}


def test_openai_image_request_and_response(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk")
    seen = {}

    def post(url, timeout=None, headers=None, json=None):
        seen.update(url=url, headers=headers, body=json)
        return _R(data={"data": [{"b64_json": base64.b64encode(b"JPG").decode()}]})

    monkeypatch.setattr(ip.requests, "post", post)
    assert ip.generate("openai:gpt-image-2.5-flare@high", "a desk") == b"JPG"
    assert seen["url"] == "https://api.openai.com/v1/images/generations"
    assert seen["headers"] == {"Authorization": "Bearer sk"}
    assert seen["body"] == {"model": "gpt-image-2.5-flare", "prompt": "a desk", "size": "1536x1024",
                            "quality": "high", "output_format": "jpeg"}


def test_fal_image_downloads_only_https_result(monkeypatch):
    monkeypatch.setenv("FAL_KEY", "f")
    seen = {}

    def post(url, timeout=None, headers=None, json=None):
        seen.update(url=url, headers=headers, body=json)
        return _R(data={"images": [{"url": seen.get("result", "https://cdn.example/a.png")}]})

    monkeypatch.setattr(ip.requests, "post", post)
    monkeypatch.setattr(ip.requests, "get", lambda url, timeout=None: _R(content=b"IMG"))
    assert ip.generate("fal:owner/app", "a desk", "square") == b"IMG"
    assert seen["url"] == "https://fal.run/owner/app" and seen["headers"] == {"Authorization": "Key f"}
    assert seen["body"]["image_size"] == {"width": 1024, "height": 1024}
    seen["result"] = "http://insecure.example/a.png"
    with pytest.raises(ip.ImageProviderError, match="https"):
        ip.generate("fal:owner/app", "a desk")


def test_errors_carry_status_and_reason(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr(ip.requests, "post", lambda *a, **k: _R(status=429, text="quota   exceeded\n"))
    with pytest.raises(ip.ImageProviderError, match="429 quota exceeded"):
        ip.generate("gemini:gemini-nano-banana-2.1", "x")
    monkeypatch.setattr(ip.requests, "post", lambda *a, **k: _R(data={"candidates": [{"content": {"parts": [{"text": "no"}]}}]}))
    with pytest.raises(ip.ImageProviderError, match="이미지 없음"):
        ip.generate("gemini:gemini-nano-banana-2.1", "x")
    monkeypatch.delenv("GEMINI_API_KEY")
    with pytest.raises(ip.ImageProviderError, match="GEMINI_API_KEY"):
        ip.generate("gemini:gemini-nano-banana-2.1", "x")


def test_image_to_video_submits_polls_and_downloads(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    seen = {"gets": []}

    def post(url, timeout=None, headers=None, json=None):
        seen.update(url=url, body=json)
        return _R(data={"name": "models/veo/operations/op1"})

    states = [{"done": False}, {"done": True, "response": {"generateVideoResponse": {
        "generatedSamples": [{"video": {"uri": "https://generativelanguage.googleapis.com/v1beta/files/v:download"}}]}}}]

    def get(url, headers=None, timeout=None, allow_redirects=None):
        seen["gets"].append(url)
        if url.endswith("/op1"):
            return _R(data=states.pop(0))
        return _R(content=b"MP4")

    slept = []
    monkeypatch.setattr(ip.requests, "post", post)
    monkeypatch.setattr(ip.requests, "get", get)
    out = ip.image_to_video(b"IMG", "slow push-in", portrait=True, sleep=slept.append)
    assert out == b"MP4" and slept == [10.0]
    assert seen["url"].endswith("/v1beta/models/veo-3.1-lite-generate-preview:predictLongRunning")
    inst = seen["body"]["instances"][0]
    assert inst["prompt"] == "slow push-in"
    assert inst["image"] == {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(b"IMG").decode()}}
    assert seen["body"]["parameters"] == {"aspectRatio": "9:16", "durationSeconds": 6, "resolution": "720p"}
    assert seen["gets"][-1] == "https://generativelanguage.googleapis.com/v1beta/files/v:download"


class _Redirect(_R):
    def __init__(self, location):
        super().__init__(status=302)
        self.headers = {"Location": location}


def test_video_download_never_sends_the_key_to_another_host(monkeypatch):
    # 내려받을 주소는 응답 본문에서 온 값이다 — Google API 호스트가 아니면 받지 않고, 리다이렉트로 다른 호스트에
    # 넘어가면 키를 뺀다(requests 는 Authorization 만 떼고 x-goog-api-key 는 그대로 넘긴다).
    headers = {"x-goog-api-key": "SECRET"}
    with pytest.raises(ip.ImageProviderError, match="Google API"):
        ip._download_google("https://evil.example/v.mp4", headers, "veo")
    with pytest.raises(ip.ImageProviderError, match="Google API"):
        ip._download_google("http://generativelanguage.googleapis.com/v.mp4", headers, "veo")
    with pytest.raises(ip.ImageProviderError, match="Google API"):
        ip._download_google("https://googleapis.com.evil.example/v.mp4", headers, "veo")
    seen = []

    def get(url, headers=None, timeout=None, allow_redirects=None):
        seen.append((url, headers, allow_redirects))
        if "googleapis.com" in url:
            return _Redirect("https://storage.example/signed/v.mp4")
        return _R(content=b"MP4")

    monkeypatch.setattr(ip.requests, "get", get)
    assert ip._download_google("https://generativelanguage.googleapis.com/f:download", headers, "veo") == b"MP4"
    assert seen[0] == ("https://generativelanguage.googleapis.com/f:download", headers, False)
    assert seen[1] == ("https://storage.example/signed/v.mp4", None, False)      # 다른 호스트에는 키 없이
    monkeypatch.setattr(ip.requests, "get", lambda *a, **k: _Redirect("http://plain.example/v.mp4"))
    with pytest.raises(ip.ImageProviderError, match="https"):
        ip._download_google("https://generativelanguage.googleapis.com/f:download", headers, "veo")


def test_image_to_video_rejects_1080p_shorter_than_8s_and_times_out(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    with pytest.raises(ip.ImageProviderError, match="8초"):
        ip.image_to_video(b"IMG", "x", seconds=6, resolution="1080p")
    monkeypatch.setattr(ip.requests, "post", lambda *a, **k: _R(data={"name": "models/veo/operations/op1"}))
    monkeypatch.setattr(ip.requests, "get", lambda *a, **k: _R(data={"done": False}))
    with pytest.raises(ip.ImageProviderError, match="끝나지 않음"):
        ip.image_to_video(b"IMG", "x", max_wait=20, sleep=lambda s: None)
