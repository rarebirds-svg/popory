# portal API HTTP 호출 헬퍼. Bearer 자동 부착 + 응답 → CLI exit code 매핑.
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import requests


class PortalError(Exception):
    """exit_code 속성을 갖는 호출 실패. status 는 서버가 답한 HTTP 상태(네트워크 실패 등 답이 없으면 None)."""
    def __init__(self, message: str, exit_code: int, status: "int | None" = None):
        super().__init__(message)
        self.exit_code = exit_code
        self.status = status


class MultipartUnsupported(PortalError):
    """포털 API 가 영상 조각 업로드를 모른다(아직 배포 전). 호출측이 예전 방식(한 번에 올리기)으로 물러설 수 있다."""


class PortalClient:
    def __init__(
        self,
        *,
        base_url: str,
        token_provider: Callable[[], str],
        timeout: float = 10.0,
        retry_backoff_seconds: float = 2.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.token_provider = token_provider
        self.timeout = timeout
        self.retry_backoff_seconds = retry_backoff_seconds

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token_provider()}",
            "Content-Type": "application/json",
        }

    def get(self, path: str) -> Any:
        return self._call("GET", path, body=None)

    def patch(self, path: str, *, json: Any) -> Any:
        return self._call("PATCH", path, body=json)

    def post(self, path: str, *, json: Any = None) -> Any:
        return self._call("POST", path, body=json)

    def put_binary(self, path: str, *, data: bytes, content_type: str) -> Any:
        url = f"{self.base_url}{path}"
        headers = {"Authorization": f"Bearer {self.token_provider()}", "Content-Type": content_type}
        try:
            resp = requests.put(url, headers=headers, data=data, timeout=60)
        except requests.RequestException as e:
            raise PortalError(f"network: {e}", exit_code=5) from e
        if resp.status_code >= 400:
            raise PortalError(f"video upload {resp.status_code}: {resp.text[:200]}", exit_code=4)
        return resp.json() if resp.content else {}

    def put_video_multipart(self, job_id: str, path: Path, *, part_bytes: int = 32 * 1024 * 1024,
                            attempts: int = 3) -> Any:
        """큰 영상을 같은 크기의 조각으로 나눠 올린다(R2 multipart). 한 요청 본문이 엣지 한도(100MB)를 넘지 못해
        put_binary 로는 큰 파일을 올릴 수 없다. 조각 하나가 실패하면 그 조각만 다시 보내고, 끝내 안 되면
        올리던 것을 정리한 뒤 실패를 알린다(반쯤 올라간 영상이 남지 않는다 — 합치기 전에는 기존 영상이 그대로다)."""
        base = f"/api/content/jobs/{job_id}/video/multipart"
        try:
            start = self._call("POST", base, body=None)
        except PortalError as e:
            # 메시지 글자가 아니라 서버가 답한 상태로 본다 — 작업 ID 나 오류 본문에 "404" 가 들어 있을 수 있다.
            if e.status == 404:
                size_mb = path.stat().st_size / 1024 / 1024
                raise MultipartUnsupported(
                    f"조각 업로드를 시작하지 못함(404) — 포털 API 가 아직 조각 업로드를 지원하지 않으면 "
                    f"API 를 먼저 배포하거나 영상 품질 상한을 낮출 것(영상 {size_mb:.0f}MB)", exit_code=4) from e
            raise
        upload = f"{base}/{quote(str(start['upload_id']), safe='')}"
        parts: list[dict] = []
        try:
            with path.open("rb") as f:
                number = 0
                while True:
                    chunk = f.read(part_bytes)
                    if not chunk:
                        break
                    number += 1
                    parts.append(self._put_part(f"{upload}/{number}", chunk, attempts))
            if not parts:
                raise PortalError("빈 영상 파일", exit_code=4)
            return self._complete_video(f"{upload}/complete", {"parts": parts, "size": path.stat().st_size}, attempts)
        except Exception:
            try:
                self._call("DELETE", upload, body=None)
            except PortalError:
                pass  # 정리 실패는 삼킨다 — 끝내지 않은 업로드는 R2 가 7일 뒤 스스로 지운다
            raise

    def _complete_video(self, path: str, body: dict, attempts: int) -> Any:
        """조각을 합쳐 끝낸다. 합치는 데 몇 초가 걸릴 수 있어 넉넉히 기다리고, 답을 못 받으면 다시 보낸다 —
        서버는 이미 합쳐진 뒤의 재요청을 성공으로 답한다(크기로 확인). 그래서 다시 보내도 안전하다."""
        url = f"{self.base_url}{path}"
        last, status = "", None
        for i in range(attempts):
            try:
                resp = requests.post(url, headers=self._headers(), json=body, timeout=120)
            except requests.RequestException as e:
                last, status = f"network: {e}", None
            else:
                if resp.status_code < 400:
                    return resp.json() if resp.content else {}
                last, status = f"{resp.status_code}: {resp.text[:200]}", resp.status_code
                if resp.status_code < 500 and resp.status_code != 429:
                    break  # 없는 업로드·잘못된 조각은 다시 보내도 같다
            if i + 1 < attempts:
                time.sleep(self.retry_backoff_seconds)
        raise PortalError(f"video complete {last}", exit_code=5, status=status)

    def _put_part(self, path: str, chunk: bytes, attempts: int) -> dict:
        url = f"{self.base_url}{path}"
        last = ""
        for i in range(attempts):
            headers = {"Authorization": f"Bearer {self.token_provider()}", "Content-Type": "application/octet-stream"}
            try:
                resp = requests.put(url, headers=headers, data=chunk, timeout=300)
            except requests.RequestException as e:
                last = f"network: {e}"
            else:
                if resp.status_code < 400:
                    data = resp.json()
                    return {"part_number": int(data["part_number"]), "etag": str(data["etag"])}
                last = f"{resp.status_code}: {resp.text[:200]}"
                if resp.status_code < 500 and resp.status_code != 429:
                    break  # 권한·형식 오류는 다시 보내도 같다
            if i + 1 < attempts:
                time.sleep(self.retry_backoff_seconds)
        raise PortalError(f"video part upload {last}", exit_code=5)

    def post_for_bytes(self, path: str, *, json: Any) -> bytes:
        url = f"{self.base_url}{path}"
        headers = {"Authorization": f"Bearer {self.token_provider()}", "Content-Type": "application/json"}
        try:
            resp = requests.post(url, headers=headers, json=json, timeout=60)
        except requests.RequestException as e:
            raise PortalError(f"network: {e}", exit_code=5) from e
        if resp.status_code >= 400:
            raise PortalError(f"ai-image {resp.status_code}: {resp.text[:200]}", exit_code=4)
        return resp.content

    def put_carousel(self, job_id: str, images: list[bytes]) -> Any:
        """JPEG bytes 리스트를 base64 인코딩해 carousel API에 업로드."""
        import base64
        b64_images = [base64.b64encode(img).decode() for img in images]
        return self._call("PUT", f"/api/content/jobs/{job_id}/carousel", body={"images": b64_images})

    def get_bytes(self, path: str) -> bytes:
        url = f"{self.base_url}{path}"
        headers = {"Authorization": f"Bearer {self.token_provider()}"}
        try:
            resp = requests.get(url, headers=headers, timeout=120)
        except requests.RequestException as e:
            raise PortalError(f"network: {e}", exit_code=5) from e
        if resp.status_code >= 400:
            raise PortalError(f"video get {resp.status_code}", exit_code=4)
        return resp.content

    def _call(self, method: str, path: str, *, body: Any) -> Any:
        url = f"{self.base_url}{path}"
        attempts = 2  # 원호출 + 5xx 재시도 1회
        last_status: int | None = None
        last_text = ""
        for i in range(attempts):
            try:
                resp = requests.request(method, url, headers=self._headers(),
                                        json=body, timeout=self.timeout)
            except requests.RequestException as e:
                if i + 1 < attempts:
                    time.sleep(self.retry_backoff_seconds)
                    continue
                raise PortalError(f"network: {e}", exit_code=5) from e
            last_status, last_text = resp.status_code, resp.text
            if resp.status_code < 400:
                return resp.json() if resp.content else {}
            if resp.status_code in (401, 403):
                raise PortalError(f"auth {resp.status_code}: {resp.text}", exit_code=3, status=resp.status_code)
            if 400 <= resp.status_code < 500:
                raise PortalError(f"client {resp.status_code}: {resp.text}", exit_code=4, status=resp.status_code)
            if i + 1 < attempts:
                time.sleep(self.retry_backoff_seconds)
                continue
        raise PortalError(f"server {last_status} after retry: {last_text}", exit_code=5, status=last_status)
