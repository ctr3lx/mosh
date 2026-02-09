from __future__ import annotations

import io
import json
import base64
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

try:
    from PIL import Image, ImageDraw, ImageFont
    _PIL_AVAILABLE = True
except ModuleNotFoundError:
    Image = None
    ImageDraw = None
    ImageFont = None
    _PIL_AVAILABLE = False

from config import PROGRAMS, PROGRAM_NAMES


PAGE_W = 1240
PAGE_H = 1754
MARGIN_L = 65
MARGIN_R = 65
MARGIN_T = 55
MARGIN_B = 55


def _fmt_score(value: Optional[int]) -> str:
    return "НЕДОБОР" if value is None else str(value)


def _fmt_ts(value: str) -> str:
    try:
        dt = datetime.fromisoformat(value.replace("Z", ""))
        return dt.strftime("%d.%m.%Y %H:%M:%S")
    except ValueError:
        return value


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = []
    if bold:
        candidates.extend(["arialbd.ttf", "calibrib.ttf", "tahomabd.ttf"])
    else:
        candidates.extend(["arial.ttf", "calibri.ttf", "tahoma.ttf"])
    for name in candidates:
        path = Path("C:/Windows/Fonts") / name
        if path.exists():
            return ImageFont.truetype(str(path), size=size)
    return ImageFont.load_default()


def _text_size(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont) -> Tuple[int, int]:
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    return right - left, bottom - top


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
) -> List[str]:
    text = text.strip()
    if not text:
        return [""]
    words = text.split()
    lines: List[str] = []
    current = words[0]
    for word in words[1:]:
        candidate = f"{current} {word}"
        width, _ = _text_size(draw, candidate, font)
        if width <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def _trim_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
) -> str:
    text = str(text)
    width, _ = _text_size(draw, text, font)
    if width <= max_width:
        return text
    suffix = "..."
    out = text
    while out:
        out = out[:-1]
        width, _ = _text_size(draw, out + suffix, font)
        if width <= max_width:
            return out + suffix
    return suffix


class _Painter:
    def __init__(self) -> None:
        self.font_h1 = _load_font(40, bold=True)
        self.font_h2 = _load_font(29, bold=True)
        self.font_h3 = _load_font(24, bold=True)
        self.font_body = _load_font(20, bold=False)
        self.font_small = _load_font(17, bold=False)
        self.font_table_head = _load_font(17, bold=True)
        self.font_table = _load_font(16, bold=False)

        self.pages: List[Image.Image] = []
        self._new_page()

    def _new_page(self) -> None:
        image = Image.new("RGB", (PAGE_W, PAGE_H), "white")
        draw = ImageDraw.Draw(image)
        self.pages.append(image)
        self.image = image
        self.draw = draw
        self.y = MARGIN_T

    def ensure_space(self, height: int) -> None:
        if self.y + height <= PAGE_H - MARGIN_B:
            return
        self._new_page()

    def line(self, text: str, font: ImageFont.ImageFont, color: Tuple[int, int, int] = (0, 0, 0)) -> None:
        self.ensure_space(34)
        self.draw.text((MARGIN_L, self.y), text, fill=color, font=font)
        _, h = _text_size(self.draw, text, font)
        self.y += h + 8

    def paragraph(self, text: str, font: ImageFont.ImageFont, indent: int = 0) -> None:
        max_width = PAGE_W - MARGIN_L - MARGIN_R - indent
        lines = _wrap_text(self.draw, text, font, max_width)
        line_h = _text_size(self.draw, "Абвг", font)[1] + 7
        self.ensure_space(line_h * len(lines) + 8)
        x = MARGIN_L + indent
        for line in lines:
            self.draw.text((x, self.y), line, fill=(0, 0, 0), font=font)
            self.y += line_h

    def section_title(self, text: str) -> None:
        self.ensure_space(46)
        self.draw.text((MARGIN_L, self.y), text, fill=(0, 0, 0), font=self.font_h2)
        _, h = _text_size(self.draw, text, self.font_h2)
        self.y += h + 12


def _draw_chart(p: _Painter, dynamics: dict) -> None:
    p.ensure_space(470)
    chart_x = MARGIN_L
    chart_y = p.y
    chart_w = PAGE_W - MARGIN_L - MARGIN_R
    chart_h = 360

    draw = p.draw
    draw.rectangle([chart_x, chart_y, chart_x + chart_w, chart_y + chart_h], outline=(175, 185, 200), width=2)

    days: List[str] = list(dynamics.get("days", []))
    series: Dict[str, List[Optional[int]]] = dynamics.get("series", {})
    all_values = [value for program in PROGRAMS for value in series.get(program, []) if isinstance(value, int)]
    if all_values:
        min_v = (min(all_values) // 5) * 5 - 5
        max_v = ((max(all_values) + 4) // 5) * 5 + 5
        if min_v >= max_v:
            max_v = min_v + 10
    else:
        min_v, max_v = 120, 320

    for i in range(6):
        yy = int(chart_y + chart_h * i / 5)
        draw.line([(chart_x, yy), (chart_x + chart_w, yy)], fill=(224, 232, 242), width=1)
        value = int(max_v - (max_v - min_v) * i / 5)
        draw.text((chart_x - 48, yy - 10), str(value), font=p.font_small, fill=(85, 95, 115))

    has_day_value = []
    for idx in range(len(days)):
        has_value = any(idx < len(series.get(program, [])) and series.get(program, [])[idx] is not None for program in PROGRAMS)
        has_day_value.append(has_value)

    if days:
        step = chart_w / max(1, len(days) - 1)
        for idx, day in enumerate(days):
            xx = int(chart_x + idx * step)
            draw.line([(xx, chart_y + chart_h), (xx, chart_y + chart_h + 8)], fill=(110, 120, 135), width=1)
            day_text = day if has_day_value[idx] else f"{day} НД"
            draw.text((xx - (18 if has_day_value[idx] else 30), chart_y + chart_h + 12), day_text, font=p.font_small, fill=(85, 95, 115))

    colors = {
        "PM": (220, 38, 38),
        "IVT": (29, 78, 216),
        "ITSS": (21, 128, 61),
        "IB": (161, 98, 7),
    }

    for program in PROGRAMS:
        vals = series.get(program, [])
        if not vals:
            continue
        step = chart_w / max(1, len(days) - 1)
        points: List[Tuple[int, int] | None] = []
        for idx, value in enumerate(vals):
            if value is None:
                points.append(None)
                continue
            xx = int(chart_x + idx * step)
            yy = int(chart_y + (max_v - value) * chart_h / max(1, (max_v - min_v)))
            points.append((xx, yy))

        prev: Tuple[int, int] | None = None
        for point in points:
            if point is None:
                prev = None
                continue
            if prev is not None:
                draw.line([prev, point], fill=colors[program], width=4)
            draw.ellipse([point[0] - 4, point[1] - 4, point[0] + 4, point[1] + 4], fill=colors[program], outline=colors[program])
            prev = point

    lx = chart_x + 10
    ly = chart_y + 10
    for program in PROGRAMS:
        draw.line([(lx, ly + 10), (lx + 28, ly + 10)], fill=colors[program], width=5)
        draw.text((lx + 35, ly), program, font=p.font_small, fill=(20, 30, 45))
        lx += 165
    draw.text((chart_x + chart_w - 290, ly), "НД = недобор", font=p.font_small, fill=(100, 110, 130))

    p.y = chart_y + chart_h + 50


def _draw_stats_table(p: _Painter, stats: dict) -> None:
    headers = ["Показатель", "ПМ", "ИВТ", "ИТСС", "ИБ"]
    metric_map = [
        ("Общее кол-во заявлений", "total_applications"),
        ("Количество мест на ОП", "seats"),
        ("Кол-во заявлений 1-го приоритета", "applications_priority_1"),
        ("Кол-во заявлений 2-го приоритета", "applications_priority_2"),
        ("Кол-во заявлений 3-го приоритета", "applications_priority_3"),
        ("Кол-во заявлений 4-го приоритета", "applications_priority_4"),
        ("Кол-во зачисленных 1-го приоритета", "admitted_priority_1"),
        ("Кол-во зачисленных 2-го приоритета", "admitted_priority_2"),
        ("Кол-во зачисленных 3-го приоритета", "admitted_priority_3"),
        ("Кол-во зачисленных 4-го приоритета", "admitted_priority_4"),
    ]
    stats_programs: Dict[str, dict] = stats["programs"]
    rows: List[List[str]] = []
    for label, key in metric_map:
        row = [label]
        for program in PROGRAMS:
            row.append(str(stats_programs[program][key]))
        rows.append(row)

    row_h = 34
    col_widths = [450, 165, 165, 165, 165]
    table_w = sum(col_widths)
    table_h = row_h * (1 + len(rows))

    p.ensure_space(table_h + 12)
    x = MARGIN_L
    y = p.y
    draw = p.draw

    draw.rectangle([x, y, x + table_w, y + table_h], outline=(140, 150, 165), width=2)
    cx = x
    for width in col_widths[:-1]:
        cx += width
        draw.line([(cx, y), (cx, y + table_h)], fill=(160, 170, 185), width=1)
    for idx in range(1, 1 + len(rows)):
        yy = y + idx * row_h
        draw.line([(x, yy), (x + table_w, yy)], fill=(160, 170, 185), width=1)

    cx = x
    for idx, text in enumerate(headers):
        value = _trim_text(draw, text, p.font_table_head, col_widths[idx] - 12)
        draw.text((cx + 6, y + 8), value, font=p.font_table_head, fill=(20, 30, 45))
        cx += col_widths[idx]

    for ridx, row in enumerate(rows, start=1):
        yy = y + ridx * row_h + 8
        cx = x
        for cidx, value in enumerate(row):
            draw.text((cx + 6, yy), _trim_text(draw, value, p.font_table, col_widths[cidx] - 12), font=p.font_table, fill=(20, 30, 45))
            cx += col_widths[cidx]

    p.y = y + table_h + 10


def _estimate_admitted_card_height(admitted_count: int) -> int:
    rows = max(1, (admitted_count + 1) // 2)
    return 86 + rows * 20 + 10


def _draw_admitted_entry(
    draw: ImageDraw.ImageDraw,
    font: ImageFont.ImageFont,
    x: int,
    y: int,
    entry: Optional[dict],
) -> None:
    if not entry:
        return
    draw.text((x, y), str(entry["id"]), font=font, fill=(26, 36, 52))
    draw.text((x + 86, y), str(entry["total_score"]), font=font, fill=(26, 36, 52))
    draw.text((x + 155, y), str(entry["priority"]), font=font, fill=(26, 36, 52))


def _draw_admitted_program_card(
    p: _Painter,
    x: int,
    y: int,
    w: int,
    program: str,
    info: dict,
) -> int:
    draw = p.draw
    admitted = info["admitted"]
    card_h = _estimate_admitted_card_height(len(admitted))

    draw.rectangle(
        [x, y, x + w, y + card_h],
        outline=(146, 158, 177),
        width=2,
        fill=(248, 250, 255),
    )
    title = f"{program} ({PROGRAM_NAMES[program]})"
    subtitle = (
        f"Зачислено: {info['admitted_count']}/{info['seats']}   "
        f"Проходной: {_fmt_score(info['passing_score'])}"
    )
    draw.text((x + 10, y + 8), title, font=p.font_table_head, fill=(18, 28, 45))
    draw.text((x + 10, y + 31), subtitle, font=p.font_small, fill=(65, 78, 98))

    table_x = x + 10
    table_y = y + 55
    table_w = w - 20
    row_h = 20
    rows = max(1, (len(admitted) + 1) // 2)
    table_h = (rows + 1) * row_h
    draw.rectangle([table_x, table_y, table_x + table_w, table_y + table_h], outline=(170, 180, 195), width=1)

    half_w = (table_w - 12) // 2
    left_x = table_x
    right_x = table_x + half_w + 12

    draw.rectangle([table_x, table_y, table_x + table_w, table_y + row_h], fill=(236, 241, 250))
    draw.text((left_x + 6, table_y + 2), "ID", font=p.font_table_head, fill=(30, 42, 60))
    draw.text((left_x + 92, table_y + 2), "Сумма", font=p.font_table_head, fill=(30, 42, 60))
    draw.text((left_x + 160, table_y + 2), "Пр.", font=p.font_table_head, fill=(30, 42, 60))
    draw.text((right_x + 6, table_y + 2), "ID", font=p.font_table_head, fill=(30, 42, 60))
    draw.text((right_x + 92, table_y + 2), "Сумма", font=p.font_table_head, fill=(30, 42, 60))
    draw.text((right_x + 160, table_y + 2), "Пр.", font=p.font_table_head, fill=(30, 42, 60))

    draw.line(
        [(table_x + half_w + 6, table_y), (table_x + half_w + 6, table_y + table_h)],
        fill=(184, 194, 208),
        width=1,
    )

    if not admitted:
        draw.text((left_x + 6, table_y + row_h + 2), "НЕДОБОР: список пуст", font=p.font_table, fill=(110, 54, 54))
        return card_h

    for row_idx in range(rows):
        yy = table_y + (row_idx + 1) * row_h
        draw.line([(table_x, yy), (table_x + table_w, yy)], fill=(222, 228, 238), width=1)

        left_entry = admitted[row_idx * 2] if row_idx * 2 < len(admitted) else None
        right_entry = admitted[row_idx * 2 + 1] if row_idx * 2 + 1 < len(admitted) else None
        _draw_admitted_entry(draw, p.font_table, left_x + 6, yy + 2, left_entry)
        _draw_admitted_entry(draw, p.font_table, right_x + 6, yy + 2, right_entry)

    return card_h


def _draw_admitted_lists(p: _Painter, admission: dict) -> None:
    required = _estimate_admitted_card_height(50) + _estimate_admitted_card_height(30) + 120
    p.ensure_space(required)
    p.section_title("4. Списки зачисленных (ID, сумма баллов, приоритет)")

    gap_x = 20
    card_w = (PAGE_W - MARGIN_L - MARGIN_R - gap_x) // 2
    left_x = MARGIN_L
    right_x = MARGIN_L + card_w + gap_x

    pairs = [("PM", "IVT"), ("ITSS", "IB")]
    for left_program, right_program in pairs:
        left_info = admission["programs"][left_program]
        right_info = admission["programs"][right_program]
        row_h = max(
            _estimate_admitted_card_height(len(left_info["admitted"])),
            _estimate_admitted_card_height(len(right_info["admitted"])),
        )
        p.ensure_space(row_h + 12)
        y = p.y
        _draw_admitted_program_card(p, left_x, y, card_w, left_program, left_info)
        _draw_admitted_program_card(p, right_x, y, card_w, right_program, right_info)
        p.y = y + row_h + 12


def _build_fallback_pdf(lines: Sequence[str]) -> bytes:
    def esc(text: str) -> str:
        text = text.encode("ascii", errors="replace").decode("ascii")
        return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    content_commands = []
    x, y = 40, 800
    for idx, line in enumerate(lines):
        size = 13 if idx == 0 else 11
        content_commands.append(f"BT /F1 {size} Tf {x} {y} Td ({esc(line)}) Tj ET")
        y -= 20

    stream = "\n".join(content_commands).encode("ascii")
    objects: List[bytes] = []

    def add(data: bytes) -> int:
        objects.append(data)
        return len(objects)

    font_id = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    content_id = add(
        f"<< /Length {len(stream)} >>\nstream\n".encode("ascii")
        + stream
        + b"\nendstream"
    )
    page_id = add(
        f"<< /Type /Page /Parent 4 0 R /MediaBox [0 0 595 842] "
        f"/Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {content_id} 0 R >>".encode(
            "ascii"
        )
    )
    pages_id = add(f"<< /Type /Pages /Kids [{page_id} 0 R] /Count 1 >>".encode("ascii"))
    catalog_id = add(f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii"))

    out = bytearray()
    out.extend(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for obj_id, data in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{obj_id} 0 obj\n".encode("ascii"))
        out.extend(data)
        out.extend(b"\nendobj\n")

    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects)+1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        out.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    out.extend(
        (
            f"trailer\n<< /Size {len(objects)+1} /Root {catalog_id} 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(out)


def _build_pdf_report_with_pillow(
    report_day: str,
    generated_at: str,
    admission: dict,
    dynamics: dict,
    stats: dict,
) -> bytes:
    p = _Painter()

    p.line("Отчёт по конкурсной ситуации поступления", p.font_h1)
    p.paragraph(f"Дата и время формирования отчёта: {_fmt_ts(generated_at)}", p.font_body)
    p.paragraph(f"Отчётный день конкурсного списка: {report_day}", p.font_body)
    p.y += 8

    p.section_title("1. Проходные баллы на ОП")
    for program in PROGRAMS:
        info = admission["programs"][program]
        p.paragraph(
            (
                f"{program} ({PROGRAM_NAMES[program]}): "
                f"проходной балл {_fmt_score(info['passing_score'])}; "
                f"зачислено {info['admitted_count']} из {info['seats']}"
            ),
            p.font_body,
            indent=8,
        )

    p.section_title("2. Динамика проходного балла по дням")
    _draw_chart(p, dynamics)

    p.section_title("3. Статистика по каждой ОП")
    _draw_stats_table(p, stats)

    _draw_admitted_lists(p, admission)

    output = io.BytesIO()
    first, rest = p.pages[0], p.pages[1:]
    first.save(output, format="PDF", save_all=True, append_images=rest, resolution=150.0)
    return output.getvalue()


def _build_with_external_py(
    report_day: str,
    generated_at: str,
    admission: dict,
    dynamics: dict,
    stats: dict,
) -> Optional[bytes]:
    payload = {
        "report_day": report_day,
        "generated_at": generated_at,
        "admission": admission,
        "dynamics": dynamics,
        "stats": stats,
    }

    script = (
        "import json,sys,base64\n"
        "from pdf_report import _build_pdf_report_with_pillow\n"
        "payload=json.loads(sys.stdin.read())\n"
        "pdf=_build_pdf_report_with_pillow(**payload)\n"
        "sys.stdout.write(base64.b64encode(pdf).decode('ascii'))\n"
    )

    try:
        result = subprocess.run(
            ["py", "-c", script],
            input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=120,
            check=False,
        )
    except Exception:
        return None

    if result.returncode != 0:
        return None

    encoded = result.stdout.strip()
    if not encoded:
        return None

    try:
        return base64.b64decode(encoded, validate=True)
    except Exception:
        return None


def build_pdf_report(
    report_day: str,
    generated_at: str,
    admission: dict,
    dynamics: dict,
    stats: dict,
) -> bytes:
    if _PIL_AVAILABLE:
        return _build_pdf_report_with_pillow(
            report_day=report_day,
            generated_at=generated_at,
            admission=admission,
            dynamics=dynamics,
            stats=stats,
        )

    external = _build_with_external_py(
        report_day=report_day,
        generated_at=generated_at,
        admission=admission,
        dynamics=dynamics,
        stats=stats,
    )
    if external is not None:
        return external

    return _build_fallback_pdf(
        [
            "PDF report",
            "Pillow (PIL) is not installed for current Python interpreter.",
            "Install command: py -m pip install Pillow",
            "Or run app with interpreter where Pillow is installed: py app.py",
            f"Requested report day: {report_day}",
            f"Generated at: {_fmt_ts(generated_at)}",
        ]
    )
