# 두 사람 대화 형식 — 대본 파싱·화자 표시 보존·무대 그림판·목소리 짝 폴백을 본다.
import json

import pytest

from popory_content import dialogue, dialogue_video, rerender, script_review, stage, video
from popory_content.contract import ContractError

A, B = {"who": "주인", "text": "스무 해 만에 걸어 나왔습니다."}, {"who": "손님", "text": "어떻게 버텼을까요?"}


def _out(scenes, meta=None):
    return (f"<scenes_json>{json.dumps(scenes, ensure_ascii=False)}</scenes_json>"
            f"<video_meta>{json.dumps(meta or {'title': 't', 'description': 'd'}, ensure_ascii=False)}</video_meta>")


def test_parse_keeps_speakers_and_adds_labelled_ending():
    scenes, meta = dialogue.parse_dialogue(_out([{"caption": "출소", "turns": [A, B], "board": {"type": "stat", "value": "20년", "label": "수감"}}]),
                                           ending_cta=True)
    assert dialogue.turns(scenes[0]["narration"]) == [("주인", A["text"]), ("손님", B["text"])]
    assert dialogue.CAST_NOTE in meta["description"]
    assert dialogue.is_dialogue(scenes) and "구독" in scenes[-1]["narration"] and scenes[0]["board"]["value"] == "20년"
    assert "구독" not in dialogue.parse_dialogue(_out([{"caption": "출소", "turns": [A, B]}]))[0][-1]["narration"]


@pytest.mark.parametrize("scenes", [
    [{"caption": "c", "turns": [B, A]}],                       # 손님이 먼저
    [{"caption": "c", "turns": [A]}],                          # 혼자 말함
    [{"caption": "c", "turns": [{"who": "해설", "text": "x"}]}], [{"caption": "c"}], []])
def test_parse_rejects(scenes):
    with pytest.raises(ContractError):
        dialogue.parse_dialogue(_out(scenes))


def test_plain_script_is_not_dialogue():
    assert not dialogue.is_dialogue([{"narration": "그는 이렇게 말했습니다. 주인: 없음"}])


def test_hook_rewrite_only_changes_first_turn():
    scenes = [{"narration": dialogue.join([("주인", "옛 첫 문장."), ("손님", "정말요?")])}]
    view = dialogue.hook_view(scenes)
    view[0]["narration"] = "새 첫 문장.\n이어지는 말."
    dialogue.apply_hook(scenes, view)
    assert dialogue.turns(scenes[0]["narration"]) == [("주인", "새 첫 문장. 이어지는 말."), ("손님", "정말요?")]


def test_board_survives_review_and_rerender():
    scenes = [{"caption": "c", "narration": "주인: 범트에 갔습니다.", "board": {"type": "quote", "text": "범트에서", "source": ""}}]
    script_review.apply_fixes(scenes, {}, [{"from": "범트", "to": "버몬트"}])
    assert scenes[0]["board"] == {"type": "quote", "text": "버몬트에서", "source": ""}
    assert rerender.scene_records(scenes)[0]["board"] == scenes[0]["board"]


@pytest.mark.parametrize("board", [None, {"type": "stat", "value": "많음"}, {"type": "timeline", "items": [{"when": "1", "what": "a"}]},
                                   {"type": "relation", "people": [{"name": "가"}, {"name": "나"}], "links": [{"from": "가", "to": "다"}]}, {"type": "x"}])
def test_bad_board_is_dropped(board):
    assert stage.normalize_board(board) is None


def test_board_items_appear_in_order_and_all_by_the_end():
    got = [stage.reveal_step(u, 6, 4) for u in range(6)]
    assert got == sorted(got) and got[0] == 1 and got[-1] == 4


def test_gaps_are_longer_after_questions():
    assert dialogue_video._gaps([("주인", "a."), ("주인", "b?"), ("손님", "c."), ("주인", "d.")]) == [
        dialogue_video.SAME_GAP, dialogue_video.ASK_GAP, dialogue_video.TURN_GAP]
    assert dialogue_video.SCENE_GAP > video.XFADE_TD


def test_voice_pair_fallback_is_whole_video(monkeypatch, tmp_path):
    used = []
    monkeypatch.setattr(dialogue_video, "SYNTH_WAIT", 0)

    def synth(text, voice, speaking_rate):
        used.append(voice)
        return None if voice == "bad" else b"x"
    monkeypatch.setattr(video, "synthesize", synth)
    monkeypatch.setattr(video, "_to_wav", lambda p: p)
    monkeypatch.setattr(video, "_decode_pcm", lambda p: b"")
    units = [[("주인", "가."), ("손님", "나.")]]
    assert dialogue_video._synth_all(units, ("good", "bad"), tmp_path) is None      # 한 사람만 되면 통째로 버린다
    assert len(dialogue_video._synth_all(units, ("g1", "g2"), tmp_path)[0]) == 2
    monkeypatch.setattr(video, "TMP", tmp_path)
    monkeypatch.setattr(dialogue_video, "VOICE_PAIRS", [("bad", "bad")])
    with pytest.raises(video.VideoError):
        dialogue_video.render([{"narration": "주인: 가.\n손님: 나."}], job_id="j", image_fetcher=None, portrait=False, tts_stats={})
    assert "say" not in used


def test_bad_voice_setting_uses_defaults():
    assert dialogue_video.parse_pairs("하나뿐") == dialogue_video.parse_pairs(None)
    assert dialogue_video.parse_pairs("a,b;c,d") == [("a", "b"), ("c", "d")]


def _tone(seconds, amp=8000):
    import math
    from array import array
    return array("h", [int(amp * math.sin(i * 0.05)) for i in range(int(seconds * 24000))]).tobytes()


@pytest.mark.parametrize("head", [0.0, 0.06, 0.48])
def test_leading_silence_is_trimmed_to_a_fixed_length(head):
    # 2026-12-25 맥미니 실측: 문장 앞 무음이 0.06~0.48초로 제각각이라 자막이 말보다 먼저 나왔다.
    click = _tone(0.005) if head > 0.4 else b""
    raw = click + bytes(int(head * 24000) * 2) + _tone(1.0) + bytes(int(0.6 * 24000) * 2)
    got = len(dialogue_video._trim(raw)) / 2 / 24000
    want = min(head, dialogue_video.HEAD_KEEP) + 1.0 + dialogue_video.TAIL_KEEP
    assert abs(got - want) < 0.03


def test_soft_first_sound_is_kept_and_silence_only_is_untouched():
    soft = _tone(0.1, amp=120)            # 큰 소리보다 약 36dB 작은 첫소리
    assert len(dialogue_video._trim(bytes(9600) + soft + _tone(1.0))) / 2 / 24000 > 1.1
    assert dialogue_video._trim(bytes(4800)) == bytes(4800)


@pytest.mark.parametrize("breath", [0.3, 0.8])
def test_breath_before_speech_is_cut_but_first_consonant_stays(breath):
    # 숨소리는 여린 말소리만큼 커서(-30dB 안팎) 크기로는 못 가른다.
    import random
    from array import array
    rng = random.Random(1)

    def noise(seconds, amp):
        return array("h", [int(rng.gauss(0, amp)) for _ in range(int(seconds * 24000))]).tobytes()
    raw = bytes(4800) + noise(breath, 200) + noise(0.08, 1200) + _tone(1.0) + noise(0.5, 150)
    got = len(dialogue_video._trim(raw)) / 2 / 24000
    assert 1.0 + 0.08 + 0.10 <= got <= 1.0 + dialogue_video.ONSET_KEEP + dialogue_video.HEAD_KEEP + 0.36


def test_too_long_shorts_script_is_rejected_but_longform_is_not():
    # 2026-12-25 첫 쇼츠는 613자로 94.7초가 되어 공개 기준(90초)에 걸렸다.
    long = {"caption": "출소", "turns": [A, B, {"who": "주인", "text": "가" * dialogue.SHORTS_MAX_CHARS}]}
    with pytest.raises(ContractError, match="너무 김"):
        dialogue.parse_dialogue(_out([long]))
    assert dialogue.parse_dialogue(_out([long]), ending_cta=True)[0]
