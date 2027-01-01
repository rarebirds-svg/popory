# 영상 합성 테스트. _render_card 는 Pillow만 필요(항상 실행), render_video 스모크는 ffmpeg/say 필요(조건부).
import io
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from PIL import Image as _Image

from popory_content.video import (
    render_video,
    _render_card,
    _split_sentences,
    _spans_from_durations,
    _render_subtitle_png,
    _deepen_voice,
    FONT_PATH,
)
from popory_content import video as _video

_HAS_TOOLS = bool(shutil.which("ffmpeg") and shutil.which("say") and Path(FONT_PATH).exists())


def test_render_card_with_and_without_bg(tmp_path):
    buf = io.BytesIO()
    _Image.new("RGB", (320, 180), (200, 100, 50)).save(buf, format="PNG")
    bg = buf.getvalue()
    p1 = tmp_path / "with_bg.png"
    p2 = tmp_path / "no_bg.png"
    _render_card("챕터 제목", "지금 읽는 문장입니다.", p1, bg_image_bytes=bg)
    _render_card("챕터 제목", "지금 읽는 문장입니다.", p2, bg_image_bytes=None)
    assert p1.exists() and p1.stat().st_size > 1000
    assert p2.exists() and p2.stat().st_size > 1000


def test_render_card_corrupt_bytes_falls_back(tmp_path):
    # 깨진 이미지 바이트가 와도 크래시하지 않고 단색 카드로 폴백한다.
    out = tmp_path / "corrupt.png"
    _render_card("제목", "문장", out, bg_image_bytes=b"\x89PNG-not-a-real-image")
    assert out.exists() and out.stat().st_size > 1000


def test_split_sentences():
    assert _split_sentences("첫 문장이다. 둘째 문장! 셋째?") == ["첫 문장이다.", "둘째 문장!", "셋째?"]
    assert _split_sentences("  ") == []
    assert _split_sentences("문장 하나만") == ["문장 하나만"]


def test_split_sentences_keeps_decimals_intact():
    # 소수점에서 끊기면 tts 의 소수→한글 변환이 온전한 토큰을 못 받아 점을 흘린다(6.25→"육 이십오").
    assert _split_sentences("보상은 6.25개에서 3.125개로 줄었다. 다음.") == [
        "보상은 6.25개에서 3.125개로 줄었다.",
        "다음.",
    ]
    # 공백 없는 문장 경계는 계속 끊는다(뒤가 숫자가 아니면 문장 끝).
    assert _split_sentences("첫째다.둘째다.") == ["첫째다.", "둘째다."]


def test_spans_from_durations_track_real_audio_lengths():
    # 자막 타이밍은 문장별 실측 길이를 그대로 따른다(글자수 추정 아님). 문장 사이 gap만큼 띄움.
    spans = _spans_from_durations([2.0, 3.0, 1.0], 0.5)
    assert len(spans) == 3
    assert spans[0][0] == 0.0
    # 비마지막 문장은 다음 문장 시작까지(갭 포함) 자막 유지 → 깜빡임 없음
    assert abs(spans[0][1] - 2.5) < 1e-6     # 0+2.0+0.5
    assert abs(spans[1][0] - 2.5) < 1e-6
    assert abs(spans[1][1] - 6.0) < 1e-6     # 2.5+3.0+0.5
    assert abs(spans[2][0] - 6.0) < 1e-6
    assert abs(spans[2][1] - 7.0) < 1e-6     # 마지막은 발화 끝(뒤 갭 없음)
    # 각 문장 자막의 시작 간격은 실측 길이+gap을 정확히 반영(누적 드리프트 없음)
    assert abs((spans[1][0] - spans[0][0]) - (2.0 + 0.5)) < 1e-6
    assert abs((spans[2][0] - spans[1][0]) - (3.0 + 0.5)) < 1e-6


def test_spans_from_durations_single():
    assert _spans_from_durations([5.0], 0.5) == [(0.0, 5.0)]


def test_master_audio_copies_video(tmp_path, monkeypatch):
    # 마스터 단계는 오디오만 손댄다 — 비디오를 재인코딩하면 3세대 손실이 붙는다.
    cmds = []
    monkeypatch.setattr(_video, "_run", lambda cmd: cmds.append(cmd))
    _video._master_audio(tmp_path / "in.mp4", tmp_path / "out.mp4", None)
    cmd = cmds[0]
    assert "copy" in cmd and "libx264" not in cmd
    assert not any("scale=" in str(a) for a in cmd)


def test_master_audio_with_bgm_still_copies_video(tmp_path, monkeypatch):
    # BGM 이 붙어도 비디오는 copy 여야 한다(쇼츠 다운스케일 회귀 방지).
    cmds = []
    monkeypatch.setattr(_video, "_run", lambda cmd: cmds.append(cmd))
    _video._master_audio(tmp_path / "in.mp4", tmp_path / "out.mp4", tmp_path / "bgm.mp3")
    cmd = cmds[0]
    assert "copy" in cmd and "libx264" not in cmd
    assert not any("scale=" in str(a) for a in cmd)
    # loudnorm 뒤 48kHz 로 — 안 그러면 loudnorm 의 192kHz 출력 때문에 최종 AAC 가 96kHz 가 된다
    assert all("loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000" in " ".join(c) for c in cmds)


def test_x264_q_shorts_richer_than_longform():
    # 쇼츠(60초 상한)는 롱폼(10분)보다 후하게 — 1080×1920 에 구워 넣은 글자가 뭉개지지 않게.
    long_q, short_q = _video._x264_q(portrait=False), _video._x264_q(portrait=True)
    assert int(short_q[short_q.index("-crf") + 1]) < int(long_q[long_q.index("-crf") + 1])
    short_rate = int(short_q[short_q.index("-maxrate") + 1].rstrip("k"))
    long_rate = int(long_q[long_q.index("-maxrate") + 1].rstrip("k"))
    assert short_rate > long_rate
    # 60초 × maxrate 가 Cloudflare 업로드 한도(100MB)를 넘지 않아야 한다.
    assert short_rate * 60 / 8 / 1000 < 100


def test_bufsize_derives_from_maxrate():
    # env 로 maxrate 만 바꿔도 VBV 버퍼가 어긋나지 않는다.
    assert _video._bufsize("6000k") == "12000k"
    assert _video._bufsize("1200k") == "2400k"
    assert _video._bufsize("weird") == "weird"


def test_deepen_voice_disabled_returns_original(tmp_path, monkeypatch):
    monkeypatch.setattr(_video, "VOICE_DEEPEN_SEMITONES", 0.0)
    p = tmp_path / "0.mp3"
    p.write_bytes(b"x")
    assert _deepen_voice(p) == p          # 0이면 변형 안 함


def test_deepen_voice_builds_pitchdown_filter(tmp_path, monkeypatch):
    monkeypatch.setattr(_video, "VOICE_DEEPEN_SEMITONES", 2.0)
    cmds = []
    monkeypatch.setattr(_video, "_run", lambda cmd: cmds.append(cmd))
    src = tmp_path / "0.mp3"
    src.write_bytes(b"x")
    out = _deepen_voice(src)
    assert out.name == "0_deep.wav"        # 새 파일로 출력(무손실 — 문장 길이가 흐려지지 않게)
    af = cmds[0][cmds[0].index("-af") + 1]
    assert "asetrate" in af and "atempo" in af   # 피치 다운
    assert "treble" in af                         # 명료도(프레즌스) 복원
    assert "equalizer=f=350" in af                # 머드 컷


def test_render_subtitle_png_is_transparent(tmp_path):
    out = tmp_path / "sub.png"
    _render_subtitle_png("자막 문장입니다.", out)
    img = _Image.open(out)
    assert img.mode == "RGBA"           # 투명 오버레이용
    assert img.size == (1920, 1080)
    # 완전 투명이 아닌 픽셀(글자)이 존재
    assert img.getextrema()[3][1] > 0


def test_render_card_portrait_creates_correct_size(tmp_path):
    """portrait=True 시 1080×1920 PNG가 생성된다."""
    from popory_content.video import _render_card
    from PIL import Image
    out = tmp_path / "card.png"
    _render_card("제목", "자막 테스트 문장입니다.", out, portrait=True)
    img = Image.open(out)
    assert img.size == (1080, 1920)


def test_render_card_landscape_creates_correct_size(tmp_path):
    """기본(portrait=False)은 1920×1080을 유지한다."""
    from popory_content.video import _render_card
    from PIL import Image
    out = tmp_path / "card.png"
    _render_card("제목", "자막", out)
    img = Image.open(out)
    assert img.size == (1920, 1080)


def test_zoompan_filter_landscape_and_portrait():
    from popory_content.video import _zoompan_filter
    fl = _zoompan_filter(3.0, portrait=False)
    # 2배 수퍼샘플 캔버스에서 zoompan 후 최종 1920x1080으로 다운스케일
    assert "zoompan" in fl and "fps=30" in fl
    assert "s=3840x2160" in fl and "scale=1920:1080" in fl
    fp = _zoompan_filter(3.0, portrait=True)
    assert "s=2160x3840" in fp and "scale=1080:1920" in fp


def test_zoom_amplitude_holds_target_rate_on_long_scenes():
    from popory_content.video import _zoom_amplitude, ZOOM_RATE_PER_SEC
    # 왕복이라 장면 절반 만에 피크에 닿는다 → 초당 변화율 = amp / (dur/2).
    for dur in (20.0, 30.0, 44.6):
        rate = _zoom_amplitude(dur) / (dur / 2)
        assert abs(rate - ZOOM_RATE_PER_SEC) < 1e-9
    # 문제 영상 S10(44.6초)은 피크 1.156 — 검토 때 고른 B안(피크 1.16)과 같다.
    assert round(1 + _zoom_amplitude(44.6), 3) == 1.156


def test_zoom_amplitude_clamped_at_both_ends():
    from popory_content.video import _zoom_amplitude, ZOOM_SPAN_MIN, ZOOM_SPAN_MAX
    # 쇼츠처럼 짧은 장면은 목표 속도를 그대로 쓰면 폭이 거의 0이 된다 → 하한으로 받친다.
    assert _zoom_amplitude(7.0) == ZOOM_SPAN_MIN
    # 아주 긴 장면은 폭이 무한정 커져 1024px 원본이 뭉개진다 → 상한으로 막는다.
    assert _zoom_amplitude(60.0) == ZOOM_SPAN_MAX
    # 상한에 걸려도 기존(0.12를 장면 전체에 분산)보다는 여전히 빠르다.
    assert ZOOM_SPAN_MAX / 30.0 > 0.12 / 60.0


def test_zoompan_is_pingpong_returning_to_start():
    """짧은 장면(3초)은 장면 절반에서 한 번 되돌린다 — 주기가 곧 장면 길이(90프레임)."""
    from popory_content.video import _zoompan_filter, _MOTIONS, _zoom_amplitude
    amp = _zoom_amplitude(3.0)
    f_in = _zoompan_filter(3.0, variant=0)     # 넓게 시작 → 확대 → 복귀
    f_out = _zoompan_filter(3.0, variant=1)    # 확대로 시작 → 축소 → 복귀
    assert f"1.0+{amp:.4f}*(1-abs(1-2*mod(on,90)/90))" in f_in
    assert f"{1 + amp:.4f}-{amp:.4f}*(1-abs(1-2*mod(on,90)/90))" in f_out


def test_pan_headroom_uses_pixels_cover_crop_would_discard():
    from popory_content.video import _pan_headroom
    # 1024² 원본을 1920x1080에 커버하면 1.875배로 1920x1920이 되고 세로 840px이 잘린다.
    assert _pan_headroom((1024, 1024)) == 840
    # 세로형은 같은 원본에서 가로로 840px이 남는다.
    assert _pan_headroom((1024, 1024), portrait=True) == 840
    # 이미 16:9인 원본은 버려지는 여유가 없다 → 패닝 없음.
    assert _pan_headroom((1920, 1080)) == 0
    assert _pan_headroom(None) == 0


def test_pan_amplitude_capped_by_headroom_and_floor():
    from popory_content.video import _pan_amplitude, PAN_RATE_PX_PER_SEC, PAN_MIN_PX
    # 편도라 목표 속도 × 길이. 44.6초면 312px로 840px 여유 안에 들어간다.
    assert _pan_amplitude(44.6, 840) == int(PAN_RATE_PX_PER_SEC * 44.6)
    # 여유가 부족하면 여유까지만 — 확대를 더 하지 않기 위함.
    assert _pan_amplitude(44.6, 120) == 120
    # 여유가 아예 없으면(16:9 원본) 패닝 없음.
    assert _pan_amplitude(44.6, 0) == 0
    # 너무 짧으면 캔버스만 키우고 체감이 없으므로 걸지 않는다.
    assert _pan_amplitude(3.0, 840) == 0
    assert PAN_MIN_PX > 0


def test_zoompan_pans_with_crop_after_zoom():
    from popory_content.video import _zoompan_filter
    f = _zoompan_filter(20.0, variant=0, pan_px=140)
    # 캔버스가 패닝 여유만큼(수퍼샘플 기준 2배) 세로로 길어진다.
    assert "scale=3840:2440," in f and "s=3840x2440" in f
    # zoompan 이 먼저, crop 이 나중 — 순서가 뒤바뀌면 패닝이 얼어붙는다.
    assert f.index("zoompan") < f.index("crop")
    # crop 은 프레임 크기 창을 세로로 움직인다.
    assert "crop=3840:2160:0:'(ih-oh)*(t/20.000)'" in f
    # zoompan 의 s 는 입력과 같은 크기 — 다르면 종횡비가 눌린다.
    assert "s=3840x2160" not in f


def test_zoompan_without_headroom_keeps_old_chain():
    from popory_content.video import _zoompan_filter
    f = _zoompan_filter(20.0, variant=0, pan_px=0)
    assert "crop=" not in f                  # 패닝 여유가 없으면 crop 자체를 걸지 않는다
    assert "scale=3840:2160," in f and "s=3840x2160" in f


def test_zoompan_pan_direction_varies_by_variant():
    from popory_content.video import _zoompan_filter, _MOTIONS
    fwd = [m[2] for m in _MOTIONS]
    assert any(fwd) and not all(fwd)          # 정방향·역방향이 섞여 있다
    v_fwd = next(i for i, m in enumerate(_MOTIONS) if m[2])
    v_back = next(i for i, m in enumerate(_MOTIONS) if not m[2])
    assert "(t/20.000)'" in _zoompan_filter(20.0, variant=v_fwd, pan_px=140)
    assert "(1-t/20.000)'" in _zoompan_filter(20.0, variant=v_back, pan_px=140)


def test_render_card_canvas_and_scrim_flag(tmp_path):
    from popory_content.video import _render_card
    from PIL import Image
    import io
    buf = io.BytesIO()
    Image.new("RGB", (1024, 1024), (180, 180, 180)).save(buf, format="PNG")
    bg = buf.getvalue()
    out = tmp_path / "canvas.png"
    _render_card("", "", out, bg_image_bytes=bg, canvas=(1920, 1220), scrim=False)
    img = Image.open(out)
    assert img.size == (1920, 1220)          # 확장 캔버스로 커버 크롭
    # scrim=False 면 하단이 어두워지지 않는다(스크림은 화면 고정 오버레이가 담당).
    assert img.getpixel((960, 1215))[0] > 150


def test_render_scrim_png_is_bottom_gradient(tmp_path):
    from popory_content.video import _render_scrim_png
    from PIL import Image
    out = tmp_path / "scrim.png"
    _render_scrim_png(out)
    img = Image.open(out).convert("RGBA")
    assert img.size == (1920, 1080)
    assert img.getpixel((960, 100))[3] == 0        # 상단은 완전 투명
    assert img.getpixel((960, 1070))[3] > 150      # 하단은 진하게


def test_zoompan_variant_alternates_direction_and_anchor():
    from popory_content.video import _zoompan_filter, _MOTIONS
    # 인접 variant는 줌 방향이 서로 달라, 장면이 이어져도 같은 무빙이 반복되지 않는다.
    dirs = [m[0] for m in _MOTIONS]
    assert all(dirs[i] != dirs[i + 1] for i in range(len(dirs) - 1))
    assert dirs[-1] != dirs[0]  # 순환해도 이어붙지 않는다
    # 가로 기준점만 옮기고 세로는 항상 중앙 — 배경에 구워진 하단 스크림을 밀지 않기 위함.
    assert "*0.35'" in _zoompan_filter(3.0, variant=1)
    assert "*0.50'" in _zoompan_filter(3.0, variant=0)
    assert all("ih/zoom)*0.50'" in _zoompan_filter(3.0, variant=v) for v in range(len(_MOTIONS)))


def test_zoompan_variant_wraps_and_keeps_canvas_size():
    from popory_content.video import _zoompan_filter, _MOTIONS
    # variant는 장면 인덱스를 그대로 받으므로 길이를 넘어가면 순환한다.
    assert _zoompan_filter(3.0, variant=len(_MOTIONS)) == _zoompan_filter(3.0, variant=0)
    # 어떤 variant도 수퍼샘플 캔버스 크기를 바꾸지 않는다(렌더 비용이 장면마다 동일).
    for v in range(len(_MOTIONS)):
        assert "s=3840x2160" in _zoompan_filter(3.0, variant=v)


def test_xfade_graph_offsets_and_labels():
    from popory_content.video import _xfade_graph
    graph, vlabel, alabel = _xfade_graph([3.0, 4.0, 5.0], td=0.4)
    # 첫 전환 offset = 3.0-0.4 = 2.6, 둘째 = (3.0-0.4)+(4.0-0.4) = 2.6+3.6 = 6.2
    assert "offset=2.600" in graph
    assert "offset=6.200" in graph
    assert "acrossfade=d=0.4:c1=tri:c2=nofade" in graph       # 다음 장면 첫 단어를 페이드인하지 않는다
    assert vlabel == "v2" and alabel == "a2"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg 필요")
def test_scene_crossfade_keeps_next_scene_first_word_at_full_level(tmp_path):
    # 2026-11-01: 장면이 바뀔 때마다 첫 단어가 작게 들렸다 — 0.4초 겹침에서 다음 클립 소리를 0부터 키웠다.
    # 앞 클립 = 끝이 무음인 1초, 다음 클립 = 40ms 뒤 바로 말이 시작되는 1초. 겹친 뒤 첫 100ms 가 제 음량이어야 한다.
    import math
    import subprocess
    from array import array
    from popory_content.video import _xfade_graph
    graph, _, alabel = _xfade_graph([1.0, 1.0], td=0.4)
    afilter = [p for p in graph.split(";") if "acrossfade" in p][0]
    pcm = subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc=channel_layout=mono:sample_rate=24000:d=1",
        "-f", "lavfi", "-i", "aevalsrc='if(gt(t,0.04),0.5*sin(2*PI*200*t),0)':s=24000:d=1",
        "-filter_complex", afilter, "-map", f"[{alabel}]", "-f", "s16le", "-ac", "1", "-ar", "24000", "-"],
        capture_output=True, check=True).stdout
    s = array("h")
    s.frombytes(pcm)

    def rms(a, b):
        seg = s[int(a * 24000):int(b * 24000)]
        return math.sqrt(sum(x * x for x in seg) / len(seg))

    start = 0.6 + 0.04                                   # 다음 클립은 0.6초에 시작(1.0 - 0.4), 말은 40ms 뒤
    assert len(s) == pytest.approx(1.6 * 24000, abs=5)   # 겹침 길이는 그대로
    assert 20 * math.log10(rms(start, start + 0.1) / rms(1.3, 1.5)) > -1.0


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg 필요")
def test_scene_crossfade_overlap_is_next_clip_bit_exact(tmp_path):
    # 묶음 안 둘째 장면부터는 첫 발화가 클립 0ms 에서 시작한다(숨 끝에서 잘림). 겹침 0.4초 동안 나오는 소리가 다음
    # 클립 원본과 샘플 하나까지 같아야 한다 — 앞 클립 끝은 장면 사이 무음이라 더해지는 것이 없다.
    import subprocess
    from array import array
    from popory_content import gemini_tts
    from popory_content.video import _xfade_graph
    R = 24000
    tone = lambda sec: [int(6000 * __import__("math").sin(2 * 3.14159 * 180 * t / R)) for t in range(int(sec * R))]
    prev = array("h", tone(0.6) + [0] * int(1.4 * R))
    nxt = array("h", tone(2.0))
    for i in range(240):                                 # 조각처럼 첫 10ms 만 선형으로 들어간다
        nxt[i] = int(nxt[i] * i / 240)
    a, b = tmp_path / "a.wav", tmp_path / "b.wav"
    gemini_tts.write_wav(prev.tobytes(), R, a)
    gemini_tts.write_wav(nxt.tobytes(), R, b)
    graph, _, alabel = _xfade_graph([2.0, 2.0], td=0.4)
    afilter = [p for p in graph.split(";") if "acrossfade" in p][0]
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", str(a), "-i", str(b), "-filter_complex", afilter,
                          "-map", f"[{alabel}]", "-f", "s16le", "-ac", "1", "-ar", str(R), "-"],
                         capture_output=True, check=True).stdout
    out = array("h")
    out.frombytes(pcm)
    assert len(out) == int(3.6 * R)
    assert out[int(1.6 * R):int(2.0 * R)] == nxt[:int(0.4 * R)]


def test_crossfade_overlaps_only_silence_or_faded_chime():
    # c2=nofade 는 앞 클립 끝 XFADE_TD 가 무음이라는 전제에 기댄다(acrossfade 는 s16 — 소리가 겹치면 넘쳐 뒤집힌다).
    assert _video.CHAPTER_GAP > _video.XFADE_TD
    quiet_from = max(0.0, _video.CARD_SECONDS - _video.XFADE_TD - _video.CARD_SFX_QUIET_S)
    assert _video.CARD_SECONDS - quiet_from >= _video.XFADE_TD


def test_xfade_graph_single_clip_is_empty():
    from popory_content.video import _xfade_graph
    graph, vlabel, alabel = _xfade_graph([3.0], td=0.4)
    assert graph == "" and vlabel == "0:v" and alabel == "0:a"


def test_pick_bgm_none_when_empty(tmp_path):
    from popory_content.video import _pick_bgm
    assert _pick_bgm(tmp_path, "job1") is None


def test_pick_bgm_deterministic(tmp_path):
    from popory_content.video import _pick_bgm
    (tmp_path / "a.mp3").write_bytes(b"x")
    (tmp_path / "b.mp3").write_bytes(b"y")
    first = _pick_bgm(tmp_path, "job1")
    assert first is not None
    assert first == _pick_bgm(tmp_path, "job1")  # 같은 job_id → 같은 선택


@pytest.mark.skipif(not _HAS_TOOLS, reason="ffmpeg/say/폰트 없음 (CI 등)")
def test_render_two_scenes_makes_mp4(tmp_path, monkeypatch):
    import popory_content.video as v
    monkeypatch.setattr(v, "TMP", tmp_path)
    scenes = [
        {"caption": "테스트 장면 하나", "narration": "이것은 첫 문장입니다. 두 번째 문장이에요."},
        {"caption": "테스트 장면 둘", "narration": "이것은 다른 장면입니다. 마지막 문장입니다."},
    ]
    out, _, _, _ = render_video(scenes, job_id="smoketest")
    assert out.exists() and out.stat().st_size > 10000
    # 장면당 클립 1개(문장 분할 안 함): scene_*.mkv 가 정확히 2개
    work = tmp_path / "video_smoketest"
    clips = sorted(work.glob("scene_*.mkv"))
    assert len(clips) == 2


def test_headline_places_logo_left_of_title(tmp_path):
    from PIL import Image
    from popory_content import video
    out = tmp_path / "head.png"
    video._render_headline_png("챕터 제목", out)
    img = Image.open(out).convert("RGBA")
    assert img.size == (1920, 1080)
    # 로고 자리(좌상단)에 불투명 픽셀이 있다.
    logo_box = img.crop((video.LOGO_X, video.LOGO_Y,
                         video.LOGO_X + video.LOGO_SIZE, video.LOGO_Y + video.LOGO_SIZE))
    assert logo_box.split()[-1].getextrema()[1] > 0
    # 원형 마스크라 로고 상자의 네 모서리는 투명하다(검은 사각형이 드러나지 않는다).
    assert logo_box.getpixel((1, 1))[3] == 0
    assert logo_box.getpixel((video.LOGO_SIZE - 2, 1))[3] == 0
    # 제목은 로고 오른쪽에서 시작한다 → 로고 왼쪽 여백엔 글자가 없다.
    assert img.crop((0, 0, video.LOGO_X, 1080)).split()[-1].getextrema()[1] == 0


def test_headline_falls_back_to_text_when_logo_missing(monkeypatch, tmp_path):
    # 로고 파일이 없어도 헤드라인은 그려져야 한다(영상 전체가 죽으면 안 됨).
    from PIL import Image
    from popory_content import video
    monkeypatch.setattr(video, "LOGO_PATH", tmp_path / "없는파일.png")
    out = tmp_path / "head2.png"
    video._render_headline_png("챕터 제목", out)
    img = Image.open(out).convert("RGBA")
    assert img.split()[-1].getextrema()[1] > 0   # 글자는 그려졌다


def test_wrap_chunks_keeps_every_chunk_within_one_line():
    from popory_content.video import _wrap_chunks, SUB_WRAP_LANDSCAPE
    s = "복리는 수익률이 아니라 시간에 붙습니다 그래서 버티는 사람에게만 열리는 문이 됩니다 대부분은 그걸 못 견딥니다"
    chunks = _wrap_chunks(s, SUB_WRAP_LANDSCAPE)
    assert len(chunks) > 1
    assert all(len(c) <= SUB_WRAP_LANDSCAPE for c in chunks)
    # 어절을 쪼개지 않고 공백 경계에서만 끊는다 → 이어붙이면 원문 그대로.
    assert " ".join(chunks) == s
    # 짧은 문장은 그대로 한 조각.
    assert _wrap_chunks("짧은 문장.", SUB_WRAP_LANDSCAPE) == ["짧은 문장."]


def test_chunk_spans_split_speech_and_hold_through_gap():
    from popory_content.video import _chunk_spans
    # 발화 6초 + 뒤 무음까지 포함한 문장 구간 [10.0, 17.0].
    spans = _chunk_spans(["가나다라", "마바사아"], start=10.0, speech_dur=6.0, end=17.0)
    assert len(spans) == 2
    assert spans[0][0] == 10.0
    # 정규화 길이가 같으니 발화 6초를 절반씩 → 첫 조각은 13.0에서 끝난다.
    assert abs(spans[0][1] - 13.0) < 1e-6
    assert abs(spans[1][0] - 13.0) < 1e-6
    # 마지막 조각은 문장 뒤 무음까지 유지해 깜빡임을 없앤다.
    assert spans[1][1] == 17.0


def test_chunk_spans_weight_by_tts_normalized_length():
    from popory_content.video import _chunk_spans
    # "1,700"은 5글자지만 TTS는 "천칠백"으로 읽는다. 원문 글자수로 나누면 이 조각이 과대평가된다.
    spans = _chunk_spans(["1,700", "천칠백"], start=0.0, speech_dur=10.0, end=10.0)
    assert abs(spans[0][1] - 5.0) < 0.5   # 두 조각의 실제 발화량이 같으므로 거의 반반


def test_render_video_cues_stay_sentence_level_while_overlays_split(monkeypatch, tmp_path):
    # 번인 자막은 한 줄씩 쪼개지만, cue(=SRT·번역 단위)는 문장 그대로 유지돼야 한다.
    from popory_content import video
    _render_stub(monkeypatch, tmp_path, video)
    monkeypatch.setattr(video, "_master_audio", lambda src, out, bgm, scale=None: None)
    monkeypatch.setattr(video, "_pick_bgm", lambda d, j: None)
    rendered = []
    monkeypatch.setattr(video, "_render_subtitle_png",
                        lambda text, png, portrait=False: rendered.append(text))
    long_sentence = ("복리는 수익률이 아니라 시간에 붙습니다 그래서 버티는 사람에게만 "
                     "열리는 문이 되고 대부분은 그걸 끝내 못 견딥니다.")
    scenes = [{"caption": "a", "narration": long_sentence},
              {"caption": "b", "narration": long_sentence}]
    _, _, _, cues = video.render_video(scenes, job_id="cuetest")
    assert len(cues) == 2                      # 장면당 문장 1개 → cue 2개
    assert cues[0][2] == long_sentence         # 조각이 아니라 문장 전체
    assert len(rendered) > 1                   # 화면에는 여러 조각으로 나뉘어 표시
    assert all(len(t) <= video.SUB_WRAP_LANDSCAPE for t in rendered)


def test_render_video_counts_missing_images(monkeypatch, tmp_path):
    from popory_content import video
    monkeypatch.setattr(video, "FONT_PATH", str(tmp_path))  # 폰트 존재 체크 통과
    monkeypatch.setattr(video, "synthesize", lambda text, voice=None: b"AUDIO")
    monkeypatch.setattr(video, "_run", lambda cmd: None)
    monkeypatch.setattr(video, "_to_wav", lambda p: p)       # ffmpeg 를 건너뛰므로 변환 파일이 생기지 않는다
    monkeypatch.setattr(video, "_duration", lambda path: 1.0)
    monkeypatch.setattr(video, "_render_card", lambda *a, **k: None)
    monkeypatch.setattr(video, "_render_headline_png", lambda *a, **k: None)
    monkeypatch.setattr(video, "_render_subtitle_png", lambda *a, **k: None)
    monkeypatch.setattr(video, "_master_audio", lambda src, out, bgm, scale=None: None)
    monkeypatch.setattr(video, "_pick_bgm", lambda d, j: None)
    monkeypatch.setattr(video, "_xfade_graph", lambda durs, td=0.4: ("", "v", "a"))
    scenes = [
        {"caption": "a", "narration": "n1", "image_prompt": "ok one"},
        {"caption": "b", "narration": "n2", "image_prompt": "fail two"},
        {"caption": "c", "narration": "n3", "image_prompt": "fail three"},
        {"caption": "d", "narration": "n4"},  # image_prompt 없음 → total 미포함
    ]
    fetcher = lambda p: b"IMG" if "ok" in p else None
    out, missing, total, _ = video.render_video(scenes, job_id="vbtest", image_fetcher=fetcher)
    assert total == 3   # image_prompt 있는 장면 수
    assert missing == 2 # 'fail' 2개


def test_render_video_encodes_with_bitrate_cap(monkeypatch, tmp_path):
    # scene/join 인코딩에 CRF·maxrate 상한이 실려 파일 용량이 Cloudflare 100MB 한도 아래로 유지된다
    from popory_content import video
    cmds = []
    monkeypatch.setattr(video, "FONT_PATH", str(tmp_path))
    monkeypatch.setattr(video, "synthesize", lambda text, voice=None: b"AUDIO")
    monkeypatch.setattr(video, "_run", lambda cmd: cmds.append(cmd))
    monkeypatch.setattr(video, "_to_wav", lambda p: p)
    monkeypatch.setattr(video, "_duration", lambda path: 1.0)
    monkeypatch.setattr(video, "_render_card", lambda *a, **k: None)
    monkeypatch.setattr(video, "_render_headline_png", lambda *a, **k: None)
    monkeypatch.setattr(video, "_render_subtitle_png", lambda *a, **k: None)
    monkeypatch.setattr(video, "_master_audio", lambda src, out, bgm, scale=None: None)
    monkeypatch.setattr(video, "_pick_bgm", lambda d, j: None)
    scenes = [{"caption": "a", "narration": "n1", "image_prompt": "ok"},
              {"caption": "b", "narration": "n2", "image_prompt": "ok"}]
    video.render_video(scenes, job_id="captest", image_fetcher=lambda p: b"IMG")
    enc = [c for c in cmds if "libx264" in c]
    assert enc, "libx264 인코딩 명령이 있어야 한다"
    assert all("-crf" in c and "-maxrate" in c for c in enc)   # 모든 인코딩에 상한


def _render_stub(monkeypatch, tmp_path, video):
    """render_video 의 무거운 ffmpeg/TTS 호출을 전부 우회하는 공통 monkeypatch."""
    monkeypatch.setattr(video, "FONT_PATH", str(tmp_path))
    monkeypatch.setattr(video, "synthesize", lambda text, voice=None: b"AUDIO")
    monkeypatch.setattr(video, "_run", lambda cmd: None)
    monkeypatch.setattr(video, "_to_wav", lambda p: p)       # ffmpeg 를 건너뛰므로 변환 파일이 생기지 않는다
    monkeypatch.setattr(video, "_duration", lambda path: 1.0)
    monkeypatch.setattr(video, "_render_card", lambda *a, **k: None)
    monkeypatch.setattr(video, "_render_headline_png", lambda *a, **k: None)
    monkeypatch.setattr(video, "_render_subtitle_png", lambda *a, **k: None)
    monkeypatch.setattr(video, "_xfade_graph", lambda durs, td=0.4: ("", "v", "a"))


def test_render_video_skips_bgm_when_disabled(monkeypatch, tmp_path):
    from popory_content import video
    _render_stub(monkeypatch, tmp_path, video)
    monkeypatch.setattr(video, "BGM_ENABLED", False)
    monkeypatch.setattr(video, "_pick_bgm", lambda d, j: "PICKED")  # 꺼지면 호출 결과가 쓰이면 안 됨
    captured = {}
    monkeypatch.setattr(video, "_master_audio", lambda src, out, bgm, scale=None: captured.update(bgm=bgm))
    video.render_video([{"caption": "a", "narration": "n1"}, {"caption": "b", "narration": "n2"}], job_id="nobgm")
    assert captured["bgm"] is None


def test_render_video_uses_bgm_when_enabled(monkeypatch, tmp_path):
    from popory_content import video
    _render_stub(monkeypatch, tmp_path, video)
    monkeypatch.setattr(video, "BGM_ENABLED", True)
    monkeypatch.setattr(video, "_pick_bgm", lambda d, j: "PICKED")
    monkeypatch.setattr(video, "_pick_bgm_moods", lambda d, j: None)   # 분위기 버킷이 없으면 한 곡
    captured = {}
    monkeypatch.setattr(video, "_master_audio", lambda src, out, bgm, scale=None: captured.update(bgm=bgm))
    video.render_video([{"caption": "a", "narration": "n1"}, {"caption": "b", "narration": "n2"}], job_id="withbgm")
    assert captured["bgm"] == "PICKED"


def test_render_video_builds_mood_bed_when_both_buckets_exist(monkeypatch, tmp_path):
    from popory_content import video
    _render_stub(monkeypatch, tmp_path, video)
    monkeypatch.setattr(video, "TMP", tmp_path)
    monkeypatch.setattr(video, "BGM_ENABLED", True)
    monkeypatch.setattr(video, "_pick_bgm_moods", lambda d, j: (Path("tense.mp3"), Path("warm.mp3")))
    built = {}
    monkeypatch.setattr(video, "_build_bgm_bed", lambda t, w, total, out: built.update(t=t, w=w, total=total) or out)
    captured = {}
    monkeypatch.setattr(video, "_master_audio", lambda src, out, bgm, scale=None: captured.update(bgm=bgm))
    video.render_video([{"caption": "a", "narration": "n1"}, {"caption": "b", "narration": "n2"}], job_id="bed")
    assert captured["bgm"].name == "bgm_bed.mp3"
    assert built["t"].name == "tense.mp3" and built["w"].name == "warm.mp3"
    # 총 길이 = 클립 합 - 크로스페이드(클립 길이 1.0 스텁 × 2 - 0.4)
    assert abs(built["total"] - 1.6) < 1e-6


def test_bgm_mood_by_filename_and_deterministic_pair(tmp_path):
    from popory_content.video import _bgm_mood, _pick_bgm_moods
    for name, mood in (("pad_deep_emin", "tense"), ("pad_warm_am", "tense"), ("pad_hope_g", "warm"), ("pad_bright_d", "warm")):
        assert _bgm_mood(Path(f"{name}.mp3")) == mood
    assert _pick_bgm_moods(tmp_path, "j") is None                # 빈 폴더
    (tmp_path / "pad_deep_emin.mp3").write_bytes(b"x")
    assert _pick_bgm_moods(tmp_path, "j") is None                # warm 버킷 없음 → 한 곡 방식
    (tmp_path / "pad_hope_g.mp3").write_bytes(b"x")
    pair = _pick_bgm_moods(tmp_path, "j")
    assert pair == (tmp_path / "pad_deep_emin.mp3", tmp_path / "pad_hope_g.mp3")
    assert _pick_bgm_moods(tmp_path, "j") == pair                # 결정적


def test_build_bgm_bed_splits_at_ratio_with_crossfade(monkeypatch, tmp_path):
    cmds = []
    monkeypatch.setattr(_video, "_run", lambda cmd: cmds.append(cmd))
    out = _video._build_bgm_bed(Path("t.mp3"), Path("w.mp3"), 100.0, tmp_path / "bed.mp3", ratio=0.55, xfade=4.0)
    assert out == tmp_path / "bed.mp3"
    graph = cmds[-1][cmds[-1].index("-filter_complex") + 1]
    assert "atrim=0:55.000" in graph and "acrossfade=d=4.0" in graph
    assert "atrim=0:50.000" in graph          # 100-55+4+1 — 크로스페이드가 먹는 만큼 여유
    assert cmds[-1].count("-stream_loop") == 2  # 곡이 짧아도 끊기지 않게 둘 다 반복
    # 짧은 영상(쇼츠)은 전환 자리가 없어 앞 곡만 쓴다
    cmds.clear()
    _video._build_bgm_bed(Path("t.mp3"), Path("w.mp3"), 8.0, tmp_path / "bed2.mp3")
    assert "w.mp3" not in " ".join(cmds[-1]) and "-filter_complex" not in cmds[-1]


def test_gaps_for_lengthens_pause_after_questions():
    from popory_content.video import _gaps_for, SENTENCE_GAP, QUESTION_GAP
    gaps = _gaps_for(["왜 무너졌을까요?", "답은 태도였습니다.", "그럼 무엇을 해야 할까요?", "끝."])
    assert gaps == [QUESTION_GAP, SENTENCE_GAP, QUESTION_GAP]
    assert QUESTION_GAP > SENTENCE_GAP
    assert _gaps_for(["하나."]) == []


def test_spans_and_concat_accept_per_gap_lists(monkeypatch, tmp_path):
    from popory_content.video import _spans_from_durations, _concat_audio_with_gaps
    spans = _spans_from_durations([2.0, 3.0, 1.0], [1.0, 0.5])
    assert spans == [(0.0, 3.0), (3.0, 6.5), (6.5, 7.5)]
    cmds = []
    monkeypatch.setattr(_video, "_run", lambda cmd: cmds.append(cmd))
    segs = [tmp_path / f"{i}.mp3" for i in range(3)]
    _concat_audio_with_gaps(segs, [1.0, 0.7], tmp_path / "out.mp3")
    silences = [c for c in cmds if "anullsrc=channel_layout=mono:sample_rate=24000" in c]
    assert sorted(c[c.index("-t") + 1] for c in silences) == ["0.700", "1.000"]  # 길이별 무음 1개씩
    concat = cmds[-1]
    inputs = [concat[i + 1] for i, a in enumerate(concat) if a == "-i"]
    assert inputs[1].endswith("_gap1_000.wav") and inputs[3].endswith("_gap0_700.wav")


def _zoom_at(amp: float, period: int, zoom_in_first: bool, on: float) -> float:
    """_zoompan_filter 가 만드는 z 식을 파이썬으로 그대로 재현한다(연속성·속도 검증용)."""
    tri = 1 - abs(1 - 2 * (on % period) / period)
    return 1.0 + amp * tri if zoom_in_first else (1 + amp) - amp * tri


def test_zoom_cycle_holds_one_speed_for_every_scene_length():
    """긴 장면일수록 느려지던 문제의 해법 — 폭이 아니라 반주기를 고정해 초당 속도를 맞춘다."""
    from popory_content.video import _zoom_cycle, ZOOM_HALF_CYCLE_SECONDS
    speeds = []
    for dur in (20.0, 35.0, 53.0):
        amp, period = _zoom_cycle(dur)
        half = period / 2 / 30
        assert abs(half - ZOOM_HALF_CYCLE_SECONDS) < 1e-6      # 긴 장면은 주기 고정
        speeds.append(amp / half)
    assert max(speeds) - min(speeds) < 1e-9                    # 길이가 달라도 같은 속도
    # 쇼츠(7초)는 장면 절반에서 한 번만 되돌린다 — 예전 폭·속도 그대로
    amp, period = _zoom_cycle(7.0)
    assert abs(period / 30 - 7.0) < 0.05 and amp == 0.06


def test_zoom_curve_never_jumps_and_keeps_a_constant_rate():
    """2026-09-06 피드백: 재생 도중 화면이 갑자기 원본 크기로 되돌아갔다. 샷 경계에서 배율을
    1.0 ↔ 1+폭 으로 튀게 한 탓이다. 이제 곡선은 어디서도 끊기지 않아야 한다."""
    from popory_content.video import _zoom_cycle, ZOOM_HALF_CYCLE_SECONDS
    dur = 35.0
    amp, period = _zoom_cycle(dur)
    frames = round(dur * 30)
    zs = [_zoom_at(amp, period, True, on) for on in range(frames + 1)]
    steps = [abs(zs[i + 1] - zs[i]) for i in range(len(zs) - 1)]
    per_frame = amp / (period / 2)
    # 프레임 간 변화가 전부 같다 = 점프 없음 + 등속. 예전 코드는 경계에서 amp(0.06) 만큼 튀었다.
    assert max(steps) < per_frame * 1.5
    assert max(steps) < amp / 2                       # 회귀 방지: 경계 점프(=amp)면 여기서 걸린다
    assert abs(max(steps) - min(steps)) < 1e-9
    # 배율은 언제나 [1.0, 1+폭] 안에 있고, 반주기마다 방향이 바뀐다
    assert min(zs) >= 1.0 - 1e-9 and max(zs) <= 1 + amp + 1e-9
    half_frames = period // 2
    assert zs[half_frames] > zs[0] and zs[period] < zs[half_frames]


def test_zoompan_expression_is_one_continuous_wave():
    """식 자체에 조건 분기가 없어야 한다 — if/floor 로 구간을 나누면 그 경계가 곧 점프다."""
    from popory_content.video import _zoompan_filter
    fl = _zoompan_filter(35.0, variant=0)
    z_expr = fl.split("z='")[1].split("'")[0]
    assert "if(" not in z_expr and "floor(" not in z_expr
    assert "mod(on," in z_expr                        # 연속 삼각파
    # 기준점도 장면 내내 고정 — 도중에 옮기면 그 자체가 화면이 튀는 것으로 보인다
    assert "if(" not in fl.split(":x='")[1].split("'")[0]
    assert "if(" not in fl.split(":y='")[1].split("'")[0]


def test_render_video_inserts_card_clip_before_scene(monkeypatch, tmp_path):
    from popory_content import video
    _render_stub(monkeypatch, tmp_path, video)
    monkeypatch.setattr(video, "TMP", tmp_path)
    monkeypatch.setattr(video, "CARDS_ENABLED", True)
    monkeypatch.setattr(video, "_master_audio", lambda src, out, bgm, scale=None: None)
    monkeypatch.setattr(video, "_pick_bgm", lambda d, j: None)
    made = []
    monkeypatch.setattr(video, "_card_clip", lambda card, i, work, portrait=False: made.append((i, card["type"])) or (work / f"card_{i}.mkv"))
    durs = []
    monkeypatch.setattr(video, "_xfade_graph", lambda d, td=0.4: durs.extend(d) or ("", "v", "a"))
    scenes = [{"caption": "a", "narration": "n1."},
              {"caption": "b", "narration": "n2.", "card": {"type": "quote", "text": "부는 보이지 않는다", "source": "책"}},
              {"caption": "c", "narration": "n3.", "card": {"type": "keypoints", "title": "3원칙", "items": ["복리", "인내"]}}]
    _, _, _, cues = video.render_video(scenes, job_id="cards")
    assert made == [(1, "quote"), (2, "keypoints")]
    assert len(durs) == 5                                   # 장면 3 + 카드 2 클립
    assert [c[2] for c in cues] == ["n1.", "n2.", "n3."]    # 카드는 cue 를 만들지 않는다
    # 카드 클립이 앞에 끼어도 뒤 장면 cue 오프셋이 그만큼 밀린다(클립 길이 1.0 스텁, xfade 0.4)
    assert abs(cues[1][0] - (2 * (1.0 - 0.4))) < 1e-6


def test_card_clip_failure_does_not_break_render(monkeypatch, tmp_path):
    from popory_content import video
    _render_stub(monkeypatch, tmp_path, video)
    monkeypatch.setattr(video, "TMP", tmp_path)
    monkeypatch.setattr(video, "CARDS_ENABLED", True)
    monkeypatch.setattr(video, "_master_audio", lambda src, out, bgm, scale=None: None)
    monkeypatch.setattr(video, "_pick_bgm", lambda d, j: None)

    def boom(*a, **k):
        raise video.VideoError("ffmpeg died")
    monkeypatch.setattr(video, "_card_clip", boom)
    scenes = [{"caption": "a", "narration": "n1.", "card": {"type": "quote", "text": "x"}}, {"caption": "b", "narration": "n2."}]
    _, _, _, cues = video.render_video(scenes, job_id="cardfail")
    assert len(cues) == 2


def test_card_clip_uses_silence_or_chime_and_matches_scene_audio_format(monkeypatch, tmp_path):
    cmds = []
    monkeypatch.setattr(_video, "_run", lambda cmd: cmds.append(cmd))
    monkeypatch.setattr(_video, "_render_graphic_card_png", lambda card, png, portrait=False: None)
    monkeypatch.setattr(_video, "CARD_SFX", tmp_path / "없음.mp3")
    clip = _video._card_clip({"type": "quote", "text": "x"}, 3, tmp_path)
    assert clip == tmp_path / "card_3.mkv"
    cmd = cmds[-1]
    assert "anullsrc=channel_layout=mono:sample_rate=24000" in cmd and "-crf" in cmd
    assert cmd[cmd.index("-t") + 1] == f"{_video.CARD_SECONDS:.6f}"
    # 오디오는 PCM 으로 영상과 같은 길이(샘플 단위)로 자른다 — AAC 채움이 이어 붙일 때 쌓이지 않게
    assert cmd[cmd.index("-c:a") + 1] == "pcm_s16le" and "-shortest" not in cmd
    assert f"atrim=end_sample={round(_video.CARD_SECONDS * 24000)}" in " ".join(cmd)
    assert "afade" not in " ".join(cmd)
    chime = tmp_path / "chime.mp3"; chime.write_bytes(b"x")
    monkeypatch.setattr(_video, "CARD_SFX", chime)
    _video._card_clip({"type": "quote", "text": "x"}, 4, tmp_path)
    cmd = cmds[-1]
    assert str(chime) in cmd and "aresample=24000,aformat=sample_fmts=s16:channel_layouts=mono" in " ".join(cmd)
    # 차임은 다음 장면으로 넘어가는 크로스페이드가 시작되기 CARD_SFX_QUIET_S 전까지 다 줄어든다
    m = re.search(r"afade=t=out:st=([\d.]+):d=([\d.]+)\[a\]", " ".join(cmd))
    assert m and float(m[2]) == pytest.approx(_video.CARD_SFX_FADE_S)
    assert float(m[1]) + float(m[2]) == pytest.approx(
        _video.CARD_SECONDS - _video.XFADE_TD - _video.CARD_SFX_QUIET_S, abs=1e-3)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg 필요")
def test_card_chime_starts_without_click(monkeypatch, tmp_path):
    # 장면→카드 전환은 카드 오디오를 페이드인하지 않는다(c2=nofade) — 첫 샘플이 큰 효과음이면 전환 순간 '틱' 한다.
    import math
    import subprocess
    from array import array
    from popory_content import gemini_tts
    monkeypatch.setattr(_video, "_render_graphic_card_png",
                        lambda card, png, portrait=False: _Image.new("RGB", (64, 36)).save(png))
    rate = 24000
    ring = array("h", (int(26000 * math.exp(-t / rate / 0.6) * math.cos(2 * math.pi * 1200 * t / rate))
                       for t in range(2 * rate)))           # 첫 샘플이 최댓값인 종소리
    chime = tmp_path / "chime.wav"
    gemini_tts.write_wav(ring.tobytes(), rate, chime)
    monkeypatch.setattr(_video, "CARD_SFX", chime)
    clip = _video._card_clip({"type": "quote", "text": "x"}, 0, tmp_path)
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", str(clip), "-f", "s16le", "-ac", "1", "-ar", str(rate), "-"],
                         capture_output=True, check=True).stdout
    s = array("h")
    s.frombytes(pcm)
    assert abs(s[0]) < 500
    assert max(abs(s[k + 1] - s[k]) for k in range(rate // 200)) < 10000   # 처음 5ms 안에 큰 점프가 없다
    assert max(abs(x) for x in s[: rate // 10]) > 10000                     # 종소리 어택은 살아 있다


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg 필요")
def test_card_chime_tail_never_reaches_next_scene_narration(monkeypatch, tmp_path):
    # 카드보다 긴 차임도 다음 장면으로 넘어가는 크로스페이드 전에 완전히 조용해진다. 예전엔 카드 끝에서 잘린 여운이
    # 크로스페이드로 내레이션 첫 단어에 얹혔고, 싱크 점검이 그 장면 첫 발화 시작을 못 찾았다.
    import math
    import subprocess
    from array import array
    from popory_content import gemini_tts
    monkeypatch.setattr(_video, "_render_graphic_card_png",
                        lambda card, png, portrait=False: _Image.new("RGB", (64, 36)).save(png))
    rate = 24000
    ring = array("h", (int(9000 * math.exp(-t / rate / 1.2) * math.sin(2 * math.pi * 1200 * t / rate))
                       for t in range(int(4.5 * rate))))
    chime = tmp_path / "chime.wav"
    gemini_tts.write_wav(ring.tobytes(), rate, chime)
    monkeypatch.setattr(_video, "CARD_SFX", chime)
    clip = _video._card_clip({"type": "quote", "text": "x"}, 0, tmp_path)
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", str(clip), "-f", "s16le", "-ac", "1", "-ar", str(rate), "-"],
                         capture_output=True, check=True).stdout
    s = array("h")
    s.frombytes(pcm)
    assert len(s) == round(_video.CARD_SECONDS * rate)
    assert max(abs(x) for x in s[: rate // 2]) > 3000                       # 차임은 그대로 울린다
    quiet_from = int((_video.CARD_SECONDS - _video.XFADE_TD - _video.CARD_SFX_QUIET_S) * rate)
    assert max(abs(x) for x in s[quiet_from:]) == 0                         # 전환 전부터 완전 무음


@pytest.mark.skipif(not Path(FONT_PATH).exists(), reason="한국어 폰트 필요")
def test_render_graphic_card_png_quote_and_keypoints(tmp_path):
    q = tmp_path / "q.png"; k = tmp_path / "k.png"
    _video._render_graphic_card_png({"type": "quote", "text": "부는 보이지 않는다", "source": "모건 하우절"}, q)
    _video._render_graphic_card_png({"type": "keypoints", "title": "부자의 3가지 원칙", "items": ["복리", "인내심", "통제권"]}, k, portrait=True)
    assert _Image.open(q).size == (1920, 1080) and _Image.open(k).size == (1080, 1920)


def test_global_cues_offset_by_scene(monkeypatch):
    # 장면 2개, 각 1문장. 장면 클립 길이를 고정해 전역 cue 오프셋을 검증.
    from popory_content import video as V

    monkeypatch.setattr(V, "_duration", lambda p: 5.0)  # 모든 클립 5초로 측정
    # render 내부의 무거운 ffmpeg/TTS 호출을 우회: 장면-로컬 cue를 직접 합성.
    local = [[(0.0, 2.0, "첫 문장")], [(0.0, 1.5, "둘째 문장")]]
    durations = [5.0, 5.0]
    offsets = V.scene_offsets(durations, V.XFADE_TD)
    cues = []
    for off, scene in zip(offsets, local):
        cues += [(off + st, off + en, t) for (st, en, t) in scene]
    assert cues[0] == (0.0, 2.0, "첫 문장")
    assert cues[1] == (4.6, 6.1, "둘째 문장")  # 5.0 - 0.4 = 4.6 오프셋


# --- 쇼츠 자막 위치 (폰트 없이 상수만 검사) ---

def test_portrait_subtitle_clears_youtube_ui_band():
    """쇼츠 번인 자막이 재생기 UI 띠를 침범하면 YouTube 제목과 겹쳐 둘 다 안 읽힌다.
    2026-08-22 업로드분에서 실제로 그랬다(자막이 UI 안으로 139px 들어가 있었다)."""
    top = _video.PORTRAIT_H - _video.SUB_Y_PORTRAIT
    bottom = top + _video.SUB_LINE_H_PORTRAIT
    ui_top = _video.PORTRAIT_H - _video.PORTRAIT_UI_SAFE_BOTTOM
    assert bottom <= ui_top, f"자막 하단 {bottom} 이 UI 안전선 {ui_top} 을 침범한다"


def test_portrait_subtitle_sits_slightly_below_center():
    """쇼츠 자막은 화면 중간보다 약간 아래에 둔다 — UI 띠 바로 위(74%)는 너무 아래라 잘 안 보였다
    (2026-12-15 요청). 중앙(50%)을 가리지 않되 화면 60% 언저리에 오게 한다."""
    top = _video.PORTRAIT_H - _video.SUB_Y_PORTRAIT
    center = top + _video.SUB_LINE_H_PORTRAIT / 2
    assert _video.PORTRAIT_H * 0.55 < center < _video.PORTRAIT_H * 0.65, f"자막 중심 y={center}"


def test_portrait_subtitle_stays_inside_scrim():
    """자막은 하단 스크림 그라데이션 안에 있어야 밝은 배경에서도 읽힌다."""
    scrim_top = _video.PORTRAIT_H - int(_video.PORTRAIT_H * _video.SCRIM_RATIO_PORTRAIT)
    assert _video.PORTRAIT_H - _video.SUB_Y_PORTRAIT > scrim_top


def test_landscape_subtitle_unchanged():
    """가로형은 재생기 UI 가 재생 중 숨으므로 기존 위치를 유지한다."""
    assert _video.SUB_Y_LANDSCAPE == 175


def test_make_video_runs_script_review_before_render(monkeypatch):
    """검수가 렌더 앞에 서서 TTS·자막·제목이 교정본으로 나가고, 결과가 meta.script_review 에 남는다."""
    order = []
    scenes = [{"caption": "범트", "narration": "범트 이야기.", "image_prompt": "x"}]
    monkeypatch.setattr(_video, "generate_scenes", lambda **kw: (scenes, {"title": "범트"}))

    def fake_review(sc, meta, *, job_id):
        order.append("review"); sc[0]["caption"] = "버몬트"; return {"status": "ok", "fixes": [{"from": "범트", "to": "버몬트"}]}
    monkeypatch.setattr(_video, "review_script", fake_review)

    def fake_render(sc, **kw):
        order.append(("render", sc[0]["caption"])); return (Path("/tmp/x.mp4"), 0, 1, [])
    monkeypatch.setattr(_video, "render_video", fake_render)
    _, out_scenes, meta, *_ = _video.make_video(topic="t", sources=[], style_samples=[], job_id="j")
    assert order == ["review", ("render", "버몬트")]
    assert meta["script_review"]["status"] == "ok"


def test_render_video_counts_say_fallback_sentences(monkeypatch, tmp_path):
    """Google TTS 가 실패해 say 로 대체한 문장 수를 센다 — 어느 음성이 실제 영상에 쓰였는지의 근거."""
    from popory_content import video
    _render_stub(monkeypatch, tmp_path, video)
    monkeypatch.setattr(video, "_master_audio", lambda src, out, bgm, scale=None: None)
    monkeypatch.setattr(video, "_pick_bgm", lambda d, j: None)
    # 'X' 가 든 문장만 합성 실패(None) → say 폴백
    monkeypatch.setattr(video, "synthesize", lambda text, voice=None: None if "X" in text else b"AUDIO")
    stats = {}
    scenes = [{"caption": "a", "narration": "정상 문장. X 실패 문장."},
              {"caption": "b", "narration": "또 정상 문장."}]
    video.render_video(scenes, job_id="fbtest", tts_stats=stats)
    timing = {k: stats.pop(k) for k in ("scene_starts", "total_seconds")}  # 챕터용 장면 시각(youtube_rules)
    assert stats == {"sentences": 3, "fallback": 1, "used_voice": "ko-KR-Chirp3-HD-Aoede"}
    assert timing["scene_starts"][0] == 0.0 and len(timing["scene_starts"]) == 2


def test_render_video_tts_stats_is_optional(monkeypatch, tmp_path):
    """tts_stats 를 안 주는 기존 호출부는 그대로 동작한다."""
    from popory_content import video
    _render_stub(monkeypatch, tmp_path, video)
    monkeypatch.setattr(video, "_master_audio", lambda src, out, bgm, scale=None: None)
    monkeypatch.setattr(video, "_pick_bgm", lambda d, j: None)
    out, *_ = video.render_video([{"caption": "a", "narration": "n1"}, {"caption": "b", "narration": "n2"}],
                                 job_id="nostats")
    assert out is not None


def test_tts_meta_records_voice_rate_and_fallback(monkeypatch):
    from popory_content import video, tts
    monkeypatch.setattr(tts, "SPEAKING_RATE", 1.06)
    m = video.tts_meta("ko-KR-Chirp3-HD-Aoede", {"sentences": 40, "fallback": 0})
    assert m == {"voice": "ko-KR-Chirp3-HD-Aoede", "family": "Chirp3-HD", "speaking_rate": 1.06,
                 "sentences": 40, "fallback_sentences": 0, "fallback": False}
    m = video.tts_meta("ko-KR-Neural2-C", {"sentences": 40, "fallback": 3})
    assert m["family"] == "Neural2" and m["fallback"] is True and m["fallback_sentences"] == 3


def test_make_video_puts_tts_record_in_meta(monkeypatch, tmp_path):
    from popory_content import video
    monkeypatch.setattr(video, "generate_scenes", lambda **kw: ([{"caption": "a", "narration": "n"}], {"title": "t"}))
    monkeypatch.setattr(video, "review_script", lambda *a, **k: {})

    def fake_render(scenes, job_id, image_fetcher, voice, portrait, tts_stats):
        tts_stats.update(sentences=5, fallback=2)
        return tmp_path / "o.mp4", 0, 0, []
    monkeypatch.setattr(video, "render_video", fake_render)
    _, _, meta, *_ = video.make_video(topic="t", sources=[], style_samples=[], voice="ko-KR-Neural2-C")
    assert meta["tts"]["voice"] == "ko-KR-Neural2-C" and meta["tts"]["fallback_sentences"] == 2
    assert meta["title"] == "t"                  # 기존 meta 는 그대로


# ---- 이미지 모션 스위치 ----

def test_zoompan_filter_motion_off_is_static_scale():
    from popory_content.video import _zoompan_filter
    f = _zoompan_filter(10.0, portrait=False, motion=False)
    assert "zoompan" not in f and "crop=" not in f
    assert f.startswith("scale=1920:1080")
    assert _zoompan_filter(10.0, portrait=True, motion=False).startswith("scale=1080:1920")


def test_zoompan_filter_motion_default_unchanged():
    # 기본(motion=True)은 예전과 같은 줌 필터다 — 켜짐이 기본값이라 운영 영상이 달라지면 안 된다.
    from popory_content.video import _zoompan_filter
    assert "zoompan" in _zoompan_filter(10.0)


def test_shorts_zoom_cap_applies_only_to_portrait(monkeypatch):
    from popory_content import video
    # 기본 상한(0.08)은 지금 폭(0.06)보다 위라 쇼츠 동작이 그대로다.
    assert video._zoom_amplitude(7.0, portrait=True) == video._zoom_amplitude(7.0, portrait=False)
    # 반주기를 늘려 폭이 커지는 상황을 만들어도 쇼츠는 상한에서 멈추고 롱폼은 안 멈춘다.
    monkeypatch.setattr(video, "ZOOM_RATE_PER_SEC", 0.05)
    assert video._zoom_amplitude(10.0, portrait=False) == video.ZOOM_SPAN_MAX
    assert video._zoom_amplitude(10.0, portrait=True) == video.SHORTS_ZOOM_SPAN_MAX
    # 상한이 하한(0.06)보다 낮게 잡혀도 하한이 이긴다 — 폭이 0 에 수렴하지 않게.
    monkeypatch.setattr(video, "SHORTS_ZOOM_SPAN_MAX", 0.02)
    assert video._zoom_amplitude(10.0, portrait=True) == video.ZOOM_SPAN_MIN


def test_zoom_cycle_passes_portrait_to_amplitude():
    from popory_content.video import _zoom_cycle
    amp_l, period_l = _zoom_cycle(30.0, portrait=False)
    amp_p, period_p = _zoom_cycle(30.0, portrait=True)
    assert amp_p <= amp_l and period_p == period_l








def test_render_video_motion_off_skips_zoom_and_pan(monkeypatch, tmp_path):
    from popory_content import video
    _render_stub(monkeypatch, tmp_path, video)
    monkeypatch.setattr(video, "TMP", tmp_path)
    monkeypatch.setattr(video, "_master_audio", lambda src, out, bgm, scale=None: None)
    monkeypatch.setattr(video, "_pick_bgm", lambda d, j: None)
    monkeypatch.setattr(video, "_xfade_graph", lambda d, td=0.4: ("", "v", "a"))
    seen = []
    monkeypatch.setattr(video, "_zoompan_filter",
                        lambda dur, portrait=False, variant=0, pan_px=0, motion=True: seen.append((pan_px, motion)) or "null")
    monkeypatch.setattr(video, "MOTION_LONGFORM", False)
    monkeypatch.setattr(video, "MOTION_SHORTS", True)
    scenes = [{"caption": "a", "narration": "n1."}, {"caption": "b", "narration": "n2."}]
    video.render_video(scenes, job_id="off", portrait=False)
    assert seen and all(p == 0 and m is False for p, m in seen)
    seen.clear()
    video.render_video(scenes, job_id="on", portrait=True)   # 쇼츠는 따로 켜져 있다
    assert seen and all(m is True for _, m in seen)


# ---- 문장 분리: 닫는 따옴표·괄호는 앞 문장에 속한다 ----

def test_split_keeps_closing_quote_with_its_sentence_real_script():
    """실제 롱폼 대본(#25)에서 닫는 따옴표가 다음 문장 머리로 넘어가 자막이 `" 이렇게…` 로 시작하던 문제."""
    text = ('"당신의 불행은 전부 당신이 선택한 것입니다." 이렇게 잘라 말하는 책 한 권이 일본과 한국에서 수백만 부가 팔리며 '
            '사람들의 인생관을 뒤흔들었습니다.')
    parts = _split_sentences(text)
    assert parts == ['"당신의 불행은 전부 당신이 선택한 것입니다."',
                     "이렇게 잘라 말하는 책 한 권이 일본과 한국에서 수백만 부가 팔리며 사람들의 인생관을 뒤흔들었습니다."]


@pytest.mark.parametrize("text,expected", [
    ("“행복은 선택이다.” 그는 이렇게 썼다. 이후 수백만 부가 팔렸다.",
     ["“행복은 선택이다.”", "그는 이렇게 썼다.", "이후 수백만 부가 팔렸다."]),                  # 곡선 따옴표
    ("결과는 (놀랍게도 성공이었다.) 다음은 실패다.", ["결과는 (놀랍게도 성공이었다.)", "다음은 실패다."]),   # 닫는 괄호
    ('"끝났다." 그가 말했다. 다음.', ['"끝났다."', "그가 말했다.", "다음."]),
])
def test_split_closing_marks_stay_with_previous_sentence(text, expected):
    assert _split_sentences(text) == expected


@pytest.mark.parametrize("text,expected", [
    ('그는 "그만하자!"라고 했다. 그리고 떠났다.', ['그는 "그만하자!"라고 했다.', "그리고 떠났다."]),   # 인용 조사가 이어지면 한 문장
    ("“그만하자!”라는 말이 나왔다. 끝.", ["“그만하자!”라는 말이 나왔다.", "끝."]),
])
def test_split_does_not_cut_quote_from_its_quotative(text, expected):
    assert _split_sentences(text) == expected


def test_split_opening_quote_right_after_period_is_not_swallowed():
    # 마침표 바로 뒤의 직선 따옴표가 여는 쪽(뒤가 글자)이면 앞 문장에 붙이지 않는다.
    assert _split_sentences('그가 말했다."안녕" 그리고 갔다.') == ["그가 말했다.", '"안녕" 그리고 갔다.']


def test_split_runs_of_terminators_are_one_boundary():
    # 예전엔 부호마다 끊어 "정말?" / "!" 와 "." / "." / "." 로 쪼개졌다.
    assert _split_sentences("정말?! 그럴 리가 없다...그런데 사실이다.") == ["정말?!", "그럴 리가 없다...", "그런데 사실이다."]


def test_split_existing_rules_unchanged():
    assert _split_sentences("6.25 전쟁은 1950년에 났다. 3.5배 늘었다.") == ["6.25 전쟁은 1950년에 났다.", "3.5배 늘었다."]
    assert _split_sentences("A vs. B 의 대결입니다. 다음.") == ["A vs. B 의 대결입니다.", "다음."]
    assert _split_sentences("") == [] and _split_sentences("  ") == []


def _pcm_with_pauses(rate=24000, parts=(0.6, 0.9), pause=0.4):
    """소리(사인파) 구간 사이에 무음을 둔 16비트 PCM — Gemini 합성 오디오 흉내."""
    import math
    from array import array
    a = array("h")
    a.extend([0] * int(rate * 0.1))
    for k, sec in enumerate(parts):
        a.extend(int(8000 * math.sin(2 * math.pi * 220 * t / rate)) for t in range(int(rate * sec)))
        a.extend([0] * int(rate * (pause if k < len(parts) - 1 else 0.1)))
    return a.tobytes()


def _fake_gemini(calls):
    """원고의 문장마다 글자 수에 비례하는 길이의 소리 구간을 만들어 돌려주는 가짜 합성기.
    실제 TTS 처럼 긴 문장은 길게 읽는다 — 정렬이 문장 조각의 말빠르기로 경계를 고르기 때문이다."""
    import re as _re

    def synth(text, voice):
        calls.append(text)
        sents = [x for x in _re.findall(r"[^.?!]+[.?!]", text) if x.strip()]
        parts = tuple(max(0.4, 0.02 * len(x.strip())) * (1 + 0.05 * (k % 3)) for k, x in enumerate(sents))
        return _pcm_with_pauses(parts=parts), 24000
    return synth


def _gemini_stub(monkeypatch, tmp_path, video, gemini_tts):
    _render_stub(monkeypatch, tmp_path, video)
    monkeypatch.setattr(video, "_master_audio", lambda src, out, bgm, scale=None: None)
    monkeypatch.setattr(video, "_pick_bgm", lambda d, j: None)
    monkeypatch.setattr(gemini_tts, "LEDGER", tmp_path / "ledger.json")


def test_render_video_gemini_voice_synthesizes_scenes_together_and_splits(monkeypatch, tmp_path):
    from popory_content import video, gemini_tts
    _gemini_stub(monkeypatch, tmp_path, video, gemini_tts)
    calls = []
    monkeypatch.setattr(gemini_tts, "synthesize_scene", _fake_gemini(calls))
    cloud = []
    monkeypatch.setattr(video, "synthesize", lambda text, voice=None: cloud.append(voice) or b"AUDIO")
    stats = {}
    scenes = [{"caption": "a", "narration": "첫 문장입니다. 두 번째 문장이죠."},
              {"caption": "b", "narration": "다음 장면 첫 문장. 그리고 끝 문장."}]
    video.render_video(scenes, job_id="gemini_ok", voice="gemini-3.8-flash-tts/Iapetus", tts_stats=stats)
    assert len(calls) == 1 and "\n\n" in calls[0]   # 두 장면을 한 요청에 — 목소리가 장면마다 바뀌지 않게
    assert cloud == []
    assert stats["used_voice"] == "gemini-3.8-flash-tts/Iapetus" and stats["gemini_requests"] == 1
    assert "engine_fallback" not in stats and "rechunked_scenes" not in stats
    assert stats["sentences"] == 4
    work = video.TMP / "video_gemini_ok"
    for name in ("g0_0.wav", "g0_1.wav", "g1_0.wav", "g1_1.wav"):
        assert (work / name).exists()                # 묶음 오디오를 장면별·문장별로 다시 나눴다


def test_render_video_longform_is_two_requests(monkeypatch, tmp_path):
    from popory_content import video, gemini_tts
    _gemini_stub(monkeypatch, tmp_path, video, gemini_tts)
    calls = []
    monkeypatch.setattr(gemini_tts, "synthesize_scene", _fake_gemini(calls))
    narration = "가" * 180 + ". " + "나" * 6 + "?"       # 장면당 약 35초 분량
    scenes = [{"caption": str(i), "narration": narration} for i in range(17)]
    stats = {}
    video.render_video(scenes, job_id="gemini_long", voice="gemini-3.8-flash-tts/Iapetus", tts_stats=stats)
    assert len(calls) == 2 and stats["gemini_requests"] == 2


def test_render_video_gemini_rechunks_when_split_is_unsure(monkeypatch, tmp_path):
    from popory_content import video, gemini_tts
    _gemini_stub(monkeypatch, tmp_path, video, gemini_tts)
    calls = []

    def synth(text, voice):
        calls.append(text)
        if "\n\n" in text:                          # 묶음 오디오는 숨이 하나도 없다 → 경계를 못 찾음
            return _pcm_with_pauses(parts=(3.0,)), 24000
        return _fake_gemini([])(text, voice)

    monkeypatch.setattr(gemini_tts, "synthesize_scene", synth)
    stats = {}
    scenes = [{"caption": "a", "narration": "하나입니다. 둘입니다."}, {"caption": "b", "narration": "셋입니다. 넷이죠."}]
    video.render_video(scenes, job_id="gemini_rechunk", voice="gemini-3.8-flash-tts/Iapetus", tts_stats=stats)
    assert len(calls) == 3 and stats["rechunked_scenes"] == 2 and stats["gemini_requests"] == 3
    assert stats["used_voice"].startswith("gemini-")


def test_render_video_gemini_failure_falls_back_for_whole_video(monkeypatch, tmp_path):
    from popory_content import video, gemini_tts
    from popory_content.options import FALLBACK_VOICE
    _gemini_stub(monkeypatch, tmp_path, video, gemini_tts)

    def boom(text, voice):
        raise gemini_tts.GeminiTTSError("429 RESOURCE_EXHAUSTED")

    monkeypatch.setattr(gemini_tts, "synthesize_scene", boom)
    cloud = []
    monkeypatch.setattr(video, "synthesize", lambda text, voice=None: cloud.append(voice) or b"AUDIO")
    stats = {}
    scenes = [{"caption": "a", "narration": "하나."}, {"caption": "b", "narration": "둘."}]
    video.render_video(scenes, job_id="gemini_fail", voice="gemini-3.8-flash-tts/Iapetus", tts_stats=stats)
    assert stats["used_voice"] == FALLBACK_VOICE
    assert "429" in stats["engine_fallback"]
    assert cloud == [FALLBACK_VOICE, FALLBACK_VOICE]   # 모든 장면이 무료 음성 — 목소리가 섞이지 않는다


def test_render_video_gemini_budget_block_skips_api(monkeypatch, tmp_path):
    from popory_content import video, gemini_tts
    from popory_content.options import FALLBACK_VOICE
    _render_stub(monkeypatch, tmp_path, video)
    monkeypatch.setattr(video, "_master_audio", lambda src, out, bgm, scale=None: None)
    monkeypatch.setattr(video, "_pick_bgm", lambda d, j: None)
    monkeypatch.setattr(gemini_tts, "LEDGER", tmp_path / "ledger.json")
    monkeypatch.setattr(gemini_tts, "MONTHLY_USD_CAP", 0.0)
    monkeypatch.setattr(gemini_tts, "synthesize_scene",
                        lambda *a: (_ for _ in ()).throw(AssertionError("상한이면 부르지 않아야 한다")))
    stats = {}
    video.render_video([{"caption": "a", "narration": "하나."}, {"caption": "b", "narration": "둘."}], job_id="gemini_cap",
                       voice="gemini-3.8-flash-tts/Iapetus", tts_stats=stats)
    assert stats["used_voice"] == FALLBACK_VOICE and "월 상한" in stats["engine_fallback"]


def test_tts_meta_for_gemini_and_its_fallback():
    from popory_content import video
    m = video.tts_meta("gemini-3.8-flash-tts/Iapetus",
                       {"sentences": 10, "used_voice": "gemini-3.8-flash-tts/Iapetus"})
    assert m["family"] == "Gemini" and m["speaking_rate"] is None and m["fallback"] is False
    assert "requested_voice" not in m
    m = video.tts_meta("gemini-3.8-flash-tts/Iapetus",
                       {"sentences": 10, "used_voice": "ko-KR-Neural2-C", "engine_fallback": "월 상한 초과 예상"})
    assert m["voice"] == "ko-KR-Neural2-C" and m["family"] == "Neural2"
    assert m["requested_voice"] == "gemini-3.8-flash-tts/Iapetus"
    assert m["fallback"] is True and m["engine_fallback"] == "월 상한 초과 예상"


def test_wrap_chunks_breaks_at_meaning_boundaries():
    from popory_content.video import _wrap_chunks
    s = "복리는 수익률이 아니라 시간에 붙습니다, 그래서 버티는 사람에게만 열리는 문이 되고 대부분은 그걸 끝내 못 견딥니다."
    assert _wrap_chunks(s, 30) == ["복리는 수익률이 아니라 시간에 붙습니다,", "그래서 버티는 사람에게만 열리는 문이 되고",
                                   "대부분은 그걸 끝내 못 견딥니다."]
    # 숫자와 단위(1,800만 달러), 꾸밈말과 명사는 한 줄에 둔다
    for chunks in (_wrap_chunks("1977년 1,800만 달러였던 펀드 자산은 140억 달러까지 불어났습니다.", w) for w in (18, 30)):
        for a, b in zip(chunks, chunks[1:]):
            assert not (a.endswith("만") and b.startswith("달러"))
            assert not (a.endswith("억") and b.startswith("달러"))
    chunks = _wrap_chunks("우리가 매일 할 수 있는 것은 생각보다 훨씬 많습니다.", 12)
    assert all(not c.endswith("할") for c in chunks) and all(not c.startswith("것") for c in chunks)


def test_chunk_spans_use_snapped_cuts():
    from popory_content.video import _chunk_spans
    spans = _chunk_spans(["앞 줄", "뒷 줄"], start=10.0, speech_dur=4.0, end=4.7 + 10.0, cuts=[1.3])
    assert spans == [(10.0, 11.3), (11.3, 14.7)]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg 필요")
def test_snap_chunk_cuts_lands_on_real_pause(tmp_path):
    # 글자 수 비례 예상(약 1.0초)이 아니라 실제 숨(1.6~1.9초) 끝 직전에서 다음 줄로 넘어간다
    from popory_content import video, gemini_tts
    import math
    from array import array
    a = array("h")
    a.extend(int(8000 * math.sin(2 * math.pi * 220 * t / 24000)) for t in range(int(24000 * 1.6)))
    a.extend([0] * int(24000 * 0.3))
    a.extend(int(8000 * math.sin(2 * math.pi * 220 * t / 24000)) for t in range(int(24000 * 0.6)))
    wav = tmp_path / "s.wav"
    gemini_tts.write_wav(a.tobytes(), 24000, wav)
    cuts = video._snap_chunk_cuts(wav, ["가나다라마", "바사라자차"], 2.5)
    assert cuts == pytest.approx([1.9 - video.SNAP_LEAD_S], abs=0.03)


def test_render_video_gemini_resynthesizes_only_the_suspect_scene(monkeypatch, tmp_path):
    # 묶음 정렬에서 말빠르기가 주변과 크게 다른 장면(모델이 문장을 건너뛰었을 수 있다)만 다시 합성하고,
    # 나머지 장면은 묶음 오디오를 그대로 쓴다 — 다시 합성할수록 요청이 늘고 목소리도 달라진다.
    from popory_content import video, gemini_tts
    _gemini_stub(monkeypatch, tmp_path, video, gemini_tts)
    calls = []
    monkeypatch.setattr(gemini_tts, "synthesize_scene", _fake_gemini(calls))
    real = gemini_tts.split_chunk

    def suspect_second(pcm, rate, scene_weights, stats=None):
        got = real(pcm, rate, scene_weights, stats)
        return [got[0], None] if len(scene_weights) == 2 else got

    monkeypatch.setattr(gemini_tts, "split_chunk", suspect_second)
    stats = {}
    scenes = [{"caption": "a", "narration": "하나입니다. 둘입니다."}, {"caption": "b", "narration": "셋입니다. 넷이죠."}]
    video.render_video(scenes, job_id="gemini_suspect", voice="gemini-3.8-flash-tts/Iapetus", tts_stats=stats)
    assert len(calls) == 2 and "\n\n" in calls[0] and calls[1] == "셋입니다. 넷이죠."
    assert stats["rechunked_scenes"] == 1 and stats["gemini_requests"] == 2
    work = video.TMP / "video_gemini_suspect"
    assert (work / "g0_0.wav").exists() and (work / "g1_1.wav").exists()


def test_render_video_gemini_matches_every_scene_to_the_video_median(monkeypatch, tmp_path):
    # 2026-10-26: Gemini 는 한 요청 안에서도 장면(문단)마다 음역대를 바꿔 읽었다(같은 요청 안 5.7반음). 요청이 아니라
    # 장면마다 재서 장면들의 중앙값에 맞추고, 요청 단위 재합성은 하지 않는다.
    from popory_content import video, gemini_tts
    _gemini_stub(monkeypatch, tmp_path, video, gemini_tts)
    calls = []
    monkeypatch.setattr(gemini_tts, "synthesize_scene", _fake_gemini(calls))
    monkeypatch.setattr(video, "_has_rubberband", lambda: True)
    # 처음 세 번은 장면 0·1·2 를 잰 값, 넷째는 장면 0 을 보정한 뒤 다시 잰 값
    seq = [150.0, 120.0, 122.0, 122.0]
    monkeypatch.setattr(gemini_tts, "voice_profile", lambda pcm, rate, chars: {
        "f0": seq.pop(0) if len(seq) > 1 else seq[0], "tilt_db": -12.0, "cps": 7.0, "speech_s": 10.0})
    applied = []
    monkeypatch.setattr(video, "_filter_pieces",
                        lambda pieces, rate, af, work, tag: applied.append((tag, af)) or pieces)
    scenes = [{"caption": str(i), "narration": "첫 문장입니다. 두 번째 문장이죠."} for i in range(3)]
    stats = {}
    video.render_video(scenes, job_id="scene_match", voice="gemini-3.8-flash-tts/Iapetus", tts_stats=stats)
    assert len(calls) == 1 and stats["gemini_requests"] == 1                # 다시 뽑지 않는다
    # 기준 = 중앙값 122Hz. 장면 0(150Hz)만 3.6반음 내린다(음색 보존 rubberband, 상한 4반음). 장면 1(120Hz)은 0.29반음 — 그대로
    assert applied == [("s0_0", f"rubberband=pitch={122 / 150:.6f}:tempo=1.0000:transients=smooth:formant=preserved:pitchq=quality")]
    sm = video.tts_meta("gemini-3.8-flash-tts/Iapetus", stats)["scene_match"]
    assert sm["engine"] == "rubberband" and sm["target_f0"] == 122.0
    assert [r["f0"] for r in sm["scenes"]] == [150.0, 120.0, 122.0] and sm["scenes"][0]["after_f0"] == 122.0
    assert sm["spread_semitones"] == pytest.approx(3.86, abs=0.01) and sm["spread_after_semitones"] == pytest.approx(0.29, abs=0.01)
    work = video.TMP / "video_scene_match"
    assert all((work / f"g{i}_{j}.wav").exists() for i in range(3) for j in range(2))


def test_match_scenes_caps_total_shelf_and_leaves_tempo(monkeypatch, tmp_path):
    # 검토 지적: 셸프 상한이 패스마다 따로라 두 번 합쳐 ±6dB 까지 걸렸다. 또 장면 단위 말빠르기는 음량에 끌려
    # 잘못 재므로 맞추지 않는다.
    from popory_content import video, gemini_tts
    monkeypatch.setattr(video, "_has_rubberband", lambda: True)
    prof = {0: {"f0": 120.0, "tilt_db": -18.0, "cps": 6.0, "speech_s": 10.0},
            1: {"f0": 120.0, "tilt_db": -10.0, "cps": 8.0, "speech_s": 10.0},
            2: {"f0": 120.0, "tilt_db": -10.0, "cps": 8.0, "speech_s": 10.0}}
    calls = iter([prof[0], prof[1], prof[2], {**prof[0], "tilt_db": -16.0}])
    monkeypatch.setattr(gemini_tts, "voice_profile", lambda pcm, rate, chars: next(calls, {**prof[0], "tilt_db": -16.0}))
    applied = []
    monkeypatch.setattr(video, "_filter_pieces", lambda pieces, rate, af, work, tag: applied.append(af) or pieces)
    raw = {i: ([b"\x10\x00" * 24000], 24000, False) for i in range(3)}
    video._match_scenes(raw, [[20]] * 3, tmp_path, {})
    # 장면 0: 1차 셸프 +3dB(상한) 뒤에도 6dB 어두우면 2차는 남은 폭 0 — 걸지 않는다. 빠르기(6 vs 8자/초)도 그대로.
    assert applied == ["treble=g=3.0:f=1200"]


def test_match_scenes_leaves_pitch_of_mismeasured_scenes(monkeypatch, tmp_path):
    # 옥타브 오측정처럼 옮길 폭이 6반음을 넘는 장면은 음높이를 두고 기록만 남긴다. 문장마다 음높이가 크게 오르내리는
    # 장면은 그대로 옮긴다 — 실제 Gemini 낭독은 정상 장면도 문장 사이 사분위 범위가 5반음까지 갔다(2026-10-26 실측).
    from popory_content import video
    monkeypatch.setattr(video, "_has_rubberband", lambda: True)
    applied = []
    monkeypatch.setattr(video, "_filter_pieces", lambda pieces, rate, af, work, tag: applied.append((tag, af)) or pieces)
    same = lambda f0: [_voiced_pcm(f0, 2.0) for _ in range(3)]
    raw = {0: (same(120.0), 24000, False), 1: (same(121.0), 24000, False), 2: (same(119.0), 24000, False),
           3: ([_voiced_pcm(f, 2.0) for f in (100.0, 125.0, 150.0, 115.0)], 24000, False),   # 문장마다 크게 오르내림
           4: (same(250.0), 24000, False)}                                                     # 한 옥타브 위로 잰 장면
    stats = {}
    video._match_scenes(raw, [[10] * 4] * 5, tmp_path, stats)
    recs = {r["scene"]: r for r in stats["scene_match"]["scenes"]}
    assert recs[4]["pitch_skipped"] < -6 and not any(t.startswith("s4_") and "rubberband" in af for t, af in applied)
    assert "pitch_skipped" not in recs[3]


def _voiced_pcm(f0, seconds, rate=24000):
    import math
    from array import array
    a = array("h")
    ph = 0.0
    for i in range(int(seconds * rate)):
        ph += 2 * math.pi * f0 * (1 + 0.02 * math.sin(2 * math.pi * 3 * i / rate)) / rate
        a.append(int(5000 * sum((0.6 / h) * math.sin(h * ph) for h in range(1, 16))))
    return a.tobytes()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg 필요")
def test_filter_pieces_keeps_sentence_ends_when_rubberband_drops_tail(tmp_path):
    # rubberband 는 입력 길이가 1024 의 배수면 끝에서 약 80ms 를 버린다(ffmpeg 6.1 실측). 예전엔 길이 비율로 다시 잘라
    # 장면 마지막 문장 끝이 그만큼 깎였다 — 길이를 바꾸지 않는 필터는 같은 자리에서 잘라야 한다.
    import math
    from array import array
    from popory_content import video
    if not video._has_rubberband():
        pytest.skip("ffmpeg 에 rubberband 없음")
    spacer = int(24000 * video.SCENE_FILTER_SPACER_S)
    n1 = 48000
    n2 = 1024 * 100 - 3 * spacer - n1                     # 이어 붙인 길이가 1024 의 배수
    p1, p2 = _voiced_pcm(130.0, n1 / 24000), _voiced_pcm(130.0, n2 / 24000)
    af = "rubberband=pitch=1.059463:tempo=1.0000:transients=smooth:formant=preserved:pitchq=quality"
    out = video._filter_pieces([p1, p2], 24000, af, tmp_path, "trunc")
    assert [len(x) // 2 for x in out] == [n1, n2]
    tail = array("h")
    tail.frombytes(out[1][-2 * 2400:-2 * 720])             # 끝 30ms 페이드 앞 70ms
    assert math.sqrt(sum(x * x for x in tail) / len(tail)) > 1000            # 마지막 문장 끝이 살아 있다


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg 필요")
@pytest.mark.parametrize("formant_safe", [True, False])
def test_match_scenes_moves_pitch_only_with_rubberband_keeping_pieces(monkeypatch, tmp_path, formant_safe):
    # 실제 ffmpeg: 장면마다 음높이가 다른 소리(110·125·140Hz)를 가운데(125Hz)로 옮기고, 조각 수·길이는 그대로 둔다
    from popory_content import video, gemini_tts
    if formant_safe and not video._has_rubberband():
        pytest.skip("ffmpeg 에 rubberband 없음")
    monkeypatch.setattr(video, "_has_rubberband", lambda: formant_safe)
    raw = {i: ([_voiced_pcm(f0, 2.5), _voiced_pcm(f0, 2.0)], 24000, False) for i, f0 in enumerate((110.0, 125.0, 140.0))}
    stats = {}
    out = video._match_scenes(raw, [[20, 16]] * 3, tmp_path, stats)
    for i, f0_in in enumerate((110.0, 125.0, 140.0)):
        assert [len(p) / 2 / 24000 for p in out[i][0]] == pytest.approx([2.5, 2.0], abs=0.03)
        f0 = gemini_tts.voice_profile(b"".join(out[i][0]), 24000, 36)["f0"]
        # rubberband 가 없으면 음높이는 옮기지 않는다 — asetrate 로 장면마다 옮기면 음색(포먼트)이 장면마다 튄다
        assert abs(gemini_tts._semitones(f0 / (125.0 if formant_safe else f0_in))) < 0.35, (i, f0)
    sm = stats["scene_match"]
    assert sm["engine"] == ("rubberband" if formant_safe else "pitch_off")
    assert sm["spread_semitones"] > 4
    assert sm["spread_after_semitones"] < 0.7 if formant_safe else sm["spread_after_semitones"] > 4


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg 필요")
def test_match_scenes_levels_loudness_after_filters_without_clipping(monkeypatch, tmp_path):
    # 음량은 필터를 다 건 뒤에 맞춘다 — 셸프·음높이 보정이 음량·피크를 바꾸므로, 먼저 맞추면 다시 벌어지고
    # 피크 가까이 큰 장면은 보정 뒤 깨진다(검토 지적). 큰 장면(피크 ~28000)을 크게 옮겨도 깨지지 않아야 한다.
    from array import array
    from popory_content import video

    def scaled(f0, amp, spikes=False):
        a = array("h")
        a.frombytes(_voiced_pcm(f0, 5.0))             # 장면 측정은 발화 4초 이상만 믿는다
        a = array("h", (int(x * amp) for x in a))
        if spikes:                                     # 짧은 파열음처럼 피크만 31000 가까이
            for k in range(2000, len(a), 12000):
                a[k] = 31000
        return a.tobytes()

    raw = {0: ([scaled(160.0, 1.9, spikes=True)], 24000, False), 1: ([scaled(125.0, 0.7)], 24000, False),
           2: ([scaled(120.0, 1.0)], 24000, False)}
    stats = {}
    out = video._match_scenes(raw, [[20]] * 3, tmp_path, stats)
    levels = []
    for i in range(3):
        rms, peak = video._speech_level(out[i][0], 24000)
        assert peak < 32767, (i, peak)
        levels.append(20 * __import__("math").log10(rms))
    assert max(levels) - min(levels) < 0.5, levels
    assert stats["scene_match"]["scenes"][0]["filters"]                      # 큰 장면도 실제로 보정했다


def test_render_video_gemini_voice_match_can_be_disabled(monkeypatch, tmp_path):
    from popory_content import video, gemini_tts
    _gemini_stub(monkeypatch, tmp_path, video, gemini_tts)
    monkeypatch.setattr(gemini_tts, "MATCH_ENABLED", False)
    calls = []
    monkeypatch.setattr(gemini_tts, "synthesize_scene", _fake_gemini(calls))
    monkeypatch.setattr(gemini_tts, "voice_profile", lambda *a: pytest.fail("끄면 재지 않는다"))
    narration = "가" * 180 + ". " + "나" * 6 + "?"
    stats = {}
    video.render_video([{"caption": str(i), "narration": narration} for i in range(17)],
                       job_id="gemini_nomatch", voice="gemini-3.8-flash-tts/Iapetus", tts_stats=stats)
    assert len(calls) == 2 and "scene_match" not in stats


def test_split_keeps_name_initials_in_one_sentence():
    # E.H. 카 영상(2026-10-05): 이니셜 마침표에서 끊겨 "E." "H." 가 따로 자막·문장이 되고 싱크가 밀렸다
    assert _split_sentences("E.H. 카는 역사를 물었습니다. 답은 대화였죠.") == [
        "E.H. 카는 역사를 물었습니다.", "답은 대화였죠."]
    assert _split_sentences("피터 F. 드러커와 J.R.R. 톨킨, C. S. 루이스입니다.") == [
        "피터 F. 드러커와 J.R.R. 톨킨, C. S. 루이스입니다."]
    # 이니셜이 아닌 마침표는 그대로 끊는다(앞이 단어·숫자)
    assert _split_sentences("그는 CEO. 그리고 작가.") == ["그는 CEO.", "그리고 작가."]


def test_wrap_does_not_split_initials_from_name():
    from popory_content.video import _wrap_chunks
    for sentence in ("E.H. 카는 역사란 현재와 과거 사이의 끊임없는 대화라고 말했습니다.",
                     "경영학의 아버지로 불리는 피터 F. 드러커는 지식 노동자라는 말을 처음 썼습니다."):
        chunks = _wrap_chunks(sentence, 30)
        assert not any(c.endswith(("E.H.", "F.")) for c in chunks), chunks
        assert not any(c.startswith(("F.", "카는", "드러커는")) for c in chunks), chunks


def test_whole_scene_subtitles_use_aligned_sentence_pauses(monkeypatch, tmp_path):
    # 문장 조각으로 나누지 못해 장면 통째로 쓰는 경우에도 자막 경계는 발화량 비례가 아니라, 문장 조각 정렬과
    # 같은 방식(gemini_tts.sentence_cuts)으로 고른 숨에서 — 말이 다시 시작되기 조금 전에 바꾼다.
    from popory_content import video, gemini_tts
    _gemini_stub(monkeypatch, tmp_path, video, gemini_tts)
    monkeypatch.setattr(gemini_tts, "synthesize_scene", _fake_gemini([]))
    monkeypatch.setattr(gemini_tts, "split_chunk", lambda pcm, rate, sw, stats=None: None)   # 묶음 정렬 실패
    real = gemini_tts.split_sentences
    monkeypatch.setattr(gemini_tts, "split_sentences",
                        lambda pcm, rate, w, paragraph_after=(): None if len(w) > 1 else real(pcm, rate, w))
    monkeypatch.setattr(video, "_decode_pcm", lambda path, rate=24000: b"\x00\x00" * 2400)
    seen = []
    monkeypatch.setattr(gemini_tts, "sentence_cuts",
                        lambda pcm, rate, w: seen.append(list(w)) or [(0.62, 0.78)])
    scenes = [{"caption": "a", "narration": "하나입니다. 둘입니다."}, {"caption": "b", "narration": "셋입니다. 넷이죠."}]
    _, _, _, cues = video.render_video(scenes, job_id="whole_cuts", voice="gemini-3.8-flash-tts/Iapetus")
    assert seen and len(seen[0]) == 2
    first = [c for c in cues if c[2] in ("하나입니다.", "둘입니다.")]
    assert first[0][1] == pytest.approx(0.70) and first[1][0] == pytest.approx(0.70)   # 0.78 - 0.08


def test_clip_length_is_frame_aligned_and_audio_trimmed_to_the_same_samples():
    # 2026-10-09: 클립 오디오(AAC) 끝 채움이 이어 붙일 때 쌓여 장면마다 소리가 늦어졌다 — 클립 길이를 프레임
    # 경계로 맞추고 오디오를 정확히 같은 샘플 수로 자른다(1프레임 = 800샘플).
    from popory_content import video as V
    assert abs(V._frame_align(9.1) - 273 / 30) < 1e-9          # 이미 프레임 경계면 그대로
    assert abs(V._frame_align(9.101) - 274 / 30) < 1e-9        # 아니면 다음 프레임으로 올린다
    assert abs(V._frame_align(3.5) - 3.5) < 1e-9 and V._frame_align(1.0) == 1.0
    chain = V._clip_audio_chain("[1:a]", 274 / 30)
    assert chain.startswith("[1:a]aresample=24000,") and "apad,atrim=end_sample=219200" in chain


def test_scene_clips_use_pcm_audio_without_shortest(monkeypatch, tmp_path):
    from popory_content import video
    cmds = []
    _render_stub(monkeypatch, tmp_path, video)
    monkeypatch.setattr(video, "_run", lambda cmd: cmds.append(cmd))
    monkeypatch.setattr(video, "_master_audio", lambda src, out, bgm, scale=None: None)
    monkeypatch.setattr(video, "_pick_bgm", lambda d, j: None)
    video.render_video([{"caption": "a", "narration": "n1."}, {"caption": "b", "narration": "n2."}], job_id="pcmclip")
    scene = [c for c in cmds if str(c[-1]).endswith(".mkv") and "scene_" in str(c[-1])]   # 출력이 장면 클립인 명령
    assert len(scene) == 2
    for c in scene:
        assert c[c.index("-c:a") + 1] == "pcm_s16le" and "-shortest" not in c and "[aout]" in c
    join = [c for c in cmds if any(str(x).endswith("joined.mkv") for x in c)]
    assert join and join[0][join[0].index("-c:a") + 1] == "pcm_s16le"


# ---- 영상 도구(ffmpeg·ffprobe) 고장: 원인이 보이는 메시지, 생성 전 확인 ----

DYLD_STDERR = ("dyld[1234]: Library not loaded: /opt/homebrew/opt/x265/lib/libx265.216.dylib\n"
               "  Referenced from: <ABC> /opt/homebrew/Cellar/ffmpeg/8.0/lib/libavcodec.62.dylib\n"
               "  Reason: tried: '/opt/homebrew/opt/x265/lib/libx265.216.dylib' (no such file), "
               "'/opt/homebrew/Cellar/x265/4.3/lib/libx265.216.dylib' (no such file)")


def test_tool_failure_names_the_missing_library_and_the_fix():
    from popory_content.video import _tool_failure
    msg = _tool_failure("ffprobe", -6, DYLD_STDERR)
    assert "ffprobe 실행 불가" in msg and "libx265.216.dylib" in msg
    assert "brew upgrade ffmpeg" in msg
    assert "mebrew/opt" not in msg                     # 예전처럼 잘린 경로 꼬리가 아니다


def test_tool_failure_finds_the_library_even_when_the_head_line_was_cut():
    from popory_content.video import _tool_failure
    cut = DYLD_STDERR[DYLD_STDERR.index("Reason"):]     # "Library not loaded" 줄이 잘린 경우
    msg = _tool_failure("ffprobe", -6, "dyld: " + cut)
    assert "libx265.216.dylib" in msg


def test_tool_failure_keeps_the_tail_for_ordinary_errors():
    from popory_content.video import _tool_failure
    assert _tool_failure("ffmpeg", 1, "x" * 500 + "Invalid argument", tail=50).endswith("Invalid argument")
    assert _tool_failure("ffmpeg", 1, "boom").startswith("ffmpeg exit 1: ")


def test_duration_raises_the_readable_message(monkeypatch, tmp_path):
    from popory_content import video
    monkeypatch.setattr(video.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a[0], -6, "", DYLD_STDERR))
    with pytest.raises(video.VideoError, match="libx265.216.dylib"):
        video._duration(tmp_path / "x.mp3")


def test_media_tools_problem_ok_broken_and_missing(monkeypatch):
    from popory_content import video
    monkeypatch.setattr(video.subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, "ffmpeg version 8", ""))
    assert video.media_tools_problem() is None

    def broken(cmd, **k):
        return subprocess.CompletedProcess(cmd, -6, "", DYLD_STDERR) if "ffprobe" in cmd[0] else subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(video, "FFPROBE_BIN", "/opt/homebrew/bin/ffprobe")
    monkeypatch.setattr(video.subprocess, "run", broken)
    assert "ffprobe 실행 불가" in video.media_tools_problem()

    def missing(cmd, **k):
        raise FileNotFoundError(cmd[0])
    monkeypatch.setattr(video.subprocess, "run", missing)
    assert "ffmpeg 없음" in video.media_tools_problem()


def _any_font():
    """카드 렌더 테스트용 글꼴 — 맥(운영)의 FONT_PATH, 없으면 리눅스 CI 의 CJK 글꼴."""
    for cand in (FONT_PATH, "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
                 "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"):
        if Path(cand).exists():
            return cand
    return None


@pytest.mark.skipif(_any_font() is None, reason="글꼴 없음")
def test_stat_card_shrinks_a_long_value_to_fit_the_frame(monkeypatch, tmp_path):
    """숫자 카드의 value 는 화면 폭의 80% 를 넘지 않게 글자 크기를 줄인다 — 세로 화면에서도 잘리지 않아야 한다."""
    from PIL import Image
    font = _any_font()
    monkeypatch.setattr(_video, "FONT_PATH", font)
    if font != FONT_PATH:
        monkeypatch.setattr(_video, "FONT_INDEX_BOLD", 0)
    for portrait, (w, h) in ((False, (1920, 1080)), (True, (1080, 1920))):
        out = tmp_path / f"stat_{portrait}.png"
        _video._render_graphic_card_png({"type": "stat", "value": "1,234억 5천만 원", "label": "숫자 설명"}, out,
                                        portrait=portrait)
        img = Image.open(out).convert("RGB")
        assert img.size == (w, h)
        # 좌우 끝 5% 띠에는 글자(밝은 픽셀)가 없어야 한다 — 넘쳤다면 여기에 걸린다.
        for box in ((0, 0, int(w * 0.05), h), (int(w * 0.95), 0, w, h)):
            assert img.crop(box).convert("L").getextrema()[1] < 60


def test_env_fallback_voice_gets_its_family_rate_and_a_safe_second_try(monkeypatch):
    """POPORY_TTS_FALLBACK_VOICE 로 바꾼 대체 음성은 계열 말속도로 읽고, 합성이 실패하면 기본 대체 음성으로 다시 시도한다."""
    calls = []

    def fake(text, voice="x", speaking_rate=None):
        calls.append((voice, speaking_rate))
        return None if "Iapetus" in voice else b"ok"
    monkeypatch.setattr(_video, "synthesize", fake)
    monkeypatch.setattr(_video, "FALLBACK_VOICE", "ko-KR-Chirp3-HD-Iapetus")
    monkeypatch.delenv("POPORY_TTS_FALLBACK_RATE", raising=False)
    assert _video._synth_cloud("문장입니다.", "ko-KR-Chirp3-HD-Iapetus") == b"ok"
    assert calls == [("ko-KR-Chirp3-HD-Iapetus", 1.06), (_video.DEFAULT_FALLBACK_VOICE, None)]
    # 사용자가 고른 음성·기본 대체 음성은 예전 그대로(말속도 인자 없이 한 번).
    calls.clear()
    assert _video._synth_cloud("문장입니다.", "ko-KR-Chirp3-HD-Aoede") == b"ok"
    monkeypatch.setattr(_video, "FALLBACK_VOICE", _video.DEFAULT_FALLBACK_VOICE)
    assert _video._synth_cloud("문장입니다.", _video.DEFAULT_FALLBACK_VOICE) == b"ok"
    assert calls == [("ko-KR-Chirp3-HD-Aoede", None), (_video.DEFAULT_FALLBACK_VOICE, None)]


def test_fallback_rate_follows_family_unless_overridden(monkeypatch):
    from popory_content import tts
    monkeypatch.delenv("POPORY_TTS_FALLBACK_RATE", raising=False)
    assert tts.fallback_rate("ko-KR-Chirp3-HD-Iapetus") == 1.06
    assert tts.fallback_rate("ko-KR-Neural2-C") == 1.0
    monkeypatch.setenv("POPORY_TTS_FALLBACK_RATE", "0.98")
    assert tts.fallback_rate("ko-KR-Chirp3-HD-Iapetus") == 0.98
    monkeypatch.setenv("POPORY_TTS_FALLBACK_RATE", "빠르게")           # 못 읽는 값은 무시
    assert tts.fallback_rate("ko-KR-Chirp3-HD-Iapetus") == 1.06


def test_sentence_gap_default_is_unchanged_and_chapter_gap_follows():
    """문장 사이 호흡 기본값은 귀로 정한 0.7 그대로다(POPORY_SENTENCE_GAP 은 들어 보고 줄일 때만 쓴다)."""
    import importlib
    import os
    assert "POPORY_SENTENCE_GAP" not in os.environ
    assert _video.SENTENCE_GAP == 0.7 and _video.CHAPTER_GAP == 2 * _video.SENTENCE_GAP


# --- 자연 호흡 방식: 문장 조각으로 자르지 않고 장면 안은 모델 호흡 그대로 ---

def test_render_video_natural_pacing_keeps_scene_audio_whole(monkeypatch, tmp_path):
    from popory_content import video, gemini_tts
    _gemini_stub(monkeypatch, tmp_path, video, gemini_tts)
    monkeypatch.setattr(video, "NATURAL_PACING", True)
    calls = []
    monkeypatch.setattr(gemini_tts, "synthesize_scene", _fake_gemini(calls))
    stats = {}
    scenes = [{"caption": "a", "narration": "첫 문장입니다. 두 번째 문장이죠."},
              {"caption": "b", "narration": "다음 장면 첫 문장. 그리고 끝 문장."}]
    _, _, _, cues = video.render_video(scenes, job_id="gemini_natural", voice="gemini-3.8-flash-tts/Iapetus",
                                       tts_stats=stats)
    assert len(calls) == 1 and stats["gemini_requests"] == 1 and "rechunked_scenes" not in stats
    assert stats["pacing"] == "natural" and len(cues) == 4      # 자막은 그대로 문장 단위
    work = video.TMP / "video_gemini_natural"
    assert (work / "g0.wav").exists() and (work / "g1.wav").exists()
    assert not (work / "g0_0.wav").exists()                      # 문장 조각으로 자르지 않았다
    assert video.tts_meta("gemini-3.8-flash-tts/Iapetus", stats)["pacing"] == "natural"


def test_default_pacing_is_unchanged_until_chosen_by_ear():
    from popory_content import video
    assert video.NATURAL_PACING is False and video.NATURAL_MIN_PAUSE == 0.0


def test_gemini_scene_audio_natural_carries_cuts_and_stretches_short_breaths(monkeypatch, tmp_path):
    import wave
    from popory_content import video, gemini_tts
    monkeypatch.setattr(gemini_tts, "LEDGER", tmp_path / "ledger.json")
    monkeypatch.setattr(gemini_tts, "synthesize_scene", _fake_gemini([]))
    scenes = [{"caption": "a", "narration": "첫 문장입니다. 두 번째 문장이죠."},
              {"caption": "b", "narration": "다음 장면 첫 문장. 그리고 끝 문장."}]

    def run(tag, min_pause):
        work = tmp_path / tag
        work.mkdir()
        out = video._gemini_scene_audio(scenes, "gemini-3.8-flash-tts/Iapetus", work, {}, natural=True,
                                        min_pause=min_pause, match=False)
        secs = []
        for o in out:
            with wave.open(str(o["whole"])) as w:
                secs.append(w.getnframes() / w.getframerate())
        return out, secs

    plain, secs0 = run("plain", 0.0)
    assert all("cuts" in o and len(o["cuts"]) == 1 for o in plain)
    a, b = plain[0]["cuts"][0]
    assert b - a == pytest.approx(0.4, abs=0.03)                 # 가짜 합성기의 문장 사이 숨 0.4초 그대로
    stretched, secs1 = run("stretched", 0.7)
    a, b = stretched[0]["cuts"][0]
    assert b - a == pytest.approx(0.7, abs=0.03)                 # 짧은 숨만 최소 길이로
    assert secs1[0] - secs0[0] == pytest.approx(0.3, abs=0.03)


def test_gemini_scene_audio_natural_resynthesizes_scene_when_boundary_is_unsure(monkeypatch, tmp_path):
    from popory_content import video, gemini_tts
    monkeypatch.setattr(gemini_tts, "LEDGER", tmp_path / "ledger.json")
    calls = []

    def synth(text, voice):
        calls.append(text)
        if "\n\n" in text:                          # 묶음 오디오는 숨이 하나도 없다 → 장면 경계를 못 찾음
            return _pcm_with_pauses(parts=(3.0,)), 24000
        return _fake_gemini([])(text, voice)

    monkeypatch.setattr(gemini_tts, "synthesize_scene", synth)
    stats = {}
    scenes = [{"caption": "a", "narration": "하나입니다. 둘입니다."}, {"caption": "b", "narration": "셋입니다. 넷이죠."}]
    out = video._gemini_scene_audio(scenes, "gemini-3.8-flash-tts/Iapetus", tmp_path, stats, natural=True, match=False)
    assert len(calls) == 3 and stats["rechunked_scenes"] == 2
    assert all(o and "whole" in o and len(o["cuts"]) == 1 for o in out)   # 다시 합성한 장면도 통째 + 자막용 숨


def test_gemini_scene_audio_passes_request_format_only_when_given(monkeypatch, tmp_path):
    from popory_content import video, gemini_tts
    monkeypatch.setattr(gemini_tts, "LEDGER", tmp_path / "ledger.json")
    seen = []

    def synth(text, voice, **kw):
        seen.append(kw)
        return _fake_gemini([])(text, voice)

    monkeypatch.setattr(gemini_tts, "synthesize_scene", synth)
    scenes = [{"caption": "a", "narration": "하나입니다. 둘입니다."}]
    video._gemini_scene_audio(scenes, "gemini-3.8-flash-tts/Iapetus", tmp_path, {}, match=False)
    video._gemini_scene_audio(scenes, "gemini-3.8-flash-tts/Iapetus", tmp_path, {}, match=False,
                              request={"fmt": "structured", "turn_style": ""})
    assert seen == [{}, {"fmt": "structured", "turn_style": ""}]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg 필요")
def test_scene_narration_whole_audio_uses_given_cuts_for_subtitles(tmp_path):
    import math
    from array import array
    from popory_content import video, gemini_tts
    rate = 24000
    tone = lambda sec: [int(8000 * math.sin(2 * math.pi * 220 * t / rate)) for t in range(int(rate * sec))]
    pcm = array("h", tone(1.0) + [0] * int(rate * 0.4) + tone(1.2)).tobytes()
    whole = tmp_path / "g0.wav"
    gemini_tts.write_wav(pcm, rate, whole)
    pre = {"whole": whole, "weights": [20, 24], "cuts": [(1.0, 1.4)]}
    nar = video._scene_narration(0, "첫 문장입니다. 둘째 문장입니다.", pre, "gemini-3.8-flash-tts/Iapetus", tmp_path, {})
    assert video._duration(nar.audio) == pytest.approx(2.6, abs=0.02)      # 숨까지 그대로 이어진 오디오
    assert nar.gaps == [0.0]                                               # 따로 넣는 무음이 없다
    # 다음 문장 자막은 말이 다시 시작되기 0.08초 전에 — 문장 길이에 숨이 들어 있다
    assert nar.seg_durs == pytest.approx([1.32, 1.28], abs=0.02)
    # 줄 전환은 숨을 뺀 실제 발화 길이로 나눈다
    assert nar.speech == pytest.approx([1.0, 1.28], abs=0.02)
    assert [len(x) / 2 / rate for x in nar.seg_audio] == pytest.approx([1.0, 1.28], abs=0.02)


# --- 장면 안 컷 전환: 긴 장면에서 그림을 여러 번 바꾼다 ---

def test_shot_frames_cut_only_where_a_sentence_starts():
    from popory_content import video
    fps = video.FPS
    # 30초 장면, 문장 시작 0·6·13·21·26초 → 3컷이면 10·20초에 가까운 문장 시작(13·21초, 조금 앞)에서 바뀐다
    frames = video._shot_frames([0.0, 6.0, 13.0, 21.0, 26.0], 30.0, 3, min_len=5.0)
    assert sum(frames) == 30 * fps and len(frames) == 3
    lead = round(video.SHOT_LEAD_S * fps)
    assert frames[0] == 13 * fps - lead and frames[0] + frames[1] == 21 * fps - lead
    # 컷이 하나면 장면 전체
    assert video._shot_frames([0.0, 6.0], 30.0, 1) == [30 * fps]


def test_shot_frames_drop_cuts_that_would_be_too_short():
    from popory_content import video
    fps = video.FPS
    # 문장이 하나뿐이면 바꿀 자리가 없다
    assert video._shot_frames([0.0], 20.0, 3) == [20 * fps]
    # 12초 장면을 5초 이상 컷으로는 둘까지만 나눌 수 있다
    frames = video._shot_frames([0.0, 3.0, 6.0, 9.0], 12.0, 3, min_len=5.0)
    assert len(frames) == 2 and sum(frames) == 12 * fps and min(frames) >= 5 * fps
    # 짧은 장면은 나누지 않는다
    assert video._shot_frames([0.0, 2.0, 4.0], 7.0, 3, min_len=5.0) == [7 * fps]


def test_shots_graph_is_unchanged_for_one_shot_and_concats_many():
    from popory_content import video
    assert video._shots_graph(["ZP"], [300], 9) == "[0:v]ZP[v0]"          # 기본(컷 1개)은 예전 그래프 그대로
    g = video._shots_graph(["A", "B", "C"], [150, 90, 60], 7)
    assert g.startswith("[0:v]A,fps=30,trim=duration=5.000000,setpts=PTS-STARTPTS,setsar=1[b0];")
    assert "[7:v]B,fps=30,trim=duration=3.000000" in g and "[8:v]C,fps=30,trim=duration=2.000000" in g
    assert g.endswith("[b0][b1][b2]concat=n=3:v=1:a=0[v0]")


def test_scene_shots_default_is_one():
    from popory_content import video
    assert video.SCENE_SHOTS_MAX == 1                                   # 그림 수·한도가 늘어나므로 기본은 꺼 둔다


def _capture_runs(monkeypatch, video):
    """ffmpeg 명령을 기록만 하고, 출력 파일은 빈 파일로 만들어 둔다(뒤 단계가 그 파일을 복사한다)."""
    cmds = []

    def run(cmd):
        cmds.append([str(c) for c in cmd])
        Path(str(cmd[-1])).write_bytes(b"")

    monkeypatch.setattr(video, "_run", run)
    # 문장 조각은 4초, 장면 오디오(문장 넷 + 사이 무음)는 20초로 본다 — 스텁이 전부 같은 길이를 주면 장면이 문장보다 짧아진다.
    monkeypatch.setattr(video, "_duration", lambda path: 20.0 if Path(str(path)).name in ("0.wav", "0_chapter.wav") else 4.0)
    return cmds


def test_render_video_uses_extra_images_as_cuts_in_longform_only(monkeypatch, tmp_path):
    from popory_content import video
    _render_stub(monkeypatch, tmp_path, video)
    monkeypatch.setattr(video, "TMP", tmp_path)
    monkeypatch.setattr(video, "_master_audio", lambda src, out, bgm, scale=None: None)
    monkeypatch.setattr(video, "SCENE_SHOTS_MAX", 3)
    monkeypatch.setattr(video, "SHOT_MIN_SECONDS", 1.0)
    monkeypatch.setattr(video, "_pan_headroom", lambda size, portrait=False: 0)
    cmds = _capture_runs(monkeypatch, video)
    asked = []
    scenes = [{"caption": "a", "narration": "하나입니다. 둘입니다. 셋입니다. 넷입니다.", "image_prompt": "p0",
               "extra_image_prompts": ["p1", "p2", "p3"]},
              {"caption": "b", "narration": "짧은 장면.", "image_prompt": "q0"}]
    _, missing, total, _ = video.render_video(scenes, job_id="shots", image_fetcher=lambda p: asked.append(p) or b"IMG")
    assert asked == ["p0", "p1", "p2", "q0"]                            # 장면당 최대 3컷 — 넷째 그림은 만들지 않는다
    assert (missing, total) == (0, 4)
    scene0 = next(c for c in cmds if c[-1].endswith("scene_0.mkv"))
    graph = scene0[scene0.index("-filter_complex") + 1]
    assert "concat=n=3:v=1:a=0[v0]" in graph
    assert any(a.endswith("0_s1.png") for a in scene0) and any(a.endswith("0_s2.png") for a in scene0)
    # 컷이 여럿이면 프레임 수를 못 박는다 — "-t" 만으로는 한 프레임이 더 나가 자막이 장면마다 조금씩 밀린다
    assert scene0[scene0.index("-frames:v") + 1] == str(20 * video.FPS)
    scene1 = next(c for c in cmds if c[-1].endswith("scene_1.mkv"))
    assert "concat=" not in scene1[scene1.index("-filter_complex") + 1]   # 추가 그림이 없는 장면은 예전 그대로
    assert "-frames:v" not in scene1

    asked.clear()
    video.render_video(scenes, job_id="shots_p", image_fetcher=lambda p: asked.append(p) or b"IMG", portrait=True)
    assert asked == ["p0", "q0"]                                        # 쇼츠는 장면이 짧아 적용하지 않는다


def test_render_video_drops_failed_extra_image_and_promotes_when_first_fails(monkeypatch, tmp_path):
    from popory_content import video
    _render_stub(monkeypatch, tmp_path, video)
    monkeypatch.setattr(video, "TMP", tmp_path)
    monkeypatch.setattr(video, "_master_audio", lambda src, out, bgm, scale=None: None)
    monkeypatch.setattr(video, "SCENE_SHOTS_MAX", 3)
    monkeypatch.setattr(video, "SHOT_MIN_SECONDS", 1.0)
    monkeypatch.setattr(video, "_pan_headroom", lambda size, portrait=False: 0)
    cards = []
    monkeypatch.setattr(video, "_render_card", lambda t, s, out, **k: cards.append((out.name, k.get("bg_image_bytes"))))
    cmds = _capture_runs(monkeypatch, video)
    scenes = [{"caption": "a", "narration": "하나입니다. 둘입니다. 셋입니다.", "image_prompt": "bad",
               "extra_image_prompts": ["ok1", "bad2"]}]
    fetch = lambda p: None if p.startswith("bad") else p.encode()
    _, missing, total, _ = video.render_video(scenes, job_id="shots_fail", image_fetcher=fetch)
    assert (missing, total) == (2, 3)                                   # 못 만든 그림은 누락으로 센다
    assert cards == [("0.png", b"ok1")]                                 # 남은 그림 한 장이 장면 전체를 맡는다(단색 화면 대신)
    scene0 = next(c for c in cmds if c[-1].endswith("scene_0.mkv"))
    assert "concat=" not in scene0[scene0.index("-filter_complex") + 1]


def test_extra_shot_files_are_named_by_prompt_order_and_stale_ones_removed(monkeypatch, tmp_path):
    from popory_content import video
    _render_stub(monkeypatch, tmp_path, video)
    monkeypatch.setattr(video, "TMP", tmp_path)
    monkeypatch.setattr(video, "_master_audio", lambda src, out, bgm, scale=None: None)
    monkeypatch.setattr(video, "SCENE_SHOTS_MAX", 3)
    monkeypatch.setattr(video, "SHOT_MIN_SECONDS", 1.0)
    monkeypatch.setattr(video, "_pan_headroom", lambda size, portrait=False: 0)
    cards = []
    monkeypatch.setattr(video, "_render_card", lambda t, s, out, **k: cards.append((out.name, k.get("bg_image_bytes"))))
    _capture_runs(monkeypatch, video)
    work = tmp_path / "video_shots_names"
    work.mkdir()
    (work / "0_s3.png").write_bytes(b"old")                       # 지난 렌더(다른 대본)가 남긴 추가 컷
    scenes = [{"caption": "a", "narration": "하나입니다. 둘입니다. 셋입니다. 넷입니다.", "image_prompt": "p0",
               "extra_image_prompts": ["bad1", "ok2"]}]
    fetch = lambda p: None if p.startswith("bad") else p.encode()
    video.render_video(scenes, job_id="shots_names", image_fetcher=fetch)
    # 첫 추가 그림이 실패해도 둘째 그림의 파일 이름은 '둘째 프롬프트' 그대로다 — 재렌더가 프롬프트와 파일을 짝짓는다
    assert cards == [("0.png", b"p0"), ("0_s2.png", b"ok2")]
    assert not (work / "0_s3.png").exists()                       # 남아 있으면 재렌더가 엉뚱한 그림을 다시 쓴다


def test_env_int_survives_typos(monkeypatch):
    from popory_content import video
    for raw, want in (("", 1), ("abc", 1), ("2.0", 2), ("3", 3), ("99", 4), ("-5", 1)):
        monkeypatch.setenv("POPORY_SCENE_SHOTS", raw)
        assert video._env_int("POPORY_SCENE_SHOTS", 1, 1, 4) == want   # 오타 하나로 워커가 뜨지 못하면 안 된다


def test_render_video_does_not_generate_images_a_short_scene_cannot_use(monkeypatch, tmp_path):
    from popory_content import video
    _render_stub(monkeypatch, tmp_path, video)
    monkeypatch.setattr(video, "TMP", tmp_path)
    monkeypatch.setattr(video, "_master_audio", lambda src, out, bgm, scale=None: None)
    monkeypatch.setattr(video, "SCENE_SHOTS_MAX", 3)
    monkeypatch.setattr(video, "_pan_headroom", lambda size, portrait=False: 0)
    _capture_runs(monkeypatch, video)                                   # 장면 20초, 문장 시작 0·4.7·9.4·14.1초
    asked = []
    scenes = [{"caption": "a", "narration": "하나입니다. 둘입니다. 셋입니다. 넷입니다.", "image_prompt": "p0",
               "extra_image_prompts": ["p1", "p2"]}]
    monkeypatch.setattr(video, "SHOT_MIN_SECONDS", 8.0)                 # 8초 이상 컷으로는 둘까지만 나눌 수 있다
    _, missing, total, _ = video.render_video(scenes, job_id="shots_short", image_fetcher=lambda p: asked.append(p) or b"IMG")
    assert asked == ["p0", "p1"] and (missing, total) == (0, 2)         # 쓰지 못할 셋째 그림은 만들지 않는다


def test_plan_extra_shots_keeps_video_budget_longest_scenes_first():
    from popory_content import video
    scenes = [{"narration": "가" * 10, "extra_image_prompts": ["a", "b"]},
              {"narration": "가" * 50, "extra_image_prompts": ["a", "b"]},
              {"narration": "가" * 30, "extra_image_prompts": ["a"]},
              {"narration": "가" * 99}]
    # 장면당 상한(첫 장 포함 3)만 걸리면 원하는 만큼 준다. 추가 프롬프트가 없는 장면은 0
    assert video.plan_extra_shots(scenes, per_scene_max=3, total_max=99) == [2, 2, 1, 0]
    # 예산이 모자라면 긴 장면부터 한 장씩 돌아가며 준다
    assert video.plan_extra_shots(scenes, per_scene_max=3, total_max=3) == [1, 1, 1, 0]
    assert video.plan_extra_shots(scenes, per_scene_max=3, total_max=2) == [0, 1, 1, 0]
    assert video.plan_extra_shots(scenes, per_scene_max=3, total_max=4) == [1, 2, 1, 0]
    assert video.plan_extra_shots(scenes, per_scene_max=3, total_max=0) == [0, 0, 0, 0]
    assert video.plan_extra_shots(scenes, per_scene_max=2, total_max=99) == [1, 1, 1, 0]


def test_render_video_caps_extra_images_per_video(monkeypatch, tmp_path):
    from popory_content import video
    _render_stub(monkeypatch, tmp_path, video)
    monkeypatch.setattr(video, "TMP", tmp_path)
    monkeypatch.setattr(video, "_master_audio", lambda src, out, bgm, scale=None: None)
    monkeypatch.setattr(video, "SCENE_SHOTS_MAX", 3)
    monkeypatch.setattr(video, "VIDEO_EXTRA_SHOTS_MAX", 1)
    monkeypatch.setattr(video, "SHOT_MIN_SECONDS", 1.0)
    monkeypatch.setattr(video, "_pan_headroom", lambda size, portrait=False: 0)
    _capture_runs(monkeypatch, video)
    asked = []
    scenes = [{"caption": "a", "narration": "하나입니다. 둘입니다. 셋입니다. 넷입니다.", "image_prompt": "q0",
               "extra_image_prompts": ["q1", "q2"]},
              {"caption": "b", "narration": "하나. 둘.", "image_prompt": "p0", "extra_image_prompts": ["p1"]},
              {"caption": "c", "narration": "끝.", "image_prompt": "r0"}]
    _, missing, total, _ = video.render_video(scenes, job_id="shots_budget",
                                              image_fetcher=lambda p: asked.append(p) or b"IMG")
    assert asked == ["q0", "q1", "p0", "r0"]                            # 영상 전체 예산 1장 — 장면 상한(2장)보다 먼저 걸린다
    assert (missing, total) == (0, 4)


def test_render_video_draws_extra_images_with_extra_fetcher(monkeypatch, tmp_path):
    from popory_content import video
    _render_stub(monkeypatch, tmp_path, video)
    monkeypatch.setattr(video, "TMP", tmp_path)
    monkeypatch.setattr(video, "_master_audio", lambda src, out, bgm, scale=None: None)
    monkeypatch.setattr(video, "SCENE_SHOTS_MAX", 3)
    monkeypatch.setattr(video, "SHOT_MIN_SECONDS", 1.0)
    monkeypatch.setattr(video, "_pan_headroom", lambda size, portrait=False: 0)
    _capture_runs(monkeypatch, video)
    main_asked, extra_asked = [], []
    scenes = [{"caption": "a", "narration": "하나입니다. 둘입니다. 셋입니다. 넷입니다.", "image_prompt": "p0",
               "extra_image_prompts": ["p1", "p2"]}]
    video.render_video(scenes, job_id="shots_light", image_fetcher=lambda p: main_asked.append(p) or b"IMG",
                       extra_image_fetcher=lambda p: extra_asked.append(p) or b"IMG")
    assert main_asked == ["p0"] and extra_asked == ["p1", "p2"]        # 추가 컷은 가벼운 검수 경로로 그린다


# --- 장면 배경 확대 선명화(BG_SHARPEN) ---

def _edge_image(w: int, h: int) -> "_Image.Image":
    """왼쪽 절반은 어둡고 오른쪽 절반은 밝은 그림 — 가장자리 선명도를 재기 좋다."""
    im = _Image.new("RGB", (w, h), (40, 40, 40))
    im.paste((210, 210, 210), (w // 2, 0, w, h))
    return im


def _overshoot(im: "_Image.Image") -> int:
    """가장자리 근처에서 원래 밝기 범위(40~210)를 벗어난 정도. 언샤프 마스크가 걸리면 0보다 크다."""
    lo, hi = im.convert("L").getextrema()
    return max(0, 40 - lo) + max(0, hi - 210)


def test_cover_sharpens_only_when_upscaling():
    small = _edge_image(1536, 1024)
    plain = _video._cover(small, 1920, 1280)
    sharp = _video._cover(small, 1920, 1280, sharpen=True)
    assert sharp.size == plain.size == (1920, 1280)
    assert _overshoot(sharp) > _overshoot(plain)          # 확대할 때는 가장자리를 되살린다
    big = _edge_image(2400, 1600)
    assert _video._cover(big, 1920, 1280, sharpen=True).tobytes() == _video._cover(big, 1920, 1280).tobytes()


def test_cover_sharpen_off_switch(monkeypatch):
    monkeypatch.setattr(_video, "BG_SHARPEN", 0)
    small = _edge_image(1536, 1024)
    assert _video._cover(small, 1920, 1280, sharpen=True).tobytes() == _video._cover(small, 1920, 1280).tobytes()


def test_thumbnail_and_default_cover_are_not_sharpened(monkeypatch):
    """썸네일·로고는 예전 그대로다 — sharpen 을 켠 호출(장면 배경)만 달라진다."""
    small = _edge_image(640, 360)
    before = _video._cover(small, 1280, 720).tobytes()
    monkeypatch.setattr(_video, "BG_SHARPEN", 150)
    assert _video._cover(small, 1280, 720).tobytes() == before          # 강도를 바꿔도 기본 호출은 그대로
    assert _video._cover(small, 1280, 720, sharpen=True).tobytes() != before


def test_render_card_does_not_sharpen_reused_background_twice(tmp_path, monkeypatch):
    """재렌더는 예전 렌더가 남긴 배경 PNG 를 다시 넣는다. 이미 선명화한 그림에 또 걸면 밝은 띠가 생긴다."""
    from PIL import ImageFont as _ImageFont
    default_font = _ImageFont.load_default()      # 맥 한글 폰트가 없는 환경에서도 돌게 — 글자는 이 시험의 대상이 아니다
    monkeypatch.setattr(_video.ImageFont, "truetype", lambda *a, **k: default_font)
    buf = io.BytesIO()
    _edge_image(1536, 1024).save(buf, format="PNG")
    first = tmp_path / "0.png"
    _render_card("", "", first, bg_image_bytes=buf.getvalue(), canvas=(1920, 1180), scrim=False)
    saved = _Image.open(first)
    assert _video._BG_DONE_TAG in saved.info
    again = tmp_path / "again.png"
    _render_card("", "", again, bg_image_bytes=first.read_bytes(), canvas=(1920, 1280), scrim=False)
    expected = _video._cover(saved.convert("RGB"), 1920, 1280)     # 선명화 없이 크기만 다시 맞춘 것
    assert _Image.open(again).convert("RGB").tobytes() == expected.tobytes()


def test_render_video_gemini_discards_response_with_extra_speech(monkeypatch, tmp_path):
    # 2026-12-18·19: 모델이 영어 연출 지시문까지 읽어 영상 맨 앞에 영어 약 40초가 붙고 자막이 밀렸다.
    from popory_content import video, gemini_tts
    _gemini_stub(monkeypatch, tmp_path, video, gemini_tts)
    calls, formats = [], []
    good = _fake_gemini([])

    def synth(text, voice, fmt=None, turn_style=None):
        calls.append(text)
        formats.append((fmt, turn_style))
        pcm, rate = good(text, voice)
        if len(calls) == 1:                         # 첫 응답만 대본 앞에 40초짜리 말이 붙었다
            return _pcm_with_pauses(parts=(40.0,)) + pcm, rate
        return pcm, rate

    monkeypatch.setattr(gemini_tts, "synthesize_scene", synth)
    stats = {}
    scenes = [{"caption": "a", "narration": "첫 문장입니다. 두 번째 문장이죠."},
              {"caption": "b", "narration": "다음 장면 첫 문장. 그리고 끝 문장."}]
    video.render_video(scenes, job_id="gemini_extra", voice="gemini-3.8-flash-tts/Iapetus", tts_stats=stats)
    assert len(calls) == 2 and stats["gemini_requests"] == 2
    assert formats == [(None, None), ("structured", "")]      # 다시 받을 땐 연출 한 줄까지 뺀 형식으로
    assert len(list((video.TMP / "video_gemini_extra").glob("gemini_req_*.wav"))) == 2    # 버린 응답도 남는다
    assert "engine_fallback" not in stats and stats["used_voice"].startswith("gemini-")
    assert stats["extra_speech"][0]["scenes"] == [0, 1] and stats["extra_speech"][0]["excess_s"] > 30
    meta = video.tts_meta("gemini-3.8-flash-tts/Iapetus", stats)
    assert meta["extra_speech"] == stats["extra_speech"]


def test_render_video_gemini_extra_speech_every_time_falls_back(monkeypatch, tmp_path):
    from popory_content import video, gemini_tts
    from popory_content.options import FALLBACK_VOICE
    _gemini_stub(monkeypatch, tmp_path, video, gemini_tts)
    calls = []
    monkeypatch.setattr(gemini_tts, "synthesize_scene",
                        lambda text, voice, **_: calls.append(text) or (_pcm_with_pauses(parts=(40.0,)), 24000))
    monkeypatch.setattr(video, "synthesize", lambda text, voice=None: b"AUDIO")
    stats = {}
    video.render_video([{"caption": "a", "narration": "하나입니다."}, {"caption": "b", "narration": "둘입니다."}],
                       job_id="gemini_extra_fail", voice="gemini-3.8-flash-tts/Iapetus", tts_stats=stats)
    assert len(calls) == gemini_tts.NOTES_READ_RETRIES + 1
    assert stats["used_voice"] == FALLBACK_VOICE and "대본에 없는 말" in stats["engine_fallback"]
