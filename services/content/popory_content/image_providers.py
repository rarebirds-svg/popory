# 상위 이미지·영상 모델 호출 — 비교 도구(scripts/compare_images.py·hook_clip.py)와, 썸네일·핵심 장면만 상위 모델로
# 만드는 경로가 함께 쓴다. 현행 무료 경로(Cloudflare klein-4b → 로컬)는 worker.py 에 그대로 있다.
#
# 후보 표기(spec): "종류:모델[@옵션]"
#   gemini:gemini-nano-banana-2.1@2K     Gemini API(키: GEMINI_API_KEY). 옵션 = 해상도(1K·2K·4K, 생략 시 1K)
#   openai:gpt-image-2.5-flare@medium    OpenAI Images API(키: OPENAI_API_KEY). 옵션 = 품질(low·medium·high…)
#   fal:<owner>/<app>                    fal.ai(키: FAL_KEY) — FLUX·Seedream·Qwen-Image 등 여러 모델을 키 하나로
#
# 요청 규격은 2026-11-29 각 공식 문서로 확인했다(ai.google.dev image-generation·veo, developers.openai.com
# images/generations, fal.ai sync run). 단가는 Google 만 공식 가격표(cloud.google.com/vertex-ai/generative-ai/pricing)를
# 직접 확인했고 나머지는 제3자 자료의 어림값이다 — 쓰기 전에 각 사 요금표를 볼 것.
import base64
import os
import time
from urllib.parse import urlparse

import requests

TIMEOUT_SECONDS = int(os.environ.get("POPORY_IMAGE_PROVIDER_TIMEOUT", "180"))

# 화면 비율별 (가로, 세로, 비율 표기). 현행 Cloudflare 경로와 같은 치수다(롱폼 3:2, 쇼츠 2:3, 캐러셀 1:1).
SHAPES = {"landscape": (1536, 1024, "3:2"), "portrait": (1024, 1536, "2:3"), "square": (1024, 1024, "1:1")}

GEMINI_IMAGE_URL = "https://generativelanguage.googleapis.com/v1/models/{model}:generateContent"
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
OPENAI_IMAGE_URL = "https://api.openai.com/v1/images/generations"
FAL_RUN_URL = "https://fal.run/{model}"

# imageSize 를 받는 Gemini 이미지 모델(나머지는 1K 고정이라 보내면 안 된다).
_GEMINI_SIZED = ("gemini-nano-banana-2.1", "gemini-3.1-flash-image", "gemini-3-pro-image")
# 장당 단가($). Google 은 2026-11-27 공식 가격표 확인값.
_GEMINI_PRICE = {
    ("gemini-nano-banana-2.1", "1K"): 0.034, ("gemini-nano-banana-2.1", "2K"): 0.05,
    ("gemini-nano-banana-2.1", "4K"): 0.113,
    ("gemini-3.1-flash-lite-image", "1K"): 0.034,
    ("gemini-3.1-flash-image", "1K"): 0.067, ("gemini-3.1-flash-image", "2K"): 0.101,
    ("gemini-3-pro-image", "1K"): 0.134, ("gemini-3-pro-image", "2K"): 0.134,
}
# OpenAI 는 토큰 과금이라 품질별 어림값만(1024² 기준, 제3자 계산기). 3:2 는 이보다 1.5배쯤 든다.
_OPENAI_PRICE = {"low": 0.006, "medium": 0.013, "high": 0.053}
# 영상 초당 단가($) — Gemini API 의 Veo 는 소리가 항상 켜져 있어 '영상+소리' 단가가 적용된다(공식 가격표).
VEO_PRICE_PER_SEC = {
    ("veo-3.1-lite-generate-preview", "720p"): 0.05, ("veo-3.1-lite-generate-preview", "1080p"): 0.08,
    ("veo-3.1-fast-generate-preview", "720p"): 0.10, ("veo-3.1-fast-generate-preview", "1080p"): 0.12,
}


class ImageProviderError(Exception):
    """후보 하나를 만들지 못한 이유(키 없음·거절·형식 불일치). 비교 페이지에 그대로 싣는다."""


def parse_spec(spec: str) -> tuple[str, str, str]:
    """"gemini:gemini-nano-banana-2.1@2K" → ("gemini", "gemini-nano-banana-2.1", "2K")."""
    kind, _, rest = spec.strip().partition(":")
    model, _, option = rest.partition("@")
    if not kind or not model:
        raise ImageProviderError(f"후보 표기가 틀림: {spec!r} — '종류:모델[@옵션]' 형식")
    return kind.lower(), model, option


_KEYS = {"gemini": "GEMINI_API_KEY", "openai": "OPENAI_API_KEY", "fal": "FAL_KEY"}


def missing_key(spec: str) -> "str | None":
    """이 후보를 부르는 데 필요한 키가 없으면 그 환경변수 이름, 있으면 None."""
    kind = parse_spec(spec)[0]
    env = _KEYS.get(kind)
    if env is None:
        raise ImageProviderError(f"모르는 종류: {kind!r} — 가능: {', '.join(_KEYS)}")
    return None if os.environ.get(env) else env


def cost_usd(spec: str, shape: str = "landscape") -> "float | None":
    """장당 어림 단가($). 모르면 None — 0 으로 보이면 무료로 오해한다."""
    kind, model, option = parse_spec(spec)
    if kind == "gemini":
        return _GEMINI_PRICE.get((model, option or "1K"))
    if kind == "openai":
        base = _OPENAI_PRICE.get(option or "medium")
        return None if base is None else round(base * (1.0 if shape == "square" else 1.5), 4)
    return None


def _fail(label: str, resp) -> ImageProviderError:
    body = " ".join((resp.text or "").split())[:300]
    return ImageProviderError(f"{label} → {resp.status_code} {body}")


def _post(url: str, label: str, **kw):
    try:
        return requests.post(url, timeout=TIMEOUT_SECONDS, **kw)
    except requests.RequestException as e:
        raise ImageProviderError(f"{label}: 요청 실패 — {e}") from e


def _gemini_image(model: str, option: str, prompt: str, shape: str) -> bytes:
    config: dict = {"aspectRatio": SHAPES[shape][2]}
    if model in _GEMINI_SIZED:
        config["imageSize"] = option or "1K"
    resp = _post(GEMINI_IMAGE_URL.format(model=model), model,
                 headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]},
                 json={"contents": [{"parts": [{"text": prompt}]}],
                       "generationConfig": {"imageConfig": config}})
    if resp.status_code != 200:
        raise _fail(model, resp)
    try:
        for part in resp.json()["candidates"][0]["content"]["parts"]:
            inline = part.get("inlineData") or part.get("inline_data")
            if inline and inline.get("data"):
                return base64.b64decode(inline["data"])
    except (KeyError, IndexError, TypeError, ValueError):
        pass
    raise ImageProviderError(f"{model}: 응답에 이미지 없음 — {' '.join(resp.text.split())[:200]}")


def _openai_image(model: str, option: str, prompt: str, shape: str) -> bytes:
    width, height, _ = SHAPES[shape]
    resp = _post(OPENAI_IMAGE_URL, model,
                 headers={"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"},
                 json={"model": model, "prompt": prompt, "size": f"{width}x{height}",
                       "quality": option or "medium", "output_format": "jpeg"})
    if resp.status_code != 200:
        raise _fail(model, resp)
    try:
        return base64.b64decode(resp.json()["data"][0]["b64_json"])
    except (KeyError, IndexError, TypeError, ValueError) as e:
        raise ImageProviderError(f"{model}: 응답에 이미지 없음") from e


def _fal_image(model: str, prompt: str, shape: str) -> bytes:
    width, height, _ = SHAPES[shape]
    resp = _post(FAL_RUN_URL.format(model=model), model,
                 headers={"Authorization": f"Key {os.environ['FAL_KEY']}"},
                 json={"prompt": prompt, "image_size": {"width": width, "height": height}})
    if resp.status_code != 200:
        raise _fail(model, resp)
    try:
        url = resp.json()["images"][0]["url"]
    except (KeyError, IndexError, TypeError, ValueError) as e:
        # 입력·출력 모양은 모델마다 다르다 — 이 모델은 images[].url 을 주지 않는다.
        raise ImageProviderError(f"{model}: 응답에 images[0].url 없음(모델별 규격 확인)") from e
    if not str(url).startswith("https://"):
        raise ImageProviderError(f"{model}: 이미지 주소가 https 가 아님")
    try:
        got = requests.get(url, timeout=TIMEOUT_SECONDS)
    except requests.RequestException as e:
        raise ImageProviderError(f"{model}: 이미지 내려받기 실패 — {e}") from e
    if got.status_code != 200 or not got.content:
        raise ImageProviderError(f"{model}: 이미지 내려받기 {got.status_code}")
    return got.content


def generate(spec: str, prompt: str, shape: str = "landscape") -> bytes:
    """후보 하나로 이미지 한 장(바이트). 실패하면 ImageProviderError(이유)."""
    if shape not in SHAPES:
        raise ImageProviderError(f"모르는 화면 비율: {shape}")
    kind, model, option = parse_spec(spec)
    env = missing_key(spec)
    if env:
        raise ImageProviderError(f"{env} 미설정")
    if kind == "gemini":
        return _gemini_image(model, option, prompt, shape)
    if kind == "openai":
        return _openai_image(model, option, prompt, shape)
    return _fal_image(model, prompt, shape)


def image_to_video(image: bytes, prompt: str, *, model: str = "veo-3.1-lite-generate-preview",
                   portrait: bool = False, seconds: int = 6, resolution: str = "720p",
                   mime: str = "image/png", poll_seconds: float = 10.0, max_wait: float = 600.0,
                   sleep=time.sleep) -> bytes:
    """정지 이미지 한 장을 짧은 영상(MP4 바이트)으로 — Gemini API 의 Veo(이미지→영상).

    1080p 는 8초만 된다(문서). 오래 걸리는 작업이라 접수 후 끝날 때까지 상태를 묻는다."""
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise ImageProviderError("GEMINI_API_KEY 미설정")
    if resolution == "1080p" and seconds != 8:
        raise ImageProviderError("1080p 는 8초 길이만 지원한다")
    headers = {"x-goog-api-key": key}
    body = {"instances": [{"prompt": prompt,
                           "image": {"inlineData": {"mimeType": mime, "data": base64.b64encode(image).decode()}}}],
            "parameters": {"aspectRatio": "9:16" if portrait else "16:9", "durationSeconds": seconds,
                           "resolution": resolution}}
    resp = _post(f"{GEMINI_BASE}/models/{model}:predictLongRunning", model, headers=headers, json=body)
    if resp.status_code != 200:
        raise _fail(model, resp)
    try:
        name = resp.json()["name"]
    except (KeyError, TypeError, ValueError) as e:
        raise ImageProviderError(f"{model}: 작업 이름 없음") from e
    waited = 0.0
    while True:
        try:
            status = requests.get(f"{GEMINI_BASE}/{name}", headers=headers, timeout=60)
        except requests.RequestException as e:
            raise ImageProviderError(f"{model}: 상태 조회 실패 — {e}") from e
        if status.status_code != 200:
            raise _fail(f"{model} 상태 조회", status)
        data = status.json()
        if data.get("done"):
            break
        if waited >= max_wait:
            raise ImageProviderError(f"{model}: {int(max_wait)}초 안에 끝나지 않음(작업 {name})")
        sleep(poll_seconds)
        waited += poll_seconds
    if data.get("error"):
        raise ImageProviderError(f"{model}: {str(data['error'])[:300]}")
    try:
        uri = data["response"]["generateVideoResponse"]["generatedSamples"][0]["video"]["uri"]
    except (KeyError, IndexError, TypeError) as e:
        raise ImageProviderError(f"{model}: 응답에 영상 주소 없음 — {str(data)[:200]}") from e
    return _download_google(uri, headers, model)


def _is_google_api(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return url.startswith("https://") and (host == "googleapis.com" or host.endswith(".googleapis.com"))


def _download_google(uri: str, headers: dict, label: str, max_hops: int = 3) -> bytes:
    """응답에 든 주소에서 파일을 받는다. **API 키는 Google API 호스트로만 보낸다** — 주소는 응답 본문에서 온 값이고,
    requests 는 리다이렉트를 따라갈 때 Authorization 만 떼고 다른 헤더는 그대로 넘긴다. 리다이렉트를 직접 따라가며
    다른 호스트로 넘어가면 키를 뺀다."""
    if not _is_google_api(uri):
        raise ImageProviderError(f"{label}: 영상 주소가 Google API 호스트가 아님")
    url = uri
    for _ in range(max_hops + 1):
        try:
            got = requests.get(url, headers=headers if _is_google_api(url) else None,
                               timeout=TIMEOUT_SECONDS, allow_redirects=False)
        except requests.RequestException as e:
            raise ImageProviderError(f"{label}: 영상 내려받기 실패 — {e}") from e
        if got.status_code in (301, 302, 303, 307, 308):
            url = str(getattr(got, "headers", {}).get("Location") or "")
            if not url.startswith("https://"):
                raise ImageProviderError(f"{label}: 영상 주소 리다이렉트가 https 가 아님")
            continue
        if got.status_code != 200 or not got.content:
            raise ImageProviderError(f"{label}: 영상 내려받기 {got.status_code}")
        return got.content
    raise ImageProviderError(f"{label}: 영상 주소 리다이렉트가 너무 많음")
