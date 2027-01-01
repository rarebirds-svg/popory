# 영상 생성 — claude 대본(generate_scenes) + macOS say + Pillow 텍스트카드 + ffmpeg 슬라이드쇼(render_video).
import functools
import math
import os
import re
import shutil
import subprocess
import sys
import textwrap
import wave
import zlib
from array import array
from io import BytesIO
from pathlib import Path
from typing import Any, NamedTuple

from PIL import Image, ImageDraw, ImageFilter, ImageFont
from PIL.PngImagePlugin import PngInfo

from popory_content.generate import run_claude_cli, model_for, effort_for
from popory_content.hook_check import check_hook
from popory_content.script_review import review_script
from popory_content.subtitles import scene_offsets, Cue
from popory_content.youtube_rules import attach_chapters, check_package, normalize_tags
from popory_content.rerender import scene_records
from popory_content import dialogue
from popory_content import sync_check
from popory_content import gemini_tts
from popory_content import tts as _tts
from popory_content.options import DEFAULT_FALLBACK_VOICE, FALLBACK_VOICE
from popory_content.tts import synthesize, spoken_text, voice_family
from popory_content.video_prompt import build_video_system_prompt, build_video_user_message
from popory_content.video_contract import parse_video

SAY_BIN = shutil.which("say") or "/usr/bin/say"
FFMPEG_BIN = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
# 장면 목소리 맞추기용 ffmpeg — rubberband(포먼트 보존 음높이 보정)가 든 빌드여야 한다. Homebrew 기본 ffmpeg(8.x)는
# 2026-01 부터 기능을 줄인 빌드라 rubberband 가 없고, ffmpeg-full(keg-only — PATH 에 안 잡힌다)에만 있다.
MATCH_FFMPEG_BIN = (os.environ.get("POPORY_MATCH_FFMPEG_BIN")
                    or next((p for p in ("/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg",) if os.path.exists(p)), None)
                    or FFMPEG_BIN)
FFPROBE_BIN = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
SAY_VOICE = "Yuna"
FONT_PATH = "/System/Library/Fonts/AppleSDGothicNeo.ttc"
FONT_INDEX_BOLD = 6  # .ttc 안의 Bold face 인덱스(0=Regular, 2=Medium, 4=SemiBold, 6=Bold)
LANDSCAPE_W, LANDSCAPE_H = 1920, 1080
PORTRAIT_W, PORTRAIT_H = 1080, 1920
THUMB_W, THUMB_H = 1280, 720
# H.264 품질/용량 상한. **렌더 해상도 그대로 내보낸다.** 쇼츠를 540×960으로 줄여 내보내던
# 예전 방식은 유튜브가 폰 화면으로 되키우면서 구워 넣은 헤드라인·자막을 뭉갰다 — 글리프
# 가장자리는 고주파라 축소→확대에 가장 먼저 무너진다. 용량은 maxrate가 잡으므로 축소로
# 얻는 것도 없었다(60초 쇼츠는 상한을 다 써도 100MB 한도의 한참 아래다).
# 롱폼은 10분까지 가므로 Cloudflare 업로드 한도(100MB) 안에 들어오려면 상한이 빡빡하고,
# 쇼츠는 60초라 같은 한도 안에서 훨씬 후하게 줄 수 있다. 둘을 나눠 잡는 이유다. env로 튜닝.
_LONGFORM_CRF = os.environ.get("POPORY_VIDEO_CRF", "28")
_LONGFORM_MAXRATE = os.environ.get("POPORY_VIDEO_MAXRATE", "1200k")
_SHORTS_CRF = os.environ.get("POPORY_SHORTS_CRF", "23")
_SHORTS_MAXRATE = os.environ.get("POPORY_SHORTS_MAXRATE", "6000k")
THUMB_PW, THUMB_PH = 1080, 1920
BG = (11, 31, 58)
HEAD_COLOR = (255, 255, 255)
BODY_COLOR = (223, 231, 245)
TMP = Path("/tmp")
BGM_DIR = Path(__file__).resolve().parent.parent / "assets" / "bgm"
# 헤드라인 왼쪽 포포리 책방 로고. 원본이 108×108이라 그보다 크게 쓰면 뭉개진다.
LOGO_PATH = Path(__file__).resolve().parent.parent / "assets" / "logo.png"
LOGO_X, LOGO_Y = 80, 62
LOGO_SIZE, LOGO_SIZE_PORTRAIT = 96, 76
LOGO_GAP = 22  # 로고와 챕터 제목 사이 여백
# 배경음악 사용 여부. 새 BGM 선정 전까지 꺼둠(2026-07-03 요청). 재활성은 env POPORY_BGM_ENABLED=1 또는 기본값을 "1"로.
BGM_ENABLED = os.environ.get("POPORY_BGM_ENABLED", "0") == "1"
# BGM 분위기 전환 — 전반부(사례·긴장)는 단조 패드, 후반부(교훈·지혜)는 장조 패드로 한 번 바꾼다.
# 파일명으로 분류한다: 단조(`min`, `_am`)면 tense, 나머지(bright·hope·calm·warm_c)는 warm.
# 한쪽 버킷이 비면 예전처럼 한 곡을 끝까지 깐다.
BGM_SWITCH_RATIO = float(os.environ.get("POPORY_BGM_SWITCH_RATIO", "0.55"))
BGM_XFADE_SECONDS = 4.0
# 그래픽 카드(명언·핵심 요약). 장면 앞에 어두운 배경의 카드 클립을 끼워 일러스트 반복을 끊는다.
CARDS_ENABLED = os.environ.get("POPORY_CARDS", "1") != "0"
CARD_SECONDS = float(os.environ.get("POPORY_CARD_SECONDS", "3.5"))
CARD_BG = (12, 13, 18)
CARD_ACCENT = (232, 197, 120)
# 카드가 뜰 때 곁들일 효과음(차임). 없으면 무음 — 파일 유무로만 켜진다.
SFX_DIR = Path(__file__).resolve().parent.parent / "assets" / "sfx"
CARD_SFX = SFX_DIR / "chime.mp3"
# 차임 끝을 CARD_SFX_FADE_S 에 걸쳐 줄여, 다음 장면으로 넘어가는 크로스페이드가 시작되기 CARD_SFX_QUIET_S
# 전부터는 완전히 조용하게 한다(_card_clip).
CARD_SFX_FADE_S = 1.0
CARD_SFX_QUIET_S = 0.3
# 장면→카드 전환은 카드 오디오를 페이드인하지 않으므로(_xfade_graph c2=nofade) 첫 샘플이 0 이 아닌 효과음이면 전환
# 순간 '틱' 한다 — 처음 5ms 만 키워 들어간다(종소리 어택은 그대로).
CARD_SFX_ATTACK_S = 0.005


class VideoError(Exception):
    """영상 생성 실패(say/ffmpeg/ffprobe/폰트 오류)."""


def _bufsize(maxrate: str) -> str:
    """VBV 버퍼는 maxrate의 2배. env로 maxrate만 바꿔도 짝이 어긋나지 않게 파생시킨다."""
    try:
        return f"{int(maxrate.rstrip('kK')) * 2}k"
    except ValueError:
        return maxrate


def _x264_q(portrait: bool = False) -> list[str]:
    """포맷별 H.264 품질 인자. 쇼츠는 길이 상한이 짧아 롱폼보다 후한 비트레이트를 쓴다."""
    crf, maxrate = (_SHORTS_CRF, _SHORTS_MAXRATE) if portrait else (_LONGFORM_CRF, _LONGFORM_MAXRATE)
    return ["-crf", crf, "-maxrate", maxrate, "-bufsize", _bufsize(maxrate)]


def generate_scenes(*, topic: str, sources: list[dict[str, Any]], style_samples: list[str],
                    job_id: str = "adhoc", scene_count: int = 8,
                    image_style_kw: str = "photorealistic, cinematic",
                    system_prompt_builder=None, user_msg_builder=None,
                    feature: str = "video_script", script_parser=None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    sp_builder = system_prompt_builder or build_video_system_prompt
    um_builder = user_msg_builder or build_video_user_message
    # 장면 안 컷 전환은 롱폼만(쇼츠는 장면이 짧다). 꺼져 있으면 인자를 넘기지 않아 프롬프트가 예전과 같다.
    extra = {"shots_max": SCENE_SHOTS_MAX} if feature == "video_script" and SCENE_SHOTS_MAX > 1 else {}
    sp = sp_builder(style_samples, scene_count=scene_count, image_style_kw=image_style_kw, **extra)
    um = um_builder(topic, sources)
    # 롱폼과 쇼츠는 대본 성격이 달라 어드민에서 따로 고를 수 있다(feature 로 갈린다).
    # 엔딩 CTA 보장은 롱폼만 — 쇼츠는 60초 안에 CTA 를 넣지 않는다.
    parse = functools.partial(script_parser or parse_video, ending_cta=(feature == "video_script"))
    return run_claude_cli(system_prompt=sp, user_msg=um, parse=parse, job_id=job_id,
                          model=model_for(feature), effort=effort_for(feature))


_DYLD_MISSING = re.compile(r"Library not loaded:\s*(\S+)")
_DYLIB_NAME = re.compile(r"(lib[\w.+-]+\.dylib)")


def _tool_failure(name: str, returncode: int, stderr: str, tail: int = 300) -> str:
    """외부 도구(ffmpeg·ffprobe) 실패 메시지. 실행 파일이 **아예 뜨지 못한** 경우(동적 라이브러리 누락)는 원인과 조치를 말한다.

    2026-10-27 Homebrew 가 x265 를 4.3 으로 올리면서 ffmpeg 가 링크한 libx265.216.dylib 이 사라져, ffprobe 가 시작하자마자
    abort(exit -6)했다. 예전 메시지는 stderr 꼬리만 잘라 'mebrew/opt/x265/...' 처럼 핵심 줄(Library not loaded)이 잘려
    나갔고, 포털은 '일시적인 문제' 로 안내해 다시 시도만 반복됐다 — 고장은 맥미니에서 고쳐야 풀린다."""
    err = stderr or ""
    if "Library not loaded" in err or ("dyld" in err and ".dylib" in err):
        m = _DYLD_MISSING.search(err) or _DYLIB_NAME.search(err)
        lib = Path(m.group(1)).name if m else "알 수 없음"
        return (f"{name} 실행 불가 — 영상 도구 라이브러리 누락({lib}). Homebrew 업그레이드로 ffmpeg 링크가 깨졌습니다. "
                f"맥미니에서 `brew upgrade ffmpeg`(안 되면 `brew reinstall ffmpeg`) 후 다시 시도하세요.")
    return f"{name} exit {returncode}: {err[-tail:]}"


# 외부 도구가 멈췄을 때 끊는 시간. 2026-12-28 장면 렌더 중 ffmpeg 가 내부 스레드 교착으로 39시간 서 있었고, 워커는 한 번에
# 한 작업만 하므로 뒤의 작업까지 모두 막혔다. 정상 소요는 장면 하나 최대 6초, 14분짜리 영상 합치기 63초(2026-12 실측)라
# 약 10배를 둔다. 그 작업은 처음부터 다시 돌리자 끝까지 갔으므로 한 번만 더 해 보고, 또 멈추면 그 작업만 실패시킨다.
TOOL_TIMEOUT_SECONDS = 600
PROBE_TIMEOUT_SECONDS = 60
TOOL_ATTEMPTS = 2


def _run_tool(cmd: list[str], timeout: float, attempts: int = TOOL_ATTEMPTS) -> "subprocess.CompletedProcess[str]":
    """외부 도구를 제한 시간 안에서 돌린다. 시간을 넘기면 subprocess.run 이 프로세스를 죽이고, 다시 해 본 뒤 VideoError."""
    name = Path(cmd[0]).name
    for attempt in range(1, attempts + 1):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            print(f"[{name}] {timeout}초 동안 끝나지 않아 종료 ({attempt}/{attempts}) → {cmd[-1]}",
                  file=sys.stderr, flush=True)
    raise VideoError(f"{name} 응답 없음 — {timeout}초 제한을 {attempts}번 넘겨 중단했습니다.")


def _run(cmd: list[str], timeout: "float | None" = None, attempts: int = TOOL_ATTEMPTS) -> None:
    r = _run_tool(cmd, timeout or TOOL_TIMEOUT_SECONDS, attempts)
    if r.returncode != 0:
        raise VideoError(_tool_failure(Path(cmd[0]).name, r.returncode, r.stderr, tail=400))


def _duration(path: Path) -> float:
    r = _run_tool(
        [FFPROBE_BIN, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        PROBE_TIMEOUT_SECONDS,
    )
    if r.returncode != 0:
        raise VideoError(_tool_failure("ffprobe", r.returncode, r.stderr))
    return float(r.stdout.strip())


def media_tools_problem() -> "str | None":
    """ffmpeg·ffprobe 가 실행되는지 -version 으로 확인한다. 정상이면 None, 아니면 사람이 읽을 원인.

    영상 작업은 대본(claude)·이미지(Cloudflare 뉴런)를 다 만든 뒤에야 ffprobe 를 처음 부른다. 도구가 고장 난 채로 돌면
    작업마다 사용량만 쓰고 실패한다(2026-10-27~28 영상·쇼츠 4건 이상). 생성 전에 한 번 확인해 바로 실패시키는 데 쓴다."""
    for name, binary in (("ffmpeg", FFMPEG_BIN), ("ffprobe", FFPROBE_BIN)):
        try:
            r = subprocess.run([binary, "-hide_banner", "-version"], capture_output=True, text=True, timeout=20)
        except FileNotFoundError:
            return f"{name} 없음({binary}) — 맥미니에 ffmpeg 가 설치돼 있지 않습니다(`brew install ffmpeg`)."
        except (OSError, subprocess.SubprocessError) as e:
            return f"{name} 확인 실패: {str(e)[:160]}"
        if r.returncode != 0:
            return _tool_failure(name, r.returncode, (r.stderr or "") + (r.stdout or ""), tail=200)
    return None


def _cover(im: Image.Image, w: int, h: int, sharpen: bool = False) -> Image.Image:
    """이미지를 w×h 를 꽉 채우도록 비율 유지 크롭.

    sharpen=True(장면 배경)면 **확대될 때만** Lanczos 로 키우고 언샤프 마스크로 가장자리를 되살린다 — 생성 원본
    (1536×1024)을 1920 폭으로 키우면 썸네일(같은 원본을 1280 으로 줄임)보다 눈에 띄게 흐리다(BG_SHARPEN 주석)."""
    scale = max(w / im.width, h / im.height)
    nw, nh = int(im.width * scale), int(im.height * scale)
    if sharpen and scale > 1.0 and BG_SHARPEN > 0:
        im = im.resize((nw, nh), Image.LANCZOS)
        im = im.filter(ImageFilter.UnsharpMask(radius=2, percent=BG_SHARPEN, threshold=2))
    else:
        im = im.resize((nw, nh))
    left, top = (nw - w) // 2, (nh - h) // 2
    return im.crop((left, top, left + w, top + h))


def _image_size(bg_bytes: bytes | None) -> tuple[int, int] | None:
    """배경 바이트의 원본 크기. 없거나 깨졌으면 None(패닝 여유 계산에서 0으로 취급)."""
    if not bg_bytes:
        return None
    try:
        return Image.open(BytesIO(bg_bytes)).size
    except Exception:  # noqa: BLE001 — 깨진 바이트는 단색 폴백 경로와 동일하게 처리
        return None


def _scrim_bottom(img: Image.Image, w: int = LANDSCAPE_W, h: int = LANDSCAPE_H) -> None:
    """하단 그라데이션 스크림(아래로 갈수록 어두움)으로 캡션 가독성 확보."""
    grad_h = int(h * (SCRIM_RATIO_PORTRAIT if h > w else SCRIM_RATIO_LANDSCAPE))
    grad = Image.new("L", (1, grad_h))
    for y in range(grad_h):
        grad.putpixel((0, y), int(190 * y / grad_h))
    grad = grad.resize((w, grad_h))
    black = Image.new("RGB", (w, grad_h), (0, 0, 0))
    img.paste(black, (0, h - grad_h), grad)


# 화면 고정 하단 스크림이 덮는 높이 비율. 쇼츠는 자막을 화면 중간 약간 아래로 올렸으므로(SUB_Y_PORTRAIT)
# 그 자리까지 그라데이션이 닿도록 더 높게 깐다.
SCRIM_RATIO_LANDSCAPE, SCRIM_RATIO_PORTRAIT = 0.4, 0.5


def _render_scrim_png(out_png: Path, portrait: bool = False) -> None:
    """하단 스크림을 투명 PNG로 렌더(zoompan·crop 뒤 오버레이용).
    배경에 구워두면 패닝할 때 스크림이 배경과 함께 밀려 자막 뒤가 밝아진다 — 화면에 고정해야 한다."""
    w = PORTRAIT_W if portrait else LANDSCAPE_W
    h = PORTRAIT_H if portrait else LANDSCAPE_H
    grad_h = int(h * (SCRIM_RATIO_PORTRAIT if portrait else SCRIM_RATIO_LANDSCAPE))
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    band = Image.new("RGBA", (w, grad_h), (0, 0, 0, 255))
    alpha = Image.new("L", (1, grad_h))
    for y in range(grad_h):
        alpha.putpixel((0, y), int(190 * y / grad_h))
    band.putalpha(alpha.resize((w, grad_h)))
    img.paste(band, (0, h - grad_h))
    img.save(out_png)


def _render_card(title: str, subtitle: str, out_png: Path, bg_image_bytes: bytes | None = None,
                 portrait: bool = False, canvas: tuple[int, int] | None = None,
                 scrim: bool = True) -> None:
    """배경 카드. canvas를 주면 그 크기로 커버 크롭한다(패닝 여유를 남긴 확장 캔버스).
    scrim=False면 하단 그라데이션을 굽지 않는다 — 패닝 시엔 _render_scrim_png로 화면에 고정한다."""
    w, h = canvas or ((PORTRAIT_W, PORTRAIT_H) if portrait else (LANDSCAPE_W, LANDSCAPE_H))
    img = None
    has_bg = False
    if bg_image_bytes:
        try:
            src = Image.open(BytesIO(bg_image_bytes))
            # 재렌더는 예전 렌더가 남긴 이 PNG 를 배경으로 다시 넣는다 — 이미 선명화한 그림을 또 선명화하면 가장자리에
            # 밝은 띠가 생기므로 표시가 있으면 건너뛴다.
            img = _cover(src.convert("RGB"), w, h, sharpen=_BG_DONE_TAG not in src.info)
            has_bg = True
            if scrim:
                _scrim_bottom(img, w, h)
        except Exception:  # noqa: BLE001 — 깨진 이미지 바이트는 단색 폴백(작업 전체 크래시 방지)
            img = None
            has_bg = False
    if img is None:
        img = Image.new("RGB", (w, h), BG)
    d = ImageDraw.Draw(img)
    if portrait:
        # 세로 화면: 폰트 축소 + 줄 너비 한국어 기준으로 제한
        title_font = ImageFont.truetype(FONT_PATH, 48)
        sub_font = ImageFont.truetype(FONT_PATH, 46)
        title_wrap, sub_wrap = 16, 18
        sub_y = h - 320  # Shorts UI 오버레이 영역 위
    else:
        title_font = ImageFont.truetype(FONT_PATH, 56)
        sub_font = ImageFont.truetype(FONT_PATH, 64)
        title_wrap, sub_wrap = 22, 30
        sub_y = h - 240
    t = "\n".join(textwrap.wrap(title, width=title_wrap)) or " "
    d.multiline_text((80, 70), t, font=title_font, fill=HEAD_COLOR, anchor="la", align="left", spacing=10)
    s = "\n".join(textwrap.wrap(subtitle, width=sub_wrap)) or " "
    d.multiline_text((w / 2, sub_y), s, font=sub_font, fill=(255, 255, 255), anchor="ma", align="center", spacing=14)
    info = PngInfo()
    if has_bg:
        info.add_text(_BG_DONE_TAG, "1")
    img.save(out_png, pnginfo=info)


def _logo_circle(size: int) -> Image.Image | None:
    """로고를 원형으로 잘라 size×size RGBA로 반환. 원본이 알파 없는 검정 배경 정사각형이라
    그대로 얹으면 밝은 장면에서 검은 사각형이 드러난다 — 채널 아바타처럼 원형으로 마스킹한다.
    파일이 없거나 깨졌으면 None(헤드라인은 글자만 그린다)."""
    try:
        logo = Image.open(LOGO_PATH).convert("RGBA")
    except Exception:  # noqa: BLE001 — 로고 없음/깨짐은 영상 전체를 막지 않는다
        return None
    logo = _cover(logo.convert("RGB"), size, size).convert("RGBA")
    mask = Image.new("L", (size * 4, size * 4), 0)     # 4배로 그린 뒤 축소 → 계단 없는 원
    ImageDraw.Draw(mask).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    logo.putalpha(mask.resize((size, size), Image.LANCZOS))
    return logo


def _render_headline_png(title: str, out_png: Path, portrait: bool = False) -> None:
    """헤드라인 캡션을 투명 PNG로 렌더(zoompan 위에 좌상단 고정 오버레이용 — 줌에 끌려다니지 않게).
    왼쪽에 포포리 책방 로고를 두고 그 오른쪽에 챕터 제목을 세로 중앙 맞춤으로 그린다."""
    w = PORTRAIT_W if portrait else LANDSCAPE_W
    h = PORTRAIT_H if portrait else LANDSCAPE_H
    size = LOGO_SIZE_PORTRAIT if portrait else LOGO_SIZE
    font_size = 58 if portrait else 68
    title_wrap = 14 if portrait else 21
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    logo = _logo_circle(size)
    if logo is not None:
        img.alpha_composite(logo, (LOGO_X, LOGO_Y))
        text_x = LOGO_X + size + LOGO_GAP
    else:
        text_x = LOGO_X
    title_font = ImageFont.truetype(FONT_PATH, font_size, index=FONT_INDEX_BOLD)
    d = ImageDraw.Draw(img)
    t = "\n".join(textwrap.wrap(title, width=title_wrap)) or " "
    # 제목 첫 줄 중심을 로고 중심에 맞춘다(로고가 없으면 예전 위치 그대로).
    text_y = LOGO_Y + size // 2 if logo is not None else LOGO_Y + font_size // 2
    # 자막과 같은 검정 외곽선. 헤드라인은 스크림 밖(좌상단)이라 배경이 밝으면 흰 글씨가
    # 그대로 묻힌다 — 굵게 키워도 마찬가지여서 외곽선이 있어야 배경과 무관하게 읽힌다.
    d.multiline_text((text_x, text_y), t, font=title_font, fill=HEAD_COLOR,
                     anchor="lm", align="left", spacing=10,
                     stroke_width=3, stroke_fill=(0, 0, 0, 230))
    img.save(out_png)


def _render_graphic_card_png(card: dict[str, Any], out_png: Path, portrait: bool = False) -> None:
    """명언·숫자·핵심 요약 카드를 어두운 배경 + 큰 글씨로 렌더한다(카드 클립의 배경).
    quote: 큰 따옴표 + 문장 + 출처 줄. stat: 큰 숫자 + 설명 한 줄. keypoints: 제목 + 번호 매긴 항목.
    상단엔 브랜드 키커."""
    w, h = (PORTRAIT_W, PORTRAIT_H) if portrait else (LANDSCAPE_W, LANDSCAPE_H)
    img = Image.new("RGB", (w, h), CARD_BG)
    d = ImageDraw.Draw(img)
    kicker_font = ImageFont.truetype(FONT_PATH, 40 if portrait else 44)
    d.text((w / 2, 110 if portrait else 96), "포포리 책방", font=kicker_font, fill=CARD_ACCENT, anchor="ma")
    # 키커 아래 짧은 액센트 선
    d.rectangle((w / 2 - 40, (170 if portrait else 156), w / 2 + 40, (174 if portrait else 160)), fill=CARD_ACCENT)
    if card.get("type") == "quote":
        body_font = ImageFont.truetype(FONT_PATH, 66 if portrait else 84, index=FONT_INDEX_BOLD)
        wrap = 12 if portrait else 18
        lines = "\n".join(textwrap.wrap(str(card.get("text", "")), width=wrap)) or " "
        d.multiline_text((w / 2, h / 2 - (40 if card.get("source") else 0)), f"“{lines}”",
                         font=body_font, fill=(255, 255, 255), anchor="mm", align="center", spacing=22)
        if card.get("source"):
            src_font = ImageFont.truetype(FONT_PATH, 40 if portrait else 46)
            d.text((w / 2, h - (420 if portrait else 200)), f"— {card['source']}", font=src_font,
                   fill=(200, 205, 215), anchor="ma")
    elif card.get("type") == "stat":
        # 숫자 하나를 화면에서 가장 크게. 글자 수가 늘면 폭을 넘지 않게 크기를 줄인다(여백 포함 화면 폭의 80%).
        value = str(card.get("value", ""))
        size = 200 if portrait else 260
        value_font = ImageFont.truetype(FONT_PATH, size, index=FONT_INDEX_BOLD)
        while size > 80 and d.textlength(value, font=value_font) > w * 0.8:
            size -= 12
            value_font = ImageFont.truetype(FONT_PATH, size, index=FONT_INDEX_BOLD)
        d.text((w / 2, h / 2 - (40 if card.get("label") else 0)), value, font=value_font,
               fill=CARD_ACCENT, anchor="mm")
        if card.get("label"):
            label_font = ImageFont.truetype(FONT_PATH, 52 if portrait else 60)
            label = "\n".join(textwrap.wrap(str(card["label"]), width=14 if portrait else 24))
            d.multiline_text((w / 2, h / 2 + size / 2 + 30), label, font=label_font,
                             fill=(230, 234, 240), anchor="ma", align="center", spacing=14)
    else:
        title_font = ImageFont.truetype(FONT_PATH, 64 if portrait else 80, index=FONT_INDEX_BOLD)
        item_font = ImageFont.truetype(FONT_PATH, 54 if portrait else 66)
        items = [str(x) for x in card.get("items", [])]
        line_h = 96 if portrait else 110
        block_h = line_h * len(items)
        top = h / 2 - block_h / 2
        if card.get("title"):
            d.text((w / 2, top - (120 if portrait else 140)), str(card["title"]), font=title_font,
                   fill=(255, 255, 255), anchor="ma")
        for n, item in enumerate(items, 1):
            d.text((w / 2, top + (n - 1) * line_h), f"{n}. {item}", font=item_font,
                   fill=(230, 234, 240), anchor="ma")
    img.save(out_png)


def _card_clip(card: dict[str, Any], index: int, work: Path, portrait: bool = False,
               seconds: float = CARD_SECONDS) -> Path:
    """카드 PNG 를 seconds 동안 정지 화면으로 보여주는 클립. 오디오는 차임 효과음(assets/sfx/chime.mp3,
    있을 때만) 아니면 무음 — 장면 오디오와 같은 24kHz 모노로 맞춰 acrossfade 가 깨지지 않게 한다.
    글자 카드는 정지가 자연스럽고 3~4초라 켄번스를 걸지 않는다."""
    png = work / f"card_{index}.png"
    _render_graphic_card_png(card, png, portrait=portrait)
    clip = work / f"card_{index}.mkv"
    seconds = _frame_align(seconds)
    afilt = _clip_audio_chain("[1:a]", seconds)
    if CARD_SFX.exists():
        audio_in = ["-i", str(CARD_SFX)]
        # 차임 여운은 다음 장면으로 넘어가는 크로스페이드(XFADE_TD)가 시작되기 전에 무음까지 줄인다. 예전엔 차임이 길면
        # 카드 끝에서 그냥 잘린 여운이 크로스페이드로 내레이션 첫머리에 얹혀 첫 단어와 겹쳤고, 싱크 점검도 그 장면 첫
        # 발화 시작을 찾지 못해 첫 숨 뒤 소리를 시작으로 잡았다(로컬 재현: 카드 뒤 첫 자막 +743ms).
        end = max(0.0, seconds - XFADE_TD - CARD_SFX_QUIET_S)
        start = max(0.0, end - CARD_SFX_FADE_S)
        afilt += (f",afade=t=in:d={CARD_SFX_ATTACK_S}"
                  f",afade=t=out:st={start:.3f}:d={max(0.05, end - start):.3f}")
    else:
        audio_in = ["-f", "lavfi", "-i", f"anullsrc=channel_layout=mono:sample_rate={AUDIO_RATE}"]
    afilt += "[a]"
    # 오디오는 PCM, 길이는 영상·오디오 모두 프레임 경계로 정확히(_frame_align) — 이어 붙일 때 어긋남이 쌓이지 않게.
    _run([
        FFMPEG_BIN, "-y", "-loop", "1", "-i", str(png), *audio_in,
        "-filter_complex", f"[0:v]format=yuv420p[v];{afilt}",
        "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", str(FPS), *_x264_q(portrait), "-t", f"{seconds:.6f}",
        "-c:a", "pcm_s16le", str(clip),
    ])
    return clip


def render_thumbnail(copy: str | None, image_prompt: str | None, out_jpg: Path,
                     portrait: bool = False, image_fetcher=None) -> Path | None:
    """전용 카피·배경으로 유튜브 썸네일 JPEG 생성. copy/image_prompt 없으면 None."""
    if not copy or not image_prompt:
        return None
    w, h = (THUMB_PW, THUMB_PH) if portrait else (THUMB_W, THUMB_H)
    img = None
    if image_fetcher is not None:
        try:
            b = image_fetcher(image_prompt)
            if b:
                img = _cover(Image.open(BytesIO(b)).convert("RGB"), w, h)
        except Exception:  # noqa: BLE001 — 깨진/실패 이미지는 단색 폴백
            img = None
    if img is None:
        img = Image.new("RGB", (w, h), BG)
    # 전체 어두운 스크림으로 카피 가독성 확보
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 90))
    img = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")
    d = ImageDraw.Draw(img)
    # 시니어(50대+) 시청자 가독성 위해 카피를 크게 — 폰트 확대 + 줄당 6자로 좁혀 폭 안전 확보
    font_size = 175 if portrait else 200
    font = ImageFont.truetype(FONT_PATH, font_size)
    wrap = 6
    lines = "\n".join(textwrap.wrap(copy, width=wrap)) or " "
    d.multiline_text((w / 2, h / 2), lines, font=font, fill=(255, 255, 255), anchor="mm",
                     align="center", spacing=16, stroke_width=font_size // 18, stroke_fill=(0, 0, 0))
    img.save(out_jpg, format="JPEG", quality=85)
    return out_jpg


_SENT_END = re.compile(r"[.?!]+")           # "?!"·"..." 는 한 덩어리 — 예전엔 글자마다 끊겨 "정말?" / "!" 로 갈렸다
_CLOSERS = "”’」』)]"                         # 문장 끝 바로 뒤에 붙는 닫는 따옴표·괄호는 앞 문장에 속한다
_CLOSERS_AMBIGUOUS = "\"'"                    # 직선 따옴표는 여는지 닫는지 모호 → 뒤가 공백·끝·구두점일 때만 닫는 쪽으로 본다
_QUOTATIVE = re.compile(r"\s*(?:이?라고|이?라는|이?라며|이?라면서)")


def _is_initial(text: str, dot: int) -> bool:
    """text[dot] 의 마침표가 대문자 한 글자 바로 뒤(앞은 글자가 아님)인가 — E. / H. / F. 같은 이니셜.
    한국어 내레이션이 영문 대문자 한 글자로 문장을 끝내는 일은 드물어("플랜 B." 정도) 이니셜로 본다."""
    return (dot >= 1 and "A" <= text[dot - 1] <= "Z"
            and (dot < 2 or not text[dot - 2].isalpha()))


def _split_sentences(text: str) -> list[str]:
    """내레이션을 문장 단위로 분할(., ?, ! 뒤에서 끊음). 뒤가 숫자면 소수점이므로 끊지 않는다
    — 6.25 가 "6." / "25" 로 갈리면 문장별 합성이라 tts 의 소수→한글 변환이 점을 흘린다.

    문장 끝 부호 바로 뒤의 **닫는 따옴표·괄호는 앞 문장에 붙인다.** 예전엔 부호 직후에서 그대로 끊어
    `"…선택한 것입니다."` 의 닫는 따옴표가 다음 문장 머리(`" 이렇게 잘라…`)로 넘어가, 화면 자막이 따옴표로
    시작하고 TTS 클립이 따옴표 앞뒤로 어색하게 갈렸다. 닫는 따옴표 뒤에 `라고` 같은 인용 조사가 곧바로 이어지면
    같은 문장이므로 끊지 않는다("그만하자!"라고 했다)."""
    text = text.strip()
    pieces: list[str] = []
    start = 0
    for m in _SENT_END.finditer(text):
        end = m.end()
        if text[end:end + 1].isdigit():
            continue                                         # 6.25 같은 소수점
        # "A vs. B" 의 마침표는 문장 끝이 아니다 — 끊으면 클립이 둘로 갈라지고 0.7초 정적이 들어간다(발음 사전의 vs. 과 짝).
        if m.group() == "." and text[max(0, m.start() - 2):end] in ("vs.", "Vs.", "VS."):
            continue
        # 이름 이니셜(E.H. 카·피터 F. 드러커)의 마침표도 문장 끝이 아니다 — 끊으면 "E." "H." 가 따로 자막·클립이
        # 되고, 합성 오디오의 문장 경계 수가 어긋나 장면 전체 자막 싱크가 밀렸다(2026-10-05 E.H. 카 영상).
        if m.group() == "." and _is_initial(text, m.start()):
            continue
        closers_from = end
        while end < len(text):
            c, nxt = text[end], text[end + 1:end + 2]
            if c in _CLOSERS or (c in _CLOSERS_AMBIGUOUS and (
                    not nxt or nxt.isspace() or nxt in ",.…·)" or _QUOTATIVE.match(text, end + 1))):
                end += 1
            else:
                break
        if end > closers_from and _QUOTATIVE.match(text, end):
            continue                                         # "…"라고 했다 — 인용문과 서술이 한 문장
        pieces.append(text[start:end])
        start = end
    pieces.append(text[start:])
    return [p.strip() for p in pieces if p.strip()]


# 문장별 TTS 클립 사이에 넣는 호흡(무음) 길이(초). 자막 타이밍이 이 값을 그대로 반영한다.
# 0.35는 마침표 뒤 다음 문장이 급하게 시작돼, 차분한 낭독 톤을 위해 0.7로 늘림.
# 2026-11 점검: 10분 롱폼에 문장·장면 사이 무음이 합쳐 1분 반쯤 들어간다. 기본값은 귀로 정한 0.7 그대로 두고,
# POPORY_SENTENCE_GAP 으로 줄여 들어 볼 수 있게 했다(장면 사이 CHAPTER_GAP 은 이 값의 2배로 같이 움직인다).
SENTENCE_GAP = float(os.environ.get("POPORY_SENTENCE_GAP", "0.7"))
# 챕터(상단 헤드라인)가 바뀌는 장면 경계에 넣는 호흡(무음) 길이(초). 문장 사이(마침표)보다
# 길게 둬야 한 챕터가 끝났음이 청각적으로 구분된다 → 마침표 인터벌의 2배.
CHAPTER_GAP = 2 * SENTENCE_GAP
# 물음표로 끝난 문장 뒤 호흡(초). 질문을 던진 뒤("왜 무너졌을까요?") 곧바로 답으로 넘어가면
# 시청자가 생각할 틈이 없어 톤이 단조롭게 들린다(2026-09 대표 영상 검토). 0.8~1초 무음을 둔다.
QUESTION_GAP = float(os.environ.get("POPORY_QUESTION_GAP", "1.0"))
XFADE_TD = 0.4  # 장면 크로스페이드 전이 길이(초). _xfade_graph·자막 오프셋이 공유.
# 장면·카드 클립의 영상 프레임율과 오디오 샘플레이트. 클립 길이를 프레임 경계에 맞추면(1프레임 = 800샘플)
# 영상과 오디오가 샘플 단위로 같은 길이가 된다 — _frame_align 참고.
FPS = 30
AUDIO_RATE = 24000


def _frame_align(seconds: float) -> float:
    """클립 길이를 다음 프레임 경계로 올린다. 영상(-t)과 오디오(atrim)를 이 값에 함께 맞춘다.

    예전엔 장면 클립 오디오를 AAC 로 넣고 -shortest 로 끝을 맞췄다. AAC 는 마지막 프레임(1024샘플)을
    무음으로 채우므로 디코드한 오디오가 영상보다 클립마다 20~60ms 길었고, 이어 붙이는 acrossfade 가 그
    여분을 그대로 쌓아 **장면을 지날 때마다 소리가 자막보다 늦어졌다**(2026-10-09 측정: 8장면·카드 2장에
    0.24초, 10분 롱폼이면 끝에서 0.5초 이상). 그래서 클립 오디오는 무손실 PCM 으로 두고 길이를 정확히 맞춘다."""
    return math.ceil(seconds * FPS - 1e-6) / FPS


def _clip_audio_chain(src: str, seconds: float) -> str:
    """클립 오디오를 24kHz 모노로 맞추고 무음을 덧대 정확히 seconds(샘플 단위)로 자르는 필터 사슬."""
    return (f"{src}aresample={AUDIO_RATE},aformat=sample_fmts=s16:channel_layouts=mono,"
            f"apad,atrim=end_sample={round(seconds * AUDIO_RATE)},asetpts=N/SR/TB")


def _to_wav(src: Path) -> Path:
    """압축 음성(MP3·AIFF)을 24kHz 모노 WAV 로. MP3 는 인코더 지연·끝 채움이 있어 컨테이너 길이(ffprobe)와
    실제 디코드 길이가 문장마다 수십 ms 다르다 — 문장 길이를 재기 전에 무손실로 풀어 둔다."""
    out = src.with_suffix(".wav")
    _run([FFMPEG_BIN, "-y", "-i", str(src), "-ar", str(AUDIO_RATE), "-ac", "1", str(out)])
    return out


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        v = float(os.environ.get(name, default))
    except ValueError:
        return default
    return min(hi, max(lo, v))



# 자연 호흡 방식(2026-11, 기본 꺼짐). Gemini 가 한 번에 읽은 음성을 문장 조각으로 잘라 고정 무음(SENTENCE_GAP·
# QUESTION_GAP)으로 다시 잇지 않고, 장면 안에서는 모델이 낸 호흡 그대로 쓴다. 문장 경계는 자막 시점으로만 쓴다.
# 배경: 모든 문장 사이가 똑같은 길이의 디지털 무음이고 문장마다 페이드가 걸려 '기계적'으로 들린다는 피드백
# (2026-11-27). 화자를 고를 때 들은 비교 도구의 소리(원고 한 번에 합성한 원본)와 영상에 나간 소리(자르고 다시
# 이은 것)가 달랐다. **기본값은 귀로 확인한 뒤에 바꾼다** — scripts/compare_voices.py 가 두 방식을 나란히 들려준다.
NATURAL_PACING = os.environ.get("POPORY_TTS_NATURAL", "0") == "1"
# 자연 호흡에서 문장 사이 숨의 최소 길이(초). 0 이면 모델 호흡 그대로. 예전에 문장 사이 0.35초가 급하다는 피드백으로
# 0.7초가 됐으므로, 모델 호흡이 급하게 들리면 0.4~0.5 로 올려 본다(짧은 숨만 늘리고 긴 숨은 그대로 둔다).
NATURAL_MIN_PAUSE = _env_float("POPORY_TTS_NATURAL_MIN_PAUSE", 0.0, 0.0, 1.5)


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    """정수 환경변수를 [lo, hi] 로 읽는다. 빈 값·숫자가 아닌 값은 기본값 — 오타 하나로 워커가 뜨지 못하면 안 된다."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(float(raw))
    except ValueError:
        return default
    return max(lo, min(hi, value))


# 장면 배경을 확대한 뒤 거는 선명화 강도(언샤프 마스크 percent, 0 = 끔). 생성 원본은 롱폼 1536×1024·쇼츠 1024×1536 이라
# 화면(1920 폭 / 1920 높이)에 맞추려면 1.25배 넘게 키워야 하고, 줌·인코딩을 거치면 더 무뎌진다. 같은 원본을 줄여 쓰는
# 썸네일보다 장면이 흐려 보이는 큰 이유다. 실측(2026-12, 합성 시험 그림을 실제 줌·패닝 필터와 포맷별 인코딩에 넣어
# 뽑은 한 프레임의 라플라시안 분산 — 클수록 선명): 롱폼 52 → 116, 쇼츠 61 → 139 (같은 원본을 줄인 썸네일은 216).
# 70 부터는 어두운 윤곽선 옆에 밝은 띠가 보이기 시작해 50 으로 뒀다. 실제 생성 그림으로 본 값은 아니니 과해 보이면
# 낮추고, 끄려면 0. 확대하지 않는 그림(원본이 화면보다 큼)과 썸네일에는 걸지 않는다.
BG_SHARPEN = _env_int("POPORY_BG_SHARPEN", 50, 0, 150)
# _render_card 가 남긴 배경 PNG 에 다는 표시 — 재렌더가 그 파일을 다시 넣을 때 선명화를 두 번 하지 않게 한다.
_BG_DONE_TAG = "popory_bg_done"


def _gaps_for(sentences: list[str], gap: float = SENTENCE_GAP,
              question_gap: float = QUESTION_GAP) -> list[float]:
    """문장 i 와 i+1 사이에 넣을 무음 길이(len = 문장 수 - 1). 물음표 종결 뒤엔 더 긴 호흡."""
    return [question_gap if s.rstrip().endswith("?") else gap for s in sentences[:-1]]


def _gap_list(n: int, gap: "float | list[float]") -> list[float]:
    """gap 이 스칼라면 n-1 개로 펼치고, 리스트면 길이를 맞춰 준다(부족분은 SENTENCE_GAP)."""
    if isinstance(gap, (int, float)):
        return [float(gap)] * max(0, n - 1)
    gaps = [float(g) for g in gap][: max(0, n - 1)]
    return gaps + [SENTENCE_GAP] * (max(0, n - 1) - len(gaps))


def _spans_from_durations(durs: list[float], gap: "float | list[float]" = SENTENCE_GAP) -> list[tuple[float, float]]:
    """문장별 실측 오디오 길이로 자막 [start,end]를 정확히 계산(글자수 추정 아님 → 누적 드리프트 없음).
    각 문장은 자기 클립 길이만큼 재생되고 사이에 gap(무음)이 들어간다. 비마지막 문장 자막은
    다음 문장 시작까지(갭 포함) 유지해 깜빡임을 없앤다. gap 은 스칼라 또는 문장 사이별 리스트."""
    gaps = _gap_list(len(durs), gap)
    starts: list[float] = []
    acc = 0.0
    for i, d in enumerate(durs):
        starts.append(acc)
        acc += d + (gaps[i] if i < len(gaps) else 0.0)
    spans: list[tuple[float, float]] = []
    for i, st in enumerate(durs):
        end = starts[i + 1] if i + 1 < len(durs) else starts[i] + durs[i]
        spans.append((starts[i], end))
    return spans


def _concat_audio_with_gaps(segments: list[Path], gap: "float | list[float]", out: Path) -> None:
    """문장별 오디오 클립을 사이에 gap(무음)을 넣어 한 장면 오디오로 이어붙인다(필터 concat=재인코딩).
    gap 은 스칼라 또는 문장 사이별 리스트(_gaps_for) — 질문 뒤엔 더 긴 무음이 들어간다."""
    if len(segments) == 1:
        if segments[0].suffix == out.suffix:
            shutil.copy(segments[0], out)
        else:
            _run([FFMPEG_BIN, "-y", "-i", str(segments[0]), "-ar", str(AUDIO_RATE), "-ac", "1", str(out)])
        return
    gaps = _gap_list(len(segments), gap)
    sil_by_len: dict[str, Path] = {}
    for g in gaps:
        key = f"{g:.3f}"
        if key not in sil_by_len:
            sil = out.with_name(f"{out.stem}_gap{key.replace('.', '_')}.wav")
            _run([FFMPEG_BIN, "-y", "-f", "lavfi", "-t", key,
                  "-i", "anullsrc=channel_layout=mono:sample_rate=24000", str(sil)])
            sil_by_len[key] = sil
    seq: list[Path] = []
    for i, s in enumerate(segments):
        if i:
            seq.append(sil_by_len[f"{gaps[i - 1]:.3f}"])
        seq.append(s)
    inputs: list[str] = []
    for p in seq:
        inputs += ["-i", str(p)]
    concat = "".join(f"[{i}:a]" for i in range(len(seq))) + f"concat=n={len(seq)}:v=0:a=1[a]"
    _run([FFMPEG_BIN, "-y", *inputs, "-filter_complex", concat, "-map", "[a]", str(out)])


def _append_silence(src: Path, seconds: float, out: Path) -> None:
    """장면 오디오 끝에 seconds 무음을 덧붙인다 — 챕터(상단 헤드라인) 전환 호흡용."""
    sil = out.with_name(f"{out.stem}_tail.wav")
    _run([FFMPEG_BIN, "-y", "-f", "lavfi", "-t", f"{seconds:.3f}",
          "-i", "anullsrc=channel_layout=mono:sample_rate=24000", str(sil)])
    _run([FFMPEG_BIN, "-y", "-i", str(src), "-i", str(sil),
          "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1[a]", "-map", "[a]", str(out)])


# 자막 한 줄에 들어가는 최대 글자 수. 가로는 1920px에 64px 폰트라 좌우 여백 포함 30자,
# 세로는 1080px에 46px 폰트라 18자가 한계다. 이 값이 곧 자막 조각의 분할 기준이 된다.
SUB_WRAP_LANDSCAPE, SUB_WRAP_PORTRAIT = 30, 18
# 자막 블록 상단 y(화면 아래에서 뺀 값). 항상 한 줄이라 블록 높이가 일정해, 예전 다줄 시절처럼
# 아래로 자라 화면 밖으로 밀릴 걱정이 없다.
#
# 세로(쇼츠)는 **YouTube 자체 UI를 피해야 한다.** 프레임 하단 약 20%를 재생기가 제목·채널명·
# 설명·CTA 로 덮는다. 예전 305 는 그 영역 한복판이라 번인 자막과 YouTube 제목이 겹쳐 둘 다
# 안 읽혔다(2026-08-22 실제 업로드분에서 확인). 안전 영역 위로 올린다.
#
# UI 띠 바로 위(상단 y=1420, 화면 74%)에 두던 것도 여전히 너무 아래라 잘 안 보였다(2026-12-15 요청).
# 화면 중간보다 약간 아래(상단 y=1140, 화면 약 59%)로 올린다. 헤드라인은 좌상단이라 겹치지 않는다.
PORTRAIT_UI_SAFE_BOTTOM = 384      # 1920 의 20% — 재생기 UI 가 덮는 하단 띠
SUB_LINE_H_PORTRAIT = 60           # 46px 폰트 한 줄 높이(외곽선 포함)
SUB_TOP_RATIO_PORTRAIT = 0.594     # 자막 블록 상단이 화면 높이에서 차지하는 위치(0=맨 위)
SUB_Y_LANDSCAPE = 175
SUB_Y_PORTRAIT = PORTRAIT_H - round(PORTRAIT_H * SUB_TOP_RATIO_PORTRAIT)  # 780 → 상단 y=1140


# 자막 줄을 어디서 끊을지 — 한국어 의미 단위. 뒤 어절 앞에서 끊을 때의 비용(낮을수록 자연스럽다).
_BREAK_AFTER_PUNCT = re.compile(r"[,.?!…:;]$")
_CONNECTIVE_END = re.compile(
    r"(?:고|며|면서|지만|는데|은데|인데|니까|으니|므로|어서|아서|해서|여서|라서|거나|든지|도록|려고|"
    r"면|으면|자마자|다가|듯이|듯|으며|이며|이고|이지만|이라서|이면|더니|는데도|지만도|게|아니라|이라|이요)$")
_PARTICLE_END = re.compile(
    r"(?:은|는|이|가|을|를|에|에서|에게|께|으로|로|와|과|도|만|까지|부터|처럼|보다|마다|이나|나|"
    r"에도|에는|에서는|으로는|로는|과는|와는|이란|란|조차|마저|밖에)$")
# 꾸밈말(관형형·관형격) 뒤에서 끊으면 꾸밈을 받는 말과 갈라진다 — "하는 | 것", "부자의 | 습관"
_ADNOMINAL_END = re.compile(
    r"(?:의|하는|되는|있는|없는|않는|라는|다는|이라는|같은|많은|적은|작은|좋은|큰|새로운|어려운|쉬운|다른|"
    r"어떤|모든|이런|그런|저런|[한된할될던])$")
# 이 말 앞에서는 끊지 않는다 — 의존명사(할 | 수), 숫자 뒤 단위(140억 | 달러)
_BOUND_START = re.compile(r"^(?:것|수|때|데|줄|뿐|만큼|거|바|듯|채|적|중|등)(?:$|[이은는을를도만에의과와가,.?!])")
_INITIALS_TOKEN = re.compile(r"^(?:[A-Z]\.)+$")             # E.H. · F. — 이름 이니셜(뒤 이름과 한 줄에)
_NUMBER_END = re.compile(r"\d[\d,.]*(?:천|만|억|조)?$")    # 1,800만 · 140억 · 29.2
_UNIT_START = re.compile(r"^(?:달러|원|년|개|명|퍼센트|%|억|만|조|살|시간|분|초|번|권|가지|배)")


def _break_cost(prev: str, nxt: str) -> int:
    # 이니셜 뒤는 마침표로 끝나도 끊을 자리가 아니다 — "E.H. | 카는" 으로 이름이 두 줄에 갈렸다.
    if _INITIALS_TOKEN.match(prev):
        return 9
    if _INITIALS_TOKEN.match(nxt):
        return 7                                           # "피터 | F. 드러커" 도 이름 사이
    if _BREAK_AFTER_PUNCT.search(prev):
        return 0
    if _BOUND_START.match(nxt) or (_NUMBER_END.search(prev) and _UNIT_START.match(nxt)):
        return 9
    if _ADNOMINAL_END.search(prev):
        return 7
    if _CONNECTIVE_END.search(prev):
        return 1
    if _PARTICLE_END.search(prev):
        return 3
    return 5


def _wrap_chunks(sentence: str, width: int) -> list[str]:
    """자막을 한 줄에 들어가는 조각으로 쪼갠다 — 어절 경계에서, 의미가 끊기는 곳(쉼표·연결어미·조사 뒤)을
    골라. 꾸밈말과 꾸밈받는 말, 숫자와 단위, '할 수' 같은 의존명사는 한 줄에 둔다. 조각 수는 최소로,
    너무 짧은 조각은 피한다(DP). 짧은 문장은 한 조각 그대로."""
    words = sentence.split()
    if not words:
        return [sentence.strip() or " "]
    n = len(words)
    inf = float("inf")
    best = [0.0] + [inf] * n
    back = [0] * (n + 1)
    for i in range(1, n + 1):
        for j in range(i - 1, -1, -1):
            line = " ".join(words[j:i])
            if len(line) > width and i - j > 1:
                break
            if best[j] == inf:
                continue
            cost = 3.0                                     # 조각이 늘수록 손해
            if i < n:
                cost += 2 * _break_cost(words[i - 1], words[i])
                cost += 4 * ((width - len(line)) / width) ** 2   # 덜 찬 줄은 손해(균형)
                if len(line) < width * 0.3:
                    cost += 6                              # 너무 짧은 앞 조각
            elif j > 0 and len(line) < width * 0.35:
                cost += 6                                  # 너무 짧은 꼬리 조각
            if best[j] + cost < best[i]:
                best[i], back[i] = best[j] + cost, j
    chunks: list[str] = []
    i = n
    while i > 0:
        chunks.append(" ".join(words[back[i]:i]))
        i = back[i]
    return chunks[::-1]


# 한 문장 안 자막 줄 전환을 실제 숨에 맞출 때: 이보다 긴 무음을 숨으로 보고, 예상 위치에서 이만큼 안쪽만 찾는다.
SNAP_MIN_PAUSE_MS = 80
SNAP_LEAD_S = 0.08   # 다음 줄은 말이 다시 시작되기 조금 전에 띄운다


def _decode_pcm(path: Path, rate: int = 24000) -> "bytes | None":
    try:
        r = subprocess.run([FFMPEG_BIN, "-v", "error", "-i", str(path), "-f", "s16le", "-ac", "1",
                            "-ar", str(rate), "-"], capture_output=True, check=True, timeout=60)
        return r.stdout
    except Exception:  # noqa: BLE001 — 맞추기 실패는 글자 수 비례로 물러선다
        return None


def _snap_chunk_cuts(audio: "Path | bytes", chunks: list[str], speech_dur: float,
                     min_pause_ms: int = SNAP_MIN_PAUSE_MS) -> "list[float] | None":
    """문장 오디오에서 자막 줄 사이 전환 시점(문장 시작 기준 초)을 숨 위치로 맞춘다.
    예상 위치(발화량 비례) 근처에 숨이 없으면 그 경계는 예상 위치 그대로 둔다.
    장면 통째 오디오의 문장 경계를 찾을 때도 쓴다(chunks=문장, min_pause_ms 를 문장 숨 길이로).
    audio 는 파일이거나, 이미 풀어 둔 24kHz 모노 16비트 PCM(장면 통째 오디오에서 떼어 낸 문장 구간)."""
    pcm = audio if isinstance(audio, (bytes, bytearray)) else _decode_pcm(audio)
    if not pcm:
        return None
    pauses = gemini_tts.pause_spans(pcm, 24000, min_pause_ms)
    weights = [max(1, len(spoken_text(c))) for c in chunks]
    total = sum(weights)
    tol = max(0.5, 0.3 * speech_dur / len(chunks))
    cuts: list[float] = []
    acc, last = 0, 0.0
    for wgt in weights[:-1]:
        acc += wgt
        expected = speech_dur * acc / total
        near = [(a, b) for a, b in pauses if last < (a + b) / 2 < speech_dur and abs((a + b) / 2 - expected) <= tol]
        if near:
            a, b = min(near, key=lambda p: abs((p[0] + p[1]) / 2 - expected))
            cut = max(a, b - SNAP_LEAD_S)
        else:
            cut = expected
        cut = max(cut, last + 0.05)
        cuts.append(cut)
        last = cut
    return cuts


def _chunk_spans(chunks: list[str], start: float, speech_dur: float,
                 end: float, cuts: "list[float] | None" = None) -> list[tuple[float, float]]:
    """조각별 자막 [start,end]. 문장 안에서는 발화 길이를 실측할 수 없으므로(TTS는 문장 단위로
    합성한다) 길이 비례로 나누되, 원문이 아니라 TTS 정규화 텍스트 길이를 쓴다 — '1,700'은
    5글자지만 '천칠백'으로 읽히므로 원문 글자수로 나누면 그 조각이 과대평가된다.
    마지막 조각은 문장 뒤 무음(SENTENCE_GAP)까지 유지해 자막이 깜빡이지 않게 한다."""
    if cuts is not None and len(cuts) == len(chunks) - 1:
        bounds = [start, *(start + c for c in cuts), end]
        return [(bounds[i], bounds[i + 1]) for i in range(len(chunks))]
    weights = [max(1, len(spoken_text(c))) for c in chunks]
    total = sum(weights)
    spans: list[tuple[float, float]] = []
    acc = start
    for i, wgt in enumerate(weights):
        nxt = acc + speech_dur * wgt / total
        spans.append((acc, end if i == len(weights) - 1 else nxt))
        acc = nxt
    return spans


def _render_subtitle_png(sentence: str, out_png: Path, portrait: bool = False) -> None:
    """문장 자막을 투명 배경 PNG로 렌더(장면 클립 위에 타이밍 오버레이용). 가독성 위해 검정 외곽선."""
    w = PORTRAIT_W if portrait else LANDSCAPE_W
    h = PORTRAIT_H if portrait else LANDSCAPE_H
    if portrait:
        sub_font = ImageFont.truetype(FONT_PATH, 46)
        sub_wrap, sub_y = SUB_WRAP_PORTRAIT, h - SUB_Y_PORTRAIT
    else:
        sub_font = ImageFont.truetype(FONT_PATH, 64)
        sub_wrap, sub_y = SUB_WRAP_LANDSCAPE, h - SUB_Y_LANDSCAPE
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    s = "\n".join(textwrap.wrap(sentence, width=sub_wrap)) or " "
    d.multiline_text((w / 2, sub_y), s, font=sub_font, fill=(255, 255, 255, 255),
                     anchor="ma", align="center", spacing=14,
                     stroke_width=3, stroke_fill=(0, 0, 0, 230))
    img.save(out_png)


# 줌 무빙의 목표 속도(초당 배율 변화). 사람이 느끼는 건 총 줌 폭이 아니라 이 속도다.
# 폭을 장면 전체에 균등 분산하던 방식은 장면이 길수록 느려져, 롱폼(장면 32~53초)에서
# 초당 0.2~0.4%까지 떨어져 정지 화면처럼 보였다(2026-08-08 영상에서 확인).
ZOOM_RATE_PER_SEC = 0.007
# 폭 하한·상한. 하한은 쇼츠처럼 짧은 장면에서 폭이 0에 수렴하는 것을 막고(7초 장면 기준
# 초당 1.7%로 기존 쇼츠와 같은 체감), 상한은 1024px 원본이 과확대로 뭉개지는 것을 막는다.
ZOOM_SPAN_MIN, ZOOM_SPAN_MAX = 0.06, 0.18
# 패닝 목표 속도(초당 출력 픽셀). 줌 0.7%/s와 체감을 맞춘 값 — 1080px의 0.7%가 초당 7.6px다.
# 패닝은 왕복하지 않고 한 방향으로 흘린다. 줌과 달리 확대율을 건드리지 않아 화질 비용이
# 없고, 편도가 같은 여유로 두 배 멀리 간다.
PAN_RATE_PX_PER_SEC = 7.0
PAN_MIN_PX = 40  # 이보다 짧으면 캔버스만 키우고 체감은 없어 아예 걸지 않는다
# 줌이 방향을 바꾸는 주기(초). 롱폼은 장면이 30~50초라 폭을 장면 전체에 펴면 초당 0.2~0.4%로
# 떨어져 정지 화면처럼 보인다(2026-09 대표 영상). 그래서 장면 길이와 무관하게 이 주기마다 줌을
# 되돌려 초당 속도를 일정하게 유지한다.
#
# **경계에서 배율이 점프하면 안 된다.** 처음엔 이 주기로 장면을 "샷"으로 쪼개고 경계에서 배율을
# 1.0 ↔ 1+폭 으로 튀게 해 컷처럼 보이게 했는데, 시청자에게는 재생 도중 화면이 갑자기 원본 크기로
# 되돌아가는 글리치로 보였다(2026-09-06 피드백). 지금은 하나의 연속 삼각파라 배율이 끊기지 않고
# 방향만 이 주기마다 부드럽게 바뀐다.
ZOOM_HALF_CYCLE_SECONDS = float(os.environ.get("POPORY_ZOOM_HALF_CYCLE", "8"))
# 이미지 모션(줌+패닝) 켜고 끄기. **기본은 켜짐** — 2026-08/09 에 정지 화면처럼 보인다는 피드백으로 넣은
# 기능이라 끄면 운영 영상이 달라진다. 끄면 줌·패닝 없이 커버 크롭한 정지 화면이 나오고 장면 클립 인코딩이
# 훨씬 빨라 파일도 작아진다(AB 비교·렌더 시간 점검용). 롱폼과 쇼츠를 따로 둔다.
MOTION_LONGFORM = os.environ.get("POPORY_MOTION_LONGFORM", "1") != "0"
MOTION_SHORTS = os.environ.get("POPORY_MOTION_SHORTS", "1") != "0"
# 쇼츠 줌 폭 상한. 장면이 짧아 같은 폭이 초당 1.7% 로 롱폼(0.7%)보다 빠르다 — 폭을 키우면 과해 보인다.
# 기본 0.08 은 지금 폭(0.06)보다 위라 동작이 안 바뀌고, 누군가 반주기를 늘렸을 때만 이 선에서 멈춘다.
SHORTS_ZOOM_SPAN_MAX = _env_float("POPORY_SHORTS_ZOOM_MAX", 0.08, 0.02, 0.18)
# 장면별 무빙 변주 (확대로 시작하는지 여부, 가로 줌 기준점 0~1, 패닝 정방향 여부).
# 전 장면이 같은 무빙이면 단조로우므로 인접 항목은 줌 방향이 서로 다르게 배열한다(순환 지점 포함).
_MOTIONS: tuple[tuple[bool, float, bool], ...] = (
    (True, 0.50, True),
    (False, 0.35, False),
    (True, 0.65, True),
    (False, 0.50, False),
    (True, 0.35, False),
    (False, 0.65, True),
)


def _zoom_amplitude(dur: float, portrait: bool = False) -> float:
    """장면 길이에 맞는 줌 폭. 왕복이라 절반 만에 피크를 찍으므로 목표 속도 × (길이/2).
    쇼츠는 SHORTS_ZOOM_SPAN_MAX 에서 멈춘다(하한 ZOOM_SPAN_MIN 보다 낮게 잡혀도 하한이 이긴다)."""
    cap = max(ZOOM_SPAN_MIN, min(ZOOM_SPAN_MAX, SHORTS_ZOOM_SPAN_MAX)) if portrait else ZOOM_SPAN_MAX
    return min(cap, max(ZOOM_SPAN_MIN, ZOOM_RATE_PER_SEC * dur / 2))


def _zoom_cycle(dur: float, portrait: bool = False) -> tuple[float, int]:
    """이 장면의 (줌 폭, 왕복 주기 프레임 수). 주기는 방향을 한 번 바꾸는 시간의 2배다.
    긴 장면은 ZOOM_HALF_CYCLE_SECONDS 마다 되돌리고, 그보다 짧은 장면은 장면 절반에서 한 번만
    되돌린다 — 쇼츠(7초 장면)는 예전과 똑같은 폭·속도로 남는다."""
    half = min(ZOOM_HALF_CYCLE_SECONDS, max(0.1, dur / 2))
    return _zoom_amplitude(2 * half, portrait), max(1, round(2 * half * 30))


def _pan_headroom(size: tuple[int, int] | None, portrait: bool = False) -> int:
    """원본을 프레임에 커버 크롭할 때 잘려나가는 여유 픽셀(출력 스케일 기준).
    이 범위 안에서는 **확대를 더 하지 않고** 패닝할 수 있다 — 화질 비용이 0이라는 뜻이다.
    1024² 원본이면 가로형은 세로로 840px, 세로형은 가로로 840px이 남는다.
    16:9 원본처럼 남는 여유가 없으면 0(패닝 없음)."""
    if not size:
        return 0
    w, h = (PORTRAIT_W, PORTRAIT_H) if portrait else (LANDSCAPE_W, LANDSCAPE_H)
    iw, ih = size
    if iw <= 0 or ih <= 0:
        return 0
    scale = max(w / iw, h / ih)
    return int(max(0, round(iw * scale - w if portrait else ih * scale - h)))


def _pan_amplitude(dur: float, headroom: int) -> int:
    """장면 길이에 맞는 패닝 거리(출력 픽셀). 편도라 목표 속도 × 길이이며, 원본에서 남는
    여유를 넘지 않는다. 여유를 넘겨 잡으면 확대를 더 해야 해서 화질이 깎인다."""
    amp = min(int(PAN_RATE_PX_PER_SEC * dur), max(0, headroom))
    return amp if amp >= PAN_MIN_PX else 0


# 장면 안 컷 전환(2026-11, 기본 1 = 꺼짐). 롱폼은 장면이 30~50초라 그림 한 장이 줌·패닝만으로 그 시간을 버틴다.
# 2 이상이면 대본이 장면마다 추가 이미지 프롬프트(extra_image_prompts)를 내고, 한 장면 안에서 그림을 바꾼다.
# **그림 수가 그만큼 늘어난다** — 16장면 × 3컷이면 하루 48장이라 Cloudflare 무료 한도(하루 1만 뉴런)를 거의 다 쓰고,
# 넘치면 로컬 생성으로 내려간다. 이미지 검수(claude) 호출도 같이 늘어난다. 쇼츠는 장면이 7초 안팎이라 적용하지 않는다.
SCENE_SHOTS_MAX = _env_int("POPORY_SCENE_SHOTS", 1, 1, 4)
# 컷 하나의 최소 길이. 이보다 짧게 나뉘면 그 컷은 만들지 않는다(그림이 너무 빨리 바뀌면 산만하다).
SHOT_MIN_SECONDS = _env_float("POPORY_SHOT_MIN_SECONDS", 5.0, 2.0, 30.0)
# 컷은 다음 문장이 시작되기 조금 전(문장 사이 숨)에 둔다 — 말과 동시에 바뀌는 것보다 자연스럽다.
SHOT_LEAD_S = 0.15
# 영상 한 편에서 추가로 그리는 그림 수 상한(첫 장 제외). 장면당 상한(SCENE_SHOTS_MAX)만으로는 16장면 × 3컷이면
# 추가 32장이라, 롱폼 하나가 Cloudflare 무료 한도(하루 1만 뉴런, 1536×1024 한 장 약 150 뉴런)를 거의 다 쓴다.
# 24장이면 롱폼(16+24)+쇼츠+썸네일이 하루 7~8천 뉴런 안쪽이다. 모자라면 내레이션이 긴 장면부터 준다(plan_extra_shots).
VIDEO_EXTRA_SHOTS_MAX = _env_int("POPORY_VIDEO_EXTRA_SHOTS_MAX", 24, 0, 64)


def plan_extra_shots(scenes: list[dict[str, Any]], per_scene_max: "int | None" = None,
                     total_max: "int | None" = None) -> list[int]:
    """장면마다 추가로 그려도 되는 그림 수. 장면 상한(첫 장 포함 per_scene_max)과 영상 전체 예산(total_max)을
    함께 지킨다. 예산이 모자라면 내레이션이 긴 장면부터 한 장씩 돌아가며 준다 — 긴 장면일수록 한 장으로 버티기 어렵다.
    실제로 쓰는 수는 렌더가 장면 길이(_shot_frames)로 다시 줄인다."""
    per_scene_max = SCENE_SHOTS_MAX if per_scene_max is None else per_scene_max
    total_max = VIDEO_EXTRA_SHOTS_MAX if total_max is None else total_max
    want = [max(0, min(len([p for p in (s.get("extra_image_prompts") or []) if p]), per_scene_max - 1))
            for s in scenes]
    plan = [0] * len(scenes)
    budget = max(0, total_max)
    order = sorted(range(len(scenes)), key=lambda i: -len(str(scenes[i].get("narration", ""))))
    while budget > 0:
        gave = False
        for i in order:
            if budget > 0 and plan[i] < want[i]:
                plan[i] += 1
                budget -= 1
                gave = True
        if not gave:
            break
    return plan


def _shot_frames(sentence_starts: list[float], dur: float, shots: int,
                 min_len: "float | None" = None) -> list[int]:
    """장면(dur 초)을 최대 shots 개의 컷으로 나눈 컷별 프레임 수(합 = 장면 프레임 수).

    컷은 **문장이 시작되는 자리에만** 둔다 — 말 중간에 그림이 바뀌면 산만하다. 고르게 나눈 위치에 가장 가까운
    문장 시작을 고르고, 컷이 min_len 보다 짧아지는 자리는 건너뛴다(그래서 컷 수가 shots 보다 적을 수 있다)."""
    total = max(1, round(dur * FPS))
    if shots <= 1:
        return [total]
    low = round((SHOT_MIN_SECONDS if min_len is None else min_len) * FPS)
    cands = sorted({round((t - SHOT_LEAD_S) * FPS) for t in sentence_starts[1:]})
    cuts: list[int] = []
    for k in range(1, shots):
        last = cuts[-1] if cuts else 0
        ok = [f for f in cands if f - last >= low and total - f >= low]
        if not ok:
            break
        cuts.append(min(ok, key=lambda f: abs(f - total * k / shots)))
    edges = [0, *cuts, total]
    return [edges[i + 1] - edges[i] for i in range(len(edges) - 1)]


def _shots_graph(filters: list[str], frames: list[int], extra_input_start: int) -> str:
    """컷별 줌 필터를 순서대로 이어 [v0] 을 만드는 필터 그래프. 첫 컷은 입력 0, 나머지는 extra_input_start 부터.
    컷이 하나면 예전과 같은 그래프다."""
    if len(filters) == 1:
        return f"[0:v]{filters[0]}[v0]"
    parts = []
    for k, (vf, n) in enumerate(zip(filters, frames)):
        src = 0 if k == 0 else extra_input_start + k - 1
        # 정지 이미지 입력은 끝이 없으므로 컷 길이만큼만 잘라 낸다(프레임 경계에 맞춘 길이라 컷 사이에 틈이 없다).
        parts.append(f"[{src}:v]{vf},fps={FPS},trim=duration={n / FPS:.6f},setpts=PTS-STARTPTS,setsar=1[b{k}]")
    joined = "".join(f"[b{k}]" for k in range(len(filters)))
    return ";".join(parts) + f";{joined}concat=n={len(filters)}:v=1:a=0[v0]"


def _zoompan_filter(dur: float, portrait: bool = False, variant: int = 0,
                    pan_px: int = 0, motion: bool = True) -> str:
    """정지 이미지에 왕복(삼각파) 줌 + 편도 패닝을 건다.
    줌은 ZOOM_HALF_CYCLE_SECONDS 마다 방향을 바꾸며 **끊김 없이** 이어진다 — 한 방향으로만 밀면
    인지 가능한 속도에서 총 확대율이 커져 1024px 원본이 무너지는데, 왕복은 최대 확대율을 묶은 채
    속도만 올릴 수 있다. 배율이 도중에 점프하면 시청자에겐 화면이 원본 크기로 되돌아가는 글리치로
    보이므로(2026-09-06 피드백) 표현식은 반드시 연속이어야 한다.
    패닝은 커버 크롭이 버리던 여유(pan_px)를 쓰므로 확대율이 늘지 않아 화질 손실이 없다.

    필터 순서가 핵심이다. zoompan은 **입력 종횡비 그대로** 크롭하므로 세로로 긴 캔버스를
    그대로 먹이고 s만 16:9로 주면 화면이 눌린다. 그래서 zoompan은 캔버스와 같은 크기로
    돌리고(종횡비 유지), 그 뒤 crop이 프레임 크기 창을 움직여 패닝을 만든다.
    crop을 zoompan 앞에 두면 안 된다 — zoompan이 첫 입력 프레임을 d프레임 동안 붙들어
    패닝이 얼어붙는다(2026-08 ffmpeg로 확인).
    2배 수퍼샘플 후 다운스케일해 정수 크롭 떨림을 서브픽셀로 묻는다."""
    w, h = (PORTRAIT_W, PORTRAIT_H) if portrait else (LANDSCAPE_W, LANDSCAPE_H)
    if not motion:
        # 모션 끔: 줌·패닝 없이 정지. 호출부가 pan_px=0 으로 캔버스를 프레임 크기로 만들었으므로 스케일만 맞춘다.
        return f"scale={w}:{h}:flags=bicubic,format=yuv420p"
    frames = max(1, round(dur * 30))
    bw, bh = w * 2, h * 2  # 수퍼샘플 프레임(떨림 제거의 핵심)
    slack = max(0, pan_px) * 2  # 수퍼샘플 기준 여유
    cw, ch = (bw + slack, bh) if portrait else (bw, bh + slack)
    zoom_in_first, xpos, pan_forward = _MOTIONS[variant % len(_MOTIONS)]
    # 하나의 연속 삼각파. period 프레임마다 0→1→0 을 그리며 어디서도 끊기지 않는다(mod 가 0 으로
    # 감기는 지점에서 tri 도 0 이라 값이 이어진다). 초당 배율 변화는 폭/반주기로 항상 일정하다.
    # 기준점(x·y)도 장면 내내 고정한다 — 도중에 옮기면 그 자체가 화면이 튀는 것으로 보인다.
    amp, period = _zoom_cycle(dur, portrait)
    tri = f"(1-abs(1-2*mod(on,{period})/{period}))"
    z = (f"1.0+{amp:.4f}*{tri}" if zoom_in_first
         else f"{1 + amp:.4f}-{amp:.4f}*{tri}")
    x_expr, y_expr = f"(iw-iw/zoom)*{xpos:.2f}", "(ih-ih/zoom)*0.50"
    graph = (
        f"scale={cw}:{ch},"
        f"zoompan=z='{z}':d={frames}"
        f":x='{x_expr}':y='{y_expr}':s={cw}x{ch}:fps=30"
    )
    if slack:
        # 편도 이동. 정방향은 0에서 여유 끝까지, 역방향은 그 반대.
        prog = f"(t/{dur:.3f})" if pan_forward else f"(1-t/{dur:.3f})"
        if portrait:
            graph += f",crop={bw}:{bh}:'(iw-ow)*{prog}':0"
        else:
            graph += f",crop={bw}:{bh}:0:'(ih-oh)*{prog}'"
    return graph + f",scale={w}:{h}:flags=bicubic,format=yuv420p"


def _xfade_graph(durations: list[float], td: float = XFADE_TD) -> tuple[str, str, str]:
    """클립 길이 배열로 xfade/acrossfade filter_complex 그래프를 만든다.
    반환: (filter_complex 문자열, 최종 비디오 라벨, 최종 오디오 라벨)."""
    if len(durations) <= 1:
        return "", "0:v", "0:a"
    parts: list[str] = []
    v_prev, a_prev = "0:v", "0:a"
    total = durations[0]
    for i in range(1, len(durations)):
        off = total - td
        v_out, a_out = f"v{i}", f"a{i}"
        parts.append(
            f"[{v_prev}][{i}:v]xfade=transition=fade:duration={td}:offset={off:.3f}[{v_out}]"
        )
        # 다음 클립 오디오는 페이드인하지 않는다(c2=nofade) — 장면 첫 발화는 클립 맨 앞에서 시작한다(묶음 첫 장면만 40ms
        # 여유, 나머지는 숨 끝에서 잘려 0ms). 기본 tri 곡선이면 첫 음절이 0부터 0.4초에 걸쳐 커져 '장면이 바뀔 때마다 첫
        # 단어가 작게' 들렸다(0ms 시작 기준 첫 50ms -23dB, 100ms 까지 -15dB, 200ms 까지 -7dB).
        # 앞 클립 끝은 장면 사이 무음(CHAPTER_GAP)이나 다 줄인 카드 차임이라 겹쳐도 소리가 포개지지 않는다. 겹침 길이는
        # 그대로라 영상·자막 시점은 바뀌지 않는다.
        parts.append(f"[{a_prev}][{i}:a]acrossfade=d={td}:c1=tri:c2=nofade[{a_out}]")
        v_prev, a_prev = v_out, a_out
        total += durations[i] - td
    return ";".join(parts), v_prev, a_prev


def _pick_bgm(bgm_dir: Path, job_id: str) -> Path | None:
    """assets/bgm/*.mp3 중 job_id로 결정적 선택. 없으면 None(BGM 생략)."""
    if not bgm_dir.is_dir():
        return None
    files = sorted(bgm_dir.glob("*.mp3"))
    if not files:
        return None
    return files[zlib.crc32(job_id.encode()) % len(files)]


def _bgm_mood(path: Path) -> str:
    """파일명으로 단조(tense)/장조(warm) 분류. 단조 키 표기(`min`, `_am`)가 있으면 tense."""
    name = path.stem.lower()
    return "tense" if ("min" in name or name.endswith("_am")) else "warm"


def _pick_bgm_moods(bgm_dir: Path, job_id: str) -> tuple[Path, Path] | None:
    """전반부용 tense 곡과 후반부용 warm 곡을 job_id 로 결정적으로 고른다. 한쪽이 비면 None."""
    if not bgm_dir.is_dir():
        return None
    files = sorted(bgm_dir.glob("*.mp3"))
    tense = [f for f in files if _bgm_mood(f) == "tense"]
    warm = [f for f in files if _bgm_mood(f) == "warm"]
    if not tense or not warm:
        return None
    seed = zlib.crc32(job_id.encode())
    return tense[seed % len(tense)], warm[(seed >> 8) % len(warm)]


def _build_bgm_bed(tense: Path, warm: Path, total: float, out: Path,
                   ratio: float = BGM_SWITCH_RATIO, xfade: float = BGM_XFADE_SECONDS) -> Path:
    """영상 길이 total 에 맞춰 tense → warm 으로 한 번 넘어가는 BGM 베드를 만든다.
    앞 곡은 total×ratio 지점까지, 뒤 곡은 나머지를 채우고 경계는 acrossfade 로 잇는다.
    두 곡 다 -stream_loop 로 무한 반복시켜 곡 길이가 영상보다 짧아도 끊기지 않는다."""
    if total < 2 * xfade + 2:
        # 너무 짧으면(쇼츠) 전환할 자리가 없다 — 앞 곡만 쓴다.
        _run([FFMPEG_BIN, "-y", "-stream_loop", "-1", "-i", str(tense), "-t", f"{total + 1:.3f}", str(out)])
        return out
    first = max(xfade + 1, total * ratio)
    second = max(xfade + 1, total - first + xfade + 1)
    _run([
        FFMPEG_BIN, "-y", "-stream_loop", "-1", "-i", str(tense), "-stream_loop", "-1", "-i", str(warm),
        "-filter_complex",
        f"[0:a]atrim=0:{first:.3f},asetpts=N/SR/TB[a0];[1:a]atrim=0:{second:.3f},asetpts=N/SR/TB[a1];"
        f"[a0][a1]acrossfade=d={xfade:.1f}[a]",
        "-map", "[a]", str(out),
    ])
    return out


def _bgm_for(job_id: str, total: float, work: Path) -> Path | None:
    """이 작업에 깔 BGM. 분위기 두 버킷이 다 있으면 전환 베드를 만들고, 아니면 한 곡(예전 방식).
    베드 생성이 실패하면 한 곡으로 물러선다 — BGM 때문에 영상이 실패하면 안 된다."""
    if not BGM_ENABLED:
        return None
    moods = _pick_bgm_moods(BGM_DIR, job_id)
    if moods:
        try:
            return _build_bgm_bed(moods[0], moods[1], total, work / "bgm_bed.mp3")
        except VideoError:
            pass
    return _pick_bgm(BGM_DIR, job_id)


def _master_audio(src: Path, out: Path, bgm: Path | None) -> None:
    """loudnorm(-14 LUFS) + (BGM 있으면) amix. **비디오는 항상 copy** — 여기서 다시 인코딩하면
    장면·xfade에 이은 3세대 손실이 붙는다. 예전엔 쇼츠를 540×960으로 줄이는 분기가 있었으나
    구워 넣은 자막을 뭉개기만 해서 걷어냈다(_x264_q 주석 참고).
    BGM 소스 자체가 작아(mean ~-34dB) 예전 volume=0.15 + amix 기본 normalize(입력당 ÷2)는
    BGM을 ~-40dB로 묻어 사실상 안 들렸다. normalize=0(내레이션 원음 유지) + volume=3.5로
    BGM을 갭 기준 ~-15dB(말소리보다 ~2dB 아래)의 강한 배경 베드로 올린다.
    이 값이 실질 상한 — 더 키우면 BGM이 내레이션보다 커져 말소리가 묻힌다.
    loudnorm 은 내부적으로 192kHz 로 올려 내보내 최종 AAC 가 96kHz 가 됐다 — 48kHz(유튜브 권장)로 되돌린다."""
    if bgm:
        afilt = ("[1:a]volume=3.5[bg];[0:a][bg]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[mix];"
                 "[mix]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[a]")
        cmd = [
            FFMPEG_BIN, "-y", "-i", str(src), "-stream_loop", "-1", "-i", str(bgm),
            "-filter_complex", afilt,
            "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-shortest", str(out),
        ]
    else:
        afilt = "[0:a]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[a]"
        cmd = [
            FFMPEG_BIN, "-y", "-i", str(src),
            "-filter_complex", afilt,
            "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", str(out),
        ]
    _run(cmd)


# 묵직한 중저음 정도(반음). 0이면 미적용(기본). env로 켤 수 있음.
def _synth_cloud(sent: str, voice: str) -> bytes | None:
    """Cloud TTS 로 한 문장. 환경변수로 바꾼 대체 음성(POPORY_TTS_FALLBACK_VOICE)은 계열에 맞는 말속도로 읽고,
    합성에 실패하면(계정에 없는 화자 등) 검증된 기본 대체 음성으로 한 번 더 시도한다 — 화자 이름 오타 하나로
    영상 전체가 macOS say 로 내려가면 안 된다."""
    if voice == FALLBACK_VOICE and FALLBACK_VOICE != DEFAULT_FALLBACK_VOICE:
        return (synthesize(sent, voice=voice, speaking_rate=_tts.fallback_rate(voice))
                or synthesize(sent, voice=DEFAULT_FALLBACK_VOICE))
    return synthesize(sent, voice=voice)


VOICE_DEEPEN_SEMITONES = float(os.environ.get("POPORY_VOICE_DEEPEN_SEMITONES", "0"))


def _deepen_voice(audio: Path) -> Path:
    """TTS 음성을 묵직한 중저음으로(-N반음). asetrate 피치다운은 포먼트도 내려 답답해지므로
    머드(350Hz)컷 + 프레즌스(4kHz) 부스트로 명료도를 복원한다(B 방식). 실패하면 원본 유지."""
    if VOICE_DEEPEN_SEMITONES <= 0:
        return audio
    ratio = 2 ** (-VOICE_DEEPEN_SEMITONES / 12)
    tempo = 2 ** (VOICE_DEEPEN_SEMITONES / 12)
    out = audio.with_name(f"{audio.stem}_deep.wav")   # 무손실 — MP3 지연·채움이 문장 길이를 흐리지 않게
    af = (
        f"aresample=24000,asetrate={int(24000 * ratio)},aresample=24000,atempo={tempo:.4f},"
        "equalizer=f=350:width_type=q:w=1.2:g=-3,treble=g=4:f=4000"
    )
    try:
        _run([FFMPEG_BIN, "-y", "-i", str(audio), "-af", af, str(out)])
        return out
    except Exception:  # noqa: BLE001 — 변형 실패시 원본 음성 유지
        return audio


class _Narration(NamedTuple):
    """한 장면의 내레이션 오디오와 자막 시점 계산에 쓰는 값들."""
    sentences: list[str]
    audio: Path                      # 문장 사이 호흡까지 든 장면 오디오(장면 뒤 무음은 아직 없음)
    seg_durs: list[float]            # 문장별 길이 — 자막 구간(_spans_from_durations)의 재료
    gaps: list[float]                # 문장 사이에 따로 넣은 무음(통째 오디오면 0 — 숨이 seg_durs 에 들어 있다)
    speech: list[float]              # 문장별 실제 발화 길이 — 한 문장 안의 줄 전환을 나눌 때 쓴다
    seg_audio: "list[Path | bytes]"  # 문장별 오디오(파일 또는 PCM) — 줄 전환을 숨에 맞출 때 본다. 없으면 빈 목록


def _scene_narration(i: int, narration: str, pre: "dict[str, Any] | None", voice: str, work: Path,
                     tts_stats: dict[str, Any]) -> _Narration:
    """장면 i 의 내레이션 오디오를 만든다. pre 는 _gemini_scene_audio 가 미리 합성해 둔 그 장면 결과(없으면 Cloud TTS).

    문장별로 합성·실측해 이어붙인다. 자막을 실제 음성 구간에 정확히 맞추기 위함
    (글자수 비례 추정은 [pause]·속도편차로 뒤로 갈수록 어긋났다). 문장 사이엔 짧은 호흡(무음)."""
    sentences = _split_sentences(narration) or [narration.strip() or " "]
    seg_audios: "list[Path | bytes]" = []
    seg_durs: list[float] = []
    audio = work / f"{i}.wav"   # 무손실 — MP3 는 앞뒤 채움으로 실제 길이와 잰 길이가 어긋난다
    gaps = _gaps_for(sentences)  # 질문 뒤엔 QUESTION_GAP — 자막 스팬도 같은 리스트를 쓴다
    tts_stats["sentences"] = tts_stats.get("sentences", 0) + len(sentences)
    if pre and "segments" in pre:
        # 장면 단위로 합성한 뒤 무음에서 문장별로 나눈 조각 — 이후는 Cloud TTS 문장별 경로와 같다.
        seg_audios = [_deepen_voice(p) for p in pre["segments"]]
        seg_durs = [_duration(p) for p in seg_audios]
        _concat_audio_with_gaps(seg_audios, gaps, audio)
        return _Narration(sentences, audio, seg_durs, gaps, list(seg_durs), seg_audios)
    if pre:
        # 장면 통째 오디오 — 모델이 낸 호흡 그대로 쓴다. 자연 호흡 방식의 모든 장면과, 문장 경계를 못 찾은 장면이
        # 여기로 온다. 자막은 문장 사이 숨에서 나눈다.
        whole = _deepen_voice(pre["whole"])
        _run([FFMPEG_BIN, "-y", "-i", str(whole), str(audio)])
        total = _duration(audio)
        w = [max(1, x) for x in pre["weights"]]
        seg_durs = [total * x / sum(w) for x in w]
        speech = list(seg_durs)
        gaps = [0.0] * (len(sentences) - 1)
        # 발화량 비례만으로는 장면 뒤로 갈수록 자막이 말과 어긋난다 — 문장 조각 정렬과 같은 방식(말빠르기
        # 일관성 + 숨 길이)으로 문장 사이 숨을 골라 경계로 쓴다. 다음 줄은 말이 다시 시작되기 조금 전에.
        # 자연 호흡 방식은 묶음 전체를 정렬할 때 고른 숨(cuts)을 그대로 받는다.
        spans = pre.get("cuts")
        pcm = _decode_pcm(audio) if len(sentences) > 1 else None
        if spans is None and pcm:
            spans = gemini_tts.sentence_cuts(pcm, 24000, w)
        if spans and len(spans) == len(sentences) - 1:
            cuts = [max(a, b - SNAP_LEAD_S) for a, b in spans]
            bounds = [0.0, *cuts, total]
            seg_durs = [max(0.05, bounds[k + 1] - bounds[k]) for k in range(len(sentences))]
            # 문장의 실제 발화는 다음 숨이 시작될 때 끝난다 — 줄 전환을 나눌 땐 숨을 뺀 길이로 센다.
            ends = [a for a, _ in spans] + [total]
            speech = [max(0.05, ends[k] - bounds[k]) for k in range(len(sentences))]
            if pcm:
                seg_audios = [pcm[int(bounds[k] * 24000) * 2:int(ends[k] * 24000) * 2] for k in range(len(sentences))]
        return _Narration(sentences, audio, seg_durs, gaps, speech, seg_audios)
    for j, sent in enumerate(sentences):
        # 내레이션이 빈 장면만 여기로 온다면 Gemini 이름을 Cloud TTS 에 보내지 않는다.
        seg_bytes = _synth_cloud(sent, FALLBACK_VOICE if gemini_tts.is_gemini_voice(voice) else voice)
        if seg_bytes:
            seg = work / f"{i}_{j}.mp3"
            seg.write_bytes(seg_bytes)
        else:
            seg = work / f"{i}_{j}.aiff"
            _run([SAY_BIN, "-v", SAY_VOICE, "-o", str(seg), sent])
            tts_stats["fallback"] = tts_stats.get("fallback", 0) + 1
        seg = _to_wav(seg)        # 문장 길이를 실제 디코드 길이로 재기 위해 무손실로 푼다
        seg = _deepen_voice(seg)  # 묵직한 중저음으로 변형(길이 보존)
        seg_audios.append(seg)
        seg_durs.append(_duration(seg))
    _concat_audio_with_gaps(seg_audios, gaps, audio)
    return _Narration(sentences, audio, seg_durs, gaps, list(seg_durs), seg_audios)


def _assemble(clips: list[Path], scene_local_cues: list[list[Cue]], scene_first_clip: list[int], job_id: str,
              work: Path, portrait: bool, tts_stats: dict[str, Any]) -> tuple[Path, list[Cue]]:
    """장면 클립들을 크로스페이드로 잇고 마스터 MP4 와 전체 자막 시각을 만든다(낭독·대화 렌더 공용)."""
    clip_durations = [_duration(c) for c in clips]
    joined = work / "joined.mkv"   # 오디오는 마스터 단계에서 한 번만 AAC 로 인코딩한다
    if len(clips) == 1:
        shutil.copy(clips[0], joined)
    else:
        graph, vlabel, alabel = _xfade_graph(clip_durations)
        cmd = [FFMPEG_BIN, "-y"]
        for c in clips:
            cmd += ["-i", str(c)]
        cmd += [
            "-filter_complex", graph,
            "-map", f"[{vlabel}]", "-map", f"[{alabel}]",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", str(FPS), *_x264_q(portrait), "-c:a", "pcm_s16le", str(joined),
        ]
        _run(cmd)
    out = work / "out.mp4"
    total = sum(clip_durations) - XFADE_TD * max(0, len(clip_durations) - 1)
    _master_audio(joined, out, _bgm_for(job_id, total, work))
    offsets = scene_offsets(clip_durations, XFADE_TD)
    # 장면이 화면에 나타나는 시각(카드가 붙은 장면은 카드부터)과 전체 길이 — 설명란 챕터(youtube_rules)가 쓴다.
    tts_stats["scene_starts"] = [round(offsets[k], 3) for k in scene_first_clip]
    tts_stats["total_seconds"] = round(total, 3)
    cues: list[Cue] = []
    for off, local in zip(offsets, scene_local_cues):
        for st, en, text in local:
            cues.append((off + st, off + en, text))
    # 완성 영상에서 자막과 실제 발화 시작이 맞는지 잰다(meta.tts.sync). 점검일 뿐이라 실패해도 영상은 그대로 낸다.
    try:
        tts_stats["sync"] = sync_check.measure(out, cues)
    except Exception:  # noqa: BLE001
        pass
    return out, cues


def render_video(scenes: list[dict[str, Any]], job_id: str = "adhoc",
                 image_fetcher: Any = None, voice: str = "ko-KR-Chirp3-HD-Aoede",
                 portrait: bool = False,
                 tts_stats: "dict[str, Any] | None" = None,
                 extra_image_fetcher: Any = None) -> tuple[Path, int, int, list[Cue]]:
    """장면당 클립 1개(배경+헤드라인+장면 내레이션 통째 합성) → xfade 합산 후 loudnorm 마스터 MP4.

    장면 안 추가 컷 그림(extra_image_prompts)은 extra_image_fetcher 로 그린다(없으면 image_fetcher). 워커는 여기에
    검수를 가볍게 하는 함수를 넘긴다 — 추가 그림은 영상 한 편에 수십 장이라 장마다 claude 검수를 걸면 오래 걸린다.

    tts_stats 를 주면 합성한 문장 수(sentences)와 Google TTS 가 실패해 macOS say 로 대체한 문장 수
    (fallback)를 채워 준다. 반환 튜플을 늘리지 않으려고 출력 인자로 받는다(호출부·테스트가 많이 물려 있다).
    Gemini 음성이면 실제로 쓴 음성(used_voice)과, 무료 음성으로 내려간 이유(engine_fallback)도 채운다."""
    if tts_stats is None:
        tts_stats = {}
    if not Path(FONT_PATH).exists():
        raise VideoError(f"한국어 폰트 없음: {FONT_PATH}")
    if dialogue.is_dialogue(scenes):
        # 대사에 화자 표시가 있는 대본은 고정 책방 무대로 간다(재렌더도 대본만 보고 같은 길을 탄다).
        from popory_content import dialogue_video
        return dialogue_video.render(scenes, job_id=job_id, image_fetcher=image_fetcher, portrait=portrait,
                                     tts_stats=tts_stats)
    work = TMP / f"video_{job_id}"
    work.mkdir(parents=True, exist_ok=True)
    clips: list[Path] = []
    scene_local_cues: list[list[Cue]] = []
    motion = MOTION_SHORTS if portrait else MOTION_LONGFORM
    shots_max = 1 if portrait else SCENE_SHOTS_MAX
    extra_fetcher = extra_image_fetcher or image_fetcher
    # 장면마다 추가 그림을 몇 장까지 그릴지 — 영상 전체 예산(VIDEO_EXTRA_SHOTS_MAX) 안에서 긴 장면부터 나눈다.
    extra_plan = (plan_extra_shots(scenes, per_scene_max=shots_max) if shots_max > 1 and extra_fetcher
                  else [0] * len(scenes))
    images_missing = 0
    images_total = 0
    # 줌 무빙 시작점을 job_id로 정해 같은 작업은 항상 같은 결과가 나오게 한다(_pick_bgm과 같은 방식).
    motion_base = zlib.crc32(job_id.encode()) % len(_MOTIONS)
    # 스크림은 배경에 굽지 않고 화면에 고정 오버레이한다 — 배경이 패닝으로 밀리기 때문.
    scrim_png = work / "scrim.png"
    _render_scrim_png(scrim_png, portrait=portrait)
    # Gemini 음성은 장면마다 한 번에 합성해 두고 시작한다. 한 장면이라도 실패하거나 월 상한을 넘을 것 같으면
    # 영상 전체를 무료 Cloud TTS 음성으로 만든다 — 영상 중간에 목소리가 바뀌는 것보다 낫다.
    scene_audio = None
    if gemini_tts.is_gemini_voice(voice):
        scene_audio = _gemini_scene_audio(scenes, voice, work, tts_stats)
        if scene_audio is None:
            voice = FALLBACK_VOICE
    tts_stats["used_voice"] = voice
    scene_first_clip: list[int] = []   # 장면마다 첫 클립(카드가 있으면 카드)의 번호 — 챕터 시각 계산용
    for i, scene in enumerate(scenes):
        caption = str(scene["caption"]).strip()
        narration = str(scene["narration"]).strip() or " "
        scene_first_clip.append(len(clips))
        # 카드가 붙은 장면은 그 장면이 시작되기 전에 카드 클립을 끼운다. cue 는 없으므로 빈 목록을
        # 같이 넣어 clip_durations 와 scene_local_cues 의 짝을 유지한다(자막 오프셋이 그 짝으로 계산된다).
        card = scene.get("card")
        if CARDS_ENABLED and isinstance(card, dict):
            try:
                clips.append(_card_clip(card, i, work, portrait=portrait))
                scene_local_cues.append([])
            except Exception:  # noqa: BLE001 — 카드는 장식. 실패해도 영상은 계속 만든다
                pass
        bg_bytes = None
        prompt = scene.get("image_prompt")
        if image_fetcher and prompt:
            try:
                bg_bytes = image_fetcher(prompt)
            except Exception:  # noqa: BLE001 — 이미지 실패는 단색 폴백
                bg_bytes = None
        if prompt:
            images_total += 1
            if bg_bytes is None:
                images_missing += 1
        nar = _scene_narration(i, narration, scene_audio[i] if scene_audio else None, voice, work, tts_stats)
        sentences, audio, seg_durs, gaps = nar.sentences, nar.audio, nar.seg_durs, nar.gaps
        # 챕터(상단 헤드라인)가 바뀌는 장면 경계엔 문장 사이보다 긴 호흡을 둔다(마지막 장면 뒤엔
        # 불필요). 무음은 클립에 포함되므로 dur·clip_durations에 반영돼 cue 오프셋이 자동 정합.
        # 장면 전환 크로스페이드(XFADE_TD)가 이 무음 끝을 살짝 먹어 실제 정적은 조금 짧게 들린다.
        if i < len(scenes) - 1:
            padded = work / f"{i}_chapter.wav"
            _append_silence(audio, CHAPTER_GAP, padded)
            audio = padded
        # 클립 길이를 프레임 경계로 올리고(_frame_align) 오디오도 같은 길이로 맞춘다 — 자막 시점은 그대로다.
        dur = _frame_align(_duration(audio))
        head_png = work / f"head_{i}.png"
        _render_headline_png(caption, head_png, portrait=portrait)
        # 헤드라인·문장 자막을 zoompan 위에 오버레이(줌과 무관하게 고정).
        spans = _spans_from_durations(seg_durs, gaps)
        scene_local_cues.append([(st, en, sentences[k]) for k, (st, en) in enumerate(spans)])
        # 장면 안에서 그림을 더 바꿀 때 쓸 추가 이미지. 이 장면 길이로 실제로 나눌 수 있는 컷 수만큼만 만든다
        # (짧은 장면에 쓰지도 않을 그림을 만들면 무료 한도와 검수 호출만 쓴다). 못 만든 것은 빼고 남은 것만 쓴다.
        starts = [st for st, _ in spans]
        extra_bgs: list[bytes] = []
        extra_ids: list[int] = []   # 각 추가 그림이 몇 번째 추가 프롬프트의 것인지(1부터) — 파일 이름에 쓴다
        if extra_plan[i] > 0:
            extra_prompts = [p for p in (scene.get("extra_image_prompts") or []) if p][: extra_plan[i]]
            usable = len(_shot_frames(starts, dur, 1 + len(extra_prompts))) - 1
            for idx, extra in enumerate(extra_prompts[:usable], start=1):
                images_total += 1
                try:
                    got = extra_fetcher(extra)
                except Exception:  # noqa: BLE001
                    got = None
                if got is None:
                    images_missing += 1
                else:
                    extra_bgs.append(got)
                    extra_ids.append(idx)
        if bg_bytes is None and extra_bgs:
            # 첫 그림만 실패했으면 다음 그림을 앞으로 당긴다(단색 화면보다 낫다)
            bg_bytes = extra_bgs.pop(0)
            extra_ids.pop(0)
        # 지난 렌더가 남긴 추가 컷 배경은 지운다 — 대본이 바뀐 뒤에도 남아 있으면 재렌더가 엉뚱한 그림을 다시 쓴다.
        for stale in work.glob(f"{i}_s*.png"):
            stale.unlink(missing_ok=True)
        # 컷마다 배경 한 장. 컷이 하나면(기본) 장면 전체가 그림 한 장이다. 컷 경계는 문장이 시작되는 자리에 둔다.
        shot_bgs = [bg_bytes, *extra_bgs]
        shot_frames = _shot_frames(starts, dur, len(shot_bgs))
        fw, fh = (PORTRAIT_W, PORTRAIT_H) if portrait else (LANDSCAPE_W, LANDSCAPE_H)
        shot_pngs: list[Path] = []
        shot_filters: list[str] = []
        for k, frames_k in enumerate(shot_frames):
            shot_dur = frames_k / FPS
            # 커버 크롭이 버리던 여유만큼 캔버스를 키워 그 안에서 패닝한다(확대율은 그대로 → 화질 손실 없음).
            pan_px = _pan_amplitude(shot_dur, _pan_headroom(_image_size(shot_bgs[k]), portrait)) if motion else 0
            canvas = (fw + pan_px, fh) if portrait else (fw, fh + pan_px)
            # 첫 컷은 예전 이름({i}.png) 그대로 — 재렌더가 그 파일을 배경으로 다시 쓴다. 추가 컷은 {i}_s{n}.png,
            # n 은 '몇 번째 추가 프롬프트의 그림인가'다(쓰인 컷 순번이 아니라) — 앞 그림이 실패해 한 칸씩 당겨져도
            # 재렌더가 프롬프트와 파일을 제대로 짝짓는다.
            shot_png = work / (f"{i}.png" if k == 0 else f"{i}_s{extra_ids[k - 1]}.png")
            _render_card("", "", shot_png, bg_image_bytes=shot_bgs[k], portrait=portrait,
                         canvas=canvas, scrim=False)
            shot_pngs.append(shot_png)
            shot_filters.append(_zoompan_filter(shot_dur, portrait, variant=motion_base + i + k,
                                                pan_px=pan_px, motion=motion))
        # 입력: 0=배경(첫 컷), 1=오디오, 2=헤드라인, 3=스크림, 4+=자막 조각, 그 뒤=추가 컷 배경.
        inputs = ["-loop", "1", "-i", str(shot_pngs[0]), "-i", str(audio),
                  "-loop", "1", "-i", str(head_png), "-loop", "1", "-i", str(scrim_png)]
        # 스크림·헤드라인은 화면에 고정(줌·패닝에 끌려다니지 않음). 스크림이 먼저 깔린다.
        graph = ";[v0][3:v]overlay=0:0[vs];[vs][2:v]overlay=0:0[vh]"
        prev = "vh"
        # 화면 자막은 한 줄씩 끊어 띄운다. cue(위에서 만든 SRT·번역 단위)는 문장 그대로 두고
        # 여기서만 쪼갠다 — 번역기에 문장 조각을 넘기면 주어·술어가 잘려 품질이 떨어진다.
        sub_wrap = SUB_WRAP_PORTRAIT if portrait else SUB_WRAP_LANDSCAPE
        n = 0
        for k, (st, en) in enumerate(spans):
            chunks = _wrap_chunks(sentences[k], sub_wrap)
            # 줄이 여럿이면 전환 시점을 그 문장 오디오의 실제 숨에 맞춘다(문장별 조각이 있을 때만).
            cuts = (_snap_chunk_cuts(nar.seg_audio[k], chunks, nar.speech[k])
                    if len(chunks) > 1 and k < len(nar.seg_audio) else None)
            for chunk, (cst, cen) in zip(chunks, _chunk_spans(chunks, st, nar.speech[k], en, cuts)):
                sub_png = work / f"sub_{i}_{n}.png"
                _render_subtitle_png(chunk, sub_png, portrait=portrait)
                inputs += ["-loop", "1", "-i", str(sub_png)]
                out = f"v{n + 1}"
                graph += (f";[{prev}][{n + 4}:v]overlay=0:0"
                          f":enable='between(t,{cst:.3f},{cen:.3f})'[{out}]")
                prev = out
                n += 1
        # 추가 컷 배경은 자막 입력 뒤에 붙인다(앞쪽 입력 번호가 바뀌지 않게).
        for extra_png in shot_pngs[1:]:
            inputs += ["-loop", "1", "-i", str(extra_png)]
        graph = _shots_graph(shot_filters, shot_frames, 4 + n) + graph
        clip = work / f"scene_{i}.mkv"
        graph += ";" + _clip_audio_chain("[1:a]", dur) + "[aout]"
        # 오디오는 PCM 으로 두고 영상·오디오 길이를 dur 로 정확히 맞춘다(-shortest 를 쓰지 않는다). AAC 는
        # 마지막 프레임을 무음으로 채워 클립마다 수십 ms 길어지고, 이어 붙이면 그 여분이 쌓여 소리가 밀린다.
        # 컷이 여럿이면 영상 프레임 수를 못 박는다. 이어 붙인(concat) 배경은 시간 눈금이 달라, 프레임 수가 3으로 나눠
        # 2가 남는 장면에서 "-t" 만으로는 한 프레임이 더 나간다(실측: 407프레임 장면 → 408프레임). 오디오는 그대로라
        # 그 장면마다 영상·자막이 소리보다 1프레임씩 늦어지고, 이어 붙이면 쌓인다(2026-11-29 검토에서 발견).
        pin_frames = ["-frames:v", str(sum(shot_frames))] if len(shot_frames) > 1 else []
        _run([
            FFMPEG_BIN, "-y", *inputs,
            "-filter_complex", graph,
            "-map", f"[{prev}]", "-map", "[aout]",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", str(FPS), *_x264_q(portrait), "-t", f"{dur:.6f}",
            *pin_frames, "-c:a", "pcm_s16le", str(clip),
        ])
        clips.append(clip)

    out, cues = _assemble(clips, scene_local_cues, scene_first_clip, job_id, work, portrait, tts_stats)
    return out, images_missing, images_total, cues


def _match_voice(pcm: bytes, rate: int, af: str, work: Path, tag: str) -> bytes:
    """ffmpeg 필터로 목소리를 기준에 맞춘 PCM. 실패하면 원본(맞추지 못해도 영상은 만든다)."""
    src, dst = work / f"match_{tag}_in.wav", work / f"match_{tag}_out.wav"
    try:
        gemini_tts.write_wav(pcm, rate, src)
        _run([MATCH_FFMPEG_BIN, "-y", "-i", str(src), "-af", af, "-ar", str(rate), "-ac", "1",
              "-c:a", "pcm_s16le", str(dst)])
        with wave.open(str(dst), "rb") as w:
            return w.readframes(w.getnframes())
    except Exception:  # noqa: BLE001
        return pcm


def _gemini_scene_audio(scenes: list[dict[str, Any]], voice: str, work: Path,
                        tts_stats: dict[str, Any], *, natural: "bool | None" = None,
                        min_pause: "float | None" = None, match: "bool | None" = None,
                        request: "dict[str, Any] | None" = None) -> "list[dict[str, Any] | None] | None":
    """장면 내레이션을 Gemini 로 합성해 장면별·문장별 WAV 조각으로 나눠 둔다.

    목소리는 요청마다 미세하게 달라지므로(화자 이름만 고정되고 소리는 매번 새로 생성된다) 연속한 장면을 묶어
    (롱폼 2요청·쇼츠 1요청) 한 번에 합성한다. 한 요청 안에서도 장면(문단)마다 음역대·밝기·음량이 달라지므로,
    다 받은 뒤 장면마다 영상 전체 기준에 맞춘다(_match_scenes).
    묶음 오디오의 숨에서 문장 경계를 되찾아 장면별로 나눈다(gemini_tts.split_chunk — 문장 조각의 말빠르기가
    주변과 맞는지로 고른다). 장면 사이는 빈 줄로 넘겨 모델이 문단 호흡을 둔다. 말빠르기가 주변과 크게 다른
    조각이 있는 장면만 따로 다시 합성하고, 그래도 안 되면 장면 통째로 쓴다.
    상한 초과가 예상되거나 합성이 실패하면 None(영상 전체를 무료 음성으로) — 이유는 tts_stats 에.

    natural(None 이면 NATURAL_PACING)이면 문장 조각으로 자르지 않는다 — 묶음 오디오를 장면 경계에서만 나누고
    장면 안은 모델이 낸 호흡 그대로 둔다(gemini_tts.split_scenes). 문장 경계는 자막 시점("cuts")으로만 넘긴다.
    min_pause·match·request(synthesize_scene 에 그대로 넘길 요청 형식 인자)는 비교 도구가 조건을 바꿔 들을 때만 준다."""
    natural = NATURAL_PACING if natural is None else natural
    min_pause = NATURAL_MIN_PAUSE if min_pause is None else min_pause
    match = gemini_tts.MATCH_ENABLED if match is None else match
    texts: list[str] = []
    weights: list[list[int]] = []
    for sc in scenes:
        narration = str(sc["narration"]).strip() or " "
        spoken = [spoken_text(s) for s in (_split_sentences(narration) or [narration])]
        texts.append(" ".join(spoken).strip())
        weights.append([len(s) for s in spoken])
    live = [i for i, t in enumerate(texts) if t]
    chunks = [[live[k] for k in grp] for grp in
              gemini_tts.plan_chunks([gemini_tts.plan_seconds([texts[i]]) for i in live])]
    reason = gemini_tts.budget_block_reason(["\n\n".join(texts[i] for i in grp) for grp in chunks])
    if reason:
        tts_stats["engine_fallback"] = reason
        return None
    out: list[dict[str, Any] | None] = [None] * len(scenes)
    # 장면 → (조각 PCM 목록, 샘플레이트, 통째 여부). 모든 묶음을 받은 뒤 장면마다 목소리를 맞추고 파일로 쓴다.
    raw: dict[int, tuple[list[bytes], int, bool]] = {}
    align: dict[str, Any] = {}      # 문장 정렬에서 가장 벗어난 말빠르기 비(진단용 — meta.tts.align)
    requests_made = 0
    extra_format: "str | None" = None

    def save(i: int, pieces: "list[bytes]", rate: int) -> None:
        raw[i] = (list(pieces), rate, False)

    def save_whole(i: int, pcm: bytes, rate: int) -> None:
        whole = gemini_tts.split_sentences(pcm, rate, [sum(weights[i])])
        raw[i] = ([whole[0] if whole else pcm], rate, True)
        tts_stats["split_fallback_scenes"] = tts_stats.get("split_fallback_scenes", 0) + 1

    cuts_by_scene: "dict[int, list[tuple[float, float]]]" = {}   # 자연 호흡 방식 — 장면 오디오 안의 문장 사이 숨

    def save_natural(i: int, pcm: bytes, rate: int, cuts: "list[tuple[float, float]] | None") -> None:
        if cuts is not None and len(cuts) == len(weights[i]) - 1:
            pcm, cuts = gemini_tts.stretch_pauses(pcm, rate, cuts, min_pause)
            cuts_by_scene[i] = cuts
        raw[i] = ([pcm], rate, True)

    def synth(grp: list[int]) -> tuple[bytes, int]:
        nonlocal requests_made, extra_format
        chars = sum(sum(weights[i]) for i in grp)
        for attempt in range(gemini_tts.NOTES_READ_RETRIES + 1):
            # 2026-12-20~24 매일 세 번 모두 지시문을 읽어 영상이 전부 예비 음성으로 내려갔다 — 같은 형식으로 다시 보내면
            # 또 읽는다. 다시 받을 땐 읽을 지시문이 아예 없는 형식으로 바꾼다 — structured 도 연출 한 줄이 장면마다 붙으면
            # 읽을 거리가 남으므로(2027-01-01 세 번 모두 탈락) 그 줄까지 뺀다.
            if attempt:
                extra_format = "structured"      # 뒤 묶음도 처음부터 이 형식으로 받는다
            args = {**(request or {}), **({"fmt": extra_format, "turn_style": ""} if extra_format else {})}
            pcm, rate = gemini_tts.synthesize_scene("\n\n".join(texts[i] for i in grp), voice, **args)
            requests_made += 1
            # 응답 원본을 남긴다 — 모델의 자연 숨 길이·장면별 목소리를 나중에 요청 없이 다시 잴 수 있게(작업 폴더라 곧 지워진다).
            # 버리는 응답도 남긴다 — 정말 없는 말을 읽었는지는 들어 봐야 안다.
            try:
                gemini_tts.write_wav(pcm, rate, work / f"gemini_req_{requests_made}.wav")
            except OSError:
                pass
            # 모델이 연출 지시문까지 읽었거나 없는 말을 붙였다 — 정렬은 이걸 문장으로 착각해 자막을 밀어 버리므로
            # 이 응답은 쓰지 않고 다시 받는다(meta.tts.extra_speech 에 남긴다).
            extra = gemini_tts.extra_speech(pcm, rate, chars, args.get("fmt"))
            if extra is None:
                break
            tts_stats.setdefault("extra_speech", []).append({"scenes": [grp[0], grp[-1]], **extra})
        else:
            raise gemini_tts.GeminiTTSError(
                f"대본에 없는 말이 계속 섞임(장면 {grp[0]}~{grp[-1]}, {gemini_tts.NOTES_READ_RETRIES + 1}회) — "
                "연출 지시문을 읽었을 수 있다")
        return pcm, rate

    try:
        for grp in chunks:
            pcm, rate = synth(grp)
            if natural:
                scene_parts = gemini_tts.split_scenes(pcm, rate, [weights[i] for i in grp], align)
                for i, part in zip(grp, scene_parts or [None] * len(grp)):
                    if part is not None:
                        save_natural(i, part[0], rate, part[1])
                        continue
                    # 이 장면의 경계를 믿을 수 없다(문장 중간에서 장면이 갈릴 수 있다) — 그 장면만 다시 합성해
                    # 통째로 쓴다. 한 장면짜리 오디오는 앞뒤 끝이 곧 장면 경계라 잘못 자를 일이 없다.
                    tts_stats["rechunked_scenes"] = tts_stats.get("rechunked_scenes", 0) + 1
                    pcm1, rate1 = synth([i])
                    trimmed = gemini_tts.split_sentences(pcm1, rate1, [sum(weights[i])])
                    pcm1 = trimmed[0] if trimmed else pcm1
                    save_natural(i, pcm1, rate1, gemini_tts.sentence_cuts(pcm1, rate1, weights[i]))
                continue
            parts = gemini_tts.split_chunk(pcm, rate, [weights[i] for i in grp], align)
            if parts is None:
                # 숨이 문장 수보다 적어 정렬 자체가 안 된다 — 장면마다 다시 합성한다
                parts = [None] * len(grp)
            for i, pieces in zip(grp, parts):
                if pieces is not None and len(pieces) == len(weights[i]):
                    save(i, pieces, rate)
                    continue
                # 이 장면 조각의 말빠르기가 주변과 크게 달랐다 — 모델이 문장을 건너뛰었거나 붙여 읽었을 수 있어
                # 그 장면만 다시 합성한다(목소리는 아래에서 다른 장면과 똑같이 맞춘다). 그래도 안 되면 장면 통째로 쓴다.
                tts_stats["rechunked_scenes"] = tts_stats.get("rechunked_scenes", 0) + 1
                pcm1, rate1 = synth([i])
                pieces = gemini_tts.split_sentences(pcm1, rate1, weights[i])
                if pieces and len(pieces) == len(weights[i]):
                    save(i, pieces, rate1)
                else:
                    save_whole(i, pcm1, rate1)
    except gemini_tts.GeminiTTSError as e:
        tts_stats["engine_fallback"] = f"합성 실패 — {e}"
        return None
    tts_stats["gemini_requests"] = requests_made
    if extra_format:
        tts_stats["request_format"] = extra_format
    if align:
        tts_stats["align"] = align
    if natural:
        tts_stats["pacing"] = "natural"
    if match:
        raw = _match_scenes(raw, weights, work, tts_stats)
    for i, (pieces, rate, whole) in raw.items():
        if whole:
            path = work / f"g{i}.wav"
            gemini_tts.write_wav(pieces[0], rate, path)
            out[i] = {"whole": path, "weights": weights[i]}
            # 장면 보정(_match_scenes)은 길이를 바꾸지 않으므로 숨 위치는 그대로 맞는다.
            if i in cuts_by_scene:
                out[i]["cuts"] = cuts_by_scene[i]
            continue
        paths = []
        for j, piece in enumerate(pieces):
            path = work / f"g{i}_{j}.wav"
            gemini_tts.write_wav(piece, rate, path)
            paths.append(path)
        out[i] = {"segments": paths}
    return out


# 장면 사이에 끼워 함께 보정하는 무음 — rubberband·셸프가 조각 경계 너머로 번지는 소리를 여기서 받아 내고 잘라 버린다.
SCENE_FILTER_SPACER_S = 0.25


@functools.lru_cache(maxsize=1)
def _has_rubberband() -> bool:
    """보정용 ffmpeg(MATCH_FFMPEG_BIN)에 rubberband(포먼트 보존 음높이 보정) 필터가 있는지. 없으면 장면 음높이는
    맞추지 않는다(밝기·음량만) — asetrate 는 포먼트까지 옮겨 장면마다 음색이 튄다."""
    try:
        r = subprocess.run([MATCH_FFMPEG_BIN, "-hide_banner", "-filters"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return " rubberband " in r.stdout


def _filter_pieces(pieces: "list[bytes]", rate: int, af: str, work: Path, tag: str) -> "list[bytes] | None":
    """조각들을 무음 사이에 이어 붙여 한 번에 ffmpeg 필터를 건 뒤 같은 자리에서 다시 자른다(빠르기가 바뀌면 비례해서).
    한 장면을 한 덩어리로 걸어야 장면 안 조각끼리 보정이 같다. 실패하면 None(호출측이 원본을 쓴다)."""
    gap = array("h", [0] * int(rate * SCENE_FILTER_SPACER_S)).tobytes()
    spans, buf, pos = [], [gap], len(gap) // 2
    for p in pieces:
        n = len(p) // 2
        spans.append((pos, pos + n))
        buf += [p[: n * 2], gap]
        pos += n + len(gap) // 2
    pcm = b"".join(buf)
    got = _match_voice(pcm, rate, af, work, tag)
    if got is pcm or not got:
        return None
    n_in, n_out = len(pcm) // 2, len(got) // 2
    samples = array("h")
    samples.frombytes(got[: n_out * 2])
    if _changes_length(af):
        scale = n_out / max(1, n_in)
    else:
        # 길이를 바꾸지 않는 필터(음높이·셸프)는 같은 자리에서 자른다. rubberband 는 입력 길이가 1024 의 배수면 끝에서
        # 약 80ms 를 버리는데(ffmpeg 6.1 실측), 예전처럼 길이 비율로 다시 자르면 장면 마지막 문장 끝이 그만큼 깎였다.
        # 빠진 끝은 뒤 무음 칸(SCENE_FILTER_SPACER_S) 안이라 무음으로 채운다.
        scale = 1.0
        if n_out < n_in:
            samples.extend([0] * (n_in - n_out))
    out = []
    for a, b in spans:
        piece = samples[round(a * scale):round(b * scale)]
        gemini_tts._fade(piece, rate)
        out.append(piece.tobytes())
    return out


def _changes_length(af: str) -> bool:
    """필터가 길이(말빠르기)를 바꾸는지 — atempo, 또는 tempo 가 1 이 아닌 rubberband."""
    return "atempo=" in af or bool(re.search(r"rubberband=[^,]*tempo=(?!1\.0000\b)", af))


def _speech_level(pieces: "list[bytes]", rate: int) -> tuple[float, int]:
    """장면 발화 프레임의 RMS 와 전체 피크(절댓값)."""
    s = _pcm16(b"".join(pieces))
    if not s:
        return 0.0, 0
    flags, frame = gemini_tts._quiet_frames(s, rate)
    energy = count = 0
    for k, quiet in enumerate(flags):
        if not quiet:
            chunk = s[k * frame:(k + 1) * frame]
            energy += sum(x * x for x in chunk)
            count += len(chunk)
    return (math.sqrt(energy / count) if count else 0.0), max(abs(x) for x in s)


def _scale_pieces(pieces: "list[bytes]", gain: float) -> "list[bytes]":
    return [array("h", (max(-32768, min(32767, int(x * gain))) for x in _pcm16(p))).tobytes() for p in pieces]


def _match_scenes(raw: "dict[int, tuple[list[bytes], int, bool]]", weights: "list[list[int]]", work: Path,
                  tts_stats: dict[str, Any]) -> "dict[int, tuple[list[bytes], int, bool]]":
    """장면마다 음높이·밝기·음량을 영상 전체 기준(장면들의 발화 길이 가중 중앙값)에 맞춘다(말빠르기는 재기만 한다).

    Gemini 는 한 요청 안에서도 문단(장면)이 바뀔 때마다 음역대를 바꿔 읽는다(2026-10-26 실측: 같은 요청 안
    5.7반음). 장면 전체를 한 번에 옮기므로 장면 안의 억양(질문·강조)은 그대로다. 음높이는 보정용 ffmpeg 에
    rubberband(포먼트 보존)가 있을 때만 ±MAX_SHIFT_FORMANT_SAFE 반음까지 옮긴다(없으면 engine=pitch_off). 결과는
    meta.tts.scene_match(장면별 잰 값·보정·보정 뒤 음높이, 장면 사이 음높이 폭 전후)."""
    g = gemini_tts
    formant_safe = _has_rubberband()
    profs: dict[int, dict] = {}
    for i, (pieces, rate, _) in raw.items():
        p = g.voice_profile(b"".join(pieces), rate, sum(weights[i]))
        if p and p["speech_s"] >= g.SCENE_MIN_SPEECH_S:
            profs[i] = p
    target = g.scene_target(list(profs.values()))
    # rubberband 가 없으면 음높이는 옮기지 않는다 — asetrate 로 장면마다 옮기면 포먼트(음색)가 장면마다 달라져
    # 챕터 경계마다 음색이 튄다(검토 실측: 16장면 중 14장면, 이웃 장면 사이 최대 2.7반음어치 포먼트 차이).
    limits = {"formant_safe": formant_safe,
              "pitch_deadzone": g.SCENE_PITCH_DEADZONE if formant_safe else math.inf,
              "tilt_deadzone": g.SCENE_TILT_DEADZONE_DB, "match_tempo": False}
    out: dict[int, tuple[list[bytes], int, bool]] = {}
    records = []
    target_rms = 32768 * 10 ** (g.TARGET_RMS_DBFS / 20)
    lim = 10 ** (g.SCENE_MAX_GAIN_DB / 20)
    for i in sorted(raw):
        pieces, rate, whole = raw[i]
        rms0, peak0 = _speech_level(pieces, rate)
        rec: dict[str, Any] = {"scene": i}
        p = profs.get(i)
        if target and p:
            rec.update(f0=round(p["f0"], 1), tilt_db=round(p["tilt_db"], 1), cps=round(p["cps"], 2), filters=[])
            lim_i = limits
            shift = g._semitones(target["f0"] / p["f0"])
            if abs(shift) > g.SCENE_TRUST_SEMITONES:
                # 옥타브 오측정처럼 믿을 수 없는 폭 — 음높이는 두고 밝기·음량만 맞춘다
                lim_i = {**limits, "pitch_deadzone": math.inf}
                rec["pitch_skipped"] = round(shift, 2)
            # 셸프 한 번으로는 밝기 차이가 7할 정도만 맞는다 — 다시 재서 남은 차이를 한 번 더 맞춘다. 두 번 합쳐도
            # 셸프는 MAX_TILT_DB 를 넘지 않게 1차에서 쓴 만큼 2차 상한을 줄인다.
            tilt_used = 0.0
            for k in range(2):
                af = g.match_filter(target, p, rate, tilt_only=k > 0, max_tilt=g.MAX_TILT_DB - tilt_used, **lim_i)
                if not af:
                    break
                tilt_used += sum(abs(float(x)) for x in re.findall(r"treble=g=(-?[\d.]+)", af))
                if k == 0 and peak0 > 16000:
                    # 셸프·음높이 보정이 피크를 올리므로 여유(-6dBFS)를 두고 건다 — 음량은 아래에서 다시 맞춘다
                    pieces = _scale_pieces(pieces, 16000 / peak0)
                got = _filter_pieces(pieces, rate, af, work, f"s{i}_{k}")
                if got is None:
                    break
                pieces = got
                rec["filters"].append(af)
                p = g.voice_profile(b"".join(pieces), rate, sum(weights[i])) or p
            rec["after_f0"] = round(p["f0"], 1)
        # 음량은 필터를 다 건 뒤에 맞춘다(셸프·음높이 보정이 음량·피크를 바꾼다). 목표는 발화 RMS -20 dBFS,
        # 원래 음량에서 ±SCENE_MAX_GAIN_DB 안, 피크 32000 아래.
        rms1, peak1 = _speech_level(pieces, rate)
        gain = 1.0
        if rms0 and rms1:
            want = max(rms0 / lim, min(rms0 * lim, target_rms))
            gain = min(want / rms1, 32000 / max(1, peak1))
            if abs(20 * math.log10(gain)) >= 0.1:
                pieces = _scale_pieces(pieces, gain)
            rec["gain_db"] = round(20 * math.log10(rms1 * gain / rms0), 1)
        records.append(rec)
        out[i] = (pieces, rate, whole)

    def spread(key: str) -> "float | None":
        f0s = [r[key] for r in records if r.get(key)]
        return round(12 * math.log2(max(f0s) / min(f0s)), 2) if len(f0s) > 1 else None

    tts_stats["scene_match"] = {
        "engine": "rubberband" if formant_safe else "pitch_off",
        "target_f0": round(target["f0"], 1) if target else None,
        "spread_semitones": spread("f0"), "spread_after_semitones": spread("after_f0"),
        "scenes": records,
    }
    return out


def _pcm16(pcm: bytes) -> array:
    a = array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    return a


def tts_meta(voice: str, stats: "dict[str, Any]") -> dict[str, Any]:
    """영상별 TTS 기록 — 어느 음성·속도로 만들었는지, Google TTS 가 실패해 say 로 대체한 문장이 있는지.
    기본 음성이 바뀌어도(과거 영상에 무엇이 쓰였는지) 나중에 역추적할 수 있게 job meta 에 남긴다.
    voice 는 요청한 음성, stats["used_voice"] 는 실제로 쓴 음성(Gemini 가 무료 음성으로 내려갔으면 다르다)."""
    fallback = int(stats.get("fallback", 0))
    used = str(stats.get("used_voice") or voice)
    gemini = gemini_tts.is_gemini_voice(used)
    meta: dict[str, Any] = {
        "voice": used,
        "family": voice_family(used),
        # Gemini 는 말속도 값을 받지 않는다(연출 지시로 정한다). 모듈 속성으로 읽어 실제 쓰인 값과 같게 한다.
        "speaking_rate": None if gemini else _tts.SPEAKING_RATE,
        "sentences": int(stats.get("sentences", 0)),
        "fallback_sentences": fallback,
        "fallback": fallback > 0 or bool(stats.get("engine_fallback")),
    }
    if used != voice:
        meta["requested_voice"] = voice
    if stats.get("engine_fallback"):
        meta["engine_fallback"] = str(stats["engine_fallback"])
    for key in ("split_fallback_scenes", "rechunked_scenes", "gemini_requests"):
        if stats.get(key):
            meta[key] = int(stats[key])
    if stats.get("total_seconds"):
        meta["total_seconds"] = stats["total_seconds"]   # 자동 공개 판정(evolve.blockers)이 길이를 본다
    if stats.get("voices"):
        meta["voices"] = stats["voices"]   # 대화 영상의 화자별 음성
        meta["speaking_rate"] = _tts.fallback_rate(used)
    if stats.get("scene_match"):
        meta["scene_match"] = stats["scene_match"]
    if stats.get("sync"):
        meta["sync"] = stats["sync"]
    if stats.get("align"):
        meta["align"] = stats["align"]
    if stats.get("extra_speech"):
        meta["extra_speech"] = stats["extra_speech"]   # 버리고 다시 받은 응답(지시문 낭독 의심)
    if gemini:
        # 어떤 방식으로 만든 영상인지 — 방식(요청 형식·자연 호흡)을 바꾼 경계에서 영상끼리 견줄 수 있게 남긴다.
        meta["request_format"] = stats.get("request_format") or gemini_tts.REQUEST_FORMAT
        if stats.get("pacing"):
            meta["pacing"] = str(stats["pacing"])
    return meta


def make_video(*, topic: str, sources: list[dict[str, Any]], style_samples: list[str],
               job_id: str = "adhoc", image_fetcher: Any = None, scene_count: int = 8,
               image_style_kw: str = "photorealistic, cinematic",
               voice: str = "ko-KR-Chirp3-HD-Aoede",
               portrait: bool = False,
               system_prompt_builder=None, user_msg_builder=None,
               extra_image_fetcher: Any = None,
               script_parser=None, script_check=None) -> tuple[Path, list[dict[str, Any]], dict[str, Any], int, int, list[Cue]]:
    scenes, meta = generate_scenes(topic=topic, sources=sources, style_samples=style_samples,
                                   job_id=job_id, scene_count=scene_count, image_style_kw=image_style_kw,
                                   system_prompt_builder=system_prompt_builder, user_msg_builder=user_msg_builder,
                                   feature="shorts_script" if portrait else "video_script",
                                   **({"script_parser": script_parser} if script_parser else {}))
    # 첫 장면이 훅 규칙을 지켰는지 판정하고, 어겼으면 앞 문장만 고친다(fail-open). 롱폼은 프리후크(첫 문장에
    # 결과), 쇼츠는 쇼츠 기준(30자 안쪽·질문 훅 허용)으로 본다. 오탈자 검수보다 먼저 — 새로 쓴 문장도 그 검수를 거치게.
    if dialogue.is_dialogue(scenes):
        view = dialogue.hook_view(scenes)
        meta["hook_check"] = check_hook(view, meta, split=_split_sentences, job_id=job_id, shorts=portrait)
        dialogue.apply_hook(scenes, view)
    else:
        meta["hook_check"] = check_hook(scenes, meta, split=_split_sentences, job_id=job_id, shorts=portrait)
    # 렌더 전에 오탈자·고유명사 검수(치환만, fail-open). TTS·자막·제목·태그가 모두 이 대본에서
    # 나가므로 여기서 한 번 잡으면 전부 같이 고쳐진다. 결과는 meta 에 남겨 포털에서 볼 수 있게 한다.
    spoken = [s["narration"] for s in scenes] if dialogue.is_dialogue(scenes) else None
    meta["script_review"] = review_script(scenes, meta, job_id=job_id)
    if script_check:
        # 사람이 보지 않고 공개하는 영상(evolve)은 여기서 사실을 한 번 더 확인하고 고친다 — 렌더 뒤엔 고칠 수 없다.
        script_check(scenes, meta, job_id)
    if spoken and not dialogue.is_dialogue(scenes):
        # 치환이 화자 표시를 지웠다. 표시 없는 대사는 렌더가 낭독으로 읽으므로 고치기 전 대사로 되돌린다.
        for s, text in zip(scenes, spoken):
            s["narration"] = text
        meta["fact_check"] = {"publish": False, "issues": ["교정이 화자 표시를 깨뜨려 되돌림"]}
    # 태그는 15개까지(중복 제거), 제목·썸네일 문구·검색어 규칙은 어겼는지만 남긴다(youtube_rules, 경고만).
    if "tags" in meta:
        meta["tags"] = normalize_tags(meta.get("tags"))
    meta["package_check"] = check_package(meta, shorts=portrait)
    tts_stats: dict[str, Any] = {}
    # 추가 컷 그림 함수는 줬을 때만 넘긴다(안 주면 render_video 가 image_fetcher 를 그대로 쓴다).
    extra_kw = {"extra_image_fetcher": extra_image_fetcher} if extra_image_fetcher else {}
    mp4, img_missing, img_total, cues = render_video(scenes, job_id=job_id, image_fetcher=image_fetcher, voice=voice,
                                                     portrait=portrait, tts_stats=tts_stats, **extra_kw)
    meta["tts"] = tts_meta(voice, tts_stats)
    if not portrait:
        # 롱폼만 설명란에 챕터를 넣는다(쇼츠는 챕터가 표시되지 않는다).
        meta = attach_chapters(meta, scenes, tts_stats)
    # 대본만 두고 음성·자막을 다시 만들 때(재렌더) 배경·카드를 되살릴 수 있게 장면 정보를 남긴다.
    meta["scenes"] = scene_records(scenes)
    return mp4, scenes, meta, img_missing, img_total, cues
