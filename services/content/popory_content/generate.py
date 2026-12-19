# claude CLI(비대화형, Claude Max) 호출 공통 헬퍼 + 블로그 HTML 생성.
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, TypeVar

from popory_content.contract import parse_generation, ContractError
from popory_content.names import normalize_names
from popory_content.prompt import build_system_prompt, build_user_message
from popory_content.youtube_post_prompt import build_youtube_post_system_prompt, build_youtube_post_user_message
from popory_content.youtube_post_contract import parse_youtube_post
from popory_content.reply_prompt import build_reply_system_prompt, build_reply_user_message
from popory_content.reply_contract import parse_reply

_DEFAULT_CLAUDE_BIN = "/opt/homebrew/bin/claude"
# POPORY_CLAUDE_BIN 으로 경로를 고정할 수 있다. 기본 경로일 때만 아래 후보를 더 찾아본다.
CLAUDE_BIN = os.environ.get("POPORY_CLAUDE_BIN", _DEFAULT_CLAUDE_BIN)
# 설치 방식이 바뀌면(brew → 네이티브 설치 등) 기본 경로가 사라진다(2026-11-07 생성 전면 실패).
# launchd PATH 는 좁아 which 만으론 못 찾으므로 알려진 설치 위치를 먼저 본다.
_CLAUDE_FALLBACKS = ("~/.local/bin/claude", "~/.claude/local/claude", "/usr/local/bin/claude")


def resolve_claude_bin() -> str:
    """실행할 claude CLI 경로. 호출마다 찾는다 — 상주 워커가 도는 중에 CLI 가 옮겨가도 따라간다."""
    if Path(CLAUDE_BIN).exists():
        return CLAUDE_BIN
    if CLAUDE_BIN == _DEFAULT_CLAUDE_BIN:
        for cand in _CLAUDE_FALLBACKS:
            path = Path(cand).expanduser()
            if path.exists() and os.access(path, os.X_OK):
                return str(path)
        found = shutil.which("claude")
        if found:
            return found
    raise GenerateError(
        f"claude CLI not found at {CLAUDE_BIN} (also checked {', '.join(_CLAUDE_FALLBACKS)}, PATH)"
    )
# 기본 모델. 포털 어드민(LLM 모델)에서 기능별로 덮어쓰며, 그 설정을 못 읽으면 여기로 돌아온다.
DEFAULT_MODEL = os.environ.get("POPORY_CLAUDE_MODEL", "claude-sonnet-5")

# 기능키 → 모델. 워커가 작업을 집을 때마다 포털에서 받아 채운다(set_model_overrides).
# 프로세스 전역인 이유: 대본·번역·검수 호출부가 서로 다른 모듈에 흩어져 있어 포털 클라이언트를
# 거기까지 실어 나르면 시그니처만 번져 나간다. 읽기 전용 조회라 스레드에서도 안전하다.
_MODEL_OVERRIDES: dict[str, str] = {}


def set_model_overrides(mapping: dict[str, str] | None) -> None:
    """포털에서 받은 기능별 모델로 교체한다. None·빈 값이면 전부 기본값으로 되돌린다."""
    _MODEL_OVERRIDES.clear()
    if mapping:
        _MODEL_OVERRIDES.update({k: v for k, v in mapping.items() if isinstance(v, str) and v})


# 기능키 → claude CLI --effort. 설정된 기능만 들어 있고, 없으면 --effort 를 넘기지 않는다.
_EFFORT_OVERRIDES: dict[str, str] = {}
# CLI 가 받는 값(claude --help). 포털이 이미 거르지만, 모르는 값이 새면 그 호출이 exit 1 로 죽는다.
EFFORT_LEVELS = frozenset({"low", "medium", "high", "xhigh", "max"})


def set_effort_overrides(mapping: dict[str, str] | None) -> None:
    """포털에서 받은 기능별 노력으로 교체한다. None·빈 값이면 전부 비운다."""
    _EFFORT_OVERRIDES.clear()
    if mapping:
        _EFFORT_OVERRIDES.update({k: v for k, v in mapping.items() if v in EFFORT_LEVELS})


def effort_for(feature: str) -> str | None:
    """기능에 쓸 노력. 설정이 없으면 None(CLI 기본값)."""
    return _EFFORT_OVERRIDES.get(feature)


def _model_args(model: str, effort: str | None) -> list[str]:
    """--model [--effort]. 실제로 어떤 모델·노력으로 돌았는지 남기려고 로그도 여기서 쓴다."""
    args = ["--model", model]
    if effort in EFFORT_LEVELS:
        args += ["--effort", effort]
    return args


def _log_call(job_id: str, model: str, effort: str | None) -> str:
    """호출마다 실제 모델·노력을 stderr(launchd 로그)에 남기고, 오류 문구에 붙일 꼬리표를 돌려준다.
    어드민 설정이 정말 먹었는지 확인할 유일한 실행 기록이다(2026-12-19 점검 때 이게 없었다)."""
    tag = f"[{model} / effort={effort or 'default'}]"
    print(f"[claude] job={job_id} {tag}", file=sys.stderr, flush=True)
    return tag


def model_for(feature: str) -> str:
    """기능에 쓸 모델. 설정이 없거나 못 읽었으면 기본값."""
    return _MODEL_OVERRIDES.get(feature) or DEFAULT_MODEL
# 일시 실패(사용량 한도·네트워크·CLI 비제로 종료·파싱) 내성. 모두 env 오버라이드.
TIMEOUT_SECONDS = int(os.environ.get("POPORY_CLAUDE_TIMEOUT", "1200"))
MAX_ATTEMPTS = int(os.environ.get("POPORY_CLAUDE_MAX_ATTEMPTS", "4"))
RETRY_BACKOFF_BASE = int(os.environ.get("POPORY_CLAUDE_BACKOFF_BASE", "10"))
RETRY_BACKOFF_CAP = int(os.environ.get("POPORY_CLAUDE_BACKOFF_CAP", "60"))
# 파싱 실패 시 오류에 실어 보낼 모델 출력 꼬리 길이(자).
PARSE_FAIL_TAIL = int(os.environ.get("POPORY_PARSE_FAIL_TAIL", "800"))

# 사용량 한도(5시간 세션·주간) 쿨다운. 한도는 재시도로 안 풀리고(리셋까지 수 시간) 실패로 굳히면
# 그 사이 큐에 들어온 잡이 전부 failed 가 돼 사람이 하나씩 다시 눌러야 한다. 그래서 한도를 만나면
# ① 재시도를 즉시 포기하고(백오프 60초로는 못 넘는다) ② 이 쿨다운 동안 claude 를 쓰는 작업을
# 아예 집지 않는다 — 잡은 큐에 남아 한도가 풀린 뒤 자동으로 처리된다.
USAGE_LIMIT_COOLDOWN_SECONDS = int(os.environ.get("POPORY_USAGE_LIMIT_COOLDOWN", "1800"))
_usage_limit_until = 0.0

T = TypeVar("T")


def is_usage_limit(err: str) -> bool:
    """claude CLI 사용량 한도 신호인지. 실측 문구는 "You've hit your session limit · resets 11pm
    (Asia/Seoul)"(2026-09-05). 주간 한도·표현 변화까지 덮되, 재시도로 풀리는 일시 오류(429 등)는
    일부러 제외한다 — 그건 기존 백오프가 처리한다."""
    low = (err or "").lower()
    if "limit" in low and "reset" in low:
        return True
    return any(s in low for s in ("hit your session limit", "hit your weekly limit",
                                  "hit your usage limit", "session limit reached",
                                  "usage limit reached"))


def note_usage_limit() -> None:
    """한도를 만났음을 기록한다. 이후 USAGE_LIMIT_COOLDOWN_SECONDS 동안 usage_limited() 가 True."""
    global _usage_limit_until
    _usage_limit_until = time.monotonic() + USAGE_LIMIT_COOLDOWN_SECONDS


def usage_limited() -> bool:
    """지금 한도 쿨다운 중인지. 시간이 지나면 저절로 풀린다(리셋 시각 파싱은 하지 않는다 —
    문구의 시각이 로컬 타임존 표기라 파싱이 깨지기 쉽고, 틀리면 영구히 멈춘다)."""
    return time.monotonic() < _usage_limit_until


def _retry_backoff(attempt: int) -> int:
    """지수 백오프(상한). 사용량 한도·네트워크 일시 실패의 회복 시간을 점증 확보."""
    return min(RETRY_BACKOFF_BASE * (2 ** (attempt - 1)), RETRY_BACKOFF_CAP)


def _log_retry(attempt: int, wait: int, reason: str) -> None:
    """재시도를 stderr(launchd 로그)에 남겨 일시 실패를 눈으로 추적한다."""
    print(f"[claude] 시도 {attempt}/{MAX_ATTEMPTS} 실패({reason}), {wait}s 후 재시도",
          file=sys.stderr, flush=True)


class GenerateError(Exception):
    """생성 실패(CLI 부재/타임아웃/비제로 종료/계약 위반)."""


def run_claude_cli(*, system_prompt: str, user_msg: str, parse: Callable[[str], T],
                   job_id: str = "adhoc", model: str = DEFAULT_MODEL,
                   timeout_seconds: int | None = None, max_attempts: int | None = None,
                   allowed_tools: tuple[str, ...] = ("WebSearch", "WebFetch"),
                   cwd: str | None = None, effort: str | None = None) -> T:
    """claude CLI 호출 → parse(stdout). 타임아웃·비제로종료·파싱실패에 재시도.
    경량 호출(번역 등)은 timeout_seconds·max_attempts·allowed_tools를 줄여 워커를 오래 막지 않게 한다.
    None이면 모듈 기본값(TIMEOUT_SECONDS·MAX_ATTEMPTS)을 호출 시점에 읽는다(런타임 변경 반영).

    cwd 는 **MCP 서버가 보이는 디렉터리**를 지정할 때 쓴다. claude 의 local 범위 MCP 등록은
    디렉터리마다 따로라(~/.claude.json 의 projects.<path>.mcpServers), 그 디렉터리 밖에서 띄운
    claude 에는 서버가 아예 없다. launchd 는 워커에 작업 디렉터리를 지정하지 않아 cwd 가
    루트/홈이 되므로, 서버가 필요한 호출은 명시해야 한다(2026-09-05 발행 실패). 없는 경로는 무시한다."""
    timeout_seconds = TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    max_attempts = MAX_ATTEMPTS if max_attempts is None else max_attempts
    claude_bin = resolve_claude_bin()
    sys_path = Path(f"/tmp/content_system_{job_id}.txt")
    sys_path.write_text(system_prompt, encoding="utf-8")
    cmd = [claude_bin, "--print", *_model_args(model, effort)]
    tag = _log_call(job_id, model, effort)
    if allowed_tools:
        cmd += ["--allowed-tools", *allowed_tools]
    cmd += ["--system-prompt-file", str(sys_path), "--output-format", "text"]
    run_cwd = cwd if cwd and Path(cwd).is_dir() else None
    try:
        for attempt in range(1, max_attempts + 1):
            last = attempt == max_attempts
            try:
                result = subprocess.run(cmd, input=user_msg, capture_output=True, text=True,
                                        timeout=timeout_seconds, cwd=run_cwd)
            except subprocess.TimeoutExpired:
                if not last:
                    wait = _retry_backoff(attempt); _log_retry(attempt, wait, f"timeout {timeout_seconds}s")
                    time.sleep(wait); continue
                raise GenerateError(f"claude CLI timeout after {timeout_seconds}s {tag} (시도 {attempt})")
            if result.returncode != 0:
                tail = ((result.stderr or "")[-300:] + " || stdout: " + (result.stdout or "")[-600:]).strip()
                if is_usage_limit(tail):
                    # 한도는 남은 시도를 태워도 안 풀린다. 즉시 포기하고 쿨다운을 건다.
                    note_usage_limit()
                    raise GenerateError(f"claude CLI 사용량 한도 (시도 {attempt}): {tail}")
                if not last:
                    wait = _retry_backoff(attempt); _log_retry(attempt, wait, f"exit {result.returncode}")
                    time.sleep(wait); continue
                raise GenerateError(f"claude CLI exit {result.returncode} {tag} (시도 {attempt}): {tail}")
            try:
                # 인명 표기 교정은 parse 앞에 둔다 — 여기가 claude 출력이 지나는 유일한
                # 길목이라 제목·대본·태그·설명이 한 번에 같은 표기로 맞춰진다.
                return parse(normalize_names(result.stdout))
            except Exception as e:  # noqa: BLE001 — 파싱 실패도 재시도 대상
                if not last:
                    wait = _retry_backoff(attempt); _log_retry(attempt, wait, "parse 실패")
                    time.sleep(wait); continue
                # 출력 꼬리를 붙인다. 이걸 버리면 "태그 없음" 만 남아 모델이 무엇을 했는지 알 수 없다
                # — 발행처럼 부작용이 있는 호출에서는 글이 올라갔는지조차 판단하지 못한다(2026-09-05).
                tail = (result.stdout or "").strip()[-PARSE_FAIL_TAIL:]
                raise GenerateError(f"{e} (시도 {attempt}) || 출력 꼬리: {tail}") from e
    finally:
        sys_path.unlink(missing_ok=True)
    raise GenerateError("run_claude_cli 도달 불가 경로")


def run_claude_cli_once(*, user_msg: str, system_prompt: str | None = None, job_id: str = "adhoc",
                        model: str = DEFAULT_MODEL, timeout_seconds: int | None = None,
                        allowed_tools: tuple[str, ...] = (), cwd: str | None = None,
                        resume: str | None = None, effort: str | None = None) -> tuple[str, str]:
    """claude CLI 를 **한 번만** 호출하고 (응답 텍스트, session_id) 를 돌려준다.

    run_claude_cli 와 다른 점 두 가지다. (1) 재시도하지 않는다. (2) `--output-format json` 으로
    session_id 를 받아 **같은 대화를 이어**(`--resume`) 말할 수 있다.

    부작용이 있는 호출(브라우저 발행)이 쓴다. 그런 호출은 처음부터 다시 돌리면 중복 게시가 되므로,
    응답이 모자랄 때 재시도가 아니라 이어 말하기로 마무리시켜야 한다.
    resume 을 주면 system_prompt 는 다시 주지 않는다 — 그 대화가 이미 들고 있다."""
    timeout_seconds = TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    claude_bin = resolve_claude_bin()
    sys_path: Path | None = None
    cmd = [claude_bin, "--print", *_model_args(model, effort)]
    tag = _log_call(job_id, model, effort)
    if allowed_tools:
        cmd += ["--allowed-tools", *allowed_tools]
    if resume:
        cmd += ["--resume", resume]
    elif system_prompt is not None:
        sys_path = Path(f"/tmp/content_system_{job_id}.txt")
        sys_path.write_text(system_prompt, encoding="utf-8")
        cmd += ["--system-prompt-file", str(sys_path)]
    cmd += ["--output-format", "json"]
    run_cwd = cwd if cwd and Path(cwd).is_dir() else None
    try:
        try:
            r = subprocess.run(cmd, input=user_msg, capture_output=True, text=True,
                               timeout=timeout_seconds, cwd=run_cwd)
        except subprocess.TimeoutExpired:
            raise GenerateError(f"claude CLI timeout after {timeout_seconds}s {tag}")
        if r.returncode != 0:
            tail = ((r.stderr or "")[-300:] + " || stdout: " + (r.stdout or "")[-600:]).strip()
            if is_usage_limit(tail):
                note_usage_limit()
                raise GenerateError(f"claude CLI 사용량 한도: {tail}")
            raise GenerateError(f"claude CLI exit {r.returncode} {tag}: {tail}")
    finally:
        if sys_path is not None:
            sys_path.unlink(missing_ok=True)
    # 봉투가 깨져도 본문을 버리지 않는다 — 발행에서는 이 텍스트가 "글이 올라갔는가" 의 유일한 단서다.
    try:
        env = json.loads(r.stdout)
        text, sid = str(env.get("result") or ""), str(env.get("session_id") or "")
    except (json.JSONDecodeError, TypeError):
        text, sid = r.stdout or "", ""
    return normalize_names(text), sid


def generate(*, topic: str, sources: list[dict[str, Any]], style_samples: list[str],
             model: str | None = None, job_id: str = "adhoc") -> tuple[str, dict[str, Any]]:
    sp = build_system_prompt(style_samples)
    um = build_user_message(topic, sources)
    try:
        return run_claude_cli(system_prompt=sp, user_msg=um, parse=parse_generation, job_id=job_id,
                              model=model or model_for("blog"), effort=effort_for("blog"))
    except ContractError as e:  # 방어적: run_claude_cli 가 이미 GenerateError 로 감쌈
        raise GenerateError(str(e)) from e


def generate_youtube_post(*, topic: str, model: str | None = None,
                          job_id: str = "adhoc") -> tuple[str, dict[str, Any]]:
    sp = build_youtube_post_system_prompt()
    um = build_youtube_post_user_message(topic)
    try:
        return run_claude_cli(system_prompt=sp, user_msg=um, parse=parse_youtube_post, job_id=job_id,
                              model=model or model_for("youtube_post"), effort=effort_for("youtube_post"))
    except ContractError as e:  # 방어적: run_claude_cli 가 이미 GenerateError 로 감쌈
        raise GenerateError(str(e)) from e


def generate_reply(*, comment_text: str, topic: str, model: str | None = None,
                   job_id: str = "adhoc") -> dict:
    """댓글 하나에 대한 답글 초안 또는 스킵 판정. 짧은 호출이라 타임아웃·툴을 줄인다."""
    sp = build_reply_system_prompt()
    um = build_reply_user_message(comment_text, topic)
    return run_claude_cli(system_prompt=sp, user_msg=um, parse=parse_reply, job_id=job_id,
                          model=model or model_for("reply"), effort=effort_for("reply"), timeout_seconds=180, allowed_tools=())
