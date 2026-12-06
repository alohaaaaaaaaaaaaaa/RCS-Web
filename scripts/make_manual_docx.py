"""docs/13-操作说明书.md → Word（python-docx，中文字体处理）。"""

import re
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn
from docx.shared import Pt

SRC = Path(r"D:\opentcs-web\docs\13-操作说明书.md")
OUT = Path(r"D:\opentcs-web\docs\13-操作说明书.docx")

doc = Document()

# 全局字体：中文宋体 + 西文 Calibri
normal = doc.styles["Normal"]
normal.font.name = "Calibri"
normal.font.size = Pt(10.5)
normal.element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")

BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
CODE_RE = re.compile(r"`([^`]+)`")


def add_runs(par, text: str) -> None:
    """解析 **粗体** 与 `行内代码`。"""
    pos = 0
    for m in BOLD_RE.finditer(text):
        _add_spans(par, text[pos:m.start()])
        r = par.add_run(m.group(1))
        r.bold = True
        pos = m.end()
    _add_spans(par, text[pos:])


def _add_spans(par, text: str) -> None:
    for part in CODE_RE.split(text):
        if not part:
            continue
        if part.startswith("`") or part in text and part == text:
            pass
    # 简化：按 ` 切分，奇数段为代码
    pieces = text.split("`")
    for i, piece in enumerate(pieces):
        if not piece:
            continue
        r = par.add_run(piece)
        if i % 2 == 1:
            r.font.name = "Consolas"
            r.element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")


def add_paragraph(text: str, style: str | None = None) -> None:
    par = doc.add_paragraph(style=style)
    add_runs(par, text)
    return par


lines = SRC.read_text(encoding="utf-8").splitlines()
i = 0
in_code = False
in_table = False
table_rows: list[list[str]] = []
code_buf: list[str] = []


def flush_table() -> None:
    global table_rows, in_table
    if not table_rows:
        return
    header = table_rows[0]
    data = table_rows[1:]
    table = doc.add_table(rows=1 + len(data), cols=len(header))
    table.style = "Light Grid Accent 1"
    for c, text in enumerate(header):
        cell = table.rows[0].cells[c]
        cell.text = ""
        add_runs(cell.paragraphs[0], text.strip())
    for r, row in enumerate(data, start=1):
        for c in range(len(header)):
            text = row[c].strip() if c < len(row) else ""
            cell = table.rows[r].cells[c]
            cell.text = ""
            add_runs(cell.paragraphs[0], text)
    table_rows = []
    in_table = False


def flush_code() -> None:
    global code_buf
    if code_buf:
        par = doc.add_paragraph()
        for j, cl in enumerate(code_buf):
            r = par.add_run(cl)
            r.font.name = "Consolas"
            r.font.size = Pt(9)
            r.element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")
            if j < len(code_buf) - 1:
                r.add_break()
        code_buf = []


while i < len(lines):
    line = lines[i]
    stripped = line.strip()

    # 代码块
    if stripped.startswith("```"):
        if in_code:
            flush_code()
            in_code = False
        else:
            flush_table()
            in_code = True
        i += 1
        continue
    if in_code:
        code_buf.append(line)
        i += 1
        continue

    # 表格
    if stripped.startswith("|"):
        flush_code()
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if all(re.fullmatch(r":?-{3,}:?", c) for c in cells if c):
            i += 1  # 分隔行，跳过
            continue
        table_rows.append(cells)
        in_table = True
        i += 1
        continue
    if in_table:
        flush_table()

    if not stripped:
        flush_code()
        i += 1
        continue

    # 标题
    if stripped.startswith("### "):
        flush_code(); flush_table()
        doc.add_heading(stripped[4:], level=3)
    elif stripped.startswith("## "):
        flush_code(); flush_table()
        doc.add_heading(stripped[3:], level=2)
    elif stripped.startswith("# "):
        flush_code(); flush_table()
        doc.add_heading(stripped[2:], level=1)
    # 引用
    elif stripped.startswith(">"):
        flush_code()
        add_paragraph(stripped.lstrip("> ").strip())
    # 列表
    elif re.match(r"^- ", stripped):
        flush_code()
        add_paragraph(stripped[2:], style="List Bullet")
    elif re.match(r"^\d+\. ", stripped):
        flush_code()
        add_paragraph(re.sub(r"^\d+\. ", "", stripped), style="List Number")
    # 分隔线/纯符号
    elif re.fullmatch(r"-{3,}|\*{3,}", stripped):
        flush_code()
    else:
        flush_code()
        # 行内链接 [text](url) → text
        add_paragraph(re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", stripped))
    i += 1

flush_code()
flush_table()

doc.save(OUT)
print("saved", OUT, OUT.stat().st_size, "bytes")

# 校验：重开检查结构
check = Document(OUT)
print("paragraphs:", len(check.paragraphs), "tables:", len(check.tables))
print("first heading:", check.paragraphs[0].text)
