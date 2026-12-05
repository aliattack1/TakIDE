"""Native data tools (replaces Rainbow CSV / Edit csv / Excel Viewer /
REST Client / TODO Highlight / Todo Tree VSCode extensions).

- CSV/TSV: sniffed delimiter, paginated table view, cell editing, append
  row, save-back with quoting preserved. Pure stdlib csv.
- Excel (.xlsx): sheet list, paginated read, cell edit, save-back via
  openpyxl (on-demand dependency, installed only when an Excel file is
  opened for editing).
- TODO/FIXME scanner: regex over the workspace with per-line context,
  grouped by file — the "Todo Tree" experience without the extension.
- REST client: method + URL + headers + body -> response with status,
  headers, body (pretty JSON), and a persisted request history.
"""
from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path
from typing import Optional

from ..core.platform import is_android, is_termux_env

# ---------------------------------------------------------------------- CSV
SNIFF_SIZE = 64 * 1024


def _detect_dialect(sample: str) -> csv.Dialect:
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        return dialect
    except Exception:
        class _Tab(csv.excel):
            delimiter = ","
        return _Tab


def load_csv(path: str, page: int = 0, page_size: int = 100,
             encoding: str = "utf-8-sig") -> dict:
    """Read a CSV/TSV file, paginated. Returns columns/rows/total."""
    with open(path, "r", newline="", encoding=encoding, errors="replace") as fh:
        sample = fh.read(SNIFF_SIZE)
        fh.seek(0)
        dialect = _detect_dialect(sample)
        rows = list(csv.reader(fh, dialect))
    if not rows:
        return {"columns": [], "rows": [], "total": 0, "page": 0,
                "page_size": page_size, "delimiter": dialect.delimiter}
    header = rows[0]
    body = rows[1:]
    total = len(body)
    start = page * page_size
    return {"columns": header, "rows": body[start:start + page_size],
            "total": total, "page": page, "page_size": page_size,
            "delimiter": dialect.delimiter}


def update_csv_cell(path: str, row_index: int, col_index: int, value: str,
                   encoding: str = "utf-8-sig") -> None:
    """Edit one cell (row_index counts data rows, 0-based, excluding header)
    and write the whole file back preserving the original delimiter."""
    with open(path, "r", newline="", encoding=encoding, errors="replace") as fh:
        sample = fh.read(SNIFF_SIZE)
        fh.seek(0)
        dialect = _detect_dialect(sample)
        rows = list(csv.reader(fh, dialect))
    header, body = (rows[0], rows[1:]) if rows else ([], [])
    if row_index >= len(body):
        raise IndexError(f"row {row_index} out of range ({len(body)} rows)")
    if col_index >= len(header):
        raise IndexError(f"col {col_index} out of range ({len(header)} cols)")
    body[row_index][col_index] = value
    with open(path, "w", newline="", encoding=encoding) as fh:
        w = csv.writer(fh, dialect)
        w.writerow(header)
        w.writerows(body)


def append_csv_row(path: str, values: list[str],
                   encoding: str = "utf-8-sig") -> int:
    with open(path, "r", newline="", encoding=encoding, errors="replace") as fh:
        sample = fh.read(SNIFF_SIZE)
        fh.seek(0)
        dialect = _detect_dialect(sample)
        rows = list(csv.reader(fh, dialect))
    header = rows[0] if rows else [f"col{i}" for i in range(len(values))]
    pad = values + [""] * (len(header) - len(values))
    with open(path, "a", newline="", encoding=encoding) as fh:
        csv.writer(fh, dialect).writerow(pad[:len(header)])
    return len(rows) + 1


def delete_csv_row(path: str, row_index: int,
                   encoding: str = "utf-8-sig") -> None:
    with open(path, "r", newline="", encoding=encoding, errors="replace") as fh:
        sample = fh.read(SNIFF_SIZE)
        fh.seek(0)
        dialect = _detect_dialect(sample)
        rows = list(csv.reader(fh, dialect))
    if not rows or row_index >= len(rows) - 1:
        return
    header, body = rows[0], rows[1:]
    del body[row_index]
    with open(path, "w", newline="", encoding=encoding) as fh:
        w = csv.writer(fh, dialect)
        w.writerow(header)
        w.writerows(body)


def csv_summary(path: str) -> dict:
    """Quick stats for the CSV preview header: rows, columns, delimiter."""
    data = load_csv(path, page=0, page_size=1)
    return {"rows": data["total"], "columns": len(data["columns"]),
            "delimiter": repr(data["delimiter"])}


# ------------------------------------------------------------------- Excel
def openpyxl_available() -> bool:
    try:
        import openpyxl  # noqa: F401
        return True
    except ImportError:
        return False


def openpyxl_install_command() -> str:
    if is_android() or is_termux_env():
        return "pip install openpyxl"
    return "pip install openpyxl"


def list_sheets(path: str) -> list[str]:
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True)
    names = wb.sheetnames
    wb.close()
    return names


def load_sheet(path: str, sheet: Optional[str] = None, page: int = 0,
               page_size: int = 100) -> dict:
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb[sheet] if sheet else wb.worksheets[0]
    rows = []
    for i, row in enumerate(ws.iter_rows(values_only=True)):
        if i == 0:
            continue_ = True
        rows.append(["" if v is None else str(v) for v in row])
    wb.close()
    header = rows[0] if rows else []
    body = rows[1:]
    start = page * page_size
    return {"columns": header, "rows": body[start:start + page_size],
            "total": len(body), "page": page, "page_size": page_size,
            "sheet": sheet or (ws.title if False else "")}


def update_sheet_cell(path: str, row_index: int, col_index: int, value: str,
                      sheet: Optional[str] = None) -> None:
    from openpyxl import load_workbook
    wb = load_workbook(path)
    ws = wb[sheet] if sheet else wb.active
    # row_index counts data rows (0-based) + header row 1
    ws.cell(row=row_index + 2, column=col_index + 1, value=value)
    wb.save(path)
    wb.close()


# ------------------------------------------------------------- TODO scanner
TODO_RE = re.compile(
    r"//\s*(TODO|FIXME|BUG|XXX|HACK|NOTE)\b[:\s]?(.*)",
    re.IGNORECASE)
PY_COMMENT_TODO = re.compile(r"#\s*(TODO|FIXME|BUG|XXX|HACK|NOTE)\b[:\s]?(.*)",
                             re.IGNORECASE)
BLOCK_TODO = re.compile(r"<!--\s*(TODO|FIXME|BUG|XXX|HACK|NOTE)\b[:\s]?(.*)-->")


def scan_file(path: str) -> list[dict]:
    try:
        text = Path(path).read_text("utf-8", errors="replace")
    except Exception:
        return []
    out = []
    for i, line in enumerate(text.splitlines(), start=1):
        stripped = line.lstrip()
        m = TODO_RE.search(stripped) or PY_COMMENT_TODO.search(stripped) \
            or BLOCK_TODO.search(stripped)
        if m:
            out.append({"line": i, "tag": m.group(1).upper(),
                        "text": m.group(2).strip()[:120]})
    return out


def scan_workspace(tree, max_files: int = 500) -> dict:
    """Scan the whole workspace; returns {file: [items]} ordered by count."""
    result: dict[str, list[dict]] = {}
    files = tree.walk()[:max_files] if tree else []
    for fp in files:
        if Path(fp).suffix.lower() not in (".py", ".js", ".ts", ".tsx", ".jsx",
                                           ".c", ".cc", ".cpp", ".h", ".hpp",
                                           ".java", ".cs", ".go", ".rs", ".php",
                                           ".rb", ".lua", ".sh", ".md", ".sql",
                                           ".yml", ".yaml", ".html", ".css"):
            continue
        found = scan_file(fp)
        if found:
            result[fp] = found
    return dict(sorted(result.items(), key=lambda kv: -len(kv[1])))


def todo_stats(items: dict[str, list[dict]]) -> dict:
    by_tag: dict[str, int] = {}
    for lst in items.values():
        for it in lst:
            by_tag[it["tag"]] = by_tag.get(it["tag"], 0) + 1
    return {"files": len(items), "items": sum(by_tag.values()), "byTag": by_tag}


# ---------------------------------------------------------------- REST client
def _parse_headers_block(text: str) -> dict:
    headers = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        k, _, v = line.partition(":")
        headers[k.strip()] = v.strip()
    return headers


def http_request(method: str, url: str, headers_text: str = "",
                 body: str = "", timeout: float = 30.0,
                 verify: bool = True) -> dict:
    """Send one HTTP request (the "REST Client" flow). Returns status,
    headers, body (truncated for display) and elapsed ms."""
    import time as _t
    import requests
    started = _t.time()
    headers = _parse_headers_block(headers_text)
    kwargs = {"headers": headers, "timeout": timeout, "verify": verify}
    data = body.strip()
    if data:
        if headers.get("Content-Type", "").lower().startswith("application/json"):
            try:
                kwargs["json"] = json.loads(data)
            except Exception:
                kwargs["data"] = data
        else:
            kwargs["data"] = data
    try:
        r = requests.request(method.upper(), url, **kwargs)
    except Exception as exc:
        return {"ok": False, "error": str(exc), "elapsed_ms": int((_t.time() - started) * 1000)}
    out_body = r.text or ""
    pretty = ""
    if "application/json" in (r.headers.get("Content-Type") or ""):
        try:
            pretty = json.dumps(json.loads(out_body), indent=2)[:200000]
        except Exception:
            pretty = out_body[:200000]
    else:
        pretty = out_body[:200000]
    return {
        "ok": True, "status": r.status_code, "reason": r.reason,
        "headers": dict(r.headers), "body": pretty, "size": len(out_body),
        "elapsed_ms": int((_t.time() - started) * 1000),
    }


def parse_rest_file(text: str) -> list[dict]:
    """Parse a .http / .rest file (VSCode REST Client format, simplified):
    blocks separated by ###; first line: METHOD URL; then headers; blank
    line; then body."""
    requests_out = []
    blocks = re.split(r"^###\s*$", text, flags=re.M)
    for block in blocks:
        lines = [l for l in block.splitlines() if l.strip()]
        if not lines:
            continue
        first = lines[0].strip()
        m = re.match(r"(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(\S+)", first, re.I)
        if not m:
            continue
        headers_lines = []
        body_lines = []
        # Walk the raw block: request line first, header lines (contain ':')
        # until the first blank line AFTER it, then body. Leading blank lines
        # (from the ### split) must not count as the header/body separator.
        skipped_req = False
        seen_blank = False
        for l in block.splitlines():
            if not l.strip():
                if skipped_req:
                    seen_blank = True
                continue
            if not skipped_req:
                skipped_req = True  # this is the request line
                continue
            if not seen_blank and ":" in l:
                headers_lines.append(l)
            elif seen_blank:
                body_lines.append(l)
        requests_out.append({
            "method": m.group(1).upper(), "url": m.group(2),
            "headers": "\n".join(headers_lines),
            "body": "\n".join(body_lines),
        })
    return requests_out
