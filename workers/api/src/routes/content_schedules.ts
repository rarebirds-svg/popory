// 예약 컨텐츠 API — 카테고리별 월간 컨텐츠 계획(날짜·제목·만들 유형) 세션 CRUD.
// 실제 생성은 사용자가 '만들기'로 /content/new 를 거쳐 요청하고, 그때 topic_id 를 연결해 created 로 바꾼다.
import { Hono } from "hono";
import type { Env } from "../types";
import { requireAuth, type AppVars } from "../middleware/session";
import type { ServiceVars } from "../middleware/service_auth";
import { ScheduleCreateSchema, SchedulePatchSchema } from "@popory/types";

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

  app.post("/api/content/schedules", async (c) => {
    const denied = requireAuth(c); if (denied) return denied;
    const u = c.get("user")!;
    const parsed = ScheduleCreateSchema.safeParse(await c.req.json().catch(() => ({})));
    if (!parsed.success) return c.text("bad request", 400);
    const d = parsed.data;
    const cat = await c.env.DB.prepare("SELECT id FROM content_categories WHERE id=? AND owner_sub=?").bind(d.category_id, u.sub).first();
    if (!cat) return c.text("category not found", 404);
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
