# 두 사람 대화 형식(책방 주인·손님) — 대본 규칙·파싱·화자 표시. 화면은 stage.py, 렌더는 dialogue_video.py.
#
# 장면의 narration 은 "주인: …\n손님: …" 줄로 저장한다. 별도 필드로 두지 않는 이유는 오탈자 검수·포털 편집·재렌더가
# 모두 narration 문자열 하나를 기준으로 돌기 때문이다 — 화자 정보가 따로 있으면 문구를 고칠 때마다 어긋난다.
import json
import re
from typing import Any

from popory_content.contract import ContractError
from popory_content.stage import normalize_board
from popory_content.video_prompt import (ENDING_CTA_CAPTION, append_description_cta, build_shorts_system_prompt,
                                         build_shorts_user_message, build_video_system_prompt,
                                         build_video_user_message)

OWNER, GUEST = "주인", "손님"
SPEAKERS = (OWNER, GUEST)
_LINE = re.compile(rf"^\s*({OWNER}|{GUEST})\s*[:：]\s*(.+?)\s*$")
# 두 사람이 모두 말하는 장면이 이 비율에 못 미치면 대화가 아니라 번갈아 읽는 낭독이다 — 대본을 다시 받는다.
MIN_BOTH_RATIO = 0.5
# 쇼츠 대사 글자 수(공백 포함) 상한. 실측 613자가 94.7초였다(2026-12-25) — 500자면 약 77초라 공개 기준(90초) 안이다.
SHORTS_MAX_CHARS = 500
CAST_NOTE = "영상 속 책방 주인과 손님은 가상의 인물이며, 목소리는 AI로 만들었습니다."
ENDING_CTA_TURNS = ((GUEST, "오늘 이야기, 저는 한동안 곱씹을 것 같아요."),
                    (OWNER, "여러분은 어떤 대목이 마음에 남으셨나요? 댓글로 들려주세요. "
                            "구독과 좋아요도 부탁드립니다. 화면에 보이는 추천 영상도 함께 보시죠."))


def turns(narration: str) -> "list[tuple[str, str]] | None":
    """narration → [(화자, 대사)]. 화자 표시가 하나도 없으면 None(예전 낭독 대본).
    표시 없는 줄은 앞 사람의 말에 이어 붙인다(사람이 줄을 나눠 고친 경우)."""
    out: list[tuple[str, str]] = []
    for raw in str(narration or "").splitlines():
        m = _LINE.match(raw)
        if m:
            out.append((m.group(1), m.group(2)))
        elif raw.strip() and out:
            out[-1] = (out[-1][0], f"{out[-1][1]} {raw.strip()}")
        elif raw.strip():
            return None
    return out or None


def join(items: "list[tuple[str, str]]") -> str:
    return "\n".join(f"{who}: {text}" for who, text in items)


def is_dialogue(scenes: "list[dict[str, Any]]") -> bool:
    """모든 장면이 화자 표시를 갖췄는가. 하나라도 아니면 예전 낭독 렌더로 간다."""
    return bool(scenes) and all(turns(s.get("narration", "")) for s in scenes)


def hook_view(scenes: "list[dict[str, Any]]") -> "list[dict[str, Any]]":
    """훅 검수기에 줄 사본 — 첫 장면은 첫 사람의 말만 보여 준다(검수기는 문장만 알고 화자 표시를 모른다)."""
    first = turns(scenes[0]["narration"])[0][1]
    return [{**scenes[0], "narration": first}, *scenes[1:]]


def apply_hook(scenes: "list[dict[str, Any]]", view: "list[dict[str, Any]]") -> None:
    """훅 검수기가 고친 첫 대사를 원래 대본의 첫 차례에 되돌려 넣는다."""
    items = turns(scenes[0]["narration"])
    items[0] = (items[0][0], " ".join(str(view[0]["narration"]).split()))
    scenes[0]["narration"] = join(items)


def parse_dialogue(text: str, *, ending_cta: bool = False) -> "tuple[list[dict[str, Any]], dict[str, Any]]":
    """대화 대본 출력 → (장면, 메타). 장면 모양은 낭독 대본과 같고 narration 에 화자 표시, board 에 무대 그림판이 든다."""
    sm = re.search(r"<scenes_json>\s*(\[.*\])\s*</scenes_json>", text, re.DOTALL)
    mm = re.search(r"<video_meta>\s*(\{.*\})\s*</video_meta>", text, re.DOTALL)
    if not sm or not mm:
        raise ContractError("scenes_json/video_meta 태그를 찾지 못함")
    try:
        raw, meta = json.loads(sm.group(1)), json.loads(mm.group(1))
    except json.JSONDecodeError as e:
        raise ContractError(f"dialogue JSON 파싱 실패: {e}") from e
    if not isinstance(raw, list) or not raw or not isinstance(meta, dict):
        raise ContractError("scenes 가 비어있음")
    scenes: list[dict[str, Any]] = []
    both = 0
    for s in raw:
        items = []
        for t in (s.get("turns") if isinstance(s, dict) else None) or []:
            who, line = (str(t.get("who") or "").strip(), " ".join(str(t.get("text") or "").split())) \
                if isinstance(t, dict) else ("", "")
            if who not in SPEAKERS or not line:
                raise ContractError("turns 의 who 는 주인·손님이고 text 가 있어야 함")
            items.append((who, line))
        if not items or not s.get("caption"):
            raise ContractError("scene 에 caption/turns 누락")
        both += len({w for w, _ in items}) == 2
        scene: dict[str, Any] = {"caption": str(s["caption"]).strip(), "narration": join(items)}
        board = normalize_board(s.get("board"))
        if board:
            scene["board"] = board
        if str(s.get("image_prompt") or "").strip():
            scene["image_prompt"] = str(s["image_prompt"]).strip()
        scenes.append(scene)
    if both < MIN_BOTH_RATIO * len(scenes):
        raise ContractError(f"두 사람이 함께 말하는 장면이 부족함({both}/{len(scenes)})")
    if turns(scenes[0]["narration"])[0][0] != OWNER:
        raise ContractError("첫 대사는 주인이 해야 함")
    # 롱폼만 엔딩 CTA 를 붙이므로 ending_cta 가 꺼져 있으면 쇼츠다.
    chars = sum(len(line) for s in scenes for _, line in turns(s["narration"]))
    if not ending_cta and chars > SHORTS_MAX_CHARS:
        raise ContractError(f"쇼츠 대사가 너무 김({chars}자, 상한 {SHORTS_MAX_CHARS}자)")
    if ending_cta and "구독" not in scenes[-1]["narration"]:
        scenes.append({"caption": ENDING_CTA_CAPTION, "narration": join(list(ENDING_CTA_TURNS))})
    # 두 사람을 실제 책방 주인·전문가로 오해하지 않게 밝힌다.
    summary = f"{str(meta.get('description') or '').rstrip()}\n\n{CAST_NOTE}".strip()
    meta["description"] = append_description_cta(summary)
    meta["format"] = "dialogue"
    return scenes, meta


def _dialogue_rules(shorts: bool) -> str:
    length = ("- 전체는 소리 내어 45~60초입니다. **대사 글자 수를 모두 더해 330~390자**(공백 포함)로 쓰고, 출력 전에 직접 세어 넘으면 줄입니다. "
              f"{SHORTS_MAX_CHARS}자를 넘으면 대본을 버리고 다시 씁니다.\n"
              "- 대사는 모두 합쳐 12개 안팎, 한 대사는 한 문장(평균 30자)이 기본입니다. 절반이 넘는 장면에서는 두 사람이 모두 말하고, 나머지는 한 사람만 말해도 됩니다.\n"
              "- 구독·좋아요 요청은 넣지 않습니다.\n" if shorts else
              "- 장면마다 대사 3~7개를 오가고, 장면 평균 약 35초·전체 길이는 위 규칙대로 채웁니다. 손님의 말은 전체의 3분의 1쯤입니다.\n"
              "- 구독·좋아요 요청은 마지막 장면에만 넣습니다.\n")
    return f"""
## 5. 두 사람 대화 형식 (앞의 규칙과 부딪치면 이 절이 우선합니다)
이 영상은 혼자 읽는 낭독이 아니라, **작은 책방에서 주인과 손님이 나누는 대화**입니다. 코너 이름은 「다시 시작한 사람들」입니다.
- **주인** — 책을 오래 읽은 책방 주인. 이야기를 끌고 가고 사실을 전합니다. 차분하고 따뜻합니다.
- **손님** — 시청자를 대신하는 사람. 시청자가 그 순간 실제로 품을 의심·놀람·자기 경험을 짧게 말합니다. "네, 맞아요", "그렇군요"처럼 맞장구만 치는 대사는 쓰지 않습니다. 손님이 묻거나 반박하면 이야기의 방향이 실제로 바뀌어야 합니다.
- **사람과 사건이 먼저, 책은 그다음입니다.** 한 사람의 인생이 꺾인 사건 하나로 문을 열고, 책은 그 사건을 이해하는 열쇠로 중간에 등장합니다. 저자의 실제 삶이든 책 속 인물이든 하나를 고르고, 소설 속 인물이면 허구임을 말로 밝힙니다.
- 실존 인물의 속마음·대화를 지어내지 않습니다. 알려진 기록만 말하고, 갈리는 이야기는 갈린다고 말합니다. 책 문장을 그대로 읽는 인용은 영상 전체에서 두 문장 이내입니다. 투자·의료 조언은 하지 않습니다.
- 첫 대사는 주인이 하고, 훅 규칙(첫 문장에 결과)은 이 첫 대사에 적용됩니다. 둘째 문장까지 주인이 이어서 말합니다.
- 두 사람은 서로를 이름으로 부르지 않습니다. 간투사(음·어·아)는 쓰지 않습니다.
{length}
### 무대의 그림판 (board)
화면은 늘 같은 책방이고, 두 사람 사이에 큰 그림판이 걸려 있습니다. 장면마다 말하는 내용을 **이해시키는 그림 하나**를 정합니다. 같은 종류를 연달아 두 번 넘게 쓰지 않습니다.
- `{{"type":"timeline","title":"14자 이내","items":[{{"when":"1968년","what":"16자 이내"}}]}}` — 인생의 순서. 2~5개. 말하는 순서대로 하나씩 나타납니다.
- `{{"type":"relation","title":"…","people":[{{"name":"8자 이내","note":"10자 이내"}}],"links":[{{"from":"이름","to":"이름","label":"6자 이내"}}]}}` — 인물 관계. 사람 2~4명, 첫 사람이 주인공입니다.
- `{{"type":"route","title":"…","items":[{{"when":"장소","what":"거기서 생긴 일 16자 이내"}}]}}` — 옮겨 다닌 장소. 2~4개.
- `{{"type":"stat","value":"20년 20일","label":"24자 이내"}}` — 확인된 숫자 하나.
- `{{"type":"quote","text":"40자 이내","source":"책 제목"}}` — 확인된 문장만.
- `{{"type":"keypoints","title":"…","items":["12자 이내"]}}` — 정리. 2~4개.
- 장소·물건·풍경을 보여 줘야 할 때는 board 를 빼고 image_prompt(영어, 글자·얼굴 없음)를 넣으면 그림판에 그림이 걸립니다. 전체 장면의 3분의 1 이내로 씁니다.
- 실제 화가의 작품이나 화풍을 흉내 낸 그림은 넣지 않습니다. 만든 그림이 진짜 작품으로 오해됩니다. 작품을 말하는 장면은 제목·연도를 timeline 이나 stat 으로 보여 주거나, 빈 캔버스·물감·작업실 창가 같은 주변 사물을 그립니다.
- 날짜·숫자·관계는 리서치로 확인한 것만 씁니다. card 와 extra_image_prompts 는 쓰지 않습니다.

### 이 형식의 출력
scenes_json 의 장면은 narration 대신 turns 를 씁니다. video_meta 는 앞에서 정한 그대로입니다(thumbnail_image_prompt 포함).
<scenes_json>
[{{"caption":"…","turns":[{{"who":"주인","text":"…"}},{{"who":"손님","text":"…"}}],"board":{{"type":"timeline","title":"…","items":[{{"when":"…","what":"…"}}]}}}}]
</scenes_json>
"""


def build_system_prompt(style_samples: "list[str]", scene_count: int = 16,
                        image_style_kw: str = "photorealistic, cinematic", **_: Any) -> str:
    # 말투 샘플은 혼자 쓴 글이라 대화 말투를 끌어내린다 — 넘기지 않는다.
    return build_video_system_prompt([], scene_count=scene_count, image_style_kw=image_style_kw) + _dialogue_rules(False)


def build_shorts_prompt(style_samples: "list[str]", scene_count: int = 8,
                        image_style_kw: str = "photorealistic, cinematic", **_: Any) -> str:
    return build_shorts_system_prompt([], scene_count=scene_count, image_style_kw=image_style_kw) + _dialogue_rules(True)


def user_message_builder(shorts: bool, brief: str = ""):
    """주제 메시지 뒤에 오늘의 제작 지시(evolve 가 고른 각도·훅·배운 점)를 붙인다."""
    base = build_shorts_user_message if shorts else build_video_user_message

    def build(topic: str, sources: "list[dict[str, Any]]") -> str:
        return (base(topic, sources) + (f"\n\n{brief}" if brief else "")
                + "\n\n5절의 두 사람 대화 형식(turns·board)으로 출력하세요.")
    return build
