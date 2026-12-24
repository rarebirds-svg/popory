# 고정 책방 무대 — 대화 영상의 화면을 코드로 그린다(그림 생성 모델을 쓰지 않아 매일 같은 장소·인물이 나온다).
# 가운데 그림판(board)에 연표·관계도·숫자·인용을 띄우고, 두 인물은 따로 투명 PNG 로 만들어 렌더가 말할 때 움직인다.
import functools
import math
from io import BytesIO
from typing import Any

from PIL import Image, ImageDraw, ImageFilter, ImageFont

BOARD_TYPES = ("timeline", "route", "relation", "stat", "quote", "keypoints")
INK, PAPER, ACCENT, MUTED = (52, 40, 32), (250, 243, 228), (190, 84, 48), (128, 108, 90)
GREEN = (62, 98, 82)


def _s(v: Any, n: int) -> str:
    return " ".join(str(v or "").split())[:n]


def normalize_board(board: Any) -> "dict[str, Any] | None":
    """LLM 이 준 board 를 그릴 수 있는 모양으로 정리한다. 틀리면 None — 그림판은 장식이라 대본을 버리지 않는다."""
    if not isinstance(board, dict):
        return None
    kind = str(board.get("type") or "").strip().lower()
    title = _s(board.get("title"), 20)
    raw = board.get("items") if isinstance(board.get("items"), list) else []
    if kind in ("timeline", "route"):
        items = [{"when": _s(x.get("when"), 12), "what": _s(x.get("what"), 24)} for x in raw if isinstance(x, dict)]
        items = [x for x in items if x["when"] and x["what"]][:5 if kind == "timeline" else 4]
        return {"type": kind, "title": title, "items": items} if len(items) >= 2 else None
    if kind == "relation":
        people = [{"name": _s(p.get("name"), 10), "note": _s(p.get("note"), 14)}
                  for p in board.get("people") or [] if isinstance(p, dict) and _s(p.get("name"), 10)][:4]
        names = [p["name"] for p in people]
        links = [{"from": _s(k.get("from"), 10), "to": _s(k.get("to"), 10), "label": _s(k.get("label"), 8)}
                 for k in board.get("links") or [] if isinstance(k, dict)]
        links = [k for k in links if k["from"] in names and k["to"] in names and k["from"] != k["to"]][:5]
        ok = len(people) >= 2 and len(set(names)) == len(names) and links
        return {"type": kind, "title": title, "people": people, "links": links} if ok else None
    if kind == "stat":
        value = _s(board.get("value"), 40)
        if not any(c.isdigit() for c in value) or len(value) > 14:
            return None
        return {"type": kind, "value": value, "label": _s(board.get("label"), 30)}
    if kind == "quote":
        text = _s(board.get("text"), 80).strip('"“”')
        return {"type": kind, "text": text, "source": _s(board.get("source"), 24)} if text else None
    if kind == "keypoints":
        items = [_s(x, 20) for x in raw if _s(x, 20)][:4]
        return {"type": kind, "title": title, "items": items} if len(items) >= 2 else None
    return None


def steps(board: "dict[str, Any] | None") -> int:
    """하나씩 나타날 항목 수(나머지 그림판은 처음부터 다 보인다)."""
    return len(board["items"]) if board and board["type"] in ("timeline", "route", "keypoints") else 1


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    from popory_content import video   # 글꼴 경로는 video 가 한 곳에서 정한다(순환 import 라 늦게 부른다)
    return ImageFont.truetype(video.FONT_PATH, size, index=video.FONT_INDEX_BOLD if bold else 0)


def _wrap(d: ImageDraw.ImageDraw, text: str, font: Any, width: float) -> "list[str]":
    lines, cur = [], ""
    for word in text.split():
        trial = f"{cur} {word}".strip()
        if d.textlength(trial, font=font) <= width:
            cur = trial
            continue
        if cur:
            lines.append(cur)
        cur = word
        while d.textlength(cur, font=font) > width and len(cur) > 1:   # 띄어쓰기 없는 긴 말
            n = next(k for k in range(len(cur) - 1, 0, -1) if k == 1 or d.textlength(cur[:k], font=font) <= width)
            lines.append(cur[:n])
            cur = cur[n:]
    return lines + ([cur] if cur else [])


def _fit(d: ImageDraw.ImageDraw, xy: "tuple[float, float]", text: str, box_w: float, box_h: float, size: int,
         fill: Any, bold: bool = False, anchor: str = "mm") -> None:
    """상자 안에 들어갈 때까지 글자를 줄여 그린다. 시니어 시청자가 많아 되도록 크게 시작한다."""
    while True:
        font = _font(size, bold)
        lines = _wrap(d, text, font, box_w)
        if size <= 22 or len(lines) * size * 1.28 <= box_h:
            break
        size -= 2
    d.multiline_text(xy, "\n".join(lines), font=font, fill=fill, anchor=anchor, spacing=round(size * 0.28),
                     align="center" if anchor[0] == "m" else "left")


def layout(portrait: bool) -> dict[str, Any]:
    if portrait:
        return {"size": (1080, 1920), "board": (60, 220, 1020, 1090), "desk": 1560, "char": 340,
                "owner": (130, 1220), "guest": (610, 1220), "name_y": 1606}
    return {"size": (1920, 1080), "board": (430, 170, 1490, 800), "desk": 850, "char": 390,
            "owner": (22, 460), "guest": (1508, 460), "name_y": 452}


@functools.lru_cache(maxsize=2)
def _room(portrait: bool) -> Image.Image:
    """책방 배경(불변). 2배로 그려 줄여 계단을 없앤다."""
    lay = layout(portrait)
    w, h = (v * 2 for v in lay["size"])
    desk = lay["desk"] * 2
    img = Image.new("RGB", (w, h), (70, 52, 42))
    d = ImageDraw.Draw(img)
    palette = [(146, 70, 52), (58, 92, 86), (186, 142, 72), (88, 74, 104), (204, 180, 140), (112, 62, 54), (72, 88, 116)]
    shelf_h, seed = 300, 7
    for row, y in enumerate(range(150, desk, shelf_h)):
        d.rectangle((0, y, w, y + shelf_h - 22), fill=(50, 36, 30))
        x = 16
        while x < w:
            seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
            bw, bh = 30 + seed % 34, 170 + (seed >> 8) % 84
            if (seed >> 16) % 11 == 0:
                x += bw + 40
                continue
            c = palette[(seed >> 12) % len(palette)]
            c = tuple(int(v * 0.62) for v in c)
            d.rectangle((x, y + shelf_h - 22 - bh, x + bw, y + shelf_h - 22), fill=c)
            d.rectangle((x + 6, y + shelf_h - bh, x + bw - 6, y + shelf_h - bh + 8), fill=tuple(int(v * 1.25) for v in c))
            x += bw + 5
        d.rectangle((0, y + shelf_h - 22, w, y + shelf_h), fill=(112, 80, 58))
    img = img.resize((w // 4, h // 4)).filter(ImageFilter.GaussianBlur(1.6)).resize((w, h))   # 뒤 책장은 흐리게
    glow = Image.new("L", (w // 8, h // 8), 0)
    gd = ImageDraw.Draw(glow)
    gd.ellipse((-w // 40, h // 60, w // 8 + w // 40, h // 9), fill=120)
    glow = glow.filter(ImageFilter.GaussianBlur(w // 100)).resize((w, h))
    img.paste(Image.new("RGB", (w, h), (255, 206, 132)), (0, 0), glow.point(lambda v: v // 2))
    return img.resize(lay["size"], Image.LANCZOS)


def _desk(img: Image.Image, portrait: bool) -> None:
    lay = layout(portrait)
    w, h = lay["size"]
    d = ImageDraw.Draw(img)
    d.rectangle((0, lay["desk"], w, h), fill=(74, 48, 34))
    d.rectangle((0, lay["desk"], w, lay["desk"] + 14), fill=(142, 98, 66))


@functools.lru_cache(maxsize=4)
def character(who: str, mouth_open: bool, size: int) -> Image.Image:
    """책방 주인·손님 상반신. 얼굴을 코드로 단순하게 그려 매 편 같은 사람이 나온다."""
    k = 3
    n = 400 * k
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    def box(a: float, b: float, c: float, e: float) -> "tuple[float, ...]":
        return (a * k, b * k, c * k, e * k)
    owner = who == "주인"
    skin, hair = ((236, 196, 162), (186, 184, 180)) if owner else ((244, 208, 178), (62, 42, 36))
    top = (232, 224, 208) if owner else (206, 104, 82)
    if not owner:
        d.rounded_rectangle(box(108, 62, 292, 262), 88 * k, fill=hair)            # 단발 뒷머리
    d.rounded_rectangle(box(50, 262, 350, 460), 86 * k, fill=top)                 # 어깨
    d.rounded_rectangle(box(172, 222, 228, 296), 22 * k, fill=tuple(int(v * 0.92) for v in skin))
    if owner:
        d.polygon([(130 * k, 268 * k), (270 * k, 268 * k), (300 * k, 400 * k), (100 * k, 400 * k)], fill=GREEN)
        d.polygon([(168 * k, 262 * k), (232 * k, 262 * k), (200 * k, 312 * k)], fill=top)
    else:
        d.polygon([(164 * k, 262 * k), (236 * k, 262 * k), (200 * k, 330 * k)], fill=(250, 240, 226))
        d.polygon([(172 * k, 258 * k), (228 * k, 258 * k), (200 * k, 296 * k)], fill=tuple(int(v * 0.92) for v in skin))
    for x in (120, 262):
        d.ellipse(box(x, 146, x + 20, 184), fill=skin)
    d.rounded_rectangle(box(128, 72, 272, 250), 70 * k, fill=skin)                # 얼굴
    if owner:
        d.pieslice(box(120, 48, 280, 190), 180, 360, fill=hair)
        d.rounded_rectangle(box(132, 104, 268, 136), 14 * k, fill=skin)
        for x in (150, 210):
            d.ellipse(box(x, 142, x + 42, 184), outline=(70, 56, 48), width=4 * k)   # 둥근 안경
        d.line(box(192, 162, 210, 162), fill=(70, 56, 48), width=4 * k)
    else:
        d.pieslice(box(116, 46, 284, 206), 180, 360, fill=hair)
        d.polygon([(128 * k, 124 * k), (272 * k, 124 * k), (256 * k, 142 * k), (176 * k, 128 * k), (134 * k, 158 * k)], fill=hair)
    for x in (171, 231):
        d.ellipse(box(x - 5, 157, x + 5, 170), fill=INK)
    brow = (150, 146, 142) if owner else hair
    for x in (156, 216):
        d.arc(box(x, 134, x + 30, 152), 200, 340, fill=brow, width=4 * k)
    d.arc(box(192, 172, 208, 190), 20, 160, fill=tuple(int(v * 0.78) for v in skin), width=3 * k)
    if not owner:
        for x in (144, 230):
            d.ellipse(box(x, 184, x + 26, 200), fill=(240, 178, 158))
    if mouth_open:
        d.ellipse(box(186, 200, 214, 224), fill=(134, 54, 48))
    else:
        d.arc(box(180, 190, 220, 218), 25, 155, fill=(150, 72, 60), width=4 * k)
    return img.resize((size, size), Image.LANCZOS)


def _panel(img: Image.Image, box: "tuple[int, int, int, int]") -> ImageDraw.ImageDraw:
    x0, y0, x1, y1 = box
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((x0 - 16, y0 - 16, x1 + 16, y1 + 16), 18, fill=(116, 80, 54))
    d.rounded_rectangle((x0 - 6, y0 - 6, x1 + 6, y1 + 6), 10, fill=(88, 60, 42))
    d.rectangle(box, fill=PAPER)
    return d


def _title(d: ImageDraw.ImageDraw, box: "tuple[int, int, int, int]", title: str) -> "tuple[int, int, int, int]":
    x0, y0, x1, y1 = box
    if not title:
        return (x0 + 40, y0 + 30, x1 - 40, y1 - 30)
    _fit(d, ((x0 + x1) / 2, y0 + 58), title, x1 - x0 - 100, 70, 52, INK, True)
    d.rectangle(((x0 + x1) / 2 - 36, y0 + 98, (x0 + x1) / 2 + 36, y0 + 103), fill=ACCENT)
    return (x0 + 40, y0 + 120, x1 - 40, y1 - 24)


def _draw_board(img: Image.Image, board: "dict[str, Any] | None", box: "tuple[int, int, int, int]", step: int,
                portrait: bool, picture: "bytes | None", caption: str) -> None:
    d = _panel(img, box)
    x0, y0, x1, y1 = box
    w, h, cx = x1 - x0, y1 - y0, (x0 + x1) / 2
    if board is None:
        if picture:
            from popory_content.video import _cover
            img.paste(_cover(Image.open(BytesIO(picture)).convert("RGB"), w, h), (x0, y0))
        else:
            _fit(d, (cx, (y0 + y1) / 2), caption, w - 140, h - 140, 92, INK, True)
        return
    kind = board["type"]
    if kind == "stat":
        _fit(d, (cx, y0 + h * 0.42), board["value"], w - 100, h * 0.44, 190 if portrait else 200, ACCENT, True)
        _fit(d, (cx, y0 + h * 0.76), board["label"], w - 140, h * 0.24, 58, INK)
    elif kind == "quote":
        _fit(d, (cx, y0 + h * 0.45), f"“{board['text']}”", w - 130, h * 0.62, 78, INK, True)
        if board["source"]:
            _fit(d, (cx, y1 - 70), board["source"], w - 140, 60, 42, MUTED)
    elif kind == "keypoints":
        a, b, c, e = _title(d, box, board["title"])
        row = (e - b) / len(board["items"])
        for i, item in enumerate(board["items"][:step]):
            y = b + row * (i + 0.5)
            d.ellipse((a + 10, y - 34, a + 78, y + 34), fill=ACCENT)
            d.text((a + 44, y), str(i + 1), font=_font(42, True), fill=PAPER, anchor="mm")
            _fit(d, (a + 108, y), item, c - a - 120, row * 0.9, 62, INK, True, "lm")
    elif kind in ("timeline", "route"):
        a, b, c, e = _title(d, box, board["title"])
        items = board["items"]
        row = (e - b) / len(items)
        split = a + (c - a) * (0.32 if portrait else 0.29)
        line = GREEN if kind == "route" else MUTED
        ys = [b + row * (i + 0.5) for i in range(len(items))]
        if kind == "route":
            y = ys[0]
            while y < ys[step - 1]:
                d.line((split, y, split, min(y + 14, ys[step - 1])), fill=line, width=7)
                y += 28
        else:
            d.line((split, ys[0], split, ys[-1]), fill=(214, 200, 178), width=7)
            d.line((split, ys[0], split, ys[step - 1]), fill=line, width=7)
        for i, item in enumerate(items):
            if i >= step:
                if kind == "timeline":
                    d.ellipse((split - 9, ys[i] - 9, split + 9, ys[i] + 9), fill=(214, 200, 178))
                continue
            now = i == step - 1
            r = 19 if now else 13
            d.ellipse((split - r, ys[i] - r, split + r, ys[i] + r), fill=ACCENT if now else line)
            _fit(d, (split - 36, ys[i]), item["when"], split - a - 40, row * 0.9, 50, ACCENT if now else MUTED, True, "rm")
            _fit(d, (split + 40, ys[i]), item["what"], c - split - 44, row * 0.92, 54, INK if now else MUTED, now, "lm")
    elif kind == "relation":
        a, b, c, e = _title(d, box, board["title"])
        people = board["people"]
        others = people[1:]
        nw, nh = (250, 128) if portrait else (272, 128)
        mid_y = (b + e) / 2
        spots = {1: [(c - nw / 2, mid_y)], 2: [(c - nw / 2, b + nh / 2 + 10), (c - nw / 2, e - nh / 2 - 10)],
                 3: [(c - nw / 2, b + nh / 2), (c - nw / 2, mid_y), (c - nw / 2, e - nh / 2)]}[len(others)]
        pos = {people[0]["name"]: (a + nw / 2, mid_y), **{p["name"]: s for p, s in zip(others, spots)}}
        for ln in board["links"]:
            (ax, ay), (bx, by) = pos[ln["from"]], pos[ln["to"]]
            d.line((ax, ay, bx, by), fill=MUTED, width=6)
        for ln in board["links"]:
            if not ln["label"]:
                continue
            (ax, ay), (bx, by) = pos[ln["from"]], pos[ln["to"]]
            mx, my = (ax + bx) / 2, (ay + by) / 2
            tw = d.textlength(ln["label"], font=_font(38, True))
            d.rounded_rectangle((mx - tw / 2 - 14, my - 28, mx + tw / 2 + 14, my + 28), 12, fill=PAPER)
            d.text((mx, my), ln["label"], font=_font(38, True), fill=ACCENT, anchor="mm")
        for i, p in enumerate(people):
            px, py = pos[p["name"]]
            d.rounded_rectangle((px - nw / 2, py - nh / 2, px + nw / 2, py + nh / 2), 22, fill=GREEN if i == 0 else (112, 84, 64))
            _fit(d, (px, py - (22 if p["note"] else 0)), p["name"], nw - 24, 60, 48, PAPER, True)
            if p["note"]:
                _fit(d, (px, py + 34), p["note"], nw - 24, 44, 32, (232, 220, 198))


NAMES = {"주인": ("owner", "책방 주인"), "손님": ("guest", "손님")}


def draw_people(img: Image.Image, portrait: bool, speaker: "str | None") -> None:
    """두 사람(입 다문 모습)과 이름표. 말하는 사람의 이름표만 밝게 켠다."""
    lay = layout(portrait)
    d = ImageDraw.Draw(img)
    for who, (key, name) in NAMES.items():
        x, y = lay[key]
        c = character(who, False, lay["char"])
        img.paste(c, (x, y), c)
        cx, on, font = x + lay["char"] / 2, who == speaker, _font(34, True)
        tw = d.textlength(name, font=font)
        d.rounded_rectangle((cx - tw / 2 - 20, lay["name_y"] - 26, cx + tw / 2 + 20, lay["name_y"] + 26), 26,
                            fill=ACCENT if on else (58, 42, 34))
        d.text((cx, lay["name_y"]), name, font=font, fill=PAPER if on else (176, 156, 134), anchor="mm")


def base_frame(board: "dict[str, Any] | None", step: int, portrait: bool, picture: "bytes | None" = None,
               caption: str = "") -> Image.Image:
    """인물·제목·자막을 뺀 무대 한 장."""
    img = _room(portrait).copy()
    _draw_board(img, board, layout(portrait)["board"], max(1, step), portrait, picture, caption)
    _desk(img, portrait)
    return img


def reveal_step(unit: int, units: int, total: int) -> int:
    """units 개 문장 중 unit 번째(0부터)에서 보일 항목 수. 첫 문장에 1개, 마지막 문장 전에 다 나온다."""
    if total <= 1 or units <= 1:
        return total
    return min(total, 1 + math.floor(unit * total / units))
