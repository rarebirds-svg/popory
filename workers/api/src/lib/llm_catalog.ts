// LLM 기능·모델 카탈로그. 어드민 UI 와 각 서비스 워커가 같은 목록을 본다.
//
// 워커는 파이썬이라 이 파일을 직접 못 읽는다. 그래서 카탈로그는 여기 한 곳에 두고
// API 가 양쪽에 내려준다 — 목록이 갈라지면 어드민에서 고른 값이 워커에서 안 먹는다.
//
// 기능은 service 로 묶는다. 서비스마다 자기 area 토큰으로 자기 기능만 읽어가므로
// (content-worker → content, brief → brief), 새 서비스를 붙일 때 여기에 한 줄만 늘린다.

export const DEFAULT_MODEL = "claude-sonnet-5";

export type ServiceKey = "content" | "brief";

// 모델 공급자. 호출 경로가 아예 다르다 — claude 는 로컬 claude CLI, gemini 는 Gemini API 키.
// 그래서 어떤 기능에 어떤 공급자를 붙일 수 있는지는 서비스 단위로 제한한다(아래 SERVICES.providers).
export type Provider = "claude" | "gemini";

// 어드민 화면에서 기능을 묶어 보여줄 순서·이름. 이 배열 순서가 화면 순서다.
// providers 는 그 서비스의 워커가 실제로 호출할 수 있는 공급자다. 목록에 없는 공급자의 모델은
// 어드민 화면에도 안 뜨고 저장도 400 으로 막는다 — 워커가 못 부르는 모델이 저장되면 그날 잡이 죽는다.
export const SERVICES: { key: ServiceKey; label: string; description: string; providers: Provider[] }[] = [
  { key: "brief", label: "뉴스 브리핑", description: "카테고리·커스텀 주제 일일 이슈", providers: ["claude", "gemini"] },
  // 컨텐츠 워커는 claude CLI 전용이다. Gemini 를 붙이려면 services/content 쪽 호출부가 먼저 필요하다.
  { key: "content", label: "컨텐츠 생성", description: "포포리 책방 블로그·영상·인스타", providers: ["claude"] },
];

export type FeatureKey =
  | "blog" | "video_script" | "shorts_script" | "carousel"
  | "youtube_post" | "reply" | "translate" | "recommend" | "image_review"
  | "script_review" | "seo_review" | "publish_browser"
  | "brief_issue";

// defaultModel 을 준 기능은 그 값이 기본값이다(안 주면 DEFAULT_MODEL). 기능마다
// 적정 모델이 다르고, 어드민에서 "기본값"으로 되돌릴 때 돌아갈 자리도 여기다.
export const FEATURES: {
  key: FeatureKey; service: ServiceKey; label: string; description: string; defaultModel?: string;
}[] = [
  { key: "blog", service: "content", label: "블로그 본문", description: "네이버 블로그 HTML 생성" },
  // 대본은 하루 한두 번 부르고 영상 품질을 가장 크게 좌우한다 — 2026-11 품질 점검에서 기본값을 Opus 로 올렸다.
  // 사용량이 부담이면 어드민에서 Sonnet 으로 내리면 된다(이 두 기능만 따로 저장된다).
  { key: "video_script", service: "content", label: "유튜브 롱폼 대본", defaultModel: "claude-opus-5-5", description: "이야기 설계·장면·내레이션·이미지 프롬프트" },
  { key: "shorts_script", service: "content", label: "쇼츠 대본", defaultModel: "claude-opus-5-5", description: "세로 영상 장면 구성" },
  { key: "carousel", service: "content", label: "인스타 캐러셀", description: "슬라이드 카피·이미지 프롬프트" },
  { key: "youtube_post", service: "content", label: "유튜브 커뮤니티 글", description: "채널 커뮤니티 포스트" },
  { key: "reply", service: "content", label: "댓글 답글 초안", description: "시청자 댓글 답글" },
  { key: "translate", service: "content", label: "자막 번역", description: "EN·ZH·JA SRT 번역" },
  { key: "recommend", service: "content", label: "주간 도서 추천", description: "다음 주 다룰 책 후보" },
  { key: "image_review", service: "content", label: "이미지 이상 검수", description: "얼굴·인체 기형 판정(비전). 장당 1회라 호출이 가장 많다" },
  { key: "script_review", service: "content", label: "대본 오탈자 검수", description: "롱폼·쇼츠 대본의 고유명사·오탈자 치환 목록(WebSearch 로 출판 표기 확인)" },
  { key: "seo_review", service: "content", label: "SEO·AEO·GEO 검토", description: "블로그·커뮤니티 글 점수 산정 + 구조 보강 교정본" },
  { key: "publish_browser", service: "content", label: "브라우저 비공개 발행", description: "aside 브라우저 스킬로 블로그·커뮤니티에 비공개 등록" },
  // 브리핑은 도입 때부터 Sonnet 4.6 으로 돌아왔다. 어드민 설정이 붙었다고 모델이
  // 저절로 바뀌면 안 되니 기본값을 그대로 유지한다.
  { key: "brief_issue", service: "brief", label: "이슈 생성", defaultModel: "claude-sonnet-4-6", description: "웹 검색으로 이슈를 모아 브리핑 본문 작성. 카테고리·커스텀 주제 공통" },
];

export function featuresOf(service: ServiceKey) {
  return FEATURES.filter((f) => f.service === service);
}

// 해당 기능의 기본 모델. 설정 행이 없을 때 쓰이고, 이 값으로 저장하면 행을 지운다.
export function defaultModelOf(feature: string): string {
  return FEATURES.find((f) => f.key === feature)?.defaultModel ?? DEFAULT_MODEL;
}

// id 는 공급자에 그대로 넘어간다 — claude 는 claude CLI 의 --model, gemini 는 API 경로의 모델명.
// 그래서 오탈자 하나가 그날 잡을 죽인다. 새 모델을 넣을 때 공급자 문서의 정확한 id 를 확인한다.
export const MODELS: { id: string; label: string; note: string; provider: Provider }[] = [
  // 2026-11 기준 Claude 현행 모델. 계열마다 최신을 위에 둔다. 구세대도 아직 서비스되므로 남긴다 —
  // 지운 id 로 저장된 기능은 화면에서 "직접 입력"으로 보일 뿐 동작은 그대로다.
  // claude CLI(--model)로 부르므로 맥미니의 claude 가 이 id 를 알 만큼 새 버전이어야 한다.
  { id: "claude-fable-5-2", label: "Fable 5.2", note: "가장 강한 모델. Opus 5.5 보다 비싸고 한 번 호출이 길다 — 사용량을 가장 많이 쓴다", provider: "claude" },
  { id: "claude-fable-5-1", label: "Fable 5.1", note: "Fable 직전 세대", provider: "claude" },
  { id: "claude-opus-5-5", label: "Opus 5.5", note: "Opus 최신. 강한 추론 — 호출당 비용·시간이 크다. 롱폼·쇼츠 대본 기본값", provider: "claude" },
  { id: "claude-opus-5", label: "Opus 5", note: "Opus 직전 세대", provider: "claude" },
  { id: "claude-opus-4-8", label: "Opus 4.8", note: "Opus 4 계열 마지막", provider: "claude" },
  { id: "claude-opus-4-7", label: "Opus 4.7", note: "Opus 4 계열 구세대", provider: "claude" },
  { id: "claude-opus-4-6", label: "Opus 4.6", note: "Opus 4 계열 구세대", provider: "claude" },
  { id: "claude-sonnet-5-5", label: "Sonnet 5.5", note: "Sonnet 최신. 품질·속도 균형", provider: "claude" },
  { id: "claude-sonnet-5", label: "Sonnet 5", note: "전역 기본값. Sonnet 직전 세대", provider: "claude" },
  { id: "claude-sonnet-4-6", label: "Sonnet 4.6", note: "Sonnet 구세대. 브리핑 기본값·Gemini 실패 시 대체 모델", provider: "claude" },
  { id: "claude-haiku-5-5", label: "Haiku 5.5", note: "Haiku 최신. 가장 빠르고 가볍다 — 이진 판정(검수)에 적합", provider: "claude" },
  { id: "claude-haiku-4-5", label: "Haiku 4.5", note: "Haiku 직전 세대", provider: "claude" },
  // Gemini 는 구독(Claude Max)이 아니라 GEMINI_API_KEY 로 과금된다(선불 크레딧). 웹 검색은 Google Search grounding.
  { id: "gemini-3.8-flash", label: "Gemini 3.8 Flash", note: "Gemini 최신 Flash. 속도·비용 유리 — Gemini 전환 시 먼저 시범할 모델", provider: "gemini" },
  { id: "gemini-3.5-flash-lite", label: "Gemini 3.5 Flash-Lite", note: "Gemini 최신 Flash-Lite. 가장 싸고 빠르지만 품질은 Flash 보다 낮다", provider: "gemini" },
  { id: "gemini-3-pro", label: "Gemini 3 Pro", note: "Gemini Pro. Flash 품질이 부족할 때", provider: "gemini" },
];

export const MODEL_IDS = new Set(MODELS.map((m) => m.id));
export const FEATURE_KEYS = new Set(FEATURES.map((f) => f.key));

// 목록에 없는 모델도 어드민에서 id 를 직접 적어 쓸 수 있다. 새 모델이 나올 때마다 이 파일을
// 고치고 배포해야 쓸 수 있으면 실제로는 며칠씩 못 쓴다 — 목록은 "추천"이고, 입력칸이 탈출구다.
//
// 대신 형식만은 좁게 잡는다. id 는 공급자에 그대로 넘어가므로(claude CLI 의 --model,
// Gemini API 경로의 모델명) 아무 문자열이나 통과시키면 오탈자가 그날 잡을 죽인다. 형식이
// 맞아도 실재하지 않는 id 면 생성 단계에서 실패하니, 어드민 화면에서 그 점을 같이 안내한다.
export const MODEL_ID_PATTERN = "^[a-z][a-z0-9]*(?:[.-][a-z0-9]+)+$";
export const MODEL_ID_MAX = 64;
const MODEL_ID_RE = new RegExp(MODEL_ID_PATTERN);

// 공급자는 id 접두사로 가른다. 호출 경로가 아예 다르므로(claude CLI vs Gemini API 키)
// 접두사를 모르는 id 는 공급자를 못 정해 거절된다 — 예: gpt-4.
export const PROVIDER_PREFIX: Record<Provider, string> = { claude: "claude-", gemini: "gemini-" };

export function providerOf(modelId: string): Provider | undefined {
  const known = MODELS.find((m) => m.id === modelId);
  if (known) return known.provider;
  if (modelId.length > MODEL_ID_MAX || !MODEL_ID_RE.test(modelId)) return undefined;
  const hit = (Object.entries(PROVIDER_PREFIX) as [Provider, string][]).find(([, p]) => modelId.startsWith(p));
  return hit?.[0];
}

export function providersOf(service: ServiceKey): Provider[] {
  return SERVICES.find((s) => s.key === service)?.providers ?? [];
}

// 그 기능에 이 모델을 붙일 수 있는가. 카탈로그에 있든 직접 입력이든, 서비스가 못 부르는
// 공급자면 거절한다(예: 컨텐츠에 gemini-*).
export function isModelAllowed(feature: string, modelId: string): boolean {
  const f = FEATURES.find((x) => x.key === feature);
  const provider = providerOf(modelId);
  if (!f || !provider) return false;
  return providersOf(f.service).includes(provider);
}

// claude CLI 의 --effort 값. 2026-12 기준 CLI(2.1.x) `claude --help` 의 목록 그대로다.
// 설정이 없으면 --effort 를 넘기지 않아 CLI·모델 기본값으로 돈다. Gemini 모델에는 적용되지 않는다.
export const EFFORTS: { id: string; label: string; note: string }[] = [
  { id: "low", label: "low", note: "가장 빠르고 사용량이 적다 — 이진 판정(검수)에 적합" },
  { id: "medium", label: "medium", note: "속도·품질 균형" },
  { id: "high", label: "high", note: "깊게 생각한다 — 대본·본문처럼 품질이 중요한 곳" },
  { id: "xhigh", label: "xhigh", note: "high 보다 더 깊게. 호출이 길어지고 사용량이 커진다" },
  { id: "max", label: "max", note: "최대. 가장 느리고 사용량이 가장 크다" },
];
export const EFFORT_IDS = new Set(EFFORTS.map((e) => e.id));
