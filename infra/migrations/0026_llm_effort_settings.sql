-- 기능별 claude CLI 노력(--effort) 선택. 행이 없는 기능은 --effort 를 넘기지 않는다(CLI 기본값).
-- 모델 설정과 표를 나눈 이유: 모델을 기본값으로 되돌리는 건 행 삭제인데, 그때 노력까지 지워지면 안 된다.
CREATE TABLE llm_effort_settings (
  feature    TEXT PRIMARY KEY,
  effort     TEXT NOT NULL,
  updated_at INTEGER NOT NULL,
  updated_by TEXT
);
