"""Typed daily indicator contract. Percentages retain percentage-point units."""
import json
import pandas as pd

# name: (source column, unit)
DAILY_INDICATORS = {
    "pre_close": ("昨收价", "CNY"),
    "change": ("涨跌额", "CNY"),
    "pct_chg": ("涨跌幅", "percent"),
    "turnover_rate": ("换手率", "percent"),
    "turnover_rate_f": ("换手率(自由流通股)", "percent"),
    "volume_ratio": ("量比", "ratio"),
    "pe": ("市盈率", "ratio"),
    "pe_ttm": ("市盈率TTM", "ratio"),
    "pb": ("市净率", "ratio"),
    "ps": ("市销率", "ratio"),
    "ps_ttm": ("市销率TTM", "ratio"),
    "dv_ratio": ("股息率", "percent"),
    "dv_ttm": ("股息率TTM", "percent"),
    "total_share": ("总股本(万股)", "10000_shares"),
    "float_share": ("流通股本(万股)", "10000_shares"),
    "free_share": ("自由流通股本(万股)", "10000_shares"),
    "total_mv": ("总市值(万元)", "10000_CNY"),
    "circ_mv": ("流通市值(万元)", "10000_CNY"),
}


def expand_daily_indicators(frame, *, names=None):
    """Expose historical JSON as float64 columns without rewriting source data.

    Missing observations remain NaN (never fabricated as zero).
    These are end-of-day observations: use next-bar execution in strategies.
    """
    frame = frame.copy()
    def parse(value):
        if isinstance(value, dict):
            return value
        if not isinstance(value, str) or not value:
            return {}
        return json.loads(value)
    records = frame.get("extras_json", pd.Series(index=frame.index, dtype=object)).map(parse)
    for name in (DAILY_INDICATORS if names is None else names):
        label, _ = DAILY_INDICATORS[name]
        values = records.map(lambda record: record.get(label))
        frame[name] = pd.to_numeric(values, errors="coerce").astype("float64")
    return frame


def indicator_sql():
    return ", ".join(
        "TRY_CAST(json_extract_string(extras_json, '$.\"" + label + "\"') AS DOUBLE) AS " + name
        for name, (label, _) in DAILY_INDICATORS.items())
