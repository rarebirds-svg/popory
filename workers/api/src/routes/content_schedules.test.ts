// 예약 컨텐츠 API 테스트 — 월 조회·생성 검증·계정 격리·수정·삭제.
import { env, SELF } from "cloudflare:test";
import { describe, it, expect, beforeEach } from "vitest";
import { ensureActiveKey } from "../db/signing_keys";
import { signSession, signAreaToken } from "@popory/auth";

declare module "cloudflare:test" {
  interface ProvidedEnv extends Env {}
}
import type { Env } from "../types";

async function userCookie(sub = "u1", email = "u1@e.com") {
  await env.DB.prepare("INSERT OR IGNORE INTO users (sub, email, role, created_at) VALUES (?,?,'member',1)").bind(sub, email).run();
  const k = await ensureActiveKey(env.DB);
  const t = await signSession({ privateJwk: k.privateJwk, kid: k.kid, claims: { sub, email, role: "member" } });
  return `popory_session=${t}`;
}

async function serviceToken(area = "content-worker") {
  const k = await ensureActiveKey(env.DB);
  return signAreaToken({ privateJwk: k.privateJwk, kid: k.kid, claims: { sub: "services-content", email: "svc@e.com", area, aud: "popory-portal" } });
}

async function post(ck: string, body: unknown) {
  return SELF.fetch("https://e.com/api/content/schedules", {
    method: "POST", headers: { cookie: ck, "content-type": "application/json" }, body: JSON.stringify(body),
  });
}

async function list(ck: string, month: string, cat = "c1") {
  const res = await SELF.fetch(`https://e.com/api/content/schedules?category_id=${cat}&month=${month}`, { headers: { cookie: ck } });
  return res;
}

beforeEach(async () => {
  await env.DB.exec("DELETE FROM content_schedules");
  await env.DB.exec("DELETE FROM content_recommendations");
  await env.DB.exec("DELETE FROM content_jobs");
  await env.DB.exec("DELETE FROM content_topics");
  await env.DB.exec("DELETE FROM content_categories");
  await env.DB.prepare("INSERT OR IGNORE INTO users (sub, email, role, created_at) VALUES ('u1','u1@e.com','member',1)").run();
  await env.DB.prepare("INSERT OR IGNORE INTO users (sub, email, role, created_at) VALUES ('u2','u2@e.com','member',1)").run();
  await env.DB.prepare("INSERT INTO content_categories (id,owner_sub,name,slug,sort_order,created_at,updated_at) VALUES ('c1','u1','책','book',0,1,1)").run();
  await env.DB.prepare("INSERT INTO content_categories (id,owner_sub,name,slug,sort_order,created_at,updated_at) VALUES ('c2','u2','남의책','book',0,1,1)").run();
});

describe("POST /api/content/schedules", () => {
  it("생성 후 해당 월 조회에만 나온다 — 날짜순, platforms 배열", async () => {
    const ck = await userCookie();
    expect((await post(ck, { category_id: "c1", scheduled_date: "2026-12-20", title: "원씽", platforms: ["youtube", "shorts", "youtube"] })).status).toBe(201);
    expect((await post(ck, { category_id: "c1", scheduled_date: "2026-12-03", title: "사피엔스" })).status).toBe(201);
    expect((await post(ck, { category_id: "c1", scheduled_date: "2027-01-02", title: "다음달" })).status).toBe(201);

    const res = await list(ck, "2026-12");
    expect(res.status).toBe(200);
    const { schedules } = await res.json<{ schedules: { title: string; platforms: string[]; status: string }[] }>();
    expect(schedules.map((s) => s.title)).toEqual(["사피엔스", "원씽"]);
    expect(schedules[1]!.platforms).toEqual(["youtube", "shorts"]);
    expect(schedules[0]!.status).toBe("planned");
  });

  it("없는 날짜·잘못된 유형은 400", async () => {
    const ck = await userCookie();
    expect((await post(ck, { category_id: "c1", scheduled_date: "2026-02-31", title: "x" })).status).toBe(400);
    expect((await post(ck, { category_id: "c1", scheduled_date: "2026-12-01", title: "x", platforms: ["tiktok"] })).status).toBe(400);
    expect((await post(ck, { category_id: "c1", scheduled_date: "2026-12-01", title: "  " })).status).toBe(400);
  });

  it("남의 카테고리에는 예약할 수 없다", async () => {
    const ck = await userCookie();
    expect((await post(ck, { category_id: "c2", scheduled_date: "2026-12-01", title: "x" })).status).toBe(404);
  });

  it("미인증 401", async () => {
    const res = await SELF.fetch("https://e.com/api/content/schedules", {
      method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ category_id: "c1", scheduled_date: "2026-12-01", title: "x" }),
    });
    expect(res.status).toBe(401);
  });
});

describe("GET /api/content/schedules", () => {
  it("month 형식이 틀리면 400", async () => {
    const ck = await userCookie();
    expect((await list(ck, "2026-13")).status).toBe(400);
    expect((await list(ck, "202612")).status).toBe(400);
  });

  it("다른 계정의 예약은 보이지 않는다", async () => {
    const ck2 = await userCookie("u2", "u2@e.com");
    await post(ck2, { category_id: "c2", scheduled_date: "2026-12-05", title: "남의것" });
    const ck = await userCookie();
    const { schedules } = await (await list(ck, "2026-12", "c2")).json<{ schedules: unknown[] }>();
    expect(schedules).toEqual([]);
  });
});

describe("PATCH/DELETE /api/content/schedules/:id", () => {
  it("날짜 이동·생성 연결·삭제", async () => {
    const ck = await userCookie();
    const { id } = await (await post(ck, { category_id: "c1", scheduled_date: "2026-12-10", title: "원씽" })).json<{ id: string }>();

    const p = await SELF.fetch(`https://e.com/api/content/schedules/${id}`, {
      method: "PATCH", headers: { cookie: ck, "content-type": "application/json" },
      body: JSON.stringify({ scheduled_date: "2027-01-04", status: "created", topic_id: "t1" }),
    });
    expect(p.status).toBe(204);
    const row = await env.DB.prepare("SELECT scheduled_date, status, topic_id FROM content_schedules WHERE id=?").bind(id).first();
    expect(row).toEqual({ scheduled_date: "2027-01-04", status: "created", topic_id: "t1" });

    // 다른 계정은 수정·삭제 불가
    const ck2 = await userCookie("u2", "u2@e.com");
    const p2 = await SELF.fetch(`https://e.com/api/content/schedules/${id}`, {
      method: "PATCH", headers: { cookie: ck2, "content-type": "application/json" }, body: JSON.stringify({ title: "탈취" }),
    });
    expect(p2.status).toBe(404);
    expect((await SELF.fetch(`https://e.com/api/content/schedules/${id}`, { method: "DELETE", headers: { cookie: ck2 } })).status).toBe(404);

    expect((await SELF.fetch(`https://e.com/api/content/schedules/${id}`, { method: "DELETE", headers: { cookie: ck } })).status).toBe(204);
    expect(await env.DB.prepare("SELECT id FROM content_schedules WHERE id=?").bind(id).first()).toBeNull();
  });
});

describe("중복 방지", () => {
  it("이미 예약했거나 등록한 주제는 다시 예약할 수 없다(표기 변형 포함)", async () => {
    const ck = await userCookie();
    expect((await post(ck, { category_id: "c1", scheduled_date: "2026-12-10", title: "부의 추월차선 - 엠제이 드마코" })).status).toBe(201);
    expect((await post(ck, { category_id: "c1", scheduled_date: "2027-01-10", title: "부의 추월 차선" })).status).toBe(409);

    await env.DB.prepare("INSERT INTO content_topics (id, owner_sub, topic, created_at) VALUES ('t1','u1','원씽 - 게리 켈러',1)").run();
    expect((await post(ck, { category_id: "c1", scheduled_date: "2026-12-11", title: "원씽" })).status).toBe(409);
  });

  it("건너뛴 예약의 주제는 다시 예약할 수 있고, 되돌리기는 중복이면 막는다", async () => {
    const ck = await userCookie();
    const { id } = await (await post(ck, { category_id: "c1", scheduled_date: "2026-12-10", title: "데미안" })).json<{ id: string }>();
    const patch = (body: unknown) => SELF.fetch(`https://e.com/api/content/schedules/${id}`, {
      method: "PATCH", headers: { cookie: ck, "content-type": "application/json" }, body: JSON.stringify(body),
    });
    expect((await patch({ status: "skipped" })).status).toBe(204);
    expect((await post(ck, { category_id: "c1", scheduled_date: "2026-12-20", title: "데미안" })).status).toBe(201);
    expect((await patch({ status: "planned" })).status).toBe(409);
  });

  it("후보 목록은 예약·등록된 추천을 뺀다", async () => {
    const ck = await userCookie();
    await env.DB.exec("DELETE FROM content_recommendations");
    for (const [rid, t] of [["r1", "사피엔스"], ["r2", "원씽"], ["r3", "데미안"]] as const) {
      await env.DB.prepare("INSERT INTO content_recommendations (id,owner_sub,title,recommender,status,created_at,updated_at,category_id) VALUES (?,?,?,'대공','pending',1,1,'c1')").bind(rid, "u1", t).run();
    }
    await post(ck, { category_id: "c1", scheduled_date: "2026-12-10", title: "사피엔스 - 유발 하라리" });
    await env.DB.prepare("INSERT INTO content_topics (id, owner_sub, topic, created_at) VALUES ('t2','u1','원씽',1)").run();
    const res = await SELF.fetch("https://e.com/api/content/schedules/candidates?category_id=c1", { headers: { cookie: ck } });
    const { candidates } = await res.json<{ candidates: { title: string }[] }>();
    expect(candidates.map((r) => r.title)).toEqual(["데미안"]);
  });
});

// 매일 책 리뷰 자동 생성 루틴(services/content auto_create)이 예약을 따르게 하는 서비스 경로.
describe("매일 루틴용 서비스 경로", () => {
  it("service-due 는 그날의 planned 예약만, 카테고리 slug 로 거른다", async () => {
    const ck = await userCookie();
    await post(ck, { category_id: "c1", scheduled_date: "2026-12-16", title: "레버리지 - 롭 무어", platforms: ["naver-blog", "youtube"] });
    await post(ck, { category_id: "c1", scheduled_date: "2026-12-17", title: "하마터면 열심히 살 뻔했다 - 하완" });
    const tok = await serviceToken();
    const res = await SELF.fetch("https://e.com/api/content/schedules/service-due?owner_sub=u1&category_slug=book&date=2026-12-16", { headers: { authorization: `Bearer ${tok}` } });
    expect(res.status).toBe(200);
    const { schedules } = await res.json<{ schedules: { title: string; platforms: string[] }[] }>();
    expect(schedules).toEqual([expect.objectContaining({ title: "레버리지 - 롭 무어", platforms: ["naver-blog", "youtube"] })]);

    const other = await SELF.fetch("https://e.com/api/content/schedules/service-due?owner_sub=u1&category_slug=nope&date=2026-12-16", { headers: { authorization: `Bearer ${tok}` } });
    expect((await other.json<{ schedules: unknown[] }>()).schedules).toEqual([]);

    const wrongArea = await SELF.fetch("https://e.com/api/content/schedules/service-due?owner_sub=u1&category_slug=book&date=2026-12-16", { headers: { authorization: `Bearer ${await serviceToken("content-recommend")}` } });
    expect(wrongArea.status).toBe(403);
    expect((await SELF.fetch("https://e.com/api/content/schedules/service-due?owner_sub=u1&category_slug=book&date=2026-12-16")).status).toBe(401);
  });

  it("service-create 에 schedule_id 를 주면 예약이 created 로 연결되고 같은 추천은 used 가 된다", async () => {
    const ck = await userCookie();
    const { id } = await (await post(ck, { category_id: "c1", scheduled_date: "2026-12-16", title: "레버리지 - 롭 무어" })).json<{ id: string }>();
    await env.DB.prepare("INSERT INTO content_recommendations (id,owner_sub,title,author,recommender,status,created_at,updated_at,category_id) VALUES ('r1','u1','레버리지','롭 무어','시스템','pending',1,1,'c1')").run();
    const res = await SELF.fetch("https://e.com/api/content/topics/service-create", {
      method: "POST", headers: { authorization: `Bearer ${await serviceToken()}`, "content-type": "application/json" },
      body: JSON.stringify({ owner_sub: "u1", topic: "레버리지 - 롭 무어", author: "롭 무어", category_slug: "book", platforms: [{ platform: "naver-blog" }], schedule_id: id }),
    });
    expect(res.status).toBe(201);
    const { topic_id } = await res.json<{ topic_id: string }>();
    expect(await env.DB.prepare("SELECT status, topic_id FROM content_schedules WHERE id=?").bind(id).first()).toEqual({ status: "created", topic_id });
    expect(await env.DB.prepare("SELECT status FROM content_recommendations WHERE id='r1'").first()).toEqual({ status: "used" });
  });

  it("recommendations/service 는 다른 날로 예약해 둔 주제를 빼고 준다", async () => {
    const ck = await userCookie();
    for (const [rid, t, a] of [["r1", "사색", "이문열"], ["r2", "레버리지", "롭 무어"], ["r3", "데미안", null]] as const) {
      await env.DB.prepare("INSERT INTO content_recommendations (id,owner_sub,title,author,recommender,status,created_at,updated_at,category_id) VALUES (?,?,?,?,'시스템','pending',?,1,'c1')").bind(rid, "u1", t, a, rid === "r1" ? 1 : rid === "r2" ? 2 : 3).run();
    }
    await post(ck, { category_id: "c1", scheduled_date: "2026-12-16", title: "레버리지 - 롭 무어" });
    const res = await SELF.fetch("https://e.com/api/content/recommendations/service?owner_sub=u1", { headers: { authorization: `Bearer ${await serviceToken()}` } });
    const { recommendations } = await res.json<{ recommendations: { title: string }[] }>();
    expect(recommendations.map((r) => r.title)).toEqual(["사색", "데미안"]);
  });
});
