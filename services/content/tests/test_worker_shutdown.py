# 워커 종료 신호(SIGTERM)·고아 잡 회수 테스트.
# launchctl kickstart -k 가 렌더 도중 워커를 죽이면 잡이 running('생성 중')으로 남던 문제의 회귀 방지.
import json
import os
import signal

import pytest

from popory_content import worker
from popory_content.portal_client import PortalError

JOB = {"job": {"id": "j1", "topic": "t", "platform": "naver-blog"}, "sources": [], "style_samples": []}


@pytest.fixture(autouse=True)
def _reset(monkeypatch, tmp_path):
    monkeypatch.setattr(worker, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr("popory_content.generate._usage_limit_until", 0.0)
    monkeypatch.setattr(worker, "_shutting_down", False)
    monkeypatch.setattr(worker, "review_blog", lambda d, m, **kw: (d, m))
    old_term = signal.getsignal(signal.SIGTERM)
    old_int = signal.getsignal(signal.SIGINT)
    yield
    signal.signal(signal.SIGTERM, old_term)
    signal.signal(signal.SIGINT, old_int)


class FakeClient:
    def __init__(self, claim=None, release_error=None):
        self._claim = claim
        self.release_error = release_error
        self.released = []
        self.patched = []

    def post(self, path, *, json=None):
        if path.endswith("/release"):
            self.released.append(path)
            if self.release_error:
                raise self.release_error
            return {"ok": True}
        assert path == "/api/content/jobs/claim"
        return self._claim

    def patch(self, path, *, json):
        self.patched.append((path, json))
        return {"ok": True}


def _current_job():
    f = worker._current_job_file()
    return json.loads(f.read_text()) if f.exists() else None


def test_claimed_job_is_recorded_while_running_and_cleared_after(monkeypatch):
    seen = {}

    def gen(**kw):
        seen["during"] = _current_job()
        return "# 글", {}

    monkeypatch.setattr(worker, "generate", gen)
    client = FakeClient(JOB)
    assert worker.run_once(client) is True
    assert seen["during"]["job"] == "j1"
    assert _current_job() is None
    assert client.patched[0][1]["status"] == "review"


def test_failed_job_clears_record(monkeypatch):
    def boom(**kw):
        raise RuntimeError("x")

    monkeypatch.setattr(worker, "generate", boom)
    client = FakeClient(JOB)
    worker.run_once(client)
    assert client.patched[0][1]["status"] == "failed"
    assert _current_job() is None


def test_shutdown_mid_job_releases_instead_of_failing(monkeypatch):
    def interrupted(**kw):
        raise worker.WorkerShutdown("SIGTERM")

    monkeypatch.setattr(worker, "generate", interrupted)
    client = FakeClient(JOB)
    with pytest.raises(worker.WorkerShutdown):
        worker.run_once(client)
    assert client.released == ["/api/content/jobs/j1/release"]
    assert client.patched == []  # failed 로 굳히지 않는다
    assert _current_job() is None


def test_shutdown_release_failure_keeps_record_for_next_start(monkeypatch):
    def interrupted(**kw):
        raise worker.WorkerShutdown("SIGTERM")

    monkeypatch.setattr(worker, "generate", interrupted)
    client = FakeClient(JOB, release_error=PortalError("network: down", exit_code=5))
    with pytest.raises(worker.WorkerShutdown):
        worker.run_once(client)
    assert _current_job()["job"] == "j1"


def test_real_sigterm_during_render_releases_job(monkeypatch):
    """실제 신호로 확인한다 — 처리기가 메인 스레드에서 WorkerShutdown 을 던지고 run_once 가 잡을 돌려준다."""
    worker.install_signal_handlers()

    def render(**kw):
        os.kill(os.getpid(), signal.SIGTERM)
        raise AssertionError("신호 뒤 렌더가 계속되면 안 된다")

    monkeypatch.setattr(worker, "generate", render)
    client = FakeClient(JOB)
    with pytest.raises(worker.WorkerShutdown):
        worker.run_once(client)
    assert client.released == ["/api/content/jobs/j1/release"]
    assert client.patched == []


def test_second_signal_does_not_interrupt_cleanup():
    worker.install_signal_handlers()
    with pytest.raises(worker.WorkerShutdown):
        os.kill(os.getpid(), signal.SIGTERM)
    os.kill(os.getpid(), signal.SIGTERM)  # 정리 중 두 번째 신호는 무시된다(예외 없음)


def test_recover_orphaned_job_releases_previous_workers_job():
    worker._remember_job("old")
    client = FakeClient()
    assert worker.recover_orphaned_job(client) == "old"
    assert client.released == ["/api/content/jobs/old/release"]
    assert _current_job() is None


def test_recover_treats_conflict_as_already_settled():
    """409 = 잡이 이미 running 이 아니다(리스 회수·완료). 돌려줄 것이 없으니 기록만 지운다."""
    worker._remember_job("old")
    client = FakeClient(release_error=PortalError("client 409: conflict", exit_code=4, status=409))
    assert worker.recover_orphaned_job(client) == "old"
    assert _current_job() is None


def test_recover_keeps_record_when_portal_unreachable():
    worker._remember_job("old")
    client = FakeClient(release_error=PortalError("network: down", exit_code=5))
    assert worker.recover_orphaned_job(client) is None
    assert _current_job()["job"] == "old"


def test_recover_without_record_does_nothing():
    client = FakeClient()
    assert worker.recover_orphaned_job(client) is None
    assert client.released == []


def test_recover_drops_corrupt_record():
    f = worker._current_job_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("{not json")
    client = FakeClient()
    assert worker.recover_orphaned_job(client) is None
    assert client.released == []
    assert not f.exists()


def test_main_recovers_on_start_and_exits_cleanly_on_shutdown(monkeypatch):
    worker._remember_job("old")
    client = FakeClient()
    monkeypatch.setattr(worker, "_build_client", lambda: client)
    monkeypatch.setattr(worker, "heartbeat_loop", lambda c, stop: None)

    def cycle(c):
        raise worker.WorkerShutdown("SIGTERM")

    monkeypatch.setattr(worker, "run_cycle", cycle)
    with pytest.raises(SystemExit) as exc:
        worker.main()
    assert exc.value.code == 0
    assert client.released == ["/api/content/jobs/old/release"]
