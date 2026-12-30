# 포털 큐에서 컨텐츠 작업을 claim → claude 생성 → 결과 회신. __main__ 은 무한 poll 루프.
import base64
import datetime
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from io import BytesIO
from pathlib import Path

import requests
from PIL import Image

from popory_content.generate import (generate, GenerateError, generate_youtube_post,
                                     set_model_overrides, set_effort_overrides, model_for, effort_for,
                                     is_usage_limit,
                                     usage_limited)
from popory_content.video_prompt import build_shorts_system_prompt, build_shorts_user_message
from popory_content.youtube_rules import attach_chapters
from popory_content.video import make_video, media_tools_problem, VideoError, render_thumbnail, render_video, tts_meta, TMP
from popory_content.rerender import (parse_script, load_backgrounds, load_extra_backgrounds, build_scenes,
                                     scene_records, image_fetcher as rerender_fetcher)
from popory_content.subtitles import to_srt
from popory_content.translate import translate_lines
from popory_content.youtube_upload import upload, upload_caption, set_thumbnail
from popory_content.options import parse_options, parse_shorts_options, SCENE_COUNT, SHORT_SCENE_COUNT, VOICE, STYLE
from popory_content.jwt_signer import KeyMaterial, sign_for_portal
from popory_content.portal_client import MultipartUnsupported, PortalClient, PortalError
from popory_content.log import append_log
from popory_content import evolve
from popory_content import runtime_info
from popory_content.usage import cached_claude_usage
from popory_content.tts_config import build_tts_config
from popory_content.instagram_image_prompt import build_carousel_system_prompt, build_carousel_user_message
from popory_content.instagram_image_contract import parse_carousel
from popory_content.instagram_image_render import render_carousel
from popory_content.instagram_upload import upload_reels, upload_carousel, InstagramUploadError
from popory_content.facebook_upload import upload_reels as fb_upload_reels
from popory_content.youtube_playlist import assign_to_playlist
from popory_content import image_providers
from popory_content.image_look import apply_look
from popory_content.image_review import (apply_people_policy, harden_prompt, has_person,
                                          is_unavailable, review_image)
from popory_content.seo_review import review_blog, review_youtube_post
from popory_content.seo_title import strip_prefix
from popory_content.publish_browser import run_publish_once

LOGS_DIR = Path(__file__).resolve().parent.parent / "logs"
WORKER_AREA = "content-worker"
SUB_LANGS = ("ko", "en", "zh", "ja")
# 업로드한 영상을 주제별 재생목록에 자동 분류(끄려면 0). 실패해도 업로드 done 은 유지.
PLAYLIST_ENABLED = os.environ.get("POPORY_YOUTUBE_PLAYLISTS", "1") != "0"


def _generate_carousel(*, topic: str, sources: list, style_samples: list, job_id: str, slide_count: int):
    """Claude CLI로 캐러셀 슬라이드 배열 생성."""
    from popory_content.generate import run_claude_cli
    sp = build_carousel_system_prompt(style_samples, slide_count=slide_count)
    um = build_carousel_user_message(topic, sources)
    return run_claude_cli(system_prompt=sp, user_msg=um, parse=parse_carousel, job_id=job_id,
                          model=model_for("carousel"), effort=effort_for("carousel"))
POLL_INTERVAL_SECONDS = 20
# 유휴 폴 간격 지수 백오프 상한. 잡이 없을 때 D1 폴링 read 를 줄인다
# (2026-09-01 무료 티어 일일 row read 한도 소진). 새 잡 최대 대기 = 이 상한.
IDLE_BACKOFF_MAX_SECONDS = int(os.environ.get("POPORY_IDLE_BACKOFF_MAX", "60"))
# 서비스 JWT 수명. 60초는 시계 오차·느린 요청에 취약(일시 401 관측) → 여유 상향.
TOKEN_TTL_SECONDS = 300


def next_idle_sleep(current: float) -> float:
    """유휴가 이어질 때 다음 폴 대기 시간 — 2배씩 늘리되 상한에서 멈춘다."""
    return min(current * 2, IDLE_BACKOFF_MAX_SECONDS)


def _is_claude_auth_failure(err: str) -> bool:
    """claude CLI 인증 만료 신호. 상주 데몬 키체인 갱신 실패 시 발생하며 문구가 여러 가지다."""
    return (
        "Not logged in" in err
        or "Please run /login" in err
        or "OAuth session expired" in err
        or "Failed to authenticate" in err
    )


NOTIFY_SH = "/Users/daegong/projects/popory/services/healthcheck/notify.sh"


def _auth_hint() -> str:
    """인증이 깨졌을 때 사람이 할 조치. 장기 토큰 모드에선 /login 이 소용없다(환경변수 토큰이 우선) —
    틀린 처방을 내면 헛수고가 되므로 claude_token.sh 가 내보낸 모드별 문구를 쓴다."""
    return os.environ.get("POPORY_CLAUDE_AUTH_HINT") or "터미널에서 claude /login"


def _notify_auth_failure() -> None:
    """인증 만료를 즉시 텔레그램으로 알린다. 사람이 고쳐야만 풀리기 때문이다.
    KeepAlive 재기동 루프에서 알림이 폭주하지 않게 발송측이 하루 1회로 억제한다."""
    try:
        subprocess.run(
            ["bash", NOTIFY_SH, "--once-key=worker_auth",
             f"[popory] 콘텐츠 워커 중단 — Claude 인증 만료. 조치: {_auth_hint()} 후 잡을 재시도하세요."],
            capture_output=True, timeout=20,
        )
    except Exception:  # noqa: BLE001 — 알림 실패가 종료 경로를 막으면 안 된다.
        pass


def _release(client, job_id: str) -> bool:
    """지금 처리할 수 없는 잡을 즉시 큐로 돌려준다. 실패해도 삼킨다 — 리스(90분)가 뒷받침한다.

    돌려주지 않으면 잡이 running 으로 남아 화면에 '생성 중' 으로 보인다. 실제로는 아무도 돌리고
    있지 않은데 최대 90분 동안 거짓말이 남고, 한도 쿨다운이 이어지면 그보다 더 오래 굳는다.

    잡이 더는 running 이 아니면(409 — 이미 회수·완료됨) 돌려줄 것이 없으므로 성공으로 본다.
    돌려줬거나 돌려줄 필요가 없으면 True, 포털에 닿지 못했으면 False."""
    try:
        client.post(f"/api/content/jobs/{job_id}/release", json=None)
        return True
    except PortalError as e:
        if e.status == 409:
            return True
        err = e
    except Exception as e:  # noqa: BLE001 — 되돌리기 실패는 로그만. 리스가 최후 방어선이다
        err = e
    append_log(LOGS_DIR, {"worker": "content", "status": "release_failed",
                          "job": job_id, "error": str(err)[:200]})
    return False


# ── 종료 신호와 고아 잡 ─────────────────────────────────────────────────────────
# launchctl kickstart -k·재부팅·launchctl bootout 은 워커에 SIGTERM 을 보내고 ExitTimeOut(기본 20초) 뒤 SIGKILL 한다.
# 예전엔 신호 처리기가 없어 렌더 도중 그대로 죽었고, 집었던 잡은 아무도 돌리지 않는데 running('생성 중')으로 남아
# 리스(90분)가 끝날 때까지 화면에 거짓말을 했다. 렌더는 최장 ~60분이라 20초 안에 끝낼 수 없으므로 끝내지 않고
# 큐로 돌려준다(다음 워커가 처음부터 다시 만든다).
#
# 두 겹으로 막는다:
#   1) SIGTERM/SIGINT → WorkerShutdown 을 메인 스레드에 던진다. run_once 가 잡아 잡을 release 하고 다시 던진다.
#   2) 집은 잡 ID 를 파일(CURRENT_JOB_NAME)에 적어 둔다. SIGKILL·정전·release 실패처럼 1) 이 못 한 경우에는
#      다음 워커가 시작하면서 그 잡을 release 한다. 이 워커가 집었던 잡만 건드린다 — 다른 running 잡은 모른다.
CURRENT_JOB_NAME = "current_job.json"


class WorkerShutdown(BaseException):
    """종료 신호. `except Exception` 이 생성 실패로 삼켜 failed 로 회신하지 않도록 BaseException 을 잇는다."""


_shutting_down = False


def _on_shutdown_signal(signum, frame) -> None:  # noqa: ARG001 — signal 처리기 서명
    """첫 신호에서만 던진다. 두 번째 신호가 release 회신 도중 끼어들어 정리를 끊지 않게 한다."""
    global _shutting_down
    if _shutting_down:
        return
    _shutting_down = True
    raise WorkerShutdown(signal.Signals(signum).name)


def install_signal_handlers() -> None:
    signal.signal(signal.SIGTERM, _on_shutdown_signal)
    signal.signal(signal.SIGINT, _on_shutdown_signal)


def _current_job_file() -> Path:
    return LOGS_DIR / CURRENT_JOB_NAME


def _remember_job(job_id: str) -> None:
    try:
        f = _current_job_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"job": job_id, "pid": os.getpid(), "claimed_at": int(time.time())}))
    except Exception as e:  # noqa: BLE001 — 기록 실패로 생성을 막지 않는다(리스가 뒷받침)
        append_log(LOGS_DIR, {"worker": "content", "status": "current_job_write_failed",
                              "job": job_id, "error": str(e)[:200]})


def _forget_job() -> None:
    try:
        _current_job_file().unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass


def recover_orphaned_job(client) -> str | None:
    """이전 워커가 집은 채로 죽은 잡을 큐로 돌려준다. 돌려준(또는 이미 정리된) 잡 ID, 없으면 None.

    포털에 닿지 못하면 파일을 남겨 다음 시작 때 다시 시도한다 — 그동안은 리스가 뒷받침한다."""
    try:
        job_id = json.loads(_current_job_file().read_text()).get("job")
    except FileNotFoundError:
        return None
    except Exception:  # noqa: BLE001 — 깨진 파일은 지우고 넘어간다
        _forget_job()
        return None
    if not job_id:
        _forget_job()
        return None
    if not _release(client, job_id):
        return None
    append_log(LOGS_DIR, {"worker": "content", "status": "orphan_released", "job": job_id})
    _forget_job()
    return job_id


# 영상 올리기. 한 요청 본문은 Cloudflare 엣지 한도(100MB)를 넘지 못한다 — 이 한도에 맞추느라 롱폼을 1.2Mbps 로 눌러
# 인코딩해 왔다(video._x264_q). 이 크기를 넘는 영상은 조각으로 나눠 올린다(포털 API 가 조각 업로드를 지원해야 한다).
# 기본 인코딩 설정에서는 영상이 이 크기를 넘지 않으므로 예전과 똑같이 한 번에 올라간다 — 화질 상한
# (POPORY_VIDEO_CRF·POPORY_VIDEO_MAXRATE)을 올린 뒤에야 조각 경로를 탄다.
def _env_mb(name: str, default: int, lo: int, hi: int) -> int:
    """MB 단위 환경변수를 [lo, hi] 로 읽어 바이트로. 빈 값·숫자가 아닌 값은 기본값 — 오타로 워커가 뜨지 못하면 안 된다."""
    try:
        value = int(float((os.environ.get(name) or "").strip() or default))
    except ValueError:
        value = default
    return max(lo, min(hi, value)) * 1024 * 1024


VIDEO_SINGLE_PUT_MAX_BYTES = _env_mb("POPORY_VIDEO_SINGLE_PUT_MB", 90, 1, 95)
# R2 규칙: 마지막을 뺀 조각은 5MiB 이상이고 크기가 같아야 한다. 조각 하나도 엣지 한도 안이어야 한다.
VIDEO_PART_BYTES = _env_mb("POPORY_VIDEO_PART_MB", 32, 5, 90)


def _upload_video(client, job_id: str, mp4: Path) -> None:
    def single() -> None:
        client.put_binary(f"/api/content/jobs/{job_id}/video", data=mp4.read_bytes(), content_type="video/mp4")

    if mp4.stat().st_size <= VIDEO_SINGLE_PUT_MAX_BYTES:
        single()
        return
    try:
        client.put_video_multipart(job_id, mp4, part_bytes=VIDEO_PART_BYTES)
    except MultipartUnsupported:
        # 포털 API 가 아직 조각 업로드를 모른다(워커만 먼저 갱신된 경우). 예전처럼 한 번에 올려 본다 — 엣지 한도
        # 안쪽(90~100MB)이면 그대로 올라가고, 넘으면 예전과 같은 413 으로 실패한다. 배포 순서 때문에 전에 되던 영상이
        # 안 되는 일은 없게 한다.
        single()


def run_once(client) -> bool:
    """큐에서 한 건 처리. 처리했으면 True, 큐가 비었으면 False."""
    data = client.post("/api/content/jobs/claim", json=None)
    if not data:
        return False
    job_id = data["job"]["id"]
    _remember_job(job_id)
    try:
        processed = _run_claimed(client, data)
    except WorkerShutdown as e:
        # 종료 신호로 렌더가 끊겼다. 잡을 큐로 돌려주고 종료를 이어 간다. release 에 실패하면 기록을 남겨
        # 다음 워커가 시작하면서 돌려준다(recover_orphaned_job).
        released = _release(client, job_id)
        append_log(LOGS_DIR, {"worker": "content", "status": "shutdown_released" if released else "shutdown_release_failed",
                              "job": job_id, "signal": str(e)})
        if released:
            _forget_job()
        raise
    except SystemExit:
        _forget_job()  # 인증 만료 종료 — 잡은 이미 failed 로 회신했다
        raise
    _forget_job()
    return processed


def _run_claimed(client, data: dict) -> bool:
    """집은 잡 하나를 끝까지 처리하고 회신한다. 실패는 failed 로, 사용량 한도는 release 로 돌려준다."""
    job = data["job"]
    sources = data.get("sources", [])
    samples = data.get("style_samples", [])
    job_id = job["id"]
    platform = job.get("platform", "naver-blog")
    try:
        if platform in ("youtube", "shorts"):
            # 영상 도구가 고장 났으면 대본·이미지를 만들기 전에 실패시킨다 — 끝에서 ffprobe 가 죽으면 claude 사용량과
            # 이미지 뉴런만 쓰고 실패한다. 고장은 맥미니에서 고쳐야 풀리므로 기다려도 소용없다(release 하지 않는다).
            problem = media_tools_problem()
            if problem:
                raise VideoError(problem)
        # 자가발전 루프가 이 주제로 세운 오늘의 계획(없으면 None → 예전 방식 그대로).
        plan = evolve.plan_for(job["topic"]) if platform in ("youtube", "shorts") else None
        if platform in ("youtube", "shorts") and _is_rerender(job):
            evolve.forget_gate(job_id)
            _rerender_video(client, job, data.get("draft"), portrait=platform == "shorts")
        elif platform == "youtube":
            opts = parse_options(job.get("params_json"))
            anchor = StyleAnchor(IMAGE_STYLE_ANCHOR)  # 작업마다 새로 — 톤이 작업 밖으로 새지 않게
            look = opts["image_style"]  # 장면 배경과 썸네일에 같은 화풍 지시를 붙인다(image_look)
            mp4, scenes, meta, img_missing, img_total, cues = make_video(
                topic=job["topic"], sources=sources, style_samples=samples, job_id=job_id,
                image_fetcher=lambda p: _safe_image(client, p, job_id, anchor, "landscape", look=look),
                extra_image_fetcher=lambda p: _safe_image(client, p, job_id, anchor, "landscape", light=True,
                                                          look=look),
                scene_count=SCENE_COUNT[opts["length"]],
                image_style_kw=STYLE[opts["image_style"]],
                voice=VOICE[opts["voice"]],
                **(evolve.video_kwargs(plan, shorts=False) if plan else {}),
            )
            if plan:
                evolve.stamp(job_id, plan, meta, shorts=False, images_missing=img_missing)
            meta["worker_commit"] = runtime_info._short(runtime_info.LOADED_COMMIT)
            _log_tts_fallback(job_id, meta)
            _log_sync(job_id, meta)
            _log_scene_match(job_id, meta)
            _upload_video(client, job_id, mp4)
            _store_subtitles(client, job_id, cues)
            script = "\n\n".join(f"[{s['caption']}]\n{s['narration']}" for s in scenes)
            _maybe_put_thumbnail(client, job_id, meta, portrait=False, anchor=anchor, look=look)
            _finalize_video(client, job_id, script, meta, img_missing, img_total)
        elif platform == "shorts":
            opts = parse_shorts_options(job.get("params_json"))
            anchor = StyleAnchor(IMAGE_STYLE_ANCHOR)
            look = opts["image_style"]
            mp4, scenes, meta, img_missing, img_total, cues = make_video(
                topic=job["topic"], sources=sources, style_samples=samples, job_id=job_id,
                image_fetcher=lambda p: _safe_image(client, p, job_id, anchor, "portrait", look=look),
                scene_count=SHORT_SCENE_COUNT[opts["length"]],
                image_style_kw=STYLE[opts["image_style"]],
                voice=VOICE[opts["voice"]],
                portrait=True,
                **{"system_prompt_builder": build_shorts_system_prompt, "user_msg_builder": build_shorts_user_message,
                   **(evolve.video_kwargs(plan, shorts=True) if plan else {})},
            )
            if plan:
                evolve.stamp(job_id, plan, meta, shorts=True, images_missing=img_missing)
            meta["worker_commit"] = runtime_info._short(runtime_info.LOADED_COMMIT)
            _log_tts_fallback(job_id, meta)
            _log_sync(job_id, meta)
            _log_scene_match(job_id, meta)
            _upload_video(client, job_id, mp4)
            _store_subtitles(client, job_id, cues)
            script = "\n\n".join(f"[{s['caption']}]\n{s['narration']}" for s in scenes)
            _maybe_put_thumbnail(client, job_id, meta, portrait=True, anchor=anchor, look=look)
            _finalize_video(client, job_id, script, meta, img_missing, img_total)
        elif platform == "instagram-image":
            import json as _json
            params: dict = {}
            if job.get("params_json"):
                try:
                    params = _json.loads(job["params_json"])
                except Exception:
                    params = {}
            slide_count = int(params.get("slide_count", 7))
            slide_count = max(3, min(10, slide_count))
            slides, meta = _generate_carousel(
                topic=job["topic"], sources=sources, style_samples=samples,
                job_id=job_id, slide_count=slide_count,
            )
            anchor = StyleAnchor(IMAGE_STYLE_ANCHOR)
            images = render_carousel(
                slides, image_fetcher=lambda p: _safe_image(client, p, job_id, anchor, "square")
            )
            client.put_carousel(job_id, images)
            caption = meta.get("caption", "")
            _report(client, job_id, {"status": "review", "draft": caption, "meta": meta}, "review")
        elif platform == "youtube-post":
            draft, meta = generate_youtube_post(topic=job["topic"], job_id=job_id)
            # 생성 직후 SEO·AEO·GEO 검토(fail-open). 교정본 채택 여부·점수는 meta.seo_review 에 남는다.
            draft, meta = review_youtube_post(draft, meta, topic=job["topic"], job_id=job_id)
            _log_seo_review(job_id, meta)
            _report(client, job_id, {"status": "review", "draft": draft, "meta": meta}, "review")
        else:
            draft, meta = generate(topic=job["topic"], sources=sources, style_samples=samples, job_id=job_id)
            draft, meta = review_blog(draft, meta, topic=job["topic"], job_id=job_id)
            _log_seo_review(job_id, meta)
            # 제목 안전망. `[책 리뷰]` 같은 말머리는 검색 키워드를 제목 앞단에서 밀어낸다(seo_title.py).
            if meta.get("title"):
                meta["title"] = strip_prefix(str(meta["title"]))
            _report(client, job_id, {"status": "review", "draft": draft, "meta": meta}, "review")
    except Exception as e:  # noqa: BLE001 — 생성 실패는 failed 로 회신
        msg = str(e)
        if is_usage_limit(msg):
            # 사용량 한도는 이 잡의 결함이 아니다. failed 로 굳히면 한도가 걸린 동안 큐에 들어온
            # 잡이 전부 실패로 남아 사람이 하나씩 재시도해야 한다. 회신을 미루면 잡이 running 으로
            # 남고 API 의 러닝 리스(90분)가 queued 로 되돌려 한도가 풀린 뒤 자동으로 처리된다.
            append_log(LOGS_DIR, {"worker": "content", "status": "usage_limit_deferred",
                                  "job": job_id, "error": msg[:300]})
            _release(client, job_id)
            return True
        _report(client, job_id, {"status": "failed", "error": msg[:2000]}, "failed")
        if _is_claude_auth_failure(msg):
            # 상주 데몬이 오래 떠 있으면 claude OAuth 토큰 갱신(키체인 재기록)에 실패해
            # 'Not logged in' 이 난다. 프로세스를 종료하면 launchd KeepAlive 가 새
            # 프로세스로 재기동해 키체인 접근이 복구된다(자가 치유). 잡은 이미 failed
            # 회신했으므로 재시도하면 새 워커가 처리한다.
            append_log(LOGS_DIR, {"worker": "content", "status": "auth_failure_exit", "job": job_id})
            _notify_auth_failure()
            sys.exit(1)
    return True


def _log_tts_fallback(job_id: str, meta: dict) -> None:
    """Gemini 음성이 실패하거나 상한에 걸려 영상 전체가 폴백 음성으로 만들어졌으면 실패로 기록한다.

    예전엔 이유가 job meta(tts.engine_fallback)에만 남아, 매일 자동 생성 영상이 무료 음성으로 내려가도
    아무도 몰랐다(2026-10-06). `_failed` 상태라 포털 /admin/errors 로도 올라간다."""
    tts = meta.get("tts") if isinstance(meta.get("tts"), dict) else {}
    if tts.get("engine_fallback"):
        append_log(LOGS_DIR, {"worker": "content", "status": "gemini_tts_failed", "job": job_id,
                              "requested_voice": tts.get("requested_voice", ""), "used_voice": tts.get("voice", ""),
                              "error": str(tts["engine_fallback"])[:300]})


def _log_scene_match(job_id: str, meta: dict) -> None:
    """장면 음높이 맞추기를 못 했으면(보정용 ffmpeg 에 rubberband 없음) 실패로 기록한다(→ /admin/errors).
    조용히 넘어가면 '챕터마다 목소리가 바뀐다'가 다시 와도 아무도 모른다."""
    tts = meta.get("tts") if isinstance(meta.get("tts"), dict) else {}
    sm = tts.get("scene_match") if isinstance(tts.get("scene_match"), dict) else {}
    if sm.get("engine") == "pitch_off":
        append_log(LOGS_DIR, {"worker": "content", "status": "scene_pitch_match_failed", "job": job_id,
                              "error": ("ffmpeg 에 rubberband 가 없어 장면 음높이를 맞추지 못했습니다(밝기·음량만) — "
                                        f"장면 사이 음높이 폭 {sm.get('spread_semitones')}반음. 맥미니에서 brew install ffmpeg-full 후 워커 재시작")})


SYNC_P95_LIMIT_MS = 250     # 자막과 발화 시작이 이보다 크게 어긋난 cue 가 5% 넘으면 기록한다
SYNC_DRIFT_LIMIT_MS = 200   # 뒤로 갈수록 이만큼 넘게 밀리면(누적 어긋남) 기록한다


def _log_sync(job_id: str, meta: dict) -> None:
    """완성 영상의 자막-음성 싱크 점검(meta.tts.sync)이 나쁘면 실패로 기록한다(→ /admin/errors)."""
    tts = meta.get("tts") if isinstance(meta.get("tts"), dict) else {}
    sync = tts.get("sync") if isinstance(tts.get("sync"), dict) else None
    if not sync or not sync.get("judged"):
        return
    if sync.get("p95_ms", 0) > SYNC_P95_LIMIT_MS or abs(sync.get("drift_ms", 0)) > SYNC_DRIFT_LIMIT_MS:
        append_log(LOGS_DIR, {"worker": "content", "status": "sync_check_failed", "job": job_id,
                              "error": (f"자막-음성 어긋남 중앙 {sync.get('median_ms')}ms · 95% {sync.get('p95_ms')}ms · "
                                        f"최대 {sync.get('max_ms')}ms · 밀림 {sync.get('drift_ms')}ms · "
                                        f"{sync.get('bad')}/{sync.get('matched')} cue")})


def _json_obj(raw) -> dict:
    try:
        data = json.loads(raw) if raw else {}
    except (json.JSONDecodeError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _is_rerender(job: dict) -> bool:
    """포털의 '음성·자막만 다시 만들기' 표시. API 가 params_json.rerender 에 남긴다."""
    return _json_obj(job.get("params_json")).get("rerender") is True


def _rerender_video(client, job: dict, draft: str | None, portrait: bool) -> None:
    """저장된 대본은 그대로 두고 지금의 TTS 로 음성·자막·영상만 다시 만든다.

    대본 생성·오탈자 검수·후크 판정·썸네일은 건너뛴다(그대로 둔다). 배경은 맥미니에 남은 이전 렌더
    파일을 다시 쓰고, 없으면 meta.scenes 의 이미지 프롬프트로 새로 만든다(rerender.build_scenes)."""
    job_id = job["id"]
    opts = (parse_shorts_options if portrait else parse_options)(job.get("params_json"))
    meta = _json_obj(job.get("meta_json"))
    for key in ("images_missing", "images_total"):  # _finalize_video 가 이번 렌더 기준으로 다시 단다
        meta.pop(key, None)
    script = parse_script(draft)
    backgrounds = load_backgrounds(TMP / f"video_{job_id}", len(script))
    extras = load_extra_backgrounds(TMP / f"video_{job_id}") if backgrounds else {}
    scenes = build_scenes(script, meta, backgrounds, extras)
    anchor = StyleAnchor(IMAGE_STYLE_ANCHOR)
    if backgrounds:
        # 일부 장면만 새로 그려야 할 때 남은 배경의 톤을 따르게 한다.
        anchor.adopt(backgrounds[min(backgrounds)])
    shape = "portrait" if portrait else "landscape"
    look = opts["image_style"]
    fetch = rerender_fetcher(backgrounds, lambda p: _safe_image(client, p, job_id, anchor, shape, look=look), extras)
    voice = VOICE[opts["voice"]]
    tts_stats: dict = {}
    extra_fetch = rerender_fetcher(
        backgrounds, lambda p: _safe_image(client, p, job_id, anchor, shape, light=True, look=look), extras)
    mp4, img_missing, img_total, cues = render_video(scenes, job_id=job_id, image_fetcher=fetch, voice=voice,
                                                     portrait=portrait, tts_stats=tts_stats,
                                                     extra_image_fetcher=extra_fetch)
    meta["tts"] = tts_meta(voice, tts_stats)
    if not portrait:
        # 렌더를 새로 하면 장면 시각이 바뀐다 — 설명란 챕터를 새 시각으로 갈아 끼운다.
        meta = attach_chapters(meta, scenes, tts_stats)
    meta["scenes"] = scene_records(scenes)
    meta["rerender"] = {"at": int(time.time()), "reused_backgrounds": len(backgrounds),
                        "scenes": len(scenes)}
    # 어느 코드로 렌더했는지 — 고친 뒤 다시 만들었는데 증상이 그대로면 먼저 이 값을 본다(pull·재시작 누락).
    meta["worker_commit"] = runtime_info._short(runtime_info.LOADED_COMMIT)
    _log_tts_fallback(job_id, meta)
    _log_sync(job_id, meta)
    _log_scene_match(job_id, meta)
    append_log(LOGS_DIR, {"worker": "content", "status": "rerender", "job": job_id,
                          "commit": meta["worker_commit"],
                          "reused_backgrounds": len(backgrounds), "scenes": len(scenes),
                          "voice": meta["tts"].get("voice")})
    _upload_video(client, job_id, mp4)
    _store_subtitles(client, job_id, cues)
    _finalize_video(client, job_id, draft, meta, img_missing, img_total)


def _log_seo_review(job_id: str, meta: dict) -> None:
    """검토 결과를 로그에 남긴다. 검토기가 죽어 무검토로 나간 건(unavailable)을 따로 셀 수 있어야
    '점수가 안 나온 날'과 '다 좋았던 날'을 구분한다."""
    r = meta.get("seo_review") or {}
    status = r.get("status")
    if status == "ok":
        append_log(LOGS_DIR, {"worker": "content", "status": "seo_reviewed", "job": job_id,
                              "overall": r.get("overall"), "revised": r.get("revised")})
    elif status == "unavailable":
        append_log(LOGS_DIR, {"worker": "content", "status": "seo_review_error", "job": job_id,
                              "error": str(r.get("error", ""))[:200]})


def _report(client, job_id: str, body: dict, status_label: str) -> None:
    """결과 회신. 회신 자체가 실패해도 poll 루프를 죽이지 않는다(작업은 running 으로 남음).
    실패 회신의 error 는 append_log 에도 실어 로컬 로그·job_logs 에 남긴다 —
    content_jobs.error 는 retry 가 NULL 로 지우므로 원문 유실을 막으려 이중화한다."""
    try:
        client.patch(f"/api/content/jobs/{job_id}/result", json=body)
        record = {"worker": "content", "status": status_label, "job": job_id}
        if body.get("error"):
            record["error"] = body["error"]
        append_log(LOGS_DIR, record)
    except Exception as e:  # noqa: BLE001 — 회신 실패는 로그만 남긴다
        append_log(LOGS_DIR, {"worker": "content", "status": "report_failed", "job": job_id, "error": str(e)[:300]})


IMAGE_MAX_ATTEMPTS = 3
IMAGE_BACKOFF = [2, 5]
# 검수 탈락 시 프롬프트를 강화해 다시 뽑는 최대 라운드. 0 이면 검수만 하고 재생성은 안 한다.
# 장면당 최악 1+N 회 생성이라 배치 시간에 직결된다.
IMAGE_REVIEW_ROUNDS = int(os.environ.get("POPORY_IMAGE_REVIEW_ROUNDS", "2"))
IMAGE_FAIL_RATIO = 0.5
IMAGEGEN_URL = os.environ.get("POPORY_IMAGEGEN_URL", "http://localhost:8765/generate")
# 로컬 fp32 SDXL/SD 생성은 맥미니 16GB 메모리 압박에서 장면당 ~110초가 걸린다.
# 120초는 빠듯해 종종 read timeout → 재시도 낭비 → 단색 폴백을 유발했다. 여유 상향.
IMAGE_TIMEOUT_SECONDS = int(os.environ.get("POPORY_IMAGEGEN_TIMEOUT", "300"))
# 1순위 = Cloudflare(무료 ~10k neurons/일). klein-4b → schnell → 로컬 RealVisXL 순으로 물러선다.
# 한도 소진(4006)은 두 모델이 같은 뉴런 풀을 쓰므로 모델을 바꿔도 안 풀린다 — CF 경로 전체를 접는다.
USE_CF_IMAGE = os.environ.get("POPORY_USE_CF_IMAGE", "1") != "0"
CF_AI_IMAGE_PATH = "/api/content/ai-image"
# 2026-08-22 실호출로 규약 검증 후 klein-4b 로 전환했다. schnell 보다 한 세대 뒤 모델이라
# 손·얼굴 기형이 덜하다. 되돌리려면 POPORY_CF_IMAGE_MODEL=schnell 하나면 된다(배포 불필요).
CF_IMAGE_MODEL = os.environ.get("POPORY_CF_IMAGE_MODEL", "klein-4b")
# klein 이 실패했을 때 물러설 모델. 같은 무료 한도라 로컬(장당 ~18초)보다 먼저 시도할 값어치가 있다.
# 빈 값이면 물러서지 않고 바로 로컬로 간다.
CF_IMAGE_FALLBACK_MODEL = os.environ.get("POPORY_CF_IMAGE_FALLBACK_MODEL", "schnell")
# klein 만 치수를 받는다(schnell 은 1024×1024 고정).
# **포맷마다 따로 준다.** 한 쌍을 전역으로 쓰면 다른 포맷이 상한다 — 가로 3:2 원본을 쇼츠
# (9:16)에 쓰면 확대율은 1.875x 그대로인데(이득 0) 가로로 63%가 잘려 구도가 무너진다.
#
# 실측(video._pan_headroom):
#   가로형 1920×1080 프레임 ← 1024²   : 확대 1.875x, 패닝 여유 840px
#                            ← 1536×1024: 확대 1.250x, 패닝 여유 200px
#   세로형 1080×1920 프레임 ← 1024²   : 확대 1.875x, 여유 840px
#                            ← 1024×1536: 확대 1.250x, 여유 200px
# 3:2·2:3 은 확대를 33% 줄이는 대신 패닝 여유를 840→200px 로 줄인다. 30초 장면 팬은
# 210→200px 로 거의 그대로고, 53초 장면만 371→200px 로 짧아진다. 화질을 택한 교환이다.
# 되돌리려면 POPORY_CF_IMAGE_SIZE_LANDSCAPE= (빈 값) 으로 두면 모델 기본 1024² 다.
def _parse_size(raw: str) -> tuple[int | None, int | None]:
    """"1536x1024" → (1536, 1024). 빈 값·형식 오류면 (None, None) = 모델 기본."""
    try:
        w, h = raw.lower().split("x", 1)
        return int(w), int(h)
    except Exception:  # noqa: BLE001
        return None, None


CF_IMAGE_SIZES = {
    "landscape": _parse_size(os.environ.get("POPORY_CF_IMAGE_SIZE_LANDSCAPE", "1536x1024")),
    "portrait": _parse_size(os.environ.get("POPORY_CF_IMAGE_SIZE_PORTRAIT", "1024x1536")),
    # 캐러셀은 1080×1080 정사각이라 원본도 정사각이어야 한다. 1024² 면 확대 1.055x 로 충분하다.
    "square": _parse_size(os.environ.get("POPORY_CF_IMAGE_SIZE_SQUARE", "")),
}
# 스타일 앵커 — 한 작업의 첫 이미지를 줄여 두고 이후 장면에 참조로 물려 색감·조명을 잇는다.
# "전 장면 색감·조명 일관" 규칙을 프롬프트 문구가 아니라 모델 입력으로 강제하는 수단이다.
# klein 만 참조를 받으므로 schnell·로컬 폴백 경로에서는 자연히 비활성이다.
IMAGE_STYLE_ANCHOR = os.environ.get("POPORY_IMAGE_STYLE_ANCHOR", "1") != "0"
ANCHOR_MAX_PX = 480            # 라우트가 요구하는 512×512 미만
ANCHOR_MAX_BYTES = 400 * 1024  # 라우트 상한 512KB 안쪽
# 참조를 넣는 것만으로는 부족하다 — 실측에서 참조가 제대로 먹은 호출은 프롬프트가 image 0 을
# 명시했다. 명시 없이 이미지만 물리면 모델이 참조를 재현하려 들 수 있다.
ANCHOR_PROMPT_PREFIX = "Match the color grading, lighting and overall mood of image 0. "
CF_PROMPT_MAX = 1500  # 라우트 상한. 접두사를 붙여 넘기면 400 이라 그럴 땐 앵커를 포기한다.
# 화풍 지시(image_look) 뒤에 더 붙는 것들의 자리 — 인물 정책·재생성 힌트(최대 약 290자)와 앵커 접두사(65자).
# 이만큼 남지 않는 긴 프롬프트에는 화풍 지시를 붙이지 않는다(상한을 넘겨 400 으로 그림이 비는 것보다 낫다).
LOOK_HEADROOM = 400
CF_QUOTA_FILE = LOGS_DIR / "cf_quota.json"
# 포털 readiness 하트비트(생성 가능 여부 페이지용).
HEARTBEAT_PATH = "/api/content/worker-heartbeat"
HEARTBEAT_INTERVAL_SECONDS = int(os.environ.get("POPORY_HEARTBEAT_INTERVAL", "30"))
IMAGEGEN_HEALTH_URL = IMAGEGEN_URL.replace("/generate", "/health")
# TTS 설정 스냅샷은 프로세스가 도는 동안 변하지 않는다(env 는 시작 시 읽힌다). 매 하트비트(30초)마다
# 3KB 를 D1 에 쓸 이유가 없어 첫 보고와 이후 이 횟수마다만 싣는다(기본 120회 ≈ 1시간).
# 첫 보고가 실패해도 다음 주기에 다시 싣도록 report_heartbeat 가 성공 여부로 카운터를 관리한다.
TTS_REPORT_EVERY = int(os.environ.get("POPORY_TTS_REPORT_EVERY", "120"))
# 스냅샷을 실은 보고가 거부되면 이 박자 뒤에 다시 시도한다(매 박자 재시도하면 같은 요청이 30초마다 실패한다).
TTS_RETRY_BEATS = int(os.environ.get("POPORY_TTS_RETRY_BEATS", "10"))


# 상위 이미지 모델(유료, 선택 스위치 — 기본은 꺼짐). 무료 경로(klein-4b)는 프롬프트를 아무리 다듬어도 구글·오픈AI 의
# 상위 모델이 내는 질감·조명·구도에는 못 미친다. 이 값을 넣으면 영상·쇼츠의 장면 배경과 썸네일을 그 모델로 먼저
# 만들고, 실패하거나 하루 상한을 넘으면 예전 무료 경로로 물러난다(영상은 끊기지 않는다). 캐러셀은 대상이 아니다.
#   POPORY_IMAGE_PROVIDER=gemini:gemini-nano-banana-2.1     (표기는 image_providers.py 머리말, 키는 GEMINI_API_KEY)
# 먼저 scripts/compare_images.py 로 눈으로 비교한 뒤 켠다. **Gemini 모델은 TTS 와 같은 선불 크레딧을 쓴다** —
# 크레딧이 바닥나면 음성까지 예비 음성으로 떨어지므로(2026-11 사고) 하루 장수 상한으로 지출을 묶는다.
IMAGE_PROVIDER = os.environ.get("POPORY_IMAGE_PROVIDER", "").strip()


def _env_count(name: str, default: int, lo: int, hi: int) -> int:
    """정수 환경변수를 [lo, hi] 로. 빈 값·숫자가 아닌 값은 기본값 — 오타로 워커가 뜨지 못하면 안 된다."""
    try:
        value = int(float((os.environ.get(name) or "").strip() or default))
    except ValueError:
        value = default
    return max(lo, min(hi, value))


# 하루(UTC)에 상위 모델로 만드는 그림 수 상한. 10분 영상 한 편이 장면 17장 안팎 + 썸네일 + 재생성이라 기본 60 이면
# 롱폼 두세 편이다(Nano Banana 2.1 1K 장당 $0.034 기준 하루 최대 약 $2). 넘으면 그날은 무료 경로로 만든다.
IMAGE_PROVIDER_DAILY_MAX = _env_count("POPORY_IMAGE_PROVIDER_DAILY_MAX", 60, 0, 2000)
IMAGE_PROVIDER_FILE = LOGS_DIR / "image_provider.json"
IMAGE_PROVIDER_SHAPES = ("landscape", "portrait")   # 영상·쇼츠만. 캐러셀(square)·치수 없는 호출은 무료 경로 그대로
_PROVIDER_STATUS = re.compile(r"→ (\d{3})\b")


def _verify_image(data: bytes) -> None:
    """이미지 응답이 디코드 가능한 완전한 이미지인지 확인한다. 연결 끊김으로 잘린
    바이트(BrokenPipe)면 raise → 재시도·image_failed 로깅으로 이어져 조용한 단색 폴백을 막는다."""
    if not data:
        raise RuntimeError("empty image response")
    Image.open(BytesIO(data)).load()  # 잘린/깨진 이미지면 여기서 예외


def _utc_today() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def _cf_exhausted_today() -> bool:
    """CF 무료 한도(4006)가 오늘(UTC) 소진됐는지. 다음 UTC 날 자동 리셋."""
    try:
        return json.loads(CF_QUOTA_FILE.read_text()).get("exhausted_date") == _utc_today()
    except Exception:  # noqa: BLE001 — 파일 없음/깨짐이면 미소진으로 간주
        return False


def _mark_cf_exhausted() -> None:
    try:
        CF_QUOTA_FILE.write_text(json.dumps({"exhausted_date": _utc_today()}))
    except Exception:  # noqa: BLE001
        pass


def _imagegen_ok() -> bool:
    """로컬 imagegen 서버 /health 응답 여부."""
    try:
        return requests.get(IMAGEGEN_HEALTH_URL, timeout=3).status_code == 200
    except Exception:  # noqa: BLE001
        return False


def _cf_reset_date() -> str | None:
    """CF 무료 한도가 오늘 소진됐다면 리셋되는 다음 UTC 날짜(YYYY-MM-DD), 아니면 None."""
    if not _cf_exhausted_today():
        return None
    tomorrow = datetime.datetime.now(datetime.timezone.utc).date() + datetime.timedelta(days=1)
    return tomorrow.strftime("%Y-%m-%d")


def heartbeat_payload(*, with_tts: bool = False) -> dict:
    """포털에 보고할 워커 생성 readiness 상태. with_tts 면 어드민 TTS 화면용 설정 스냅샷을 함께 싣는다."""
    payload = {
        "cf_image_exhausted": _cf_exhausted_today(),
        "cf_reset_date": _cf_reset_date(),
        "imagegen_ok": _imagegen_ok(),
        "usage": cached_claude_usage(),
    }
    if with_tts:
        try:
            payload["tts"] = build_tts_config()
        except Exception as e:  # noqa: BLE001 — 설정 화면용 부가 정보. 실패해도 하트비트(생성 가능 판정)는 보낸다
            append_log(LOGS_DIR, {"worker": "content", "status": "tts_config_failed", "error": str(e)[:200]})
    return payload


def report_heartbeat(client, *, with_tts: bool = False) -> bool:
    """포털에 하트비트 보고. 실패는 non-fatal(생성 작업에 영향 없음). 보냈으면 True."""
    try:
        client.post(HEARTBEAT_PATH, json=heartbeat_payload(with_tts=with_tts))
        return True
    except Exception as e:  # noqa: BLE001
        append_log(LOGS_DIR, {"worker": "content", "status": "heartbeat_failed", "error": str(e)[:200]})
        return False


def heartbeat_loop(client, stop: threading.Event) -> None:
    """백그라운드 스레드 — 메인 루프가 긴 생성 잡(10분 영상 등)에 블로킹돼도
    하트비트를 끊김 없이 보낸다. 예전엔 루프 사이에서만 보내 생성 중엔 끊겨
    포털이 워커를 오프라인으로 오판했다. PortalClient 는 호출마다 새 연결·서명이라
    메인 스레드와 client 를 공유해도 안전하다."""
    since_tts = TTS_REPORT_EVERY          # 첫 박자에 바로 싣는다
    while not stop.is_set():
        with_tts = since_tts >= TTS_REPORT_EVERY
        ok = report_heartbeat(client, with_tts=with_tts)
        if with_tts and not ok:
            # 스냅샷이 실린 요청이 거부돼도 생존 신호는 끊기면 안 된다 — 안 보내면 포털이 워커를
            # 오프라인(120초 무보고)으로 보고 생성 가능 판정이 꺼진다. 부가 정보가 본 기능을 죽이면 안 된다.
            report_heartbeat(client)
            since_tts = max(0, TTS_REPORT_EVERY - TTS_RETRY_BEATS)   # 잠시 뒤 다시 싣는다
        else:
            since_tts = 1 if with_tts else since_tts + 1
        stop.wait(HEARTBEAT_INTERVAL_SECONDS)


def _provider_state() -> dict:
    """오늘(UTC)의 상위 모델 사용 기록 {"date", "count", "down"}. 날짜가 바뀌었거나 파일이 없으면 새로 시작한다."""
    try:
        state = json.loads(IMAGE_PROVIDER_FILE.read_text())
        if isinstance(state, dict) and state.get("date") == _utc_today():
            return state
    except Exception:  # noqa: BLE001 — 파일 없음/깨짐이면 0 에서 시작
        pass
    return {"date": _utc_today(), "count": 0}


def _save_provider_state(state: dict) -> None:
    try:
        IMAGE_PROVIDER_FILE.parent.mkdir(parents=True, exist_ok=True)
        IMAGE_PROVIDER_FILE.write_text(json.dumps(state))
    except Exception:  # noqa: BLE001 — 기록 실패가 생성을 막으면 안 된다
        pass


def _try_provider(prompt: str, job_id: str = "?", shape: str | None = None) -> bytes | None:
    """상위 모델로 1장. 스위치가 꺼졌거나, 대상 포맷이 아니거나, 오늘 상한·차단에 걸렸거나, 실패하면 None(→무료 경로).

    키 없음·인증·결제(401·402·403) 실패는 다시 불러도 같으므로 그날은 접는다 — 장면마다 헛호출을 되풀이하지 않는다.
    그 밖의 실패(일시 오류·거절)는 그 장만 무료 경로로 보내고 다음 장에서 다시 시도한다."""
    if not IMAGE_PROVIDER or shape not in IMAGE_PROVIDER_SHAPES:
        return None
    state = _provider_state()
    if state.get("down") or int(state.get("count") or 0) >= IMAGE_PROVIDER_DAILY_MAX:
        return None
    try:
        img = image_providers.generate(IMAGE_PROVIDER, prompt, shape)
        _verify_image(img)
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        status = _PROVIDER_STATUS.search(msg)
        fatal = "미설정" in msg or "모르는 종류" in msg or "후보 표기" in msg or (
            status is not None and status.group(1) in ("401", "402", "403"))
        if fatal:
            state["down"] = True
            _save_provider_state(state)
        append_log(LOGS_DIR, {"worker": "content", "status": "image_provider_failed", "job": job_id,
                              "provider": IMAGE_PROVIDER, "down_today": fatal, "error": msg[:200]})
        return None
    state["count"] = int(state.get("count") or 0) + 1
    _save_provider_state(state)
    if state["count"] == IMAGE_PROVIDER_DAILY_MAX:
        append_log(LOGS_DIR, {"worker": "content", "status": "image_provider_cap", "job": job_id,
                              "provider": IMAGE_PROVIDER, "count": state["count"]})
    return img


def _anchor_b64(img: bytes) -> str | None:
    """참조 이미지로 쓸 수 있게 줄여 base64 로 만든다. 실패하면 None — 앵커는 있으면 좋은
    것이지 생성을 막을 이유가 아니다."""
    try:
        im = Image.open(BytesIO(img)).convert("RGB")
        im.thumbnail((ANCHOR_MAX_PX, ANCHOR_MAX_PX))
        buf = BytesIO()
        im.save(buf, format="JPEG", quality=85)
        raw = buf.getvalue()
        if not raw or len(raw) > ANCHOR_MAX_BYTES:
            return None
        return base64.b64encode(raw).decode()
    except Exception:  # noqa: BLE001
        return None


class StyleAnchor:
    """한 작업 안에서만 사는 스타일 앵커. 첫 이미지를 잡아 두고 이후 장면에 물린다.

    작업마다 새로 만든다 — 어제 영상의 톤이 오늘 영상에 새면 안 된다."""

    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self.b64: str | None = None

    def reference_images(self) -> list[str] | None:
        return [self.b64] if (self.enabled and self.b64) else None

    def adopt(self, img: bytes) -> None:
        """첫 이미지만 앵커로 잡는다. 이후 장면이 앵커를 덮어쓰면 톤이 서서히 흘러간다."""
        if self.enabled and self.b64 is None:
            self.b64 = _anchor_b64(img)


def _cf_payload(prompt: str, model: str, anchor: "StyleAnchor | None" = None,
                shape: str | None = None) -> dict:
    """모델별 요청 본문. 라우트는 지원하지 않는 인자를 400 으로 돌려주므로 섞어 보내지 않는다."""
    body: dict = {"prompt": prompt, "model": model}
    if model != "schnell":
        width, height = CF_IMAGE_SIZES.get(shape or "", (None, None))
        if width and height:
            body["width"] = width
            body["height"] = height
        refs = anchor.reference_images() if anchor else None
        if refs and len(prompt) + len(ANCHOR_PROMPT_PREFIX) <= CF_PROMPT_MAX:
            body["reference_images"] = refs
            body["prompt"] = ANCHOR_PROMPT_PREFIX + prompt
    return body


def _cf_models() -> list[str]:
    """시도할 CF 모델 순서. 폴백이 없거나 1순위와 같으면 한 번만 시도한다."""
    models = [CF_IMAGE_MODEL]
    if CF_IMAGE_FALLBACK_MODEL and CF_IMAGE_FALLBACK_MODEL != CF_IMAGE_MODEL:
        models.append(CF_IMAGE_FALLBACK_MODEL)
    return models


def _try_cloudflare(client, prompt: str, job_id: str = "?", anchor: "StyleAnchor | None" = None,
                    shape: str | None = None) -> bytes | None:
    """CF로 1장. 1순위 모델이 실패하면 폴백 모델까지 시도하고, 그래도 안 되면 None(→로컬 폴백).
    한도(4006/neurons)면 모델을 바꿔도 안 풀리므로 그날 소진 표시 후 즉시 물러난다."""
    for model in _cf_models():
        try:
            content = client.post_for_bytes(CF_AI_IMAGE_PATH, json=_cf_payload(prompt, model, anchor, shape))
            _verify_image(content)
            return content
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if "4006" in msg or "neuron" in msg.lower():
                _mark_cf_exhausted()
                return None
            # 모델별로 남긴다 — klein 만 계속 실패하면 전환을 되돌릴 근거가 여기 쌓인다.
            append_log(LOGS_DIR, {"worker": "content", "status": "cf_image_failed",
                                  "job": job_id, "model": model, "error": msg[:200]})
    return None


def _generate_image(client, prompt: str, job_id: str = "?", anchor: "StyleAnchor | None" = None,
                    shape: str | None = None):
    """배경 1장 생성(검수 없음). 상위 모델 스위치(POPORY_IMAGE_PROVIDER)가 켜져 있으면 그 모델을 먼저 쓰고,
    아니면(또는 실패하면) 1순위 CF(무료), 한도 소진·실패 시 로컬 폴백.
    깨진 응답은 검증으로 걸러 재시도, 최종 실패만 image_failed 로그+None."""
    img = _try_provider(prompt, job_id, shape)
    if img is not None:
        return img
    if USE_CF_IMAGE and client is not None and not _cf_exhausted_today():
        img = _try_cloudflare(client, prompt, job_id, anchor, shape)
        if img is not None:
            return img
    last = ""
    for attempt in range(1, IMAGE_MAX_ATTEMPTS + 1):
        try:
            resp = requests.post(IMAGEGEN_URL, json={"prompt": prompt}, timeout=IMAGE_TIMEOUT_SECONDS)
            if resp.status_code >= 400:
                raise RuntimeError(f"imagegen {resp.status_code}: {resp.text[:200]}")
            content = resp.content
            _verify_image(content)  # 잘린/깨진 바이트면 raise → 재시도
            return content
        except Exception as e:  # noqa: BLE001
            last = str(e)[:200]
            if attempt < IMAGE_MAX_ATTEMPTS:
                time.sleep(IMAGE_BACKOFF[attempt - 1])
    append_log(LOGS_DIR, {"worker": "content", "status": "image_failed", "job": job_id, "error": last})
    return None


def _safe_image(client, prompt: str, job_id: str = "?", anchor: "StyleAnchor | None" = None,
                shape: str | None = None, light: bool = False, look: str | None = None):
    """배경 1장 생성 + 이상 검수. 얼굴·인체 기형이나 눈 이상이 보이면 프롬프트에서 인물
    위험을 단계적으로 낮춰(뒷모습·실루엣 → 인물 제거) 재생성한다.

    끝까지 통과하지 못하면 **마지막 이미지를 그대로 쓴다** — 배경이 단색으로 비면
    _finalize_video 가 failed/review 로 떨어뜨려 영상 전체를 버리게 되는데, 기형이
    의심되는 한 장이 그보다 낫다. 재생성 라운드는 IMAGE_REVIEW_ROUNDS 로 제한해
    24장을 도는 배치가 늘어지지 않게 한다.

    light=True(장면 안 추가 컷 그림)면 사람이 없는 프롬프트는 검수를 건너뛴다 — 검수는 장당 claude 호출 1회라
    추가 컷 전량에 걸면 영상 하나에 수십 분과 사용량이 더 든다. 인물 정책 접미사(NO_PEOPLE_SUFFIX)가 붙어 기형이
    나올 인물 자체가 거의 없다. 사람이 나오는 프롬프트는 아래 검수 경로를 그대로 탄다. 앵커도 바꾸지 않는다.

    look(이미지 스타일 키, 예: "photo")을 주면 썸네일과 같은 화풍 지시를 붙인다(image_look.apply_look) — 영상·쇼츠의
    장면 배경과 썸네일이 같은 값을 넘겨 같은 룩으로 나온다. 캐러셀처럼 넘기지 않는 호출은 예전 그대로다."""
    prompt = apply_look(prompt, look, max_len=CF_PROMPT_MAX - LOOK_HEADROOM)
    if light and not has_person(prompt):
        return _generate_image(client, apply_people_policy(prompt), job_id, anchor, shape)
    last_img = None
    for round_index in range(IMAGE_REVIEW_ROUNDS + 1):
        # 0라운드엔 인물 정책, 이후엔 harden_prompt 가 인물 위험을 더 낮춘다. 둘을 겹쳐 붙이면
        # "사람을 이렇게 그려라"와 "사람을 빼라"가 한 프롬프트에서 충돌하므로 배타로 둔다.
        p = apply_people_policy(prompt) if round_index == 0 else harden_prompt(prompt, round_index - 1)
        img = _generate_image(client, p, job_id, anchor, shape)
        if img is None:
            break  # 생성 자체가 실패 — 프롬프트를 바꿔도 같으므로 중단(이미 로그됨)
        ok, reason = review_image(img, job_id)
        if ok:
            # 검수를 "못 한" 통과는 드러낸다 — 조용히 넘어가면 claude 인증 만료 같은
            # 사고에서 전량이 무검수로 통과하는데 아무도 모른다.
            if is_unavailable(reason):
                append_log(LOGS_DIR, {"worker": "content", "status": "image_review_error",
                                      "job": job_id, "reason": reason})
            # 검수를 통과한 장면만 앵커가 된다. 기형 의심 이미지를 톤 기준으로 삼지 않는다.
            if anchor is not None:
                anchor.adopt(img)
            return img
        last_img = img
        append_log(LOGS_DIR, {"worker": "content", "status": "image_rejected", "job": job_id,
                              "round": round_index, "reason": reason, "prompt": p[:200]})
    if last_img is not None:
        append_log(LOGS_DIR, {"worker": "content", "status": "image_review_exhausted",
                              "job": job_id, "rounds": IMAGE_REVIEW_ROUNDS})
    return last_img


def _maybe_put_thumbnail(client, job_id: str, meta: dict, portrait: bool,
                         anchor: "StyleAnchor | None" = None, look: str | None = None) -> None:
    """메타에 썸네일 키가 있으면 렌더 후 PUT. 실패는 로그만(영상 흐름 유지).

    영상과 같은 앵커를 물린다 — 썸네일만 톤이 다르면 클릭해서 들어온 화면이 딴 영상 같다."""
    try:
        out = TMP / f"thumb_{job_id}.jpg"
        res = render_thumbnail(meta.get("thumbnail_copy"), meta.get("thumbnail_image_prompt"), out,
                               portrait=portrait,
                               image_fetcher=lambda p: _safe_image(
                                   client, p, job_id, anchor, "portrait" if portrait else "landscape", look=look))
        if res:
            client.put_binary(f"/api/content/jobs/{job_id}/thumbnail", data=res.read_bytes(), content_type="image/jpeg")
            res.unlink(missing_ok=True)
    except Exception as e:  # noqa: BLE001
        append_log(LOGS_DIR, {"worker": "content", "status": "thumbnail_failed", "job": job_id, "error": str(e)[:200]})


def _finalize_video(client, job_id, script, meta, img_missing, img_total):
    """누락 이미지 비율로 status 결정. 대부분 실패면 failed, 일부면 review+경고."""
    if img_total > 0 and img_missing / img_total >= IMAGE_FAIL_RATIO:
        _report(client, job_id, {
            "status": "failed", "draft": script, "meta": meta,
            "error": f"배경 이미지 생성 실패 ({img_missing}/{img_total} 장면) — 재생성 필요",
        }, "failed")
    else:
        if img_missing:
            meta = {**meta, "images_missing": img_missing, "images_total": img_total}
        _report(client, job_id, {"status": "review", "draft": script, "meta": meta}, "review")


def _store_subtitles(client, job_id: str, cues: list) -> None:
    """KO cue를 EN/ZH/JA로 번역해 4개 .srt를 R2에 저장. 실패는 경고만(영상 정상)."""
    if not cues:
        return
    ko_lines = [text for _, _, text in cues]
    by_lang: dict[str, list[str]] = {"ko": ko_lines}
    try:
        tr = translate_lines(ko_lines, job_id=job_id)
    except Exception as e:  # noqa: BLE001
        tr = None
        append_log(LOGS_DIR, {"worker": "content", "status": "subs_translate_failed", "job": job_id, "error": str(e)[:200]})
    if tr:
        by_lang.update(tr)
    for lang, lines in by_lang.items():
        srt = to_srt([(st, en, lines[i]) for i, (st, en, _) in enumerate(cues)])
        try:
            client.put_binary(f"/api/content/jobs/{job_id}/subtitle/{lang}",
                              data=srt.encode("utf-8"), content_type="text/plain; charset=utf-8")
        except Exception as e:  # noqa: BLE001
            append_log(LOGS_DIR, {"worker": "content", "status": "subs_store_failed", "job": job_id, "lang": lang, "error": str(e)[:200]})


def _upload_captions(client, access_token: str, job_id: str, video_id: str) -> None:
    """저장된 .srt를 유튜브 caption 트랙으로 업로드. lang별 실패는 경고만(영상 정상)."""
    for lang in SUB_LANGS:
        try:
            srt = client.get_bytes(f"/api/content/jobs/{job_id}/subtitle/{lang}")
        except Exception:  # noqa: BLE001 — 없으면 건너뜀
            continue
        if not srt:
            continue
        try:
            upload_caption(access_token, video_id, lang, f"popory {lang}", srt)
        except Exception as e:  # noqa: BLE001
            append_log(LOGS_DIR, {"worker": "content", "status": "caption_failed", "job": job_id, "lang": lang, "error": str(e)[:200]})


def _issue_media_token(client, r2_key: str) -> str:
    """R2 키에 대한 임시 공개 URL 발급."""
    data = client.post("/api/content/media-token", json={"r2_key": r2_key})
    return data["url"]


def _build_client() -> PortalClient:
    key_file = os.environ.get("POPORY_CONTENT_KEY_FILE")
    base = os.environ.get("POPORY_PORTAL_API_BASE")
    if not key_file or not Path(key_file).exists():
        print(f"error: POPORY_CONTENT_KEY_FILE 미설정/없음: {key_file}", file=sys.stderr)
        sys.exit(2)
    if not base:
        print("error: POPORY_PORTAL_API_BASE 미설정", file=sys.stderr)
        sys.exit(2)
    material = KeyMaterial.load(Path(key_file))
    return PortalClient(
        base_url=base,
        token_provider=lambda: sign_for_portal(material, area=WORKER_AREA, ttl_seconds=TOKEN_TTL_SECONDS),
    )


def run_upload_once(client) -> bool:
    """업로드 요청 1건 처리. 처리했으면 True."""
    data = client.post("/api/content/youtube/claim-upload", json=None)
    if not data:
        return False
    job_id = data["job_id"]
    try:
        mp4 = client.get_bytes(f"/api/content/jobs/{job_id}/video")
        video_id = upload(data["access_token"], mp4, data.get("title", "popory 영상"), data.get("description", ""), data.get("tags", []), privacy=data.get("privacy", "public"))
        _upload_captions(client, data["access_token"], job_id, video_id)
        try:
            thumb = client.get_bytes(f"/api/content/jobs/{job_id}/thumbnail")
        except PortalError:
            thumb = None  # 썸네일 없음(구 콘텐츠) — 정상 건너뜀.
        if thumb:
            try:
                set_thumbnail(data["access_token"], video_id, thumb)
            except Exception as e:  # noqa: BLE001 — 썸네일 실패는 업로드 done 유지.
                append_log(LOGS_DIR, {"worker": "content", "status": "thumbnail_set_failed", "job": job_id, "error": str(e)[:200]})
        # 구매 링크 고정 댓글은 여기서 달지 않는다 — 갓 업로드된 영상은 유튜브가 아직
        # 댓글을 받지 않아 403(insufficient permissions)이 100% 뜬다. 21시 backfill_comments
        # 가 준비된 뒤 같은 댓글을 단다(중복은 comment_exists 로 방지).
        if PLAYLIST_ENABLED:
            try:
                name = assign_to_playlist(data["access_token"], video_id,
                                          data.get("title", ""), data.get("tags", []))
                append_log(LOGS_DIR, {"worker": "content", "status": "playlist_added", "job": job_id, "playlist": name})
            except Exception as e:  # noqa: BLE001 — 재생목록 실패는 업로드 done 유지.
                append_log(LOGS_DIR, {"worker": "content", "status": "playlist_failed", "job": job_id, "error": str(e)[:200]})
        client.patch(f"/api/content/jobs/{job_id}/youtube-result", json={"status": "done", "video_id": video_id})
        append_log(LOGS_DIR, {"worker": "content", "status": "uploaded", "job": job_id, "video": video_id})
        evolve.publish(data["access_token"], job_id, video_id)   # 검사를 통과한 자가발전 영상만 공개(스위치 꺼짐이면 아무 일도 안 함)
    except Exception as e:  # noqa: BLE001 — 업로드 실패는 result 에 기록하고 계속
        try:
            client.patch(f"/api/content/jobs/{job_id}/youtube-result", json={"status": "failed", "error": str(e)[:500]})
        except Exception:  # noqa: BLE001
            pass
        append_log(LOGS_DIR, {"worker": "content", "status": "upload_failed", "job": job_id, "error": str(e)[:300]})
    return True


def run_instagram_upload_once(client) -> bool:
    """Instagram 업로드 요청 1건 처리. 처리했으면 True."""
    data = client.post("/api/content/instagram/claim-upload", json=None)
    if not data:
        return False
    job_id = data["job_id"]
    platform = data["platform"]
    ig_user_id = data["ig_user_id"]
    access_token = data["access_token"]
    caption = data.get("caption", "")
    try:
        if platform == "shorts":
            video_url = _issue_media_token(client, f"content/video/{job_id}.mp4")
            media_id = upload_reels(ig_user_id, access_token, video_url, caption)
        elif platform == "instagram-image":
            slide_count = int(data.get("slide_count", 7))
            image_urls = [
                _issue_media_token(client, f"content/carousel/{job_id}/{n}.jpg")
                for n in range(slide_count)
            ]
            media_id = upload_carousel(ig_user_id, access_token, image_urls, caption)
        else:
            raise InstagramUploadError(f"지원하지 않는 플랫폼: {platform}")
        client.patch(f"/api/content/jobs/{job_id}/instagram-result", json={"status": "done", "media_id": media_id})
        append_log(LOGS_DIR, {"worker": "content", "status": "ig_uploaded", "job": job_id, "media": media_id})
    except Exception as e:  # noqa: BLE001
        try:
            client.patch(f"/api/content/jobs/{job_id}/instagram-result", json={"status": "failed", "error": str(e)[:500]})
        except Exception:  # noqa: BLE001
            pass
        append_log(LOGS_DIR, {"worker": "content", "status": "ig_upload_failed", "job": job_id, "error": str(e)[:300]})
    return True


def run_facebook_upload_once(client) -> bool:
    """Facebook 릴스 업로드 요청 1건 처리. 처리했으면 True."""
    data = client.post("/api/content/facebook/claim-upload", json=None)
    if not data:
        return False
    job_id = data["job_id"]
    page_id = data["page_id"]
    access_token = data["access_token"]
    caption = data.get("caption", "")
    try:
        video_url = _issue_media_token(client, f"content/video/{job_id}.mp4")
        video_id = fb_upload_reels(page_id, access_token, video_url, caption)
        client.patch(f"/api/content/jobs/{job_id}/facebook-result", json={"status": "done", "video_id": video_id})
        append_log(LOGS_DIR, {"worker": "content", "status": "fb_uploaded", "job": job_id, "video": video_id})
    except Exception as e:  # noqa: BLE001
        try:
            client.patch(f"/api/content/jobs/{job_id}/facebook-result", json={"status": "failed", "error": str(e)[:500]})
        except Exception:  # noqa: BLE001
            pass
        append_log(LOGS_DIR, {"worker": "content", "status": "fb_upload_failed", "job": job_id, "error": str(e)[:300]})
    return True


# generic_brief.py 안에 claude 제한(1800초 × 최대 3회 + 대기 240초 = 94분)이 있다. 그 재시도를 끊지 않도록 더 길게 두고,
# 스크립트 자체가 멈춘 경우만 끊는다(정상 소요는 최대 약 8분).
CUSTOM_BRIEF_TIMEOUT_SECONDS = 2 * 60 * 60


def run_custom_brief_once(client) -> bool:
    """온디맨드 커스텀 주제 브리핑 생성. 대기 항목 없으면 False 반환."""
    import subprocess

    data = client.get("/api/brief/custom-topics/pending")
    topics = data.get("topics", []) if data else []
    if not topics:
        return False

    topic = topics[0]
    topic_id = topic["id"]
    name = topic["name"]

    # 온디맨드("지금 생성")는 항상 강제 재생성한다. --force가 멱등성 가드를 건너뛰고
    # 오늘치 기존 발행물을 교체한다(중복은 막되 의도적 재생성은 허용).
    append_log(LOGS_DIR, {"worker": "brief", "status": "start", "topic_id": topic_id, "name": name})

    brief_dir = Path(__file__).resolve().parent.parent.parent / "brief"
    generic_script = brief_dir / "generic_brief.py"
    venv_py = brief_dir / ".venv" / "bin" / "python"

    # 별도 프로세스 그룹으로 띄운다 — 시간 초과나 종료 신호 때 스크립트가 부른 claude·발행 프로세스까지 함께 끝낸다.
    proc = subprocess.Popen(
        [str(venv_py), str(generic_script), "--topic-id", topic_id, "--name", name, "--force"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    try:
        _, stderr = proc.communicate(timeout=CUSTOM_BRIEF_TIMEOUT_SECONDS)
    except BaseException as e:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        if not isinstance(e, subprocess.TimeoutExpired):
            raise
        append_log(LOGS_DIR, {"worker": "brief", "status": "error", "topic_id": topic_id,
                              "stderr": f"시간 초과 — {CUSTOM_BRIEF_TIMEOUT_SECONDS}초 안에 끝나지 않아 중단"})
        return True

    if proc.returncode == 0:
        append_log(LOGS_DIR, {"worker": "brief", "status": "done", "topic_id": topic_id})
        client.post(f"/api/brief/custom-topics/{topic_id}/result", json={})
    else:
        append_log(LOGS_DIR, {"worker": "brief", "status": "error", "topic_id": topic_id,
                               "stderr": stderr[-500:]})

    return True


LLM_MODELS_PATH = "/api/content/llm-models"
# 어드민에서 모델을 바꾸면 다음 사이클부터 먹는다. 매 사이클 1회 GET 이라 부담이 없고,
# 워커를 재시작하지 않아도 반영된다는 게 이 방식의 이유다.
LLM_MODELS_TTL_SECONDS = int(os.environ.get("POPORY_LLM_MODELS_TTL", "60"))
_llm_models_fetched_at = 0.0


def refresh_model_overrides(client, *, force: bool = False) -> None:
    """포털에서 기능별 모델을 받아 프로세스 전역에 적용한다.

    실패는 삼킨다 — 모델 설정을 못 읽었다고 배치를 멈추면 안 된다. 그 경우 직전 값이
    그대로 남고, 한 번도 못 받았으면 DEFAULT_MODEL 로 돈다."""
    global _llm_models_fetched_at
    now = time.monotonic()
    if not force and now - _llm_models_fetched_at < LLM_MODELS_TTL_SECONDS:
        return
    try:
        data = client.get(LLM_MODELS_PATH) or {}
        models = data.get("models")
        if isinstance(models, dict):
            set_model_overrides(models)
            # 노력은 API 가 먼저 배포돼야 실린다. 키가 없으면(구 API) 전부 비워 CLI 기본값으로 돈다.
            efforts = data.get("efforts")
            set_effort_overrides(efforts if isinstance(efforts, dict) else None)
            _llm_models_fetched_at = now
    except Exception as e:  # noqa: BLE001 — 설정 조회 실패가 생성을 막으면 안 된다
        append_log(LOGS_DIR, {"worker": "content", "status": "llm_models_fetch_failed", "error": str(e)[:200]})


def _sweep_stalled(client) -> int:
    """리스 초과 running/publishing 잡을 큐로 회수한다. 회수 건수를 돌려주고, 실패는 삼킨다.

    API 가 이 경로를 모르면(워커가 먼저 배포된 경우) PortalError 가 나는데, 그때도 삼킨다 —
    예전처럼 claim 안의 회수가 계속 돌기 때문에 기능이 퇴화할 뿐 깨지지는 않는다."""
    try:
        out = client.post("/api/content/jobs/sweep", json=None) or {}
    except Exception as e:  # noqa: BLE001 — 회수 실패로 사이클을 죽이지 않는다
        append_log(LOGS_DIR, {"worker": "content", "status": "sweep_failed", "error": str(e)[:200]})
        return 0
    n = int(out.get("requeued") or 0)
    pub = int(out.get("publish_requeued") or 0)
    if n or pub:
        append_log(LOGS_DIR, {"worker": "content", "status": "stalled_requeued",
                              "count": n, "publish_count": pub})
    return n + pub


def run_cycle(client) -> bool:
    """한 폴 사이클. 생성·유튜브·IG·페이스북 업로드를 매번 각각 1회 시도한다.
    예전엔 생성 큐가 빌 때만 업로드를 claim 해서, 생성 백로그가 있으면 업로드가
    영구히 굶주렸다(준비중 정체). 이제 사이클마다 업로드 claim 을 시도하므로
    생성 1건이 도는 동안만 대기하고 그 직후 업로드가 처리된다(무한 starvation 제거).
    저순위 커스텀 브리핑은 다른 큐가 모두 비었을 때만 시도한다. 하나라도 처리하면 True.
    사용량 한도 쿨다운 중에는 claude 를 쓰는 생성·발행을 건너뛰고 업로드만 돈다.
    """
    refresh_model_overrides(client)
    # 고아 잡 회수는 **한도와 무관하게** 매 사이클 돌린다. 예전엔 회수가 생성 claim 안에만 있어서,
    # 한도 쿨다운으로 claim 을 건너뛰는 동안 회수도 함께 멈췄다 — 한도에 걸려 running 으로 남긴 잡이
    # 바로 그 회수를 기다리고 있었으므로 서로를 막았다(2026-09-14, 4시간 정체).
    _sweep_stalled(client)
    # 사용량 한도 쿨다운 중이면 claude 를 쓰는 작업(생성·발행)은 아예 집지 않는다 — 집어봐야 같은
    # 한도에 걸려 잡만 running/publishing 으로 밀린다. 업로드는 claude 를 쓰지 않으므로 계속 돈다.
    limited = usage_limited()
    did_gen = False if limited else run_once(client)
    did_upload = run_upload_once(client)
    did_ig = run_instagram_upload_once(client)
    did_fb = run_facebook_upload_once(client)
    # 블로그·커뮤니티 글 비공개 등록(브라우저). 업로드와 같은 이유로 매 사이클 1회.
    did_pub = False if limited else run_publish_once(client)
    did_brief = False
    if not (did_gen or did_upload or did_ig or did_fb or did_pub):
        did_brief = run_custom_brief_once(client)
    return did_gen or did_upload or did_ig or did_fb or did_pub or did_brief


def main() -> None:
    install_signal_handlers()
    client = _build_client()
    append_log(LOGS_DIR, {"worker": "content", "status": "start"})
    try:
        _serve(client)
    except WorkerShutdown as e:
        # 처리 중이던 잡은 run_once 가 이미 큐로 돌려줬다. 정상 종료(0)로 끝내 launchd 가 실패로 세지 않게 한다.
        append_log(LOGS_DIR, {"worker": "content", "status": "shutdown", "signal": str(e)})
        sys.exit(0)


def _serve(client) -> None:
    # 이전 워커가 잡을 쥔 채 죽었으면(SIGKILL·정전) 먼저 돌려준다 — 리스 90분을 기다리지 않는다.
    recover_orphaned_job(client)
    # 하트비트는 별도 데몬 스레드가 보낸다 — 생성 잡이 메인 루프를 오래 잡고 있어도 online 유지.
    threading.Thread(target=heartbeat_loop, args=(client, threading.Event()), daemon=True).start()
    idle_sleep = POLL_INTERVAL_SECONDS
    while True:
        try:
            processed = run_cycle(client)
        except PortalError as e:
            append_log(LOGS_DIR, {"worker": "content", "status": "portal_error", "error": str(e)[:300]})
            processed = False
        if processed:
            idle_sleep = POLL_INTERVAL_SECONDS
        else:
            time.sleep(idle_sleep)
            idle_sleep = next_idle_sleep(idle_sleep)


if __name__ == "__main__":
    main()
