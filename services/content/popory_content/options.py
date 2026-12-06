# youtube 작업의 params_json(길이·목소리·배경스타일) 파싱·매핑.
import json
import os

SCENE_COUNT = {"3": 5, "5": 8, "7": 12, "10": 16}
SHORT_SCENE_COUNT = {"15": 3, "30": 5, "60": 8}
# male 은 Gemini 3.8 Flash TTS · Iapetus(2026-10-05, 화자 비교 도구로 사용자가 직접 고름). "모델/화자" 형식이면
# gemini_tts 로 장면 단위 합성한다. 실패·월 상한 초과 시 영상 전체가 FALLBACK_VOICE(이전 기본 Neural2-C)로 간다.
# Charon(초기 목소리)은 2026-06-29 b3d3eeb 와 2026-08-11 두 번 취향 사유로 기각됐다 — 다시 올리지 않는다.
DEFAULT_MALE_VOICE = "gemini-3.8-flash-tts/Iapetus"
# 남성 음성은 POPORY_TTS_MALE_VOICE 로 바꿔 들어 볼 수 있다(2026-11) — "모델/화자" 형식. 화자 자리에는 기본 제공
# 화자 이름, 또는 Voice design 으로 만든 설계 음성 ID(voice_…)가 온다. 설계 음성은 매 요청이 같은 음성 기준에
# 닻을 내려 장면·요청이 바뀌어도 덜 흔들린다(scripts/compare_voices.py --design-voice 로 만든다).
# Gemini 형식("gemini-…/…")이 아니면 무시하고 기본값을 쓴다 — 오타 하나로 영상이 엉뚱한 엔진으로 가지 않게.
def resolve_male_voice(raw: "str | None") -> str:
    v = (raw or "").strip()
    return v if v.startswith("gemini-") and v.count("/") == 1 and not v.endswith("/") else DEFAULT_MALE_VOICE


MALE_VOICE = resolve_male_voice(os.environ.get("POPORY_TTS_MALE_VOICE"))
VOICE = {"female-calm": "ko-KR-Chirp3-HD-Aoede", "female-bright": "ko-KR-Chirp3-HD-Leda",
         "male": MALE_VOICE}
# 대체 음성은 POPORY_TTS_FALLBACK_VOICE 로 바꿔 들어 볼 수 있다(2026-11). Neural2-C 는 기계음 티가 난다는 피드백으로
# 기본 자리에서 내려온 목소리라, Gemini 가 막힌 날(크레딧 소진 등) 영상이 그 목소리로 나가면 품질이 크게 떨어진다.
# 후보는 Gemini 화자와 이름이 같은 Chirp3-HD 화자(예: ko-KR-Chirp3-HD-Iapetus) — 계정에 그 화자가 있는지는
# scripts/compare_voices.py --list 로 확인한다. 바꾼 음성이 합성에 실패하면 아래 기본값으로 한 번 더 시도한다.
DEFAULT_FALLBACK_VOICE = "ko-KR-Neural2-C"
FALLBACK_VOICE = os.environ.get("POPORY_TTS_FALLBACK_VOICE", "").strip() or DEFAULT_FALLBACK_VOICE
STYLE = {
    "photo": "photorealistic, cinematic",
    "illust": "digital illustration, clean",
    "watercolor": "watercolor painting",
    "minimal": "minimalist flat design",
}
DEFAULTS = {"length": "10", "voice": "male", "image_style": "photo"}
SHORTS_DEFAULTS = {"length": "60", "voice": "male", "image_style": "photo", "upload_targets": []}


def parse_options(params_json: str | None) -> dict:
    opts = dict(DEFAULTS)
    if not params_json:
        return opts
    try:
        data = json.loads(params_json)
    except (json.JSONDecodeError, TypeError):
        return opts
    if isinstance(data, dict):
        if data.get("length") in SCENE_COUNT:
            opts["length"] = data["length"]
        if data.get("voice") in VOICE:
            opts["voice"] = data["voice"]
        if data.get("image_style") in STYLE:
            opts["image_style"] = data["image_style"]
    return opts


def parse_shorts_options(params_json: str | None) -> dict:
    opts = dict(SHORTS_DEFAULTS)
    opts["upload_targets"] = []
    if not params_json:
        return opts
    try:
        data = json.loads(params_json)
    except (json.JSONDecodeError, TypeError):
        return opts
    if isinstance(data, dict):
        if data.get("length") in SHORT_SCENE_COUNT:
            opts["length"] = data["length"]
        if data.get("voice") in VOICE:
            opts["voice"] = data["voice"]
        if data.get("image_style") in STYLE:
            opts["image_style"] = data["image_style"]
        targets = data.get("upload_targets", [])
        if isinstance(targets, list):
            opts["upload_targets"] = [t for t in targets if t in ("youtube", "instagram", "facebook")]
    return opts
