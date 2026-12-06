# PortalClient.put_video_multipart · worker._upload_video — 큰 영상을 조각으로 나눠 올리는 경로.
import pytest

from popory_content import portal_client as pc
from popory_content import worker


class _R:
    def __init__(self, status=200, data=None, text=""):
        self.status_code, self._data, self.text = status, data, text
        self.content = b"x" if data is not None else b""

    def json(self):
        return self._data


def _client():
    return pc.PortalClient(base_url="https://api.example", token_provider=lambda: "T", retry_backoff_seconds=0)


def test_multipart_splits_into_equal_parts_and_completes(monkeypatch, tmp_path):
    mp4 = tmp_path / "out.mp4"
    mp4.write_bytes(b"a" * 10 + b"b" * 10 + b"c" * 3)          # 10바이트 조각 2개 + 꼬리 3바이트
    calls = []

    def request(method, url, headers=None, json=None, timeout=None):
        calls.append((method, url, json))
        return _R(data={"upload_id": "up/1+="})

    def put(url, headers=None, data=None, timeout=None):
        calls.append(("PUT", url, len(data)))
        assert headers["Authorization"] == "Bearer T" and headers["Content-Type"] == "application/octet-stream"
        n = int(url.rsplit("/", 1)[1])
        return _R(data={"part_number": n, "etag": f"e{n}"})

    def post(url, headers=None, json=None, timeout=None):
        calls.append(("POST", url, json))
        return _R(data={"ok": True, "size": 23})

    monkeypatch.setattr(pc.requests, "request", request)
    monkeypatch.setattr(pc.requests, "put", put)
    monkeypatch.setattr(pc.requests, "post", post)
    out = _client().put_video_multipart("job1", mp4, part_bytes=10)
    assert out == {"ok": True, "size": 23}
    base = "https://api.example/api/content/jobs/job1/video/multipart"
    up = base + "/up%2F1%2B%3D"                                   # 업로드 ID 는 경로에 넣기 전에 이스케이프한다
    assert calls[0] == ("POST", base, None)
    # 마지막을 뺀 조각은 크기가 같아야 한다(R2 규칙)
    assert calls[1:4] == [("PUT", f"{up}/1", 10), ("PUT", f"{up}/2", 10), ("PUT", f"{up}/3", 3)]
    # 끝내기에는 영상 전체 크기를 같이 보낸다 — 답이 유실돼 다시 보냈을 때 서버가 '이미 끝남' 을 알아본다
    assert calls[4] == ("POST", f"{up}/complete", {"parts": [
        {"part_number": 1, "etag": "e1"}, {"part_number": 2, "etag": "e2"}, {"part_number": 3, "etag": "e3"}], "size": 23})


def test_multipart_retries_a_failed_part_then_aborts_when_it_keeps_failing(monkeypatch, tmp_path):
    mp4 = tmp_path / "out.mp4"
    mp4.write_bytes(b"x" * 25)
    seen = {"puts": 0, "deleted": 0}

    def request(method, url, headers=None, json=None, timeout=None):
        if method == "DELETE":
            seen["deleted"] += 1
            return _R(data={"ok": True})
        return _R(data={"upload_id": "u1"})

    def flaky(url, headers=None, data=None, timeout=None):
        seen["puts"] += 1
        if seen["puts"] == 1:
            return _R(status=503, text="busy")                   # 일시적 실패는 그 조각만 다시 보낸다
        n = int(url.rsplit("/", 1)[1])
        return _R(data={"part_number": n, "etag": f"e{n}"})

    monkeypatch.setattr(pc.requests, "request", request)
    monkeypatch.setattr(pc.requests, "put", flaky)
    monkeypatch.setattr(pc.requests, "post", lambda url, headers=None, json=None, timeout=None: _R(data={"ok": True}))
    _client().put_video_multipart("job1", mp4, part_bytes=10)
    assert seen["puts"] == 4 and seen["deleted"] == 0            # 조각 3개 + 재시도 1번

    seen.update(puts=0)
    monkeypatch.setattr(pc.requests, "put", lambda *a, **k: _R(status=503, text="down"))
    with pytest.raises(pc.PortalError, match="503"):
        _client().put_video_multipart("job1", mp4, part_bytes=10, attempts=2)
    assert seen["deleted"] == 1                                  # 올리던 것을 정리하고 실패를 알린다

    monkeypatch.setattr(pc.requests, "put", lambda *a, **k: _R(status=403, text="forbidden"))
    tries = []
    monkeypatch.setattr(pc.time, "sleep", tries.append)
    with pytest.raises(pc.PortalError, match="403"):
        _client().put_video_multipart("job1", mp4, part_bytes=10)
    assert tries == []                                           # 권한 오류는 다시 보내지 않는다


def test_complete_is_retried_when_the_answer_is_lost_but_not_on_client_errors(monkeypatch, tmp_path):
    mp4 = tmp_path / "out.mp4"
    mp4.write_bytes(b"x" * 15)
    monkeypatch.setattr(pc.requests, "request", lambda method, url, headers=None, json=None, timeout=None:
                        _R(data={"upload_id": "u1"}) if method == "POST" else _R(data={"ok": True}))
    monkeypatch.setattr(pc.requests, "put", lambda url, headers=None, data=None, timeout=None:
                        _R(data={"part_number": int(url.rsplit("/", 1)[1]), "etag": "e"}))
    posts = []

    def lost_then_ok(url, headers=None, json=None, timeout=None):
        posts.append(timeout)
        if len(posts) == 1:
            raise pc.requests.ConnectionError("reset")           # 서버는 합쳤는데 답이 오지 않았다
        return _R(data={"ok": True, "size": 15, "replay": True})

    monkeypatch.setattr(pc.requests, "post", lost_then_ok)
    assert _client().put_video_multipart("job1", mp4, part_bytes=10)["replay"] is True
    assert len(posts) == 2 and posts[0] >= 60                    # 합치는 데 걸리는 시간을 넉넉히 기다린다

    posts.clear()
    monkeypatch.setattr(pc.requests, "post", lambda url, headers=None, json=None, timeout=None:
                        posts.append(1) or _R(status=409, text="complete failed"))
    with pytest.raises(pc.PortalError, match="409") as e:
        _client().put_video_multipart("job1", mp4, part_bytes=10)
    assert len(posts) == 1 and e.value.status == 409             # 없는 업로드는 다시 보내도 같다


def test_unsupported_is_decided_by_status_not_by_text(monkeypatch, tmp_path):
    mp4 = tmp_path / "out.mp4"
    mp4.write_bytes(b"x" * 1024)
    # 작업 ID 나 오류 본문에 "404" 가 들어 있어도, 서버가 404 로 답한 게 아니면 '미지원' 으로 보지 않는다
    monkeypatch.setattr(pc.requests, "request", lambda *a, **k: _R(status=500, text="upstream said 404"))
    with pytest.raises(pc.PortalError) as e:
        _client().put_video_multipart("job404", mp4)
    assert not isinstance(e.value, pc.MultipartUnsupported) and e.value.status == 500

    def down(*a, **k):
        raise pc.requests.ConnectionError("https://api.example/api/content/jobs/job404/video/multipart")

    monkeypatch.setattr(pc.requests, "request", down)
    with pytest.raises(pc.PortalError) as e:
        _client().put_video_multipart("job404", mp4)
    assert not isinstance(e.value, pc.MultipartUnsupported) and e.value.status is None


def test_multipart_explains_when_api_is_not_deployed_yet(monkeypatch, tmp_path):
    mp4 = tmp_path / "out.mp4"
    mp4.write_bytes(b"x" * 1024)
    monkeypatch.setattr(pc.requests, "request", lambda *a, **k: _R(status=404, text="Not Found"))
    with pytest.raises(pc.MultipartUnsupported, match="API 를 먼저 배포"):
        _client().put_video_multipart("job1", mp4)


def test_upload_falls_back_to_single_put_when_api_lacks_multipart(monkeypatch, tmp_path):
    # 워커만 먼저 갱신되고 포털 API 는 아직 옛 버전일 때 — 전에 되던 영상(90~100MB)이 안 되면 안 된다.
    mp4 = tmp_path / "out.mp4"
    mp4.write_bytes(b"x" * 100)

    class OldApi(_Recorder):
        def put_video_multipart(self, job_id, path, *, part_bytes):
            raise pc.MultipartUnsupported("404", exit_code=4)

    c = OldApi()
    monkeypatch.setattr(worker, "VIDEO_SINGLE_PUT_MAX_BYTES", 50)
    worker._upload_video(c, "j1", mp4)
    assert c.single == [("/api/content/jobs/j1/video", 100, "video/mp4")]

    class Broken(_Recorder):
        def put_video_multipart(self, job_id, path, *, part_bytes):
            raise pc.PortalError("video part upload 503", exit_code=5)

    b = Broken()
    with pytest.raises(pc.PortalError, match="503"):
        worker._upload_video(b, "j1", mp4)                       # 다른 실패는 삼키지 않는다
    assert b.single == []


class _Recorder:
    def __init__(self):
        self.single, self.multi = [], []

    def put_binary(self, path, *, data, content_type):
        self.single.append((path, len(data), content_type))

    def put_video_multipart(self, job_id, path, *, part_bytes):
        self.multi.append((job_id, path.name, part_bytes))


def test_upload_video_uses_single_put_until_file_exceeds_edge_limit(monkeypatch, tmp_path):
    mp4 = tmp_path / "out.mp4"
    mp4.write_bytes(b"x" * 100)
    c = _Recorder()
    worker._upload_video(c, "j1", mp4)                           # 기본 설정의 영상은 예전과 똑같이 한 번에 올라간다
    assert c.single == [("/api/content/jobs/j1/video", 100, "video/mp4")] and c.multi == []
    monkeypatch.setattr(worker, "VIDEO_SINGLE_PUT_MAX_BYTES", 50)
    worker._upload_video(c, "j1", mp4)
    assert c.multi == [("j1", "out.mp4", worker.VIDEO_PART_BYTES)] and len(c.single) == 1


def test_part_size_respects_r2_minimum_and_edge_limit(monkeypatch):
    mib = 1024 * 1024
    assert 5 * mib <= worker.VIDEO_PART_BYTES <= 90 * mib        # R2 최소 5MiB, 조각 하나도 엣지 한도(100MB) 안
    assert worker.VIDEO_SINGLE_PUT_MAX_BYTES < 100 * mib
    # 오타·빈 값·범위 밖 값으로 워커가 뜨지 못하거나 R2 규칙을 어기면 안 된다
    for raw, want in (("", 32), ("abc", 32), ("2.0", 5), ("64", 64), ("500", 90)):
        monkeypatch.setenv("POPORY_VIDEO_PART_MB", raw)
        assert worker._env_mb("POPORY_VIDEO_PART_MB", 32, 5, 90) == want * mib
