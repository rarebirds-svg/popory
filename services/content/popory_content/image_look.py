# 장면 배경을 썸네일과 같은 화풍(룩)으로 — 생성 직전에 코드로 붙이는 지시(2026-12).
#
# 썸네일과 장면 배경은 같은 모델·같은 경로로 만드는데도 썸네일만 눈에 띄게 좋아 보였다. 차이는 프롬프트였다.
# 썸네일은 "시네마틱·고대비" 한 장을 주문받고, 장면은 "자연스러운 실사 장면" 한 문장을 주문받아 조명도 대비도
# 없는 자료 사진처럼 나왔다. 대본 규칙(video_prompt)에도 같은 기준을 적었지만 그건 LLM 에 대한 부탁이라
# 지켜지지 않는 장면이 섞인다 — 그래서 인물 정책(image_review.apply_people_policy)처럼 코드로도 못 박는다.
# 재렌더가 예전 대본의 밋밋한 프롬프트로 배경을 다시 그릴 때도 이 경로를 지나므로 같이 올라간다.
import os

# 끄려면 POPORY_IMAGE_LOOK=0 (배포 불필요 — 맥미니 secrets/env.sh 에 넣고 워커 재시작).
ENABLED = os.environ.get("POPORY_IMAGE_LOOK", "1") != "0"

# 이미지 스타일(options.STYLE 의 키)별 룩. 실사(photo)만 둔다 — 일러스트·수채화·미니멀은 '영화 조명·심도'가
# 화풍과 부딪쳐 오히려 망가진다. 없는 키는 아무것도 붙이지 않는다.
#
# 문구 규칙: ① 사람을 뜻하는 단어를 넣지 않는다(image_review.PERSON_WORDS — 넣으면 모든 프롬프트가 '사람 있음'으로
# 분류돼 인물 정책이 틀어진다. 테스트가 지킨다) ② 피사체를 정하지 않는다 — 무엇을 그릴지는 장면 프롬프트의 몫이고
# 여기서는 빛·대비·깊이·선명도만 말한다 ③ 짧게 — 라우트 프롬프트 상한(1500자)과 앵커 접두사 자리를 남긴다.
LOOKS = {
    "photo": (" Shot as a cinematic film still: dramatic directional light, deep shadows against glowing highlights,"
              " high contrast, rich color grading, a single clear focal point with layered depth, crisp fine detail."),
}


def apply_look(prompt: str, style: str | None, max_len: int | None = None) -> str:
    """프롬프트 끝에 스타일에 맞는 룩 지시를 붙인다. 꺼져 있거나 그 스타일의 룩이 없으면 그대로 돌려준다.

    max_len 을 주면 붙인 결과가 그 길이를 넘을 때 붙이지 않는다 — 생성 라우트는 상한을 넘는 프롬프트를 400 으로
    돌려주고, 그러면 그 장면은 그림 없이 단색으로 빈다. 룩은 있으면 좋은 것이지 생성을 막을 이유가 아니다."""
    look = LOOKS.get(style or "") if ENABLED else None
    if not look or not prompt or not prompt.strip():
        return prompt
    out = prompt.rstrip().rstrip(".") + "." + look
    if max_len is not None and len(out) > max_len:
        return prompt
    return out
