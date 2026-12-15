// 예약 컨텐츠(월별 계획) 생성/수정 페이로드의 zod 스키마.
import { z } from "zod";

export const SCHEDULE_PLATFORMS = ["naver-blog", "youtube", "shorts", "instagram-image", "youtube-post"] as const;
export const SchedulePlatformSchema = z.enum(SCHEDULE_PLATFORMS);

// 'YYYY-MM-DD' — 월·일 범위까지 확인한다(2026-02-31 같은 날짜는 거부).
export const ScheduleDateSchema = z.string().regex(/^\d{4}-\d{2}-\d{2}$/).refine((s) => {
  const [y, m, d] = s.split("-").map(Number) as [number, number, number];
  const dt = new Date(Date.UTC(y, m - 1, d));
  return dt.getUTCFullYear() === y && dt.getUTCMonth() === m - 1 && dt.getUTCDate() === d;
}, "invalid date");

export const ScheduleCreateSchema = z.object({
  category_id: z.string().min(1).max(64),
  scheduled_date: ScheduleDateSchema,
  title: z.string().trim().min(1).max(200),
  platforms: z.array(SchedulePlatformSchema).max(5).optional(),
  note: z.string().max(2000).optional(),
});
export type ScheduleCreate = z.infer<typeof ScheduleCreateSchema>;

export const SchedulePatchSchema = z.object({
  scheduled_date: ScheduleDateSchema.optional(),
  title: z.string().trim().min(1).max(200).optional(),
  platforms: z.array(SchedulePlatformSchema).max(5).optional(),
  note: z.string().max(2000).nullable().optional(),
  status: z.enum(["planned", "created", "skipped"]).optional(),
  topic_id: z.string().max(64).nullable().optional(),
});
export type SchedulePatch = z.infer<typeof SchedulePatchSchema>;
