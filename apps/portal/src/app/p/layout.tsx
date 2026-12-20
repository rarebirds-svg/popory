// 공개 브리핑 영역 레이아웃. 브라우저 탭 제목만 정하고 화면은 각 페이지가 그린다.
import type { ReactNode } from "react";

export const metadata = { title: "뉴스브리핑" };

export default function BriefLayout({ children }: { children: ReactNode }) {
  return children;
}
