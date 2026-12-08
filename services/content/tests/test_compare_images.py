# compare_images.py · hook_clip.py — 후보 준비·페이지 구성·실패 표시·비용 확인. 네트워크 없이 돈다.
import importlib.util
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image


def _load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parent.parent / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ci = _load("compare_images")
hc = _load("hook_clip")


def _png(size=(1536, 1024), color=(40, 80, 120)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def test_default_candidates_start_with_current_pipeline():
    assert ci.DEFAULT_CANDIDATES[0] == "cf:klein-4b" and "local" in ci.DEFAULT_CANDIDATES   # 기준이 맨 앞
    assert ci.describe("cf:klein-4b", "landscape") == ("Cloudflare klein-4b (현행)", "$0 (무료 한도)")
    assert ci.describe("gemini:gemini-nano-banana-2.1@2K", "landscape") == ("gemini:gemini-nano-banana-2.1@2K", "약 $0.050")
    assert ci.describe("fal:owner/app", "landscape")[1] == "단가 미확인"
    assert len(ci.PROMPTS) >= 6 and all("text" not in p.replace("no text", "") for p in ci.PROMPTS)


def test_run_builds_grid_and_lists_candidates_that_could_not_run(monkeypatch, tmp_path):
    monkeypatch.delenv("POPORY_CONTENT_KEY_FILE", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    prompts_seen = []

    def generate(spec, prompt, shape):
        prompts_seen.append(prompt)
        if "second" in prompt:
            raise ci.ip.ImageProviderError("gemini → 429 <quota>")
        return _png()

    monkeypatch.setattr(ci.ip, "generate", generate)
    extra = tmp_path / "yt"
    extra.mkdir()
    (extra / "1.png").write_bytes(_png((1280, 720)))
    made, failed = ci.run(["first scene", "second scene"],
                          ["cf:klein-4b", "gemini:gemini-nano-banana-2.1", "openai:gpt-image-2.5-flare@medium"],
                          [f"유튜브={extra}"], "landscape", tmp_path)
    assert made == 2 and failed == 2
    page = (tmp_path / "index.html").read_text(encoding="utf-8")
    # 영상과 같은 조건 — 인물 정책 접미사가 붙은 프롬프트로 만든다
    assert all(len(p) > len("first scene") for p in prompts_seen)
    assert "만들지 못한 후보" in page and "POPORY_CONTENT_KEY_FILE" in page and "OPENAI_API_KEY 미설정" in page
    assert "&lt;quota&gt;" in page                                  # 한 장만 실패하면 그 칸에 이유를 적는다
    assert "유튜브" in page and "1280×720" in page and "약 $0.034" in page
    assert (tmp_path / "c2_p1.png").exists() and (tmp_path / "c2_p1_s.jpg").exists()


def test_broken_bytes_are_reported_not_saved(tmp_path):
    with pytest.raises(ci.Skip, match="읽지 못함"):
        ci.save_image(b"not an image", tmp_path, "x")
    with pytest.raises(ci.Skip):
        ci.load_extra("이름만")


def test_hook_clip_shows_cost_and_needs_yes(monkeypatch, tmp_path, capsys):
    img = tmp_path / "a.png"
    img.write_bytes(_png((64, 64)))
    called = []
    monkeypatch.setattr(hc.ip, "image_to_video", lambda *a, **k: called.append(k) or b"MP4")
    monkeypatch.setattr("sys.argv", ["hook_clip.py", "--image", str(img), "--prompt", "push in"])
    hc.main()
    out = capsys.readouterr().out
    assert "약 $0.30" in out and "--yes" in out and called == []    # 6초 × $0.05 — 확인 전에는 만들지 않는다
    assert hc.estimate("veo-3.1-lite-generate-preview", "1080p", 8) == 0.64
    assert hc.estimate("some-new-model", "720p", 6) is None


def test_look_both_makes_two_columns_per_candidate(monkeypatch, tmp_path):
    """--look both: 후보마다 화풍 지시 없음/있음 두 열 — 지시의 효과만 따로 본다."""
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    prompts_seen = []
    monkeypatch.setattr(ci.ip, "generate", lambda spec, prompt, shape: prompts_seen.append(prompt) or _png())
    made, failed = ci.run(["An old desk by a window"], ["gemini:gemini-nano-banana-2.1"], [], "landscape",
                          tmp_path, look="both")
    assert made == 2 and failed == 0
    assert ["high contrast" in p for p in prompts_seen] == [False, True]
    assert all(p.rstrip().endswith("objects and light.") for p in prompts_seen)   # 인물 정책은 둘 다 붙는다
    page = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert "화풍 지시 없음" in page and "화풍 지시 있음" in page


def test_look_defaults_to_pipeline_condition(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    prompts_seen = []
    monkeypatch.setattr(ci.ip, "generate", lambda spec, prompt, shape: prompts_seen.append(prompt) or _png())
    ci.run(["An old desk by a window"], ["gemini:gemini-nano-banana-2.1"], [], "landscape", tmp_path)
    ci.run(["An old desk by a window"], ["gemini:gemini-nano-banana-2.1"], [], "landscape", tmp_path, look="off")
    assert ["high contrast" in p for p in prompts_seen] == [True, False]
