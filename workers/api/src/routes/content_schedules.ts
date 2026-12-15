// 예약 컨텐츠 API — 카테고리별 월간 컨텐츠 계획(날짜·제목·만들 유형) 세션 CRUD.
// 실제 생성은 사용자가 '만들기'로 /content/new 를 거쳐 요청하고, 그때 topic_id 를 연결해 created 로 바꾼다.
import { Hono } from "hono";
import type { Env } from "../types";
import { requireAuth, type AppVars } from "../middleware/session";
import { requireService, type ServiceVars } from "../middleware/service_auth";
import { ScheduleCreateSchema, SchedulePatchSchema } from "@popory/types";
import { normTitle } from "./content_recommendations";

type HonoEnv = { Bindings: Env; Variables: AppVars & ServiceVars };

interface ScheduleRow {
  id: string; category_id: string; scheduled_date: string; title: string; platforms: string;
  note: string | null; status: string; topic_id: string | null; created_at: number; updated_at: number;
}

function ulid(): string {
  return crypto.randomUUID().replace(/-/g, "");
}

function parsePlatforms(raw: string): string[] {
  try {
    const v = JSON.parse(raw);
    return Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : [];
  } catch {
    return [];
  }
}

// 이미 다룬 주제의 정규화 키 — 건너뛰지 않은 예약 + 등록된 주제·작업(전 카테고리).
// excludeId 는 PATCH 에서 자기 자신을 빼기 위해 쓴다.
async function takenTitles(db: Env["DB"], ownerSub: string, excludeId: string | null = null): Promise<Set<string>> {
  const [sched, topics] = await Promise.all([
    db.prepare("SELECT title FROM content_schedules WHERE owner_sub=? AND status!='skipped' AND id!=?").bind(ownerSub, excludeId ?? "").all<{ title: string }>(),
    db.prepare("SELECT topic AS title FROM content_topics WHERE owner_sub=? UNION SELECT topic FROM content_jobs WHERE owner_sub=?").bind(ownerSub, ownerSub).all<{ title: string }>(),
  ]);
  const set = new Set<string>();
  for (const r of sched.results) set.add(normTitle(r.title));
  for (const r of topics.results) set.add(normTitle(r.title));
  return set;
}

const COLS = "id, category_id, scheduled_date, title, platforms, note, status, topic_id, created_at, updated_at";

export function mountContentSchedules(app: Hono<HonoEnv>) {
  // ?category_id=&month=YYYY-MM — 그 달의 예약을 날짜순으로.
  app.get("/api/content/schedules", async (c) => {
    const denied = requireAuth(c); if (denied) return denied;
    const u = c.get("user")!;
    const categoryId = c.req.query("category_id");
    const month = c.req.query("month") ?? "";
    if (!categoryId) return c.text("category_id required", 400);
    if (!/^\d{4}-(0[1-9]|1[0-2])$/.test(month)) return c.text("month must be YYYY-MM", 400);
    const { results } = await c.env.DB.prepare(
      `SELECT ${COLS} FROM content_schedules
       WHERE owner_sub=? AND category_id=? AND scheduled_date BETWEEN ? AND ?
       ORDER BY scheduled_date ASC, created_at ASC`,
    ).bind(u.sub, categoryId, `${month}-01`, `${month}-31`).all<ScheduleRow>();
    return c.json({ schedules: results.map((r) => ({ ...r, platforms: parsePlatforms(r.platforms) })) });
  });

  // 예약 화면의 추천 목록 — 이 카테고리의 대기 중 추천에서 이미 예약했거나 등록한 주제를 뺀다.
  app.get("/api/content/schedules/candidates", async (c) => {
    const denied = requireAuth(c); if (denied) return denied;
    const u = c.get("user")!;
    const categoryId = c.req.query("category_id");
    if (!categoryId) return c.text("category_id required", 400);
    const [recs, taken] = await Promise.all([
      c.env.DB.prepare(
        `SELECT id, title, author FROM content_recommendations
         WHERE owner_sub=? AND category_id=? AND status='pending' ORDER BY created_at DESC`,
      ).bind(u.sub, categoryId).all<{ id: string; title: string; author: string | null }>(),
      takenTitles(c.env.DB, u.sub),
    ]);
    const candidates = recs.results.filter((r) => !taken.has(normTitle(r.title)));
    return c.json({ candidates });
  });

  // 매일 자동 생성 루틴(auto_create)이 오늘 예약을 먼저 집도록 — 그날의 planned 예약을 등록순으로.
  app.get("/api/content/schedules/service-due", requireService, async (c) => {
    const svc = c.get("service")!;
    if (svc.area !== "content-worker") return c.text("forbidden", 403);
    const ownerSub = c.req.query("owner_sub");
    const slug = c.req.query("category_slug");
    const date = c.req.query("date") ?? "";
    if (!ownerSub || !slug) return c.text("owner_sub, category_slug required", 400);
    if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) return c.text("date must be YYYY-MM-DD", 400);
    const { results } = await c.env.DB.prepare(
      `SELECT s.id, s.scheduled_date, s.title, s.platforms, s.note
       FROM content_schedules s JOIN content_categories c ON c.id = s.category_id
       WHERE s.owner_sub=? AND c.slug=? AND s.scheduled_date=? AND s.status='planned'
       ORDER BY s.created_at ASC`,
    ).bind(ownerSub, slug, date).all<{ id: string; scheduled_date: string; title: string; platforms: string; note: string | null }>();
    return c.json({ schedules: results.map((r) => ({ ...r, platforms: parsePlatforms(r.platforms) })) });
  });

  app.post("/api/content/schedules", async (c) => {
    const denied = requireAuth(c); if (denied) return denied;
    const u = c.get("user")!;
    const parsed = ScheduleCreateSchema.safeParse(await c.req.json().catch(() => ({})));
    if (!parsed.success) return c.text("bad request", 400);
    const d = parsed.data;
    const cat = await c.env.DB.prepare("SELECT id FROM content_categories WHERE id=? AND owner_sub=?").bind(d.category_id, u.sub).first();
    if (!cat) return c.text("category not found", 404);
    if ((await takenTitles(c.env.DB, u.sub)).has(normTitle(d.title))) return c.text("duplicate", 409);
    const id = ulid();
    const now = Math.floor(Date.now() / 1000);
    await c.env.DB.prepare(
      `INSERT INTO content_schedules (id, owner_sub, category_id, scheduled_date, title, platforms, note, status, created_at, updated_at)
       VALUES (?,?,?,?,?,?,?,'planned',?,?)`,
    ).bind(id, u.sub, d.category_id, d.scheduled_date, d.title, JSON.stringify([...new Set(d.platforms ?? [])]), d.note?.trim() || null, now, now).run();
    return c.json({ id }, 201);
  });

  app.patch("/api/content/schedules/:id", async (c) => {
    const denied = requireAuth(c); if (denied) return denied;
    const u = c.get("user")!;
    const id = c.req.param("id");
    const parsed = SchedulePatchSchema.safeParse(await c.req.json().catch(() => ({})));
    if (!parsed.success) return c.text("bad request", 400);
    const d = parsed.data;
    // 건너뜀 → 예정으로 되돌리거나 제목을 바꿀 때도 중복을 막는다.
    if (d.title !== undefined || d.status === "planned") {
      const row = await c.env.DB.prepare("SELECT title, status FROM content_schedules WHERE id=? AND owner_sub=?").bind(id, u.sub).first<{ title: string; status: string }>();
      if (!row) return c.text("not found", 404);
      const nextTitle = d.title ?? row.title;
      const changing = d.title !== undefined ? normTitle(d.title) !== normTitle(row.title) : row.status === "skipped";
      if (changing && (await takenTitles(c.env.DB, u.sub, id)).has(normTitle(nextTitle))) return c.text("duplicate", 409);
    }
    const sets: string[] = [];
    const vals: (string | number | null)[] = [];
    if (d.scheduled_date !== undefined) { sets.push("scheduled_date=?"); vals.push(d.scheduled_date); }
    if (d.title !== undefined) { sets.push("title=?"); vals.push(d.title); }
    if (d.platforms !== undefined) { sets.push("platforms=?"); vals.push(JSON.stringify([...new Set(d.platforms)])); }
    if (d.note !== undefined) { sets.push("note=?"); vals.push(d.note?.trim() || null); }
    if (d.status !== undefined) { sets.push("status=?"); vals.push(d.status); }
    if (d.topic_id !== undefined) { sets.push("topic_id=?"); vals.push(d.topic_id); }
    if (sets.length === 0) return c.text("nothing to update", 400);
    sets.push("updated_at=?"); vals.push(Math.floor(Date.now() / 1000));
    const res = await c.env.DB.prepare(`UPDATE content_schedules SET ${sets.join(", ")} WHERE id=? AND owner_sub=?`)
      .bind(...vals, id, u.sub).run();
    if (res.meta.changes === 0) return c.text("not found", 404);
    return c.body(null, 204);
  });

  app.delete("/api/content/schedules/:id", async (c) => {
    const denied = requireAuth(c); if (denied) return denied;
    const u = c.get("user")!;
    const res = await c.env.DB.prepare("DELETE FROM content_schedules WHERE id=? AND owner_sub=?").bind(c.req.param("id"), u.sub).run();
    if (res.meta.changes === 0) return c.text("not found", 404);
    return c.body(null, 204);
  });
}
