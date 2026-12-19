"use client";
// 좁은 화면에서 GNB의 현재 메뉴가 가로 스크롤 밖에 있으면 보이도록 가운데로 옮긴다.
import { useEffect } from "react";

export function CenterActiveApp() {
  useEffect(() => {
    const nav = document.querySelector<HTMLElement>('nav[aria-label="서비스 메뉴"]');
    const active = nav?.querySelector<HTMLElement>('a[aria-current="page"]');
    if (nav && active && nav.scrollWidth > nav.clientWidth) active.scrollIntoView({ block: "nearest", inline: "center" });
  }, []);
  return null;
}
