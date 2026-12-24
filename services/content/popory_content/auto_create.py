# 매일 주제 1건을 골라 플랫폼 묶음 잡을 큐잉하는 스케줄러.
# 순서: ① 포털 [예약 컨텐츠]에 오늘(KST) 날짜로 잡힌 예약 → ② 자가발전 루프(evolve, 켰을 때만)가 고른 책
#       → ③ recommend 대기열(다른 날 예약분 제외).
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from popory_content import evolve
from popory_content.generate import GenerateError
from popory_content.jwt_signer import KeyMaterial, sign_for_portal
from popory_content.portal_client import PortalClient, PortalError
from popory_content.log import append_log
from popory_content.recommend_weekly import generate_items
from popory_content.names import normalize_names

LOGS_DIR = Path(__file__).resolve().parent.parent / "logs"
AREA = "content-worker"


def _client() -> PortalClient:
    key_file = os.environ["POPORY_CONTENT_KEY_FILE"]
    base = os.environ["POPORY_PORTAL_API_BASE"]
    material = KeyMaterial.load(Path(key_file))
    return PortalClient(
        base_url=base,
        token_provider=lambda: sign_for_portal(material, area=AREA, ttl_seconds=300),
    )


# 대기열에서 한 번에 훑어볼 추천 건수. 1건만 가져오면 맨 앞이 저자 없는 행일 때
# 저자 없는 제목으로 굳어버려서, 앞쪽 몇 건 중 저자가 있는 행을 고를 여지를 둔다.
PENDING_SCAN = int(os.environ.get("POPORY_PENDING_SCAN", "20"))


CATEGORY_SLUG = "book-review"
DEFAULT_PLATFORMS = ["naver-blog", "youtube", "shorts", "youtube-post"]
KST = ZoneInfo("Asia/Seoul")


def today_kst() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d")


def _due_schedules(client: PortalClient, owner_sub: str, date: str) -> list[dict]:
    """포털 [예약 컨텐츠]에 그날로 잡힌 planned 예약(등록순)."""
    data = client.get(f"/api/content/schedules/service-due?owner_sub={owner_sub}&category_slug={CATEGORY_SLUG}&date={date}")
    return data.get("schedules", []) or []


def split_title_author(raw: str) -> tuple[str, str | None]:
    """예약 제목 '제목 - 저자' 를 나눈다(마지막 ' - ' 기준, 추천 파서와 같은 규칙)."""
    t = (raw or "").strip()
    idx = t.rfind(" - ")
    if idx == -1:
        return t, None
    return t[:idx].strip(), (t[idx + 3:].strip() or None)


def _pending(client: PortalClient, owner_sub: str) -> list[dict]:
    """대기 중인 추천을 오래된 순으로 조회한다(포털의 [추천 컨텐츠] 목록 그대로)."""
    data = client.get(f"/api/content/recommendations/service?owner_sub={owner_sub}&limit={PENDING_SCAN}")
    return data.get("recommendations", [])


def choose(recs: list[dict]) -> dict:
    """대기열에서 오늘 만들 1건을 고른다. 순서는 오래된 순을 지키되, 저자가 있는 행을
    먼저 집는다 — 제목에 저자를 붙이는 게 목적이라 저자 없는 행을 굳이 먼저 소진할 이유가 없다.
    전부 저자가 없으면 원래대로 맨 앞을 쓴다."""
    for r in recs:
        if (r.get("author") or "").strip():
            return r
    return recs[0]


def _recommend_now(client: PortalClient, owner_sub: str) -> dict:
    """주간 잡과 같은 프롬프트·중복 방지로 즉석 추천을 만들어 대기열에 넣는다.
    known-titles 조회가 실패하면 중복 추천 위험이 있으므로 폴백 자체를 실패시킨다."""
    known = client.get(f"/api/content/recommendations/known-titles?owner_sub={owner_sub}").get("titles", [])
    items = generate_items(known)
    return client.post("/api/content/recommendations/service-bulk", json={
        "owner_sub": owner_sub,
        "items": items,
        "category_slug": CATEGORY_SLUG,
    })


def topic_with_author(title: str, author: str | None) -> str:
    """주제 제목에 저자를 붙여 '제목 - 저자' 로 만든다.

    레포 전체가 이 표기를 전제한다 — backfill_comments._parse_topic 이 " - " 로 저자를
    떼어 구매 링크 댓글을 만들고, topics 라우트도 같은 방식으로 추천 행을 매칭한다.
    저자 없이 제목만 남으면 목록에서 어떤 책인지 구분이 안 되고(동명 제목),
    구매 링크 검색어도 저자 없이 나가 정확도가 떨어진다.
    이미 그 저자가 붙어 있으면 그대로 둔다(중복 방지)."""
    t = (title or "").strip()
    a = (author or "").strip()
    if not a or t.endswith(f" - {a}"):
        return t
    return f"{t} - {a}"


def _evolve_plan(client: PortalClient, owner_sub: str, reserved: "str | None") -> dict | None:
    """자가발전 루프의 오늘 계획. 꺼져 있거나 실패하면 None — 그날 제작은 예전 경로로 이어진다."""
    if not evolve.ENABLED:
        return None
    try:
        return evolve.daily(client, owner_sub, reserved, [] if reserved else _pending(client, owner_sub))
    except Exception as e:  # noqa: BLE001
        append_log(LOGS_DIR, {"cli": "evolve", "status": "daily_failed", "error": str(e)[:300]})
        return None


def _create_planned(client: PortalClient, owner_sub: str, plan: dict) -> bool:
    """루프가 고른 책으로 주제를 등록한다."""
    body = {"owner_sub": owner_sub, "topic": plan["topic"], "author": plan["author"], "category_slug": CATEGORY_SLUG,
            "platforms": [{"platform": p} for p in DEFAULT_PLATFORMS]}
    if plan.get("recommendation_id"):
        body["recommendation_id"] = plan["recommendation_id"]
    try:
        out = client.post("/api/content/topics/service-create", json=body)
    except PortalError as e:
        append_log(LOGS_DIR, {"cli": "auto_create", "status": "create_fail", "source": "evolve",
                              "topic": plan["topic"], "error": str(e)})
        return False
    append_log(LOGS_DIR, {"cli": "auto_create", "status": "ok", "source": "evolve", "topic": plan["topic"],
                          "topic_id": out.get("topic_id"), "job_ids": out.get("job_ids")})
    return True


def run() -> int:
    owner_sub = os.environ.get("POPORY_RECOMMEND_OWNER")
    if not owner_sub:
        append_log(LOGS_DIR, {"cli": "auto_create", "status": "no_owner"})
        return 0
    try:
        client = _client()
    except (KeyError, PortalError) as e:
        append_log(LOGS_DIR, {"cli": "auto_create", "status": "init_fail", "error": str(e)})
        return 2

    # ① 오늘 날짜 예약이 있으면 그걸 만든다(사용자가 달력에 잡아 둔 순서가 대기열보다 우선).
    date = today_kst()
    try:
        due = _due_schedules(client, owner_sub, date)
    except PortalError as e:
        # 예약 조회 실패로 하루를 통째로 거르지는 않는다 — 기록만 남기고 대기열로 진행.
        append_log(LOGS_DIR, {"cli": "auto_create", "status": "schedule_fetch_fail", "date": date, "error": str(e)})
        due = []
    if due:
        sch = due[0]
        raw_title, raw_author = split_title_author(sch["title"])
        title = normalize_names(raw_title)
        author = normalize_names(raw_author or "") or None
        topic = topic_with_author(title, author)
        _evolve_plan(client, owner_sub, topic)   # 책은 사용자가 정한 그대로, 이야기 각도·훅만 루프가 정한다
        platforms = [p for p in (sch.get("platforms") or []) if p] or DEFAULT_PLATFORMS
        try:
            out = client.post("/api/content/topics/service-create", json={
                "owner_sub": owner_sub,
                "topic": topic,
                "author": author,
                "category_slug": CATEGORY_SLUG,
                "platforms": [{"platform": p} for p in platforms],
                "schedule_id": sch["id"],
            })
        except PortalError as e:
            append_log(LOGS_DIR, {"cli": "auto_create", "status": "create_fail", "source": "schedule",
                                  "schedule_id": sch["id"], "topic": topic, "error": str(e)})
            return 0
        append_log(LOGS_DIR, {"cli": "auto_create", "status": "ok", "source": "schedule", "date": date,
                              "schedule_id": sch["id"], "topic": topic, "platforms": platforms,
                              "topic_id": out.get("topic_id"), "job_ids": out.get("job_ids"),
                              "more_due": len(due) - 1})
        return 0

    # ② 자가발전 루프가 고른 책(켜져 있을 때만). 못 골랐거나 등록에 실패하면 아래 대기열로.
    plan = _evolve_plan(client, owner_sub, None)
    if plan and plan.get("topic") and _create_planned(client, owner_sub, plan):
        return 0

    # ③ 예약이 없으면 기존대로 추천 대기열(포털이 다른 날 예약분은 빼고 준다).
    try:
        recs = _pending(client, owner_sub)
    except PortalError as e:
        append_log(LOGS_DIR, {"cli": "auto_create", "status": "fetch_fail", "error": str(e)})
        return 3

    # 대기열이 비면 그 자리에서 추천을 만들어 큐에 넣고, 다시 조회해 기존 경로로 진행한다
    # (used 표시·중복 처리 같은 상태 전이를 그대로 태우기 위함).
    if not recs:
        try:
            out = _recommend_now(client, owner_sub)
            append_log(LOGS_DIR, {"cli": "auto_create", "status": "fallback_recommended",
                                  "added": out.get("added"), "skipped": out.get("skipped")})
            recs = _pending(client, owner_sub)
        except (PortalError, GenerateError) as e:
            append_log(LOGS_DIR, {"cli": "auto_create", "status": "fallback_fail", "error": str(e)[:300]})
            return 4
        if not recs:
            append_log(LOGS_DIR, {"cli": "auto_create", "status": "fallback_fail",
                                  "error": "추천 생성 후에도 대기열이 비어 있습니다 (전량 중복)"})
            return 4
    rec = choose(recs)
    # 이 시점의 추천은 포털에 이미 저장된 행이라 claude CLI 를 다시 거치지 않는다. 교정
    # 이전에 쌓인 표기가 그대로 주제·저자로 굳는 걸 막으려 등록 직전에 한 번 더 통과시킨다.
    title = normalize_names(rec["title"])
    author = normalize_names(rec.get("author") or "") or None
    topic = topic_with_author(title, author)
    if plan:
        evolve.remember({k: v for k, v in plan.items() if k not in ("person", "event", "why", "sources")}, topic)
    try:
        out = client.post("/api/content/topics/service-create", json={
            "owner_sub": owner_sub,
            "topic": topic,
            "author": author,
            "category_slug": CATEGORY_SLUG,
            "platforms": [{"platform": p} for p in DEFAULT_PLATFORMS],
            "recommendation_id": rec["id"],
        })
    except PortalError as e:
        append_log(LOGS_DIR, {"cli": "auto_create", "status": "create_fail", "topic": topic, "error": str(e)})
        return 0
    # 어떤 추천에서 골랐는지 남긴다 — 저자 누락은 추천 행 자체의 문제이므로 로그에서 바로 갈린다.
    append_log(LOGS_DIR, {"cli": "auto_create", "status": "ok", "topic": topic,
                          "recommendation_id": rec["id"], "author": author or "",
                          "topic_id": out.get("topic_id"), "job_ids": out.get("job_ids")})
    return 0


if __name__ == "__main__":
    sys.exit(run())
