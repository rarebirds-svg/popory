// 컨텐츠 작업 큐 라우트 — 사용자 생성·조회·편집 + 로컬 워커 claim·result.
import { Hono } from "hono";
import type { Env } from "../types";
import { ContentJobCreateSchema, ContentJobEditSchema, ContentJobResultSchema, JobServiceCreateSchema } from "@popory/types";
import { requireAuth, type AppVars } from "../middleware/session";
import { requireService, type ServiceVars } from "../middleware/service_auth";
import { sweepStalledPublishes } from "./content_publish";
import { verifyAreaToken } from "@popory/auth";
import { loadJwks } from "../db/signing_keys";
import { deleteContentJob } from "../db/content_delete";
import { zodDetail } from "../lib/zod_error";
import { loadPublishSettings, publishTargetFor } from "./content_publish";
import { z } from "zod";

function ulid(): string {
  return crypto.randomUUID().replace(/-/g, "");
}

const WORKER_AREA = "content-worker";
// R2 조각 업로드의 조각 수 상한(R2 규칙).
const MAX_VIDEO_PARTS = 10000;
const CompleteVideoBody = z.object({
  parts: z.array(z.object({ part_number: z.number().int().min(1).max(MAX_VIDEO_PARTS), etag: z.string().min(1).max(200) }))
    .min(1).max(MAX_VIDEO_PARTS),
  // 영상 전체 크기(바이트). 끝내기 요청의 답이 유실돼 워커가 다시 보냈을 때, 이미 합쳐졌는지 확인하는 데 쓴다.
  size: z.number().int().positive().optional(),
});
// 끝내기 재요청을 '이미 끝남' 으로 인정하는 시간. 업로드 ID 는 합치면 사라지므로 재요청은 R2 에서 실패한다.
const COMPLETE_REPLAY_WINDOW_MS = 10 * 60 * 1000;

// R2 조각 업로드 오류를 워커가 구분할 수 있는 상태로 바꾼다. '그런 업로드·조각이 없다' 는 다시 보내도 같으므로
// 409, 그 밖(R2 일시 오류)은 503 — 워커가 그 조각만 다시 보낸다. 전부 409 로 답하면 일시 오류 한 번에 긴 렌더가
// 통째로 실패한다. R2 오류 코드: 10024 NoSuchUpload · 10025/10048 InvalidPart · 10011 EntityTooSmall.
export function multipartErrorStatus(e: unknown): 409 | 503 {
  const msg = String((e as { message?: unknown } | null)?.message ?? e);
  return /\b(10024|10025|10048|10011)\b|NoSuchUpload|InvalidPart|EntityTooSmall|does not exist|could not be found|same size|smaller than/i.test(msg)
    ? 409 : 503;
}
// running 리스: 이 시간 넘게 갱신 안 된 running 잡은 워커 중단/재시작으로 고아가 된 것으로 보고
// queued 로 회수한다. 단일 워커라 회수 시점엔 렌더 중이 아니지만, 최장 렌더(16장면 ~60분)를
// 넘는 90분으로 잡아 정상 진행 중인 잡을 오인 회수하지 않게 한다.
const RUNNING_LEASE_SECONDS = 90 * 60;

// 리스 초과 running 잡을 queued 로 되돌린다. 회수한 건수를 돌려준다.
//
// **claim 안에만 두면 안 된다.** 워커는 claude 사용량 한도 쿨다운 중에 생성 claim 자체를 건너뛰는데,
// 한도에 걸린 잡은 바로 그 경로에서 running 으로 남겨 리스 회수를 기다린다. 회수가 claim 안에만 있으면
// "회수를 기다리는 잡"과 "회수를 돌리는 코드"가 같은 스위치에 묶여 서로를 막는다 — 2026-09-14 에 잡
// 3건이 4시간 동안 '생성 중' 으로 굳었다. 그래서 워커가 매 사이클 따로 부를 수 있게 떼어 둔다.
export async function sweepStalledJobs(env: Env, now: number): Promise<number> {
  const r = await env.DB.prepare(
    "UPDATE content_jobs SET status='queued' WHERE status='running' AND updated_at < ?",
  ).bind(now - RUNNING_LEASE_SECONDS).run();
  return r.meta.changes ?? 0;
}

type Vars = AppVars & ServiceVars;

type ContentJobRow = {
  id: string; owner_sub: string; topic: string; platform: string; status: string;
  style_profile_id: string | null; params_json: string | null; draft_r2_key: string | null;
  meta_json: string | null; error: string | null; created_at: number; updated_at: number;
};

function isRerender(paramsJson: string | null | undefined): boolean {
  if (!paramsJson) return false;
  try {
    return (JSON.parse(paramsJson) as { rerender?: unknown }).rerender === true;
  } catch {
    return false;
  }
}

export function mountContentJobs(app: Hono<{ Bindings: Env; Variables: Vars }>) {
  app.post("/api/content/jobs", async (c) => {
    const unauth = requireAuth(c); if (unauth) return unauth;
    const u = c.get("user")!;
    const parsed = ContentJobCreateSchema.safeParse(await c.req.json().catch(() => ({})));
    if (!parsed.success) return c.text(zodDetail(parsed.error), 400);
    if (parsed.data.style_profile_id) {
      const sp = await c.env.DB.prepare(
        "SELECT id FROM style_profiles WHERE id=? AND owner_sub=?",
      ).bind(parsed.data.style_profile_id, u.sub).first();
      if (!sp) return c.text("style profile not found", 404);
    }
    const id = ulid();
    const now = Math.floor(Date.now() / 1000);
    const paramsJson = parsed.data.options ? JSON.stringify(parsed.data.options) : null;
    await c.env.DB.prepare(
      `INSERT INTO content_jobs (id, owner_sub, topic, platform, status, style_profile_id, params_json, created_at, updated_at, category_id)
       VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?)`,
    ).bind(id, u.sub, parsed.data.topic, parsed.data.platform, parsed.data.style_profile_id ?? null, paramsJson, now, now, parsed.data.category_id ?? null).run();
    for (const s of parsed.data.sources ?? []) {
      await c.env.DB.prepare(
        `INSERT INTO content_sources (id, job_id, kind, url, title, note, added_by, created_at)
         VALUES (?, ?, 'manual', ?, ?, ?, ?, ?)`,
      ).bind(ulid(), id, s.url ?? null, s.title ?? null, s.note ?? null, u.sub, now).run();
    }
    return c.json({ id }, 201);
  });

  app.post("/api/content/jobs/service-create", requireService, async (c) => {
    const parsed = JobServiceCreateSchema.safeParse(await c.req.json().catch(() => ({})));
    if (!parsed.success) return c.text(zodDetail(parsed.error), 400);
    const { owner_sub, topic, platform, options, recommendation_id } = parsed.data;
    const id = ulid();
    const now = Math.floor(Date.now() / 1000);
    const paramsJson = options ? JSON.stringify(options) : null;
    let categoryId: string | null = null;
    if (parsed.data.category_slug) {
      const cat = await c.env.DB.prepare("SELECT id FROM content_categories WHERE owner_sub=? AND slug=?")
        .bind(owner_sub, parsed.data.category_slug).first<{ id: string }>();
      categoryId = cat?.id ?? null;
      if (!categoryId) console.warn(`category_slug not found: ${parsed.data.category_slug} owner=${owner_sub}`);
    }
    await c.env.DB.prepare(
      `INSERT INTO content_jobs (id, owner_sub, topic, platform, status, style_profile_id, params_json, created_at, updated_at, category_id)
       VALUES (?, ?, ?, ?, 'queued', NULL, ?, ?, ?, ?)`,
    ).bind(id, owner_sub, topic, platform, paramsJson, now, now, categoryId).run();
    if (recommendation_id) {
      await c.env.DB.prepare(
        "UPDATE content_recommendations SET status='used', updated_at=? WHERE id=? AND owner_sub=?",
      ).bind(now, recommendation_id, owner_sub).run();
    }
    return c.json({ id }, 201);
  });

  app.get("/api/content/jobs", async (c) => {
    const unauth = requireAuth(c); if (unauth) return unauth;
    const u = c.get("user")!;
    const categoryId = c.req.query("category_id");
    const q = c.req.query("q")?.trim();
    const limit = Math.min(Math.max(1, Math.floor(Number(c.req.query("limit") ?? "20")) || 20), 100);
    const offset = Math.max(0, Math.floor(Number(c.req.query("offset") ?? "0")) || 0);
    const where: string[] = ["owner_sub=?", "topic_id IS NULL"]; const vals: (string | number)[] = [u.sub];
    if (categoryId) { where.push("category_id=?"); vals.push(categoryId); }
    if (q) { where.push("topic LIKE ?"); vals.push(`%${q}%`); }
    const { results } = await c.env.DB.prepare(
      `SELECT id, topic, platform, status, youtube_status, instagram_status, facebook_status, created_at, updated_at FROM content_jobs
       WHERE ${where.join(" AND ")} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?`,
    ).bind(...vals, limit + 1, offset).all();
    const hasMore = results.length > limit;
    const page = hasMore ? results.slice(0, limit) : results;
    return c.json({ jobs: page, has_more: hasMore });
  });

  app.get("/api/content/jobs/:id", async (c) => {
    const unauth = requireAuth(c); if (unauth) return unauth;
    const u = c.get("user")!;
    const row = await c.env.DB.prepare("SELECT * FROM content_jobs WHERE id=?").bind(c.req.param("id")).first<ContentJobRow>();
    if (!row || row.owner_sub !== u.sub) return c.text("not found", 404);
    let draft: string | undefined;
    if (row.draft_r2_key) draft = (await (await c.env.R2.get(row.draft_r2_key))?.text()) ?? undefined;
    const { results: sources } = await c.env.DB.prepare(
      "SELECT id, kind, url, title, note FROM content_sources WHERE job_id=? ORDER BY created_at",
    ).bind(row.id).all();
    const { draft_r2_key: _k, ...rest } = row;
    return c.json({ ...rest, draft, sources });
  });

  app.patch("/api/content/jobs/:id", async (c) => {
    const unauth = requireAuth(c); if (unauth) return unauth;
    const u = c.get("user")!;
    const parsed = ContentJobEditSchema.safeParse(await c.req.json().catch(() => ({})));
    if (!parsed.success) return c.text(zodDetail(parsed.error), 400);
    const row = await c.env.DB.prepare("SELECT * FROM content_jobs WHERE id=?").bind(c.req.param("id")).first<ContentJobRow>();
    if (!row || row.owner_sub !== u.sub) return c.text("not found", 404);
    if (row.status !== "review" && row.status !== "done") return c.text("not editable", 409);
    const now = Math.floor(Date.now() / 1000);
    let draftKey = row.draft_r2_key;
    if (parsed.data.draft !== undefined) {
      draftKey = row.draft_r2_key ?? `content/draft/${row.id}`;
      await c.env.R2.put(draftKey, parsed.data.draft, { httpMetadata: { contentType: "text/html; charset=utf-8" } });
    }
    const newStatus = parsed.data.status === "done" ? "done" : row.status;
    await c.env.DB.prepare("UPDATE content_jobs SET draft_r2_key=?, status=?, updated_at=? WHERE id=?")
      .bind(draftKey, newStatus, now, row.id).run();
    return c.json({ ok: true });
  });

  app.post("/api/content/jobs/:id/retry", async (c) => {
    const unauth = requireAuth(c); if (unauth) return unauth;
    const u = c.get("user")!;
    const row = await c.env.DB.prepare("SELECT id, owner_sub, status FROM content_jobs WHERE id=?")
      .bind(c.req.param("id")).first<{ id: string; owner_sub: string; status: string }>();
    if (!row || row.owner_sub !== u.sub) return c.text("not found", 404);
    if (row.status !== "failed") return c.text("not retryable", 409);
    const now = Math.floor(Date.now() / 1000);
    await c.env.DB.prepare("UPDATE content_jobs SET status='queued', error=NULL, updated_at=? WHERE id=?")
      .bind(now, row.id).run();
    return c.json({ ok: true });
  });

  app.post("/api/content/jobs/:id/start", async (c) => {
    const unauth = requireAuth(c); if (unauth) return unauth;
    const u = c.get("user")!;
    const row = await c.env.DB.prepare("SELECT id, owner_sub, status FROM content_jobs WHERE id=?")
      .bind(c.req.param("id")).first<{ id: string; owner_sub: string; status: string }>();
    if (!row || row.owner_sub !== u.sub) return c.text("not found", 404);
    if (row.status !== "idle") return c.text("not idle", 409);
    const now = Math.floor(Date.now() / 1000);
    await c.env.DB.prepare("UPDATE content_jobs SET status='queued', updated_at=? WHERE id=?")
      .bind(now, row.id).run();
    return c.json({ ok: true });
  });

  app.post("/api/content/jobs/:id/regenerate", async (c) => {
    const unauth = requireAuth(c); if (unauth) return unauth;
    const u = c.get("user")!;
    const row = await c.env.DB.prepare("SELECT id, owner_sub, platform, status FROM content_jobs WHERE id=?")
      .bind(c.req.param("id")).first<{ id: string; owner_sub: string; platform: string; status: string }>();
    if (!row || row.owner_sub !== u.sub) return c.text("not found", 404);
    if (!["youtube", "shorts", "instagram-image"].includes(row.platform)) return c.text("not regeneratable", 409);
    if (row.status !== "review" && row.status !== "failed") return c.text("not regeneratable", 409);
    const now = Math.floor(Date.now() / 1000);
    // 재생성하면 직전 업로드는 옛 영상 기준이므로 업로드 상태도 리셋한다(새 영상 재업로드 가능).
    // '다시 렌더링' 표시가 남아 있으면 워커가 대본을 새로 쓰지 않으므로 지운다.
    await c.env.DB.prepare(
      "UPDATE content_jobs SET status='queued', error=NULL, " +
        "params_json=CASE WHEN params_json IS NULL THEN NULL ELSE json_remove(params_json, '$.rerender') END, " +
        "youtube_status=NULL, youtube_video_id=NULL, youtube_error=NULL, " +
        "instagram_status=NULL, instagram_media_id=NULL, instagram_error=NULL, " +
        "facebook_status=NULL, facebook_video_id=NULL, facebook_error=NULL, " +
        "updated_at=? WHERE id=?",
    ).bind(now, row.id).run();
    return c.json({ ok: true });
  });

  // 대본(과 남아 있는 배경)은 그대로 두고 음성·자막만 다시 입혀 영상을 다시 만든다. 대본은 이미 검토한
  // 것이라 새로 쓰지 않는다 — params_json 의 rerender 표시를 보고 워커가 렌더 경로만 탄다.
  app.post("/api/content/jobs/:id/rerender", async (c) => {
    const unauth = requireAuth(c); if (unauth) return unauth;
    const u = c.get("user")!;
    const row = await c.env.DB.prepare("SELECT id, owner_sub, platform, status, draft_r2_key FROM content_jobs WHERE id=?")
      .bind(c.req.param("id")).first<{ id: string; owner_sub: string; platform: string; status: string; draft_r2_key: string | null }>();
    if (!row || row.owner_sub !== u.sub) return c.text("not found", 404);
    if (!["youtube", "shorts"].includes(row.platform)) return c.text("not rerenderable", 409);
    // failed 도 받는다 — 재렌더가 실패하면 failed 로 남는데, 대본은 멀쩡하니 다시 눌러 볼 수 있어야 한다.
    if (!["review", "done", "failed"].includes(row.status)) return c.text("not rerenderable", 409);
    if (!row.draft_r2_key) return c.text("no script", 409);
    const now = Math.floor(Date.now() / 1000);
    await c.env.DB.prepare(
      "UPDATE content_jobs SET status='queued', error=NULL, " +
        "params_json=json_set(COALESCE(params_json, '{}'), '$.rerender', json('true')), " +
        "youtube_status=NULL, youtube_video_id=NULL, youtube_error=NULL, " +
        "instagram_status=NULL, instagram_media_id=NULL, instagram_error=NULL, " +
        "facebook_status=NULL, facebook_video_id=NULL, facebook_error=NULL, " +
        "updated_at=? WHERE id=?",
    ).bind(now, row.id).run();
    return c.json({ ok: true });
  });

  app.delete("/api/content/jobs/:id", async (c) => {
    const unauth = requireAuth(c); if (unauth) return unauth;
    const u = c.get("user")!;
    const row = await c.env.DB.prepare("SELECT id, owner_sub, draft_r2_key FROM content_jobs WHERE id=?")
      .bind(c.req.param("id")).first<{ id: string; owner_sub: string; draft_r2_key: string | null }>();
    if (!row || row.owner_sub !== u.sub) return c.text("not found", 404);
    await deleteContentJob(c.env, row.id, row.draft_r2_key);
    return c.json({ ok: true });
  });

  // 리스 회수만 하는 엔드포인트. 워커가 **매 사이클 무조건** 부른다 — 사용량 한도 쿨다운으로
  // 생성 claim 을 건너뛰는 동안에도 고아 잡이 제때 큐로 돌아오게 하려는 것이다.
  app.post("/api/content/jobs/sweep", requireService, async (c) => {
    const svc = c.get("service")!;
    if (svc.area !== WORKER_AREA) return c.text("forbidden", 403);
    const now = Math.floor(Date.now() / 1000);
    const requeued = await sweepStalledJobs(c.env, now);
    const publishRequeued = await sweepStalledPublishes(c.env, now);
    return c.json({ requeued, publish_requeued: publishRequeued });
  });

  // 워커가 집었지만 지금은 처리할 수 없는 잡을 즉시 큐로 돌려준다(사용량 한도 등).
  // 리스 만료를 기다리면 최대 90분 동안 화면에 '생성 중' 이라는 거짓말이 남는다.
  app.post("/api/content/jobs/:id/release", requireService, async (c) => {
    const svc = c.get("service")!;
    if (svc.area !== WORKER_AREA) return c.text("forbidden", 403);
    const r = await c.env.DB.prepare(
      "UPDATE content_jobs SET status='queued', updated_at=? WHERE id=? AND status='running'",
    ).bind(Math.floor(Date.now() / 1000), c.req.param("id")).run();
    if (!r.meta.changes) return c.text("conflict", 409);
    return c.json({ ok: true });
  });

  app.post("/api/content/jobs/claim", requireService, async (c) => {
    const svc = c.get("service")!;
    if (svc.area !== WORKER_AREA) return c.text("forbidden", 403);
    const now = Math.floor(Date.now() / 1000);
    // stuck 자동복구: 리스 초과로 running 에 정체된 잡(워커 중단/재시작 추정)을 queued 로 회수.
    await sweepStalledJobs(c.env, now);
    const candidate = await c.env.DB.prepare(
      "SELECT id FROM content_jobs WHERE status='queued' ORDER BY created_at LIMIT 1",
    ).first<{ id: string }>();
    if (!candidate) return c.body(null, 204);
    const claim = await c.env.DB.prepare(
      "UPDATE content_jobs SET status='running', updated_at=? WHERE id=? AND status='queued'",
    ).bind(now, candidate.id).run();
    if (!claim.meta.changes) return c.body(null, 204);
    const job = await c.env.DB.prepare("SELECT * FROM content_jobs WHERE id=?").bind(candidate.id).first<ContentJobRow>();
    const { results: sources } = await c.env.DB.prepare(
      "SELECT kind, url, title, note FROM content_sources WHERE job_id=? ORDER BY created_at",
    ).bind(candidate.id).all();
    let styleSamples: string[] = [];
    if (job!.style_profile_id) {
      const obj = await c.env.R2.get(`content/style/${job!.style_profile_id}/samples.json`);
      if (obj) styleSamples = JSON.parse(await obj.text());
    }
    // 다시 렌더링하는 잡은 대본을 새로 쓰지 않으므로 저장된 대본을 함께 넘긴다.
    let draft: string | null = null;
    if (isRerender(job!.params_json) && job!.draft_r2_key) {
      const obj = await c.env.R2.get(job!.draft_r2_key);
      if (obj) draft = await obj.text();
    }
    return c.json({ job, sources, style_samples: styleSamples, ...(draft !== null ? { draft } : {}) });
  });

  app.patch("/api/content/jobs/:id/result", requireService, async (c) => {
    const svc = c.get("service")!;
    if (svc.area !== WORKER_AREA) return c.text("forbidden", 403);
    const parsed = ContentJobResultSchema.safeParse(await c.req.json().catch(() => ({})));
    if (!parsed.success) return c.text(zodDetail(parsed.error), 400);
    const id = c.req.param("id");
    const row = await c.env.DB.prepare("SELECT id, owner_sub, status, platform, auto_upload, category_id FROM content_jobs WHERE id=?").bind(id).first<{ id: string; owner_sub: string; status: string; platform: string; auto_upload: number; category_id: string | null }>();
    if (!row) return c.text("not found", 404);
    if (row.status !== "running") return c.text("conflict", 409);
    const now = Math.floor(Date.now() / 1000);
    let draftKey: string | null = null;
    if (parsed.data.draft !== undefined) {
      draftKey = `content/draft/${id}`;
      await c.env.R2.put(draftKey, parsed.data.draft, { httpMetadata: { contentType: "text/html; charset=utf-8" } });
    }
    await c.env.DB.prepare(
      "UPDATE content_jobs SET status=?, draft_r2_key=COALESCE(?, draft_r2_key), meta_json=COALESCE(?, meta_json), error=?, updated_at=? WHERE id=?",
    ).bind(parsed.data.status, draftKey, parsed.data.meta ? JSON.stringify(parsed.data.meta) : null, parsed.data.error ?? null, now, id).run();
    // review 전이 시 youtube/shorts 자동 업로드 트리거 — 카테고리에 유튜브 채널 연결된 경우에만 비공개 업로드 요청.
    if (parsed.data.status === "review" && row.auto_upload === 1 && (row.platform === "youtube" || row.platform === "shorts") && row.category_id) {
      const conn = await c.env.DB.prepare("SELECT category_id FROM category_youtube_tokens WHERE category_id=?").bind(row.category_id).first();
      if (conn) {
        await c.env.DB.prepare("UPDATE content_jobs SET youtube_status='requested', youtube_privacy='private', youtube_error=NULL, updated_at=? WHERE id=?").bind(now, id).run();
      }
    }
    // review 전이 시 블로그·커뮤니티 글 비공개 등록 트리거 — 사용자가 발행 설정을 해 두고 자동 발행을
    // 켠 경우에만. 워커가 aside 브라우저 스킬로 등록한다(content_publish.ts).
    if (parsed.data.status === "review" && (row.platform === "naver-blog" || row.platform === "youtube-post")) {
      const s = await loadPublishSettings(c.env, row.owner_sub);
      if (s && s.auto_publish === 1 && publishTargetFor(row.platform, s)) {
        await c.env.DB.prepare("UPDATE content_jobs SET publish_status='requested', publish_error=NULL WHERE id=?").bind(id).run();
      }
    }
    return c.json({ ok: true });
  });

  app.put("/api/content/jobs/:id/video", requireService, async (c) => {
    const svc = c.get("service")!;
    if (svc.area !== WORKER_AREA) return c.text("forbidden", 403);
    const id = c.req.param("id");
    const row = await c.env.DB.prepare("SELECT id FROM content_jobs WHERE id=?").bind(id).first<{ id: string }>();
    if (!row) return c.text("not found", 404);
    const body = await c.req.arrayBuffer();
    await c.env.R2.put(`content/video/${id}.mp4`, body, { httpMetadata: { contentType: "video/mp4" } });
    return c.json({ ok: true });
  });

  // 영상 조각 업로드(R2 multipart). 한 요청 본문은 엣지 한도(100MB)를 넘지 못해 위 PUT 으로는 큰 영상을 올릴 수
  // 없다 — 그 한도에 맞추느라 롱폼을 1.2Mbps 로 눌러 인코딩해 왔다. 워커가 영상을 같은 크기의 조각으로 나눠
  // 올리면 한도가 영상 전체가 아니라 조각 하나에만 걸린다. R2 규칙: 마지막을 뺀 조각은 5MiB 이상이고 크기가 같아야 한다.
  // 끝내지 않은 업로드는 R2 가 7일 뒤 스스로 지운다.
  app.post("/api/content/jobs/:id/video/multipart", requireService, async (c) => {
    const svc = c.get("service")!;
    if (svc.area !== WORKER_AREA) return c.text("forbidden", 403);
    const id = c.req.param("id");
    const row = await c.env.DB.prepare("SELECT id FROM content_jobs WHERE id=?").bind(id).first<{ id: string }>();
    if (!row) return c.text("not found", 404);
    const up = await c.env.R2.createMultipartUpload(`content/video/${id}.mp4`, { httpMetadata: { contentType: "video/mp4" } });
    return c.json({ upload_id: up.uploadId });
  });

  app.put("/api/content/jobs/:id/video/multipart/:uploadId/:part", requireService, async (c) => {
    const svc = c.get("service")!;
    if (svc.area !== WORKER_AREA) return c.text("forbidden", 403);
    const part = Number(c.req.param("part"));
    if (!Number.isInteger(part) || part < 1 || part > MAX_VIDEO_PARTS) return c.text("bad request: part", 400);
    const body = c.req.raw.body;
    if (!body) return c.text("bad request: body", 400);
    const up = c.env.R2.resumeMultipartUpload(`content/video/${c.req.param("id")}.mp4`, c.req.param("uploadId"));
    try {
      // 본문을 메모리에 올리지 않고 그대로 흘려보낸다(조각 하나가 수십 MB 다).
      const done = await up.uploadPart(part, body);
      return c.json({ part_number: done.partNumber, etag: done.etag });
    } catch (e) {
      // 없는 업로드 ID·이미 끝난 업로드는 409(다시 보내도 같다), R2 일시 오류는 503(워커가 이 조각만 다시 보낸다).
      return c.text(`upload part failed: ${String(e).slice(0, 200)}`, multipartErrorStatus(e));
    }
  });

  app.post("/api/content/jobs/:id/video/multipart/:uploadId/complete", requireService, async (c) => {
    const svc = c.get("service")!;
    if (svc.area !== WORKER_AREA) return c.text("forbidden", 403);
    const parsed = CompleteVideoBody.safeParse(await c.req.json().catch(() => null));
    if (!parsed.success) return c.text("bad request: parts", 400);
    const key = `content/video/${c.req.param("id")}.mp4`;
    const up = c.env.R2.resumeMultipartUpload(key, c.req.param("uploadId"));
    try {
      const obj = await up.complete(parsed.data.parts.map((p) => ({ partNumber: p.part_number, etag: p.etag })));
      return c.json({ ok: true, size: obj.size });
    } catch (e) {
      // 첫 요청은 성공했는데 답이 유실돼 워커가 다시 보낸 경우 — 방금 합쳐진 같은 크기의 영상이 있으면 성공으로 답한다.
      // 이게 없으면 영상은 올라갔는데 작업은 실패로 남는다.
      if (parsed.data.size) {
        const head = await c.env.R2.head(key).catch(() => null);
        if (head && head.size === parsed.data.size && Date.now() - head.uploaded.getTime() < COMPLETE_REPLAY_WINDOW_MS) {
          return c.json({ ok: true, size: head.size, replay: true });
        }
      }
      return c.text(`complete failed: ${String(e).slice(0, 200)}`, multipartErrorStatus(e));
    }
  });

  app.delete("/api/content/jobs/:id/video/multipart/:uploadId", requireService, async (c) => {
    const svc = c.get("service")!;
    if (svc.area !== WORKER_AREA) return c.text("forbidden", 403);
    const up = c.env.R2.resumeMultipartUpload(`content/video/${c.req.param("id")}.mp4`, c.req.param("uploadId"));
    // 이미 없으면 그대로 성공 — 정리 요청은 여러 번 와도 된다.
    await up.abort().catch(() => undefined);
    return c.json({ ok: true });
  });

  app.get("/api/content/jobs/:id/video", async (c) => {
    const id = c.req.param("id");
    const u = c.get("user");
    let allowed = false;
    if (u) {
      const row = await c.env.DB.prepare("SELECT owner_sub FROM content_jobs WHERE id=?").bind(id).first<{ owner_sub: string }>();
      allowed = !!row && row.owner_sub === u.sub;
    } else {
      const m = /^Bearer (.+)$/.exec(c.req.header("authorization") ?? "");
      if (m) {
        try {
          const jwks = await loadJwks(c.env.DB);
          const claims = await verifyAreaToken({ token: m[1]!, jwks, expectedAudience: "popory-portal" });
          allowed = claims.area === WORKER_AREA;
        } catch {
          allowed = false;
        }
      }
    }
    if (!allowed) return c.text("not found", 404);
    const obj = await c.env.R2.get(`content/video/${id}.mp4`);
    if (!obj) return c.text("not found", 404);
    // 같은 주소로 영상을 덮어쓰므로(재생성·재렌더) 브라우저가 예전 영상을 재사용하지 않게 한다.
    return new Response(obj.body, { headers: { "content-type": "video/mp4", "cache-control": "private, no-cache" } });
  });

  app.put("/api/content/jobs/:id/thumbnail", requireService, async (c) => {
    const svc = c.get("service")!;
    if (svc.area !== WORKER_AREA) return c.text("forbidden", 403);
    const id = c.req.param("id");
    const row = await c.env.DB.prepare("SELECT id FROM content_jobs WHERE id=?").bind(id).first<{ id: string }>();
    if (!row) return c.text("not found", 404);
    const body = await c.req.arrayBuffer();
    await c.env.R2.put(`content/thumb/${id}.jpg`, body, { httpMetadata: { contentType: "image/jpeg" } });
    return c.body(null, 204);
  });

  app.get("/api/content/jobs/:id/thumbnail", async (c) => {
    const id = c.req.param("id");
    const u = c.get("user");
    let allowed = false;
    if (u) {
      const row = await c.env.DB.prepare("SELECT owner_sub FROM content_jobs WHERE id=?").bind(id).first<{ owner_sub: string }>();
      allowed = !!row && row.owner_sub === u.sub;
    } else {
      const m = /^Bearer (.+)$/.exec(c.req.header("authorization") ?? "");
      if (m) {
        try {
          const jwks = await loadJwks(c.env.DB);
          const claims = await verifyAreaToken({ token: m[1]!, jwks, expectedAudience: "popory-portal" });
          allowed = claims.area === WORKER_AREA;
        } catch {
          allowed = false;
        }
      }
    }
    if (!allowed) return c.text("not found", 404);
    const obj = await c.env.R2.get(`content/thumb/${id}.jpg`);
    if (!obj) return c.text("not found", 404);
    return new Response(obj.body, { headers: { "content-type": "image/jpeg" } });
  });

  const SUB_LANGS = new Set(["ko", "en", "zh", "ja"]);

  app.put("/api/content/jobs/:id/subtitle/:lang", requireService, async (c) => {
    const svc = c.get("service")!;
    if (svc.area !== WORKER_AREA) return c.text("forbidden", 403);
    const id = c.req.param("id");
    const lang = c.req.param("lang");
    if (!SUB_LANGS.has(lang)) return c.text("bad lang", 400);
    const row = await c.env.DB.prepare("SELECT id FROM content_jobs WHERE id=?").bind(id).first<{ id: string }>();
    if (!row) return c.text("not found", 404);
    const body = await c.req.arrayBuffer();
    await c.env.R2.put(`content/subs/${id}/${lang}.srt`, body, { httpMetadata: { contentType: "text/plain; charset=utf-8" } });
    return c.json({ ok: true });
  });

  app.get("/api/content/jobs/:id/subtitle/:lang", requireService, async (c) => {
    const svc = c.get("service")!;
    if (svc.area !== WORKER_AREA) return c.text("forbidden", 403);
    const id = c.req.param("id");
    const lang = c.req.param("lang");
    if (!SUB_LANGS.has(lang)) return c.text("bad lang", 400);
    const obj = await c.env.R2.get(`content/subs/${id}/${lang}.srt`);
    if (!obj) return c.text("not found", 404);
    return new Response(obj.body, { headers: { "content-type": "text/plain; charset=utf-8" } });
  });

  app.put("/api/content/jobs/:id/carousel", requireService, async (c) => {
    const svc = c.get("service")!;
    if (svc.area !== WORKER_AREA) return c.text("forbidden", 403);
    const id = c.req.param("id");
    const row = await c.env.DB.prepare("SELECT id FROM content_jobs WHERE id=?").bind(id).first<{ id: string }>();
    if (!row) return c.text("not found", 404);
    const body = (await c.req.json()) as { images: string[] };
    if (!Array.isArray(body.images) || body.images.length === 0) return c.text("images required", 400);
    for (let n = 0; n < body.images.length; n++) {
      const bytes = Uint8Array.from(atob(body.images[n] ?? ""), (ch) => ch.charCodeAt(0));
      await c.env.R2.put(`content/carousel/${id}/${n}.jpg`, bytes, {
        httpMetadata: { contentType: "image/jpeg" },
      });
    }
    return c.json({ ok: true, count: body.images.length });
  });

  app.get("/api/content/jobs/:id/carousel/:n", async (c) => {
    const unauth = requireAuth(c); if (unauth) return unauth;
    const u = c.get("user")!;
    const id = c.req.param("id");
    const n = c.req.param("n");
    const row = await c.env.DB.prepare("SELECT owner_sub FROM content_jobs WHERE id=?")
      .bind(id).first<{ owner_sub: string }>();
    if (!row || row.owner_sub !== u.sub) return c.text("not found", 404);
    const obj = await c.env.R2.get(`content/carousel/${id}/${n}.jpg`);
    if (!obj) return c.text("not found", 404);
    return new Response(obj.body, { headers: { "content-type": "image/jpeg" } });
  });
}
