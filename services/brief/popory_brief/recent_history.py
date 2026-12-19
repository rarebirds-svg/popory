# 최근 발행 브리핑 이력을 읽어 프롬프트에 붙인다. 같은 주제가 매일 반복되는 것을 막는 장치.
"""
문제. 브리핑은 매일 새 세션으로 생성되고, 수집 윈도우가 3일(D-2~D)이라 같은 기사가 사흘 연속
후보가 된다. 모델은 전날 무엇을 썼는지 모르니 진행 중인 큰 사건(예. 네이버·두나무 기업결합 심사)을
매일 핵심 이슈 1번으로 다시 쓴다. 2026-12-10~19 네이버 브리핑 9건 중 8건이 같은 사건으로 시작했다.

대응. 발행 전에 포털 공개 API 로 같은 area 의 최근 N일 브리핑 제목·이슈 소제목을 읽어
user 메시지에 "이미 다룬 이슈" 목록과 중복 회피 규칙을 붙인다.

조회 실패(base 미설정·네트워크·4xx/5xx)는 빈 문자열로 흘린다. 이력을 못 읽었다고 브리핑이
안 나오는 것보다, 예전처럼이라도 나오는 편이 낫다.

환경변수.
    BRIEF_HISTORY_DAYS   이력으로 볼 일수 (기본 5, 0 이면 끔)
"""
from __future__ import annotations

import datetime
import os
import re

import requests

TIMEOUT_SECONDS = 5
DEFAULT_DAYS = 5
MAX_HEADINGS_PER_ITEM = 8
LIST_LIMIT = 20

_HEADING_RE = re.compile(r"^###\s+(.+?)\s*$", re.MULTILINE)
_NUM_RE = re.compile(r"^\d+\.\s*")
_KST = datetime.timezone(datetime.timedelta(hours=9))


def history_days() -> int:
    raw = os.environ.get("BRIEF_HISTORY_DAYS", "").strip()
    if not raw:
        return DEFAULT_DAYS
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_DAYS


def extract_headings(body: str) -> list[str]:
    """본문의 이슈 소제목(### ...)을 번호를 뗀 채로 돌려준다."""
    out = []
    for m in _HEADING_RE.finditer(body or ""):
        h = _NUM_RE.sub("", m.group(1)).strip()
        if h:
            out.append(h[:160])
        if len(out) >= MAX_HEADINGS_PER_ITEM:
            break
    return out


def fetch_recent(area: str, date: datetime.date, *, days: int | None = None,
                 base: str | None = None) -> list[dict]:
    """date 이전(당일 제외) days 일 안에 발행된 area 브리핑. 최신순 [{date, title, headings}].

    당일 발행본은 뺀다 — 같은 날 재생성(재시도)은 그 발행본을 덮어쓰는 것이라 비교 대상이 아니다.
    """
    days = history_days() if days is None else days
    base = base or os.environ.get("POPORY_PORTAL_API_BASE")
    if days <= 0 or not base:
        return []
    base = base.rstrip("/")
    start_of_day = int(datetime.datetime.combine(date, datetime.time(0, 0), _KST).timestamp())
    since = start_of_day - days * 86400

    try:
        resp = requests.get(f"{base}/api/published_items",
                            params={"area": area, "limit": LIST_LIMIT}, timeout=TIMEOUT_SECONDS)
        if resp.status_code >= 400:
            return []
        items = resp.json().get("items") or []
    except Exception:
        return []

    out = []
    for it in items:
        ts = it.get("published_at")
        if not isinstance(ts, int) or not (since <= ts < start_of_day):
            continue
        headings: list[str] = []
        try:
            d = requests.get(f"{base}/api/published_items/{it.get('id')}", timeout=TIMEOUT_SECONDS)
            if d.status_code < 400:
                headings = extract_headings(d.json().get("body") or "")
        except Exception:
            pass
        out.append({
            "date": datetime.datetime.fromtimestamp(ts, _KST).strftime("%Y-%m-%d"),
            "title": str(it.get("title") or "")[:200],
            "headings": headings,
        })
    out.sort(key=lambda x: x["date"], reverse=True)
    return out


def history_block(recent: list[dict]) -> str:
    """user 메시지 뒤에 붙일 중복 회피 지시. 이력이 없으면 빈 문자열."""
    if not recent:
        return ""
    lines = ["", "", "[최근 발행 브리핑 — 이미 독자에게 전달된 내용]"]
    for r in recent:
        lines.append(f"- {r['date']} 「{r['title']}」")
        for h in r["headings"]:
            lines.append(f"  - {h}")
    lines += [
        "",
        "[중복 회피 규칙 — 반드시 지킬 것]",
        "1. 위 목록의 이슈는 독자가 이미 읽었다. 그 뒤 새로 나온 사실(새 결정·의결·처분·판결·일정 확정·"
        "공식 수치·당사자 공식 입장)이 없으면 '오늘의 핵심 이슈'로 다시 쓰지 않는다.",
        "2. 진행 중 이슈에 새 진전이 있으면 제목 앞에 [후속]을 붙이고, 무엇이 새로 바뀌었는지만 쓴다. "
        "이미 쓴 배경·경과 설명은 1문장 이하로 줄인다. [후속] 이슈는 핵심 이슈 중 최대 1건, 1번 자리에 두지 않는다.",
        "3. 새 진전이 없는 진행 중 이슈는 '추가 모니터링 이슈'에 한 줄 현황(다음 일정)으로만 남기거나 생략한다.",
        "4. 핵심 이슈의 과반은 위 목록에 없던 새 주제여야 한다. 후보가 모자라면 같은 기사를 다시 쓰지 말고 "
        "매뉴얼의 Tier 2 소스와 다른 주제 카테고리까지 넓혀 검색한다.",
        "5. 그래도 새 이슈가 부족하면 억지로 채우지 말고 본문에 '신규 이슈 부족'을 명시한다.",
        "6. meta_json 의 title 은 가능하면 오늘 새로 다루는 이슈로 시작해, 위 목록의 제목들과 첫 키워드가 겹치지 않게 한다.",
    ]
    return "\n".join(lines)
