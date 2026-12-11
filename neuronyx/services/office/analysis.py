"""Spreadsheet analysis with pandas: column profiling + ranked insights + chart specs.

The numbers come from pandas (never from the LLM); the LLM only writes the narrative on top
(``TASK_ID: sheet_insights``). Chart specs are rendered client-side by ``static/src/js/charts.js``:

  scatter   {type, title, subtitle, x, y, points: [[x, y]], trend: {slope, intercept}, r}
  line      {type, title, subtitle, x (kind time|number), y, points: [[iso|number, y]], period}
  bar       {type, title, subtitle, x, y, categories: [...], values: [...]}
  histogram {type, title, subtitle, x, y, bins: [[lo, hi, count]], outliers}
"""

from __future__ import annotations

import io
import math
from typing import Any

import numpy as np
import pandas as pd

from .excel import is_csv, read_csv_rows

MAX_ANALYZE_ROWS = 200_000
MAX_NUMERIC = 14
MAX_POINTS = 400
MEASURE_WORDS = ("revenue", "sales", "amount", "total", "profit", "income", "spend", "cost", "price", "value", "qty", "quantity",
                 "units", "count", "volume", "orders", "budget")
RATE_WORDS = ("rate", "avg", "average", "mean", "price", "temperature", "temp", "score", "percent", "pct", "ratio", "%", "per ")


def _clean(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        number = float(value)
        return None if math.isnan(number) or math.isinf(number) else round(number, 6)
    if isinstance(value, (pd.Timestamp,)):
        return value.isoformat()
    if isinstance(value, np.bool_):
        return bool(value)
    return value


def load_frame(data: bytes, filename: str, sheet: str | None = None) -> tuple[pd.DataFrame, list[str], str]:
    """Read a CSV or one sheet of an xlsx into a DataFrame. Returns (frame, sheet names, chosen sheet)."""
    if is_csv(filename):
        rows, _delim = read_csv_rows(data, filename)
        if not rows:
            return pd.DataFrame(), ["data"], "data"
        header = [str(h).strip() or f"col{i + 1}" for i, h in enumerate(rows[0])]
        body = [r + [None] * (len(header) - len(r)) for r in rows[1 : MAX_ANALYZE_ROWS + 1]]
        frame = pd.DataFrame([r[: len(header)] for r in body], columns=_dedupe(header))
        return frame.replace("", None), ["data"], "data"
    book = pd.ExcelFile(io.BytesIO(data), engine="openpyxl")
    names = [str(n) for n in book.sheet_names]
    chosen = sheet if sheet in names else names[0]
    frame = book.parse(chosen, nrows=MAX_ANALYZE_ROWS)
    frame.columns = _dedupe([str(c).strip() if not str(c).startswith("Unnamed") else f"col{i + 1}" for i, c in enumerate(frame.columns)])
    return frame, names, chosen


def _dedupe(names: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    out = []
    for name in names:
        if name in seen:
            seen[name] += 1
            out.append(f"{name} ({seen[name]})")
        else:
            seen[name] = 1
            out.append(name)
    return out


# ------------------------------------------------------------------ typing
def _as_numeric(series: pd.Series) -> pd.Series | None:
    if pd.api.types.is_bool_dtype(series):
        return None
    if pd.api.types.is_numeric_dtype(series):
        return pd.to_numeric(series, errors="coerce")
    if not (pd.api.types.is_object_dtype(series) or pd.api.types.is_string_dtype(series)):
        return None
    text = series.dropna().astype(str).str.strip()
    text = text[text != ""]
    if text.empty:
        return None
    cleaned = text.str.replace(",", "", regex=False).str.removeprefix("$").str.removesuffix("%")
    parsed = pd.to_numeric(cleaned, errors="coerce")
    if parsed.notna().mean() < 0.9:
        return None
    full = series.astype(str).str.strip().str.replace(",", "", regex=False).str.removeprefix("$").str.removesuffix("%")
    return pd.to_numeric(full.where(series.notna(), None), errors="coerce")


def _as_datetime(series: pd.Series) -> pd.Series | None:
    if pd.api.types.is_datetime64_any_dtype(series):
        return series
    if not (pd.api.types.is_object_dtype(series) or pd.api.types.is_string_dtype(series)):
        return None
    sample = series.dropna().astype(str).str.strip()
    if sample.empty or sample.str.len().median() < 6:
        return None
    parsed = pd.to_datetime(sample.head(500), errors="coerce", format="mixed")
    if parsed.notna().mean() < 0.85:
        return None
    return pd.to_datetime(series.where(series.notna(), None), errors="coerce", format="mixed")


def profile(frame: pd.DataFrame) -> tuple[list[dict[str, Any]], dict[str, pd.Series], dict[str, pd.Series], list[str]]:
    columns: list[dict[str, Any]] = []
    numeric: dict[str, pd.Series] = {}
    dates: dict[str, pd.Series] = {}
    categories: list[str] = []
    rows = len(frame)
    for name in frame.columns:
        series = frame[name]
        info: dict[str, Any] = {"name": name, "missing": int(series.isna().sum()), "unique": int(series.nunique(dropna=True))}
        as_date = _as_datetime(series)
        as_num = None if as_date is not None else _as_numeric(series)
        if as_date is not None:
            dates[name] = as_date
            valid = as_date.dropna()
            info.update(kind="date", min=_clean(valid.min()) if not valid.empty else None, max=_clean(valid.max()) if not valid.empty else None)
        elif as_num is not None:
            numeric[name] = as_num
            valid = as_num.dropna()
            info.update(kind="number", **({
                "mean": _clean(valid.mean()), "median": _clean(valid.median()), "std": _clean(valid.std()),
                "min": _clean(valid.min()), "max": _clean(valid.max()), "sum": _clean(valid.sum()),
            } if not valid.empty else {}))
        else:
            unique = info["unique"]
            if 2 <= unique <= 60 and unique <= max(2, rows * 0.6):
                categories.append(name)
                info["kind"] = "category"
                top = series.dropna().astype(str).value_counts().head(5)
                info["top"] = [[str(k), int(v)] for k, v in top.items()]
            else:
                info["kind"] = "text"
        columns.append(info)
    return columns, numeric, dates, categories


# ------------------------------------------------------------------ insights
def _fmt(value: float | None) -> str:
    if value is None:
        return "n/a"
    magnitude = abs(value)
    if magnitude >= 1_000_000:
        return f"{value / 1_000_000:.2f}M"
    if magnitude >= 10_000:
        return f"{value / 1000:.1f}K"
    if magnitude >= 100:
        return f"{value:,.0f}"
    if magnitude >= 1:
        return f"{value:,.2f}"
    return f"{value:.3g}"


def _sample(points: list[list[Any]], limit: int = MAX_POINTS) -> list[list[Any]]:
    if len(points) <= limit:
        return points
    step = len(points) / limit
    return [points[int(i * step)] for i in range(limit)]


def correlation_insights(numeric: dict[str, pd.Series]) -> list[dict[str, Any]]:
    names = list(numeric)[:MAX_NUMERIC]
    if len(names) < 2:
        return []
    frame = pd.DataFrame({n: numeric[n] for n in names})
    corr = frame.corr(method="pearson", min_periods=8)
    found = []
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            r = corr.loc[a, b]
            if r is None or pd.isna(r) or abs(r) < 0.6:
                continue
            pair = frame[[a, b]].dropna()
            if len(pair) < 8 or pair[a].nunique() < 3 or pair[b].nunique() < 3:
                continue
            slope, intercept = np.polyfit(pair[a].to_numpy(dtype=float), pair[b].to_numpy(dtype=float), 1)
            direction = "rises" if r > 0 else "falls"
            strength = "very strong" if abs(r) >= 0.85 else "strong"
            found.append({
                "kind": "correlation",
                "score": round(abs(float(r)) * 100, 2),
                "title": f"{a} and {b} move together (r = {r:.2f})",
                "text": f"{strength.capitalize()} {'positive' if r > 0 else 'negative'} correlation: as {a} rises, {b} {direction} "
                        f"(about {_fmt(abs(float(slope)))} {b} per unit of {a}, n = {len(pair)}). Correlation is not causation.",
                "chart": {
                    "type": "scatter",
                    "title": f"{b} vs {a}",
                    "subtitle": f"Pearson r = {r:.2f} · least-squares fit · n = {len(pair)}",
                    "x": {"label": a, "kind": "number"},
                    "y": {"label": b, "kind": "number"},
                    "points": _sample([[_clean(x), _clean(y)] for x, y in pair.itertuples(index=False)]),
                    "trend": {"slope": _clean(slope), "intercept": _clean(intercept)},
                    "r": _clean(r),
                },
            })
    found.sort(key=lambda item: item["score"], reverse=True)
    return found[:3]


def _period(span_days: float) -> tuple[str, str]:
    if span_days <= 120:
        return "D", "day"
    if span_days <= 3 * 365:
        return "MS", "month"
    return "YS", "year"


def trend_insights(dates: dict[str, pd.Series], numeric: dict[str, pd.Series]) -> list[dict[str, Any]]:
    if not dates or not numeric:
        return []
    date_name = next(iter(dates))
    stamps = dates[date_name]
    found = []
    for value_name in list(numeric)[:4]:
        frame = pd.DataFrame({"t": stamps, "v": numeric[value_name]}).dropna()
        if len(frame) < 6:
            continue
        span = (frame["t"].max() - frame["t"].min()).total_seconds() / 86400
        if span <= 0:
            continue
        freq, unit = _period(span)
        use_mean = any(word in value_name.lower() for word in RATE_WORDS)
        grouped = frame.set_index("t").sort_index()["v"].resample(freq)
        series = (grouped.mean() if use_mean else grouped.sum()).dropna()
        if not use_mean:
            series = series[grouped.count().reindex(series.index).fillna(0) > 0]
        if len(series) < 4:
            continue
        y = series.to_numpy(dtype=float)
        x = np.arange(len(y), dtype=float)
        slope, intercept = np.polyfit(x, y, 1)
        first, last = float(y[0]), float(y[-1])
        fitted_first, fitted_last = float(intercept), float(intercept + slope * (len(y) - 1))
        base = abs(fitted_first) if abs(fitted_first) > 1e-9 else (abs(first) if abs(first) > 1e-9 else None)
        change = (fitted_last - fitted_first) / base * 100 if base else None
        if change is None or abs(change) < 10:
            continue
        r2 = float(np.corrcoef(x, y)[0, 1] ** 2) if np.std(y) > 0 else 0.0
        if r2 < 0.25 and abs(change) < 30:
            continue  # noisy series: no trend worth reporting
        verb = "grew" if change > 0 else "declined"
        agg = "average" if use_mean else "total"
        found.append({
            "kind": "trend",
            "score": round(min(100.0, abs(change)) * 0.6 + r2 * 40, 2),
            "title": f"{value_name} {verb} {abs(change):.0f}% over the period",
            "text": f"Per-{unit} {agg} {value_name} {verb} by about {abs(change):.0f}% from {series.index[0]:%b %Y} to "
                    f"{series.index[-1]:%b %Y} (trend fit R² = {r2:.2f}; first {_fmt(first)}, last {_fmt(last)}).",
            "chart": {
                "type": "line",
                "title": f"{value_name} per {unit} ({agg})",
                "subtitle": f"{len(series)} {unit}s · {series.index[0]:%d %b %Y} – {series.index[-1]:%d %b %Y}",
                "x": {"label": date_name, "kind": "time"},
                "y": {"label": value_name, "kind": "number"},
                "points": [[ts.isoformat(), _clean(v)] for ts, v in series.items()],
                "period": unit,
            },
        })
    found.sort(key=lambda item: item["score"], reverse=True)
    return found[:2]


def _pick_measure(numeric: dict[str, pd.Series]) -> str | None:
    """The column a reader most likely wants totals of: money/volume words first, then the largest sum."""
    if not numeric:
        return None
    for word in MEASURE_WORDS:
        for name in numeric:
            if word in name.lower() and not any(rate in name.lower() for rate in ("rate", "pct", "percent", "%", "avg", "average")):
                return name
    return max(numeric, key=lambda name: float(numeric[name].abs().sum()))


def breakdown_insights(frame: pd.DataFrame, categories: list[str], numeric: dict[str, pd.Series]) -> list[dict[str, Any]]:
    found = []
    measure = _pick_measure(numeric)
    for name in categories[:3]:
        labels = frame[name].astype("string").fillna("(blank)")
        if measure is not None:
            totals = pd.DataFrame({"k": labels, "v": numeric[measure]}).groupby("k")["v"].sum().sort_values(ascending=False)
            label = f"{measure} by {name}"
        else:
            totals = labels.value_counts()
            label = f"rows by {name}"
        totals = totals[totals > 0]
        if len(totals) < 2:
            continue
        whole = float(totals.sum())
        if whole <= 0:
            continue
        top_share = float(totals.iloc[0]) / whole * 100
        top = totals.head(10)
        found.append({
            "kind": "breakdown",
            "score": round(min(90.0, top_share * 0.9), 2),
            "title": f"{top.index[0]} leads {label} ({top_share:.0f}%)",
            "text": f"{top.index[0]} accounts for {top_share:.0f}% of {('total ' + measure) if measure else 'rows'} across "
                    f"{len(totals)} {name} values; the top 3 make up {float(totals.head(3).sum()) / whole * 100:.0f}%.",
            "chart": {
                "type": "bar",
                "title": label.capitalize() if measure is None else f"{measure} by {name}",
                "subtitle": f"top {len(top)} of {len(totals)} · sum of {measure}" if measure else f"top {len(top)} of {len(totals)} · row count",
                "x": {"label": name, "kind": "category"},
                "y": {"label": measure or "rows", "kind": "number"},
                "categories": [str(k) for k in top.index],
                "values": [_clean(v) for v in top.to_numpy()],
            },
        })
    found.sort(key=lambda item: item["score"], reverse=True)
    return found[:2]


def distribution_insights(numeric: dict[str, pd.Series]) -> list[dict[str, Any]]:
    found = []
    for name, series in list(numeric.items())[:6]:
        values = series.dropna().astype(float)
        if len(values) < 20 or values.nunique() < 5:
            continue
        q1, q3 = values.quantile(0.25), values.quantile(0.75)
        iqr = q3 - q1
        outliers = values[(values < q1 - 1.5 * iqr) | (values > q3 + 1.5 * iqr)] if iqr > 0 else values.iloc[0:0]
        skew = float(values.skew()) if values.std() > 0 else 0.0
        if len(outliers) == 0 and abs(skew) < 1:
            continue
        counts, edges = np.histogram(values.to_numpy(), bins=min(20, max(6, int(math.sqrt(len(values))))))
        notes = []
        if len(outliers):
            notes.append(f"{len(outliers)} outlier(s) beyond 1.5×IQR (e.g. {_fmt(float(outliers.abs().max() * (1 if outliers.max() >= abs(outliers.min()) else -1)))})")
        if abs(skew) >= 1:
            notes.append(f"{'right' if skew > 0 else 'left'}-skewed (skew {skew:.1f}): the median {_fmt(float(values.median()))} describes it better than the mean {_fmt(float(values.mean()))}")
        found.append({
            "kind": "distribution",
            "score": round(min(60.0, len(outliers) * 4 + abs(skew) * 12), 2),
            "title": f"{name}: " + ("outliers detected" if len(outliers) else "skewed distribution"),
            "text": f"{name} " + "; ".join(notes) + ".",
            "chart": {
                "type": "histogram",
                "title": f"Distribution of {name}",
                "subtitle": f"{len(values)} values · {len(counts)} bins" + (f" · {len(outliers)} outliers" if len(outliers) else ""),
                "x": {"label": name, "kind": "number"},
                "y": {"label": "count", "kind": "number"},
                "bins": [[_clean(edges[i]), _clean(edges[i + 1]), int(counts[i])] for i in range(len(counts))],
                "outliers": int(len(outliers)),
            },
        })
    found.sort(key=lambda item: item["score"], reverse=True)
    return found[:2]


def missing_insights(columns: list[dict[str, Any]], rows: int) -> list[dict[str, Any]]:
    if rows == 0:
        return []
    gaps = [c for c in columns if c["missing"] / rows >= 0.2]
    if not gaps:
        return []
    listed = ", ".join(f"{c['name']} ({c['missing'] / rows * 100:.0f}%)" for c in gaps[:5])
    return [{"kind": "missing", "score": 25.0, "title": f"{len(gaps)} column(s) are mostly incomplete",
             "text": f"Missing values: {listed}. Totals and averages on these columns may be misleading.", "chart": None}]


def analyze(frame: pd.DataFrame, *, max_charts: int = 4) -> dict[str, Any]:
    frame = frame.dropna(how="all").dropna(axis=1, how="all")
    rows, cols = frame.shape
    columns, numeric, dates, categories = profile(frame)
    insights = (
        correlation_insights(numeric)
        + trend_insights(dates, numeric)
        + breakdown_insights(frame, categories, numeric)
        + distribution_insights(numeric)
        + missing_insights(columns, rows)
    )
    insights.sort(key=lambda item: item["score"], reverse=True)
    charts = 0
    for item in insights:
        if item.get("chart") is not None:
            if charts >= max_charts:
                item["chart"] = None
            else:
                charts += 1
    return {
        "rows": int(rows),
        "columns": int(cols),
        "column_info": columns,
        "insights": insights,
        "useful": any(item.get("chart") for item in insights),
    }


def analyze_bytes(data: bytes, filename: str, sheet: str | None = None) -> dict[str, Any]:
    frame, sheets, chosen = load_frame(data, filename, sheet)
    result = analyze(frame)
    result.update(sheet=chosen, sheets=sheets)
    return result


def narrative_input(result: dict[str, Any]) -> str:
    """Compact, number-carrying summary handed to the LLM (never the raw rows)."""
    lines = [f"Sheet '{result.get('sheet')}': {result['rows']} rows x {result['columns']} columns."]
    for col in result["column_info"][:20]:
        if col.get("kind") == "number":
            lines.append(f"- {col['name']} (number): mean {_fmt(col.get('mean'))}, median {_fmt(col.get('median'))}, "
                         f"min {_fmt(col.get('min'))}, max {_fmt(col.get('max'))}, missing {col['missing']}")
        elif col.get("kind") == "category":
            tops = ", ".join(f"{k} ({v})" for k, v in col.get("top", [])[:3])
            lines.append(f"- {col['name']} (category, {col['unique']} values): {tops}")
        elif col.get("kind") == "date":
            lines.append(f"- {col['name']} (date): {col.get('min')} .. {col.get('max')}")
        else:
            lines.append(f"- {col['name']} (text)")
    lines.append("Verified findings:")
    for item in result["insights"][:8]:
        lines.append(f"* {item['title']}: {item['text']}")
    return "\n".join(lines)[:6000]
