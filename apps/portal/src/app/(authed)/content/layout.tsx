// 콘텐츠 스튜디오 영역 레이아웃. 브라우저 탭 제목만 정하고 화면은 각 페이지가 그린다.
import type { ReactNode } from "react";

export const metadata = { title: "콘텐츠 스튜디오" };

export default function ContentLayout({ children }: { children: ReactNode }) {
  return children;
}
