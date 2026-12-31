# 자가발전 루프 — 점수·선택·플레이북·책 고르기·공개 판정이 자료대로 움직이고, 실패하면 안전한 쪽으로 물러나는지 본다.
import json
from datetime import datetime, timedelta, timezone

import pytest

from popory_content import auto_create, dialogue, evolve
from popory_content.generate import GenerateError

NOW = datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc)


def _video(i, views, days, fmt="shorts", topic=None):
    return {"id": f"v{i}", "title": f"제목 {i}", "topic": topic or f"책{i} - 저자", "fmt": fmt, "views": views, "likes": 0,
            "comments": 0, "seconds": 50, "published": (NOW - timedelta(days=days)).isoformat().replace("+00:00", "Z")}


def _ok_meta(**over):
    return {"title": "t", "fact_check": {"publish": True}, "script_review": {"status": "ok"}, "hook_check": {"status": "passed"},
            "tts": {"engine": "google", "fallback_sentences": 0, "total_seconds": 55,
                    "sync": {"judged": True, "p95_ms": 40, "drift_ms": 3}}, **over}


def test_score_ranks_within_format_and_skips_fresh_videos():
    vids = [_video(i, i * 100, 10 + i) for i in range(1, 11)] + [_video(99, 5000, 1)]
    got = evolve.score(vids, {}, {}, NOW)
    assert "v99" not in got
    assert got["v10"]["score"] == 1.0 and got["v1"]["score"] == 0.0


def test_young_video_uses_same_age_snapshots_and_low_weight():
    vids = [_video(i, 1000, 10 + i) for i in range(1, 9)] + [_video(50, 300, 3.2)]
    snaps = {f"v{i}": {"3": 100} for i in range(1, 9)}
    got = evolve.score(vids, snaps, {}, NOW)["v50"]
    assert got["score"] == 1.0            # 지금 조회수(1000)가 아니라 같은 사흘째(100)와 견준다
    assert got["weight"] <= evolve.YOUNG_WEIGHT


def test_too_few_neighbors_is_not_judged():
    assert evolve.score([_video(i, 10, 20) for i in range(4)], {}, {}, NOW) == {}


def test_pick_is_repeatable_and_prefers_better_arm_but_still_explores():
    stats = evolve.tally(["a", "b", "c"], [("a", {"score": 0.9, "weight": 1})] * 20 + [("b", {"score": 0.2, "weight": 1})] * 20)
    picks = [evolve.pick(stats, f"d{i}") for i in range(300)]
    assert evolve.pick(stats, "d1") == evolve.pick(stats, "d1")
    assert picks.count("a") > 150 and picks.count("c") > 0 and picks.count("b") < 15
    assert evolve.pick(stats, "d1", avoid={"a"}) != "a"


@pytest.mark.parametrize("add", [
    {"text": "첫 문장에 사건의 결과를 담는다", "evidence": ["v1", "v2"]},                     # 근거 부족
    {"text": "첫 문장에 사건의 결과를 담는다", "evidence": ["v1", "v2", "없는영상"]},           # 지어낸 근거
    {"text": "https://x.y 를 넣는다 꼭 넣는다", "evidence": ["v1", "v2", "v3"]},
    {"text": "가" * 121, "evidence": ["v1", "v2", "v3"]},
    {"text": "첫 문장에 사건의 결과를 담는다", "evidence": 3}, "문자열"])
def test_lesson_guard_rejects(add):
    assert evolve.valid_lesson(add, {"v1", "v2", "v3"}, []) is None


def test_lesson_added_then_retired_when_results_are_poor():
    vids = [_video(i, i * 100, 10 + i) for i in range(1, 13)]
    scores = evolve.score(vids, {}, {}, NOW)
    empty = {"watch": {}, "searches": [], "drops": []}
    reply = '<lesson>{"add":{"text":"첫 문장에 사건의 결과를 담는다","evidence":["v10","v11","v12"]},"retire":null}</lesson>'
    active, changes = evolve.learn(vids, scores, empty, [], {}, "2026-12-25", run=lambda **k: k["parse"](reply))
    assert [x["id"] for x in active] == ["L1"] and changes
    plans = {evolve._key(v["topic"]): {"lessons": ["L1"]} for v in vids[:4]}      # 써 본 네 편이 모두 하위권
    active, changes = evolve.learn(vids, scores, empty, [], plans, "2026-12-26",
                                   run=lambda **k: k["parse"]('<lesson>{"add":null,"retire":null}</lesson>'))
    assert active == [] and "뺀 것" in changes[0]


def _topic(**over):
    return "<topic>" + json.dumps({"title": "담론", "author": "신영복", "person": "신영복", "event": "출소", "why": "w",
                                   "sources": ["https://a", "https://b"], **over}, ensure_ascii=False) + "</topic>"


def test_topic_requires_two_sources_and_new_book():
    assert evolve.parse_topic(_topic(), set(), {})["title"] == "담론"
    with pytest.raises(ValueError):
        evolve.parse_topic(_topic(sources=["https://a", "https://a"]), set(), {})
    with pytest.raises(ValueError):
        evolve.parse_topic(_topic(), {evolve._key("담론 - 신영복")}, {})
    # 대기 목록에 있는 책은 '이미 다룬 책' 에도 잡히지만 그 추천을 쓰는 것으로 본다.
    assert evolve.parse_topic(_topic(), {"담론"}, {"담론": {"id": "r1"}})["recommendation_id"] == "r1"


@pytest.mark.parametrize("change", [
    {"fact_check": {"publish": False}}, {"fact_check": {}}, {"script_review": {"status": "unavailable"}}, {"tts": {}},
    {"hook_check": {"status": "rejected"}}])
def test_publish_gate_fails_closed(change):
    assert evolve.blockers(_ok_meta(), shorts=True, images_missing=0) == []
    assert evolve.blockers(_ok_meta(**change), shorts=True, images_missing=0)
    assert evolve.blockers(_ok_meta(), shorts=True, images_missing=1)
    assert evolve.blockers({}, shorts=True, images_missing=0)


def test_fact_check_failure_blocks_and_unfound_fix_blocks():
    scenes = [{"caption": "c", "narration": "주인: 1968년에 구속됐습니다."}]
    meta = {}

    def boom(**k):
        raise GenerateError("x", 1)
    evolve.fact_check(scenes, meta, "j", run=boom)
    assert meta["fact_check"]["publish"] is False

    def reply(src):
        return lambda **k: k["parse"]('<fact_check>' + json.dumps(
            {"publish": True, "checked": ["a"], "issues": [], "fixes": [{"from": src, "to": "1969년", "reason": "r", "source": "https://example.org/a"}]}) + '</fact_check>')
    evolve.fact_check(scenes, meta, "j", run=reply("1968년"))
    assert meta["fact_check"]["publish"] is True and "1969년" in scenes[0]["narration"]
    evolve.fact_check(scenes, meta, "j", run=reply("없는 말"))
    assert meta["fact_check"]["publish"] is False
    # 여러 줄에 걸쳐 적어 넣을 수 없는 고침을 조용히 버리고 공개하지 않는다
    evolve.fact_check(scenes, meta, "j", run=reply("주인: 1969년에\n손님: 네"))
    assert meta["fact_check"]["publish"] is False


def test_fact_fix_without_source_is_not_applied_and_holds():
    # 2026-12-26 버핏 쇼츠: 1985년 서한에 실제로 있는 말을 "확인되지 않았다"며 다른 문장으로 바꿨다.
    line = "주인: 더 일찍 못 그만둔 게 자기 탓이라고 썼죠."

    def reply(source, **extra):
        return lambda **k: k["parse"]('<fact_check>' + json.dumps({"publish": True, "checked": ["a"], "issues": [], **extra, "fixes": [
            {"from": "자기 탓이라고 썼죠", "to": "헛수고였다고 썼죠", "reason": "확인되지 않음", "source": source}]}) + '</fact_check>')
    for source in ("", "검색으로 확인", None):
        scenes, meta = [{"caption": "c", "narration": line}], {}
        evolve.fact_check(scenes, meta, "j", run=reply(source))
        assert scenes[0]["narration"] == line
        assert meta["fact_check"]["publish"] is False and meta["fact_check"]["fixes"] == []
    scenes, meta = [{"caption": "c", "narration": line}], {}
    evolve.fact_check(scenes, meta, "j", run=reply("https://example.org/letter"))
    assert "헛수고였다고" in scenes[0]["narration"] and meta["fact_check"]["fixes"][0]["source"] == "https://example.org/letter"


def test_unverified_claims_are_recorded_but_do_not_change_the_script():
    scenes, meta = [{"caption": "c", "narration": "주인: 13권을 남겼죠."}], {}
    evolve.fact_check(scenes, meta, "j", run=lambda **k: k["parse"]('<fact_check>' + json.dumps(
        {"publish": True, "checked": ["a"], "issues": [], "unverified": [{"text": "13권", "tried": "백과"}, "x"], "fixes": []})
        + '</fact_check>'))
    assert meta["fact_check"]["publish"] is True and scenes[0]["narration"] == "주인: 13권을 남겼죠."
    assert meta["fact_check"]["unverified"] == [{"text": "13권", "tried": "백과"}]


class _Resp:
    def __init__(self, status, code=200):
        self.status_code, self.text, self._s = code, "", status

    def json(self):
        return {"items": [{"status": self._s}]}


def test_publish_only_when_switched_on_and_gate_passed(monkeypatch):
    puts, state = [], {"privacyStatus": "private", "license": "youtube", "uploadStatus": "processed"}

    def put(url, **k):
        puts.append(k["json"])
        state["privacyStatus"] = "public"
        return _Resp(state)
    monkeypatch.setattr(evolve.requests, "get", lambda url, **k: _Resp(dict(state)))
    monkeypatch.setattr(evolve.requests, "put", put)
    monkeypatch.setattr(evolve, "_notify", lambda t: None)
    evolve._save("gates/ok.json", {"blockers": [], "title": "t", "day": 8})
    evolve._save("gates/bad.json", {"blockers": ["x"], "title": "t", "day": 1})
    assert evolve.publish("tok", "ok", "V") is None and not puts        # 스위치가 꺼져 있으면 손대지 않는다
    monkeypatch.setattr(evolve, "ENABLED", True)
    monkeypatch.setattr(evolve, "PUBLISH", "trial")
    assert evolve.publish("tok", "ok", "V") is None and not puts        # 시험 기간(7일)이 지난 영상
    monkeypatch.setattr(evolve, "PUBLISH", "1")
    assert evolve.publish("tok", "bad", "V") == "held" and evolve.publish("tok", "none", "V") is None and not puts
    assert evolve.publish("tok", "ok", "V") == "public"
    assert puts == [{"id": "V", "status": {"license": "youtube", "privacyStatus": "public"}}]
    evolve.forget_gate("ok")
    assert evolve.publish("tok", "ok", "V") is None
    # 자동 공개 기간만 따로 늘린다 — 마지막 날까지는 공개하고 다음 날부터는 손대지 않는다.
    monkeypatch.setattr(evolve, "PUBLISH", "trial")
    monkeypatch.setattr(evolve, "PUBLISH_DAYS", 21)
    for day, want in ((21, "public"), (22, None)):
        evolve._save("gates/late.json", {"blockers": [], "title": "t", "day": day})
        assert evolve.publish("tok", "late", "V") == want


class _Portal:
    def __init__(self, due=()):
        self.due, self.posts = list(due), []

    def get(self, path):
        if "service-due" in path:
            return {"schedules": self.due}
        if "recommendations/service" in path:
            return {"recommendations": [{"id": "r9", "title": "대기책", "author": "저자"}]}
        return {"titles": ["옛책 - 저자"], "items": []}

    def post(self, path, json=None):
        self.posts.append(json)
        return {"topic_id": "t", "job_ids": []}


@pytest.fixture
def loop(monkeypatch):
    monkeypatch.setenv("POPORY_RECOMMEND_OWNER", "u")
    monkeypatch.setattr(evolve, "ENABLED", True)
    monkeypatch.setattr(evolve, "_notify", lambda t: None)

    def use(portal, reply):
        real = evolve.daily

        def run(**k):
            if isinstance(reply, Exception):
                raise reply
            return k["parse"](reply)
        monkeypatch.setattr(auto_create, "_client", lambda: portal)
        monkeypatch.setattr(evolve, "daily", lambda c, o, r, p: real(c, o, r, p, run=run))
        assert auto_create.run() == 0
        return portal.posts
    return use


def test_loop_creates_its_own_topic_and_worker_finds_the_plan(loop):
    posts = loop(_Portal(), _topic())
    assert [p["topic"] for p in posts] == ["담론 - 신영복"]
    plan = evolve.plan_for("담론 - 신영복")
    assert plan["format"] == "dialogue" and plan["day"] == 1
    kw = evolve.video_kwargs(plan, shorts=True)
    assert kw["script_parser"] is dialogue.parse_dialogue and "신영복" in kw["user_msg_builder"]("담론", [])


def test_reservation_keeps_users_book(loop):
    posts = loop(_Portal([{"id": "s1", "title": "무엇이 옳은가 - 후안 엔리케스"}]), GenerateError("쓰면 안 됨", 1))
    assert len(posts) == 1 and posts[0]["schedule_id"] == "s1"
    assert "person" not in evolve.plan_for(posts[0]["topic"])


def test_topic_failure_falls_back_to_queue(loop):
    posts = loop(_Portal(), GenerateError("x", 1))
    assert posts[0]["recommendation_id"] == "r9"
    assert evolve.plan_for("대기책 - 저자")["angle"] in evolve.ANGLES


def test_off_by_default(monkeypatch):
    evolve.remember({"date": "2026-12-25", "angle": "loss"}, "담론 - 신영복")
    monkeypatch.setattr(evolve, "ENABLED", False)
    assert evolve.plan_for("담론 - 신영복") is None
    assert auto_create._evolve_plan(None, "u", None) is None


@pytest.mark.parametrize("seconds,held", [(55.0, False), (130.0, True)])
def test_gate_reads_length_from_what_the_renderer_really_records(seconds, held):
    # 2026-12-25 첫 영상 두 편이 길이 '0초'로 막혔다 — 렌더 기록이 작업 메타로 옮겨지지 않았는데 시험은 손으로 쓴 메타만 봤다.
    from popory_content import video
    tts = video.tts_meta("ko-KR-Chirp3-HD-Iapetus", {"sentences": 26, "total_seconds": seconds, "scene_starts": [0.0],
                                                     "sync": {"judged": True, "p95_ms": 77, "drift_ms": -7}})
    assert bool(evolve.blockers(_ok_meta(tts=tts), shorts=True, images_missing=0)) is held
