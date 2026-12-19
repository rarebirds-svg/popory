// 공개 브리핑 페이지 공통 헤더. popory 홈과 전체 브리핑 피드로 가는 경로를 둔다.
export function SiteHeader({ showFeedLink = true }: { showFeedLink?: boolean }) {
  return (
    <header className="border-b border-popory-border bg-popory-card">
      <div className="mx-auto flex max-w-3xl items-center justify-between px-4 py-3.5">
        <a href="/" className="flex items-center gap-2 text-lg font-bold tracking-tight text-popory-accent">
          <span className="h-2.5 w-2.5 rounded-full bg-popory-accent" aria-hidden />
          popory
        </a>
        {showFeedLink && (
          <a href="/p/brief" className="text-xs text-popory-muted hover:text-popory-fg">
            전체 브리핑
          </a>
        )}
      </div>
    </header>
  );
}
