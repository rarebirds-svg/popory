# 상위 이미지 모델 스위치(POPORY_IMAGE_PROVIDER) — 켜면 영상·쇼츠 그림을 그 모델로 먼저 만들고, 실패·상한이면
# 예전 무료 경로로 물러난다. 실제 API 는 부르지 않는다(image_providers.generate 를 가짜로 바꾼다).
import json
from io import BytesIO

from PIL import Image

from popory_content import worker
from popory_content.image_providers import ImageProviderError

SPEC = "gemini:gemini-nano-banana-2.1"


def _png(color=(9, 9, 9)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, format="PNG")
    return buf.getvalue()


class _CF:
    def __init__(self, content):
        self.content, self.calls = content, 0

    def post_for_bytes(self, path, json=None):
        self.calls += 1
        return self.content


def _use(monkeypatch, tmp_path, generate, daily_max=60):
    monkeypatch.setattr(worker, "IMAGE_PROVIDER", SPEC)
    monkeypatch.setattr(worker, "IMAGE_PROVIDER_DAILY_MAX", daily_max)
    monkeypatch.setattr(worker, "CF_QUOTA_FILE", tmp_path / "cf_quota.json")
    monkeypatch.setattr(worker.image_providers, "generate", generate)


def test_off_by_default_uses_free_path(monkeypatch, tmp_path):
    monkeypatch.setattr(worker, "CF_QUOTA_FILE", tmp_path / "cf_quota.json")
    monkeypatch.setattr(worker.image_providers, "generate",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("스위치가 꺼져 있으면 부르지 않는다")))
    cf = _CF(_png())
    assert worker._generate_image(cf, "p", "j1", None, "landscape") == cf.content
    assert cf.calls == 1 and not worker.IMAGE_PROVIDER_FILE.exists()


def test_provider_first_for_video_shapes_and_counts(monkeypatch, tmp_path):
    seen = []
    premium = _png((1, 1, 1))
    _use(monkeypatch, tmp_path, lambda spec, prompt, shape: seen.append((spec, prompt, shape)) or premium)
    cf = _CF(_png())
    assert worker._generate_image(cf, "p", "j1", None, "landscape") == premium
    assert worker._generate_image(cf, "q", "j1", None, "portrait") == premium
    assert seen == [(SPEC, "p", "landscape"), (SPEC, "q", "portrait")] and cf.calls == 0
    assert json.loads(worker.IMAGE_PROVIDER_FILE.read_text())["count"] == 2


def test_carousel_and_unshaped_calls_stay_on_free_path(monkeypatch, tmp_path):
    _use(monkeypatch, tmp_path, lambda *a, **k: (_ for _ in ()).throw(AssertionError("캐러셀은 대상이 아니다")))
    cf = _CF(_png())
    assert worker._generate_image(cf, "p", "j1", None, "square") == cf.content
    assert worker._generate_image(cf, "p", "j1", None, None) == cf.content


def test_transient_failure_falls_back_for_that_image_only(monkeypatch, tmp_path):
    calls = {"n": 0}
    premium = _png((2, 2, 2))

    def generate(spec, prompt, shape):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ImageProviderError("gemini-nano-banana-2.1 → 503 overloaded")
        return premium

    _use(monkeypatch, tmp_path, generate)
    cf = _CF(_png())
    assert worker._generate_image(cf, "p", "j1", None, "landscape") == cf.content   # 이 장만 무료 경로
    assert worker._generate_image(cf, "p", "j1", None, "landscape") == premium      # 다음 장은 다시 시도
    assert calls["n"] == 2 and cf.calls == 1


def test_payment_or_auth_failure_stops_calling_for_the_day(monkeypatch, tmp_path):
    """크레딧 소진(402)·키 문제는 다시 불러도 같다 — 장면마다 헛호출하지 않고 그날은 무료 경로로 만든다."""
    calls = {"n": 0}

    def generate(spec, prompt, shape):
        calls["n"] += 1
        raise ImageProviderError("gemini-nano-banana-2.1 → 402 Your prepayment credits are depleted")

    _use(monkeypatch, tmp_path, generate)
    cf = _CF(_png())
    for _ in range(3):
        assert worker._generate_image(cf, "p", "j1", None, "landscape") == cf.content
    assert calls["n"] == 1 and cf.calls == 3
    assert json.loads(worker.IMAGE_PROVIDER_FILE.read_text())["down"] is True
    logged = "".join(p.read_text() for p in worker.LOGS_DIR.glob("*"))
    assert "image_provider_failed" in logged and "402" in logged


def test_missing_key_stops_calling_for_the_day(monkeypatch, tmp_path):
    monkeypatch.setattr(worker, "IMAGE_PROVIDER", SPEC)
    monkeypatch.setattr(worker, "CF_QUOTA_FILE", tmp_path / "cf_quota.json")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)          # 진짜 generate — 키가 없어 요청 전에 멈춘다
    cf = _CF(_png())
    assert worker._generate_image(cf, "p", "j1", None, "landscape") == cf.content
    assert json.loads(worker.IMAGE_PROVIDER_FILE.read_text())["down"] is True


def test_daily_cap_sends_the_rest_to_free_path(monkeypatch, tmp_path):
    calls = {"n": 0}
    premium = _png((3, 3, 3))

    def generate(spec, prompt, shape):
        calls["n"] += 1
        return premium

    _use(monkeypatch, tmp_path, generate, daily_max=2)
    cf = _CF(_png())
    got = [worker._generate_image(cf, "p", "j1", None, "landscape") for _ in range(4)]
    assert got == [premium, premium, cf.content, cf.content] and calls["n"] == 2


def test_state_resets_on_a_new_day(monkeypatch, tmp_path):
    premium = _png((4, 4, 4))
    _use(monkeypatch, tmp_path, lambda spec, prompt, shape: premium)
    worker.IMAGE_PROVIDER_FILE.write_text(json.dumps({"date": "2000-01-01", "count": 999, "down": True}))
    assert worker._generate_image(_CF(_png()), "p", "j1", None, "landscape") == premium


def test_broken_bytes_from_provider_fall_back(monkeypatch, tmp_path):
    _use(monkeypatch, tmp_path, lambda spec, prompt, shape: b"not an image")
    cf = _CF(_png())
    assert worker._generate_image(cf, "p", "j1", None, "landscape") == cf.content
    assert not worker.IMAGE_PROVIDER_FILE.exists()               # 못 쓴 그림은 세지 않고, 그날을 접지도 않는다
