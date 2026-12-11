"""Excel (.xlsx) and CSV engine: preview, styled workbook builder and all-or-nothing edit operations.

Operations run *sequentially* (a later op may use a column an earlier op added). The whole batch
is first dry-run against a symbolic model of the workbook (sheet names, headers, row counts) so
every problem is reported at once; only a fully valid batch is applied, to an in-memory copy.

  {"op": "set_cell", "sheet": "Sales", "cell": "B3", "value": 42}
  {"op": "set_formula", "sheet": "Sales", "cell": "D10", "formula": "=SUM(D2:D9)"}   (whitelisted functions)
  {"op": "append_rows", "sheet": "Sales", "rows": [[...], ...]}
  {"op": "delete_rows", "sheet": "Sales", "rows": [5, 6]}               (Excel row numbers, header = 1)
  {"op": "insert_rows", "sheet": "Sales", "before": 5, "count": 2}      (blank rows; or "rows": [[...]] with values)
  {"op": "insert_column", "sheet": "Sales", "name": "Region", "before": "C"}   (letter, header name or position;
                                                                          optional "values": [...])
  {"op": "add_column", "sheet": "Sales", "name": "Profit", "expr": "Revenue - Cost"}  or "values": [...]
  {"op": "rename_column", "sheet": "Sales", "from": "Qty", "to": "Quantity"}
  {"op": "delete_column", "sheet": "Sales", "name": "Notes"}
  {"op": "sort", "sheet": "Sales", "by": "Revenue", "descending": true}
  {"op": "filter_rows", "sheet": "Sales", "column": "Region", "cmp": "==", "value": "EU"}   (keeps matches)
  {"op": "add_sheet", "name": "Summary", "columns": [...], "rows": [[...]]}
  {"op": "rename_sheet", "from": "Sheet1", "to": "Data"}     {"op": "delete_sheet", "name": "Old"}

Inserting / deleting rows and columns in an .xlsx moves the cells natively (styles travel with them) and
rewrites every formula that points at the moved cells - on this sheet and on the others - the way Excel does
(=SUM(B2:B9) becomes =SUM(B2:B10) after a row is inserted inside the range).
"""

from __future__ import annotations

import csv
import io
import math
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.formula.tokenizer import Token as XlToken
from openpyxl.formula.tokenizer import Tokenizer
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import column_index_from_string, get_column_letter

from . import OpError

HEADER_FILL = PatternFill("solid", fgColor="1793D1")
HEADER_FONT = Font(bold=True, color="FFFFFF")
MAX_OPS = 200
MAX_ROWS = 50_000
MAX_COLS = 200
MAX_INSERT_ROWS = 1000
SHEET_FORBIDDEN = set("[]:*?/\\")
SAFE_FUNCTIONS = frozenset(
    "SUM AVERAGE AVERAGEIF AVERAGEIFS COUNT COUNTA COUNTBLANK COUNTIF COUNTIFS SUMIF SUMIFS MIN MAX MEDIAN MODE "
    "ROUND ROUNDUP ROUNDDOWN ABS IF IFS IFERROR AND OR NOT XOR CONCAT CONCATENATE TEXTJOIN TEXT LEN LEFT RIGHT MID "
    "UPPER LOWER PROPER TRIM SUBSTITUTE VLOOKUP HLOOKUP XLOOKUP INDEX MATCH XMATCH TODAY NOW YEAR MONTH DAY DATE "
    "EOMONTH EDATE WEEKDAY NETWORKDAYS DATEDIF PRODUCT POWER SQRT STDEV STDEV.S STDEV.P VAR VAR.S VAR.P PERCENTILE "
    "QUARTILE RANK RANK.EQ LARGE SMALL SUMPRODUCT MOD INT CEILING FLOOR AVERAGEA MAXA MINA ISBLANK ISNUMBER ISTEXT "
    "VALUE SIGN EXP LN LOG LOG10 PI CORREL SLOPE INTERCEPT FORECAST TREND GROWTH UNIQUE SORT FILTER SEQUENCE".split()
)


# ------------------------------------------------------------------ helpers
def is_csv(filename: str) -> bool:
    return filename.lower().endswith((".csv", ".tsv"))


def parse_cell(ref: str) -> tuple[int, int]:
    """'B12' -> (row 12, col 2). Raises ValueError for anything else."""
    ref = (ref or "").strip().upper().replace("$", "")
    letters = ""
    index = 0
    while index < len(ref) and "A" <= ref[index] <= "Z":
        letters += ref[index]
        index += 1
    digits = ref[index:]
    if not letters or len(letters) > 3 or not digits.isdigit() or digits.startswith("0"):
        raise ValueError(f"bad cell reference {ref!r}")
    col = 0
    for ch in letters:
        col = col * 26 + (ord(ch) - 64)
    row = int(digits)
    if col > 16384 or row > 1_048_576:
        raise ValueError(f"cell {ref!r} is outside Excel's grid")
    return row, col


def jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return None if math.isnan(value) or math.isinf(value) else value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == time() else value.isoformat(timespec="seconds")
    if isinstance(value, (date, time)):
        return value.isoformat()
    return str(value)


def _iso_date(text: str) -> date | None:
    if len(text) != 10 or text[4] != "-" or text[7] != "-":
        return None
    year, month, day = text[:4], text[5:7], text[8:]
    if not (year.isdigit() and month.isdigit() and day.isdigit()):
        return None
    try:
        return date(int(year), int(month), int(day))
    except ValueError:
        return None


def coerce(value: Any) -> Any:
    """Normalise a JSON value for a cell: numeric strings -> numbers, ISO dates -> dates."""
    if value is None or isinstance(value, (bool, int, date, datetime)):
        return value
    if isinstance(value, float):
        return None if math.isnan(value) or math.isinf(value) else value
    if isinstance(value, (list, dict)):
        return str(value)
    text = str(value).strip()
    if not text:
        return None
    as_date = _iso_date(text)
    if as_date is not None:
        return as_date
    candidate = text.replace(",", "")
    for symbol in ("$", "€", "£", "₹", "¥"):
        candidate = candidate.removeprefix(symbol)
    negative = candidate.startswith("-")
    body = candidate[1:] if negative else candidate
    if body and len(body) < 16 and body.replace(".", "", 1).isdigit() and not (len(body) > 1 and body[0] == "0" and body[1] != "."):
        number = float(body) if "." in body else int(body)
        return -number if negative else number
    return text


def check_formula(formula: str) -> str:
    text = (formula or "").strip()
    if not text.startswith("="):
        raise ValueError("a formula must start with '='")
    if len(text) > 500:
        raise ValueError("formula too long")
    for bad in ("[", "]", "|", "\\\\", "://"):
        if bad in text:
            raise ValueError(f"formula contains a forbidden sequence {bad!r} (external/DDE references are blocked)")
    name = ""
    in_string = False
    for ch in text[1:]:
        if ch == '"':
            in_string = not in_string
            name = ""
            continue
        if in_string:
            continue
        if ch.isalnum() or ch in "._":
            name += ch
            continue
        if ch == "(" and name and not name[0].isdigit():
            if name.upper() not in SAFE_FUNCTIONS:
                raise ValueError(f"function {name.upper()} is not allowed")
        name = ""
    return text


class _Text(str):
    """A user/AI supplied string: always stored as literal text, never as a formula."""


def _protect(value: Any) -> Any:
    if isinstance(value, str) and value.strip().startswith("="):
        return _Text(value)
    return value


def _assign(cell, value: Any) -> None:
    """Write a value. Formulas that already live in the sheet stay formulas; protected text never becomes one."""
    if isinstance(value, _Text):
        cell.value = str(value)
        cell.data_type = "s"
        return
    value = coerce(value)
    cell.value = value
    if isinstance(value, (date, datetime)):
        cell.number_format = "yyyy-mm-dd"


def safe_sheet_title(name: str, taken: set[str] | None = None) -> str:
    cleaned = "".join("_" if ch in SHEET_FORBIDDEN else ch for ch in (name or "Sheet")).strip().strip("'")[:31] or "Sheet"
    if taken is not None:
        base, counter = cleaned, 2
        while cleaned.lower() in {t.lower() for t in taken}:
            suffix = f" ({counter})"
            cleaned = base[: 31 - len(suffix)] + suffix
            counter += 1
    return cleaned


# ------------------------------------------------------------------ reading
def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def _delimiter(sample: str, filename: str) -> str:
    if filename.lower().endswith(".tsv"):
        return "\t"
    first = sample.split("\n", 1)[0]
    counts = {d: first.count(d) for d in (",", ";", "\t", "|")}
    best = max(counts, key=counts.get)
    return best if counts[best] else ","


def read_csv_rows(data: bytes, filename: str = "data.csv") -> tuple[list[list[Any]], str]:
    text = _decode(data)
    delimiter = _delimiter(text[:4096], filename)
    rows = [list(row) for row in csv.reader(io.StringIO(text), delimiter=delimiter)]
    return rows, delimiter


def write_csv_rows(rows: list[list[Any]], delimiter: str = ",") -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=delimiter, lineterminator="\n")
    for row in rows:
        out = []
        for value in row:
            value = jsonable(value)
            text = "" if value is None else str(value)
            if text[:1] in ("=", "+", "-", "@") and not _looks_numeric(text):
                text = "'" + text  # neutralise CSV formula injection
            out.append(text)
        writer.writerow(out)
    return buf.getvalue().encode("utf-8")


def _looks_numeric(text: str) -> bool:
    body = text[1:] if text[:1] in "+-" else text
    return bool(body) and body.replace(".", "", 1).isdigit()


def preview(data: bytes, filename: str, max_rows: int = 200, max_cols: int = 60) -> dict[str, Any]:
    if is_csv(filename):
        rows, delimiter = read_csv_rows(data, filename)
        width = max((len(r) for r in rows), default=0)
        clipped = [[coerce(v) if v != "" else None for v in r[:max_cols]] for r in rows[: max_rows + 1]]
        return {"format": "csv", "delimiter": delimiter, "sheets": [{
            "name": "data", "rows": [[jsonable(v) for v in r] for r in clipped],
            "total_rows": len(rows), "total_cols": width, "truncated": len(rows) > max_rows + 1 or width > max_cols,
        }]}
    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=False)
    sheets = []
    try:
        for ws in wb.worksheets:
            rows = []
            for row in ws.iter_rows(max_row=max_rows + 1, max_col=max_cols, values_only=True):
                rows.append([jsonable(v) for v in row])
            while rows and all(v is None for v in rows[-1]):
                rows.pop()
            width = 0
            for row in rows:
                for index in range(len(row) - 1, -1, -1):
                    if row[index] is not None:
                        width = max(width, index + 1)
                        break
            rows = [row[:width] for row in rows]
            total_rows = ws.max_row or len(rows)
            total_cols = max(width, min(ws.max_column or 0, max_cols) if width else 0)
            sheets.append({"name": ws.title, "rows": rows, "total_rows": total_rows, "total_cols": total_cols,
                           "truncated": (total_rows or 0) > max_rows + 1 or (total_cols or 0) > max_cols})
    finally:
        wb.close()
    return {"format": "xlsx", "sheets": sheets}


def validate_xlsx(data: bytes) -> None:
    wb = load_workbook(io.BytesIO(data), read_only=True)
    try:
        if not wb.sheetnames:
            raise ValueError("workbook has no sheets")
    finally:
        wb.close()


def validate_csv(data: bytes) -> None:
    read_csv_rows(data)


# ------------------------------------------------------------------ writing
def _style_header(ws, width: int) -> None:
    for col in range(1, width + 1):
        cell = ws.cell(row=1, column=col)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(vertical="center")


def _autosize(ws) -> None:
    widths: dict[int, int] = {}
    for row in ws.iter_rows(min_row=1, max_row=min(ws.max_row, 300)):
        for cell in row:
            if cell.value is not None:
                widths[cell.column] = max(widths.get(cell.column, 0), len(str(cell.value)))
    for col, width in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = max(8, min(48, width + 2))


def _fill_sheet(ws, columns: list[str], rows: list[list[Any]]) -> None:
    for col, name in enumerate(columns, start=1):
        _assign(ws.cell(row=1, column=col), _Text(str(name)))
    for offset, row in enumerate(rows, start=2):
        values = list(row)[: len(columns)] + [None] * max(0, len(columns) - len(row))
        for col, value in enumerate(values, start=1):
            _assign(ws.cell(row=offset, column=col), _protect(value))
    _style_header(ws, len(columns))
    ws.freeze_panes = "A2"
    if columns:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{max(1, len(rows) + 1)}"
    _autosize(ws)


def normalize_sheets(sheets: Any) -> list[dict[str, Any]]:
    """Clamp an LLM/JSON sheet spec into [{name, columns, rows}] (rectangular, bounded)."""
    if isinstance(sheets, dict):
        sheets = [sheets]
    out: list[dict[str, Any]] = []
    taken: set[str] = set()
    for raw in (sheets or [])[:12]:
        if not isinstance(raw, dict):
            continue
        columns = [str(c)[:120] for c in (raw.get("columns") or [])][:MAX_COLS]
        rows = [r for r in (raw.get("rows") or []) if isinstance(r, list)][:MAX_ROWS]
        if not columns and rows:
            columns = [f"Column {i + 1}" for i in range(max(len(r) for r in rows))]
        if not columns:
            continue
        name = safe_sheet_title(str(raw.get("name") or f"Sheet{len(out) + 1}"), taken)
        taken.add(name)
        out.append({"name": name, "columns": columns, "rows": [list(r)[: len(columns)] + [None] * max(0, len(columns) - len(r)) for r in rows]})
    if not out:
        raise ValueError("no usable sheet in the spec")
    return out


def build_workbook(sheets: Any, title: str = "") -> bytes:
    spec = normalize_sheets(sheets)
    wb = Workbook()
    for index, sheet in enumerate(spec):
        ws = wb.active if index == 0 else wb.create_sheet()
        ws.title = sheet["name"]
        _fill_sheet(ws, sheet["columns"], sheet["rows"])
    wb.properties.title = (title or spec[0]["name"])[:250]
    wb.properties.creator = "NEURONYX"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def blank_workbook(title: str = "Untitled") -> bytes:
    return build_workbook([{"name": "Sheet1", "columns": ["Item", "Value", "Notes"], "rows": []}], title)


# ----------------------------------------------------------- expressions
@dataclass(slots=True)
class Token:
    kind: str  # num | name | op | lparen | rparen | comma
    value: Any


def tokenize_expr(expr: str) -> list[Token]:
    tokens: list[Token] = []
    index = 0
    text = expr.strip()
    while index < len(text):
        ch = text[index]
        if ch.isspace():
            index += 1
            continue
        if ch.isdigit() or (ch == "." and index + 1 < len(text) and text[index + 1].isdigit()):
            start = index
            while index < len(text) and (text[index].isdigit() or text[index] == "."):
                index += 1
            literal = text[start:index]
            if literal.count(".") > 1:
                raise ValueError(f"bad number {literal!r}")
            tokens.append(Token("num", float(literal)))
            continue
        if ch in "[\"'`":
            close = {"[": "]", '"': '"', "'": "'", "`": "`"}[ch]
            end = text.find(close, index + 1)
            if end < 0:
                raise ValueError("unclosed column name")
            tokens.append(Token("name", text[index + 1 : end]))
            index = end + 1
            continue
        if ch.isalpha() or ch == "_":
            start = index
            while index < len(text) and (text[index].isalnum() or text[index] in "_."):
                index += 1
            tokens.append(Token("name", text[start:index]))
            continue
        if ch in "+-*/%^":
            tokens.append(Token("op", ch))
        elif ch == "(":
            tokens.append(Token("lparen", ch))
        elif ch == ")":
            tokens.append(Token("rparen", ch))
        elif ch == ",":
            tokens.append(Token("comma", ch))
        else:
            raise ValueError(f"unexpected character {ch!r} in expression")
        index += 1
    if not tokens:
        raise ValueError("empty expression")
    return tokens


FUNCTIONS = {"round", "abs", "min", "max", "sqrt"}


class ExprParser:
    """expr := term (('+'|'-') term)* ; term := power (('*'|'/'|'%') power)* ; power := unary ('^' unary)?
    unary := '-' unary | atom ; atom := num | name | func '(' args ')' | '(' expr ')'"""

    def __init__(self, tokens: list[Token]) -> None:
        self.tokens = tokens
        self.pos = 0
        self.names: set[str] = set()

    def peek(self) -> Token | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def take(self) -> Token:
        token = self.peek()
        if token is None:
            raise ValueError("unexpected end of expression")
        self.pos += 1
        return token

    def parse(self):
        node = self.expr()
        if self.peek() is not None:
            raise ValueError(f"unexpected {self.peek().value!r}")
        return node

    def expr(self):
        node = self.term()
        while self.peek() is not None and self.peek().kind == "op" and self.peek().value in "+-":
            node = ("bin", self.take().value, node, self.term())
        return node

    def term(self):
        node = self.power()
        while self.peek() is not None and self.peek().kind == "op" and self.peek().value in "*/%":
            node = ("bin", self.take().value, node, self.power())
        return node

    def power(self):
        node = self.unary()
        if self.peek() is not None and self.peek().kind == "op" and self.peek().value == "^":
            self.take()
            node = ("bin", "^", node, self.unary())
        return node

    def unary(self):
        token = self.peek()
        if token is not None and token.kind == "op" and token.value == "-":
            self.take()
            return ("neg", self.unary())
        return self.atom()

    def atom(self):
        token = self.take()
        if token.kind == "num":
            return ("num", token.value)
        if token.kind == "lparen":
            node = self.expr()
            if self.take().kind != "rparen":
                raise ValueError("missing ')'")
            return node
        if token.kind == "name":
            nxt = self.peek()
            if nxt is not None and nxt.kind == "lparen" and token.value.lower() in FUNCTIONS:
                self.take()
                args = [self.expr()]
                while self.peek() is not None and self.peek().kind == "comma":
                    self.take()
                    args.append(self.expr())
                if self.take().kind != "rparen":
                    raise ValueError("missing ')' after function arguments")
                return ("call", token.value.lower(), args)
            self.names.add(token.value)
            return ("col", token.value)
        raise ValueError(f"unexpected {token.value!r}")


def compile_expr(expr: str) -> tuple[Any, set[str]]:
    parser = ExprParser(tokenize_expr(expr))
    return parser.parse(), parser.names


def _num(value: Any) -> float | None:
    value = coerce(value)
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def evaluate(node, row: dict[str, Any]) -> float | None:
    kind = node[0]
    if kind == "num":
        return node[1]
    if kind == "col":
        return _num(row.get(node[1].lower()))
    if kind == "neg":
        inner = evaluate(node[1], row)
        return None if inner is None else -inner
    if kind == "call":
        args = [evaluate(arg, row) for arg in node[2]]
        if any(a is None for a in args):
            return None
        name = node[1]
        if name == "round":
            return round(args[0], int(args[1]) if len(args) > 1 else 0)
        if name == "abs":
            return abs(args[0])
        if name == "min":
            return min(args)
        if name == "max":
            return max(args)
        if name == "sqrt":
            return math.sqrt(args[0]) if args[0] >= 0 else None
    left, right = evaluate(node[2], row), evaluate(node[3], row)
    if left is None or right is None:
        return None
    op = node[1]
    if op == "+":
        return left + right
    if op == "-":
        return left - right
    if op == "*":
        return left * right
    if op == "/":
        return None if right == 0 else left / right
    if op == "%":
        return None if right == 0 else left % right
    if op == "^":
        try:
            result = left ** right
        except (OverflowError, ZeroDivisionError):
            return None
        return result if isinstance(result, float) and not math.isnan(result) else (float(result) if not isinstance(result, complex) else None)
    raise ValueError(f"unknown operator {op}")


# ------------------------------------------------------------- operations
CMPS = ("==", "!=", ">", "<", ">=", "<=", "contains", "startswith")


@dataclass(slots=True)
class SheetModel:
    columns: list[str]
    rows: int  # data rows (excluding header)


@dataclass(slots=True)
class BookModel:
    sheets: dict[str, SheetModel] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)

    def find(self, name: Any) -> str | None:
        if not isinstance(name, str):
            return self.order[0] if len(self.order) == 1 and name is None else None
        for title in self.order:
            if title.lower() == name.strip().lower():
                return title
        return None


def _col_index(columns: list[str], ref: Any) -> int | None:
    """Column by header text (case-insensitive) or by letter ('C'). Returns 0-based index."""
    if not isinstance(ref, str) or not ref.strip():
        return None
    wanted = ref.strip().lower()
    for index, name in enumerate(columns):
        if str(name).strip().lower() == wanted:
            return index
    letters = ref.strip().upper()
    if 1 <= len(letters) <= 3 and all("A" <= ch <= "Z" for ch in letters):
        col = 0
        for ch in letters:
            col = col * 26 + (ord(ch) - 64)
        if col <= len(columns):
            return col - 1
    return None


def _model_from_rows(name: str, rows: list[list[Any]]) -> SheetModel:
    header = [str(v) if v is not None else "" for v in (rows[0] if rows else [])]
    return SheetModel(header, max(0, len(rows) - 1))


def dry_run(model: BookModel, ops: Any) -> list[dict[str, Any]]:
    if not isinstance(ops, list) or not ops:
        raise OpError("ops must be a non-empty list")
    if len(ops) > MAX_OPS:
        raise OpError(f"too many ops (max {MAX_OPS})")
    problems: list[str] = []
    cleaned: list[dict[str, Any]] = []
    for number, raw in enumerate(ops, start=1):
        if not isinstance(raw, dict):
            problems.append(f"op {number}: must be an object")
            continue
        op = dict(raw)
        kind = op.get("op")
        label = f"op {number} ({kind})"
        if kind in ("add_sheet", "rename_sheet", "delete_sheet"):
            if kind == "add_sheet":
                name = str(op.get("name") or "").strip()
                if not name or any(ch in SHEET_FORBIDDEN for ch in name) or len(name) > 31:
                    problems.append(f"{label}: invalid sheet name {name!r}")
                elif model.find(name):
                    problems.append(f"{label}: sheet {name!r} already exists")
                else:
                    columns = [str(c) for c in (op.get("columns") or [])]
                    rows = op.get("rows") or []
                    if not isinstance(rows, list) or any(not isinstance(r, list) for r in rows):
                        problems.append(f"{label}: rows must be a list of lists")
                        continue
                    model.sheets[name] = SheetModel(columns, len(rows))
                    model.order.append(name)
            elif kind == "rename_sheet":
                current = model.find(op.get("from"))
                target = str(op.get("to") or "").strip()
                if current is None:
                    problems.append(f"{label}: no sheet {op.get('from')!r}")
                elif not target or any(ch in SHEET_FORBIDDEN for ch in target) or len(target) > 31:
                    problems.append(f"{label}: invalid sheet name {target!r}")
                elif model.find(target) and model.find(target) != current:
                    problems.append(f"{label}: sheet {target!r} already exists")
                else:
                    model.sheets[target] = model.sheets.pop(current)
                    model.order[model.order.index(current)] = target
                    op["from"] = current
            else:
                current = model.find(op.get("name"))
                if current is None:
                    problems.append(f"{label}: no sheet {op.get('name')!r}")
                elif len(model.order) == 1:
                    problems.append(f"{label}: cannot delete the only sheet")
                else:
                    model.order.remove(current)
                    model.sheets.pop(current)
                    op["name"] = current
            cleaned.append(op)
            continue
        sheet_name = model.find(op.get("sheet")) if op.get("sheet") is not None else (model.order[0] if model.order else None)
        if sheet_name is None:
            problems.append(f"{label}: no sheet {op.get('sheet')!r} (have: {', '.join(model.order)})")
            continue
        op["sheet"] = sheet_name
        sheet = model.sheets[sheet_name]
        if kind in ("set_cell", "set_formula"):
            try:
                row, col = parse_cell(str(op.get("cell", "")))
            except ValueError as exc:
                problems.append(f"{label}: {exc}")
                continue
            if kind == "set_formula":
                try:
                    op["formula"] = check_formula(str(op.get("formula", "")))
                except ValueError as exc:
                    problems.append(f"{label}: {exc}")
                    continue
            if row == 1 and col > len(sheet.columns):
                sheet.columns += [""] * (col - len(sheet.columns))
            sheet.rows = max(sheet.rows, row - 1)
        elif kind == "append_rows":
            rows = op.get("rows")
            if not isinstance(rows, list) or not rows or any(not isinstance(r, list) for r in rows):
                problems.append(f"{label}: rows must be a non-empty list of lists")
                continue
            if sheet.rows + len(rows) > MAX_ROWS:
                problems.append(f"{label}: sheet would exceed {MAX_ROWS} rows")
                continue
            sheet.rows += len(rows)
        elif kind == "delete_rows":
            rows = op.get("rows")
            if not isinstance(rows, list) or not rows or any(isinstance(r, bool) or not isinstance(r, int) for r in rows):
                problems.append(f"{label}: rows must be a list of row numbers")
                continue
            bad = [r for r in rows if not 2 <= r <= sheet.rows + 1]
            if bad:
                problems.append(f"{label}: rows {bad[:5]} are outside 2..{sheet.rows + 1} (row 1 is the header)")
                continue
            sheet.rows -= len(set(rows))
        elif kind == "add_column":
            name = str(op.get("name") or "").strip()
            if not name:
                problems.append(f"{label}: needs a column name")
                continue
            if _col_index(sheet.columns, name) is not None and name.lower() in [c.lower() for c in sheet.columns]:
                problems.append(f"{label}: column {name!r} already exists")
                continue
            if "expr" in op:
                try:
                    _tree, names = compile_expr(str(op["expr"]))
                except ValueError as exc:
                    problems.append(f"{label}: {exc}")
                    continue
                missing = [n for n in names if _col_index(sheet.columns, n) is None]
                if missing:
                    problems.append(f"{label}: unknown column(s) {missing} (have: {sheet.columns})")
                    continue
            elif isinstance(op.get("values"), list):
                if len(op["values"]) > sheet.rows:
                    problems.append(f"{label}: {len(op['values'])} values for {sheet.rows} rows")
                    continue
            else:
                problems.append(f"{label}: needs 'expr' or 'values'")
                continue
            if len(sheet.columns) >= MAX_COLS:
                problems.append(f"{label}: too many columns")
                continue
            sheet.columns.append(name)
        elif kind == "insert_rows":
            before = op.get("before")
            values = op.get("rows")
            if values is not None and (not isinstance(values, list) or any(not isinstance(r, list) for r in values)):
                problems.append(f"{label}: rows must be a list of lists")
                continue
            count = len(values) if values else op.get("count", 1)
            if isinstance(before, bool) or not isinstance(before, int) or not 2 <= before <= sheet.rows + 2:
                problems.append(f"{label}: 'before' must be a row number 2..{sheet.rows + 2} (row 1 is the header)")
                continue
            if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= MAX_INSERT_ROWS:
                problems.append(f"{label}: count must be 1..{MAX_INSERT_ROWS}")
                continue
            if sheet.rows + count > MAX_ROWS:
                problems.append(f"{label}: sheet would exceed {MAX_ROWS} rows")
                continue
            op["count"] = count
            sheet.rows += count
        elif kind == "insert_column":
            if len(sheet.columns) >= MAX_COLS:
                problems.append(f"{label}: too many columns")
                continue
            before = op.get("before")
            if before is None:
                index = len(sheet.columns)
            elif isinstance(before, int) and not isinstance(before, bool):
                index = before - 1
            else:
                found = _col_index(sheet.columns, before)
                index = found if found is not None else -1
                if found is None and isinstance(before, str) and before.strip().upper() == get_column_letter(len(sheet.columns) + 1):
                    index = len(sheet.columns)  # the letter just after the last column = append
            if not 0 <= index <= len(sheet.columns):
                problems.append(f"{label}: 'before' {before!r} is not a column (have: {sheet.columns})")
                continue
            name = " ".join(str(op.get("name") or "").split())[:120]
            taken = {c.lower() for c in sheet.columns}
            if name and name.lower() in taken:
                problems.append(f"{label}: column {name!r} already exists")
                continue
            if not name:
                counter = 1
                while f"column {counter}" in taken:
                    counter += 1
                name = f"Column {counter}"
            values = op.get("values")
            if values is not None and (not isinstance(values, list) or len(values) > sheet.rows):
                problems.append(f"{label}: values must be a list of at most {sheet.rows} items")
                continue
            op["name"], op["_at"] = name, index
            sheet.columns.insert(index, name)
        elif kind in ("rename_column", "delete_column", "sort", "filter_rows"):
            ref = op.get("from") if kind == "rename_column" else op.get("name") if kind == "delete_column" else op.get("by") if kind == "sort" else op.get("column")
            index = _col_index(sheet.columns, ref)
            if index is None:
                problems.append(f"{label}: unknown column {ref!r} (have: {sheet.columns})")
                continue
            op["_col"] = index
            if kind == "rename_column":
                target = str(op.get("to") or "").strip()
                if not target:
                    problems.append(f"{label}: needs 'to'")
                    continue
                sheet.columns[index] = target
            elif kind == "delete_column":
                sheet.columns.pop(index)
            elif kind == "filter_rows":
                if op.get("cmp", "==") not in CMPS:
                    problems.append(f"{label}: cmp must be one of {CMPS}")
                    continue
        else:
            problems.append(f"op {number}: unknown op {kind!r}")
            continue
        cleaned.append(op)
    if problems:
        raise OpError(problems)
    return cleaned


def _sort_key(value: Any):
    value = coerce(value)
    if value is None:
        return (2, 0)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return (0, float(value))
    if isinstance(value, (date, datetime)):
        return (0, datetime.combine(value, time()).timestamp() if isinstance(value, date) and not isinstance(value, datetime) else value.timestamp())
    return (1, str(value).lower())


def _matches(value: Any, cmp: str, target: Any) -> bool:
    left = coerce(value)
    right = coerce(target)
    if cmp in ("contains", "startswith"):
        text, needle = str(left or "").lower(), str(right or "").lower()
        return needle in text if cmp == "contains" else text.startswith(needle)
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        a, b = float(left), float(right)
    else:
        a, b = str(left if left is not None else "").lower(), str(right if right is not None else "").lower()
    return {"==": a == b, "!=": a != b, ">": a > b, "<": a < b, ">=": a >= b, "<=": a <= b}[cmp]


def _apply_table_op(header: list[Any], data: list[list[Any]], op: dict[str, Any]) -> tuple[list[Any], list[list[Any]]]:
    """Column/row ops on a plain header+rows table (shared by xlsx and csv)."""
    kind = op["op"]
    width = len(header)
    data = [list(r) + [None] * (width - len(r)) for r in data]
    if kind == "append_rows":
        data += [[_protect(v) for v in list(r)[:width]] + [None] * max(0, width - len(r)) for r in op["rows"]]
    elif kind == "delete_rows":
        drop = {r - 2 for r in op["rows"]}
        data = [row for index, row in enumerate(data) if index not in drop]
    elif kind == "add_column":
        if "expr" in op:
            tree, _names = compile_expr(str(op["expr"]))
            keys = [str(h).strip().lower() for h in header]
            out = []
            for row in data:
                values = dict(zip(keys, row))
                for letter_index in range(width):
                    values.setdefault(get_column_letter(letter_index + 1).lower(), row[letter_index])
                result = evaluate(tree, values)
                out.append(None if result is None else round(result, 10))
        else:
            out = [_protect(v) for v in op["values"]] + [None] * (len(data) - len(op["values"]))
        header = header + [op["name"]]
        data = [row + [value] for row, value in zip(data, out)]
    elif kind == "insert_rows":
        width = len(header)
        given = op.get("rows") or []
        fresh = [[_protect(v) for v in list(r)[:width]] + [None] * max(0, width - len(r)) for r in given] if given else [[None] * width for _ in range(op["count"])]
        at = op["before"] - 2
        data = data[:at] + fresh + data[at:]
    elif kind == "insert_column":
        index = op["_at"]
        values = [_protect(v) for v in (op.get("values") or [])]
        values += [None] * (len(data) - len(values))
        header = header[:index] + [op["name"]] + header[index:]
        data = [row[:index] + [value] + row[index:] for row, value in zip(data, values)]
    elif kind == "rename_column":
        header = list(header)
        header[op["_col"]] = op["to"]
    elif kind == "delete_column":
        index = op["_col"]
        header = header[:index] + header[index + 1 :]
        data = [row[:index] + row[index + 1 :] for row in data]
    elif kind == "sort":
        index = op["_col"]
        data = sorted(data, key=lambda row: _sort_key(row[index]), reverse=bool(op.get("descending")))
        if op.get("descending"):  # keep blanks last
            data = [r for r in data if coerce(r[index]) is not None] + [r for r in data if coerce(r[index]) is None]
    elif kind == "filter_rows":
        index = op["_col"]
        data = [row for row in data if _matches(row[index], op.get("cmp", "=="), op.get("value"))]
    return header, data


def _sheet_table(ws) -> tuple[list[Any], list[list[Any]]]:
    rows = [list(r) for r in ws.iter_rows(values_only=True)]
    while rows and all(v is None for v in rows[-1]):
        rows.pop()
    if not rows:
        return [], []
    width = max(len(r) for r in rows)
    header = list(rows[0]) + [None] * (width - len(rows[0]))
    while header and header[-1] is None and all((len(r) < len(header)) or r[len(header) - 1] is None for r in rows[1:]):
        header.pop()
    return header, [list(r)[: len(header)] for r in rows[1:]]


def _write_table(ws, header: list[Any], data: list[list[Any]]) -> None:
    old_rows, old_cols = ws.max_row, ws.max_column
    header_style = ws.cell(row=1, column=1)._style if ws.max_row >= 1 else None
    for col, value in enumerate(header, start=1):
        cell = ws.cell(row=1, column=col)
        if value is None:
            cell.value = None
        else:
            _assign(cell, _Text(str(value)))
        if header_style is not None and col > 1:
            cell._style = header_style
    for r, row in enumerate(data, start=2):
        for c, value in enumerate(row, start=1):
            _assign(ws.cell(row=r, column=c), value)
    for r in range(1, old_rows + 1):
        for c in range(1, old_cols + 1):
            if (r == 1 and c > len(header)) or (r > 1 and (r > len(data) + 1 or c > len(header))):
                ws.cell(row=r, column=c).value = None
    if header:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(header))}{max(1, len(data) + 1)}"


def apply_ops(data: bytes, filename: str, ops: Any) -> tuple[bytes, list[str]]:
    """Dry-run the whole batch, then apply it to an in-memory copy. Returns (new bytes, change log)."""
    log: list[str] = []
    if is_csv(filename):
        rows, delimiter = read_csv_rows(data, filename)
        model = BookModel({"data": _model_from_rows("data", rows)}, ["data"])
        for op in ops if isinstance(ops, list) else []:
            if isinstance(op, dict) and op.get("op") in ("add_sheet", "rename_sheet", "delete_sheet"):
                raise OpError("CSV files have exactly one sheet; convert to .xlsx for multiple sheets")
        cleaned = dry_run(model, [dict(o, sheet="data") if isinstance(o, dict) else o for o in ops] if isinstance(ops, list) else ops)
        header = list(rows[0]) if rows else []
        table = [list(r) for r in rows[1:]]
        for op in cleaned:
            if op["op"] in ("set_cell", "set_formula"):
                if op["op"] == "set_formula":
                    raise OpError("formulas are not supported in CSV files")
                row, col = parse_cell(op["cell"])
                grid = [header] + table
                while len(grid) < row:
                    grid.append([])
                target = grid[row - 1]
                target += [None] * max(0, col - len(target))
                target[col - 1] = op.get("value")
                header, table = grid[0], grid[1:]
            else:
                header, table = _apply_table_op(header, table, op)
            log.append(_describe(op))
        return write_csv_rows([header] + table, delimiter), log

    wb = load_workbook(io.BytesIO(data))
    model = BookModel()
    for ws in wb.worksheets:
        header, rows = _sheet_table(ws)
        model.sheets[ws.title] = SheetModel([str(h) if h is not None else "" for h in header], len(rows))
        model.order.append(ws.title)
    cleaned = dry_run(model, ops)
    for op in cleaned:
        kind = op["op"]
        if kind == "add_sheet":
            ws = wb.create_sheet(title=op["name"].strip())
            _fill_sheet(ws, [str(c) for c in op.get("columns") or []], op.get("rows") or [])
        elif kind == "rename_sheet":
            wb[op["from"]].title = op["to"].strip()
        elif kind == "delete_sheet":
            wb.remove(wb[op["name"]])
        elif kind in ("set_cell", "set_formula"):
            row, col = parse_cell(op["cell"])
            cell = wb[op["sheet"]].cell(row=row, column=col)
            if kind == "set_formula":
                cell.value = op["formula"]
            else:
                _assign(cell, _protect(op.get("value")))
        elif kind in ("insert_rows", "insert_column", "delete_rows", "delete_column"):
            _structural(wb, wb[op["sheet"]], op)
        else:
            ws = wb[op["sheet"]]
            header, rows = _sheet_table(ws)
            header, rows = _apply_table_op(header, rows, op)
            _write_table(ws, header, rows)
        log.append(_describe(op))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue(), log


# ------------------------------------------------ native row / column moves
def _split_ref_part(part: str) -> tuple[str, int | None, bool, bool] | None:
    """'$B$12' -> ('B', 12, col_abs, row_abs); 'B' / '12' for whole column / row ranges. No regex."""
    i = 0
    col_abs = row_abs = False
    if part.startswith("$"):
        col_abs = True
        i = 1
    j = i
    while j < len(part) and part[j].isalpha():
        j += 1
    letters = part[i:j]
    k = j
    if part[k:k + 1] == "$":
        row_abs = True
        k += 1
    digits = part[k:]
    if digits and not digits.isdigit():
        return None
    if not letters and col_abs and digits:  # "$5" = absolute whole-row reference
        col_abs, row_abs = False, True
    if not letters and not digits:
        return None
    if letters and (len(letters) > 3 or not letters.isascii()):
        return None
    return letters.upper(), int(digits) if digits else None, col_abs, row_abs


def _join_ref_part(letters: str, row: int | None, col_abs: bool, row_abs: bool) -> str:
    return f"{'$' if col_abs and letters else ''}{letters}{'$' if row_abs and row is not None else ''}{'' if row is None else row}"


def _shift_index(value: int, at: int, delta: int, end: bool, single: bool) -> int | None:
    """New 1-based index after inserting (delta > 0) or deleting (delta < 0) at ``at``. None = #REF!."""
    if delta > 0:
        return value + delta if value >= at else value
    last = at - delta - 1  # deleted block at..last
    if value < at:
        return value
    if value > last:
        return value + delta
    if single:
        return None
    return at - 1 if end else at


def _shift_range(ref: str, axis: str, at: int, delta: int) -> str | None:
    parts = ref.split(":")
    if len(parts) > 2:
        return ref
    parsed = [_split_ref_part(p) for p in parts]
    if any(p is None for p in parsed):
        return ref  # a name or something we do not understand: leave it alone
    if len(parsed) == 1 and (parsed[0][1] is None or not parsed[0][0]):
        return ref  # a bare name / number is not a cell reference
    single = len(parsed) == 1
    out = []
    for position, (letters, row, col_abs, row_abs) in enumerate(parsed):
        end = position == 1
        if axis == "row" and row is not None:
            row = _shift_index(row, at, delta, end, single)
            if row is None:
                return None
        elif axis == "col" and letters:
            col = _shift_index(column_index_from_string(letters), at, delta, end, single)
            if col is None:
                return None
            letters = get_column_letter(col) if col >= 1 else ""
            if not letters:
                return None
        out.append((letters, row, col_abs, row_abs))
    if not single:
        (l1, r1, _a, _b), (l2, r2, _c, _d) = out
        if (axis == "row" and r1 is not None and r2 is not None and r2 < r1) or (
            axis == "col" and l1 and l2 and column_index_from_string(l2) < column_index_from_string(l1)
        ):
            return None  # the whole range was deleted
    return ":".join(_join_ref_part(*item) for item in out)


def shift_formula(formula: str, *, home: str, target: str, axis: str, at: int, delta: int) -> str:
    """Rewrite references to sheet ``target`` in a formula that lives on sheet ``home``."""
    if not isinstance(formula, str) or not formula.startswith("="):
        return formula
    try:
        tokens = Tokenizer(formula)
    except Exception:
        return formula
    changed = False
    for token in tokens.items:
        if token.type != XlToken.OPERAND or token.subtype != XlToken.RANGE:
            continue
        value = token.value
        sheet, bang, ref = value.rpartition("!")
        if bang:
            name = sheet[1:-1].replace("''", "'") if sheet.startswith("'") and sheet.endswith("'") else sheet
            if name.lower() != target.lower():
                continue
        elif home.lower() != target.lower():
            continue
        shifted = _shift_range(ref, axis, at, delta)
        new_value = f"{sheet}{bang}{shifted}" if shifted is not None else "#REF!"
        if new_value != value:
            token.value = new_value
            changed = True
    return tokens.render() if changed else formula


def _shift_workbook_formulas(wb, target: str, axis: str, at: int, delta: int) -> None:
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                value = cell.value
                if isinstance(value, str) and value.startswith("=") and cell.data_type == "f":
                    cell.value = shift_formula(value, home=ws.title, target=target, axis=axis, at=at, delta=delta)


def _blocks(numbers: list[int]) -> list[tuple[int, int]]:
    """[5, 6, 9] -> [(9, 1), (5, 2)]: contiguous (start, length) blocks, highest first."""
    out: list[tuple[int, int]] = []
    for value in sorted(set(numbers), reverse=True):
        if out and out[-1][0] - 1 == value:
            out[-1] = (value, out[-1][1] + 1)
        else:
            out.append((value, 1))
    return out


def _refresh_filter(ws) -> None:
    if ws.auto_filter.ref:
        ws.auto_filter.ref = f"A1:{get_column_letter(max(1, ws.max_column))}{max(1, ws.max_row)}"


def _structural(wb, ws, op: dict[str, Any]) -> None:
    from copy import copy

    kind = op["op"]
    if kind == "insert_rows":
        at, count = op["before"], op["count"]
        _shift_workbook_formulas(wb, ws.title, "row", at, count)
        ws.insert_rows(at, count)
        style_row = at - 1 if at > 2 else at + count  # copy the look of the neighbouring data row
        width = max(1, ws.max_column)
        for r in range(at, at + count):
            for c in range(1, width + 1):
                source = ws.cell(row=style_row, column=c)
                if source.has_style and style_row != 1:
                    ws.cell(row=r, column=c)._style = copy(source._style)
        for offset, values in enumerate(op.get("rows") or []):
            for c, value in enumerate(list(values)[:width], start=1):
                _assign(ws.cell(row=at + offset, column=c), _protect(value))
    elif kind == "delete_rows":
        for start, length in _blocks(op["rows"]):
            ws.delete_rows(start, length)
            _shift_workbook_formulas(wb, ws.title, "row", start, -length)
    elif kind == "insert_column":
        at = op["_at"] + 1
        _shift_workbook_formulas(wb, ws.title, "col", at, 1)
        widths = {letter: dim.width for letter, dim in ws.column_dimensions.items()}
        ws.insert_cols(at)
        for letter, width in widths.items():  # column widths do not travel with insert_cols
            index = column_index_from_string(letter)
            if index >= at and width:
                ws.column_dimensions[get_column_letter(index + 1)].width = width
        neighbour = at - 1 if at > 1 else at + 1
        header = ws.cell(row=1, column=at)
        if ws.cell(row=1, column=neighbour).has_style:
            header._style = copy(ws.cell(row=1, column=neighbour)._style)
        _assign(header, _Text(op["name"]))
        for r, value in enumerate(op.get("values") or [], start=2):
            _assign(ws.cell(row=r, column=at), _protect(value))
    elif kind == "delete_column":
        at = op["_col"] + 1
        ws.delete_cols(at)
        _shift_workbook_formulas(wb, ws.title, "col", at, -1)
    _refresh_filter(ws)


def _describe(op: dict[str, Any]) -> str:
    kind = op["op"]
    if kind in ("set_cell", "set_formula"):
        return f"{op['sheet']}!{op['cell']} set"
    if kind == "append_rows":
        return f"{len(op['rows'])} row(s) appended to {op['sheet']}"
    if kind == "delete_rows":
        return f"{len(op['rows'])} row(s) deleted from {op['sheet']}"
    if kind == "insert_rows":
        return f"{op['count']} row(s) inserted before row {op['before']} in {op['sheet']}"
    if kind == "insert_column":
        return f"column {op['name']!r} inserted at {get_column_letter(op['_at'] + 1)} in {op['sheet']}"
    if kind == "add_column":
        return f"column {op['name']!r} added to {op['sheet']}"
    if kind == "rename_column":
        return f"column renamed to {op['to']!r}"
    if kind == "delete_column":
        return f"column {op.get('name')!r} deleted"
    if kind == "sort":
        return f"{op['sheet']} sorted by {op['by']!r}{' (desc)' if op.get('descending') else ''}"
    if kind == "filter_rows":
        return f"{op['sheet']} filtered: {op['column']} {op.get('cmp', '==')} {op.get('value')!r}"
    if kind == "add_sheet":
        return f"sheet {op['name']!r} added"
    if kind == "rename_sheet":
        return f"sheet {op['from']!r} renamed to {op['to']!r}"
    if kind == "delete_sheet":
        return f"sheet {op['name']!r} deleted"
    return kind
