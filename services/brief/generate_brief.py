# 카테고리별 브리핑 본문·메타 생성. 공급자는 모델 id 로 갈린다 — claude CLI(Max 구독) 또는 Gemini API.
"""
사용법.
    python generate_brief.py --category {slug} [--date YYYY-MM-DD] [--model claude-sonnet-4-6]

성공 시 stdout JSON 한 줄.
    {"status":"ok","category":"...","date":"...","body_file":"...","meta_file":"..."}

실패 시 비제로 exit code (2/4/5). 장시간 사용량 한도는 exit 6 + stdout `__BRIEF_LIMIT_RESET__=<epoch>`.

요구사항.
    /opt/homebrew/bin/claude (Claude Code CLI). Claude Max OAuth는 keychain에서 자동 로드.
    services/brief/categories/{slug}/SKILL.md 존재.
"""
import argparse
import datetime
import json
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path

from popory_brief.categories import load_category
from popory_brief.log import append_log, safe_error, KST
from popory_brief import limit_detect
from popory_brief import gemini_client
from popory_brief import link_check
from popory_brief import recent_history
from popory_brief.claude_bin import find_claude_bin
from popory_brief.fallback import fallback_model, fallback_skip_reason, restore_gemini_contract
from popory_brief.response import ResponseFormatError, parse_response
from popory_brief.llm_model import claude_model_args, resolve_settings
from popory_brief.seo_rules import seo_rules
from popory_brief.seo_title import normalize_title

LOGS_DIR = Path(__file__).resolve().parent / "logs"
# claude CLI 경로. BRIEF_CLAUDE_BIN 환경변수로 오버라이드 가능(E2E 테스트용 스텁 주입).
CLAUDE_BIN = find_claude_bin()
DEFAULT_MODEL = "claude-sonnet-4-6"
# 어드민 LLM 모델 설정의 기능키. 카테고리·커스텀 주제 모두 같은 "이슈 생성" 이다.
LLM_FEATURE = "brief_issue"
# 어드민의 brief_issue 노력. main 에서 채운다. None 이면 --effort 를 넘기지 않는다.
EFFORT: str | None = None
TIMEOUT_SECONDS = 1800


def _fail(status: str, category: str, date_str: str, error: str, exit_code: int) -> None:
    """실패를 한 줄 로그로 남기고 규약 exit code 로 끝낸다 (README §4)."""
    append_log(LOGS_DIR, {"cli": "generate_brief", "status": status,
                          "category": category, "date": date_str, "error": error[:200]})
    sys.exit(exit_code)


def _run_claude(*, model: str, system_text: str, user_msg: str,
                category: str, date_str: str, backoff: list[int]) -> str:
    """claude CLI(비대화형)로 본문 텍스트를 받아온다. 검색은 CLI 내장 WebSearch 가 한다."""
    sys_prompt_path = Path(f"/tmp/brief_system_{category}_{date_str}.txt")
    sys_prompt_path.write_text(system_text, encoding="utf-8")
    cmd = [
        CLAUDE_BIN,
        "--print",
        *claude_model_args(model, EFFORT),
        "--allowed-tools", "WebSearch", "WebFetch",
        "--system-prompt-file", str(sys_prompt_path),
        "--output-format", "text",
    ]

    # Claude Max 사용량 한도(5시간 윈도우)는 stdout 에 메시지를 남기고 exit 1 로 끝난다.
    attempt = 0
    try:
        while True:
            try:
                result = subprocess.run(
                    cmd,
                    input=user_msg,
                    capture_output=True,
                    text=True,
                    timeout=TIMEOUT_SECONDS,
                )
            except subprocess.TimeoutExpired:
                print(f"error: claude CLI timeout after {TIMEOUT_SECONDS}s", file=sys.stderr)
                _fail("claude_fail", category, date_str,
                      f"claude CLI timeout after {TIMEOUT_SECONDS}s", 5)

            if result.returncode == 0:
                return result.stdout

            combined = result.stdout + result.stderr
            is_limit = limit_detect.is_limit_message(combined)
            is_overload = limit_detect.is_overload_message(combined)
            print(f"error: claude CLI exit {result.returncode} (attempt {attempt + 1}, limit={is_limit}, overload={is_overload})", file=sys.stderr)
            print(f"--- stdout (last 800 chars) ---\n{result.stdout[-800:]}", file=sys.stderr)
            print(f"--- stderr (last 800 chars) ---\n{result.stderr[-800:]}", file=sys.stderr)

            # 한도(5시간 윈도우)와 일시 과부하(529) 모두 백오프 재시도로 흡수한다.
            if (is_limit or is_overload) and attempt < len(backoff):
                wait = backoff[attempt]
                reason = "usage limit" if is_limit else "API 과부하(529)"
                print(f"--- {reason} 감지 — {wait}s 대기 후 재시도 ---", file=sys.stderr)
                time.sleep(wait)
                attempt += 1
                continue
            if is_limit:
                # 백오프로 못 흡수한 장시간 한도. reset epoch 를 stdout 에 알리고 exit 6.
                reset_epoch = limit_detect.reset_epoch_or_fallback(combined, datetime.datetime.now(KST))
                print(f"__BRIEF_LIMIT_RESET__={reset_epoch}")
                append_log(LOGS_DIR, {"cli": "generate_brief", "status": "limit_fail",
                                      "category": category, "date": date_str,
                                      "reset_epoch": reset_epoch,
                                      "error": "claude 사용량 한도 — retry 잡 대기"})
                sys.exit(6)
            # claude CLI 원본 출력은 남기지 않는다 (인증 메시지가 섞일 수 있다). 요약만 기록.
            _fail("claude_fail", category, date_str,
                  f"claude CLI exit {result.returncode} (limit={is_limit}, overload={is_overload})", 5)
    finally:
        sys_prompt_path.unlink(missing_ok=True)


def _gemini_fail_record(category: str, date_str: str, e: "gemini_client.GeminiError",
                        fallback: str | None, fallback_skipped: str = "") -> dict:
    """Gemini 실패 로그 1줄. 빈 응답이면 원인을 가릴 응답 메타(diag)를 같이 남긴다."""
    record = {"cli": "generate_brief", "status": "gemini_fail",
              "category": category, "date": date_str,
              "exit_code": e.exit_code, "error": str(e)[:200]}
    if e.diag:
        record["diag"] = e.diag
    if fallback:
        # 대체를 "시도" 했다는 표시. 대체로 발행까지 됐는지는 ok 레코드의 fallback 으로 가른다.
        record["fallback"] = fallback
    if fallback_skipped:
        # 대체가 있어야 할 자리에서 못 한 이유(claude CLI 없음 등). 헬스체크가 알림에 싣는다.
        record["fallback_skipped"] = fallback_skipped
    return record


def _parse_or_exit(text: str, provider: str, category: str, date_str: str,
                   on_fail=None) -> tuple[str, dict]:
    """응답에서 (body, meta) 를 꺼낸다. 형식이 깨졌으면 parse_fail 을 남기고 exit 4.

    on_fail 은 exit 직전에 부른다 — 대체 경로가 원래 Gemini 실패의 복구 규약을 되살리는 자리."""
    try:
        return parse_response(text)
    except ResponseFormatError as e:
        print(f"error: {provider} {e}", file=sys.stderr)
        print("--- response tail ---\n" + e.detail, file=sys.stderr)
        append_log(LOGS_DIR, {"cli": "generate_brief", "status": "parse_fail",
                              "category": category, "date": date_str,
                              "error": f"{provider} {e}"[:200]})
        if on_fail:
            on_fail()
        sys.exit(4)


_FORMAT_RETRY_NOTE = (
    "\n\n[재시도 안내] 직전 실행이 태그 없는 중간 보고로 끝나 발행되지 못했습니다. "
    "확인하지 못한 링크는 쓰지 말고, 확인된 기사만으로 완성본을 쓰세요. "
    "응답은 반드시 <body_markdown>...</body_markdown> 과 <meta_json>...</meta_json> 두 태그로 끝내야 합니다."
)


def _claude_with_format_retry(*, model: str, system_text: str, user_msg: str,
                              category: str, date_str: str, backoff: list[int]) -> tuple[str, dict]:
    """claude 응답이 태그 없이 끝나면 새 세션으로 다시 쓴다(BRIEF_FORMAT_RETRIES, 기본 1회).

    2026-12-19 PICK 5: 모델이 링크 확인 실패를 이유로 "새 세션에서 다시 실행해 달라" 는 중간 보고만
    남겨 parse_fail(exit 4)로 그날 유실됐다. exit 4 는 retry 잡 대상이 아니라 여기서 흡수한다.
    마지막 시도까지 형식이 깨지면 예전처럼 parse_fail + exit 4."""
    retries = max(0, int(os.environ.get("BRIEF_FORMAT_RETRIES", "1") or 0))
    for attempt in range(retries + 1):
        msg = user_msg if attempt == 0 else user_msg + _FORMAT_RETRY_NOTE
        text = _run_claude(model=model, system_text=system_text, user_msg=msg,
                           category=category, date_str=date_str, backoff=backoff)
        if attempt == retries:
            return _parse_or_exit(text, "claude", category, date_str)
        try:
            return parse_response(text)
        except ResponseFormatError as e:
            print(f"error: claude {e} (attempt {attempt + 1}) — 새 세션으로 재시도", file=sys.stderr)
            print("--- response tail ---\n" + e.detail, file=sys.stderr)
            append_log(LOGS_DIR, {"cli": "generate_brief", "status": "parse_retry",
                                  "category": category, "date": date_str,
                                  "attempt": attempt + 1, "error": f"claude {e}"[:200]})
    raise AssertionError("unreachable")


def _run_gemini(*, model: str, system_text: str, user_msg: str,
                category: str, date_str: str, backoff: list[int],
                claude_prompts=None) -> tuple[str, dict, str | None]:
    """Gemini API 로 (body, meta, 대체 모델|None) 을 받아온다. 검색은 서버측 Google Search grounding.

    호출이 재시도까지 실패하거나 응답 형식이 깨지면 claude CLI 로 한 번 더 쓴다(claude_prompts 는
    그 경로용 (system, user)). 대체가 어떤 식으로 실패하든(비정상 종료·형식 불량·예외) 복구 경로가
    남는 쪽 규약으로 끝낸다 — 쿼터는 exit 6(retry 잡 대기), 키·결제는 인증 마커(즉시 알림)."""
    try:
        text = gemini_client.generate_with_retry(
            system_prompt=system_text, user_msg=user_msg,
            model=model, timeout_seconds=TIMEOUT_SECONDS, backoff=backoff)
    except gemini_client.GeminiError as e:
        err = e
    else:
        try:
            body, meta = parse_response(text)
            return body, meta, None
        except ResponseFormatError as e:
            # 본문이 잘렸거나 태그를 빠뜨린 응답. 예전엔 parse_fail 로 그날 유실됐다.
            print(f"error: Gemini {e}", file=sys.stderr)
            print("--- response tail ---\n" + e.detail, file=sys.stderr)
            err = gemini_client.GeminiError(f"Gemini 응답 형식 오류 — {e}", exit_code=4)

    fallback = fallback_model(CLAUDE_BIN) if claude_prompts else None
    if fallback is None:
        skipped = fallback_skip_reason(CLAUDE_BIN) if claude_prompts else ""
        if skipped:
            print(f"--- Gemini 실패(exit {err.exit_code}) — claude 대체 불가: {skipped} ---", file=sys.stderr)
        _exit_gemini(err, category, date_str, skipped)

    append_log(LOGS_DIR, _gemini_fail_record(category, date_str, err, fallback))
    print(f"--- Gemini 실패(exit {err.exit_code}) — {fallback} 로 대체 생성 ---", file=sys.stderr)
    fb_system, fb_user = claude_prompts
    try:
        text = _run_claude(model=fallback, system_text=fb_system, user_msg=fb_user,
                           category=category, date_str=date_str, backoff=backoff)
    except SystemExit as fb_exit:
        # claude 쪽 실패는 _run_claude 가 이미 기록했다.
        restore_gemini_contract(err, fb_exit.code if isinstance(fb_exit.code, int) else 1)
        raise
    except Exception as ex:   # noqa: BLE001 — 예상 못 한 예외도 Gemini 복구 규약은 지킨다.
        traceback.print_exc()
        append_log(LOGS_DIR, {"cli": "generate_brief", "status": "claude_fail",
                              "category": category, "date": date_str,
                              "error": f"대체 생성 예외 — {safe_error(ex)}"[:200]})
        restore_gemini_contract(err, 5)
        sys.exit(5)
    body, meta = _parse_or_exit(text, "claude", category, date_str,
                                on_fail=lambda: restore_gemini_contract(err, 4))
    return body, meta, fallback


def _exit_gemini(e: "gemini_client.GeminiError", category: str, date_str: str,
                 fallback_skipped: str = "") -> None:
    """대체 없이 Gemini 실패를 규약 exit code 로 끝낸다."""
    if e.is_limit:
        # 쿼터는 claude 한도와 같은 규약으로 넘긴다 — retry 잡이 그대로 복구한다.
        reset_epoch = e.reset_epoch or int(datetime.datetime.now(KST).timestamp())
        print(f"__BRIEF_LIMIT_RESET__={reset_epoch}")
        record = {"cli": "generate_brief", "status": "limit_fail",
                  "category": category, "date": date_str,
                  "reset_epoch": reset_epoch, "error": str(e)[:200]}
        if fallback_skipped:
            record["fallback_skipped"] = fallback_skipped
        append_log(LOGS_DIR, record)
        sys.exit(6)
    # 인증 실패는 사람이 키를 고쳐야 풀린다 — run_daily.sh 가 즉시 알림을 걸도록 마커를 남긴다.
    if e.exit_code == 3:
        print("__BRIEF_AUTH_FAIL__=gemini")
    append_log(LOGS_DIR, _gemini_fail_record(category, date_str, e, None, fallback_skipped))
    sys.exit(e.exit_code)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--category", required=True, help="categories/{slug}/SKILL.md 의 slug")
    p.add_argument("--date", default=None, help="기준 KST 일자 (YYYY-MM-DD). 생략 시 오늘")
    p.add_argument("--model", default=None,
                   help="생략 시 어드민(/admin/llm-models)의 brief_issue 설정, 그것도 없으면 기본 모델")
    args = p.parse_args()

    # 명시한 --model > 어드민 설정 > 코드 기본값. 조회 실패는 기본값으로 흘린다.
    # 공급자는 모델 id 로 갈린다 — Gemini 는 API 키로, claude 는 로컬 CLI 로 돈다.
    # 노력은 어드민 설정만 따른다(--model 을 명시해도 노력은 어드민 값). claude 호출에만 붙는다.
    global EFFORT
    configured_model, EFFORT = resolve_settings(LLM_FEATURE, DEFAULT_MODEL)
    model = args.model or configured_model
    print(f"[brief] model={model} effort={EFFORT or 'default'}", file=sys.stderr, flush=True)
    use_gemini = gemini_client.is_gemini_model(model)

    # claude 경로에서만 CLI 존재를 따진다. Gemini 경로는 CLI 가 없는 머신에서도 돌아야 한다.
    if not use_gemini and not Path(CLAUDE_BIN).exists():
        print(f"error: claude CLI not found at {CLAUDE_BIN}", file=sys.stderr)
        append_log(LOGS_DIR, {"cli": "generate_brief", "status": "init_fail",
                              "category": args.category,
                              "error": f"claude CLI not found at {CLAUDE_BIN}"[:200]})
        sys.exit(2)

    try:
        category = load_category(args.category)
    except KeyError as e:
        print(f"error: {e}", file=sys.stderr)
        append_log(LOGS_DIR, {"cli": "generate_brief", "status": "init_fail",
                              "category": args.category, "error": str(e)[:200]})
        sys.exit(2)

    now = datetime.datetime.now(KST)
    # run_daily 는 날짜를 항상 --date 로 고정해 넘긴다. 그 날짜가 오늘이면 예전(인자 없음)처럼
    # 실행 시각을 쓴다 — 0시로 두면 published_at 과 프롬프트의 "지금" 이 0시로 바뀐다.
    if args.date and args.date != now.strftime("%Y-%m-%d"):
        date_obj = datetime.datetime.strptime(args.date, "%Y-%m-%d").replace(tzinfo=KST)
    else:
        date_obj = now
    date_str = date_obj.strftime("%Y-%m-%d")
    now_str = date_obj.strftime("%Y-%m-%d %H:%M")
    # 지난 날짜(자정을 넘긴 한도 재시도)는 그날이 다 지난 시점으로 알린다. 0시로 알리면
    # 모델이 "오늘 기사는 아직 없다" 고 보고 전일 기사로 채운다.
    if date_obj.date() < now.date():
        now_str = f"{date_str} 23:59"
    published_at = int(date_obj.timestamp())

    # 카테고리 매뉴얼 + 공통 SEO 규칙(제목 형식·소제목·키워드 배치·표). 규칙은 한 곳(seo_rules.py)에만 둔다.
    base_system = category.system_prompt + seo_rules(category, date_obj.date())

    # 최근 발행 이력. 매일 새 세션이라 모델이 전날 쓴 내용을 몰라 같은 주제를 반복한다
    # (popory_brief/recent_history.py). 조회 실패는 빈 블록으로 흘린다.
    recent = recent_history.fetch_recent(category.area, date_obj.date())
    history_text = recent_history.history_block(recent)

    def prompts(gemini: bool) -> tuple[str, str]:
        # 검색 지시는 공급자마다 다르게 적는다. claude 는 WebSearch 라는 도구를 실제로 들고 있고,
        # Gemini 는 도구 이름 대신 서버측 Google Search grounding 이 붙는다. Gemini 대체 실패 시
        # claude 로 다시 쓰므로 두 벌을 모두 만들 수 있어야 한다.
        system_text = gemini_client.adapt_system_prompt(base_system) if gemini else base_system
        search_hint = "웹 검색(Google Search)으로" if gemini else "WebSearch 도구로"
        user_msg = (
            f"지금은 {now_str} (KST)입니다. 시스템 매뉴얼의 절차를 따라 오늘({date_str})의 {category.name} 이슈 브리핑을 작성하세요. "
            f"{search_hint} 그날 발행된 보도자료·뉴스를 적극 수집한 뒤, "
            f"마지막 응답에 <body_markdown>...</body_markdown> 과 <meta_json>...</meta_json> 두 태그를 정확히 포함하세요. "
            f"이 작업은 사람이 지켜보지 않는 자동 실행입니다. 링크를 열어 확인하지 못한 기사는 빼거나 다른 기사로 바꾸고, "
            f"중간에 멈추거나 다음 조치를 제안하는 메시지로 끝내지 말고 반드시 두 태그를 갖춘 완성본으로 끝내세요. "
            f"meta_json의 published_at은 {published_at}을 그대로 사용하세요."
        ) + history_text
        return system_text, user_msg

    # 한도·과부하는 백오프 재시도로 흡수하고, 흡수 못 한 장시간 한도는 exit 6 + reset epoch 로
    # 알려 retry 잡이 복구한다. BRIEF_BACKOFF_SECONDS(csv)로 오버라이드(E2E 테스트는 "0").
    # 모듈 로드 시점이 아니라 여기서 읽는다 — 테스트가 env 를 나중에 주입한다.
    backoff = [int(s) for s in os.environ.get("BRIEF_BACKOFF_SECONDS", "60,180").split(",") if s.strip()]

    system_text, user_msg = prompts(use_gemini)
    fallback_used = None
    if use_gemini:
        body, meta, fallback_used = _run_gemini(
            model=model, system_text=system_text, user_msg=user_msg,
            category=category.slug, date_str=date_str, backoff=backoff,
            claude_prompts=prompts(False))
    else:
        body, meta = _claude_with_format_retry(model=model, system_text=system_text,
                                               user_msg=user_msg, category=category.slug,
                                               date_str=date_str, backoff=backoff)

    # 제목 안전망. LLM 이 옛 말머리(`[부동산 주간 이슈 브리핑] 2026-09-05`)를 붙이면 검색 키워드가
    # 제목 앞단에서 밀려난다. 앞의 말머리·날짜를 걷어내고 `| 9월 1주차 부동산 브리핑` 꼬리를 붙인다.
    # 키워드가 아예 없는 제목은 옛 형식(subject)으로 돌려 사람이 알아보게 한다.
    raw_title = str(meta.get("title") or "")
    meta["title"] = normalize_title(raw_title, suffix=category.title_suffix(date_obj.date()),
                                    fallback=category.subject(date_str))
    if meta["title"] != raw_title:
        append_log(LOGS_DIR, {"cli": "generate_brief", "status": "title_normalized",
                              "category": category.slug, "date": date_str,
                              "from": raw_title[:120], "to": meta["title"][:120]})

    # 인용 링크 점검. grounding 은 URL 을 지어낼 수 있어 실측이 유일한 방어다(README §4-1).
    # 기본 warn — 로그만 남기고 진행한다. strict 로 올리면 죽은 링크가 있을 때 발행하지 않는다.
    # Gemini 가 적은 구글 경유 주소를 기사 주소로 먼저 푼다 — 독자에게 기사 링크가 나가고,
    # 링크 점검도 기사 주소를 직접 본다.
    body, resolved, unresolved = link_check.resolve_grounding_redirects(body)
    if resolved or unresolved:
        append_log(LOGS_DIR, {"cli": "generate_brief", "status": "grounding_resolved",
                              "category": category.slug, "date": date_str,
                              "resolved": resolved, "unresolved": len(unresolved)})

    lc_mode = link_check.mode()
    if lc_mode != "off":
        dead = link_check.dead_links(body)
        if dead:
            detail = ", ".join(f"{u} ({c})" for u, c in dead[:5])
            print(f"warning: 열리지 않는 인용 링크 {len(dead)}건 — {detail}", file=sys.stderr)
            stripped = 0
            if lc_mode == "degrade":
                # 링크 표기만 벗기고 매체·제목·날짜는 남긴다. 발행은 계속한다.
                body, stripped = link_check.strip_dead_links(body, [u for u, _ in dead])
                print(f"--- 죽은 링크 {stripped}건을 텍스트 인용으로 강등 ---", file=sys.stderr)
            status = {"strict": "link_fail", "degrade": "link_degraded"}.get(lc_mode, "link_warn")
            record = {
                "cli": "generate_brief", "status": status,
                "category": category.slug, "date": date_str,
                "dead_count": len(dead), "dead": [u for u, _ in dead][:10],
                "error": detail[:200],
            }
            if lc_mode == "degrade":
                record["stripped"] = stripped
            append_log(LOGS_DIR, record)
            if lc_mode == "strict":
                sys.exit(4)

    body_path = Path(f"/tmp/brief_{category.slug}_{date_str}.md")
    meta_path = Path(f"/tmp/brief_{category.slug}_{date_str}.meta.json")
    body_path.write_text(body, encoding="utf-8")
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    ok_record = {
        "cli": "generate_brief", "status": "ok",
        "category": category.slug, "date": date_str,
        "body_chars": len(body), "title": meta.get("title"),
        # 중복 회피에 쓴 최근 발행 이력 건수. 0 이면 이력 조회가 안 된 것(반복 위험).
        "history_items": len(recent),
    }
    if fallback_used:
        # 헬스체크가 "Claude 대체 발행" 을 이 필드로 가른다 — 대체 "시도" 가 아니라 "성공" 기준.
        ok_record["fallback"] = fallback_used
    append_log(LOGS_DIR, ok_record)

    print(json.dumps({
        "status": "ok",
        "category": category.slug,
        "date": date_str,
        "body_file": str(body_path),
        "meta_file": str(meta_path),
    }, ensure_ascii=False))


def run() -> None:
    """엔트리포인트. 비처리 예외도 로그로 남긴 뒤 그대로 다시 raise 한다 (traceback·exit code 유지)."""
    try:
        main()
    except Exception as e:   # SystemExit 은 Exception 이 아니라 여기 안 걸린다 (명시적 실패 경로 이중 기록 방지).
        append_log(LOGS_DIR, {"cli": "generate_brief", "status": "unexpected_fail",
                              "error": safe_error(e)})
        raise


if __name__ == "__main__":
    run()
