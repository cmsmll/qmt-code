
## 元数据 meta · MetaInfo

- `name`         股票名称
- `code`         股票代码
- `exchange`     交易所（仅名称，如 深交所）
- `listed_date`  上市时间（YYYY-MM-DD，缺失抛出错误，这个一定要有）

## 行情 market · MarketInfo

- `datetime`     当前K线的日期时间
- `change_pct`   涨幅（%）;新股上市没有前一日价格，获取不到使用0
- `open`         开盘价
- `close`        收盘价
- `high`         最高价
- `low`          最低价
- `volume`       成交量（股）
- `amount`       成交额（元）
- `turnover`     换手率（%）
- `is_st`        是否为ST：通过获取历史st情况判断当前K线是否是st

## 财务 finance · FinanceInfo

- `datetime`        当前K线的日期时间
- `total_market`    总市值（元）= 总股本 × 当前K线收盘价；总股本无效获取不到使用 0
- `dividend_yield`  股息率（%）= 最近一年的每股分红之和 / 收盘价; 不是所有股票都有分红获取不到使用0
- `net_profit_yoy`  净利润同比增长（%）;财务有问题的话为NaN使用0
- `parent_net_profit_yoy`  归母净利润同比增长（%）;财务有问题的话为NaN使用0
