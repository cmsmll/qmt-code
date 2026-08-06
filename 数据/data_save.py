#coding:gbk
"""
数据保存
========
按 Task.md 条件存储 meta/market/finance 三类数据到本地文件:

  - QMT参数(C传入，不内置): 开始时间 C.start、结束时间 C.end、复权方式 C.dividend_type；
    开始/结束时间直接透传不做校验，QMT 未设置(-1/空)时按无边界处理
  - 配置参数(脚本内置): 保存目录 SAVE_DIR
  - 复权方式为 等比后复权('back_ratio') 时存储 market
  - 复权方式为 不复权('none') 时存储 meta 和 finance
  - 其他复权方式提示错误

保存方式:
  - 每种类型单独一份目录(meta/market/finance)
  - 每只股票单独一份文件 {code}.tbf，三个目录各一份
  - 每条记录单独一行，格式: <begin>{json_data}</end>
  - market/finance 为区间内逐根K线记录(每根K线一行)；meta 单条记录一行

日志:
  - 只输出错误或异常，正常存储不输出
"""

import datetime as _dt
import json
import math
import os

# ============================== 配置参数 ==============================
SAVE_DIR = r'E:\CMS\Desktop\qmt\data'   # 数据保存根目录，meta/market/finance 三个子目录
SECTOR = '沪深A股'                       # 股票池板块，通过 get_stock_list_in_sector 获取
PERIOD = '1d'                            # 行情K线周期(日线)
# =====================================================================

_MARKET_FIELDS = ['open', 'close', 'high', 'low', 'volume', 'amount']

# 复权方式: QMT代码/中文名 -> 内部类型
_DIVIDEND_ALIASES = {
    'none': 'none', '不复权': 'none',
    'back_ratio': 'back_ratio', '等比后复权': 'back_ratio',
}

_EXCHANGE_NAMES = {
    'SH': '上交所', 'SSE': '上交所',
    'SZ': '深交所', 'SZSE': '深交所',
    'BJ': '北交所', 'BSE': '北交所',
}


def init(C):
    """保存一次数据。"""
    print('开始保存数据')
    try:
        _save_data(C)
    except Exception as error:
        print(f"[数据保存失败] {error}")
        return
    print('保存结束')


def handlebar(C):
    """本脚本在 init 中保存一次数据，不重复处理每根K线。"""
    return


def _save_data(C):
    start_time, end_time, dividend_type = _resolve_params(C)
    stocks = C.get_stock_list_in_sector(SECTOR) or []
    if not stocks:
        raise RuntimeError(f'板块 {SECTOR} 没有股票')

    for code in stocks:
        try:
            if dividend_type == 'back_ratio':
                _save_market(C, code, start_time, end_time)
            else:
                _save_meta(C, code)
                _save_finance(C, code, start_time, end_time)
        except Exception as error:
            print(f"[数据保存失败] {code}: {error}")


def _resolve_params(C):
    """读取 QMT 传入参数并校验复权方式。

    返回 (start_time, end_time, dividend_type)：
      - 开始/结束时间直接透传，不做日期校验；QMT 未设置(-1/空)时为 ''(不设边界)
    """
    start_time = _unbounded_or(getattr(C, 'start', ''))
    end_time = _unbounded_or(getattr(C, 'end', ''))
    dividend_type = str(getattr(C, 'dividend_type', '') or '').strip().lower()
    normalized = _DIVIDEND_ALIASES.get(dividend_type)
    if normalized is None:
        raise ValueError(
            f'不支持的复权方式: {dividend_type}，'
            f'仅支持 不复权(none) / 等比后复权(back_ratio)'
        )
    return start_time, end_time, normalized


def _unbounded_or(value):
    """QMT 未设置(-1/None/空)时返回 ''(不设边界)，否则返回原字符串。"""
    raw = str(value).strip() if value is not None else ''
    if raw == '' or raw == '-1':
        return ''
    return raw


# ============================== 各类型保存 ==============================
def _save_market(C, code, start_time, end_time):
    """等比后复权模式下保存 market: 区间内逐根K线的行情记录。"""
    frame = C.get_market_data_ex(
        fields=_MARKET_FIELDS, stock_code=[code], period=PERIOD,
        start_time=start_time, end_time=end_time,
        dividend_type='back_ratio', subscribe=False, fill_data=False,
    )
    rows = _frame_rows(frame.get(code) if frame else None, _MARKET_FIELDS)
    if not rows:
        raise RuntimeError(f'{PERIOD} 周期 {start_time}~{end_time} 没有行情数据')

    info = _instrument_info(C, code)
    float_shares = _float_shares(info)
    if float_shares is None:
        float_shares = _total_shares(info)
    name_st = _name_is_st(info)
    st_ranges = _st_ranges(C, code)

    bars = []
    prev_close = None
    for bar_time, values in rows:
        close = _to_float(values.get('close'))
        open_ = _to_float(values.get('open'))
        high = _to_float(values.get('high'))
        low = _to_float(values.get('low'))
        volume = _to_float(values.get('volume'))
        amount = _to_float(values.get('amount'))
        # 无前收价(新股/区间首根)按 Data.md 使用 0
        change_pct = (
            (close / prev_close - 1.0) * 100.0
            if close is not None and prev_close else 0.0
        )
        # 换手率 = 成交量×100(手转股) / 流通股本 × 100，流通股本缺失退化为总股本
        turnover = (
            volume / float_shares * 100.0 * 100.0
            if float_shares and volume is not None else 0.0
        )
        bars.append({
            'datetime': _format_bar_date(bar_time),
            'change_pct': change_pct,
            'open': open_,
            'close': close,
            'high': high,
            'low': low,
            'volume': volume,
            'amount': amount,
            'turnover': turnover,
            'is_st': _is_st_on(st_ranges, bar_time[:8], name_st),
        })
        prev_close = close

    _write_records(_type_dir('market'), code, bars)


def _save_meta(C, code):
    """不复权模式下保存 meta: 单条元数据记录。"""
    info = _instrument_info(C, code)
    listed_date = _format_date(info.get('OpenDate'))
    if listed_date == '—':
        raise RuntimeError(f'缺少上市时间 OpenDate: {info.get("OpenDate")!r}')
    payload = {
        'name': str(info.get('InstrumentName', '') or code.split('.')[0]),
        'code': code,
        'exchange': _exchange_name(info.get('ExchangeID')),
        'listed_date': listed_date,
    }
    _write_records(_type_dir('meta'), code, [payload])


def _save_finance(C, code, start_time, end_time):
    """不复权模式下保存 finance: 区间内逐根K线的财务记录。"""
    frame = C.get_market_data_ex(
        fields=['close'], stock_code=[code], period=PERIOD,
        start_time=start_time, end_time=end_time,
        dividend_type='none', subscribe=False, fill_data=False,
    )
    rows = _frame_rows(frame.get(code) if frame else None, ['close'])
    if not rows:
        raise RuntimeError(f'{PERIOD} 周期 {start_time}~{end_time} 没有行情数据')

    info = _instrument_info(C, code)
    total_shares = _total_shares(info)
    factors = _dividend_factors(C, code)
    fetch_start = ''
    if start_time:
        try:
            fetch_start = (
                _dt.datetime.strptime(start_time[:8], '%Y%m%d') - _dt.timedelta(days=550)
            ).strftime('%Y%m%d')
        except ValueError:
            fetch_start = ''  # 无法解析时财务数据不设起始边界
    financial = C.get_financial_data(
        ['PERSHAREINDEX.du_profit_rate', 'PERSHAREINDEX.inc_net_profit_rate'],
        [code], fetch_start, end_time, report_type='announce_time',
    )
    yoy_pairs = _financial_pairs(financial, code, 'du_profit_rate')
    parent_pairs = _financial_pairs(financial, code, 'inc_net_profit_rate')

    bars = []
    i_yoy = 0
    i_parent = 0
    for bar_time, values in rows:
        trade_date = bar_time[:8]
        close = _to_float(values.get('close'))
        # 总市值 = 总股本×收盘价；总股本无效按 Data.md 使用 0
        total_market = total_shares * close if total_shares and close is not None else 0.0
        # 股息率 = 近一年每股分红之和 / 收盘价；无分红/缺失按 Data.md 使用 0
        dividend_yield = (
            (_trailing_year_dividend(factors, trade_date) or 0.0) / close * 100.0
            if close else 0.0
        )
        while i_yoy < len(yoy_pairs) and yoy_pairs[i_yoy][0] <= trade_date:
            i_yoy += 1
        net_profit_yoy = yoy_pairs[i_yoy - 1][1] if i_yoy else 0.0
        while i_parent < len(parent_pairs) and parent_pairs[i_parent][0] <= trade_date:
            i_parent += 1
        parent_net_profit_yoy = parent_pairs[i_parent - 1][1] if i_parent else 0.0
        bars.append({
            'datetime': _format_bar_date(bar_time),
            'total_market': total_market,
            'dividend_yield': dividend_yield,
            'net_profit_yoy': net_profit_yoy,
            'parent_net_profit_yoy': parent_net_profit_yoy,
        })

    _write_records(_type_dir('finance'), code, bars)


def _write_records(dirpath, code, records):
    """逐条写入: 每条记录一行，格式 <begin>{json_data}</end>。"""
    with open(os.path.join(dirpath, f'{code}.tbf'), 'w', encoding='utf-8') as handle:
        for record in records:
            handle.write(f'<begin>{json.dumps(record, ensure_ascii=False)}</end>\n')


def _type_dir(kind):
    path = os.path.join(SAVE_DIR, kind)
    if not os.path.isdir(path):
        os.makedirs(path)
    return path


# ============================== 数据获取 ==============================
def _instrument_info(C, code):
    try:
        info = C.get_instrumentdetail(code) or {}
    except Exception as error:
        raise RuntimeError(f'证券信息读取失败: {error}')
    return info


def _dividend_factors(C, code):
    try:
        return C.get_divid_factors(code) or {}
    except Exception:
        return {}


def _total_shares(info):
    # 对照 get_instrumentdetail 实际字段: TotalVolumn(总股本)，无 TotalVolume
    shares = _to_float(info.get('TotalVolumn'))
    return shares if shares and shares > 0 else None


def _float_shares(info):
    # 对照 get_instrumentdetail 实际字段: FloatVolumn(流通股本)，无 Circulating*/FloatShares
    shares = _to_float(info.get('FloatVolumn'))
    return shares if shares and shares > 0 else None


def _st_ranges(C, code):
    """历史ST区间列表 [(start, end), ...]；数据不可用时返回空。"""
    try:
        st_data = C.get_his_st_data(code) or {}
    except Exception:
        return []
    if not isinstance(st_data, dict):
        return []
    ranges = []
    for items in st_data.values():
        for item in items or []:
            try:
                start = str(item[0])
                end = str(item[1])
            except (TypeError, ValueError, IndexError):
                continue
            ranges.append((start, end))
    return ranges


def _name_is_st(info):
    """按证券名称含 ST/PT 判断，作为历史ST数据不可用时的兜底。"""
    upper_name = str(info.get('InstrumentName', '') or '').upper()
    return 'PT' in upper_name or '*ST' in upper_name or 'ST' in upper_name


def _is_st_on(st_ranges, trade_date, name_st):
    if name_st:
        return True
    for start, end in st_ranges:
        if start <= trade_date <= end:
            return True
    return False


def _exchange_name(exchange):
    """交易所名称(仅名称)，如 深交所；未知代码原样返回。"""
    if not exchange:
        return ''
    name = _EXCHANGE_NAMES.get(str(exchange).upper())
    return name if name else str(exchange)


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


def _financial_pairs(financial, code, field):
    """财务字段序列 -> [(公告日期YYYYMMDD, 值), ...] 升序；NaN/非有限值剔除。"""
    series = _extract_financial_series(financial, code, field)
    if series is None:
        return []
    pairs = []
    for index, value in series.items():
        digits = ''.join(character for character in str(index) if character.isdigit())
        if len(digits) < 8:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            pairs.append((digits[:8], number))
    pairs.sort()
    return pairs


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


# ============================== 工具 ==============================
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


def _format_bar_date(bar_time):
    return _dt.datetime.strptime(bar_time[:8], '%Y%m%d').strftime('%Y-%m-%d')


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
