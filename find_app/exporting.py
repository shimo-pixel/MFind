"""Write the filtered result set, independent of pagination and pinned display."""
import csv
import os
import re
import tempfile
from pathlib import Path
from datetime import datetime

HEADERS = ["文件名", "完整路径", "相对路径", "修改时间", "匹配来源", "相似度", "精排分", "命中摘要", "置顶"]


def safe(value):
    if not isinstance(value, str):
        return value
    value = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', value)
    return "'" + value if value.lstrip().startswith(('=', '+', '-', '@')) else value


def records(directory, results, pins, extra):
    seen = set()
    for item in list(results) + (list(pins.values()) if extra else []):
        path = directory / item.path
        if item.is_dir or path in seen:
            continue
        seen.add(path)
        rel = str(path.relative_to(directory)) if path.is_relative_to(directory) else ""
        stamp = datetime.fromtimestamp(item.modified/1e9).strftime('%Y-%m-%d %H:%M:%S') if item.modified else ''
        source = item.source if item.keyword or item.cosine is not None else ''
        yield [safe(v) for v in (path.name, str(path), rel, stamp, source, item.cosine,
                                item.rerank_score, item.text[:500], "是" if path in pins else "否")]


def export(path, directory, results, pins, extra=False):
    path = Path(path)
    rows = records(directory, results, pins, extra)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
    try:
        if path.suffix.lower() == '.csv':
            with temp.open('w', encoding='utf-8-sig', newline='') as stream:
                writer = csv.writer(stream)
                writer.writerow(HEADERS)
                writer.writerows(rows)
        elif path.suffix.lower() == '.xlsx':
            from openpyxl import Workbook
            book = Workbook()
            sheet = book.active
            sheet.title = "MFind 搜索结果"
            sheet.freeze_panes = "A2"
            sheet.append(HEADERS)
            for col, width in zip("ABCDEFGHI", (32, 60, 42, 22, 18, 12, 12, 65, 10)):
                sheet.column_dimensions[col].width = width
            for row in rows:
                sheet.append(row)
                cell = sheet.cell(sheet.max_row, 2)
                cell.hyperlink = Path(row[1]).as_uri()
                cell.style = "Hyperlink"
            sheet.auto_filter.ref = sheet.dimensions
            book.save(temp)
            book.close()
        else:
            raise ValueError("请选择 .xlsx 或 .csv 文件。")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
