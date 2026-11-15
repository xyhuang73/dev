"""Stock-list coverage, independent of imported bar availability."""
from pathlib import Path

import pandas as pd


def stock_symbols_in_range(path: str, start: str, end: str) -> list[str]:
    from .localdata_import import _read_source_table, _norm_symbol

    if start > end:
        raise ValueError("转换起始日期不能晚于终止日期")
    frame = _read_source_table(Path(path), dtype=str)
    required = {"TS代码", "上市日期", "退市日期"}
    if not required.issubset(frame.columns):
        raise ValueError("股票列表缺少列：" + "、".join(sorted(required - set(frame.columns))))

    def dates(column):
        raw = column.fillna("").str.strip().str.replace(r"\.0$", "", regex=True)
        parsed = pd.to_datetime(raw, format="mixed", errors="coerce")
        if ((raw != "") & parsed.isna()).any():
            raise ValueError("股票列表存在无法识别的上市/退市日期")
        return parsed

    listed, delisted = dates(frame["上市日期"]), dates(frame["退市日期"])
    if listed.isna().any():
        raise ValueError("股票列表存在缺失的上市日期，无法准确统计")
    mask = (listed <= pd.Timestamp(end)) & (delisted.isna() | (delisted >= pd.Timestamp(start)))
    return sorted({_norm_symbol(value) for value in frame.loc[mask, "TS代码"]})
