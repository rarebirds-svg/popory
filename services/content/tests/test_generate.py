# claude CLI 재시도·지수 백오프(일시 실패 내성) 단위 테스트.
import json
from types import SimpleNamespace
import subprocess

import pytest

from popory_content import generate
from popory_content.generate import run_claude_cli, GenerateError


@pytest.fixture(autouse=True)
def _reset_usage_limit(monkeypatch):
    """한도 쿨다운은 모듈 전역이라 테스트 사이에 새면 뒤 테스트가 통째로 건너뛴다."""
    monkeypatch.setattr(generate, "_usage_limit_until", 0.0)


@pytest.fixture
def harness(monkeypatch):
    """claude 바이너리 존재·time.sleep·subprocess.run 을 가짜로 대체."""
    monkeypatch.setattr(generate.Path, "exists", lambda self: True)
    sleeps: list = []
    monkeypatch.setattr(generate.time, "sleep", lambda s: sleeps.append(s))
    calls = {"n": 0}

    def install(side_effects):
        def fake_run(cmd, **kw):
            i = calls["n"]
            calls["n"] += 1
            eff = side_effects[min(i, len(side_effects) - 1)]
            if isinstance(eff, Exception):
                raise eff
            rc, out, err = eff
            return subprocess.CompletedProcess(cmd, rc, out, err)

        monkeypatch.setattr(generate.subprocess, "run", fake_run)

    return {"install": install, "calls": calls, "sleeps": sleeps}


def test_succeeds_first_try_no_sleep(harness):
    harness["install"]([(0, "hello", "")])
    assert run_claude_cli(system_prompt="s", user_msg="u", parse=lambda x: x.strip()) == "hello"
    assert harness["calls"]["n"] == 1
    assert harness["sleeps"] == []


def test_retries_transient_nonzero_then_succeeds(harness):
    harness["install"]([(1, "", "rate limited"), (0, "ok", "")])
    assert run_claude_cli(system_prompt="s", user_msg="u", parse=lambda x: x.strip()) == "ok"
    assert harness["calls"]["n"] == 2
    assert len(harness["sleeps"]) == 1


def test_retries_on_timeout_then_succeeds(harness):
    harness["install"]([subprocess.TimeoutExpired(cmd="claude", timeout=1), (0, "ok", "")])
    assert run_claude_cli(system_prompt="s", user_msg="u", parse=lambda x: x.strip()) == "ok"
    assert harness["calls"]["n"] == 2


def test_retries_on_parse_failure_then_succeeds(harness):
    harness["install"]([(0, "data", "")])
    pc = {"n": 0}

    def parse(s):
        pc["n"] += 1
        if pc["n"] == 1:
            raise ValueError("bad parse")
        return "parsed-" + s

    assert run_claude_cli(system_prompt="s", user_msg="u", parse=parse) == "parsed-data"
    assert harness["calls"]["n"] == 2


def test_exhausts_all_attempts_raises(harness):
    harness["install"]([(1, "", "boom")])
    with pytest.raises(GenerateError):
        run_claude_cli(system_prompt="s", user_msg="u", parse=lambda x: x)
    assert harness["calls"]["n"] == generate.MAX_ATTEMPTS


def test_default_attempts_at_least_three(harness):
    # 일시 실패 내성: 단일 재시도(2)보다 많아야 한다.
    assert generate.MAX_ATTEMPTS >= 3


def test_exponential_backoff_sequence(harness, monkeypatch):
    monkeypatch.setattr(generate, "MAX_ATTEMPTS", 4)
    monkeypatch.setattr(generate, "RETRY_BACKOFF_BASE", 10)
    monkeypatch.setattr(generate, "RETRY_BACKOFF_CAP", 60)
    harness["install"]([(1, "", "always fail")])
    with pytest.raises(GenerateError):
        run_claude_cli(system_prompt="s", user_msg="u", parse=lambda x: x)
    # 4회 시도 사이 3회 백오프: 10, 20, 40 (상한 60 미만)
    assert harness["sleeps"] == [10, 20, 40]


def test_backoff_respects_cap(harness, monkeypatch):
    monkeypatch.setattr(generate, "MAX_ATTEMPTS", 6)
    monkeypatch.setattr(generate, "RETRY_BACKOFF_BASE", 10)
    monkeypatch.setattr(generate, "RETRY_BACKOFF_CAP", 60)
    harness["install"]([(1, "", "fail")])
    with pytest.raises(GenerateError):
        run_claude_cli(system_prompt="s", user_msg="u", parse=lambda x: x)
    # 10, 20, 40, 60(상한), 60(상한)
    assert harness["sleeps"] == [10, 20, 40, 60, 60]


def test_generate_youtube_post_wires_prompt_and_parser(monkeypatch):
    captured = {}

    def fake_run(*, system_prompt, user_msg, parse, job_id, model, effort=None):
        captured["system_prompt"] = system_prompt
        captured["user_msg"] = user_msg
        captured["parse"] = parse
        return ("게시물 본문", {"quote_verified": False, "book": "책", "author": None})

    monkeypatch.setattr(generate, "run_claude_cli", fake_run)
    draft, meta = generate.generate_youtube_post(topic="책 - 저자", job_id="j1")
    assert draft == "게시물 본문"
    assert meta["book"] == "책"
    assert captured["parse"] is generate.parse_youtube_post
    assert "책 - 저자" in captured["user_msg"]
    assert "post_markdown" in captured["system_prompt"]


def test_normalizes_author_names_before_parse(harness):
    # 인명 교정은 parse 앞에 걸려야 한다 — 계약 파서가 이미 고쳐진 문자열을 본다.
    harness["install"]([(0, "보도 새퍼의 돈", "")])
    assert run_claude_cli(system_prompt="s", user_msg="u", parse=lambda x: x.strip()) == "보도 섀퍼의 돈"


def test_is_usage_limit_matches_real_message_but_not_transient_errors():
    # 2026-09-05 맥미니 실측 문구.
    assert generate.is_usage_limit("You've hit your session limit · resets 11pm (Asia/Seoul)")
    assert generate.is_usage_limit("You've hit your weekly limit")
    assert generate.is_usage_limit("Usage limit reached")
    # 재시도로 풀리는 일시 오류는 한도가 아니다(기존 백오프가 처리해야 한다).
    assert not generate.is_usage_limit("429 Too Many Requests")
    assert not generate.is_usage_limit("connection reset by peer")
    assert not generate.is_usage_limit("")


def test_usage_limit_fails_fast_without_burning_retries(harness):
    """한도는 백오프 60초로 못 넘는다 — 남은 시도를 태우지 않고 즉시 포기하고 쿨다운을 건다."""
    harness["install"]([(1, "", "You've hit your session limit · resets 11pm (Asia/Seoul)")])
    assert not generate.usage_limited()
    with pytest.raises(GenerateError) as e:
        run_claude_cli(system_prompt="s", user_msg="u", parse=lambda x: x, max_attempts=4)
    assert "사용량 한도" in str(e.value)
    assert harness["calls"]["n"] == 1      # 4회가 아니라 1회
    assert harness["sleeps"] == []
    assert generate.usage_limited()        # 이후 워커가 생성·발행을 건너뛴다


def test_usage_limited_expires_after_cooldown(monkeypatch):
    monkeypatch.setattr(generate, "USAGE_LIMIT_COOLDOWN_SECONDS", 1800)
    now = [1000.0]
    monkeypatch.setattr(generate.time, "monotonic", lambda: now[0])
    generate.note_usage_limit()
    assert generate.usage_limited()
    now[0] += 1799
    assert generate.usage_limited()
    now[0] += 2
    assert not generate.usage_limited()    # 쿨다운이 지나면 저절로 풀린다


def test_cwd_is_passed_to_the_subprocess_and_bad_paths_are_ignored(harness, monkeypatch, tmp_path):
    """MCP 서버가 보이는 디렉터리에서 띄우기 위한 cwd. 없는 경로면 무시하고 상속한다(크래시 금지)."""
    seen = {}

    def fake_run(cmd, **kw):
        seen["cwd"] = kw.get("cwd")
        return subprocess.CompletedProcess(cmd, 0, "out", "")
    monkeypatch.setattr(generate.Path, "exists", lambda self: True)
    monkeypatch.setattr(generate.subprocess, "run", fake_run)
    run_claude_cli(system_prompt="s", user_msg="u", parse=lambda x: x, cwd=str(tmp_path))
    assert seen["cwd"] == str(tmp_path)
    run_claude_cli(system_prompt="s", user_msg="u", parse=lambda x: x, cwd=str(tmp_path / "없는디렉터리"))
    assert seen["cwd"] is None
    run_claude_cli(system_prompt="s", user_msg="u", parse=lambda x: x)
    assert seen["cwd"] is None


def test_parse_failure_error_carries_the_model_output_tail(harness):
    """출력을 버리면 "태그 없음" 만 남아 모델이 무엇을 했는지 알 수 없다(발행에서 치명적)."""
    harness["install"]([(0, "티스토리 편집기를 열고 본문을 붙여 넣었습니다", "")])

    def boom(text):
        raise ValueError("publish_result 태그 없음")
    with pytest.raises(GenerateError) as e:
        run_claude_cli(system_prompt="s", user_msg="u", parse=boom, max_attempts=1)
    assert "publish_result 태그 없음" in str(e.value)
    assert "출력 꼬리" in str(e.value) and "편집기를 열고" in str(e.value)


# --- run_claude_cli_once: 세션을 들고 도는 단발 호출(부작용 있는 발행이 쓴다) ---

class _Fake:
    """subprocess.run 대체. 명령줄을 기록하고 정해진 JSON 봉투를 돌려준다."""
    def __init__(self, stdout, returncode=0):
        self.stdout, self.returncode, self.cmds = stdout, returncode, []

    def __call__(self, cmd, **kw):
        self.cmds.append(cmd)
        return SimpleNamespace(returncode=self.returncode, stdout=self.stdout, stderr="")


def test_run_claude_cli_once_returns_text_and_session_id(monkeypatch, tmp_path):
    from popory_content import generate as g
    fake = _Fake(json.dumps({"result": "답", "session_id": "sess-7"}))
    monkeypatch.setattr(g.subprocess, "run", fake)
    monkeypatch.setattr(g, "CLAUDE_BIN", str(_touch(tmp_path)))
    text, sid = g.run_claude_cli_once(user_msg="hi", system_prompt="sys", job_id="j")
    assert (text, sid) == ("답", "sess-7")
    cmd = fake.cmds[0]
    assert "--output-format" in cmd and cmd[cmd.index("--output-format") + 1] == "json"
    assert "--system-prompt-file" in cmd and "--resume" not in cmd


def test_run_claude_cli_once_resume_drops_the_system_prompt(monkeypatch, tmp_path):
    from popory_content import generate as g
    fake = _Fake(json.dumps({"result": "또", "session_id": "sess-7"}))
    monkeypatch.setattr(g.subprocess, "run", fake)
    monkeypatch.setattr(g, "CLAUDE_BIN", str(_touch(tmp_path)))
    g.run_claude_cli_once(user_msg="더", system_prompt="sys", resume="sess-7")
    cmd = fake.cmds[0]
    assert cmd[cmd.index("--resume") + 1] == "sess-7"
    # 이어 말할 땐 시스템 프롬프트를 다시 주지 않는다 — 그 대화가 이미 들고 있다.
    assert "--system-prompt-file" not in cmd


def test_run_claude_cli_once_keeps_raw_output_when_envelope_is_broken(monkeypatch, tmp_path):
    # 봉투가 깨져도 본문은 버리지 않는다 — 발행에선 이게 "글이 올라갔나" 의 유일한 단서다.
    from popory_content import generate as g
    monkeypatch.setattr(g.subprocess, "run", _Fake("JSON 아님, 그냥 텍스트"))
    monkeypatch.setattr(g, "CLAUDE_BIN", str(_touch(tmp_path)))
    text, sid = g.run_claude_cli_once(user_msg="hi")
    assert text == "JSON 아님, 그냥 텍스트" and sid == ""


def test_run_claude_cli_once_does_not_retry_and_flags_usage_limit(monkeypatch, tmp_path):
    from popory_content import generate as g
    fake = _Fake("You've hit your session limit · resets 11pm (Asia/Seoul)", returncode=1)
    monkeypatch.setattr(g.subprocess, "run", fake)
    monkeypatch.setattr(g, "CLAUDE_BIN", str(_touch(tmp_path)))
    monkeypatch.setattr(g, "_usage_limit_until", 0.0)
    with pytest.raises(g.GenerateError) as e:
        g.run_claude_cli_once(user_msg="hi")
    assert g.is_usage_limit(str(e.value))
    assert len(fake.cmds) == 1   # 재시도 없음 — 부작용 있는 호출이 쓴다


def _touch(tmp_path):
    p = tmp_path / "claude"
    p.write_text("#!/bin/sh\n")
    return p


def _exe(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def test_resolve_claude_bin_falls_back_when_default_path_gone(monkeypatch, tmp_path):
    """기본 경로(/opt/homebrew/bin)가 사라져도 ~/.local/bin 등 설치 위치에서 찾는다(2026-11-07)."""
    from popory_content import generate as g
    monkeypatch.setattr(g, "_DEFAULT_CLAUDE_BIN", str(tmp_path / "gone" / "claude"))
    monkeypatch.setattr(g, "CLAUDE_BIN", str(tmp_path / "gone" / "claude"))
    monkeypatch.setenv("HOME", str(tmp_path))
    native = _exe(tmp_path / ".local" / "bin" / "claude")
    assert g.resolve_claude_bin() == str(native)


def test_resolve_claude_bin_explicit_path_has_no_fallback(monkeypatch, tmp_path):
    """POPORY_CLAUDE_BIN 처럼 명시한 경로가 없으면 다른 걸 몰래 쓰지 않고 실패한다."""
    from popory_content import generate as g
    monkeypatch.setattr(g, "CLAUDE_BIN", str(tmp_path / "pinned-claude"))
    monkeypatch.setenv("HOME", str(tmp_path))
    _exe(tmp_path / ".local" / "bin" / "claude")
    with pytest.raises(g.GenerateError, match="claude CLI not found"):
        g.resolve_claude_bin()


def test_run_claude_cli_once_uses_resolved_fallback(monkeypatch, tmp_path):
    from popory_content import generate as g
    monkeypatch.setattr(g, "_DEFAULT_CLAUDE_BIN", str(tmp_path / "gone" / "claude"))
    monkeypatch.setattr(g, "CLAUDE_BIN", str(tmp_path / "gone" / "claude"))
    monkeypatch.setenv("HOME", str(tmp_path))
    native = _exe(tmp_path / ".local" / "bin" / "claude")
    fake = _Fake(json.dumps({"result": "답", "session_id": "s"}))
    monkeypatch.setattr(g.subprocess, "run", fake)
    g.run_claude_cli_once(user_msg="hi", system_prompt="sys", job_id="j")
    assert fake.cmds[0][0] == str(native)


def _capture_cmd(monkeypatch):
    monkeypatch.setattr(generate.Path, "exists", lambda self: True)
    seen: list = []

    def fake_run(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(generate.subprocess, "run", fake_run)
    return seen


def test_effort_is_passed_to_cli_when_set(monkeypatch):
    seen = _capture_cmd(monkeypatch)
    run_claude_cli(system_prompt="s", user_msg="u", parse=lambda x: x, model="claude-opus-5-5", effort="high")
    cmd = seen[0]
    assert cmd[cmd.index("--model") + 1] == "claude-opus-5-5"
    assert cmd[cmd.index("--effort") + 1] == "high"


def test_no_effort_flag_by_default_or_for_unknown_value(monkeypatch):
    seen = _capture_cmd(monkeypatch)
    run_claude_cli(system_prompt="s", user_msg="u", parse=lambda x: x)
    run_claude_cli(system_prompt="s", user_msg="u", parse=lambda x: x, effort="ultra")
    assert all("--effort" not in c for c in seen)


def test_effort_overrides_follow_portal_mapping():
    generate.set_effort_overrides({"video_script": "high", "blog": "bogus"})
    try:
        assert generate.effort_for("video_script") == "high"
        assert generate.effort_for("blog") is None      # 모르는 값은 버린다
        assert generate.effort_for("translate") is None
        generate.set_effort_overrides(None)
        assert generate.effort_for("video_script") is None
    finally:
        generate.set_effort_overrides(None)


def test_exit_error_names_model_and_effort(harness):
    harness["install"]([(1, "", "boom")])
    with pytest.raises(GenerateError) as ei:
        run_claude_cli(system_prompt="s", user_msg="u", parse=lambda x: x, max_attempts=1,
                       model="claude-haiku-5-5", effort="low")
    assert "[claude-haiku-5-5 / effort=low]" in str(ei.value)
