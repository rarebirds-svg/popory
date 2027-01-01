# Gemini 3.8 Flash TTS(Gemini API generateContent)로 장면 내레이션을 한 번에 합성한다.
#
# Cloud TTS(text:synthesize)는 3.8 TTS 를 받지 않는다(2026-10-04 맥미니 실측: "model is not supported").
# 하루 요청 수 상한이 낮아(유료도 ~100/일 보고) 문장별(하루 ~110회)이 아니라 장면 단위(하루 ~25회)로 부르고,
# 문장 경계는 장면 오디오의 무음 구간에서 되찾는다(split_sentences) — 자막을 문장별로 실측해 맞추기 위함.
#
# 무료 버킷이 없어 과금된다(AI Pro 월 $10 Cloud 크레딧으로 충당). 월 비용·일 요청 상한을 넘을 것 같으면
# 합성하지 않고 None 을 돌려 호출측(video.py)이 영상 전체를 무료 Cloud TTS 음성으로 만들게 한다.
import base64
import bisect
import datetime
import json
import math
import os
import re
import time
import wave
from array import array
from pathlib import Path

import requests

API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
VOICE_PREFIX = "gemini-"

# 낭독 연출 지시 — 화자 비교(scripts/compare_voices.py)에서 고른 결과와 같은 지시를 쓴다.
STYLE = os.environ.get("POPORY_GEMINI_TTS_STYLE") or (
    "Narrate this Korean script for a YouTube book-review channel as a calm, warm Korean man "
    "in his forties reading to one listener. Natural conversational pace, not an announcer. "
    "Let the intonation of each sentence ending vary with its meaning: statements settle softly, "
    "rhetorical questions rise gently, and leave a short natural breath between sentences. "
    "Keep exactly the same voice, pitch, pace and energy from the first line to the last. "
    "Pause a little longer at each blank line between paragraphs. "
    "Do not add any sounds, words or breaths that are not in the transcript."
)

# 요청 형식(2026-11).
#   notes      — 현행. 연출 지시문과 대본을 한 텍스트에 담는다(Gemini 3.1 TTS 시절 방식).
#   structured — Gemini 3.8 TTS 권장 형식. 대본은 글자 그대로 장면마다 part 하나로 보내고, 연출은
#                speech_metadata.style 에 짧게만 둔다.
# 공식 문서(ai.google.dev speech-generation "Consistency across generations", 2026-11-29 확인)는 **긴 Director's Notes
# 와 "목소리를 유지하라"는 문구를 목소리 흔들림(voice drift)의 가장 흔한 원인**으로 꼽는다 — 위 STYLE 이 바로 그 형식이다
# ("Keep exactly the same voice …"). 3.8 은 음성 기준(화자 ID)에 먼저 닻을 내리도록 학습돼 지시문이 길수록 흔들린다.
# 기본값은 귀로 확인하기 전까지 notes 그대로 둔다(scripts/compare_voices.py 가 두 형식을 나란히 들려준다).
REQUEST_FORMAT = (os.environ.get("POPORY_GEMINI_TTS_FORMAT") or "notes").strip().lower()
# structured 형식의 연출 한 줄. 짧게 — 나이·성별·억양 같은 화자 속성은 여기 넣지 않는다(문서: 화자를 고르거나
# 설계 음성을 만들 것). 빈 문자열이면 speech_metadata 를 아예 붙이지 않는다(설계 음성일 때 권장).
_turn_style = os.environ.get("POPORY_GEMINI_TTS_TURN_STYLE")
TURN_STYLE = ("warm, calm storytelling at an unhurried pace" if _turn_style is None else _turn_style).strip()
# 설계 음성(Voice design)·복제 음성 ID 접두사 — prebuiltVoiceConfig 가 아니라 voiceConfig.voice 로 보낸다.
CUSTOM_VOICE_PREFIXES = ("voice_", "voicekey_")
VOICES_URL = "https://generativelanguage.googleapis.com/v1beta/voices"

# 비용 상한. 출력(오디오) 단가 $/1M 토큰은 2026-10-04 cloud.google.com/text-to-speech/pricing 직접 확인 —
# 3.8 Flash TTS 는 2026-12-31 까지 9, 2027-01-01 부터 18. 오디오는 초당 25토큰. 입력 텍스트는 출력의 1/20
# 수준이라 여유분(INPUT_OVERHEAD)으로만 잡는다. 월 상한 기본 $9 는 AI Pro 크레딧 $10 안쪽.
MONTHLY_USD_CAP = float(os.environ.get("POPORY_GEMINI_TTS_MONTHLY_USD", "9"))
DAILY_REQUEST_CAP = int(os.environ.get("POPORY_GEMINI_TTS_DAILY_REQUESTS", "90"))
TOKENS_PER_SEC = 25
INPUT_OVERHEAD = 1.06
PRICE_CHANGE_DATE = datetime.date(2027, 1, 1)
# 예산 추정용 한국어 낭독 속도(자/초). 실제 비용은 합성 뒤 실측 길이로 기록한다. 공백·부호까지 센 글자 수에 쓰므로
# 실제(원본 응답 기준 약 8.5자/초)보다 1.4~1.8배 길게 잡힌다 — 예산은 보수적인 편이 낫지만 묶음 계획엔 쓰지 않는다.
CHARS_PER_SEC = 5.3
# 묶음 계획용 낭독 속도 — spoken_text 글자 수(공백·부호 포함)를 원본 응답 1초당으로 잰 값. 2026-10-26 롱폼 실측
# 6.4~9.5자/초(채널 내레이션 7.6~9.4)에서 조금 보수적으로. 예전엔 예산용 5.3 을 그대로 써 9분 영상이 3요청이 됐다.
PLAN_CHARS_PER_SEC = float(os.environ.get("POPORY_GEMINI_TTS_PLAN_CPS", "8.0"))
LEDGER = Path(os.environ.get("POPORY_GEMINI_TTS_LEDGER",
                             str(Path(__file__).resolve().parent.parent / "logs" / "gemini_tts_usage.json")))
# 6분 묶음 합성은 응답까지 수 분 걸릴 수 있다 — 180초에선 긴 묶음이 시간 초과로 영상 전체 폴백이 됐을 수 있다.
TIMEOUT_SECONDS = int(os.environ.get("POPORY_GEMINI_TTS_TIMEOUT", "300"))
# 일시적 실패(시간 초과·연결 끊김·5xx·분당 한도 429·오디오 없는 응답)는 간격을 늘려 다시 보낸다. 한 번 실패로
# 영상 전체가 무료 음성으로 내려가는 건 손해가 크다. 하루 한도(PerDay) 429·권한·모델명 오류는 다시 보내도 같다.
ATTEMPTS = 3
RETRY_WAITS = (15, 45)
# 여러 장면을 한 요청에 묶는 길이 상한(plan_seconds 로 어림한 낭독 초). 요청마다 목소리 톤이 미세하게 달라지므로
# 묶을수록 일관되지만, 출력 상한(16,384 오디오 토큰 ≈ 655초)과 실패 시 재시도 비용을 생각해 6분으로 둔다.
# 롱폼(~10분)은 2요청(각 약 5분 — 상한의 절반), 쇼츠는 1요청이 된다.
CHUNK_SECONDS = float(os.environ.get("POPORY_GEMINI_TTS_CHUNK_SECONDS", "360"))


def is_gemini_voice(voice: str) -> bool:
    return voice.startswith(VOICE_PREFIX) and "/" in voice


def parse_voice(voice: str) -> tuple[str, str]:
    """"gemini-3.8-flash-tts/Iapetus" → (모델, 화자)."""
    model, _, speaker = voice.partition("/")
    return model, speaker


def price_per_m(today: "datetime.date | None" = None) -> float:
    env = os.environ.get("POPORY_GEMINI_TTS_PRICE")
    if env:
        return float(env)
    today = today or datetime.date.today()
    return 18.0 if today >= PRICE_CHANGE_DATE else 9.0


def cost_usd(seconds: float, today: "datetime.date | None" = None) -> float:
    return seconds * TOKENS_PER_SEC * price_per_m(today) / 1_000_000 * INPUT_OVERHEAD


def estimate_seconds(texts: list[str]) -> float:
    """예산 추정용(보수적) 낭독 초."""
    return sum(len(t) for t in texts) / CHARS_PER_SEC


def plan_seconds(texts: list[str]) -> float:
    """묶음 계획용 낭독 초 — 실제 응답 길이에 가깝게."""
    return sum(len(t) for t in texts) / PLAN_CHARS_PER_SEC


def _load_ledger() -> dict:
    try:
        return json.loads(LEDGER.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def usage(today: "datetime.date | None" = None) -> dict:
    """이번 달 사용액·오늘 요청 수. 달·날이 바뀌면 0 부터 센다."""
    today = today or datetime.date.today()
    led = _load_ledger()
    month = today.strftime("%Y-%m")
    day = today.isoformat()
    return {
        "month": month,
        "month_usd": float(led.get("month_usd", 0.0)) if led.get("month") == month else 0.0,
        "month_seconds": float(led.get("month_seconds", 0.0)) if led.get("month") == month else 0.0,
        "day": day,
        "day_requests": int(led.get("day_requests", 0)) if led.get("day") == day else 0,
        "monthly_cap_usd": MONTHLY_USD_CAP,
        "daily_request_cap": DAILY_REQUEST_CAP,
        # 마지막 합성 실패(성공하면 지운다) — 어드민 TTS 화면이 "지금 Gemini 가 막혀 있다" 를 보여 주는 근거.
        "last_error": led.get("last_error"),
    }


def budget_block_reason(texts: list[str], today: "datetime.date | None" = None) -> "str | None":
    """이 원고들을 Gemini 로 합성하면 상한을 넘는지. 넘으면 이유(화면·기록용), 아니면 None."""
    u = usage(today)
    need_usd = cost_usd(estimate_seconds(texts), today)
    if u["month_usd"] + need_usd > MONTHLY_USD_CAP:
        return (f"월 상한 초과 예상(이번 달 ${u['month_usd']:.2f} + 이번 영상 약 ${need_usd:.2f} "
                f"> ${MONTHLY_USD_CAP:.2f})")
    if u["day_requests"] + len(texts) > DAILY_REQUEST_CAP:
        return f"일 요청 상한 초과 예상(오늘 {u['day_requests']}회 + {len(texts)}회 > {DAILY_REQUEST_CAP}회)"
    return None


def record(seconds: float, requests_made: int, today: "datetime.date | None" = None,
           error: "str | None" = None) -> None:
    """실제 합성 길이·요청 수를 장부에 더한다. 실패한 요청도 요청 수에는 넣는다(쿼터는 소모된다).
    error 를 주면 마지막 실패로 남기고, 성공(seconds > 0)하면 지운다."""
    u = usage(today)
    led = {
        "month": u["month"],
        "month_usd": round(u["month_usd"] + cost_usd(seconds, today), 6),
        "month_seconds": round(u["month_seconds"] + seconds, 3),
        "day": u["day"],
        "day_requests": u["day_requests"] + requests_made,
    }
    if error:
        led["last_error"] = {"at": datetime.datetime.now().isoformat(timespec="seconds"), "message": error[:300]}
    elif seconds <= 0 and u.get("last_error"):
        led["last_error"] = u["last_error"]
    try:
        LEDGER.parent.mkdir(parents=True, exist_ok=True)
        tmp = LEDGER.with_suffix(".tmp")
        tmp.write_text(json.dumps(led, ensure_ascii=False), encoding="utf-8")
        tmp.replace(LEDGER)
    except OSError:
        pass  # 장부 기록 실패가 영상 생성을 막으면 안 된다 — 상한 판정만 느슨해진다


def _voice_config(speaker: str, structured: bool) -> dict:
    if structured or speaker.startswith(CUSTOM_VOICE_PREFIXES):
        return {"voice": speaker}
    return {"prebuiltVoiceConfig": {"voiceName": speaker}}


def payload(text: str, speaker: str, style: str = STYLE, fmt: "str | None" = None,
            turn_style: "str | None" = None) -> dict:
    """합성 요청 본문. fmt 가 None 이면 REQUEST_FORMAT.

    notes: 연출 지시와 대본을 머리표로 나눠 한 텍스트에 담는다 — 지시문을 소리 내 읽지 않게.
    structured: 빈 줄로 나뉜 문단(장면)마다 part 하나. 대본은 글자 그대로, 연출은 speech_metadata.style 에만."""
    fmt = REQUEST_FORMAT if fmt is None else fmt
    if fmt == "structured":
        ts = (TURN_STYLE if turn_style is None else turn_style).strip()
        parts = []
        for para in [p.strip() for p in text.split("\n\n") if p.strip()] or [text]:
            part: dict = {"text": para}
            if ts:
                part["speech_metadata"] = {"style": ts}
            parts.append(part)
        return {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": _voice_config(speaker, True)},
            },
        }
    return {
        "contents": [{"parts": [{"text": f"### DIRECTOR'S NOTES\n{style}\n\n#### TRANSCRIPT\n{text}"}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": _voice_config(speaker, False)},
        },
    }


def dialogue_payload(turns: "list[tuple[str, str]]", voices: "dict[str, str]",
                     styles: "dict[str, str] | None" = None) -> dict:
    """두 사람 대화 합성 요청. turns 는 [(화자 이름, 대사)], voices 는 화자 이름 → 음성(최대 두 명).
    Gemini 3.8 형식 — 차례마다 part 하나, 화자는 speech_metadata.speaker 로."""
    styles = styles or {}
    parts = []
    for speaker, line in turns:
        meta = {"speaker": speaker}
        if styles.get(speaker):
            meta["style"] = styles[speaker]
        parts.append({"text": line, "speech_metadata": meta})
    return {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"multiSpeakerVoiceConfig": {"speakerVoiceConfigs": [
                {"speaker": name, "voiceConfig": _voice_config(voice, False)} for name, voice in voices.items()
            ]}},
        },
    }


def _riff_pcm(data: bytes) -> "tuple[bytes, int] | None":
    """RIFF/WAVE 바이트에서 (PCM, 샘플레이트). 16비트 모노가 아니면 None. 머리의 길이 필드가 틀려도(스트리밍으로
    만든 WAV 는 0 이나 0xFFFFFFFF 를 적는다) data 청크 뒤를 끝까지 읽는다."""
    rate, ok = 24000, False
    pos = 12
    while pos + 8 <= len(data):
        cid = data[pos:pos + 4]
        size = int.from_bytes(data[pos + 4:pos + 8], "little")
        body = pos + 8
        if cid == b"fmt " and body + 16 <= len(data):
            channels = int.from_bytes(data[body + 2:body + 4], "little")
            rate = int.from_bytes(data[body + 4:body + 8], "little") or 24000
            bits = int.from_bytes(data[body + 14:body + 16], "little")
            ok = channels == 1 and bits == 16
        elif cid == b"data":
            if not ok:
                return None
            end = body + size if 0 < size <= len(data) - body else len(data)
            return data[body:end], rate
        pos = body + size + (size & 1)
    return None


def decode_audio(parts: list) -> tuple[bytes, int]:
    """응답 parts 의 오디오를 (16비트 모노 PCM, 샘플레이트)로. 오디오가 없거나 읽을 수 없으면 ValueError.

    Gemini 3.8 TTS 는 단건 요청에 RIFF 머리가 붙은 WAV 를 기본으로 돌려준다(3.1 은 머리 없는 PCM —
    공식 이전 안내 5항). 머리를 소리로 읽지 않게 벗긴다. 오디오 part 가 여럿이면 순서대로 잇는다."""
    out, rate = b"", 0
    for part in parts or []:
        inline = part.get("inlineData") if isinstance(part, dict) else None
        if not isinstance(inline, dict) or not inline.get("data"):
            continue
        data = base64.b64decode(inline["data"])
        if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
            got = _riff_pcm(data)
            if got is None:
                raise ValueError("WAV 를 읽지 못함(16비트 모노가 아님)")
            pcm, r = got
        else:
            pcm, r = data, _pcm_rate(inline.get("mimeType", ""))
        if rate and r != rate:
            raise ValueError("오디오 조각의 샘플레이트가 서로 다름")
        out, rate = out + pcm, r
    if not out:
        raise ValueError("오디오 없음")
    return out[: len(out) // 2 * 2], rate


def _pcm_rate(mime: str) -> int:
    m = re.search(r"rate=(\d+)", mime or "")
    return int(m.group(1)) if m else 24000


class GeminiTTSError(Exception):
    pass


def _post_audio(model: str, body: dict) -> tuple[bytes, int]:
    """합성 요청을 보내 (16비트 모노 PCM, 샘플레이트)를 받는다. 일시적 실패는 간격을 두고 다시 보내고,
    쓴 요청 수·오디오 길이를 장부에 적는다. 실패하면 GeminiTTSError(이유)."""
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise GeminiTTSError("GEMINI_API_KEY 미설정")
    last = ""
    made = 0
    for attempt in range(ATTEMPTS):
        if attempt:
            time.sleep(RETRY_WAITS[min(attempt, len(RETRY_WAITS)) - 1])
        made += 1
        try:
            resp = requests.post(API_URL.format(model=model), params={"key": key},
                                 json=body, timeout=TIMEOUT_SECONDS)
        except requests.RequestException as e:
            last = f"요청 실패 — {e}"
            continue
        if resp.status_code == 200:
            try:
                pcm, rate = decode_audio(resp.json()["candidates"][0]["content"]["parts"])
            except (KeyError, IndexError, TypeError, ValueError):
                last = "응답에 오디오 없음"
                continue
            record(len(pcm) / 2 / rate, made)
            return pcm, rate
        last = _explain(resp.status_code, resp.text)
        if not _retryable(resp.status_code, resp.text):
            break
    record(0.0, made, error=last)
    raise GeminiTTSError(last)


def synthesize_scene(text: str, voice: str, *, fmt: "str | None" = None, style: "str | None" = None,
                     turn_style: "str | None" = None) -> tuple[bytes, int]:
    """정규화된 장면 원고 → (16비트 모노 PCM, 샘플레이트). 실패하면 GeminiTTSError(이유).
    fmt·style·turn_style 은 비교 도구가 요청 형식을 바꿔 들어 볼 때만 준다(None 이면 모듈 설정)."""
    model, speaker = parse_voice(voice)
    return _post_audio(model, payload(text, speaker, STYLE if style is None else style, fmt, turn_style))


def synthesize_dialogue(turns: "list[tuple[str, str]]", voices: "dict[str, str]", model: str,
                        styles: "dict[str, str] | None" = None) -> tuple[bytes, int]:
    """두 사람 대화 → (PCM, 샘플레이트). turns 의 대사는 정규화된 원고, voices 는 화자 이름 → 음성(두 명까지)."""
    return _post_audio(model, dialogue_payload(turns, voices, styles))


def design_voice(description: str, display_name: str, *, model: str = "gemini-3.8-flash-tts",
                 gender: str = "male", language_code: str = "ko-KR") -> tuple[str, "tuple[bytes, int] | None"]:
    """말로 묘사한 화자를 프로젝트에 저장하고 (voice_… ID, 미리듣기 (PCM, 샘플레이트) 또는 None)를 돌려준다.

    설계 음성은 매 요청이 같은 음성 기준에 닻을 내리므로 장면·요청이 바뀌어도 목소리가 덜 흔들린다(공식 문서의
    권장 방식). ID 는 한 번 만들어 POPORY_TTS_MALE_VOICE 에 "모델/voice_…" 로 넣어 계속 쓴다."""
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise GeminiTTSError("GEMINI_API_KEY 미설정")
    body = {"store": True, "voice": {"model": model, "type": "prompted", "display_name": display_name,
                                     "gender": gender, "language_code": language_code,
                                     "prompted": {"input": description}}}
    try:
        resp = requests.post(VOICES_URL, headers={"x-goog-api-key": key}, json=body, timeout=TIMEOUT_SECONDS)
    except requests.RequestException as e:
        raise GeminiTTSError(f"요청 실패 — {e}") from e
    if resp.status_code != 200:
        raise GeminiTTSError(_explain(resp.status_code, resp.text))
    try:
        data = resp.json()
        voice_id = str(data.get("id") or data.get("voice", {}).get("id") or "")
    except (ValueError, AttributeError) as e:
        raise GeminiTTSError("응답을 읽지 못함") from e
    if not voice_id:
        raise GeminiTTSError(f"응답에 voice ID 없음 — {resp.text[:200]}")
    sample = None
    audio = data.get("sample_audio") or data.get("sampleAudio") or {}
    if isinstance(audio, dict) and audio.get("data"):
        try:
            sample = decode_audio([{"inlineData": {"data": audio["data"],
                                                   "mimeType": audio.get("mime_type") or audio.get("mimeType") or ""}}])
        except ValueError:
            sample = None
    return voice_id, sample


def _explain(status: int, body: str) -> str:
    """API 오류를 사람이 바로 조치할 수 있는 말로. 원문은 뒤에 붙여 둔다."""
    hint = {
        402: "선불 크레딧 소진 — AI Studio(https://ai.studio/projects)에서 결제·충전 필요",
        403: "권한 없음 — GEMINI_API_KEY·프로젝트 결제 설정 확인",
        404: "모델 이름을 찾을 수 없음 — 모델 ID 변경 여부 확인",
    }.get(status)
    if status == 429 and re.search(r"per ?day", body or "", re.IGNORECASE):
        hint = "하루 요청 한도 초과 — 내일 다시 시도"
    raw = re.sub(r"\s+", " ", body or "")[:200]
    return f"{status} {hint} · {raw}" if hint else f"{status} {raw}"


def _retryable(status: int, body: str) -> bool:
    """다시 보내면 나아질 수 있는 실패인가 — 5xx, 그리고 하루 한도가 아닌 429(분당 한도)."""
    if status >= 500:
        return True
    if status == 429:
        return not re.search(r"per ?day", body or "", re.IGNORECASE)
    return False


def write_wav(pcm: bytes, rate: int, path: Path) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)


def plan_chunks(est_seconds: list[float], limit: float = CHUNK_SECONDS) -> list[list[int]]:
    """연속한 장면 인덱스를 묶음으로 나눈다. 묶음 수는 최소로, 길이는 고르게(경계는 장면 사이에서만)."""
    n = len(est_seconds)
    if n == 0:
        return []
    total = sum(est_seconds)
    k = max(1, min(n, math.ceil(total / max(1.0, limit))))
    cum = [0.0]
    for sec in est_seconds:
        cum.append(cum[-1] + sec)
    cuts = [0]
    for j in range(1, k):
        target = total * j / k
        lo, hi = cuts[-1] + 1, n - (k - j)
        cuts.append(min(range(lo, hi + 1), key=lambda c: abs(cum[c] - target)))
    cuts.append(n)
    return [list(range(a, b)) for a, b in zip(cuts, cuts[1:])]


# --- 합성 오디오를 문장으로 다시 나누기 ---
# 모델은 문장 사이에 숨(무음)을 둔다. 문장 수-1 개의 경계를 숨 후보에서 고르는 최적화(DP)다.
# 비용 = 문장 조각의 말빠르기가 **주변 문장들의 말빠르기**와 얼마나 다른지(log 비의 제곱) − 숨 길이 보상
#        + 조각 끝이 '긴 숨 + 짧은 말 한 덩어리'면 벌점(다음 문장 첫 단어를 끌어온 신호).
# 예전엔 "말빠르기가 일정하다" 고 보고 묶음 전체를 글자 수 비율로 나눈 예상 위치에 가까운 숨을 골랐다. 도입부만
# 천천히 읽어도 예상 위치가 실제보다 앞서 문장 중간 숨을 문장 끝으로 잡았고, 그 어긋남이 뒤로 이어졌다
# (2026-10-09 『칼의 노래』 영상: 두 번째 문장부터 자막이 말보다 앞섬. 시뮬레이션에서 도입 장면만 22% 느려도
# 조각의 41% 가 틀렸다). 조각마다 자기 길이만 보므로 오차가 쌓이지 않고, 기준 말빠르기는 고른 결과로 다시 잡는다.
FRAME_MS = 10
SILENCE_DBFS = -38.0
MIN_SILENCE_MS = 140
ARTIFACT_MAX_MS = 300   # 앞뒤 끝의 이보다 짧은 소리 덩어리는 잡음(숨·클릭·생성 잔여물)으로 본다
ARTIFACT_GAP_MS = 200   # 본 발화와 이만큼 떨어져 있을 때만 잡음으로 본다
EDGE_PAD_MS = 40        # 발화 앞뒤로 남기는 여유 — 끝소리가 잘려 '툭' 하지 않게
FADE_IN_MS, FADE_OUT_MS = 10, 30
TARGET_RMS_DBFS = -20.0  # 묶음마다 발화 음량을 이 값에 맞춰 묶음 사이 음량 차이를 없앤다
RATE_COST = 12.0        # 말빠르기 어긋남 비용 계수(시뮬레이션에서 고른 값 — 4·8·16·24 보다 고르게 정확했다)
SENTENCE_PAUSE_BONUS = 1.0
PARAGRAPH_PAUSE_BONUS = 1.5
TAIL_ISLAND_CHARS = 6   # 조각 끝의 말 덩어리가 이 글자 수만큼의 발화보다 짧고(최대 1.3초)
TAIL_ISLAND_MAX_S = 1.3
TAIL_PAUSE_S = 0.3      # 그 앞 숨이 이보다 길면 벌점 — 문장 끝 짧은 한 단어가 긴 숨 뒤에 따로 떨어지는 일은 드물다
TAIL_PENALTY = 1.5
LOCAL_WINDOW = 3        # 기준 말빠르기를 잴 때 앞뒤로 보는 문장 수
ALIGN_ITERS = 3
# 받아들이는 말빠르기 비(조각 길이 / 주변 기준). 여러 장면을 한꺼번에 정렬했을 때는 좁게 봐서 벗어난 장면을
# 다시 합성하고(모델이 문장을 건너뛰었을 수 있다), 장면 하나를 다시 합성한 뒤에는 넓게 봐서 받아들인다.
ACCEPT_RATIO = (0.45, 2.2)
SUSPECT_RATIO = (0.65, 1.5)
MIN_CHECK_CHARS = 10    # 이보다 짧은 문장은 원래 말빠르기가 들쭉날쭉해 판정에서 뺀다
MIN_SENTENCE_S = 0.5    # 아무리 짧은 문장("네.")도 이만큼은 걸린다 — 글자 수 비례 예상의 바닥

# 지시문 낭독 감지. notes 형식은 영어 연출 지시문(STYLE, 약 94단어)을 대본과 한 텍스트로 보내는데, 모델이 가끔 그
# 지시문까지 소리 내 읽는다(2026-12-18·19 롱폼·쇼츠 4편, 영상 맨 앞에 영어 약 35~45초). 문장 정렬·말빠르기 검사는
# 주변 문장과 비교하므로, 덧붙은 소리가 여러 장면에 퍼지면 못 잡는다. 그래서 요청 하나의 실제 발화 길이를 이 목소리의
# 평소 속도로 어림한 길이와 비교한다. 두 조건을 같이 본다 — 남는 발화가 EXCESS_S 초를 넘고(짧은 쇼츠의 느린 낭독은
# 몇 초만 남는다) 말빠르기가 평소의 SLOW_RATIO 아래일 때(긴 묶음은 조금만 느려도 초 단위로는 많이 남는다).
# 2026-12-05~19 기록(장면 발화 기준 글자/초): 롱폼 정상 10.4~11.9, 쇼츠 정상 9.3~10.9 / 문제 롱폼 앞 묶음 9.7~9.9,
# 문제 쇼츠 6.0~6.4, 문제 단일 장면 4.4~5.8.
REF_CPS = float(os.environ.get("POPORY_GEMINI_TTS_REF_CPS", "11.0"))
# structured 는 더 천천히 읽는다 — 2027-01-01 덧붙은 말이 없던 쇼츠가 9.2자/초였고, 같은 날 롱폼(9.4·9.6자/초)은 위 기준으로
# 50초쯤 남는다고 잘못 걸러져 예비 음성으로 나갔다. 형식마다 평소 속도를 따로 둔다.
REF_CPS_STRUCTURED = float(os.environ.get("POPORY_GEMINI_TTS_REF_CPS_STRUCTURED", "9.2"))
NOTES_READ_EXCESS_S = float(os.environ.get("POPORY_GEMINI_TTS_EXCESS_S", "20"))
NOTES_READ_SLOW_RATIO = float(os.environ.get("POPORY_GEMINI_TTS_SLOW_RATIO", "0.92"))
# 지시문을 읽은 것으로 보이는 응답을 버리고 다시 받는 횟수. 다 실패하면 GeminiTTSError(호출측이 영상 전체를 폴백).
NOTES_READ_RETRIES = int(os.environ.get("POPORY_GEMINI_TTS_EXTRA_RETRIES", "2"))


def _quiet_frames(samples: array, rate: int) -> tuple[list[bool], int]:
    """10ms 프레임별 무음 여부(RMS 가 임계값 아래)와 프레임 길이(샘플)."""
    frame = max(1, rate * FRAME_MS // 1000)
    thr = (32768 * 10 ** (SILENCE_DBFS / 20)) ** 2
    flags = []
    for f in range(0, len(samples), frame):
        chunk = samples[f:f + frame]
        flags.append(sum(x * x for x in chunk) / max(1, len(chunk)) < thr)
    return flags, frame


def _runs(flags: list[bool], want: bool) -> list[tuple[int, int]]:
    """flags 에서 값이 want 인 연속 구간 [(시작 프레임, 끝 프레임)]."""
    runs: list[tuple[int, int]] = []
    start = None
    for k, f in enumerate(flags):
        if f == want and start is None:
            start = k
        elif f != want and start is not None:
            runs.append((start, k))
            start = None
    if start is not None:
        runs.append((start, len(flags)))
    return runs


def _speech_span(flags: list[bool], frame: int, n: int, rate: int) -> "tuple[int, int] | None":
    """앞뒤 무음과, 본 발화에서 떨어진 짧은 잡음 덩어리를 뺀 발화 구간(샘플) — 앞뒤 여유 포함."""
    isl = _runs(flags, False)
    if not isl:
        return None
    short, gap = ARTIFACT_MAX_MS // FRAME_MS, ARTIFACT_GAP_MS // FRAME_MS
    while len(isl) > 1 and isl[0][1] - isl[0][0] < short and isl[1][0] - isl[0][1] >= gap:
        isl.pop(0)
    while len(isl) > 1 and isl[-1][1] - isl[-1][0] < short and isl[-1][0] - isl[-2][1] >= gap:
        isl.pop()
    pad = rate * EDGE_PAD_MS // 1000
    return max(0, isl[0][0] * frame - pad), min(n, isl[-1][1] * frame + pad)


def _align_rate(inner: list[tuple[int, int]], s0: int, e0: int, w: list[int], paragraph_after: "set[int]",
                spc: list[float], rate: int, ratio_bounds: tuple[float, float] = (0.2, 5.0)) -> "list[int] | None":
    """경계 k(문장 k 뒤)마다 inner 숨 하나를 순서대로 고른다. spc[k] 는 문장 k 의 기준 '글자당 샘플'.
    조각 k 는 앞 경계 숨의 끝부터 자기 경계 숨의 시작까지(중간의 다른 숨은 포함).
    ratio_bounds 밖의 조각은 아예 보지 않는다(계산량) — 길이가 예상의 이 배수를 벗어나면 그 경로는 버린다."""
    n, m = len(w), len(inner)
    if n == 1:
        return []
    if m < n - 1:
        return None
    min_len = rate * MIN_SILENCE_MS / 1000
    rew = [math.log(max(1.0, (b - a) / min_len)) for a, b in inner]
    starts = [b for _, b in inner]
    weight = [min(1.0, x / 20) for x in w]       # 짧은 문장은 말빠르기 근거가 약하다
    tail_pause = rate * TAIL_PAUSE_S
    floor = rate * MIN_SENTENCE_S
    expect = [max(floor, w[k] * spc[k]) for k in range(n)]
    bonus = [PARAGRAPH_PAUSE_BONUS if k in paragraph_after else SENTENCE_PAUSE_BONUS for k in range(n - 1)]

    def cost(k: int, st: int, en: int, c_end: "int | None") -> float:
        d = en - st
        if d <= 0:
            return math.inf
        r = d / expect[k]
        if r < ratio_bounds[0] or r > ratio_bounds[1]:
            return math.inf
        v = RATE_COST * weight[k] * math.log(r) ** 2
        if c_end is not None and c_end >= 1:
            pa, pb = inner[c_end - 1]
            island = min(rate * TAIL_ISLAND_MAX_S, TAIL_ISLAND_CHARS * spc[k])
            if pb > st and en - pb < island and pb - pa >= tail_pause:
                v += TAIL_PENALTY
        return v

    inf = math.inf
    f = [cost(0, s0, inner[c][0], c) - bonus[0] * rew[c] if c <= m - (n - 1) else inf for c in range(m)]
    back: list[list[int]] = []
    for k in range(1, n - 1):
        cur, arg = [inf] * m, [-1] * m
        exp = expect[k]
        for c in range(k, m - (n - 1 - k) + 1):
            en = inner[c][0]
            # 앞 경계 후보는 조각 길이가 예상의 ratio_bounds 배가 되는 범위만 본다(계산량)
            lo = bisect.bisect_left(starts, en - ratio_bounds[1] * exp)
            hi = bisect.bisect_right(starts, en - ratio_bounds[0] * exp)
            best, bi = inf, -1
            for cp in range(max(k - 1, lo), min(c, hi)):
                if f[cp] == inf:
                    continue
                v = f[cp] + cost(k, inner[cp][1], en, c)
                if v < best:
                    best, bi = v, cp
            if bi >= 0:
                cur[c] = best - bonus[k] * rew[c]
                arg[c] = bi
        back.append(arg)
        f = cur
    best, end = inf, -1
    for c in range(m):
        if f[c] < inf:
            v = f[c] + cost(n - 1, inner[c][1], e0, None)
            if v < best:
                best, end = v, c
    if end < 0:
        return None
    picks = [end]
    for arg in reversed(back):
        picks.append(arg[picks[-1]])
    return picks[::-1]


def _segment(inner: list[tuple[int, int]], s0: int, e0: int, weights: list[int], rate: int,
             paragraph_after: "set[int] | tuple" = ()) -> "tuple[list[tuple[int, int]], list[float], list[int]] | None":
    """(문장 조각 [(시작, 끝)], 조각별 말빠르기 비, 고른 숨 인덱스). 기준 말빠르기는 고른 결과로 다시 잡아
    ALIGN_ITERS 번 되풀이한다 — 장면마다 완급이 달라도 앞뒤 문장 기준이라 오차가 쌓이지 않는다."""
    n = len(weights)
    w = [max(1, x) for x in weights]
    if n == 1:
        return [(s0, e0)], [1.0], []
    cand = [p for p in inner if s0 < p[0] and p[1] < e0]
    if len(cand) < n - 1:
        return None
    longest = sorted(b - a for a, b in cand)[-(n - 1):]
    spc = [max(1.0, e0 - s0 - sum(longest)) / sum(w)] * n
    para = set(paragraph_after)
    pieces: list[tuple[int, int]] = []
    picks: list[int] = []
    for _ in range(ALIGN_ITERS):
        got = _align_rate(cand, s0, e0, w, para, spc, rate)
        if got is None:
            # 말빠르기가 터무니없는 조각 없이는 맞출 수 없다(모델이 문장을 건너뛰었거나 붙여 읽었다) — 범위를 넓혀
            # 정렬은 해 두고, 판정(_plausible)이 그 장면만 골라 다시 합성하게 한다. 묶음 전체를 버리지 않는다.
            got = _align_rate(cand, s0, e0, w, para, spc, rate, (0.02, 50.0))
        if got is None:
            return None
        picks = got
        bounds = [s0] + [x for c in picks for x in cand[c]] + [e0]
        pieces = [(bounds[2 * i], bounds[2 * i + 1]) for i in range(n)]
        spc = []
        for k in range(n):
            lo, hi = max(0, k - LOCAL_WINDOW), min(n, k + LOCAL_WINDOW + 1)
            spc.append(sum(pieces[j][1] - pieces[j][0] for j in range(lo, hi)) / sum(w[lo:hi]))
    floor = rate * MIN_SENTENCE_S
    ratios = [(b - a) / max(floor, w[k] * spc[k]) for k, (a, b) in enumerate(pieces)]
    return pieces, ratios, picks


def _fade(piece: array, rate: int) -> None:
    fi = min(len(piece), rate * FADE_IN_MS // 1000)
    fo = min(len(piece), rate * FADE_OUT_MS // 1000)
    for i in range(fi):
        piece[i] = int(piece[i] * i / fi)
    for i in range(fo):
        j = len(piece) - 1 - i
        piece[j] = int(piece[j] * i / fo)


def _speech_gain(samples: array, flags: list[bool], frame: int) -> float:
    """발화 프레임 RMS 를 TARGET_RMS_DBFS 로 맞추는 배율(피크가 넘치지 않게 제한)."""
    energy, count, peak = 0, 0, 1
    for k, quiet in enumerate(flags):
        if quiet:
            continue
        chunk = samples[k * frame:(k + 1) * frame]
        energy += sum(x * x for x in chunk)
        count += len(chunk)
        peak = max(peak, max(abs(x) for x in chunk))
    if not count:
        return 1.0
    rms = math.sqrt(energy / count)
    target = 32768 * 10 ** (TARGET_RMS_DBFS / 20)
    return min(target / max(1.0, rms), 32000 / peak)


def _prepare(pcm: bytes, rate: int):
    """(샘플, 무음 플래그, 프레임 길이, 발화 시작, 발화 끝, 안쪽 숨 후보) — 발화가 없으면 None."""
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) // 2 * 2])
    if not samples:
        return None
    flags, frame = _quiet_frames(samples, rate)
    span = _speech_span(flags, frame, len(samples), rate)
    if span is None:
        return None
    lead, tail = span
    inner = [(a * frame, min(len(samples), b * frame)) for a, b in _runs(flags, True)
             if (b - a) * FRAME_MS >= MIN_SILENCE_MS and a * frame > lead and b * frame < tail]
    return samples, flags, frame, lead, tail, inner


def _cut(samples: array, gain: float, a: int, b: int, rate: int) -> bytes:
    piece = array("h", (max(-32768, min(32767, int(x * gain))) for x in samples[a:b]))
    _fade(piece, rate)
    return piece.tobytes()


def _plausible(ratios: list[float], weights: list[int], bounds: tuple[float, float]) -> bool:
    lo, hi = bounds
    return all(lo <= r <= hi or w < MIN_CHECK_CHARS for r, w in zip(ratios, weights))


def speech_seconds(pcm: bytes, rate: int) -> float:
    """무음이 아닌 10ms 프레임의 합(초) — voice_profile 의 speech_s 와 같은 잣대."""
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) // 2 * 2])
    if not samples:
        return 0.0
    flags, _ = _quiet_frames(samples, rate)
    return sum(1 for q in flags if not q) * FRAME_MS / 1000


def extra_speech(pcm: bytes, rate: int, chars: int, fmt: "str | None" = None) -> "dict | None":
    """요청 하나의 발화가 대본보다 눈에 띄게 길면(지시문을 읽었거나 없는 말을 붙였다) {초, 글자/초, 남는 초}, 아니면 None."""
    sec = speech_seconds(pcm, rate)
    if sec <= 0 or chars <= 0:
        return None
    ref = REF_CPS_STRUCTURED if (fmt or REQUEST_FORMAT) == "structured" else REF_CPS
    cps = chars / sec
    excess = sec - chars / ref
    if excess > NOTES_READ_EXCESS_S and cps < ref * NOTES_READ_SLOW_RATIO:
        return {"speech_s": round(sec, 1), "cps": round(cps, 2), "excess_s": round(excess, 1)}
    return None


def split_sentences(pcm: bytes, rate: int, weights: list[int],
                    paragraph_after: "set[int] | tuple" = ()) -> "list[bytes] | None":
    """합성 PCM 을 문장별 PCM 조각으로. weights 는 문장별 발화량(정규화 원고 글자 수),
    paragraph_after 는 그 문장 뒤가 문단(장면) 경계인 문장 인덱스. 앞뒤 무음·잡음은 잘라 내고
    (문장 사이 호흡은 video.py 가 정한 간격으로 다시 넣는다), 조각마다 짧은 페이드를 건다.
    말빠르기가 주변과 크게 다른 조각(ACCEPT_RATIO 밖)이 있으면 경계를 믿지 않고 None."""
    prep = _prepare(pcm, rate)
    if prep is None:
        return None
    samples, flags, frame, lead, tail, inner = prep
    seg = _segment(inner, lead, tail, weights, rate, paragraph_after)
    if seg is None:
        return None
    pieces, ratios, _ = seg
    if len(weights) > 1 and not _plausible(ratios, weights, ACCEPT_RATIO):
        return None
    gain = _speech_gain(samples, flags, frame)
    return [_cut(samples, gain, a, b, rate) for a, b in pieces]


def _align_scenes(pcm: bytes, rate: int, scene_weights: "list[list[int]]", stats: "dict | None"):
    """묶음 전체 문장을 한꺼번에 정렬한다(장면 경계를 따로 먼저 찾지 않는다 — 모델이 장면 사이에서 늘 더 길게
    쉬지는 않는다). (샘플, 음량 배율, 문장 조각, 장면별 문장 인덱스와 믿을 만한지) — 정렬이 안 되면 None."""
    prep = _prepare(pcm, rate)
    if prep is None:
        return None
    samples, flags, frame, lead, tail, inner = prep
    flat = [x for sc in scene_weights for x in sc]
    para, acc = set(), 0
    for sc in scene_weights[:-1]:
        acc += len(sc)
        para.add(acc - 1)
    seg = _segment(inner, lead, tail, flat, rate, para)
    if seg is None:
        return None
    pieces, ratios, _ = seg
    if stats is not None:
        judged = [r for r, w in zip(ratios, flat) if w >= MIN_CHECK_CHARS] or [1.0]
        stats["min_ratio"] = round(min(stats.get("min_ratio", 9.0), min(judged)), 2)
        stats["max_ratio"] = round(max(stats.get("max_ratio", 0.0), max(judged)), 2)
    gain = _speech_gain(samples, flags, frame)
    bounds = SUSPECT_RATIO if len(scene_weights) > 1 else ACCEPT_RATIO
    scenes: "list[tuple[range, bool]]" = []
    pos = 0
    for sc in scene_weights:
        idx = range(pos, pos + len(sc))
        pos += len(sc)
        trusted = len(sc) <= 1 or _plausible([ratios[k] for k in idx], [flat[k] for k in idx], bounds)
        scenes.append((idx, trusted))
    return samples, gain, pieces, scenes


def split_chunk(pcm: bytes, rate: int, scene_weights: "list[list[int]]",
                stats: "dict | None" = None) -> "list[list[bytes] | None] | None":
    """여러 장면을 한 번에 합성한 PCM 을 장면별·문장별 조각으로. 말빠르기가 주변과 SUSPECT_RATIO 보다
    크게 다른 조각이 있는 장면은 None(호출측이 그 장면만 다시 합성) — 모델이 문장을 건너뛰었을 수 있다.
    정렬 자체가 안 되면(숨이 문장 수보다 적음) None. stats 를 주면 가장 벗어난 말빠르기 비를 채운다(진단용)."""
    got = _align_scenes(pcm, rate, scene_weights, stats)
    if got is None:
        return None
    samples, gain, pieces, scenes = got
    return [[_cut(samples, gain, *pieces[k], rate) for k in idx] if trusted else None for idx, trusted in scenes]


def split_scenes(pcm: bytes, rate: int, scene_weights: "list[list[int]]", stats: "dict | None" = None,
                 ) -> "list[tuple[bytes, list[tuple[float, float]]] | None] | None":
    """여러 장면을 한 번에 합성한 PCM 을 장면별로만 나눈다 — **장면 안은 모델이 낸 호흡 그대로 이어 둔다**
    (자연 호흡 방식). 문장 조각으로 잘라 고정 무음으로 다시 잇지 않으므로 숨·억양 흐름이 끊기지 않는다.

    장면마다 (PCM, 문장 사이 숨 [(시작 초, 끝 초)] — 장면 오디오 처음 기준)을 돌려준다. 숨 위치는 자막 시점으로만
    쓴다. 문장 정렬이 미덥지 않은 장면은 None(장면 경계 자체가 문장 중간일 수 있어 호출측이 그 장면만 다시 합성)."""
    got = _align_scenes(pcm, rate, scene_weights, stats)
    if got is None:
        return None
    samples, gain, pieces, scenes = got
    out: "list[tuple[bytes, list[tuple[float, float]]] | None]" = []
    for idx, trusted in scenes:
        if not trusted:
            out.append(None)
            continue
        a, b = pieces[idx[0]][0], pieces[idx[-1]][1]
        cuts = [((pieces[k][1] - a) / rate, (pieces[k + 1][0] - a) / rate) for k in idx[:-1]]
        out.append((_cut(samples, gain, a, b, rate), cuts))
    return out


STRETCH_FADE_MS = 8


def stretch_pauses(pcm: bytes, rate: int, cuts: "list[tuple[float, float]]",
                   min_s: float) -> "tuple[bytes, list[tuple[float, float]]]":
    """문장 사이 숨이 min_s 보다 짧으면 그 숨의 가장 조용한 자리에 무음을 끼워 min_s 로 늘린다. (새 PCM, 옮겨진 숨).

    모델이 낸 호흡의 길고 짧음은 그대로 두고 너무 급한 곳만 늦춘다 — 모든 간격을 같은 길이로 맞추면 다시
    기계적으로 들린다. 끼우는 자리 앞뒤는 짧게 줄였다 키워, 숨소리가 뚝 끊기지 않게 한다."""
    if min_s <= 0 or not cuts:
        return pcm, list(cuts)
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) // 2 * 2])
    frame = max(1, rate * FRAME_MS // 1000)
    fade = max(1, rate * STRETCH_FADE_MS // 1000)
    out = array("h")
    moved: "list[tuple[float, float]]" = []
    prev, added = 0, 0
    for a_s, b_s in cuts:
        a, b = int(a_s * rate), int(b_s * rate)
        a, b = max(prev, min(a, len(samples))), max(prev, min(b, len(samples)))
        need = int(round(min_s * rate)) - (b - a)
        if need <= 0 or b - a < 2 * frame:
            moved.append(((a + added) / rate, (b + added) / rate))
            continue
        # 숨 구간에서 가장 조용한 10ms 를 찾아 그 한가운데에 끼운다(숨소리 한복판을 가르지 않게).
        best, at = None, (a + b) // 2
        for f in range(a, b - frame + 1, frame):
            e = sum(x * x for x in samples[f:f + frame])
            if best is None or e < best:
                best, at = e, f + frame // 2
        head = samples[prev:at]
        n = min(fade, len(head))
        for i in range(n):
            j = len(head) - 1 - i
            head[j] = int(head[j] * i / n)
        out.extend(head)
        out.extend([0] * need)
        tail_n = min(fade, b - at)
        tail = samples[at:at + tail_n]
        for i in range(tail_n):
            tail[i] = int(tail[i] * i / tail_n)
        out.extend(tail)
        prev = at + tail_n
        moved.append(((a + added) / rate, (b + added + need) / rate))
        added += need
    out.extend(samples[prev:])
    return out.tobytes(), moved


def sentence_cuts(pcm: bytes, rate: int, weights: list[int]) -> "list[tuple[float, float]] | None":
    """문장 조각으로 나누지 못한 오디오(장면 통째)에서도 자막 경계로 쓸 숨 [(시작 초, 끝 초)] 을 고른다 — 판정 없이
    가장 그럴듯한 정렬. 발화 앞 무음은 이미 잘린 오디오를 받는다고 보고 시각은 오디오 처음 기준."""
    prep = _prepare(pcm, rate)
    if prep is None or len(weights) < 2:
        return None
    _, _, _, lead, tail, inner = prep
    seg = _segment(inner, lead, tail, weights, rate)
    if seg is None:
        return None
    pieces, _, _ = seg
    return [(pieces[k][1] / rate, pieces[k + 1][0] / rate) for k in range(len(pieces) - 1)]


def pause_spans(pcm: bytes, rate: int, min_ms: int = 80) -> list[tuple[float, float]]:
    """발화 안쪽의 숨(무음) 구간 [(시작 초, 끝 초)] — 앞뒤 끝의 무음은 빼고. 자막 줄 전환을 숨에 맞출 때 쓴다."""
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) // 2 * 2])
    if not samples:
        return []
    flags, frame = _quiet_frames(samples, rate)
    return [(a * frame / rate, b * frame / rate) for a, b in _runs(flags, True)
            if (b - a) * FRAME_MS >= min_ms and a > 0 and b < len(flags)]


# --- 장면마다 목소리 맞추기 ---
# Gemini TTS 는 화자 이름(prebuiltVoiceConfig)만 고정할 뿐 소리를 새로 생성한다. 요청이 바뀔 때만이 아니라 **한 요청
# 안에서도 문단(장면)이 바뀔 때마다 음역대·밝기·음량을 바꿔 읽는다** — 2026-10-26 롱폼(16장면, 3요청)을 장면별로 재니
# 같은 요청 안에서 F0 중앙값이 116.6~161.8Hz(5.7반음), 장면 경계마다 ±1~3반음씩 뛰었다("챕터가 바뀔 때마다 목소리가
# 바뀐다"). 그래서 요청(묶음) 단위가 아니라 장면 단위로 음높이(F0 중앙값)·밝기(고역 비중)·말빠르기(초당 글자)를 재고,
# 영상 전체 장면들의 중앙값(발화 길이 가중)에 맞춘다. 장면 안의 억양은 그대로 둔 채 장면 전체를 한 번에 옮기므로
# 질문·강조의 높낮이는 남는다. 예전(2026-10-05~)엔 둘째 요청부터 첫 장면에만 맞추고 0.7반음 넘게 다르면 한 번 더
# 합성했는데, 요청 안의 장면별 차이가 요청 사이 차이보다 커서 효과가 없었고 요청만 늘었다(그 롱폼은 3묶음에 5요청).
PROFILE_RATE = 8000          # 분석용으로 낮춘 샘플레이트 — 남성 음성 F0(60~300Hz)를 재기에 충분하다
F0_MIN, F0_MAX = 60.0, 300.0
PROFILE_WINDOW_MS = 40
PROFILE_FRAMES = 160         # 분석할 유성 구간 수 — 순수 파이썬이라 표본으로 잰다(장면당 1초 안팎)
VOICED_CORR = 0.5            # 자기상관이 이보다 낮은 창은 무성음·잡음으로 보고 버린다
MAX_SHIFT_SEMITONES = 2.0    # asetrate 보정 상한 — 포먼트(음색)까지 같이 옮겨 이보다 크면 다른 사람 목소리가 된다
MAX_SHIFT_FORMANT_SAFE = 4.0  # rubberband(포먼트 보존) 보정 상한 — 2026-10-26 롱폼에서 가장 벗어난 장면이 3.8반음
MAX_TEMPO = 1.08
MAX_TILT_DB = 3.0
TILT_SHELF_HZ = 1200         # 밝기 측정(1차 차분 에너지)이 주로 보는 대역 — 셸프를 여기서 걸어야 측정과 보정이 맞는다
PITCH_DEADZONE = 0.15        # 반음. 이보다 작은 차이는 들리지 않으므로 손대지 않는다
TEMPO_DEADZONE = 0.02
TILT_DEADZONE_DB = 0.5
# 장면 단위는 내용(질문·인용·숫자)에 따라 잰 값이 조금씩 흔들리므로 데드존을 넓게 둔다.
SCENE_PITCH_DEADZONE = 0.3
SCENE_TILT_DEADZONE_DB = 1.0
# 장면 단위로는 말빠르기를 맞추지 않는다 — 발화 길이를 -38dBFS 절대 기준으로 세므로 음량·밝기가 다른 장면은 빠르기가
# 같아도 6~8% 다르게 잰다(검토 실측). 빠르기는 내용(설명·대사)에 따라 원래 달라도 된다. cps 는 진단용으로만 남긴다.
SCENE_MIN_SPEECH_S = 4.0     # 발화가 이보다 짧은 장면은 잰 값을 믿지 않는다(음량만 맞춘다)
# 옮길 폭이 이보다 크면 측정 오류(옥타브 등)로 보고 그 장면 음높이는 두고 밝기·음량만 맞춘다. 장면 안 문장들의
# 음높이가 갈리는지로 '섞인 장면'을 가리는 장치는 두지 않는다 — 실제 Gemini 낭독은 정상 장면도 문장마다 음높이가
# 크게 오르내려(2026-10-26 롱폼 실측: 문장 음높이 사분위 범위 0.2~5.1반음, 16장면 중 7장면이 2.5반음 초과) 고쳐야 할
# 장면까지 건너뛰게 된다.
SCENE_TRUST_SEMITONES = 6.0
SCENE_MAX_GAIN_DB = 6.0
MATCH_ENABLED = os.environ.get("POPORY_GEMINI_TTS_MATCH", "1") != "0"


def _semitones(ratio: float) -> float:
    return 12 * math.log2(ratio)


def _frame_f0(x: list[float], fs: int) -> "float | None":
    """한 창의 기본 주파수 — 정규화 자기상관 최댓값의 85% 를 넘는 가장 짧은 지연(옥타브 오류 방지)."""
    lo, hi = int(fs / F0_MAX), int(fs / F0_MIN)
    n = len(x) - hi
    if n <= lo:
        return None
    e0 = sum(v * v for v in x[:n])
    if e0 <= 0:
        return None
    corr = []
    for lag in range(lo, hi + 1):
        seg = x[lag:lag + n]
        el = sum(v * v for v in seg)
        c = sum(a * b for a, b in zip(x[:n], seg)) / math.sqrt(e0 * el) if el > 0 else 0.0
        corr.append(c)
    best = max(corr)
    if best < VOICED_CORR:
        return None
    pick = corr.index(best)
    for k in range(1, len(corr) - 1):
        if corr[k] >= 0.85 * best and corr[k] >= corr[k - 1] and corr[k] >= corr[k + 1]:
            pick = k
            break
    # 포물선 보간으로 지연을 표본 사이까지 — 8kHz 정수 지연만 쓰면 1.5%(0.27반음) 단위로 뭉개진다.
    shift = 0.0
    if 0 < pick < len(corr) - 1:
        a, b, c = corr[pick - 1], corr[pick], corr[pick + 1]
        den = a - 2 * b + c
        if den < 0:
            shift = max(-0.5, min(0.5, 0.5 * (a - c) / den))
    return fs / (lo + pick + shift)


def voice_profile(pcm: bytes, rate: int, chars: int) -> "dict | None":
    """발화의 음높이(F0 중앙값 Hz)·밝기(1차 차분 에너지 비, dB)·말빠르기(발화 초당 글자)."""
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) // 2 * 2])
    if not samples:
        return None
    flags, frame = _quiet_frames(samples, rate)
    voiced = [k for k, q in enumerate(flags) if not q]
    if len(voiced) < 20:
        return None
    speech_sec = len(voiced) * FRAME_MS / 1000
    dec = max(1, rate // PROFILE_RATE)
    fs = rate / dec
    win = int(rate * PROFILE_WINDOW_MS / 1000)
    step = max(1, len(voiced) // PROFILE_FRAMES)
    f0s: list[float] = []
    hi_e = lo_e = 0.0
    for k in voiced[::step]:
        a = k * frame
        raw = samples[a:a + win]
        if len(raw) < win:
            continue
        # 평균으로 낮춰 받는다(간이 저역 통과 겸 다운샘플).
        x = [sum(raw[i:i + dec]) / dec for i in range(0, len(raw) - dec + 1, dec)]
        f0 = _frame_f0(x, int(fs))
        if f0:
            f0s.append(f0)
        lo_e += sum(v * v for v in raw)
        hi_e += sum((raw[i] - raw[i - 1]) ** 2 for i in range(1, len(raw)))
    if len(f0s) < 5 or lo_e <= 0 or hi_e <= 0:
        return None
    f0s.sort()
    return {"f0": f0s[len(f0s) // 2], "tilt_db": 10 * math.log10(hi_e / lo_e),
            "cps": chars / speech_sec if speech_sec else 0.0, "speech_s": speech_sec}


def _weighted_median(values: list[float], weights: list[float]) -> float:
    pairs = sorted(zip(values, weights))
    half = sum(w for _, w in pairs) / 2
    acc = 0.0
    for v, w in pairs:
        acc += w
        if acc >= half:
            return v
    return pairs[-1][0]


def scene_target(profiles: "list[dict]") -> "dict | None":
    """장면들의 목소리 기준 — 음높이(로그)·밝기·말빠르기 각각 발화 길이로 가중한 중앙값. 첫 장면(도입부는 더 높고
    밝게 읽는 일이 잦다)이나 평균(한 장면만 크게 벗어나도 끌려간다)보다 보정 폭이 가장 작다. 둘 미만이면 None."""
    profs = [p for p in profiles if p]
    if len(profs) < 2:
        return None
    w = [max(0.1, p.get("speech_s", 1.0)) for p in profs]
    return {"f0": 2 ** _weighted_median([math.log2(p["f0"]) for p in profs], w),
            "tilt_db": _weighted_median([p["tilt_db"] for p in profs], w),
            "cps": _weighted_median([p["cps"] for p in profs], w) if all(p["cps"] for p in profs) else 0.0}


def match_filter(ref: dict, cur: dict, rate: int, tilt_only: bool = False, *, formant_safe: bool = False,
                 pitch_deadzone: float = PITCH_DEADZONE, tempo_deadzone: float = TEMPO_DEADZONE,
                 tilt_deadzone: float = TILT_DEADZONE_DB, max_tilt: float = MAX_TILT_DB,
                 match_tempo: bool = True) -> "str | None":
    """cur 오디오를 ref 목소리에 맞추는 ffmpeg -af. 차이가 들리지 않을 만큼 작으면 None.

    formant_safe 면 rubberband(포먼트 보존, 길이 그대로)로 음높이·빠르기를 함께 옮긴다. 아니면 asetrate(빠르기도
    같이 바뀐다) 뒤 atempo 로 빠르기를 되돌리며 말빠르기 차이도 그 atempo 에 함께 싣는다 — asetrate 는 포먼트까지
    옮겨 음색이 바뀌므로 상한을 더 낮게 둔다. 밝기는 고역 셸프로 맞춘다. 보정 폭은 상한으로 묶는다 — 크게 비틀면
    그 자체가 어색하다. tilt_only 는 2차 보정용 — 셸프만 한 번 더(한 번에 7할 정도만 맞는다). max_tilt 는 이번에
    걸 수 있는 셸프 폭(2차 보정엔 1차에서 쓰고 남은 만큼만). match_tempo=False 면 빠르기는 건드리지 않는다."""
    cap = MAX_SHIFT_FORMANT_SAFE if formant_safe else MAX_SHIFT_SEMITONES
    st = max(-cap, min(cap, _semitones(ref["f0"] / cur["f0"])))
    tempo = 1.0
    if match_tempo and ref["cps"] and cur["cps"]:
        tempo = max(1 / MAX_TEMPO, min(MAX_TEMPO, ref["cps"] / cur["cps"]))
    max_tilt = max(0.0, min(MAX_TILT_DB, max_tilt))
    tilt = max(-max_tilt, min(max_tilt, ref["tilt_db"] - cur["tilt_db"]))
    if tilt_only:
        st, tempo = 0.0, 1.0
    parts: list[str] = []
    tempo = tempo if abs(tempo - 1) >= tempo_deadzone else 1.0
    ratio = 2 ** (st / 12) if abs(st) >= pitch_deadzone else 1.0
    if formant_safe:
        if ratio != 1.0 or abs(tempo - 1) >= 0.002:
            # transients=smooth — 기본(crisp)은 마찰음을 번지게 해 음높이를 내리면 고역이 2~7dB 빠졌다(검토 실측)
            parts.append(f"rubberband=pitch={ratio:.6f}:tempo={tempo:.4f}:transients=smooth:formant=preserved:pitchq=quality")
    else:
        atempo = tempo
        if ratio != 1.0:
            parts += [f"asetrate={round(rate * ratio)}", f"aresample={rate}"]
            atempo /= ratio
        if abs(atempo - 1) >= 0.002:
            parts.append(f"atempo={atempo:.4f}")
    if abs(tilt) >= tilt_deadzone:
        parts.append(f"treble=g={tilt:.1f}:f={TILT_SHELF_HZ}")
    return ",".join(parts) or None
