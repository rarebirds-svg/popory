# 이미지 모델 비교 — 같은 프롬프트를 현행(Cloudflare klein-4b)·로컬·상위 모델로 만들어 한 화면에서 본다.
#
# 영상에 들어가는 조건 그대로 비교한다: 화풍 지시(image_look — 실사 스타일의 시네마틱·고대비 룩)와 인물 정책 접미사
# (apply_people_policy)를 붙인 프롬프트, 포맷별 치수(롱폼 3:2 · 쇼츠 2:3 · 캐러셀 1:1). 후보마다 장당 어림 단가와
# 걸린 시간을 같이 적는다. --look both 면 후보마다 화풍 지시 없음/있음 두 열을 만들어 그 효과만 따로 본다.
#
# 실행: services/content 에서
#   source secrets/env.sh && .venv/bin/python scripts/compare_images.py
#   .venv/bin/python scripts/compare_images.py --shape portrait               # 쇼츠(세로)
#   .venv/bin/python scripts/compare_images.py --limit 3                      # 프롬프트 3개만
#   .venv/bin/python scripts/compare_images.py --candidates cf:klein-4b,gemini:gemini-nano-banana-2.1@2K
#   .venv/bin/python scripts/compare_images.py --candidates fal:<owner>/<app>  # fal.ai 의 다른 모델(FAL_KEY)
#   .venv/bin/python scripts/compare_images.py --extra "유튜브=~/Downloads/yt"   # 다른 곳에서 만든 이미지 폴더
#                                                                              (파일 이름 순서 = 프롬프트 순서)
#   .venv/bin/python scripts/compare_images.py --prompts my_prompts.txt       # 한 줄에 프롬프트 하나(영어)
#   .venv/bin/python scripts/compare_images.py --candidates cf:klein-4b --look both   # 화풍 지시 없음/있음 나란히
#
# 후보 표기: cf:klein-4b · cf:schnell(현행 무료, 포털 키 필요) · local(맥미니 imagegen) ·
#           gemini:모델[@1K|2K] · openai:모델[@low|medium|high] · fal:owner/app
# 키: GEMINI_API_KEY(이미 있음) · OPENAI_API_KEY · FAL_KEY — 없는 후보는 이유와 함께 페이지에 남는다.
#
# 출력: ~/Downloads/popory_image_ab/<timestamp>/index.html
import argparse
import datetime
import html
import os
import sys
import time
from io import BytesIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests
from PIL import Image

from popory_content import image_providers as ip
from popory_content import worker
from popory_content.image_look import apply_look
from popory_content.image_review import apply_people_policy
from popory_content.jwt_signer import KeyMaterial, sign_for_portal
from popory_content.portal_client import PortalClient

# 책 리뷰 영상에 실제로 나오는 장면 유형을 고루 넣었다 — 시대 배경, 뒷모습 인물, 정물, 실내, 풍경, 썸네일.
PROMPTS = [
    "A 1970s Wall Street trading floor seen from a balcony, paper slips scattered across the floor, "
    "warm tungsten light, photorealistic, cinematic",
    "A lone man in a dark suit walking away down a long marble bank corridor, seen from behind, "
    "late afternoon light through tall windows, photorealistic, cinematic",
    "Close-up of a worn leather notebook filled with handwritten columns of figures beside a brass desk lamp, "
    "shallow depth of field, photorealistic, cinematic",
    "A 1980s supermarket aisle with shelves of colorful packaged goods and a shopping cart left in the middle, "
    "soft fluorescent light, photorealistic, cinematic",
    "Dawn over a quiet suburban street, a single bicycle leaning against a white fence, long shadows, "
    "photorealistic, cinematic",
    "A dramatic high-contrast view of a tall stack of old books on a dark table with one beam of light "
    "cutting through dust, cinematic background, no text",
]

DEFAULT_CANDIDATES = ["cf:klein-4b", "local", "gemini:gemini-nano-banana-2.1", "gemini:gemini-3.1-flash-lite-image",
                      "openai:gpt-image-2.5-flare@medium"]
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
THUMB_WIDTH = 720


class Skip(Exception):
    """후보 하나를 만들지 못한 이유."""


def portal_client() -> PortalClient:
    key_file, base = os.environ.get("POPORY_CONTENT_KEY_FILE"), os.environ.get("POPORY_PORTAL_API_BASE")
    if not key_file or not Path(key_file).exists() or not base:
        raise Skip("POPORY_CONTENT_KEY_FILE·POPORY_PORTAL_API_BASE 미설정 — 'source secrets/env.sh' 후 실행")
    material = KeyMaterial.load(Path(key_file))
    return PortalClient(base_url=base, token_provider=lambda: sign_for_portal(
        material, area=worker.WORKER_AREA, ttl_seconds=worker.TOKEN_TTL_SECONDS))


def describe(spec: str, shape: str) -> tuple[str, str]:
    """(표시 이름, 장당 단가 표기)."""
    if spec.startswith("cf:"):
        return f"Cloudflare {spec[3:]}" + (" (현행)" if spec == "cf:klein-4b" else ""), "$0 (무료 한도)"
    if spec == "local":
        return "맥미니 로컬 (현행 폴백)", "$0"
    cost = ip.cost_usd(spec, shape)
    return spec, "단가 미확인" if cost is None else f"약 ${cost:.3f}"


def make_generator(spec: str, shape: str):
    """프롬프트 → 이미지 바이트 함수. 준비가 안 됐으면 Skip(이유)."""
    if spec.startswith("cf:"):
        client = portal_client()
        model = spec[3:]
        return lambda p: client.post_for_bytes(worker.CF_AI_IMAGE_PATH,
                                               json=worker._cf_payload(p, model, None, shape))
    if spec == "local":
        def local(p: str) -> bytes:
            resp = requests.post(worker.IMAGEGEN_URL, json={"prompt": p}, timeout=worker.IMAGE_TIMEOUT_SECONDS)
            if resp.status_code >= 400:
                raise Skip(f"imagegen {resp.status_code}: {resp.text[:200]}")
            return resp.content
        return local
    try:
        env = ip.missing_key(spec)
    except ip.ImageProviderError as e:
        raise Skip(str(e)) from e
    if env:
        raise Skip(f"{env} 미설정")
    return lambda p: ip.generate(spec, p, shape)


def save_image(data: bytes, out_dir: Path, stem: str) -> tuple[str, str, tuple[int, int]]:
    """원본과 화면용 축소본을 저장한다. (원본 파일명, 축소본 파일명, 원본 치수). 깨진 바이트면 Skip."""
    try:
        im = Image.open(BytesIO(data))
        im.load()
    except Exception as e:  # noqa: BLE001
        raise Skip(f"이미지를 읽지 못함({len(data)}바이트)") from e
    ext = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}.get(im.format or "", ".png")
    full = out_dir / f"{stem}{ext}"
    full.write_bytes(data)
    thumb = im.convert("RGB")
    thumb.thumbnail((THUMB_WIDTH, THUMB_WIDTH))
    thumb_path = out_dir / f"{stem}_s.jpg"
    thumb.save(thumb_path, format="JPEG", quality=85)
    return full.name, thumb_path.name, im.size


def load_extra(spec: str) -> tuple[str, list[Path]]:
    name, _, raw = spec.partition("=")
    folder = Path(raw.strip()).expanduser()
    if not name.strip() or not folder.is_dir():
        raise Skip(f"--extra '{spec}': '이름=폴더' 형식이어야 하고 폴더가 있어야 합니다")
    files = sorted(p for p in folder.iterdir() if p.suffix.lower() in IMAGE_SUFFIXES)
    if not files:
        raise Skip(f"--extra '{spec}': 폴더에 이미지가 없습니다")
    return name.strip(), files


def build_index(prompts: list[str], columns: list[dict], failures: list[dict], shape: str, out_dir: Path) -> None:
    esc = html.escape
    head = "".join(
        f"<th><b class=who>{esc(c['name'])}</b><b class=tag></b><br><small class=who>{esc(c['cost'])}"
        + (f" · 평균 {c['avg_seconds']:.0f}초" if c.get("avg_seconds") else "")
        + (f" · {c['size'][0]}×{c['size'][1]}" if c.get("size") else "") + "</small></th>"
        for c in columns)
    n = max(1, len(columns))
    rows = ""
    for k, prompt in enumerate(prompts):
        cells = ""
        for c in columns:
            cell = c["cells"][k] if k < len(c["cells"]) else None
            if cell and cell.get("file"):
                cells += (f"<td><a href='{esc(cell['file'])}' target=_blank>"
                          f"<img loading=lazy src='{esc(cell['thumb'])}'></a></td>")
            else:
                cells += f"<td class=miss>{esc((cell or {}).get('error', '없음'))}</td>"
        rows += f"<tr><th class=p colspan={n}>{k + 1}. {esc(prompt)}</th></tr><tr>{cells}</tr>"
    fail_html = ""
    if failures:
        fail_rows = "".join(f"<tr><td>{esc(f['name'])}</td><td><code>{esc(f['reason'])}</code></td></tr>"
                            for f in failures)
        fail_html = ("<h2>만들지 못한 후보</h2><table class=f><tr><th>후보</th><th>이유</th></tr>"
                     f"{fail_rows}</table>")
    page = (
        "<meta charset='utf-8'><title>포포리 이미지 모델 비교</title>"
        "<style>body{font-family:system-ui;margin:1.5rem}"
        "table{border-collapse:collapse;width:100%;table-layout:fixed}"
        "td,th{border:1px solid #ccc;padding:.4rem;text-align:left;vertical-align:top}"
        "img{width:100%;display:block}small{color:#555;font-weight:400}"
        "th.p{background:#f6f6f6;font-weight:400}.miss{color:#a00;font-size:.85rem}"
        ".tag{display:none}body.blind .who{display:none}body.blind .tag{display:inline}"
        "table.f{table-layout:auto}button{font-size:1rem;padding:.4rem .9rem;margin:.6rem 0}</style>"
        "<h1>포포리 이미지 모델 비교</h1>"
        f"<p>화면 비율: <b>{esc(shape)}</b>. 영상에 들어가는 조건 그대로다(화풍 지시·인물 정책 접미사 포함). "
        "그림을 누르면 원본 크기로 열린다. 손·얼굴·글자 뭉개짐, 질감, 조명을 원본에서 볼 것.</p>"
        "<button id=blind>이름 가리고 보기</button>"
        f"<table id=t><tr>{head}</tr>{rows}</table>{fail_html}"
        "<script>document.getElementById('blind').onclick=function(){"
        "var on=document.body.classList.toggle('blind');"
        "[].forEach.call(document.querySelectorAll('.tag'),function(e,i){e.textContent=String.fromCharCode(65+i)});"
        "this.textContent=on?'이름 보기':'이름 가리고 보기'};</script>"
    )
    (out_dir / "index.html").write_text(page, encoding="utf-8")


def final_prompt(prompt: str, with_look: bool) -> str:
    """워커(_safe_image)가 모델에 보내는 것과 같은 프롬프트. 화풍 지시는 실사(photo) 것을 쓴다."""
    if with_look:
        prompt = apply_look(prompt, "photo", max_len=worker.CF_PROMPT_MAX - worker.LOOK_HEADROOM)
    return apply_people_policy(prompt)


def run(prompts: list[str], candidates: list[str], extras: list[str], shape: str, out_dir: Path,
        look: str = "on") -> tuple[int, int]:
    """(만든 장수, 실패 후보 수). look: on(영상과 같게 화풍 지시를 붙임) · off(예전 그대로) · both(두 열로 나란히)."""
    columns: list[dict] = []
    failures: list[dict] = []
    made = 0
    variants = [(spec, with_look) for spec in candidates
                for with_look in ((False, True) if look == "both" else (look != "off",))]
    for ci, (spec, with_look) in enumerate(variants, start=1):
        name, cost = describe(spec, shape)
        if look == "both":
            name += " · 화풍 지시 " + ("있음" if with_look else "없음")
        print(f"[{ci}/{len(variants)}] {name}")
        try:
            gen = make_generator(spec, shape)
        except Skip as e:
            failures.append({"name": name, "reason": str(e)})
            print(f"    ✗ {e}", file=sys.stderr)
            continue
        col = {"name": name, "cost": cost, "cells": [], "size": None}
        took: list[float] = []
        for k, prompt in enumerate(prompts, start=1):
            t0 = time.monotonic()
            try:
                data = gen(final_prompt(prompt, with_look))
                full, thumb, size = save_image(data, out_dir, f"c{ci}_p{k}")
            except Exception as e:  # noqa: BLE001 — 한 장 실패가 나머지를 막지 않게 한다
                col["cells"].append({"error": str(e)[:300]})
                print(f"    ✗ 프롬프트 {k}: {e}", file=sys.stderr)
                continue
            took.append(time.monotonic() - t0)
            col["cells"].append({"file": full, "thumb": thumb})
            col["size"] = size
            made += 1
            print(f"    → 프롬프트 {k}: {full} ({size[0]}×{size[1]}, {took[-1]:.0f}초)")
        if not took:
            failures.append({"name": name, "reason": next((c["error"] for c in col["cells"] if c.get("error")), "실패")})
            continue
        col["avg_seconds"] = sum(took) / len(took)
        columns.append(col)
    for ei, spec in enumerate(extras, start=1):
        try:
            name, files = load_extra(spec)
        except Skip as e:
            failures.append({"name": spec, "reason": str(e)})
            print(f"    ✗ {e}", file=sys.stderr)
            continue
        col = {"name": name, "cost": "다른 곳에서 만든 이미지", "cells": [], "size": None}
        for k, src in enumerate(files[:len(prompts)], start=1):
            try:
                full, thumb, size = save_image(src.read_bytes(), out_dir, f"x{ei}_p{k}")
            except Skip as e:
                col["cells"].append({"error": str(e)})
                continue
            col["cells"].append({"file": full, "thumb": thumb})
            col["size"] = size
            made += 1
        columns.append(col)
    build_index(prompts, columns, failures, shape, out_dir)
    return made, len(failures)


def main() -> None:
    ap = argparse.ArgumentParser(description="포포리 이미지 모델 비교")
    ap.add_argument("--candidates", help=f"후보 쉼표 구분 (기본: {','.join(DEFAULT_CANDIDATES)})")
    ap.add_argument("--shape", choices=sorted(ip.SHAPES), default="landscape", help="화면 비율(기본 landscape=롱폼)")
    ap.add_argument("--limit", type=int, help="앞에서부터 프롬프트 몇 개만")
    ap.add_argument("--prompts", help="프롬프트 파일(한 줄에 하나, 영어)")
    ap.add_argument("--look", choices=("on", "off", "both"), default="on",
                    help="화풍 지시(image_look): on=영상과 같게 붙임(기본) · off=붙이지 않음 · both=없음/있음 두 열")
    ap.add_argument("--extra", action="append", metavar="이름=폴더",
                    help="다른 곳에서 만든 이미지 폴더를 나란히 넣는다(파일 이름 순서 = 프롬프트 순서, 여러 번 가능)")
    args = ap.parse_args()

    prompts = list(PROMPTS)
    if args.prompts:
        prompts = [ln.strip() for ln in Path(args.prompts).expanduser().read_text(encoding="utf-8").splitlines()
                   if ln.strip()]
    if args.limit:
        prompts = prompts[:max(1, args.limit)]
    if not prompts:
        print("error: 프롬프트가 없습니다", file=sys.stderr)
        sys.exit(2)
    candidates = ([c.strip() for c in args.candidates.split(",") if c.strip()] if args.candidates
                  else list(DEFAULT_CANDIDATES))
    paid = [(c, ip.cost_usd(c, args.shape)) for c in candidates if not c.startswith("cf:") and c != "local"]
    per_candidate = 2 if args.look == "both" else 1          # both 는 후보마다 두 번 만든다
    known = sum(cost for _, cost in paid if cost) * len(prompts) * per_candidate
    unknown = [c for c, cost in paid if cost is None]
    print(f"포포리 이미지 모델 비교 — 후보 {len(candidates)}개 × 프롬프트 {len(prompts)}개 ({args.shape}"
          f", 화풍 지시 {args.look})")
    print(f"  유료 후보 예상 비용: 약 ${known:.2f}" + (f" + 단가 미확인 {', '.join(unknown)}" if unknown else ""))

    out_dir = Path.home() / "Downloads" / "popory_image_ab" / datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)
    made, failed = run(prompts, candidates, args.extra or [], args.shape, out_dir, look=args.look)
    print(f"\n이미지 {made}장 · 만들지 못한 후보 {failed}개")
    print(f"결과: open {out_dir}/index.html")
    if not made:
        sys.exit(1)


if __name__ == "__main__":
    main()
