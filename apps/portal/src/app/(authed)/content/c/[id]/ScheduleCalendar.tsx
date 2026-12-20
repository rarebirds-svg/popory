'use client';
// [예약 컨텐츠] 탭 — 카테고리별로 한 달치 컨텐츠 계획을 달력에 잡아 둔다.
// 날짜를 누르고 주제(직접 입력 또는 추천 목록에서 클릭)·유형을 골라 예약하고, 그날이 되면 '만들기'로 새 콘텐츠 폼을 미리 채워 연다.
// 폼에서 생성을 요청하면 그 예약은 '생성됨'으로 바뀌고 만들어진 주제로 이어진다.
import { useMemo, useState } from "react";
import Link from "next/link";
import { API_BASE } from "@/lib/env";

export interface ScheduleRow {
  id: string;
  scheduled_date: string; // YYYY-MM-DD (KST)
  title: string;
  platforms: string[];
  note: string | null;
  status: "planned" | "created" | "skipped";
  topic_id: string | null;
}

const PLATFORMS: { key: string; label: string; desc: string }[] = [
  { key: "naver-blog", label: "블로그", desc: "네이버 블로그 글" },
  { key: "youtube", label: "유튜브", desc: "롱폼 영상" },
  { key: "shorts", label: "쇼츠", desc: "유튜브·인스타·페이스북" },
  { key: "instagram-image", label: "카드뉴스", desc: "인스타 캐러셀" },
  { key: "youtube-post", label: "유튜브 게시물", desc: "오늘의 한 문장" },
];
const PLATFORM_LABEL = Object.fromEntries(PLATFORMS.map((p) => [p.key, p.label]));
const DEFAULT_PLATFORMS = ["naver-blog", "youtube", "shorts"];
const WEEKDAYS = ["일", "월", "화", "수", "목", "금", "토"];
const INPUT = "rounded-md border border-popory-border bg-popory-card px-2 py-1 text-sm text-popory-fg";

function shiftMonth(month: string, delta: number): string {
  const [y, m] = month.split("-").map(Number) as [number, number];
  const d = new Date(Date.UTC(y, m - 1 + delta, 1));
  return `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, "0")}`;
}

function dayLabel(date: string): string {
  const [y, m, d] = date.split("-").map(Number) as [number, number, number];
  const wd = new Date(Date.UTC(y, m - 1, d)).getUTCDay();
  return `${m}월 ${d}일 (${WEEKDAYS[wd]})`;
}

export function ScheduleCalendar({ categoryId, initialMonth, initialSchedules, today, suggestions: initialSuggestions }: {
  categoryId: string;
  initialMonth: string;
  initialSchedules: ScheduleRow[];
  today: string;
  suggestions: { title: string; author: string | null }[];
}) {
  const [month, setMonth] = useState(initialMonth);
  const [schedules, setSchedules] = useState<ScheduleRow[]>(initialSchedules);
  const [selected, setSelected] = useState<string>(today.startsWith(initialMonth) ? today : `${initialMonth}-01`);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const [title, setTitle] = useState("");
  const [platforms, setPlatforms] = useState<string[]>(DEFAULT_PLATFORMS);
  const [note, setNote] = useState("");
  const [query, setQuery] = useState("");
  // 이미 예약했거나 등록한 주제는 서버가 빼고 준다. 예약·삭제·건너뜀 뒤에는 다시 받아 맞춘다.
  const [suggestions, setSuggestions] = useState(initialSuggestions);

  const [editingId, setEditingId] = useState<string | null>(null);
  const [editTitle, setEditTitle] = useState("");
  const [editDate, setEditDate] = useState("");

  const byDate = useMemo(() => {
    const map = new Map<string, ScheduleRow[]>();
    for (const s of schedules) {
      const list = map.get(s.scheduled_date) ?? [];
      list.push(s);
      map.set(s.scheduled_date, list);
    }
    return map;
  }, [schedules]);

  const filteredSuggestions = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return suggestions;
    return suggestions.filter((r) => r.title.toLowerCase().includes(q) || (r.author ?? "").toLowerCase().includes(q));
  }, [suggestions, query]);

  const cells = useMemo(() => {
    const [y, m] = month.split("-").map(Number) as [number, number];
    const first = new Date(Date.UTC(y, m - 1, 1)).getUTCDay();
    const days = new Date(Date.UTC(y, m, 0)).getUTCDate();
    const out: (string | null)[] = Array.from({ length: first }, () => null);
    for (let d = 1; d <= days; d++) out.push(`${month}-${String(d).padStart(2, "0")}`);
    while (out.length % 7 !== 0) out.push(null);
    return out;
  }, [month]);

  async function loadCandidates() {
    try {
      const res = await fetch(`${API_BASE}/api/content/schedules/candidates?category_id=${encodeURIComponent(categoryId)}`, { credentials: "include" });
      if (res.ok) setSuggestions(((await res.json()) as { candidates: { title: string; author: string | null }[] }).candidates);
    } catch { /* 목록 갱신 실패는 무시 — 서버가 중복 예약은 막는다 */ }
  }

  async function load(target: string) {
    setLoading(true);
    setErr(null);
    try {
      const res = await fetch(`${API_BASE}/api/content/schedules?category_id=${encodeURIComponent(categoryId)}&month=${target}`, { credentials: "include" });
      if (!res.ok) { setErr(`예약을 불러오지 못했습니다 (${res.status})`); return; }
      const { schedules: rows } = (await res.json()) as { schedules: ScheduleRow[] };
      setSchedules(rows);
    } catch {
      setErr("네트워크 연결을 확인해 주세요.");
    } finally {
      setLoading(false);
    }
  }

  function goMonth(target: string) {
    setMonth(target);
    setSelected(today.startsWith(target) ? today : `${target}-01`);
    setEditingId(null);
    void load(target);
  }

  async function call(path: string, init: RequestInit): Promise<boolean> {
    setBusy(true);
    setErr(null);
    try {
      const res = await fetch(`${API_BASE}/api/content/schedules${path}`, {
        credentials: "include", headers: { "content-type": "application/json" }, ...init,
      });
      if (res.status === 409) { setErr("이미 예약했거나 등록한 콘텐츠예요. 중복 예약은 할 수 없어요."); return false; }
      if (!res.ok) { setErr(`저장하지 못했습니다 (${res.status})`); return false; }
      return true;
    } catch {
      setErr("네트워크 연결을 확인해 주세요.");
      return false;
    } finally {
      setBusy(false);
    }
  }

  async function add(e: React.FormEvent) {
    e.preventDefault();
    if (!title.trim()) return;
    const ok = await call("", {
      method: "POST",
      body: JSON.stringify({ category_id: categoryId, scheduled_date: selected, title: title.trim(), platforms, note: note.trim() || undefined }),
    });
    if (ok) { setTitle(""); setNote(""); setQuery(""); await Promise.all([load(month), loadCandidates()]); }
  }

  async function patch(id: string, body: object) {
    if (await call(`/${id}`, { method: "PATCH", body: JSON.stringify(body) })) await Promise.all([load(month), loadCandidates()]);
  }

  async function remove(id: string) {
    if (!confirm("이 예약을 삭제할까요?")) return;
    if (await call(`/${id}`, { method: "DELETE" })) await Promise.all([load(month), loadCandidates()]);
  }

  function makeHref(s: ScheduleRow): string {
    const q = new URLSearchParams({ topic: s.title, category: categoryId, schedule: s.id });
    if (s.platforms.length) q.set("platforms", s.platforms.join(","));
    return `/content/new?${q.toString()}`;
  }

  function togglePlatform(key: string) {
    setPlatforms((prev) => (prev.includes(key) ? prev.filter((p) => p !== key) : [...prev, key]));
  }

  const [yy, mm] = month.split("-").map(Number) as [number, number];
  const plannedCount = schedules.filter((s) => s.status === "planned").length;
  const listDates = [...byDate.keys()].sort();

  return (
    <section className="mt-4">
      {/* 월 이동 */}
      <div className="flex items-center gap-3">
        <button onClick={() => goMonth(shiftMonth(month, -1))} disabled={loading} aria-label="이전 달" className="rounded-md border border-popory-border px-2 py-1 text-sm text-popory-muted hover:text-popory-fg">‹</button>
        <h2 className="min-w-[7rem] text-center font-serif text-lg font-semibold text-popory-fg">{yy}년 {mm}월</h2>
        <button onClick={() => goMonth(shiftMonth(month, 1))} disabled={loading} aria-label="다음 달" className="rounded-md border border-popory-border px-2 py-1 text-sm text-popory-muted hover:text-popory-fg">›</button>
        {!today.startsWith(month) && (
          <button onClick={() => goMonth(today.slice(0, 7))} className="text-xs text-popory-accent">이번 달</button>
        )}
        <span className="ml-auto text-xs text-popory-muted">{loading ? "불러오는 중…" : `예정 ${plannedCount}건 · 전체 ${schedules.length}건`}</span>
      </div>

      {/* 달력 */}
      <div className="mt-3 grid grid-cols-7 overflow-hidden rounded-md border border-popory-border text-xs">
        {WEEKDAYS.map((w, i) => (
          <div key={w} className={`border-b border-popory-border bg-popory-card py-1.5 text-center font-medium ${i === 0 ? "text-red-500" : i === 6 ? "text-blue-500" : "text-popory-muted"}`}>{w}</div>
        ))}
        {cells.map((date, i) => {
          if (!date) return <div key={`e${i}`} className="min-h-[4.5rem] border-b border-r border-popory-border bg-popory-card" />;
          const items = byDate.get(date) ?? [];
          const isSel = date === selected;
          const isToday = date === today;
          const wd = i % 7;
          return (
            <button
              key={date}
              onClick={() => { setSelected(date); setEditingId(null); }}
              className={`flex min-h-[4.5rem] flex-col items-start justify-start border-b border-r border-popory-border p-1 text-left transition-colors ${isSel ? "bg-popory-accent-soft" : "hover:bg-popory-card"}`}
            >
              <span className={`inline-flex h-5 w-5 items-center justify-center rounded-full ${isToday ? "bg-popory-accent text-white" : wd === 0 ? "text-red-500" : wd === 6 ? "text-blue-500" : "text-popory-fg"}`}>
                {Number(date.slice(8))}
              </span>
              <span className="mt-0.5 hidden w-full space-y-0.5 sm:block">
                {items.slice(0, 2).map((s) => (
                  <span key={s.id} className={`block truncate rounded-sm px-1 ${s.status === "created" ? "bg-green-100 text-green-800" : s.status === "skipped" ? "text-popory-muted line-through" : "bg-popory-accent-soft text-popory-fg"}`}>{s.title}</span>
                ))}
                {items.length > 2 && <span className="block px-1 text-popory-muted">+{items.length - 2}</span>}
              </span>
              {items.length > 0 && (
                <span className="mt-1 flex gap-0.5 sm:hidden">
                  {items.slice(0, 4).map((s) => (
                    <span key={s.id} className={`h-1.5 w-1.5 rounded-full ${s.status === "created" ? "bg-green-600" : s.status === "skipped" ? "bg-popory-border" : "bg-popory-accent"}`} />
                  ))}
                </span>
              )}
            </button>
          );
        })}
      </div>

      {/* 선택한 날짜에 예약 추가 — ① 주제(직접 입력 또는 추천 목록에서 고르기) ② 만들 유형 ③ 메모 */}
      <form onSubmit={add} className="mt-6 space-y-6 rounded-lg border border-popory-border bg-popory-card p-5">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <h3 className="font-serif text-lg font-semibold text-popory-fg">{dayLabel(selected)} 예약 추가</h3>
          <span className="text-xs text-popory-muted">날짜는 위 달력에서 바꿀 수 있어요</span>
        </div>

        {/* ① 주제 */}
        <div>
          <p className="mb-2 text-sm font-semibold text-popory-fg"><span className="text-popory-accent">1</span> · 주제</p>
          <input
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            maxLength={200}
            placeholder="직접 입력하거나 아래 추천 콘텐츠에서 고르세요"
            className="w-full rounded-md border border-popory-border bg-popory-bg px-3 py-2.5 text-base text-popory-fg"
          />
          {suggestions.length > 0 && (
            <div className="mt-3 rounded-md border border-popory-border bg-popory-bg">
              <div className="flex items-center gap-3 border-b border-popory-border px-3 py-2">
                <span className="text-xs font-semibold text-popory-muted">추천 콘텐츠 {suggestions.length} <span className="font-normal">· 예약·등록한 것은 빠져요</span></span>
                {suggestions.length > 6 && (
                  <input
                    value={query}
                    onChange={(e) => setQuery(e.target.value)}
                    placeholder="제목·저자 검색"
                    className="ml-auto w-40 rounded-md border border-popory-border bg-popory-bg px-2 py-1 text-xs text-popory-fg"
                  />
                )}
              </div>
              <ul className="max-h-80 divide-y divide-popory-border overflow-y-auto">
                {filteredSuggestions.length === 0 && <li className="px-3 py-4 text-sm text-popory-muted">검색 결과가 없습니다.</li>}
                {filteredSuggestions.map((r) => {
                  const value = r.author ? `${r.title} - ${r.author}` : r.title;
                  const picked = title.trim() === value;
                  return (
                    <li key={value}>
                      <button
                        type="button"
                        onClick={() => setTitle(picked ? "" : value)}
                        aria-pressed={picked}
                        className={`flex w-full items-center gap-3 px-3 py-3 text-left transition-colors ${picked ? "bg-popory-accent-soft" : "hover:bg-popory-card"}`}
                      >
                        <span className={`flex h-5 w-5 shrink-0 items-center justify-center rounded-full border text-[11px] ${picked ? "border-popory-accent bg-popory-accent text-white" : "border-popory-border text-transparent"}`}>✓</span>
                        <span className="min-w-0 flex-1">
                          <span className="block truncate text-[15px] font-medium leading-snug text-popory-fg">{r.title}</span>
                          {r.author && <span className="block truncate text-xs text-popory-fg2">{r.author}</span>}
                        </span>
                      </button>
                    </li>
                  );
                })}
              </ul>
            </div>
          )}
        </div>

        {/* ② 만들 컨텐츠 */}
        <div>
          <p className="mb-2 text-sm font-semibold text-popory-fg"><span className="text-popory-accent">2</span> · 만들 콘텐츠 <span className="font-normal text-popory-muted">({platforms.length}개 선택)</span></p>
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
            {PLATFORMS.map((p) => {
              const on = platforms.includes(p.key);
              return (
                <button
                  key={p.key}
                  type="button"
                  onClick={() => togglePlatform(p.key)}
                  aria-pressed={on}
                  className={`flex items-start gap-2 rounded-md border px-3 py-2.5 text-left transition-colors ${on ? "border-popory-accent bg-popory-accent-soft" : "border-popory-border bg-popory-bg hover:border-popory-muted"}`}
                >
                  <span className={`mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded-sm border text-[10px] ${on ? "border-popory-accent bg-popory-accent text-white" : "border-popory-border text-transparent"}`}>✓</span>
                  <span>
                    <span className="block text-sm font-medium text-popory-fg">{p.label}</span>
                    <span className="block text-[11px] leading-tight text-popory-muted">{p.desc}</span>
                  </span>
                </button>
              );
            })}
          </div>
        </div>

        {/* ③ 메모 */}
        <div>
          <p className="mb-2 text-sm font-semibold text-popory-fg"><span className="text-popory-accent">3</span> · 메모 <span className="font-normal text-popory-muted">(선택)</span></p>
          <input value={note} onChange={(e) => setNote(e.target.value)} maxLength={2000} placeholder="예. 연말 특집으로" className="w-full rounded-md border border-popory-border bg-popory-bg px-3 py-2 text-sm text-popory-fg" />
        </div>

        {err && <p className="rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">{err}</p>}
        <button
          type="submit"
          disabled={busy || !title.trim() || platforms.length === 0}
          className="w-full rounded-md bg-popory-accent px-4 py-3 text-sm font-semibold text-white hover:opacity-90 disabled:opacity-40"
        >
          {!title.trim() ? "주제를 입력하거나 골라 주세요" : platforms.length === 0 ? "만들 콘텐츠를 하나 이상 골라 주세요" : `${dayLabel(selected)}에 예약하기`}
        </button>
      </form>

      {/* 이 달의 예약 목록 */}
      {err && <p className="mt-4 text-sm text-red-600">{err}</p>}
      {listDates.length === 0 ? (
        <p className="mt-5 text-sm text-popory-muted">이 달에 예약된 콘텐츠가 없습니다. 달력에서 날짜를 골라 추가해 보세요.</p>
      ) : (
        <ul className="mt-5 space-y-4">
          {listDates.map((date) => (
            <li key={date}>
              <button onClick={() => setSelected(date)} className={`text-xs font-semibold ${date === today ? "text-popory-accent" : "text-popory-muted"}`}>
                {dayLabel(date)}{date === today && " · 오늘"}
              </button>
              <ul className="mt-1 divide-y divide-popory-border">
                {(byDate.get(date) ?? []).map((s) => (
                  <li key={s.id} className="flex flex-wrap items-center gap-2 py-2">
                    {editingId === s.id ? (
                      <>
                        <input type="date" value={editDate} onChange={(e) => setEditDate(e.target.value)} className={INPUT} />
                        <input value={editTitle} onChange={(e) => setEditTitle(e.target.value)} maxLength={200} className={`${INPUT} min-w-0 flex-1`} />
                        <button
                          onClick={() => { void patch(s.id, { title: editTitle, scheduled_date: editDate }).then(() => setEditingId(null)); }}
                          disabled={busy || !editTitle.trim() || !editDate}
                          className="text-xs text-popory-accent"
                        >저장</button>
                        <button onClick={() => setEditingId(null)} className="text-xs text-popory-muted">취소</button>
                      </>
                    ) : (
                      <>
                        <span className={`min-w-0 basis-full truncate text-sm sm:basis-auto sm:flex-1 ${s.status === "skipped" ? "text-popory-muted line-through" : "text-popory-fg"}`}>
                          {s.title}
                          {s.note && <span className="text-popory-muted"> · {s.note}</span>}
                        </span>
                        <span className="flex shrink-0 flex-wrap gap-1">
                          {s.platforms.map((p) => (
                            <span key={p} className="rounded-full border border-popory-border px-1.5 text-[11px] text-popory-muted">{PLATFORM_LABEL[p] ?? p}</span>
                          ))}
                        </span>
                        <span className="ml-auto flex shrink-0 items-center gap-2 text-xs">
                          {s.status === "planned" && (
                            <>
                              <Link href={makeHref(s)} className="font-medium text-popory-accent">만들기</Link>
                              <button onClick={() => { setEditingId(s.id); setEditTitle(s.title); setEditDate(s.scheduled_date); }} className="text-popory-muted hover:text-popory-fg">수정</button>
                              <button onClick={() => patch(s.id, { status: "skipped" })} disabled={busy} className="text-popory-muted hover:text-popory-fg">건너뜀</button>
                            </>
                          )}
                          {s.status === "created" && (
                            s.topic_id
                              ? <Link href={`/content/topics/${s.topic_id}`} className="text-green-700">생성됨 →</Link>
                              : <span className="text-green-700">생성됨</span>
                          )}
                          {s.status === "skipped" && (
                            <button onClick={() => patch(s.id, { status: "planned" })} disabled={busy} className="text-popory-muted hover:text-popory-fg">되돌리기</button>
                          )}
                          <button onClick={() => remove(s.id)} disabled={busy} className="text-red-600">삭제</button>
                        </span>
                      </>
                    )}
                  </li>
                ))}
              </ul>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
