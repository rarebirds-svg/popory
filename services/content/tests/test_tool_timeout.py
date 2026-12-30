# 외부 도구(ffmpeg·ffprobe·브리핑 스크립트)가 멈췄을 때 워커가 끊고 다음 작업으로 넘어가는지 검증한다.
import os
import subprocess
import time

import pytest

from popory_content import video, worker


def _script(path, body):
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(0o755)
    return path


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


@pytest.fixture
def hanging(tmp_path):
    """부를 때마다 pid 를 적고 멈추는 가짜 도구. exec 라 그 pid 가 곧 멈춘 프로세스다."""
    pids = tmp_path / "pids"
    tool = _script(tmp_path / "ffmpeg", f'echo $$ >> "{pids}"\nexec sleep 30\n')
    return tool, pids


def test_run_kills_hung_tool_and_gives_up_after_one_retry(hanging, monkeypatch):
    tool, pids = hanging
    monkeypatch.setattr(video, "TOOL_TIMEOUT_SECONDS", 0.5)
    t0 = time.monotonic()
    with pytest.raises(video.VideoError, match="ffmpeg 응답 없음"):
        video._run([str(tool), "-y"])
    assert time.monotonic() - t0 < 10
    called = [int(p) for p in pids.read_text().split()]
    assert len(called) == video.TOOL_ATTEMPTS == 2
    assert not any(_alive(p) for p in called)


def test_run_recovers_when_only_first_attempt_hangs(tmp_path, monkeypatch):
    mark = tmp_path / "mark"
    tool = _script(tmp_path / "ffmpeg", f'[ -e "{mark}" ] && exit 0\ntouch "{mark}"\nexec sleep 30\n')
    monkeypatch.setattr(video, "TOOL_TIMEOUT_SECONDS", 1)
    video._run([str(tool)])


def test_run_does_not_retry_ordinary_failure(tmp_path):
    calls = tmp_path / "calls"
    tool = _script(tmp_path / "ffmpeg", f'echo x >> "{calls}"\necho boom >&2\nexit 1\n')
    with pytest.raises(video.VideoError, match="exit 1: boom"):
        video._run([str(tool)])
    assert calls.read_text().split() == ["x"]


def test_duration_times_out_on_hung_ffprobe(hanging, tmp_path, monkeypatch):
    tool, pids = hanging
    monkeypatch.setattr(video, "FFPROBE_BIN", str(tool))
    monkeypatch.setattr(video, "PROBE_TIMEOUT_SECONDS", 0.5)
    with pytest.raises(video.VideoError, match="응답 없음"):
        video._duration(tmp_path / "a.wav")
    assert not any(_alive(int(p)) for p in pids.read_text().split())


class _Portal:
    """포털 대역. 유튜브 작업 하나와 유튜브 글 작업 하나를 차례로 내준다."""

    def __init__(self):
        self.queue = [{"job": {"id": "hung", "topic": "책", "platform": "youtube"}},
                      {"job": {"id": "next", "topic": "책", "platform": "youtube-post"}}]
        self.patches = []

    def post(self, path, json=None):
        assert path == "/api/content/jobs/claim", f"예상 밖 호출 {path}"
        return self.queue.pop(0) if self.queue else None

    def patch(self, path, json=None):
        self.patches.append((path, json))


def test_hung_render_fails_only_that_job_and_next_job_runs(hanging, monkeypatch):
    tool, _ = hanging
    monkeypatch.setattr(video, "TOOL_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(worker.evolve, "plan_for", lambda topic: None)
    monkeypatch.setattr(worker, "make_video", lambda **kw: video._run([str(tool)]))
    monkeypatch.setattr(worker, "generate_youtube_post", lambda **kw: ("글", {}))
    monkeypatch.setattr(worker, "review_youtube_post", lambda d, m, **kw: (d, m))
    portal = _Portal()
    assert worker.run_once(portal) is True
    assert worker.run_once(portal) is True
    (p1, r1), (p2, r2) = portal.patches
    assert "hung" in p1 and r1["status"] == "failed" and "응답 없음" in r1["error"]
    assert "next" in p2 and r2["status"] == "review"
    assert not worker._current_job_file().exists()


def test_hung_custom_brief_is_logged_and_does_not_stop_worker(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(kw)
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    class Client:
        def get(self, path):
            return {"topics": [{"id": "t1", "name": "주제"}]}

        def post(self, path, json=None):
            raise AssertionError("시간 초과를 완료로 회신하면 안 된다")

    logs = []
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(worker, "append_log", lambda d, rec: logs.append(rec))
    assert worker.run_custom_brief_once(Client()) is True
    # 스크립트 안의 claude 제한(1800초 × 3회 + 대기 240초)보다 길어야 정상 재시도를 끊지 않는다.
    assert seen["timeout"] > 1800 * 3 + 240
    assert logs[-1]["status"] == "error" and "시간 초과" in logs[-1]["stderr"]
