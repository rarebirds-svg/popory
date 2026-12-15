-- 예약 컨텐츠 — 카테고리별로 "어느 날 어떤 컨텐츠를 만들지"를 월 단위 달력에 잡아 두는 계획표.
-- 날짜는 한국 시간 기준 'YYYY-MM-DD' 문자열로 둔다(월 조회를 문자열 범위로 하고, 시간대 변환을 피한다).
-- status: planned(예정) → created(생성 요청됨, topic_id 연결) | skipped(건너뜀).
CREATE TABLE content_schedules (
  id             TEXT    PRIMARY KEY,
  owner_sub      TEXT    NOT NULL REFERENCES users(sub) ON DELETE CASCADE,
  category_id    TEXT    NOT NULL REFERENCES content_categories(id) ON DELETE CASCADE,
  scheduled_date TEXT    NOT NULL,
  title          TEXT    NOT NULL,
  platforms      TEXT    NOT NULL DEFAULT '[]',
  note           TEXT,
  status         TEXT    NOT NULL DEFAULT 'planned' CHECK (status IN ('planned','created','skipped')),
  topic_id       TEXT,
  created_at     INTEGER NOT NULL,
  updated_at     INTEGER NOT NULL
);
CREATE INDEX idx_content_schedules_cat_date ON content_schedules(category_id, scheduled_date);
