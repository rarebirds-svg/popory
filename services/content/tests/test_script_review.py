# 대본 오탈자·고유명사 검수 — 치환 목록만 받아 보수적으로 적용하고, 검수기 실패는 fail-open.
from popory_content import script_review as sr
from popory_content.generate import GenerateError


def _scenes():
    return [
        {"caption": "범트의 청소부", "narration": "미국 범트의 작은 마을에 주유소 직원이 살았습니다. 그는 구제욱가게에서 옷을 샀죠.",
         "image_prompt": "x", "card": {"type": "quote", "text": "불은 보이지 않는다", "source": "모건 하우절"}},
        {"caption": "결론", "narration": "불을 지키는 건 태도입니다.", "image_prompt": "y"},
    ]


def test_parse_fixes_reads_tag_and_drops_noise():
    out = sr._parse_fixes('잡담 <script_fixes>[{"from":"범트","to":"버몬트","reason":"지명"},{"from":"","to":"x"},{"from":"a","to":"a"},"bad"]</script_fixes>')
    assert out == [{"from": "범트", "to": "버몬트", "reason": "지명"}]


def test_apply_fixes_touches_scenes_meta_and_cards_but_ignores_unknown_strings():
    scenes, meta = _scenes(), {"title": "범트 청소부의 비밀 — 돈의 심리학", "tags": ["범트", "돈"], "description": "범트 이야기"}
    applied = sr.apply_fixes(scenes, meta, [
        {"from": "범트", "to": "버몬트", "reason": ""},
        {"from": "구제욱가게", "to": "구제 옷가게", "reason": ""},
        {"from": "불", "to": "부", "reason": ""},          # 1글자 — 너무 짧아 버린다
        {"from": "하버드", "to": "예일", "reason": ""},     # 대본에 없음 — 무시
    ])
    assert [a["from"] for a in applied] == ["범트", "구제욱가게"]
    assert scenes[0]["caption"] == "버몬트의 청소부"
    assert "버몬트" in scenes[0]["narration"] and "구제 옷가게" in scenes[0]["narration"]
    assert meta["title"].startswith("버몬트") and meta["tags"] == ["버몬트", "돈"] and "버몬트" in meta["description"]
    assert scenes[0]["card"]["text"] == "불은 보이지 않는다"   # 1글자 치환은 적용 안 됨


def test_review_script_applies_runner_fixes(monkeypatch):
    monkeypatch.setattr(sr, "ENABLED", True)
    seen = {}

    def runner(*, system_prompt, user_msg, parse, **kw):
        seen["tools"] = kw.get("allowed_tools")
        assert "범트" in user_msg and "[장면 1 카드]" in user_msg
        return parse('<script_fixes>[{"from":"범트","to":"버몬트","reason":"지명"}]</script_fixes>')
    scenes, meta = _scenes(), {"title": "범트", "tags": []}
    result = sr.review_script(scenes, meta, job_id="j1", runner=runner)
    assert result["status"] == "ok" and result["fixes"][0]["to"] == "버몬트"
    assert scenes[0]["caption"] == "버몬트의 청소부" and meta["title"] == "버몬트"
    assert "WebSearch" in seen["tools"]   # 출판 표기 확인용


def test_review_script_fail_open(monkeypatch):
    monkeypatch.setattr(sr, "ENABLED", True)

    def boom(**kw):
        raise GenerateError("cli down")
    scenes, meta = _scenes(), {"title": "범트"}
    result = sr.review_script(scenes, meta, runner=boom)
    assert result["status"] == "unavailable" and "cli down" in result["error"]
    assert scenes[0]["caption"] == "범트의 청소부"   # 원문 보존


def test_review_script_disabled(monkeypatch):
    monkeypatch.setattr(sr, "ENABLED", False)
    assert sr.review_script(_scenes(), {}, runner=lambda **kw: 1/0)["status"] == "disabled"


def _board_scene(board, narration="주인: 대사입니다."):
    return [{"caption": "c", "narration": narration, "board": board}]


def _fix(src, dst):
    return {"from": src, "to": dst, "reason": ""}


def test_fix_spanning_board_cells_reaches_the_screen():
    # 2026-12-30 「부의 본능」 쇼츠: 고침이 적용됐다고 기록됐는데 화면 글은 그대로였다.
    scenes = _board_scene({"type": "stat", "value": "500만 원 → 50억 원", "label": "결혼 비용까지 아껴 만든 종잣돈"})
    fx = _fix("500만 원 → 50억 원 / 결혼 비용까지 아껴 만든 종잣돈", "500만 원 → 50억 원 / 본인이 밝힌 투자 성과")
    assert sr.apply_fixes(scenes, {}, [fx]) == [fx]
    assert scenes[0]["board"] == {"type": "stat", "value": "500만 원 → 50억 원", "label": "본인이 밝힌 투자 성과"}


def test_fix_can_shorten_a_timeline_and_match_part_of_a_board():
    scenes = _board_scene({"type": "timeline", "title": "두 번 무너진 투자자", "items": [
        {"when": "처음", "what": "종잣돈"}, {"when": "정점", "what": "50억"}, {"when": "추락", "what": "날림"}]})
    fx = _fix("두 번 무너진 투자자 / 처음 / 종잣돈 / 정점 / 50억 / 추락 / 날림", "초기 실패 / 신용 매수 / 큰 손실 / 아파트 / 손해")
    assert sr.apply_fixes(scenes, {}, [fx]) == [fx]
    assert scenes[0]["board"] == {"type": "timeline", "title": "초기 실패", "items": [
        {"when": "신용 매수", "what": "큰 손실"}, {"when": "아파트", "what": "손해"}]}

    scenes = _board_scene({"type": "keypoints", "title": "그는 누구인가", "items": ["경영학과", "재무관리 전공", "금융업"]})
    sr.apply_fixes(scenes, {}, [_fix("/ 재무관리 전공 /", "/ 대학원 재무관리 전공 /")])
    assert scenes[0]["board"]["items"] == ["경영학과", "대학원 재무관리 전공", "금융업"]


def test_spanning_fix_runs_before_single_cell_fix():
    scenes = _board_scene({"type": "timeline", "title": "여름", "items": [
        {"when": "7월 12일", "what": "일기가 멈추다"}, {"when": "7월 25일", "what": "별세"}]})
    fixes = [_fix("일기가 멈추다", "일기가 끊기다"), _fix("7월 12일 / 일기가 멈추다", "7월 / 일기가 멈추다")]
    assert sr.apply_fixes(scenes, {}, fixes) == fixes
    assert scenes[0]["board"]["items"][0] == {"when": "7월", "what": "일기가 끊기다"}


def test_board_that_cannot_hold_the_fix_is_removed():
    # 숫자 그림판에서 숫자가 사라졌거나, 화면에서 잘릴 만큼 길면 그림판을 뺀다.
    for dst in ("투자는 심리게임이다 / 그가 남긴 대표작", "13권 / " + "아주 긴 설명 " * 8):
        scenes = _board_scene({"type": "stat", "value": "13권", "label": "300만 부 넘게 팔림"})
        assert sr.apply_fixes(scenes, {}, [_fix("13권 / 300만 부 넘게 팔림", dst)])
        assert "board" not in scenes[0]


def test_number_card_is_shown_to_reviewer_and_fixed():
    scenes = [{"caption": "c", "narration": "n", "card": {"type": "stat", "value": "20년", "label": "공장을 붙든 시간"}}]
    assert "20년 / 공장을 붙든 시간" in sr._script_text(scenes, {})
    sr.apply_fixes(scenes, {}, [_fix("20년", "21년")])
    assert scenes[0]["card"]["value"] == "21년"


def test_fix_seen_in_script_but_not_replaceable_is_not_reported_as_applied():
    # 줄 표시까지 넣어 적으면 보이기만 하고 바꿀 칸이 없다 — 적용됐다고 하면 안 된다.
    scenes = _board_scene({"type": "stat", "value": "20년", "label": "버틴 시간"})
    assert sr.apply_fixes(scenes, {}, [_fix("[장면 1 그림판] 20년", "[장면 1 그림판] 21년")]) == []
