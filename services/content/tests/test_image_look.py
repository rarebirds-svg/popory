# 장면 배경 화풍 지시(image_look)와 워커 연결을 검증한다 — 장면·썸네일이 같은 룩을 받는지, 끄면 예전과 같은지.
from io import BytesIO

import pytest
from PIL import Image

from popory_content import image_look as il
from popory_content import video_prompt as vp
from popory_content import worker
from popory_content.image_review import apply_people_policy, has_person
from popory_content.options import STYLE


def _png() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (8, 8), (1, 2, 3)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _no_real_review(monkeypatch):
    """_safe_image 가 실제 claude CLI 로 이미지 검수를 돌리지 않게 한다(CLI 가 있는 환경에선 실제 호출이 일어난다)."""
    monkeypatch.setattr(worker, "review_image", lambda img, job_id="?": (True, ""))


class _CF:
    def __init__(self, content):
        self.content, self.payloads = content, []

    def post_for_bytes(self, path, json=None):
        self.payloads.append(json)
        return self.content


def test_look_appended_for_photo_only():
    out = il.apply_look("An old desk by a window, photorealistic, cinematic.", "photo")
    assert out.startswith("An old desk by a window, photorealistic, cinematic.")
    assert "high contrast" in out and "directional light" in out
    assert out.count("..") == 0
    for style in ("illust", "watercolor", "minimal", None, "nope"):
        assert il.apply_look("p", style) == "p"            # 실사가 아니면 화풍과 부딪치므로 붙이지 않는다


def test_looks_only_for_known_styles():
    assert set(il.LOOKS) <= set(STYLE)


def test_look_has_no_person_words():
    """룩 문구에 사람을 뜻하는 단어가 있으면 모든 프롬프트가 '사람 있음'으로 분류돼 인물 정책이 틀어진다."""
    for look in il.LOOKS.values():
        assert not has_person(look)
    assert not has_person(il.apply_look("A stack of old books on a table", "photo"))


def test_look_disabled_by_env_switch(monkeypatch):
    monkeypatch.setattr(il, "ENABLED", False)
    assert il.apply_look("p", "photo") == "p"


def test_look_skipped_when_prompt_would_exceed_limit():
    long_prompt = "a " * 600
    assert il.apply_look(long_prompt, "photo", max_len=1100) == long_prompt
    assert il.apply_look("short", "photo", max_len=1100) != "short"
    assert il.apply_look("", "photo") == ""


def test_safe_image_applies_look_before_people_policy(monkeypatch, tmp_path):
    monkeypatch.setattr(worker, "CF_QUOTA_FILE", tmp_path / "cf_quota.json")
    client = _CF(_png())
    worker._safe_image(client, "A stack of old books", "j1", None, "landscape", look="photo")
    sent = client.payloads[0]["prompt"]
    assert sent == apply_people_policy(il.apply_look("A stack of old books", "photo"))
    assert "high contrast" in sent and sent.rstrip().endswith("objects and light.")


def test_safe_image_without_look_is_unchanged(monkeypatch, tmp_path):
    """캐러셀처럼 look 을 넘기지 않는 호출은 예전 프롬프트 그대로다."""
    monkeypatch.setattr(worker, "CF_QUOTA_FILE", tmp_path / "cf_quota.json")
    client = _CF(_png())
    worker._safe_image(client, "p", "j1", None, "square")
    assert client.payloads[0]["prompt"] == apply_people_policy("p")


def test_safe_image_keeps_room_for_policy_and_anchor(monkeypatch, tmp_path):
    """긴 프롬프트에 룩까지 붙여 라우트 상한을 넘기면 400 으로 그림이 빈다 — 그럴 땐 룩을 포기한다."""
    monkeypatch.setattr(worker, "CF_QUOTA_FILE", tmp_path / "cf_quota.json")
    client = _CF(_png())
    long_prompt = "wide view of a harbor at dusk, " * 36          # 약 1100자
    worker._safe_image(client, long_prompt, "j1", None, "landscape", look="photo")
    sent = client.payloads[0]["prompt"]
    assert "high contrast" not in sent and len(sent) <= worker.CF_PROMPT_MAX


def test_light_shot_gets_look_too(monkeypatch, tmp_path):
    """장면 안 추가 컷(검수 생략 경로)에도 같은 룩이 붙는다."""
    monkeypatch.setattr(worker, "CF_QUOTA_FILE", tmp_path / "cf_quota.json")
    monkeypatch.setattr(worker, "review_image", lambda *a, **k: pytest.fail("사람 없는 추가 컷은 검수하지 않는다"))
    client = _CF(_png())
    worker._safe_image(client, "An empty harbor", "j1", None, "landscape", light=True, look="photo")
    assert "high contrast" in client.payloads[0]["prompt"]


def test_thumbnail_gets_same_look_as_scenes(monkeypatch, tmp_path):
    """썸네일과 장면 배경은 같은 스타일 키를 받아 같은 룩으로 나온다."""
    seen = []
    monkeypatch.setattr(worker, "_safe_image",
                        lambda client, p, job_id, anchor, shape, light=False, look=None: seen.append((shape, look)))
    monkeypatch.setattr(worker, "render_thumbnail",
                        lambda copy, prompt, out, portrait=False, image_fetcher=None: image_fetcher(prompt))
    worker._maybe_put_thumbnail(object(), "j1", {"thumbnail_copy": "c", "thumbnail_image_prompt": "p"},
                                portrait=True, look="photo")
    assert seen == [("portrait", "photo")]


def test_prompts_ask_every_scene_for_thumbnail_grade_image():
    """대본 규칙: 롱폼·쇼츠 모두 장면 그림에 썸네일과 같은 기준(주인공 하나·빛·대비와 깊이)을 건다."""
    for sp in (vp.build_video_system_prompt([], scene_count=8), vp.build_shorts_system_prompt([], scene_count=5)):
        assert vp.IMAGE_LOOK_RULE in sp
        assert sp.count("썸네일로 써도 될 한 장") == 1
    for needle in ("주인공 하나", "빛", "대비와 깊이", "thumbnail_image_prompt"):
        assert needle in vp.IMAGE_LOOK_RULE
