from popory_content.video_prompt import append_description_cta
from popory_content.youtube_rules import (
    CHAPTER_HEADER,
    attach_chapters,
    build_chapters,
    check_package,
    fmt_ts,
    insert_chapters,
    normalize_tags,
    strip_chapters,
    validate_chapters,
)


def _scenes(*caps):
    return [{"caption": c, "narration": "n", "image_prompt": "p"} for c in caps]


def test_fmt_ts():
    assert fmt_ts(0) == "0:00"
    assert fmt_ts(65.9) == "1:05"
    assert fmt_ts(3723) == "1:02:03"


def test_build_chapters_merges_same_caption_and_starts_at_zero():
    ch = build_chapters(_scenes("훅", "원칙 1", "원칙 1", "정리"), [0.4, 30, 60, 90], 120)
    assert ch == [(0.0, "훅"), (30, "원칙 1"), (90, "정리")]
    assert validate_chapters(ch, 120) == []


def test_build_chapters_folds_short_chapter_into_previous():
    ch = build_chapters(_scenes("훅", "짧음", "본문", "끝"), [0, 30, 35, 80], 100)
    assert ch == [(0.0, "훅"), (35, "본문"), (80, "끝")]


def test_build_chapters_short_first_chapter_keeps_zero():
    ch = build_chapters(_scenes("훅", "본문", "중간", "끝"), [0, 5, 40, 80], 100)
    assert ch[0] == (0.0, "훅")
    assert validate_chapters(ch, 100) == []


def test_validate_chapters_rules():
    assert any("최소 3개" in p for p in validate_chapters([(0, "a"), (20, "b")], 60))
    assert any("0:00" in p for p in validate_chapters([(1, "a"), (20, "b"), (40, "c")], 60))
    assert any("최소 10초" in p for p in validate_chapters([(0, "a"), (20, "b"), (55, "c")], 60))


def test_insert_chapters_goes_before_cta_and_is_idempotent():
    desc = append_description_cta("책 요약 첫 줄.")
    ch = [(0.0, "훅"), (30.0, "본문"), (90.0, "정리")]
    out = insert_chapters(desc, ch)
    assert out.startswith("책 요약 첫 줄.")
    assert out.index(CHAPTER_HEADER) < out.index("▶ 구독")
    assert "0:00 훅\n0:30 본문\n1:30 정리" in out
    again = insert_chapters(out, [(0.0, "훅"), (40.0, "본문"), (95.0, "정리")])
    assert again.count(CHAPTER_HEADER) == 1
    assert "0:40 본문" in again and "0:30 본문" not in again
    assert strip_chapters(out) == desc


def test_attach_chapters_skips_when_rules_fail():
    meta = {"description": append_description_cta("요약.")}
    out = attach_chapters(meta, _scenes("a", "b"), {"scene_starts": [0, 30], "total_seconds": 60})
    assert out["chapters"]["status"] == "skipped"
    assert CHAPTER_HEADER not in out["description"]


def test_attach_chapters_ok_and_unavailable():
    meta = {"description": "요약."}
    out = attach_chapters(dict(meta), _scenes("a", "b", "c"), {"scene_starts": [0, 30, 60], "total_seconds": 90})
    assert out["chapters"]["status"] == "ok"
    assert out["chapters"]["items"] == [["0:00", "a"], ["0:30", "b"], ["1:00", "c"]]
    assert attach_chapters(dict(meta), _scenes("a"), {})["chapters"]["status"] == "unavailable"


def test_normalize_tags():
    tags = ["#돈의 심리학", "돈의심리학", "모건 하우절", *[f"t{i}" for i in range(20)]]
    out = normalize_tags(tags)
    assert out[:2] == ["돈의 심리학", "모건 하우절"]
    assert len(out) == 15
    assert normalize_tags(None) == []


def test_check_package_flags_korean_rules():
    meta = {
        "title": "월급의 절반을 매달 꼬박꼬박 저축해도 끝내 부자가 되지 못하는 사람들의 공통된 습관 — 모건 하우절의 돈의 심리학",
        "thumbnail_copy": "부자가 되지 못하는 습관",
        "description": "모건 하우절의 돈의 심리학 요약입니다.\n두 번째 줄.",
        "search_queries": ["돈의 심리학 요약", "모건 하우절 복리"],
    }
    issues = check_package(meta)["issues"]
    joined = "\n".join(issues)
    assert "데스크톱" in joined
    assert "모바일" in joined
    assert "4어절" in joined
    assert "부자" in joined and "반복" in joined
    assert "검색어 2개" in joined
    assert "복리" in joined


def test_check_package_clean():
    meta = {
        "title": "20년 복리가 만든 차이 — 돈의 심리학",
        "thumbnail_copy": "버틴 사람만 남는다",
        "description": "모건 하우절 돈의 심리학 요약. 복리와 인내가 부를 만드는 이유.",
        "search_queries": ["돈의 심리학 요약", "모건 하우절", "복리 인내"],
    }
    assert check_package(meta)["issues"] == []
    # 쇼츠는 검색어를 요구하지 않는다
    assert check_package({"title": "t", "thumbnail_copy": "x"}, shorts=True)["issues"] == []
