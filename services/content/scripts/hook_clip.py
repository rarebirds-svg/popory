# 첫 장면용 짧은 영상 클립 — 정지 이미지 한 장을 실제로 움직이는 영상으로 만든다(Gemini API 의 Veo, 이미지→영상).
#
# 지금 영상은 그림 한 장을 줌·패닝으로만 움직인다. 시청자가 떠날지 정하는 첫 몇 초만이라도 실제 움직임을
# 넣었을 때 얼마나 달라 보이는지, 얼마가 드는지 먼저 확인하는 도구다(영상 조립에는 아직 연결하지 않았다).
#
# 실행: services/content 에서
#   source secrets/env.sh && .venv/bin/python scripts/hook_clip.py --image ~/Downloads/scene0.png \
#       --prompt "slow push-in, dust drifting in the light beam, pages moving slightly"
#   .venv/bin/python scripts/hook_clip.py --image a.png --prompt "..." --portrait          # 쇼츠(9:16)
#   .venv/bin/python scripts/hook_clip.py --image a.png --prompt "..." --seconds 8 --resolution 1080p
#   .venv/bin/python scripts/hook_clip.py --image a.png --prompt "..." --model veo-3.1-fast-generate-preview
#
# 비용(공식 가격표, Gemini API 는 소리가 항상 켜져 '영상+소리' 단가): Veo 3.1 Lite 720p 초당 $0.05 ·
# 1080p 초당 $0.08. 6초 720p 한 편 = 약 $0.30. 실행 전에 예상 비용을 보여 주고 --yes 가 있어야 만든다.
#
# 출력: ~/Downloads/popory_hook_clip/<timestamp>.mp4 (소리는 빼고 저장 — 영상에는 내레이션이 따로 들어간다)
import argparse
import datetime
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from popory_content import image_providers as ip
from popory_content.video import FFMPEG_BIN

MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}


def estimate(model: str, resolution: str, seconds: int) -> "float | None":
    per_sec = ip.VEO_PRICE_PER_SEC.get((model, resolution))
    return None if per_sec is None else round(per_sec * seconds, 2)


def main() -> None:
    ap = argparse.ArgumentParser(description="정지 이미지 → 첫 장면 영상 클립")
    ap.add_argument("--image", required=True, help="시작 이미지(PNG·JPG·WEBP)")
    ap.add_argument("--prompt", required=True, help="움직임 묘사(영어 권장) — 카메라·사물의 움직임만 짧게")
    ap.add_argument("--portrait", action="store_true", help="쇼츠용 세로(9:16)")
    ap.add_argument("--seconds", type=int, choices=(4, 6, 8), default=6)
    ap.add_argument("--resolution", choices=("720p", "1080p"), default="720p")
    ap.add_argument("--model", default="veo-3.1-lite-generate-preview")
    ap.add_argument("--yes", action="store_true", help="예상 비용을 확인했고 실제로 만든다")
    args = ap.parse_args()

    src = Path(args.image).expanduser()
    mime = MIME.get(src.suffix.lower())
    if not src.is_file() or not mime:
        print(f"error: 이미지 파일이 없거나 형식을 모릅니다: {src}", file=sys.stderr)
        sys.exit(2)
    cost = estimate(args.model, args.resolution, args.seconds)
    shape = "세로 9:16" if args.portrait else "가로 16:9"
    print(f"{args.model} · {shape} · {args.resolution} · {args.seconds}초 — 예상 비용 "
          + (f"약 ${cost:.2f}" if cost is not None else "단가 미확인(요금표 확인)"))
    if not args.yes:
        print("만들려면 같은 명령에 --yes 를 붙이세요.")
        return
    try:
        video = ip.image_to_video(src.read_bytes(), args.prompt, model=args.model, portrait=args.portrait,
                                  seconds=args.seconds, resolution=args.resolution, mime=mime)
    except ip.ImageProviderError as e:
        print(f"error: 만들지 못했습니다 — {e}", file=sys.stderr)
        sys.exit(1)
    out_dir = Path.home() / "Downloads" / "popory_hook_clip"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    raw = out_dir / f"{stamp}_raw.mp4"
    raw.write_bytes(video)
    out = out_dir / f"{stamp}.mp4"
    # 생성 모델이 붙인 소리는 뺀다 — 영상에는 내레이션이 따로 들어간다.
    done = subprocess.run([FFMPEG_BIN, "-y", "-loglevel", "error", "-i", str(raw), "-an", "-c:v", "copy", str(out)])
    if done.returncode == 0:
        raw.unlink(missing_ok=True)
    else:
        out = raw
    print(f"결과: open {out}")


if __name__ == "__main__":
    main()
