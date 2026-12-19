// 기능별 LLM 모델 설정 — 권한·검증·기본값 처리·워커 조회를 확인한다.
import { env, SELF } from "cloudflare:test";
import { describe, it, expect, beforeEach } from "vitest";
import { ensureActiveKey, loadActivePrivate } from "../db/signing_keys";
import { signSession, signAreaToken } from "@popory/auth";
import { DEFAULT_MODEL, defaultModelOf } from "../lib/llm_catalog";

declare module "cloudflare:test" {
  interface ProvidedEnv extends Env {}
}

import type { Env } from "../types";

beforeEach(async () => {
  await env.DB.exec("DELETE FROM users");
  await env.DB.exec("DELETE FROM llm_model_settings");
  await env.DB.exec("DELETE FROM llm_effort_settings");
});

async function cookie(role: "member" | "admin") {
  await env.DB.prepare("INSERT INTO users (sub, email, role, created_at) VALUES (?, ?, ?, 1)")
    .bind("u", "me@e.com", role).run();
  const k = await ensureActiveKey(env.DB);
  const t = await signSession({ privateJwk: k.privateJwk, kid: k.kid, claims: { sub: "u", email: "me@e.com", role } });
  return `popory_session=${t}`;
}

async function workerToken(area = "content-worker") {
  await ensureActiveKey(env.DB);
  const k = await loadActivePrivate(env.DB);
  return signAreaToken({ privateJwk: k.privateJwk, kid: k.kid, claims: { sub: "service:content-worker", email: "w@svc", area, aud: "popory-portal" }, ttlSeconds: 600 });
}

async function save(settings: Record<string, unknown>, c: string) {
  return SELF.fetch("https://example.com/api/admin/llm-models", {
    method: "PUT", headers: { cookie: c, "content-type": "application/json" },
    body: JSON.stringify({ settings }),
  });
}

describe("admin llm-models", () => {
  it("admin 아니면 거부", async () => {
    const c = await cookie("member");
    expect((await SELF.fetch("https://example.com/api/admin/llm-models", { headers: { cookie: c } })).status).toBe(403);
    expect((await save({ blog: "claude-opus-5" }, c)).status).toBe(403);
  });

  it("설정 전에는 전 기능이 기본값", async () => {
    const c = await cookie("admin");
    const res = await SELF.fetch("https://example.com/api/admin/llm-models", { headers: { cookie: c } });
    expect(res.status).toBe(200);
    const body = await res.json() as { default_model: string; features: { key: string; model: string; default_model: string; overridden: boolean }[] };
    expect(body.default_model).toBe(DEFAULT_MODEL);
    expect(body.features.length).toBeGreaterThan(0);
    // 기능별 기본값이 따로 있는 것도 있다(브리핑 이슈 생성). 각자 자기 기본값이어야 한다.
    expect(body.features.every((f) => f.model === defaultModelOf(f.key) && !f.overridden)).toBe(true);
    expect(body.features.every((f) => f.default_model === defaultModelOf(f.key))).toBe(true);
  });

  it("저장하면 그 기능만 바뀐다", async () => {
    const c = await cookie("admin");
    expect((await save({ image_review: "claude-haiku-4-5" }, c)).status).toBe(204);
    const body = await (await SELF.fetch("https://example.com/api/admin/llm-models", { headers: { cookie: c } })).json() as
      { features: { key: string; model: string; overridden: boolean; updated_by: string | null }[] };
    const review = body.features.find((f) => f.key === "image_review")!;
    expect(review.model).toBe("claude-haiku-4-5");
    expect(review.overridden).toBe(true);
    expect(review.updated_by).toBe("me@e.com");
    expect(body.features.find((f) => f.key === "blog")!.model).toBe(DEFAULT_MODEL);
  });

  it("모르는 기능·모델은 400", async () => {
    const c = await cookie("admin");
    expect((await save({ nope: "claude-opus-5" }, c)).status).toBe(400);
    expect((await save({ blog: "gpt-4" }, c)).status).toBe(400);
    expect((await save({ blog: 7 }, c)).status).toBe(400);
  });

  it("기본값으로 되돌리면 행을 지운다", async () => {
    // 행을 남겨 두면 나중에 기본값이 바뀌어도 옛 값에 묶인다.
    const c = await cookie("admin");
    await save({ blog: "claude-opus-5" }, c);
    expect((await save({ blog: DEFAULT_MODEL }, c)).status).toBe(204);
    const row = await env.DB.prepare("SELECT feature FROM llm_model_settings WHERE feature = 'blog'").first();
    expect(row).toBeNull();
  });

  it("워커는 전 기능을 채운 한 장을 받는다", async () => {
    const c = await cookie("admin");
    await save({ shorts_script: "claude-sonnet-5" }, c);
    const token = await workerToken();
    const res = await SELF.fetch("https://example.com/api/content/llm-models", { headers: { authorization: `Bearer ${token}` } });
    expect(res.status).toBe(200);
    const body = await res.json() as { models: Record<string, string> };
    expect(body.models.shorts_script).toBe("claude-sonnet-5");
    expect(body.models.blog).toBe(DEFAULT_MODEL);   // 기본값도 채워 보낸다 — 워커가 분기하지 않게
    expect(body.models.video_script).toBe("claude-opus-5-5");   // 대본은 기능별 기본값이 따로다(2026-11)
  });

  it("워커 조회는 서비스 JWT·area 를 요구한다", async () => {
    expect((await SELF.fetch("https://example.com/api/content/llm-models")).status).toBe(401);
    const wrong = await workerToken("brief");
    expect((await SELF.fetch("https://example.com/api/content/llm-models", { headers: { authorization: `Bearer ${wrong}` } })).status).toBe(403);
  });

  it("브리핑 이슈 생성 기능이 브리핑 그룹에 있다", async () => {
    const c = await cookie("admin");
    const body = await (await SELF.fetch("https://example.com/api/admin/llm-models", { headers: { cookie: c } })).json() as
      { services: { key: string }[]; features: { key: string; service: string; default_model: string }[] };
    // 브리핑을 맨 위에 둔다 — 화면 순서는 SERVICES 순서를 그대로 따른다.
    expect(body.services.map((s) => s.key)).toEqual(["brief", "content"]);
    const issue = body.features.find((f) => f.key === "brief_issue")!;
    expect(issue.service).toBe("brief");
    // 설정이 붙었다고 기존 브리핑 모델이 저절로 바뀌면 안 된다.
    expect(issue.default_model).toBe("claude-sonnet-4-6");
  });

  it("브리핑 워커는 브리핑 기능만 받는다", async () => {
    const c = await cookie("admin");
    await save({ brief_issue: "claude-opus-5" }, c);
    const token = await workerToken("brief");
    const res = await SELF.fetch("https://example.com/api/brief/llm-models", { headers: { authorization: `Bearer ${token}` } });
    expect(res.status).toBe(200);
    const body = await res.json() as { models: Record<string, string> };
    expect(body.models).toEqual({ brief_issue: "claude-opus-5" });
  });

  it("브리핑 조회는 brief area 를 요구한다", async () => {
    expect((await SELF.fetch("https://example.com/api/brief/llm-models")).status).toBe(401);
    const wrong = await workerToken("content-worker");
    expect((await SELF.fetch("https://example.com/api/brief/llm-models", { headers: { authorization: `Bearer ${wrong}` } })).status).toBe(403);
  });

  it("기능별 기본값으로 저장하면 행을 지운다", async () => {
    const c = await cookie("admin");
    await save({ brief_issue: "claude-opus-5" }, c);
    expect((await save({ brief_issue: "claude-sonnet-4-6" }, c)).status).toBe(204);
    const row = await env.DB.prepare("SELECT feature FROM llm_model_settings WHERE feature = 'brief_issue'").first();
    expect(row).toBeNull();
    // 전역 기본값(sonnet-5)은 이 기능에선 명시적 선택이므로 행이 남는다.
    expect((await save({ brief_issue: DEFAULT_MODEL }, c)).status).toBe(204);
    const kept = await env.DB.prepare("SELECT model FROM llm_model_settings WHERE feature = 'brief_issue'").first<{ model: string }>();
    expect(kept?.model).toBe(DEFAULT_MODEL);
  });

  it("형식이 깨진 모델 행이 남아 있으면 무시한다", async () => {
    // 공급자를 못 정하는 id 가 워커로 새면 그 기능이 조용히 실패한다. (목록에 없어도 형식이
    // 맞는 claude-*/gemini-* 는 직접 입력으로 저장된 값일 수 있어 그대로 둔다 — 아래 테스트.)
    const c = await cookie("admin");
    await env.DB.prepare("INSERT INTO llm_model_settings (feature, model, updated_at) VALUES ('blog', 'gpt-4-turbo', 1)").run();
    const body = await (await SELF.fetch("https://example.com/api/admin/llm-models", { headers: { cookie: c } })).json() as
      { features: { key: string; model: string }[] };
    expect(body.features.find((f) => f.key === "blog")!.model).toBe(DEFAULT_MODEL);
  });
  it("모델·서비스에 공급자가 실린다", async () => {
    const c = await cookie("admin");
    const body = await (await SELF.fetch("https://example.com/api/admin/llm-models", { headers: { cookie: c } })).json() as
      { models: { id: string; provider: string }[]; services: { key: string; providers: string[] }[] };
    // UI 가 서비스별로 선택지를 걸러낼 수 있어야 한다 — 못 부르는 모델을 고르게 두면 그날 잡이 죽는다.
    expect(body.models.every((m) => m.provider === "claude" || m.provider === "gemini")).toBe(true);
    expect(body.models.find((m) => m.id === "gemini-3.8-flash")!.provider).toBe("gemini");
    expect(body.services.find((s) => s.key === "brief")!.providers).toContain("gemini");
    expect(body.services.find((s) => s.key === "content")!.providers).not.toContain("gemini");
  });

  it("브리핑 이슈 생성에는 Gemini 모델을 저장할 수 있다", async () => {
    const c = await cookie("admin");
    expect((await save({ brief_issue: "gemini-3.8-flash" }, c)).status).toBe(204);
    const token = await workerToken("brief");
    const res = await SELF.fetch("https://example.com/api/brief/llm-models", { headers: { authorization: `Bearer ${token}` } });
    const body = await res.json() as { models: Record<string, string> };
    // 워커는 이 값을 그대로 공급자 분기에 쓴다 (services/brief/popory_brief/gemini_client.is_gemini_model).
    expect(body.models.brief_issue).toBe("gemini-3.8-flash");
  });

  it("컨텐츠 기능에 Gemini 모델은 400", async () => {
    // 컨텐츠 워커는 claude CLI 로만 호출한다. 저장이 통과하면 그날 컨텐츠 생성이 전멸한다.
    const c = await cookie("admin");
    expect((await save({ blog: "gemini-3.8-flash" }, c)).status).toBe(400);
    const row = await env.DB.prepare("SELECT feature FROM llm_model_settings WHERE feature = 'blog'").first();
    expect(row).toBeNull();
  });

  it("허용 안 되는 공급자 행이 DB 에 남아 있어도 워커로 새지 않는다", async () => {
    // 공급자 허용 범위가 줄어든 뒤 남은 행을 워커가 받으면 못 부르는 모델로 돌게 된다.
    await env.DB.prepare(
      "INSERT INTO llm_model_settings (feature, model, updated_at, updated_by) VALUES ('blog', 'gemini-3-pro', 1, 'x')"
    ).run();
    const token = await workerToken();
    const res = await SELF.fetch("https://example.com/api/content/llm-models", { headers: { authorization: `Bearer ${token}` } });
    const body = await res.json() as { models: Record<string, string> };
    expect(body.models.blog).toBe(DEFAULT_MODEL);
  });

  it("Opus 5.5 를 고를 수 있다", async () => {
    const c = await cookie("admin");
    const body = await (await SELF.fetch("https://example.com/api/admin/llm-models", { headers: { cookie: c } })).json() as
      { models: { id: string; provider: string }[] };
    expect(body.models.find((m) => m.id === "claude-opus-5-5")!.provider).toBe("claude");
    expect((await save({ blog: "claude-opus-5-5" }, c)).status).toBe(204);
  });

  it("목록에 없는 모델 id 도 직접 입력으로 저장된다", async () => {
    // 새 모델이 나올 때마다 카탈로그를 고치고 배포해야 하면 며칠씩 못 쓴다.
    const c = await cookie("admin");
    expect((await save({ blog: "claude-opus-9-1" }, c)).status).toBe(204);
    const token = await workerToken();
    const res = await SELF.fetch("https://example.com/api/content/llm-models", { headers: { authorization: `Bearer ${token}` } });
    const body = await res.json() as { models: Record<string, string> };
    // 워커에 그대로 넘어가야 한다 — 여기서 걸러지면 어드민 화면과 실제 호출이 갈라진다.
    expect(body.models.blog).toBe("claude-opus-9-1");
  });

  it("직접 입력도 형식·공급자 규칙을 지켜야 한다", async () => {
    const c = await cookie("admin");
    expect((await save({ blog: "Claude-Opus-9" }, c)).status).toBe(400);      // 대문자
    expect((await save({ blog: "claude opus 9" }, c)).status).toBe(400);      // 공백
    expect((await save({ blog: "claude-" }, c)).status).toBe(400);            // 접두사만
    expect((await save({ blog: "opus-9" }, c)).status).toBe(400);             // 공급자 접두사 없음
    expect((await save({ blog: `claude-${"x".repeat(80)}` }, c)).status).toBe(400); // 길이 초과
    // 컨텐츠는 claude CLI 전용이라 직접 입력이어도 gemini-* 는 막는다.
    expect((await save({ blog: "gemini-9-pro" }, c)).status).toBe(400);
    const rows = await env.DB.prepare("SELECT COUNT(*) AS n FROM llm_model_settings").first<{ n: number }>();
    expect(rows?.n).toBe(0);
  });

  it("직접 입력 규칙을 어드민에 내려준다", async () => {
    // 화면이 규칙을 따로 적어 두면 서버와 갈라진다 — 통과할 값을 막거나, 막을 값을 통과시킨다.
    const c = await cookie("admin");
    const body = await (await SELF.fetch("https://example.com/api/admin/llm-models", { headers: { cookie: c } })).json() as
      { custom_model: { pattern: string; max_length: number; prefixes: Record<string, string> } };
    expect(new RegExp(body.custom_model.pattern).test("claude-opus-5-5")).toBe(true);
    expect(new RegExp(body.custom_model.pattern).test("gpt 4")).toBe(false);
    expect(body.custom_model.prefixes).toEqual({ claude: "claude-", gemini: "gemini-" });
    expect(body.custom_model.max_length).toBeGreaterThan(0);
  });

  describe("노력(effort)", () => {
    async function put(body: unknown, c: string) {
      return SELF.fetch("https://example.com/api/admin/llm-models", {
        method: "PUT", headers: { cookie: c, "content-type": "application/json" }, body: JSON.stringify(body),
      });
    }

    it("설정 전에는 모든 기능이 null 이고 선택지가 내려온다", async () => {
      const c = await cookie("admin");
      const body = await (await SELF.fetch("https://example.com/api/admin/llm-models", { headers: { cookie: c } })).json() as
        { efforts: { id: string }[]; features: { effort: string | null }[] };
      expect(body.efforts.map((e) => e.id)).toEqual(["low", "medium", "high", "xhigh", "max"]);
      expect(body.features.every((f) => f.effort === null)).toBe(true);
    });

    it("저장하면 워커가 그 기능의 노력만 받는다", async () => {
      const c = await cookie("admin");
      expect((await put({ settings: {}, efforts: { video_script: "high", image_review: "low" } }, c)).status).toBe(204);
      const t = await workerToken();
      const body = await (await SELF.fetch("https://example.com/api/content/llm-models", { headers: { authorization: `Bearer ${t}` } })).json() as
        { efforts: Record<string, string> };
      expect(body.efforts).toEqual({ video_script: "high", image_review: "low" });
    });

    it("모델을 기본값으로 되돌려도 노력은 남는다", async () => {
      const c = await cookie("admin");
      await put({ settings: { blog: "claude-opus-5" }, efforts: { blog: "medium" } }, c);
      await put({ settings: { blog: "" } }, c);
      const body = await (await SELF.fetch("https://example.com/api/admin/llm-models", { headers: { cookie: c } })).json() as
        { features: { key: string; overridden: boolean; effort: string | null }[] };
      const blog = body.features.find((f) => f.key === "blog")!;
      expect(blog.overridden).toBe(false);
      expect(blog.effort).toBe("medium");
    });

    it("빈 값이면 지운다", async () => {
      const c = await cookie("admin");
      await put({ settings: {}, efforts: { blog: "max" } }, c);
      await put({ settings: {}, efforts: { blog: "" } }, c);
      const row = await env.DB.prepare("SELECT 1 FROM llm_effort_settings WHERE feature = 'blog'").first();
      expect(row).toBeNull();
    });

    it("모르는 값·기능은 400", async () => {
      const c = await cookie("admin");
      expect((await put({ settings: {}, efforts: { blog: "ultra" } }, c)).status).toBe(400);
      expect((await put({ settings: {}, efforts: { nope: "low" } }, c)).status).toBe(400);
      expect((await put({ settings: {}, efforts: { blog: 3 } }, c)).status).toBe(400);
    });

    it("DB 에 남은 모르는 값은 워커로 새지 않는다", async () => {
      await env.DB.prepare("INSERT INTO llm_effort_settings (feature, effort, updated_at) VALUES ('blog', 'ultra', 1)").run();
      const t = await workerToken();
      const body = await (await SELF.fetch("https://example.com/api/content/llm-models", { headers: { authorization: `Bearer ${t}` } })).json() as
        { efforts: Record<string, string> };
      expect(body.efforts).toEqual({});
    });
  });
});
