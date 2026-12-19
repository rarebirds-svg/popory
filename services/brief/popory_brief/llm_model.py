# 어드민(/admin/llm-models)에서 고른 기능별 모델을 포털에서 읽어온다.
#
# 카탈로그는 워커 API 한 곳(workers/api/src/lib/llm_catalog.ts)에만 있다. 파이썬은
# 그 파일을 못 읽으니 /api/brief/llm-models 로 받아 쓴다 — 목록이 갈라지면 어드민에서
# 고른 값이 여기서 안 먹는다.
#
# 조회 실패(키·base 미설정, 네트워크, 4xx/5xx)는 fallback 으로 흘린다. 모델 설정을
# 못 읽었다고 브리핑이 아예 안 나오는 것보다, 기본 모델로라도 도는 편이 낫다.
import os
from pathlib import Path

import requests

BRIEF_DIR = Path(__file__).resolve().parent.parent
AREA = "brief"
PATH = "/api/brief/llm-models"
TIMEOUT_SECONDS = 5
# content-worker 가 generic_brief 를 부를 때는 이 환경변수가 없다. brief 서비스
# 표준 키 경로를 기본값으로 쓴다(publish_to_portal 호출부와 같은 규칙).
DEFAULT_KEY_FILE = BRIEF_DIR / "secrets" / "brief_signing_key.json"


def _token() -> tuple[str, str] | None:
    """(base, Bearer 토큰). 키·base 가 없으면 None."""
    base = os.environ.get("POPORY_PORTAL_API_BASE")
    if not base:
        return None
    key_file = Path(os.environ.get("POPORY_BRIEF_KEY_FILE") or DEFAULT_KEY_FILE)
    if not key_file.exists():
        return None
    from popory_brief.jwt_signer import KeyMaterial, sign_for_portal

    material = KeyMaterial.load(key_file)
    return base.rstrip("/"), sign_for_portal(material, area=AREA, ttl_seconds=60)


# claude CLI --effort 가 받는 값. 포털이 이미 거르지만 모르는 값이 새면 그 호출이 exit 1 로 죽는다.
EFFORT_LEVELS = frozenset({"low", "medium", "high", "xhigh", "max"})


def resolve_settings(feature: str, fallback: str) -> tuple[str, str | None]:
    """(모델, 노력). 조회 불가·미설정이면 (fallback, None). 노력 None 은 --effort 를 넘기지 않는다는 뜻."""
    target = _token()
    if target is None:
        return fallback, None
    base, token = target
    try:
        resp = requests.get(
            f"{base}{PATH}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=TIMEOUT_SECONDS,
        )
        if resp.status_code >= 400:
            return fallback, None
        data = resp.json()
        model = data.get("models", {}).get(feature)
        effort = (data.get("efforts") or {}).get(feature)
    except Exception:
        return fallback, None
    model = model if isinstance(model, str) and model else fallback
    return model, (effort if effort in EFFORT_LEVELS else None)


def resolve_model(feature: str, fallback: str) -> str:
    """feature 에 설정된 모델. 조회 불가·미설정이면 fallback."""
    return resolve_settings(feature, fallback)[0]


def claude_model_args(model: str, effort: str | None) -> list[str]:
    """claude CLI 의 --model [--effort]. 노력은 Gemini 호출에는 쓰지 않는다(claude 경로에서만 부른다)."""
    args = ["--model", model]
    if effort in EFFORT_LEVELS:
        args += ["--effort", effort]
    return args
