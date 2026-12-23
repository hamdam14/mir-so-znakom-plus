"""Генератор премиальных минималистичных карточек M1R NEWS 2.0 на Python Pillow (0 €).

Фирменный стиль:
- Тёмно-синий фон #090F1C с мягким атмосферным свечением
- Белая типографика #F8FAFC / #CBD5E1
- Голубые акценты #60A5FA
- Логотип m1r_news с минималистичным знаком «+»
- Поддержка кириллицы (SIL OFL Inter / Manrope, с fallback на системные шрифты)
- Нативные форматы Threads API: 1080x1350 (4:5) и 1080x1080 (1:1)
- Отдельные шаблоны для 4 рубрик + финальная карточка карусели CTA
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

CARD_FORMATS: Dict[str, Tuple[int, int]] = {
    "1080x1080": (1080, 1080),
    "1080x1350": (1080, 1350),
}

# Палитра M1R NEWS 2.0
BG_NAVY = (9, 15, 28)         # #090F1C
SURFACE_CARD = (15, 25, 45)   # #0F192D
BORDER_SUBTLE = (28, 43, 71)  # #1C2B47
ACCENT_BLUE = (96, 165, 250)  # #60A5FA
TEXT_WHITE = (248, 250, 252)  # #F8FAFC
TEXT_BODY = (203, 213, 225)   # #CBD5E1
TEXT_MUTED = (128, 147, 175)  # #8093AF

RUBRIC_STYLE: Dict[str, Dict[str, object]] = {
    "good_news": {
        "label": "ХОРОШИЕ НОВОСТИ",
        "dot_color": (52, 211, 153),   # мягкий изумруд + базовый #60A5FA
        "glow_color": (16, 42, 66),
        "footer_tag": "Мир со знаком плюс",
    },
    "viral_news": {
        "label": "ВИРУСНОЕ",
        "dot_color": (251, 113, 133),
        "glow_color": (48, 20, 36),
        "footer_tag": "Мир интереснее, чем кажется",
    },
    "ai_news": {
        "label": "ИИ И ТЕХНОЛОГИИ",
        "dot_color": (129, 140, 248),
        "glow_color": (22, 34, 74),
        "footer_tag": "Искусственный интеллект",
    },
    "business_news": {
        "label": "БИЗНЕС И БРЕНДЫ",
        "dot_color": (52, 211, 153),
        "glow_color": (16, 42, 40),
        "footer_tag": "Деньги и маркетинг",
    },
    "ai_tools": {
        "label": "ПОЛЕЗНЫЙ СЕРВИС",
        "dot_color": (125, 211, 252),
        "glow_color": (16, 36, 52),
        "footer_tag": "Инструменты",
    },
    "entertainment": {
        "label": "КИНО И ИГРЫ",
        "dot_color": (192, 132, 252),
        "glow_color": (36, 20, 56),
        "footer_tag": "Интернет-культура",
    },
    "business_idea": {
        "label": "БИЗНЕС-ИДЕЯ",
        "dot_color": (251, 191, 36),
        "glow_color": (22, 38, 68),
        "footer_tag": "Для малого бизнеса",
    },
}

STRIP_LEADING_EMOJI_RE = re.compile(
    r"^[\s\U0001F300-\U0001FAFF\U00002600-\U000027BF\uFE0F]+"
)


def _find_font_path(root_dir: Optional[Path] = None) -> Optional[Path]:
    candidates: List[Path] = []
    if root_dir is not None:
        candidates.extend([
            root_dir / "assets" / "fonts" / "Inter-Variable.ttf",
            root_dir / "assets" / "fonts" / "Manrope-Variable.ttf",
        ])
    pkg_root = Path(__file__).resolve().parents[3]
    candidates.extend([
        pkg_root / "assets" / "fonts" / "Inter-Variable.ttf",
        pkg_root / "assets" / "fonts" / "Manrope-Variable.ttf",
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"),
        Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"),
        Path("/Library/Fonts/Arial Unicode.ttf"),
    ])
    for p in candidates:
        if p.exists():
            return p
    return None


def _load_font(font_path: Optional[Path], size: int, weight: int = 400) -> ImageFont.FreeTypeFont:
    if font_path is None:
        return ImageFont.load_default()
    font = ImageFont.truetype(str(font_path), size=size)
    # Поддержка variable font weight axis (Inter-Variable.ttf / Manrope-Variable.ttf)
    try:
        axes = font.get_variation_axes()
        if axes:
            vals = []
            for ax in axes:
                tag = ax.get("name", b"")
                if isinstance(tag, bytes):
                    tag = tag.decode("utf-8", errors="ignore")
                if "weight" in tag.lower() or ax.get("tag") == b"wght":
                    vals.append(max(ax["minimum"], min(ax["maximum"], weight)))
                else:
                    vals.append(ax.get("default", ax["minimum"]))
            font.set_variation_by_axes(vals)
    except Exception:
        pass
    return font


def _logo_path(root_dir: Optional[Path]) -> Optional[Path]:
    candidates: List[Path] = []
    if root_dir is not None:
        candidates.append(root_dir / "assets" / "brand" / "m1r_news_logo.png")
    candidates.append(Path(__file__).resolve().parents[3] / "assets" / "brand" / "m1r_news_logo.png")
    for path in candidates:
        if path.exists():
            return path
    return None


def _circular_logo(path: Path, size: int) -> Image.Image:
    """Обрезает настоящий круглый логотип, убирая белые углы исходного файла."""
    src = Image.open(path).convert("RGBA")
    src = src.resize((size, size), Image.Resampling.LANCZOS)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((1, 1, size - 2, size - 2), fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(src, (0, 0), mask)
    return out


def _paste_logo(base: Image.Image, logo: Image.Image, xy: Tuple[int, int]) -> None:
    base.paste(logo, xy, logo)


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width: int,
    max_lines: int,
) -> List[str]:
    words = (text or "").replace("\n", " ").split()
    if not words:
        return []
    lines: List[str] = []
    current = words[0]
    for w in words[1:]:
        test = f"{current} {w}"
        bbox = draw.textbbox((0, 0), test, font=font)
        if (bbox[2] - bbox[0]) <= max_width:
            current = test
        else:
            lines.append(current)
            current = w
            if len(lines) >= max_lines:
                break
    if len(lines) < max_lines and current:
        lines.append(current)
    # Если текст не поместился целиком — аккуратно ставим многоточие на последней строке
    joined = " ".join(lines)
    if len(joined) < len(" ".join(words)) and lines:
        last = lines[-1].rstrip(" .,;:—–-")
        while last and draw.textbbox((0, 0), last + "…", font=font)[2] > max_width:
            last = last[:-1].rstrip()
        lines[-1] = (last + "…") if last else "…"
    return lines


def _create_base_canvas(width: int, height: int, glow_rgb: Tuple[int, int, int]) -> Image.Image:
    """Создаёт фон #090F1C с мягким радиальным свечением и тонкой редакционной сеткой."""
    img = Image.new("RGB", (width, height), BG_NAVY)
    # Лёгкое радиальное свечение в верхнем левом углу (рисуется быстро на уменьшенном буфере)
    gw, gh = width // 8, height // 8
    glow = Image.new("RGB", (gw, gh), BG_NAVY)
    px = glow.load()
    cx, cy = gw * 0.18, gh * 0.14
    max_r = math.hypot(gw * 0.85, gh * 0.72)
    for y in range(gh):
        for x in range(gw):
            d = math.hypot(x - cx, y - cy) / max_r
            t = max(0.0, 1.0 - d) ** 2.2
            r = int(BG_NAVY[0] + (glow_rgb[0] - BG_NAVY[0]) * t)
            g = int(BG_NAVY[1] + (glow_rgb[1] - BG_NAVY[1]) * t)
            b = int(BG_NAVY[2] + (glow_rgb[2] - BG_NAVY[2]) * t)
            px[x, y] = (r, g, b)
    img = glow.resize((width, height), Image.Resampling.BICUBIC)

    draw = ImageDraw.Draw(img)
    # Тонкая фирменная рамка по периметру
    pad = 40
    draw.rounded_rectangle(
        [(pad, pad), (width - pad, height - pad)],
        radius=28,
        outline=BORDER_SUBTLE,
        width=2,
    )
    # Верхняя голубая акцентная полоса
    draw.rounded_rectangle(
        [(pad + 36, pad), (pad + 196, pad + 5)],
        radius=3,
        fill=ACCENT_BLUE,
    )
    return img


def _draw_brand_header(
    draw: ImageDraw.ImageDraw,
    width: int,
    rubric_label: str,
    dot_color: Tuple[int, int, int],
    font_brand: ImageFont.FreeTypeFont,
    font_pill: ImageFont.FreeTypeFont,
) -> int:
    """Рисует верхнюю шапку: логотип m1r_news слева и бейдж рубрики справа."""
    x_left = 84
    y_top = 86

    # Знак «+» в голубом квадрате
    box = 44
    draw.rounded_rectangle(
        [(x_left, y_top), (x_left + box, y_top + box)],
        radius=11,
        fill=(19, 36, 68),
        outline=ACCENT_BLUE,
        width=2,
    )
    cx, cy = x_left + box // 2, y_top + box // 2
    draw.line([(cx - 10, cy), (cx + 10, cy)], fill=ACCENT_BLUE, width=4)
    draw.line([(cx, cy - 10), (cx, cy + 10)], fill=ACCENT_BLUE, width=4)

    # Логотип m1r_news
    draw.text((x_left + box + 16, y_top + 6), "m1r_news", font=font_brand, fill=TEXT_WHITE)

    # Бейдж рубрики справа
    if rubric_label:
        tb = draw.textbbox((0, 0), rubric_label, font=font_pill)
        tw = tb[2] - tb[0]
        pill_w = tw + 56
        pill_h = 44
        px1 = width - 84 - pill_w
        py1 = y_top
        draw.rounded_rectangle(
            [(px1, py1), (px1 + pill_w, py1 + pill_h)],
            radius=22,
            fill=SURFACE_CARD,
            outline=BORDER_SUBTLE,
            width=2,
        )
        # Цветная точка рубрики
        draw.ellipse([(px1 + 18, py1 + 16), (px1 + 30, py1 + 28)], fill=dot_color)
        draw.text((px1 + 40, py1 + 11), rubric_label, font=font_pill, fill=TEXT_WHITE)

    # Тонкая горизонтальная линия-разделитель
    sep_y = y_top + 74
    draw.line([(84, sep_y), (width - 84, sep_y)], fill=BORDER_SUBTLE, width=1)
    return sep_y


def _draw_footer(
    draw: ImageDraw.ImageDraw,
    width: int,
    height: int,
    source_name: str,
    topic_tag: Optional[str],
    event_date: Optional[str],
    font_meta: ImageFont.FreeTypeFont,
    font_meta_bold: ImageFont.FreeTypeFont,
) -> None:
    """Рисует аккуратный нижний колонтитул с источником, тегом и @m1r_news."""
    y_line = height - 134
    draw.line([(84, y_line), (width - 84, y_line)], fill=BORDER_SUBTLE, width=1)

    left_parts = []
    if source_name:
        left_parts.append(f"Источник: {source_name[:34]}")
    if event_date:
        left_parts.append(event_date)
    left_text = "  •  ".join(left_parts) if left_parts else "M1R NEWS 2.0"
    draw.text((84, y_line + 26), left_text, font=font_meta, fill=TEXT_MUTED)

    right_text = f"@{ 'm1r_news' }"
    if topic_tag:
        right_text = f"{topic_tag[:22]}  •  @m1r_news"
    rb = draw.textbbox((0, 0), right_text, font=font_meta_bold)
    draw.text((width - 84 - (rb[2] - rb[0]), y_line + 26), right_text, font=font_meta_bold, fill=ACCENT_BLUE)


_CYRILLIC_RE = re.compile(r"[а-яА-ЯёЁ]")


def _has_cyrillic(text: str) -> bool:
    return bool(_CYRILLIC_RE.search(text or ""))


def _first_sentence(post_text: str) -> str:
    raw = (post_text or "").split("Источник:")[0]
    parts = [p.strip() for p in re.split(r"\n+", raw) if p.strip()]
    russian = [p for p in parts if _has_cyrillic(p) and "бизнес-идея" not in p.lower()]
    if not russian:
        return ""
    sentence = re.split(r"(?<=[.!?])\s", russian[0], maxsplit=1)[0].strip()
    return sentence[:110]


def _extract_headline_and_body(post_text: str, fallback_title: str = "") -> Tuple[str, str]:
    """Извлекает заголовок и краткую суть из готового текста поста.

    Заголовок — первое предложение на русском. Если русский текст — один абзац,
    заголовком становится название материала, а текст уходит в тело карточки.
    Английские сырые абзацы (черновики до перевода) на карточку не попадают.
    """
    raw = (post_text or "").split("\n\nИсточник:")[0].strip()
    paras = [p.strip() for p in raw.split("\n\n") if p.strip()]
    # Пропускаем шапку рубрики («🌍 Хорошие новости» и т.п.)
    if paras and len(paras[0]) <= 34 and any(
        k in paras[0].lower() for k in ("хорошие новости", "инновации", "новости ии", "бизнес-идея")
    ):
        paras = paras[1:]

    russian = [STRIP_LEADING_EMOJI_RE.sub("", p).strip() for p in paras if _has_cyrillic(p)]
    title = STRIP_LEADING_EMOJI_RE.sub("", fallback_title).strip()

    if not russian:
        return title, ""

    first = russian[0]
    rest = " ".join(russian[1:]).strip()

    # Один русский абзац — это суть, а не заголовок: заголовок берём из названия материала
    if not rest and title and title.lower() not in first.lower():
        return title, first

    # Длинный первый абзац делим: первое предложение — заголовок, остаток — суть
    if len(first) > 125:
        m = re.match(r"^(.{35,130}?[.!?])(?:\s+(.*))?$", first)
        if m:
            headline = m.group(1).strip()
            tail = (m.group(2) or "").strip()
            body = f"{tail} {rest}".strip() if tail else rest
            return headline, body
    return first, rest


class BrandCardGenerator:
    """Генератор фирменных карточек M1R NEWS 2.0 для 4 рубрик и каруселей."""

    def __init__(self, root_dir: Optional[Path] = None) -> None:
        self.root_dir = root_dir
        self.font_path = _find_font_path(root_dir)

    def render_rubric_card(
        self,
        *,
        rubric: str,
        post_text: str,
        output_path: Path,
        title: str = "",
        source_name: str = "",
        topic_tag: Optional[str] = None,
        event_date: Optional[str] = None,
        card_format: str = "1080x1350",
    ) -> Path:
        """Создаёт фирменную карточку для одной из 4 рубрик (PNG, 1080x1350 или 1080x1080)."""
        width, height = CARD_FORMATS.get(card_format, (1080, 1350))
        style = RUBRIC_STYLE.get(rubric, RUBRIC_STYLE["viral_news"])
        img = _create_base_canvas(width, height, style["glow_color"])  # type: ignore[arg-type]
        draw = ImageDraw.Draw(img)

        font_brand = _load_font(self.font_path, 28, weight=700)
        font_pill = _load_font(self.font_path, 20, weight=600)
        font_meta = _load_font(self.font_path, 22, weight=400)
        font_meta_bold = _load_font(self.font_path, 22, weight=600)

        sep_y = _draw_brand_header(
            draw,
            width,
            str(style["label"]),
            style["dot_color"],  # type: ignore[arg-type]
            font_brand,
            font_pill,
        )

        content_x = 84
        max_w = width - 168

        if rubric == "business_idea":
            self._render_business_idea_body(
                draw=draw,
                width=width,
                height=height,
                start_y=sep_y + 44,
                title=title,
                post_text=post_text,
                max_w=max_w,
            )
        else:
            headline, body = _extract_headline_and_body(post_text, fallback_title=title)
            self._render_news_body(
                draw=draw,
                rubric=rubric,
                width=width,
                height=height,
                start_y=sep_y + 52,
                headline=headline,
                body=body,
                topic_tag=topic_tag,
                dot_color=style["dot_color"],  # type: ignore[arg-type]
                max_w=max_w,
            )

        _draw_footer(
            draw,
            width,
            height,
            source_name=source_name,
            topic_tag=topic_tag,
            event_date=event_date,
            font_meta=font_meta,
            font_meta_bold=font_meta_bold,
        )

        output_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(output_path, format="PNG", optimize=True)
        return output_path

    def _render_news_body(
        self,
        *,
        draw: ImageDraw.ImageDraw,
        rubric: str,
        width: int,
        height: int,
        start_y: int,
        headline: str,
        body: str,
        topic_tag: Optional[str],
        dot_color: Tuple[int, int, int],
        max_w: int,
    ) -> None:
        is_square = height <= 1080
        y = start_y

        # Небольшой тематический оверлайн над заголовком
        if topic_tag:
            font_over = _load_font(self.font_path, 22, weight=600)
            draw.text((84, y), topic_tag.upper(), font=font_over, fill=ACCENT_BLUE)
            y += 46

        # Вертикальная голубая акцентная черта у заголовка (узнаваемый приём M1R NEWS)
        h_size = 50 if (len(headline) <= 95 and not is_square) else (44 if len(headline) <= 125 else 38)
        font_h = _load_font(self.font_path, h_size, weight=700)
        h_lines = _wrap_text(draw, headline, font_h, max_w - 28, max_lines=5 if not is_square else 4)
        line_h = int(h_size * 1.24)
        block_h = max(line_h, len(h_lines) * line_h)

        draw.rounded_rectangle(
            [(84, y + 4), (92, y + block_h - 6)],
            radius=4,
            fill=ACCENT_BLUE if rubric != "good_news" else dot_color,
        )
        for line in h_lines:
            draw.text((112, y), line, font=font_h, fill=TEXT_WHITE)
            y += line_h

        y += 38 if not is_square else 28

        # Блок сути новости в мягкой карточке #0F192D
        if body:
            b_size = 31 if not is_square else 27
            font_b = _load_font(self.font_path, b_size, weight=400)
            b_lines = _wrap_text(draw, body, font_b, max_w - 64, max_lines=7 if not is_square else 5)
            b_line_h = int(b_size * 1.42)
            card_h = len(b_lines) * b_line_h + 64
            max_card_bottom = height - 168
            if y + card_h > max_card_bottom:
                avail = max(120, max_card_bottom - y - 64)
                fit_lines = max(2, avail // b_line_h)
                b_lines = _wrap_text(draw, body, font_b, max_w - 64, max_lines=fit_lines)
                card_h = len(b_lines) * b_line_h + 64

            draw.rounded_rectangle(
                [(84, y), (width - 84, y + card_h)],
                radius=22,
                fill=SURFACE_CARD,
                outline=BORDER_SUBTLE,
                width=2,
            )
            by = y + 32
            for line in b_lines:
                draw.text((116, by), line, font=font_b, fill=TEXT_BODY)
                by += b_line_h

    def _render_business_idea_body(
        self,
        *,
        draw: ImageDraw.ImageDraw,
        width: int,
        height: int,
        start_y: int,
        title: str,
        post_text: str,
        max_w: int,
    ) -> None:
        """Оригинальный шаблон карточки для рубрики «Бизнес-идея дня»."""
        is_square = height <= 1080
        headline, body = _extract_headline_and_body(post_text, fallback_title=title)
        card_title = (title or headline).strip()
        if len(card_title) > 90:
            card_title = headline[:90]

        y = start_y
        font_over = _load_font(self.font_path, 22, weight=600)
        draw.text((84, y), "ИДЕЯ ДЛЯ ЗАПУСКА", font=font_over, fill=ACCENT_BLUE)
        y += 42

        t_size = 48 if len(card_title) <= 55 else 42
        font_t = _load_font(self.font_path, t_size, weight=700)
        t_lines = _wrap_text(draw, card_title, font_t, max_w, max_lines=3)
        t_lh = int(t_size * 1.22)
        for line in t_lines:
            draw.text((84, y), line, font=font_t, fill=TEXT_WHITE)
            y += t_lh

        y += 28

        # Блок 1: Контекст / суть идеи
        summary_text = body if (body and len(body) >= 40) else f"{headline} {body}".strip()
        b_size = 28 if not is_square else 25
        font_b = _load_font(self.font_path, b_size, weight=400)
        b_lines = _wrap_text(draw, summary_text, font_b, max_w - 64, max_lines=7 if not is_square else 5)
        b_lh = int(b_size * 1.42)
        box_h = len(b_lines) * b_lh + 64
        max_bottom = height - 240
        if y + box_h > max_bottom:
            fit = max(2, (max_bottom - y - 64) // b_lh)
            b_lines = _wrap_text(draw, summary_text, font_b, max_w - 64, max_lines=fit)
            box_h = len(b_lines) * b_lh + 64

        draw.rounded_rectangle(
            [(84, y), (width - 84, y + box_h)],
            radius=22,
            fill=SURFACE_CARD,
            outline=ACCENT_BLUE,
            width=2,
        )
        by = y + 32
        for line in b_lines:
            draw.text((116, by), line, font=font_b, fill=TEXT_BODY)
            by += b_lh

    def render_idea_card(
        self,
        *,
        output_path: Path,
        title: str,
        post_text: str = "",
        card_format: str = "1080x1080",
    ) -> Path:
        """Оригинальная иллюстрация бизнес-идеи: логотип, короткий заголовок, одна фраза."""
        width, height = CARD_FORMATS.get(card_format, (1080, 1080))
        img = _create_base_canvas(width, height, (28, 64, 120))
        logo_file = _logo_path(self.root_dir)
        draw = ImageDraw.Draw(img)
        margin = 72
        if logo_file:
            mark = _circular_logo(logo_file, 168)
            _paste_logo(img, mark, (margin, 64))
            draw = ImageDraw.Draw(img)

        font_kicker = _load_font(self.font_path, 28, weight=600)
        font_title = _load_font(self.font_path, 64, weight=700)
        font_line = _load_font(self.font_path, 34, weight=400)
        draw.text((margin, 260), "ИДЕЯ ДНЯ", font=font_kicker, fill=ACCENT_BLUE)

        headline = (title or "Бизнес-идея").strip()
        lines = _wrap_text(draw, headline, font_title, width - margin * 2, max_lines=3)
        y = 320
        for line in lines:
            draw.text((margin, y), line, font=font_title, fill=TEXT_WHITE)
            y += 78

        sentence = _first_sentence(post_text)
        if sentence and sentence.lower() != headline.lower():
            y += 12
            for line in _wrap_text(draw, sentence, font_line, width - margin * 2, max_lines=2):
                draw.text((margin, y), line, font=font_line, fill=TEXT_BODY)
                y += 48

        if logo_file:
            big_size = 460 if height <= 1080 else 520
            big = _circular_logo(logo_file, big_size)
            _paste_logo(img, big, ((width - big_size) // 2, height - big_size - 56))

        output_path.parent.mkdir(parents=True, exist_ok=True)
        img.convert("RGB").save(output_path, format="PNG", optimize=True)
        return output_path

    def render_cta_card(
        self,
        *,
        output_path: Path,
        card_format: str = "1080x1350",
    ) -> Path:
        """Последний слайд карусели: настоящий логотип и одна короткая фраза."""
        width, height = CARD_FORMATS.get(card_format, (1080, 1350))
        img = _create_base_canvas(width, height, (36, 88, 150))
        logo_file = _logo_path(self.root_dir)
        logo_size = 820 if height > 1080 else 620
        text_block = 68 + 16 + 64
        top = max(48, (height - (logo_size + 36 + text_block)) // 2)
        if logo_file:
            mark = _circular_logo(logo_file, logo_size)
            _paste_logo(img, mark, ((width - logo_size) // 2, top))
        draw = ImageDraw.Draw(img)
        font_title = _load_font(self.font_path, 52 if height > 1080 else 46, weight=700)
        slogan = "Мир интереснее, чем кажется."
        y = top + logo_size + 36
        for line in _wrap_text(draw, slogan, font_title, width - 120, max_lines=2):
            box = draw.textbbox((0, 0), line, font=font_title)
            draw.text(((width - (box[2] - box[0])) // 2, y), line, font=font_title, fill=TEXT_WHITE)
            y += 68
        handle = "@m1r_news"
        font_handle = _load_font(self.font_path, 36, weight=600)
        hb = draw.textbbox((0, 0), handle, font=font_handle)
        hw = hb[2] - hb[0]
        pill_w, pill_h = hw + 64, 64
        px = (width - pill_w) // 2
        py = y + 16
        draw.rounded_rectangle([(px, py), (px + pill_w, py + pill_h)], radius=32, fill=ACCENT_BLUE)
        draw.text((px + 32, py + 12), handle, font=font_handle, fill=BG_NAVY)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        img.convert("RGB").save(output_path, format="PNG", optimize=True)
        return output_path
