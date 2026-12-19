// 포털 상단 헤더(공통 GNB). 로고·앱 전환 메뉴·사용자 정보·로그아웃을 제공한다. 재무상태표·포트폴리오·트레이딩 앱도 같은 모양을 복사해 쓴다.
import { CenterActiveApp } from "./CenterActiveApp";

// 앱 전환 메뉴. 순서와 이름은 balance-sheet·portfolio 저장소의 GNB와 같게 유지한다.
export type AppKey = "brief" | "content" | "balance" | "portfolio" | "trading" | "admin";

const APPS: { key: AppKey; label: string; href: string; adminOnly?: boolean }[] = [
  { key: "brief", label: "뉴스브리핑", href: "/p/brief" },
  { key: "content", label: "콘텐츠", href: "/content" },
  { key: "balance", label: "재무상태표", href: "/balance" },
  { key: "portfolio", label: "포트폴리오", href: "/portfolio" },
  { key: "trading", label: "트레이딩", href: "https://trading.poporyfamily.com" },
  { key: "admin", label: "어드민", href: "/admin", adminOnly: true },
];

export function Header({
  email,
  role,
  apiBase,
  current,
}: {
  email?: string;
  role?: "member" | "admin";
  apiBase: string;
  current?: AppKey;
}) {
  const initial = email?.[0]?.toUpperCase() ?? "?";
  const apps = APPS.filter((a) => !a.adminOnly || role === "admin");
  return (
    <header className="sticky top-0 z-40 border-b border-popory-border bg-popory-card/85 backdrop-blur">
      <div className="mx-auto flex h-[52px] max-w-[1080px] items-center gap-4 px-4">
        <a href="/dashboard" className="flex shrink-0 items-center gap-2 text-[15px] font-semibold tracking-tight text-popory-fg">
          <span className="h-2 w-2 rounded-full bg-popory-accent" aria-hidden />
          popory
        </a>
        {email ? (
          <nav aria-label="서비스 메뉴" className="-mx-1 flex min-w-0 flex-1 items-center gap-1 overflow-x-auto whitespace-nowrap [scrollbar-width:none]">
            {apps.map((a) => {
              const active = a.key === current;
              return (
                <a
                  key={a.key}
                  href={a.href}
                  aria-current={active ? "page" : undefined}
                  className={`rounded-lg px-2.5 py-1.5 text-sm transition-colors ${
                    active
                      ? "bg-popory-accent-soft font-semibold text-popory-accent"
                      : "text-popory-muted hover:text-popory-fg"
                  }`}
                >
                  {a.label}
                </a>
              );
            })}
            <CenterActiveApp />
          </nav>
        ) : (
          <span className="flex-1" />
        )}
        {email ? (
          <div className="flex shrink-0 items-center gap-3 text-sm text-popory-muted">
            <span className="flex items-center gap-2" title={email}>
              <span className="flex h-6 w-6 items-center justify-center rounded-full bg-popory-accent-soft text-[11px] font-semibold text-popory-accent">
                {initial}
              </span>
              <span className="hidden text-popory-fg2 lg:inline">{email}</span>
            </span>
            <form action={`${apiBase}/api/logout`} method="post">
              <button type="submit" className="transition-colors hover:text-popory-fg">로그아웃</button>
            </form>
          </div>
        ) : (
          <a href={`${apiBase}/auth/google/start`} className="shrink-0 text-sm text-popory-muted transition-colors hover:text-popory-fg">
            로그인
          </a>
        )}
      </div>
    </header>
  );
}
