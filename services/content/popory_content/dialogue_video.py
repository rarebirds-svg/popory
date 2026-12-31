# 대화 대본 렌더 — 두 목소리를 문장별로 합성하고, 고정 책방 무대(stage) 위에 그림판·자막·말하는 인물을 얹는다.
import os
import time
import wave
from array import array
from pathlib import Path
from typing import Any

from PIL import Image

from popory_content import dialogue, stage, video
from popory_content import tts as _tts

# 화자 짝(주인, 손님). 앞의 짝으로 한 문장이라도 합성하지 못하면 영상 전체를 다음 짝으로 만든다 — 도중에 목소리가
# 바뀌지 않게. 두 짝 모두 Cloud TTS 무료 한도(계열별 월 100만 자) 안에서 쓴다. macOS say 로는 내려가지 않는다.
_DEFAULT_PAIRS = "ko-KR-Chirp3-HD-Iapetus,ko-KR-Chirp3-HD-Aoede;ko-KR-Neural2-C,ko-KR-Neural2-A"


def parse_pairs(raw: "str | None") -> "list[tuple[str, str]]":
    pairs = [tuple(v.strip() for v in p.split(",")) for p in (raw or "").split(";") if p.strip()]
    good = [p for p in pairs if len(p) == 2 and all(p)]
    return good or [tuple(p.split(",")) for p in _DEFAULT_PAIRS.split(";")]  # type: ignore[misc]


VOICE_PAIRS = parse_pairs(os.environ.get("POPORY_DIALOGUE_VOICES"))
# 대화는 낭독보다 빨리 오간다. 같은 사람이 이어 말할 때 / 사람이 바뀔 때 / 질문 뒤.
SAME_GAP, TURN_GAP, ASK_GAP = 0.45, 0.6, 0.75
SCENE_GAP = 1.0            # 장면 끝 무음 — 크로스페이드(XFADE_TD 0.4초)보다 길어야 다음 장면 첫말과 겹치지 않는다
TARGET_RMS = 3277.0        # 두 목소리의 발화 음량을 같은 크기(-20 dBFS)로 맞춘다
# Chirp3-HD 는 문장마다 앞에 길이가 제각각인 무음과 숨소리를 붙인다(2026-12-25 맥미니 실측 — 자막이 말보다 0.3~0.8초 앞섰다).
# 숨소리는 크기만으로는 여린 말소리와 구분되지 않아 '목청이 울리는가'로 말의 시작을 찾고, 그 앞의 첫 자음 몫만 남긴다.
ONSET_KEEP, END_KEEP = 0.12, 0.18   # 울림 앞(첫 자음)·뒤(끝소리)로 이어진 소리를 남기는 상한
HEAD_KEEP, TAIL_KEEP = 0.04, 0.10   # 거기에 더 두는 여유
QUIET_DB, VOICED_DB, VOICED_CORR = 42.0, 38.0, 0.5
SYNTH_ATTEMPTS, SYNTH_WAIT = 3, 3.0     # 잠깐의 연결 끊김 한 번으로 영상 전체 목소리가 바뀌지 않게 쉬었다 다시 부른다
# 2026-12-31 장면을 만들던 ffmpeg 가 세 번 멈춰 쇼츠 하나가 실패했다(600초씩 두 번). 같은 명령을 다시 돌리면 바로 끝났으므로,
# 정상 소요(맥미니 실측 최대 6초)의 15배에서 끊고 더 여러 번 해 본다.
SCENE_TIMEOUT_SECONDS, SCENE_ATTEMPTS = 90, 4


def _units(narration: str) -> "list[tuple[str, str]]":
    """장면 대사 → [(화자, 문장)]."""
    return [(who, sent) for who, text in dialogue.turns(narration) or []
            for sent in (video._split_sentences(text) or [text])]


def _gaps(units: "list[tuple[str, str]]") -> "list[float]":
    return [ASK_GAP if a[1].rstrip().rstrip('"”’').endswith("?") else TURN_GAP if a[0] != b[0] else SAME_GAP
            for a, b in zip(units, units[1:])]


def _speech_rms(pcm: bytes) -> float:
    """말하는 구간만의 RMS(조용한 20ms 칸은 뺀다)."""
    a = array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    n, total, count = 480, 0.0, 0
    for i in range(0, len(a) - n, n):
        e = sum(v * v for v in a[i:i + n])
        if e / n > 90000:      # -41 dBFS
            total, count = total + e, count + n
    return (total / count) ** 0.5 if count else 0.0


def _voiced(a: "array[int]", at: int, rate: int) -> bool:
    """at 에서 시작하는 40ms 가 목청이 울리는 소리(80~400Hz 로 되풀이되는 파형)인가. 숨·마찰음은 되풀이가 없다."""
    step = rate // 8000
    x = [sum(a[i:i + step]) / step for i in range(at, min(len(a), at + rate // 25) - step + 1, step)]
    mean = sum(x) / len(x) if x else 0.0
    x = [v - mean for v in x]
    for lag in range(20, 101):
        head, tail = x[:-lag], x[lag:]
        if len(head) < 160:
            break
        power = (sum(v * v for v in head) * sum(v * v for v in tail)) ** 0.5
        if power and sum(p * q for p, q in zip(head, tail)) / power > VOICED_CORR:
            return True
    return False


def _trim(pcm: bytes, rate: int = video.AUDIO_RATE) -> bytes:
    """앞뒤의 무음과 숨소리를 잘라 말만 남긴다. 울리는 소리를 못 찾으면 그대로 돌려준다."""
    a = array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    n = rate // 100
    levels = [(sum(v * v for v in a[i:i + n]) / n) ** 0.5 for i in range(0, len(a) - n + 1, n)]
    if not levels or max(levels) < 100:
        return pcm
    loud = sorted(levels)[int(len(levels) * 0.95)]
    quiet, floor = loud * 10 ** (-QUIET_DB / 20), loud * 10 ** (-VOICED_DB / 20)

    def speaking(i: int) -> bool:      # 30ms 이어서 울려야 말이다('틱' 하나를 말로 보지 않는다)
        return all(k < len(levels) and levels[k] > floor and _voiced(a, k * n, rate) for k in (i, i + 1, i + 2))
    first = next((i for i in range(len(levels)) if speaking(i)), None)
    if first is None:
        return pcm
    last = next(i for i in range(len(levels) - 1, -1, -1) if speaking(i)) + 6      # 판정 창(30ms+40ms)의 끝
    start, end = first, min(last, len(levels))
    while start > 0 and first - start < ONSET_KEEP * 100 and levels[start - 1] > quiet:
        start -= 1
    while end < len(levels) and end - last < END_KEEP * 100 and levels[end] > quiet:
        end += 1
    return a[max(0, start * n - round(HEAD_KEEP * rate)):end * n + round(TAIL_KEEP * rate)].tobytes()


def _synth_all(scene_units: "list[list[tuple[str, str]]]", pair: "tuple[str, str]", work: Path) -> "list[list[Path]] | None":
    """모든 문장을 한 짝의 목소리로 합성해 WAV 로 둔다. 한 문장이라도 안 되면 None."""
    voice = dict(zip(dialogue.SPEAKERS, pair))
    out: list[list[Path]] = []
    levels: dict[str, list[float]] = {who: [] for who in dialogue.SPEAKERS}
    for i, units in enumerate(scene_units):
        row = []
        for j, (who, sent) in enumerate(units):
            data = None
            for attempt in range(SYNTH_ATTEMPTS):
                if attempt:
                    time.sleep(SYNTH_WAIT * attempt)
                data = video.synthesize(sent, voice=voice[who], speaking_rate=_tts.fallback_rate(voice[who]))
                if data:
                    break
            if not data:
                return None
            seg = work / f"d{i}_{j}.mp3"
            seg.write_bytes(data)
            wav = video._to_wav(seg)
            pcm = _trim(video._decode_pcm(wav) or b"")
            if pcm:
                with wave.open(str(wav), "wb") as f:
                    f.setparams((1, 2, video.AUDIO_RATE, 0, "NONE", ""))
                    f.writeframes(pcm)
            if len(levels[who]) < 12:      # 화자 음량은 앞쪽 몇 문장이면 충분히 잡힌다
                rms = _speech_rms(pcm)
                if rms:
                    levels[who].append(rms)
            row.append(wav)
        out.append(row)
    gain = {who: min(3.0, max(0.33, TARGET_RMS / (sum(v) / len(v)))) if v else 1.0 for who, v in levels.items()}
    for i, units in enumerate(scene_units):
        for j, (who, _) in enumerate(units):
            if abs(gain[who] - 1) < 0.06:
                continue
            leveled = work / f"d{i}_{j}_lv.wav"
            video._run([video.FFMPEG_BIN, "-y", "-i", str(out[i][j]), "-af",
                        f"volume={gain[who]:.3f},alimiter=limit=0.95:level=disabled", str(leveled)])
            out[i][j] = leveled
    return out


def _segments(units: "list[tuple[str, str]]", wavs: "list[Path]", spans: "list[tuple[float, float]]", durs: "list[float]",
              portrait: bool, total_steps: int, dur: float) -> "list[tuple[float, float, str, str, int]]":
    """화면이 바뀌는 자리마다 (시작, 끝, 화자, 자막 한 줄, 그림판 단계). 빈틈없이 dur 까지 이어진다."""
    wrap = video.SUB_WRAP_PORTRAIT if portrait else video.SUB_WRAP_LANDSCAPE
    segs: list[tuple[float, float, str, str, int]] = []
    for k, (who, sent) in enumerate(units):
        st, _ = spans[k]
        en = spans[k + 1][0] if k + 1 < len(spans) else dur
        chunks = video._wrap_chunks(sent, wrap)
        cuts = video._snap_chunk_cuts(wavs[k], chunks, durs[k]) if len(chunks) > 1 else None
        step = stage.reveal_step(k, len(units), total_steps)
        for chunk, (a, b) in zip(chunks, video._chunk_spans(chunks, st, durs[k], en, cuts)):
            segs.append((a, b, who, chunk, step))
    return segs


def _scene_clip(i: int, scene: "dict[str, Any]", units: "list[tuple[str, str]]", wavs: "list[Path]", last: bool,
                picture: "bytes | None", portrait: bool, work: Path) -> "tuple[Path, list[tuple[float, float, str]]]":
    gaps = _gaps(units)
    durs = [video._duration(w) for w in wavs]
    audio = work / f"{i}.wav"
    video._concat_audio_with_gaps(wavs, gaps, audio)
    if not last:
        padded = work / f"{i}_tail.wav"
        video._append_silence(audio, SCENE_GAP, padded)
        audio = padded
    dur = video._frame_align(video._duration(audio))
    spans = video._spans_from_durations(durs, gaps)
    board = stage.normalize_board(scene.get("board"))
    segs = _segments(units, wavs, spans, durs, portrait, stage.steps(board), dur)

    head_png = work / f"head_{i}.png"
    caption = str(scene.get("caption") or "").strip()
    video._render_headline_png(caption, head_png, portrait=portrait)
    head = Image.open(head_png).convert("RGBA")
    stages: dict[tuple[str, int], Image.Image] = {}
    listing, frames_done, total = [], 0, round(dur * video.FPS)
    for n, (_, end, who, chunk, step) in enumerate(segs):
        key = (who, step)
        if key not in stages:
            img = stage.base_frame(board, step, portrait, picture, caption)
            stage.draw_people(img, portrait, who)
            img.paste(head, (0, 0), head)
            stages[key] = img
        upto = total if n == len(segs) - 1 else min(total, round(end * video.FPS))
        if upto <= frames_done:
            continue
        sub_png = work / f"sub_{i}_{n}.png"
        video._render_subtitle_png(chunk, sub_png, portrait=portrait)
        sub = Image.open(sub_png)
        frame = stages[key].copy()
        frame.paste(sub, (0, 0), sub)
        path = work / f"stage_{i}_{n}.png"
        frame.save(path, compress_level=1)
        sub_png.unlink(missing_ok=True)
        # 다음 화면까지의 길이를 프레임 수로 못 박는다 — 초로 적으면 반올림이 쌓여 자막이 밀린다.
        listing += [f"file '{path.name}'", f"duration {(upto - frames_done) / video.FPS:.6f}"]
        frames_done = upto
    listing.append(listing[-2])      # concat 은 마지막 항목의 duration 을 무시하므로 한 번 더 적는다
    txt = work / f"stage_{i}.txt"
    txt.write_text("\n".join(listing) + "\n", encoding="utf-8")

    lay = stage.layout(portrait)
    inputs = ["-f", "concat", "-safe", "0", "-i", str(txt), "-i", str(audio)]
    graph, prev = f"[0:v]fps={video.FPS}:start_time=0,format=yuv420p[b0]", "b0"
    # 말하는 동안 입 벌린 그림을 짧게 켰다 끈다(0.26초 주기). 두 사람의 켜지는 구간만 다르다.
    for n, who in enumerate(dialogue.SPEAKERS):
        talk = "+".join(f"between(t,{st:.3f},{st + durs[k]:.3f})" for k, (st, _) in enumerate(spans) if units[k][0] == who)
        if not talk:
            continue
        open_png = work / f"mouth_{'p' if portrait else 'l'}_{n}.png"
        if not open_png.exists():
            stage.character(who, True, lay["char"]).save(open_png)
        idx = inputs.count("-i")
        inputs += ["-loop", "1", "-i", str(open_png)]
        x, y = lay[stage.NAMES[who][0]]
        graph += f";[{prev}][{idx}:v]overlay={x}:{y}:enable='({talk})*lt(mod(t,0.26),0.14)'[b{n + 1}]"
        prev = f"b{n + 1}"
    graph += ";" + video._clip_audio_chain("[1:a]", dur) + "[aout]"
    clip = work / f"scene_{i}.mkv"
    video._run([video.FFMPEG_BIN, "-y", *inputs, "-filter_complex", graph, "-map", f"[{prev}]", "-map", "[aout]",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", str(video.FPS), *video._x264_q(portrait),
                "-t", f"{dur:.6f}", "-frames:v", str(total), "-c:a", "pcm_s16le", str(clip)],
               timeout=SCENE_TIMEOUT_SECONDS, attempts=SCENE_ATTEMPTS)
    for p in work.glob(f"stage_{i}_*.png"):
        p.unlink(missing_ok=True)
    return clip, [(a, b, sent) for (a, b), (_, sent) in zip(spans, units)]


def render(scenes: "list[dict[str, Any]]", *, job_id: str, image_fetcher: Any, portrait: bool,
           tts_stats: "dict[str, Any]") -> "tuple[Path, int, int, list[Any]]":
    """render_video 와 같은 모양(영상, 빠진 그림 수, 전체 그림 수, 자막 cue)을 돌려준다."""
    work = video.TMP / f"video_{job_id}"
    work.mkdir(parents=True, exist_ok=True)
    scene_units = [_units(s["narration"]) for s in scenes]
    wavs = None
    for n, pair in enumerate(VOICE_PAIRS):
        wavs = _synth_all(scene_units, pair, work)
        if wavs is not None:
            tts_stats["used_voice"] = pair[0]
            tts_stats["voices"] = dict(zip(dialogue.SPEAKERS, pair))
            if n:
                tts_stats["engine_fallback"] = f"대화 음성 합성 실패 — {', '.join(VOICE_PAIRS[0])}"
            break
    if wavs is None:
        raise video.VideoError("두 사람 목소리를 합성하지 못했습니다(모든 화자 짝 실패)")
    tts_stats["sentences"] = sum(len(u) for u in scene_units)
    clips, cues, missing, wanted = [], [], 0, 0
    for i, scene in enumerate(scenes):
        picture, prompt = None, scene.get("image_prompt")
        if prompt and not stage.normalize_board(scene.get("board")):
            wanted += 1
            try:
                picture = image_fetcher(prompt) if image_fetcher else None
                if picture:
                    Image.open(stage.BytesIO(picture)).verify()
            except Exception:  # noqa: BLE001 — 그림이 없거나 깨지면 그림판에 장면 제목을 크게 적는다
                picture = None
            missing += picture is None
            if picture:
                (work / f"picture_{i}.png").write_bytes(picture)
        clip, local = _scene_clip(i, scene, scene_units[i], wavs[i], i == len(scenes) - 1, picture, portrait, work)
        clips.append(clip)
        cues.append(local)
    out, all_cues = video._assemble(clips, cues, list(range(len(clips))), job_id, work, portrait, tts_stats)
    return out, missing, wanted, all_cues
