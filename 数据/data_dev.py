#coding:gbk
"""
数据打印
========
获取指定股票在指定时点的数据并打印到终端:

  - 日期时间 datetime : 当前K线的日期时间
  - 元数据 meta      : 股票名称、股票代码、交易所、上市时间
  - 行情 market      : 涨幅、开盘价、收盘价、最高价、最低价、成交量、
                       成交额、换手率、is_st
  - 财务 finance     : 总市值(总股本×当前K线收盘价)、股息率(近一年每股
                       分红之和/收盘价)、净利润同比增长、归母净利润同比增长
  - 末尾打印 meta/market/finance 三个 class 的 JSON 序列化结果

计算口径:
  - 涨幅 = 当前K线收盘价 / 前一交易日日线收盘价 - 1。
    即使策略运行在分钟周期，前收价也只从日线中读取。
  - 换手率 = 成交量 / 流通股本 × 100；流通股本缺失时退化为总股本。
  - is_st 通过 ContextInfo.get_his_st_data 获取历史ST数据判断：
    返回 dict，key 为 ST/*ST/PT，value 为 [[起始, 结束], ...] 日期区间，
    当前K线日期落在任一区间内即为 ST；历史从未ST时返回 {}。
    需先在界面端"数据管理 - 过期合约数据"下载历史ST数据(VIP权限数据)。
  - 净利润同比增长取当前K线时点之前已公告的最新值。
  - 财务与除权除息数据来自本地已下载数据，需先在界面端"数据管理"下载
    财务数据与除权除息数据后再运行。
"""

import datetime as _dt
import json
import math
import re
import time

# ============================== 配置参数 ==============================
STOCK_CODE = '001270.SZ'   # 目标股票代码，6位代码.市场(SH/SZ/BJ)
PERIOD = '1d'              # K线周期；None 或空字符串时使用策略周期
SELECT_TIME = "2026-04-01"         # None: 使用最近一根K线；也可填写 "20250131"、
                           # "2025-01-31"、"20250131144500"、"2025-01-31 14:45:00"。
                           # 仅填写日期时，分钟周期取当日最后一根K线。
# =====================================================================

# ============================== 数据结构 ==============================
class MetaInfo:
    """元数据 meta: 股票名称、股票代码、交易所、上市时间。"""
    def __init__(self, name='', code='', exchange='', listed_date=''):
        self.name = name              # 股票名称
        self.code = code              # 股票代码
        self.exchange = exchange      # 交易所名称，如 深交所
        self.listed_date = listed_date  # 上市时间 YYYY-MM-DD


class MarketInfo:
    """行情 market: 当前K线时间、涨跌幅、OHLC、量额、换手率、是否ST。"""
    def __init__(self, datetime='', change_pct=None, open=None, close=None,
                 high=None, low=None, volume=None, amount=None,
                 turnover=None, is_st=False):
        self.datetime = datetime        # 当前K线的日期时间
        self.change_pct = change_pct    # 涨幅 %
        self.open = open                # 开盘价
        self.close = close              # 收盘价
        self.high = high                # 最高价
        self.low = low                  # 最低价
        self.volume = volume            # 成交量(股)
        self.amount = amount            # 成交额(元)
        self.turnover = turnover        # 换手率 %
        self.is_st = is_st              # 是否为ST


class FinanceInfo:
    """财务 finance: 总市值、股息率、净利润同比、归母净利润同比。"""
    def __init__(self, datetime='', total_market=None, dividend_yield=None,
                 net_profit_yoy=None, parent_net_profit_yoy=None):
        self.datetime = datetime            # 当前K线的日期时间
        self.total_market = total_market    # 总市值 = 总股本×收盘价(元)
        self.dividend_yield = dividend_yield  # 股息率 %
        self.net_profit_yoy = net_profit_yoy  # 净利润同比增长 %
        self.parent_net_profit_yoy = parent_net_profit_yoy  # 归母净利润同比增长 %


_EXCHANGE_NAMES = {
    'SH': '上交所', 'SSE': '上交所',
    'SZ': '深交所', 'SZSE': '深交所',
    'BJ': '北交所', 'BSE': '北交所',
}


def init(C):
    """打印一次数据。"""
    started_at = time.time()
    try:
        _validate_parameters()
        code = str(STOCK_CODE).strip().upper()
        period = PERIOD or str(getattr(C, 'period', '') or '1d')
        requested = _normalize_select_time(SELECT_TIME)
        _print_header(code, period, requested)
        _print_data(C, code, period, requested)
        print(f"  用时 {time.time() - started_at:.1f} 秒")
    except Exception as error:
        print(f"[数据打印失败] {error}")
        return


def handlebar(C):
    """本脚本在 init 中打印一次数据，不重复处理每根K线。"""
    return


def _validate_parameters():
    code = str(STOCK_CODE).strip().upper()
    if not code:
        raise ValueError('STOCK_CODE 不能为空')
    if re.match(r'^\d{6}\.(SH|SZ|BJ)$', code) is None:
        raise ValueError(
            f'STOCK_CODE 格式应为 6位代码.市场(SH/SZ/BJ)，例如 000001.SZ，当前: {STOCK_CODE}'
        )


def _print_header(code, period, requested):
    if requested and len(requested) == 14:
        stamp = _format_datetime(requested, True)
    elif requested:
        stamp = _dt.datetime.strptime(requested, '%Y%m%d').strftime('%Y-%m-%d')
    else:
        stamp = '最近一根K线'
    print()
    print('=' * 96)
    print('  数据打印')
    print(f"  目标 {code} | 周期 {period} | 时点 {stamp}")
    print('=' * 96)


def _print_data(C, code, period, requested):
    query_end_time = requested
    if requested and len(requested) == 8 and not _is_daily_period(period):
        query_end_time = requested + '235959'

    current_frame = _fetch_frame(
        C, code, period, ['open', 'close', 'high', 'low', 'volume', 'amount'],
        count=1, end_time=query_end_time,
    )
    current_rows = _frame_rows(
        current_frame, ['open', 'close', 'high', 'low', 'volume', 'amount'],
    )
    current = _latest_row(current_rows)
    if current is None:
        raise RuntimeError(f'{code} 没有 {period} 周期行情，请先下载对应周期数据')
    bar_time, values = current
    trade_date = bar_time[:8]

    if requested and requested[:8] != trade_date:
        print(f"  [提示] 配置日期 {requested[:8]} 无对应K线，实际使用 {trade_date}")
    elif requested and len(requested) == 14 and requested != bar_time:
        print(
            f"  [提示] 配置时间 {_format_datetime(requested, True)} 无对应K线，"
            f"实际使用 {_format_datetime(bar_time, True)}"
        )

    # 前一交易日日线收盘价，用于计算涨幅
    daily_frame = _fetch_frame(C, code, '1d', ['close'], count=10, end_time=trade_date)
    daily_rows = _frame_rows(daily_frame, ['close'])
    previous_trade_date = _previous_trade_date(daily_rows, trade_date)
    previous_close = (
        _value_on_date(daily_rows, previous_trade_date, 'close')
        if previous_trade_date else None
    )

    try:
        info = C.get_instrumentdetail(code) or {}
    except Exception as error:
        raise RuntimeError(f'证券信息读取失败: {error}')

    close = _to_float(values.get('close'))
    open_ = _to_float(values.get('open'))
    high = _to_float(values.get('high'))
    low = _to_float(values.get('low'))
    volume = _to_float(values.get('volume'))
    amount = _to_float(values.get('amount'))

    if close is not None and previous_close:
        change_pct = (close / previous_close - 1.0) * 100.0
    elif close is not None:
        change_pct = 0.0  # 新股上市无前一日价格，按 Data.md 获取不到使用 0
    else:
        change_pct = None

    is_st, st_status, st_note = _historical_st_status(C, code, trade_date, info)
    total_shares = _total_shares(info)
    float_shares = _float_shares(info)
    if float_shares is None and total_shares is not None:
        float_shares = total_shares
        turnover_basis = '总股本'
    elif float_shares is not None:
        turnover_basis = '流通股本'
    else:
        turnover_basis = None
    turnover = (
        volume / float_shares * 100.0 * 100.0 # 1手为100股，换手率按百分比显示
        if float_shares and volume is not None else None
    )

    if total_shares and close is not None:
        total_mcap = total_shares * close
        mcap_note = None
    else:
        total_mcap = 0.0  # 总股本无效时按 Data.md 使用 0
        mcap_note = '总股本无效'

    dividend_ps = 0.0
    dividend_note = None
    try:
        factors = C.get_divid_factors(code) or {}
        if not factors:
            dividend_note = '无除权除息数据(需先在数据管理下载除权除息数据)'
        else:
            dividend_ps = _trailing_year_dividend(factors, trade_date)
    except Exception as error:
        dividend_note = f'分红数据读取失败: {error}'
    # 无分红或数据缺失按 Data.md 获取不到使用 0
    dividend_yield = (dividend_ps or 0.0) / close * 100.0 if close else 0.0

    growth, parent_growth, growth_note = _latest_growth(C, code, trade_date)

    # ============================== 数据 ==============================
    bar_datetime = _format_datetime(bar_time, not _is_daily_period(period))
    listed_date = _format_date(info.get('OpenDate'))
    if listed_date == '—':
        raise RuntimeError(f'证券信息缺少上市时间 OpenDate: {info.get("OpenDate")!r}')
    meta = MetaInfo(
        name=str(info.get('InstrumentName', '') or code.split('.')[0]),
        code=code,
        exchange=_exchange_name(info.get('ExchangeID')),
        listed_date=listed_date,
    )
    market = MarketInfo(
        datetime=bar_datetime,
        change_pct=change_pct,
        open=open_,
        close=close,
        high=high,
        low=low,
        volume=volume,
        amount=amount,
        turnover=turnover,
        is_st=is_st,
    )
    finance = FinanceInfo(
        datetime=bar_datetime,
        total_market=total_mcap,
        dividend_yield=dividend_yield,
        net_profit_yoy=growth,
        parent_net_profit_yoy=parent_growth,
    )

    # ============================== 打印 ==============================
    _print_section('日期时间 datetime', [
        ('当前K线', market.datetime),
    ])

    _print_section('元数据 meta', [
        ('股票名称', meta.name),
        ('股票代码', meta.code),
        ('交易所', _exchange_label(info.get('ExchangeID'))),
        ('上市时间', meta.listed_date),
    ])

    volume_text = f"{market.volume:,.0f} 股" if market.volume is not None else '—'
    amount_text = f"{market.amount:,.0f} 元" if market.amount is not None else '—'
    if market.turnover is not None:
        turnover_text = f"{market.turnover:.2f}% (按{turnover_basis})"
    else:
        turnover_text = '—'
    if market.is_st and st_status:
        st_text = f'True ({st_status})'
    else:
        st_text = 'True' if market.is_st else 'False'
    if st_note:
        st_text += f' [{st_note}]'

    _print_section('行情 market', [
        ('涨幅', _pct(market.change_pct, signed=True)),
        ('开盘价', _num(market.open)),
        ('收盘价', _num(market.close)),
        ('最高价', _num(market.high)),
        ('最低价', _num(market.low)),
        ('成交量', volume_text),
        ('成交额', amount_text),
        ('换手率', turnover_text),
        ('is_st', st_text),
    ])

    mcap_text = f"{finance.total_market / 1e8:,.2f} 亿元 ({finance.total_market:,.0f} 元)"
    if mcap_note:
        mcap_text += f' ({mcap_note})'
    yield_text = f"{finance.dividend_yield:.2f}%"
    if dividend_note:
        yield_text += f' ({dividend_note})'
    growth_text = f"{finance.net_profit_yoy:+.2f}%"
    if growth_note:
        growth_text += f' ({growth_note})'
    parent_growth_text = f"{finance.parent_net_profit_yoy:+.2f}%"
    _print_section('财务 finance', [
        ('总市值', mcap_text),
        ('股息率', yield_text),
        ('净利润同比', growth_text),
        ('归母净利润同比', parent_growth_text),
    ])

    # ============================== JSON ==============================
    print()
    print('  ── JSON 序列化 ──')
    for key, obj in (('meta', meta), ('market', market), ('finance', finance)):
        print(f'  {key}: {json.dumps(obj.__dict__, ensure_ascii=False)}')
    print()


def _fetch_frame(C, code, period, fields, count, end_time=None):
    kwargs = {
        'fields': fields,
        'stock_code': [code],
        'period': period,
        'count': count,
        'subscribe': False,
        'fill_data': False,
    }
    if end_time:
        kwargs['end_time'] = end_time
    try:
        data = C.get_market_data_ex(**kwargs)
    except Exception as error:
        raise RuntimeError(f'{period} 周期行情读取失败: {error}')
    frame = data.get(code) if data else None
    if frame is None:
        raise RuntimeError(f'{code} 缺少 {period} 周期行情数据')
    return frame


def _latest_growth(C, code, trade_date):
    """取当前K线时点之前已公告的最新净利润同比与归母净利润同比(PERSHAREINDEX)。

    返回 (net_profit_yoy, parent_net_profit_yoy, note)：
      - 字段缺失或异常(NaN)时按 Data.md 使用 0
      - note 仅在两个字段都取不到时说明原因，此时两个值为 0
    """
    start_date = (
        _dt.datetime.strptime(trade_date, '%Y%m%d') - _dt.timedelta(days=550)
    ).strftime('%Y%m%d')
    try:
        financial = C.get_financial_data(
            [
                'PERSHAREINDEX.du_profit_rate',      # 净利润同比增长
                'PERSHAREINDEX.inc_net_profit_rate', # 归属于母公司所有者的净利润同比增长
            ],
            [code], start_date, trade_date,
            report_type='announce_time',
        )
    except Exception as error:
        return None, None, f'财务数据读取失败: {error}'
    try:
        net_profit_yoy = _latest_financial_value(financial, code, 'du_profit_rate')
        parent_net_profit_yoy = _latest_financial_value(financial, code, 'inc_net_profit_rate')
    except Exception as error:
        return None, None, f'净利润同比增长解析失败: {error}'
    if net_profit_yoy is None and parent_net_profit_yoy is None:
        return 0.0, 0.0, '没有已公告的净利润同比增长数据(请确认财务数据已下载)'
    return net_profit_yoy or 0.0, parent_net_profit_yoy or 0.0, None


def _latest_financial_value(financial, code, field):
    """取财务数据指定字段的最新一个已公告值(浮点)；无数据或非有限值返回 None。"""
    series = _extract_financial_series(financial, code, field)
    valid = series.dropna().sort_index() if series is not None else None
    if valid is None or len(valid) == 0:
        return None
    value = float(valid.iloc[-1])
    return value if math.isfinite(value) else None


def _extract_financial_series(financial, code, field):
    """兼容 QMT get_financial_data 的返回结构:

    单只股票+多时间 -> pandas.DataFrame(index=时间, columns=字段)
    多只股票+多时间 -> pandas.Panel(items=代码, major_axis=时间, minor_axis=字段)
    另兼容 dict {代码: {字段: 序列}} 形式。
    """
    if financial is None:
        return None
    try:
        if hasattr(financial, 'columns'):
            # DataFrame: 直接按字段列取
            return financial[field] if field in financial.columns else None
        stock_data = financial.get(code)
        if stock_data is None:
            return None
        if hasattr(stock_data, 'get'):
            return stock_data.get(field)
        if hasattr(stock_data, 'columns'):
            return stock_data[field] if field in stock_data.columns else None
        return None
    except Exception:
        return None


def _trailing_year_dividend(factors, trade_date):
    end_date = _dt.datetime.strptime(trade_date, '%Y%m%d').date()
    try:
        start_date = end_date.replace(year=end_date.year - 1)
    except ValueError:
        start_date = end_date.replace(year=end_date.year - 1, day=28)

    dividend_ps = 0.0
    for timestamp, values in factors.items():
        try:
            event_date = _dt.datetime.fromtimestamp(float(timestamp) / 1000.0).date()
            cash_per_share = float(values[0])
        except (TypeError, ValueError, IndexError, OSError, OverflowError):
            continue
        if (
            start_date <= event_date <= end_date
            and math.isfinite(cash_per_share)
            and cash_per_share > 0
        ):
            dividend_ps += cash_per_share
    return dividend_ps


def _total_shares(info):
    # 对照 get_instrumentdetail 实际字段: TotalVolumn(总股本)，无 TotalVolume
    shares = _to_float(info.get('TotalVolumn'))
    return shares if shares and shares > 0 else None


def _float_shares(info):
    # 对照 get_instrumentdetail 实际字段: FloatVolumn(流通股本)，无 Circulating*/FloatShares
    shares = _to_float(info.get('FloatVolumn'))
    return shares if shares and shares > 0 else None


def _historical_st_status(C, code, trade_date, info):
    """通过 get_his_st_data 历史ST区间判断当前K线是否处于ST状态。

    返回 (is_st, status, note):
      - is_st  : True/False
      - status : 'ST'/'*ST'/'PT'，非ST时为 None
      - note   : ST历史数据缺失时的说明；数据可用时为 None
    """
    try:
        st_data = C.get_his_st_data(code) or {}
    except Exception as error:
        return _name_st_fallback(info, f'ST历史数据读取失败: {error}')

    if not isinstance(st_data, dict):
        return _name_st_fallback(
            info, f'ST历史数据格式异常: {type(st_data).__name__}',
        )
    if not st_data:
        # 官方口径: 历史从未ST时返回 {}
        return False, None, None

    for status, ranges in st_data.items():
        for item in ranges or []:
            try:
                start = str(item[0])
                end = str(item[1])
            except (TypeError, ValueError, IndexError):
                continue
            if start <= trade_date <= end:
                return True, str(status), None
    return False, None, None


def _name_st_fallback(info, note):
    is_st, status = _name_is_st(info)
    return is_st, status, note


def _name_is_st(info):
    """按证券名称含 ST/PT 判断，作为历史ST数据不可用时的兜底。"""
    upper_name = str(info.get('InstrumentName', '') or '').upper()
    if 'PT' in upper_name:
        return True, 'PT'
    if '*ST' in upper_name:
        return True, '*ST'
    if 'ST' in upper_name:
        return True, 'ST'
    return False, None


def _exchange_name(exchange):
    """交易所名称(仅名称)，如 深交所；未知代码原样返回。"""
    if not exchange:
        return ''
    name = _EXCHANGE_NAMES.get(str(exchange).upper())
    return name if name else str(exchange)


def _exchange_label(exchange):
    if not exchange:
        return '—'
    name = _EXCHANGE_NAMES.get(str(exchange).upper())
    return f"{exchange} ({name})" if name else str(exchange)


def _normalize_select_time(value):
    if value is None or str(value).strip() == '':
        return None
    if hasattr(value, 'strftime'):
        if isinstance(value, _dt.datetime):
            return value.strftime('%Y%m%d%H%M%S')
        return value.strftime('%Y%m%d')

    digits = ''.join(character for character in str(value) if character.isdigit())
    if len(digits) == 12:
        digits += '00'
    if len(digits) not in (8, 14):
        raise ValueError(
            'SELECT_TIME 仅支持日期或日期时间，例如 20250131 或 2025-01-31 14:45:00'
        )
    pattern = '%Y%m%d' if len(digits) == 8 else '%Y%m%d%H%M%S'
    try:
        _dt.datetime.strptime(digits, pattern)
    except ValueError:
        raise ValueError(f'SELECT_TIME 不是有效时间: {value}')
    return digits


def _frame_rows(frame, fields):
    """行情DataFrame → [(bar_time, {field: value}), ...]，按时间升序。"""
    if frame is None:
        return []
    try:
        row_count = len(frame)
    except Exception:
        return []

    rows = []
    for position in range(row_count):
        try:
            bar_time = _index_datetime(frame.index[position])
        except Exception:
            continue
        if not bar_time:
            continue
        values = {}
        for field in fields:
            try:
                values[field] = frame.iloc[position][field]
            except Exception:
                values[field] = None
        rows.append((bar_time, values))
    rows.sort(key=lambda item: item[0])
    return rows


def _latest_row(rows):
    return rows[-1] if rows else None


def _value_on_date(rows, trade_date, field):
    for bar_time, values in rows:
        if bar_time[:8] != trade_date:
            continue
        number = _to_float(values.get(field))
        if number is not None:
            return number
    return None


def _previous_trade_date(rows, trade_date):
    dates = sorted({bar_time[:8] for bar_time, _ in rows if bar_time[:8] < trade_date})
    return dates[-1] if dates else None


def _to_float(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _format_date(value):
    if value is None or str(value).strip() == '':
        return '—'
    if hasattr(value, 'strftime'):
        try:
            return value.strftime('%Y-%m-%d')
        except Exception:
            pass
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if not math.isfinite(number):
            return '—'
        if 19000101 <= number <= 20991231:
            # YYYYMMDD 形式，如 19910403
            return _parse_digits_date(str(int(number)))
        if number > 100000000000:
            return _timestamp_to_date(number / 1000.0)  # 毫秒时间戳
        if number > 100000000:
            return _timestamp_to_date(number)  # 秒时间戳
        return '—'
    return _parse_digits_date(str(value))


def _parse_digits_date(text):
    digits = ''.join(character for character in str(text) if character.isdigit())
    if len(digits) >= 8:
        try:
            return _dt.datetime.strptime(digits[:8], '%Y%m%d').strftime('%Y-%m-%d')
        except ValueError:
            pass
    return '—'


def _timestamp_to_date(number):
    try:
        return _dt.datetime.fromtimestamp(number).strftime('%Y-%m-%d')
    except (ValueError, OSError, OverflowError):
        return '—'


def _print_section(title, rows):
    print()
    print('  ── ' + title + ' ──')
    width = max((_mixed_text_width(label) for label, _ in rows), default=0)
    for label, value in rows:
        padded = _align_cell(label, width, _mixed_text_width(label), 'left')
        print('    ' + padded + '  ' + str(value))


def _num(value, decimals=2):
    if value is None:
        return '—'
    return f'{value:.{decimals}f}'


def _pct(value, signed=False):
    if value is None:
        return '—'
    pattern = f'{{value:{"+" if signed else ""}.2f}}%'
    return pattern.format(value=value)


def _format_datetime(value, show_time):
    parsed = _dt.datetime.strptime(value, '%Y%m%d%H%M%S')
    return parsed.strftime('%Y-%m-%d %H:%M:%S' if show_time else '%Y-%m-%d')


def _is_daily_period(period):
    return str(period).strip().lower() in ('1d', 'd', 'day', 'daily')


def _index_datetime(value):
    if hasattr(value, 'strftime'):
        try:
            return value.strftime('%Y%m%d%H%M%S')
        except Exception:
            pass

    text = str(value)
    digits = ''.join(character for character in text if character.isdigit())
    for length, pattern in ((14, '%Y%m%d%H%M%S'), (12, '%Y%m%d%H%M'), (8, '%Y%m%d')):
        if len(digits) < length:
            continue
        candidate = digits[:length]
        try:
            parsed = _dt.datetime.strptime(candidate, pattern)
            return parsed.strftime('%Y%m%d%H%M%S')
        except ValueError:
            continue

    try:
        timestamp = float(value)
        if timestamp > 100000000000:
            timestamp /= 1000.0
        return _dt.datetime.fromtimestamp(timestamp).strftime('%Y%m%d%H%M%S')
    except (TypeError, ValueError, OSError, OverflowError):
        return ''


def _is_chinese_character(character):
    codepoint = ord(character)
    return (
        0x3400 <= codepoint <= 0x4DBF
        or 0x4E00 <= codepoint <= 0x9FFF
        or 0xF900 <= codepoint <= 0xFAFF
        or 0x20000 <= codepoint <= 0x2FA1F
        or 0x30000 <= codepoint <= 0x323AF
    )


def _mixed_text_width(text):
    """计算文本宽度：中文字符占2格，其他所有字符占1格。"""
    return sum(2 if _is_chinese_character(character) else 1 for character in str(text))


def _align_cell(text, width, text_width, align):
    padding = max(width - text_width, 0)
    if align == 'left':
        return text + ' ' * padding
    if align == 'center':
        left = padding // 2
        return ' ' * left + text + ' ' * (padding - left)
    return ' ' * padding + text
