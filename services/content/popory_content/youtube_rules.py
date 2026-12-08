# 유튜브 업로드 메타(챕터·제목·썸네일 문구·태그·검색어)의 결정적 규칙.
#
# 배경(2026-12): 공개 스킬 묶음 youtube-agent-skill(MIT, Jakeschincariol)을 검토하고, popory 에 맞는 규칙만
# 한국어 기준으로 옮겼다. 그 스킬의 점수 스크립트는 영어 단어만 세서(`[a-z0-9]`) 한국어엔 점수가 0 으로 나온다 —
# 점수를 매기지 않고, 어겼는지만 문장으로 남긴다.
#
# - 챕터: 유튜브는 ① 첫 항목 00:00 ② 3개 이상 ③ 각 10초 이상을 모두 지켜야 챕터로 표시한다. 하나라도 어기면
#   설명란에 타임스탬프 글자만 남고 아무 일도 안 일어난다(오류도 없다). 장면 시작 시각은 렌더가 정확히 알고
#   있으므로 LLM 에 맡기지 않고 여기서 만든다.
# - 제목·썸네일·검색어: 프롬프트에 규칙을 두고, 여기서는 어겼는지만 meta.package_check 에 남긴다(경고만,
#   자동으로 고치지 않는다 — 제목을 기계적으로 자르면 훅이 망가진다).
# - 태그: 15개 상한·중복 제거는 결정적으로 고친다(태그는 약한 신호라 많을수록 손해다).
import itertools
import re
from typing import Any

from popory_content.video_prompt import SUBSCRIBE_CTA

CHAPTER_MIN_SECONDS = 10.0
CHAPTER_MIN_COUNT = 3
CHAPTER_HEADER = "📖 챕터"
TAGS_MAX = 15
# 데스크톱 검색 결과가 자르는 길이, 모바일 홈 피드가 보여 주는 길이, 유튜브 제목 상한.
TITLE_DESKTOP = 60
TITLE_MOBILE = 40
TITLE_HARD = 100
THUMB_WORDS_MAX = 3
SEARCH_QUERY_COUNT = 3

_TS_LINE = re.compile(r"^\s*(?:\d{1,2}:)?\d{1,2}:\d{2}\s+\S")
# 조사·어미를 떼고 비교한다 — "부자의"와 "부자"를 같은 말로 본다.
_PARTICLE = re.compile(
    r"(?:으로|에서|에게|까지|부터|처럼|보다|이란|라는|이라는|은|는|이|가|을|를|의|에|도|와|과|로|만|란|요)$")


def fmt_ts(seconds: float) -> str:
    """유튜브 챕터 표기(0:00, 1:05, 1:02:03). 초는 내림 — 올리면 앞 장면 끝이 다음 챕터로 묻힌다."""
    s = max(0, int(seconds))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def build_chapters(scenes: list[dict[str, Any]], starts: list[float], total: float) -> list[tuple[float, str]]:
    """장면 헤드라인(caption)과 시작 시각으로 챕터를 만든다.

    - 같은 헤드라인이 이어지는 장면은 한 챕터로 묶는다.
    - 10초가 안 되는 챕터는 앞 챕터에 합친다(첫 챕터가 짧으면 다음 챕터 제목을 버리고 첫 챕터를 늘린다).
    - 첫 챕터는 항상 0초에서 시작한다."""
    if not scenes or len(starts) != len(scenes):
        return []
    chapters: list[list[Any]] = []
    for scene, st in zip(scenes, starts):
        title = str(scene.get("caption") or "").strip()
        if not title:
            continue
        if chapters and chapters[-1][1] == title:
            continue
        chapters.append([float(st), title])
    if not chapters:
        return []
    chapters[0][0] = 0.0
    # 짧은 챕터를 없애며 경계를 정리한다. 뒤에서부터 보면 합친 결과가 다시 짧아지는 경우도 잡힌다.
    changed = True
    while changed and len(chapters) > 1:
        changed = False
        ends = [c[0] for c in chapters[1:]] + [total]
        for i, (c, end) in enumerate(zip(chapters, ends)):
            if end - c[0] < CHAPTER_MIN_SECONDS:
                if i == 0:
                    chapters.pop(1)       # 첫 챕터를 다음 챕터 끝까지 늘린다(00:00 은 지킨다)
                else:
                    chapters.pop(i)       # 앞 챕터가 이 구간을 이어받는다
                changed = True
                break
    return [(c[0], c[1]) for c in chapters]


def validate_chapters(chapters: list[tuple[float, str]], total: float) -> list[str]:
    """유튜브가 챕터로 인정하는 세 규칙. 어긴 것을 문장으로 돌려준다(비면 통과)."""
    problems: list[str] = []
    if not chapters:
        return ["챕터가 없음"]
    if chapters[0][0] != 0:
        problems.append("첫 챕터가 0:00 이 아님")
    if len(chapters) < CHAPTER_MIN_COUNT:
        problems.append(f"챕터가 {len(chapters)}개 — 최소 {CHAPTER_MIN_COUNT}개")
    ends = [c[0] for c in chapters[1:]] + [total]
    for (st, title), end in zip(chapters, ends):
        if end - st < CHAPTER_MIN_SECONDS:
            problems.append(f"'{title}' 챕터가 {end - st:.1f}초 — 최소 {CHAPTER_MIN_SECONDS:.0f}초")
    if any(b[0] <= a[0] for a, b in itertools.pairwise(chapters)):
        problems.append("챕터 시각이 오름차순이 아님")
    return problems


def chapters_block(chapters: list[tuple[float, str]]) -> str:
    return "\n".join([CHAPTER_HEADER, *(f"{fmt_ts(st)} {title}" for st, title in chapters)])


def strip_chapters(description: str) -> str:
    """설명란에서 예전에 넣은 챕터 블록을 걷어낸다(재렌더로 시각이 바뀌면 새로 넣기 위해). 멱등."""
    lines = (description or "").split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        if lines[i].strip() == CHAPTER_HEADER:
            i += 1
            while i < len(lines) and _TS_LINE.match(lines[i]):
                i += 1
            # 블록 뒤에 붙였던 빈 줄 하나도 같이 걷는다
            if i < len(lines) and not lines[i].strip() and out and not out[-1].strip():
                i += 1
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out).strip("\n")


def insert_chapters(description: str, chapters: list[tuple[float, str]]) -> str:
    """요약 뒤, 구독 CTA 앞에 챕터 블록을 넣는다. 예전 블록은 갈아 끼운다.
    순서는 '요약(첫 두 줄) → 챕터 → 구독 링크' — 첫 두 줄은 검색 결과와 '더보기' 위에 보이는 유일한 자리라 요약이 차지한다."""
    desc = strip_chapters(description)
    block = chapters_block(chapters)
    cta_at = desc.find(SUBSCRIBE_CTA)
    if cta_at < 0:
        return f"{desc}\n\n{block}" if desc else block
    head, tail = desc[:cta_at].rstrip(), desc[cta_at:]
    return f"{head}\n\n{block}\n\n{tail}" if head else f"{block}\n\n{tail}"


def attach_chapters(meta: dict[str, Any], scenes: list[dict[str, Any]], tts_stats: dict[str, Any]) -> dict[str, Any]:
    """렌더가 남긴 장면 시작 시각으로 챕터를 만들어 설명란에 넣고, 결과를 meta.chapters 에 남긴다.
    규칙을 못 지키면(장면이 너무 적거나 짧음) 설명란에 넣지 않는다 — 표시되지 않는 타임스탬프는 군더더기다."""
    starts = tts_stats.get("scene_starts")
    total = tts_stats.get("total_seconds")
    if not str(meta.get("description") or "").strip():
        meta["chapters"] = {"status": "skipped", "problems": ["설명란 없음"]}
        return meta
    if not isinstance(starts, list) or not isinstance(total, (int, float)):
        meta["chapters"] = {"status": "unavailable"}
        return meta
    chapters = build_chapters(scenes, starts, float(total))
    problems = validate_chapters(chapters, float(total))
    if problems:
        meta["description"] = strip_chapters(str(meta.get("description") or ""))
        meta["chapters"] = {"status": "skipped", "problems": problems}
        return meta
    meta["description"] = insert_chapters(str(meta.get("description") or ""), chapters)
    meta["chapters"] = {"status": "ok", "items": [[fmt_ts(st), t] for st, t in chapters]}
    return meta


def normalize_tags(tags: Any) -> list[str]:
    """'#' 제거·공백 정리·대소문자 무시 중복 제거 후 15개까지."""
    if not isinstance(tags, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for t in tags:
        s = re.sub(r"\s+", " ", str(t).strip().lstrip("#")).strip()
        key = s.lower().replace(" ", "")
        if s and key not in seen:
            seen.add(key)
            out.append(s)
    return out[:TAGS_MAX]


def _stem(word: str) -> str:
    w = re.sub(r"[^\w]", "", word)
    stem = _PARTICLE.sub("", w)
    return stem if len(stem) >= 2 else w


def _content_words(text: str) -> list[str]:
    return [s for s in (_stem(w) for w in (text or "").split()) if len(s) >= 2]


def _hook_part(title: str) -> str:
    """`{훅} — {책 제목}` 형식의 훅 부분. 구분자가 없으면 제목 전체."""
    for sep in (" — ", " - ", " | ", " – "):
        if sep in title:
            return title.split(sep, 1)[0].strip()
    return title.strip()


def _summary_head(description: str, lines: int = 2) -> str:
    """설명란 첫 두 줄(빈 줄 제외). 한 줄에 두 문장이 붙어 있어도 줄 단위로 본다 — 유튜브가 그렇게 자른다."""
    return "\n".join([ln for ln in (description or "").split("\n") if ln.strip()][:lines])


def check_package(meta: dict[str, Any], *, shorts: bool = False) -> dict[str, Any]:
    """제목·썸네일 문구·검색어 규칙을 어겼는지 본다. 고치지 않고 문제 목록만 낸다."""
    title = str(meta.get("title") or "").strip()
    thumb = str(meta.get("thumbnail_copy") or "").strip()
    desc = str(meta.get("description") or "")
    issues: list[str] = []

    n = len(title)
    if n > TITLE_HARD:
        issues.append(f"제목 {n}자 — 유튜브 상한 {TITLE_HARD}자 초과")
    elif n > TITLE_DESKTOP:
        issues.append(f"제목 {n}자 — 데스크톱 검색은 {TITLE_DESKTOP}자 근처에서 잘림")
    hook = _hook_part(title)
    if len(hook) > TITLE_MOBILE:
        issues.append(f"훅 부분 {len(hook)}자 — 모바일 피드는 앞 {TITLE_MOBILE}자만 보임: '{title[:TITLE_MOBILE]}…'")

    if thumb:
        words = thumb.split()
        if len(words) > THUMB_WORDS_MAX:
            issues.append(f"썸네일 문구 {len(words)}어절 — 피드 크기에선 {THUMB_WORDS_MAX}어절까지 읽힘")
        title_words = set(_content_words(title))
        dup = sorted({w for w in _content_words(thumb) if w in title_words})
        if dup:
            issues.append(f"썸네일 문구가 제목 단어를 반복: {', '.join(dup)} — 썸네일은 제목이 말하지 않는 것을 말해야 함")

    queries = [str(q).strip() for q in (meta.get("search_queries") or []) if str(q).strip()]
    if not shorts:
        if len(queries) < SEARCH_QUERY_COUNT:
            issues.append(f"이겨야 할 검색어 {len(queries)}개 — {SEARCH_QUERY_COUNT}개 필요")
        visible = _content_words(title + " " + _summary_head(desc))
        for q in queries:
            missing = [w for w in _content_words(q) if not any(w in v or v in w for v in visible)]
            if missing:
                issues.append(f"검색어 '{q}'의 {', '.join(missing)} 이(가) 제목·설명 첫 두 줄에 없음")
    return {"status": "ok", "issues": issues[:10], "search_queries": queries[:SEARCH_QUERY_COUNT]}
