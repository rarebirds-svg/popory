# 최근 발행 이력 조회·프롬프트 블록. 네트워크는 requests.get 을 바꿔 끼워 흉내 낸다.
import datetime

from popory_brief import recent_history as rh

KST = datetime.timezone(datetime.timedelta(hours=9))


def _ts(y, m, d, h=9):
    return int(datetime.datetime(y, m, d, h, 0, tzinfo=KST).timestamp())


class _Resp:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status

    def json(self):
        return self._data


BODY = """도입.

## ■ 오늘의 핵심 이슈

### 1. [공정위][플랫폼 규제] 네이버·두나무 기업결합 결론 불발 — 추가 심의
- 내용

### 2. [개인정보위][개인정보] 과징금 감경 종합대책 — 최대 40%

## ▶ 추가 모니터링 이슈

### 디지털자산기본법 토론회
"""


def _fake_get(items, bodies):
    def get(url, params=None, timeout=None):
        if url.endswith("/api/published_items"):
            assert params["area"] == "brief-naver"
            return _Resp({"items": items})
        return _Resp({"body": bodies[url.rsplit("/", 1)[1]]})
    return get


def test_extract_headings_strips_numbers():
    assert rh.extract_headings(BODY) == [
        "[공정위][플랫폼 규제] 네이버·두나무 기업결합 결론 불발 — 추가 심의",
        "[개인정보위][개인정보] 과징금 감경 종합대책 — 최대 40%",
        "디지털자산기본법 토론회",
    ]


def test_fetch_recent_filters_window_and_excludes_today(monkeypatch):
    items = [
        {"id": "today", "title": "오늘", "published_at": _ts(2026, 12, 19)},
        {"id": "d1", "title": "어제", "published_at": _ts(2026, 12, 18)},
        {"id": "d5", "title": "닷새전", "published_at": _ts(2026, 12, 14)},
        {"id": "old", "title": "옛날", "published_at": _ts(2026, 12, 13)},
    ]
    bodies = {"d1": BODY, "d5": "", "today": BODY, "old": BODY}
    monkeypatch.setattr(rh.requests, "get", _fake_get(items, bodies))
    out = rh.fetch_recent("brief-naver", datetime.date(2026, 12, 19), days=5,
                          base="https://api.test")
    assert [r["title"] for r in out] == ["어제", "닷새전"]
    assert out[0]["date"] == "2026-12-18"
    assert len(out[0]["headings"]) == 3


def test_fetch_recent_without_base_or_disabled(monkeypatch):
    monkeypatch.delenv("POPORY_PORTAL_API_BASE", raising=False)
    assert rh.fetch_recent("brief-naver", datetime.date(2026, 12, 19)) == []
    monkeypatch.setenv("BRIEF_HISTORY_DAYS", "0")
    assert rh.fetch_recent("brief-naver", datetime.date(2026, 12, 19), base="https://x") == []


def test_fetch_recent_swallows_errors(monkeypatch):
    def boom(*a, **k):
        raise rh.requests.ConnectionError("down")
    monkeypatch.setattr(rh.requests, "get", boom)
    assert rh.fetch_recent("brief-naver", datetime.date(2026, 12, 19), days=5,
                           base="https://api.test") == []
    monkeypatch.setattr(rh.requests, "get", lambda *a, **k: _Resp({}, 500))
    assert rh.fetch_recent("brief-naver", datetime.date(2026, 12, 19), days=5,
                           base="https://api.test") == []


def test_history_block():
    assert rh.history_block([]) == ""
    text = rh.history_block([{"date": "2026-12-18", "title": "기업결합 결론 불발",
                              "headings": ["[공정위] 결론 불발"]}])
    assert "2026-12-18 「기업결합 결론 불발」" in text
    assert "  - [공정위] 결론 불발" in text
    assert "[후속]" in text and "신규 이슈 부족" in text
