# LocalData 每日指标策略接口

load_bars() 和 load_daily_panel() 均返回以下 float64 字段，兼容旧 DuckDB 和月度 Parquet 中的 extras_json，无须重导 CSV。缺失值为 NaN，不能当成 0。百分比保留原始百分点（例如 2.5 表示 2.5%）。指标是当日日终观测，策略不得用于当日开盘成交。

|字段|原始列|单位|
|---|---|---|
|pre_close|昨收价|CNY|
|change|涨跌额|CNY|
|pct_chg|涨跌幅|percent|
|turnover_rate|换手率|percent|
|turnover_rate_f|换手率(自由流通股)|percent|
|volume_ratio|量比|ratio|
|pe|市盈率|ratio|
|pe_ttm|市盈率TTM|ratio|
|pb|市净率|ratio|
|ps|市销率|ratio|
|ps_ttm|市销率TTM|ratio|
|dv_ratio|股息率|percent|
|dv_ttm|股息率TTM|percent|
|total_share|总股本(万股)|10000_shares|
|float_share|流通股本(万股)|10000_shares|
|free_share|自由流通股本(万股)|10000_shares|
|total_mv|总市值(万元)|10000_CNY|
|circ_mv|流通市值(万元)|10000_CNY|

extras_json 保留原始值。daily_indicators 是 bars 暂存/旧表的展开视图，不包含已从 bars 清除的分片；完整数据应通过 load_bars 或 load_daily_panel 读取。下次导入初始化目录库时自动创建该视图。
