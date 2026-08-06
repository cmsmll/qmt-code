#coding:gbk
"""
红利股模拟盘选股
================
在 QMT 模拟盘模式下定时选股并输出结果文件:

  - SELECT_START 开始选股时间(如 14:30)，之后每 SELECT_INTERVAL_MINUTES 分钟选股一次
  - 每个选股时点按当时已完成的K线数据选股(取不晚于触发时刻的最新已完成K线)
  - OUTPUT_CSV=True 时每个选股时点生成一份 CSV 结果文件:
    选股结果/红利股选股/2026-08-31/红利股选股2026-08-31 14.30.csv
  - 选股逻辑与 红利股_选股.py 一致:
    1. 剔除北证、ST/PT、停牌、风险警示、上市不满 MIN_LISTED_DAYS 天及黑名单股票
    2. 按近一年每股分红之和/选股时点收盘价计算股息率，取最高的 POOL_SIZE 只
    3. 按选股日之前已公告的净利润同比增长率，取 TOP_GROWTH 只
    4. 按选股时点收盘价升序，取 TARGET_NUM 只

涨跌幅 = 选股时点收盘价 / 前一交易日日线收盘价 - 1。
即使策略运行在分钟周期，前收价也只从日线中读取。

运行方式: QMT 模型编辑器新建模型，周期建议 1m(每分钟触发 handlebar)，
模拟盘运行。与 红利股_模拟盘选股.py 逻辑一致(选股管线/输出完全相同)，
仅数据源改造:

  - 盘中实时价一律走 get_full_tick(全推, 无订阅数量限制; 避免订阅超限返回前值填充)
  - 前一交易日收盘价(涨跌幅)从本地日线读取(get_market_data_ex subscribe=False)，
    因此 init 会先检查板块股票的本地日线历史，缺失时调用 download_history_data 补齐
  - 交易日历基准(000300.SH)仅用于确定前一交易日, 从本地日线读取
若启动时当前时间已过开始时间，立即选股一次。
"""

import csv
import datetime as _dt
import math
import os
import re
import time
from typing import Optional

# ============================== 配置参数 ==============================
# 选股结果输出
OUTPUT_ROOT = os.path.expanduser("~/Desktop") + "/选股结果"
STRATEGY_NAME = "红利股2" # 输出目录与文件名前缀: 红利股2选股
OUTPUT_CSV = True
_CSV_HEADER = ['序号', '选股日期', '股票名称', '股票代码', '股息率', '净利润(同比)', '选股日收盘价', '涨跌幅', '备注']

# 模拟盘定时
SELECT_INTERVAL_MINUTES = 5     # 选股频率: 每 N 分钟选股一次
SELECT_START = '14:30'           # 开始选股时间 HH:MM
MARKET_END = '15:00'             # 选股结束时间，之后不再选股

# 选股配置(与批量选股一致)
SECTOR = "沪深A股" # 选股板块
POOL_SIZE = 400 # 股息率最高的股票数量
TOP_GROWTH = 80 # 净利润同比增长率最高的股票数量
TARGET_NUM = 40 # 最终选股数量
BATCH_SIZE = 200 # 行情批次读取数量，过大可能导致行情读取失败
TRADING_CALENDAR_CODE = '000300.SH' # 交易日历基准，仅用于从本地日线确定前一交易日。
HISTORY_DAYS = 30 # init 检查/下载的日线历史天数(前收价与涨跌幅需要)
EXTREME_GROWTH_WARNING_ABS = 9999 # 净利润同比增长率绝对值超过该值时打印数据异常警告
MIN_LISTED_DAYS = 365 # 剔除上市不满该天数的股票，默认365天(约一年)

# None 或空字符串表示不启用。
# 字符串: 作为黑名单文件路径逐行读取；list/tuple/set/frozenset: 直接使用其中的股票代码。
BLACKLIST_PATH = None
# =====================================================================


class _State:
    names = {}
    last_slot = None  # type: Optional[str]


state = _State()


def init(C):
    """模拟盘初始化: 校验参数、检查并下载本地历史数据，随后由 handlebar 定时选股。"""
    try:
        _validate_parameters()
        select_minutes = _parse_hhmm(SELECT_START, 'SELECT_START')
        close_minutes = _parse_hhmm(MARKET_END, 'MARKET_END')
        if close_minutes <= select_minutes:
            raise ValueError('MARKET_END 必须晚于 SELECT_START')
        if not (isinstance(SELECT_INTERVAL_MINUTES, int) and SELECT_INTERVAL_MINUTES > 0):
            raise ValueError('SELECT_INTERVAL_MINUTES 必须是正整数')
    except Exception as error:
        print(f"[红利股模拟盘选股失败] {error}")
        return
    state.names = {}
    state.last_slot = None
    try:
        C.stock_list = [TRADING_CALENDAR_CODE]
    except Exception:
        pass
    # 检查板块股票本地日线历史是否齐备(前收价/涨跌幅需读本地日线), 缺失则下载
    try:
        _ensure_history_data(C)
    except Exception as error:
        print(f"[红利股模拟盘选股失败] 历史数据检查异常: {error}")
    print(
        f"红利股模拟盘选股2已启动 | 开始 {SELECT_START} | "
        f"每{SELECT_INTERVAL_MINUTES}分钟选股一次 | 板块 {SECTOR} | 实时价走全推"
    )
    # 启动时若当前时间已过开始时间，立即选股一次(取当前已完成K线)
    now = _dt.datetime.now()
    now_minutes = now.hour * 60 + now.minute
    if select_minutes <= now_minutes <= close_minutes:
        state.last_slot = f"{now:%Y%m%d%H%M}"
        try:
            _run_selection(C, f"{now:%Y%m%d%H%M}00")
        except Exception as error:
            print(f"[红利股模拟盘选股失败] {error}")


def handlebar(C):
    """按时间槽触发选股: SELECT_START 起每 SELECT_INTERVAL_MINUTES 分钟一次。"""
    try:
        _maybe_select(C)
    except Exception as error:
        print(f"[红利股模拟盘选股失败] {error}")


def _maybe_select(C):
    now = _dt.datetime.now()
    current_minutes = now.hour * 60 + now.minute
    select_minutes = _parse_hhmm(SELECT_START, 'SELECT_START')
    close_minutes = _parse_hhmm(MARKET_END, 'MARKET_END')
    if current_minutes < select_minutes or current_minutes > close_minutes:
        return
    if (current_minutes - select_minutes) % SELECT_INTERVAL_MINUTES != 0:
        return
    slot = f"{now:%Y%m%d%H%M}"
    if slot == state.last_slot:
        return
    state.last_slot = slot
    # 触发时刻作为行情上界，只取已完成的K线(QMT 分钟K线按结束时间标注，
    # 不带 end_time 会取到正在形成的下一根K线)
    _run_selection(C, f"{now:%Y%m%d%H%M}00")


def _parse_hhmm(value, name):
    """HH:MM 时间 → 当日分钟数，例如 '14:30' → 870。"""
    text = str(value).strip()
    try:
        hour_text, minute_text = text.split(':', 1)
        minutes = int(hour_text) * 60 + int(minute_text)
    except (ValueError, TypeError):
        raise ValueError(f'{name} 格式应为 HH:MM，例如 14:30，当前: {value}')
    if not (0 <= minutes < 24 * 60):
        raise ValueError(f'{name} 不是有效时间: {value}')
    return minutes


def _run_selection(C, slot_time):
    """执行一次完整选股并输出结果文件。"""
    started_at = time.time()
    state.names = {}

    try:
        context = _resolve_select_context(C, slot_time)
        blacklist, invalid_blacklist_rows = _load_blacklist(BLACKLIST_PATH)
    except Exception as error:
        print(f"[红利股模拟盘选股失败] {error}")
        return

    progress_lines = []

    try:
        all_stocks = C.get_stock_list_in_sector(SECTOR) or []
    except Exception as error:
        print(f"  [失败] 股票列表读取失败: {error}")
        return

    filtered, filter_stats = _filter_stocks(C, all_stocks, blacklist, context['trade_date'])
    progress_lines.extend((
        f"\n   股票池   全市场 {len(all_stocks)} | 可用 {len(filtered)} | "
        f"黑名单剔除 {filter_stats['blacklist']}",
        f"  常规剔除  北证 {filter_stats['bj']} | ST/PT {filter_stats['st']} | "
        f"停牌/风险 {filter_stats['risk']} | 无详情 {filter_stats['no_detail']} | "
        f"上市不满{MIN_LISTED_DAYS}天 {filter_stats['new_listing']}",
    ))
    if not filtered:
        progress_lines.append("  [结束] 没有可参与选股的股票")
        print('\n'.join(progress_lines))
        return

    market_map = _get_market_snapshot(C, filtered, context)
    progress_lines.append(
        f"  行情数据  有效 {len(market_map)} | 无当前价或前收价 "
        f"{len(filtered) - len(market_map)}"
    )
    if not market_map:
        progress_lines.append("  [结束] 没有同时具备选股时点价格和前一交易日收盘价的股票")
        print('\n'.join(progress_lines))
        return

    by_dividend, dividend_count = _pick_highest_dividend(
        C, market_map, context['trade_date'], POOL_SIZE,
    )
    progress_lines.append(
        f"  股息筛选  有分红 {dividend_count} | 入池 {len(by_dividend)}/{POOL_SIZE}"
    )
    if not by_dividend:
        progress_lines.append("  [结束] 近一年没有有效现金分红数据")
        print('\n'.join(progress_lines))
        return

    by_growth, growth_count = _pick_top_growth(
        C, by_dividend, context['trade_date'], TOP_GROWTH,
    )
    progress_lines.append(
        f"  财务筛选  有效 {growth_count} | 入池 {len(by_growth)}/{TOP_GROWTH}"
    )
    if not by_growth:
        progress_lines.append("  [结束] 没有有效净利润同比增长数据，请确认财务数据已下载")
        print('\n'.join(progress_lines))
        return

    picks = sorted(by_growth, key=lambda item: item['price'])[:TARGET_NUM]
    progress_lines.append(
        f"  最终选股  {len(picks)}/{TARGET_NUM} | 用时 {time.time() - started_at:.1f} 秒"
    )

    text = _result_text(context, picks, progress_lines, len(blacklist), invalid_blacklist_rows)
    print(text)
    if OUTPUT_CSV:
        result_path = _write_result(context, picks)
        print(f"  结果已保存: {result_path}")


# ============================== 结果输出 ==============================
def _result_text(context, picks, progress_lines, blacklist_count, invalid_blacklist_rows):
    selection_label = _selection_label(context)
    lines = [""]
    lines.append('=' * 108)
    lines.append('  红利股选股2(模拟盘)')
    lines.append(
        f"  基准 {selection_label} | 周期 {context['period']} | 板块 {SECTOR} | "
        f"黑名单 {blacklist_count} 只"
    )
    lines.append(
        f"  流程 股息率TOP {POOL_SIZE} -> 净利润增长TOP {TOP_GROWTH} -> "
        f"低价 {TARGET_NUM} 只"
    )
    if invalid_blacklist_rows:
        lines.append(f"  [提示] 黑名单有 {invalid_blacklist_rows} 个非空条目未识别，已忽略")
    lines.append('=' * 108)
    lines.extend(progress_lines)
    lines.extend(_picks_lines(picks, context))
    return '\n'.join(lines) + '\n'


def _result_path(context):
    """结果文件路径: 选股结果/红利股选股/YYYY-MM-DD/红利股选股YYYY-MM-DD HH.MM.csv"""
    bar_time = context['bar_time']  # YYYYMMDDHHMMSS
    date_dir = f"{bar_time[:4]}-{bar_time[4:6]}-{bar_time[6:8]}"
    stamp = f"{date_dir} {bar_time[8:10]}.{bar_time[10:12]}"
    return os.path.join(
        OUTPUT_ROOT, f"{STRATEGY_NAME}选股", date_dir,
        f"{STRATEGY_NAME}选股{stamp}.csv",
    )


def _write_result(context, picks):
    """写入 CSV 结果文件(含表头)，返回文件路径。"""
    path = _result_path(context)
    parent = os.path.dirname(path)
    if parent and not os.path.exists(parent):
        os.makedirs(parent)
    selection_time = _selection_label(context)
    with open(path, 'w', newline='', encoding='utf-8-sig') as file_obj:
        writer = csv.writer(file_obj)
        writer.writerow(_CSV_HEADER)
        for rank, item in enumerate(picks, 1):
            writer.writerow([
                rank,
                selection_time,
                item['name'],
                item['code'],
                round(item['yield'], 6),
                round(item['growth'], 6),
                round(item['price'], 4),
                round(item['change_pct'], 6),
                item.get('remark', ''),
            ])
    return path


def _selection_label(context):
    """选股时间显示: 分钟周期带时分秒，日线周期只显示日期。"""
    return _format_datetime(
        context['bar_time'], not _is_daily_period(context['period']),
    )


def _picks_lines(picks, context):
    if not picks:
        return ['  无数据']

    select_label = _selection_label(context)
    rank_digits = len(str(len(picks)))
    show_time = not _is_daily_period(context['period'])
    columns = [
        ('序号', max(4, rank_digits), 'right'),
        ('选股时间', 19 if show_time else 10, 'center'),
        ('股票名称', 12, 'left'),
        ('股票代码', 10, 'center'),
        ('股息率(%)', 10, 'right'),
        ('净利润增长', 12, 'right'),
        ('收盘价', 10, 'right'),
        ('涨跌幅', 10, 'right'),
    ]
    separator = ' │ '
    line_width = sum(width for _, width, _ in columns) + len(separator) * (len(columns) - 1)
    header = separator.join(_title_cell(title, width) for title, width, _ in columns)
    lines = ['──' + '─' * line_width, ' ' + header, '──' + '─' * line_width]

    for rank, item in enumerate(picks, 1):
        values = [
            str(rank).zfill(rank_digits),
            select_label,
            item['name'],
            item['code'],
            f"{item['yield']:.2f}",
            f"{item['growth']:+.2f}%",
            f"{item['price']:.2f}",
            f"{item['change_pct']:+.2f}%",
        ]
        row = separator.join(
            _stock_name_cell(value, width) if index == 2 else _cell(value, width, align)
            for index, (value, (_, width, align)) in enumerate(zip(values, columns))
        )
        lines.append(' ' + row)

    lines.append('──' + '─' * line_width)
    average_yield = sum(item['yield'] for item in picks) / len(picks)
    average_growth = sum(item['growth'] for item in picks) / len(picks)
    average_change_pct = sum(item['change_pct'] for item in picks) / len(picks)
    lines.append(
        f"   平均股息率 {average_yield:.2f}% | 平均净利润增长 {average_growth:+.2f}% | "
        f"平均涨跌幅 {average_change_pct:+.2f}%"
    )
    lines.append('──' + '─' * line_width)
    return lines


# ============================== 参数校验 ==============================
def _validate_parameters():
    if not (isinstance(TARGET_NUM, int) and TARGET_NUM > 0):
        raise ValueError('TARGET_NUM 必须是正整数')
    if not (isinstance(TOP_GROWTH, int) and TOP_GROWTH >= TARGET_NUM):
        raise ValueError('TOP_GROWTH 必须是大于等于 TARGET_NUM 的整数')
    if not (isinstance(POOL_SIZE, int) and POOL_SIZE >= TOP_GROWTH):
        raise ValueError('POOL_SIZE 必须是大于等于 TOP_GROWTH 的整数')
    if not (isinstance(BATCH_SIZE, int) and BATCH_SIZE > 0):
        raise ValueError('BATCH_SIZE 必须是正整数')
    if not (isinstance(MIN_LISTED_DAYS, int) and MIN_LISTED_DAYS >= 0):
        raise ValueError('MIN_LISTED_DAYS 必须是非负整数')


def _resolve_select_context(C, end_time=None):
    """基于交易日历基准确定选股时点。

    end_time: 触发时刻(YYYYMMDDHHMMSS)，作为选股时点；
    不传时取当前时刻。实时价由 get_full_tick 提供，前一交易日收盘价
    从交易日历基准的本地日线读取(init 已下载补齐)。
    """
    period = str(getattr(C, 'period', '') or '1d')
    if end_time:
        bar_time = str(end_time)
    else:
        bar_time = _dt.datetime.now().strftime('%Y%m%d%H%M%S')
    trade_date = bar_time[:8]

    daily_kwargs = {
        'fields': ['close'],
        'stock_code': [TRADING_CALENDAR_CODE],
        'period': '1d',
        'end_time': trade_date,
        'count': 20,
        'subscribe': False,  # 本地日线(init 已下载); 不订阅不占用额度
        'fill_data': True,
    }
    try:
        daily_data = C.get_market_data_ex(**daily_kwargs)
    except Exception as error:
        raise RuntimeError(f'基准日线读取失败: {error}')
    daily_frame = daily_data.get(TRADING_CALENDAR_CODE) if daily_data else None
    daily_rows = _close_rows(daily_frame)
    if not daily_rows:
        raise RuntimeError(
            f'交易日历基准 {TRADING_CALENDAR_CODE} 本地无日线数据，'
            '请确认 init 已完成历史数据下载'
        )
    if _close_on_date(daily_rows, trade_date) is None:
        # 本地日线缺少选股日, 说明历史数据未下载/陈旧
        raise RuntimeError(
            f'交易日历基准 {TRADING_CALENDAR_CODE} 的本地日线数据缺少选股日 {trade_date}，'
            '数据可能陈旧，请确认 init 已下载历史数据后重试'
        )
    previous_trade_date = _previous_trade_date(daily_rows, trade_date)
    if previous_trade_date is None:
        raise RuntimeError(
            f'交易日历基准 {TRADING_CALENDAR_CODE} 的本地日线缺少 {trade_date} 之前的交易日行情，'
            '请确认 init 已下载历史数据'
        )

    return {
        'period': period,
        'bar_time': bar_time,
        'trade_date': trade_date,
        'previous_trade_date': previous_trade_date,
    }


def _load_blacklist(source):
    if source is None or (isinstance(source, str) and not source.strip()):
        return set(), 0
    if isinstance(source, (list, tuple, set, frozenset)):
        return _parse_blacklist_entries(source)
    if not isinstance(source, str):
        raise ValueError(
            'BLACKLIST_PATH 仅支持文件路径字符串或股票代码数组'
        )

    file_path = source.strip()
    try:
        with open(file_path, 'rb') as file_obj:
            raw = file_obj.read()
    except Exception as error:
        raise RuntimeError(f'黑名单文件无法读取: {file_path} ({error})')

    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        try:
            text = raw.decode('gb18030')
        except UnicodeDecodeError:
            raise RuntimeError(f'黑名单文件不是 UTF-8 或 GB18030 文本: {file_path}')
    return _parse_blacklist_entries(text.splitlines())


def _parse_blacklist_entries(entries):
    codes = set()
    invalid_entries = 0
    pattern = re.compile(r'(?<!\d)(\d{6})\s*\.\s*(SH|SZ|BJ)(?![A-Z])', re.IGNORECASE)
    for entry in entries:
        stripped = str(entry).strip()
        if not stripped:
            continue
        match = pattern.search(stripped)
        if match is None:
            invalid_entries += 1
            continue
        codes.add(f"{match.group(1)}.{match.group(2).upper()}")
    return codes, invalid_entries


def _ensure_history_data(C):
    """检查板块股票的本地日线历史，缺失时调用 download_history_data 补齐。

    实时价由 get_full_tick 提供；前一交易日收盘价(涨跌幅)从本地日线读取，
    因此必须确保板块股票日线已下载。init 阶段只能读本地数据(不能订阅)，
    用 subscribe=False 检查本地是否已有日线，再对缺失的逐个下载。
    """
    end_day = _dt.datetime.now().strftime('%Y%m%d')
    start_day = (_dt.datetime.now() - _dt.timedelta(days=HISTORY_DAYS)).strftime('%Y%m%d')

    try:
        all_stocks = C.get_stock_list_in_sector(SECTOR) or []
    except Exception as error:
        print(f"  [警告] 读取板块股票列表失败,跳过历史数据检查: {error}")
        return
    codes = [str(code).strip().upper() for code in all_stocks if not str(code).strip().upper().endswith('.BJ')]
    # 交易日历基准不属板块, 单独加入检查
    if TRADING_CALENDAR_CODE not in codes:
        codes.append(TRADING_CALENDAR_CODE)
    if not codes:
        print("  [警告] 板块股票列表为空,跳过历史数据检查")
        return

    missing = []
    for start in range(0, len(codes), BATCH_SIZE):
        batch = codes[start:start + BATCH_SIZE]
        try:
            data = C.get_market_data_ex(
                fields=['close'], stock_code=batch, period='1d',
                start_time=start_day, end_time=end_day,
                subscribe=False, fill_data=False,
            )
        except Exception as error:
            print(f"  [警告] 历史数据检查批次 {start // BATCH_SIZE + 1} 失败: {error}")
            continue
        for code in batch:
            frame = data.get(code) if data else None
            rows = _close_rows(frame)
            if not rows:
                missing.append(code)
    if not missing:
        print(f"  历史数据检查: 全市场 {len(codes)} 只均已就绪")
        return

    print(f"  历史数据检查: {len(codes)} 只中 {len(missing)} 只缺日线,开始下载...")
    downloaded = 0
    failed = []
    for code in missing:
        try:
            # 下载日线: 起点 HISTORY_DAYS 前, 到当日
            download_history_data(code, '1d', start_day, end_day)
            downloaded += 1
        except Exception as error:
            failed.append((code, str(error)))
            if len(failed) >= 5:
                break
    print(f"  历史数据下载: 完成 {downloaded} 只" + (f",失败 {len(failed)} 只: {failed}" if failed else ""))


def _tick_price(tick):
    """全推快照 → 最新价(实时); 无效返回 None。"""
    if not tick:
        return None
    price = _finite_number(tick.get('lastPrice'))
    return price if price is not None and price > 0 else None


def _finite_number(value):
    try:
        number = float(value)
    except Exception:
        return None
    return number if math.isfinite(number) else None


def _filter_stocks(C, stocks, blacklist, trade_date):
    stats = {'blacklist': 0, 'bj': 0, 'st': 0, 'new_listing': 0, 'risk': 0, 'no_detail': 0}
    select_date = _dt.datetime.strptime(trade_date, '%Y%m%d').date()
    result = []
    seen = set()

    for raw_code in stocks:
        code = str(raw_code).strip().upper()
        if not code or code in seen:
            continue
        seen.add(code)
        if code in blacklist:
            stats['blacklist'] += 1
            continue
        if code.endswith('.BJ'):
            stats['bj'] += 1
            continue
        try:
            info = C.get_instrumentdetail(code)
        except Exception:
            info = None
        if not info:
            stats['no_detail'] += 1
            continue

        name = str(info.get('InstrumentName', '') or '')
        upper_name = name.upper()
        if 'ST' in upper_name or 'PT' in upper_name:
            stats['st'] += 1
            continue
        # 上市不满 MIN_LISTED_DAYS 天(与ST同级过滤)；上市时间缺失无法判定时同样剔除
        listed_date = _parse_listed_date(info.get('OpenDate'))
        if listed_date is None or (select_date - listed_date).days < MIN_LISTED_DAYS:
            stats['new_listing'] += 1
            continue
        status = info.get('InstrumentStatus')
        try:
            has_risk_status = status is not None and float(status) > 0
        except (TypeError, ValueError):
            has_risk_status = True
        if has_risk_status or info.get('IsTrading') is False:
            stats['risk'] += 1
            continue

        state.names[code] = name or code.split('.')[0]
        result.append(code)
    return result, stats


def _get_market_snapshot(C, stocks, context):
    result = {}
    trade_date = context['trade_date']
    previous_trade_date = context['previous_trade_date']

    for start in range(0, len(stocks), BATCH_SIZE):
        batch = stocks[start:start + BATCH_SIZE]
        try:
            # 实时价走 get_full_tick(全推, 无订阅数量限制; 避免订阅超限返回前值填充)
            ticks = C.get_full_tick(batch)
        except Exception as error:
            print(f"  [警告] 行情批次 {start // BATCH_SIZE + 1} 读取失败: {error}")
            continue
        try:
            # 前收价读本地日线即可(历史数据, init 已下载, 不占用订阅额度)
            daily_data = C.get_market_data_ex(
                fields=['close'], stock_code=batch, end_time=trade_date,
                period='1d', count=10, subscribe=False, fill_data=True,
            )
        except Exception:
            daily_data = None

        for code in batch:
            price = _tick_price(ticks.get(code) if ticks else None)
            if price is None:
                continue
            daily_rows = _close_rows(daily_data.get(code) if daily_data else None)
            previous_close = _close_on_date(daily_rows, previous_trade_date)
            if previous_close is None:
                continue
            result[code] = {
                'code': code,
                'name': state.names.get(code, code.split('.')[0]),
                'price': price,
                'previous_close': previous_close,
                'change_pct': (price / previous_close - 1.0) * 100.0,
            }
    return result


def _close_rows(frame):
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
            close = float(frame.iloc[position]['close'])
            if bar_time and math.isfinite(close) and close > 0:
                rows.append((bar_time, close))
        except Exception:
            continue
    rows.sort(key=lambda item: item[0])
    return rows


def _close_on_date(rows, trade_date):
    matches = [close for bar_time, close in rows if bar_time[:8] == trade_date]
    return matches[-1] if matches else None


def _previous_trade_date(rows, trade_date):
    dates = sorted({bar_time[:8] for bar_time, _ in rows if bar_time[:8] < trade_date})
    return dates[-1] if dates else None


def _pick_highest_dividend(C, market_map, trade_date, limit):
    result = []
    for code, market in market_map.items():
        try:
            factors = C.get_divid_factors(code) or {}
            dividend_ps = _trailing_year_dividend(factors, trade_date)
        except Exception:
            continue
        if dividend_ps <= 0:
            continue
        item = market.copy()
        item['dividend_ps'] = dividend_ps
        item['yield'] = dividend_ps / item['price'] * 100.0
        result.append(item)

    result.sort(key=lambda item: item['yield'], reverse=True)
    return result[:limit], len(result)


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


def _short_diagnostic_repr(value, limit=800):
    try:
        text = repr(value)
    except Exception as error:
        text = f"<repr失败: {type(error).__name__}: {error}>"
    text = text.replace("\r", "\\r").replace("\n", "\\n")
    return text if len(text) <= limit else text[:limit] + "...<已截断>"


def _financial_value_diagnostic(stock_data, series, ordered=None, raw_value=None, converted=None):
    parts = [
        f"股票容器类型={type(stock_data).__name__}",
        f"字段类型={type(series).__name__}",
        f"字段原始值={_short_diagnostic_repr(series)}",
    ]
    if ordered is not None:
        try:
            latest_index = ordered.index[-1]
        except Exception:
            latest_index = "<索引不可用>"
        parts.append(f"最后索引={_short_diagnostic_repr(latest_index)}")
    if raw_value is not None:
        parts.extend((
            f"最后原始类型={type(raw_value).__name__}",
            f"最后原始值={_short_diagnostic_repr(raw_value)}",
        ))
    if converted is not None:
        parts.append(f"float结果={_short_diagnostic_repr(converted)}")
    return "; ".join(parts)


def _should_print_financial_diagnostic(reason):
    return not str(reason).startswith("du_profit_rate 数据异常:")


def _pick_top_growth(C, candidates, trade_date, limit):
    codes = [item['code'] for item in candidates]
    start_date = (
        _dt.datetime.strptime(trade_date, '%Y%m%d') - _dt.timedelta(days=550)
    ).strftime('%Y%m%d')
    try:
        financial = C.get_financial_data(
            ['PERSHAREINDEX.du_profit_rate'], codes, start_date, trade_date,
            report_type='announce_time',
        )
    except Exception as error:
        print(f"  [警告] 财务数据读取失败: {error}")
        return [], 0

    financial_get = getattr(financial, 'get', None)
    if not callable(financial_get):
        print(
            "  [警告] 财务数据返回容器不支持 get(股票代码): "
            f"{type(financial).__name__}; 原始值={_short_diagnostic_repr(financial)}"
        )
        return [], 0

    result = []
    failures = []
    warnings = []
    for item in candidates:
        code = item['code']
        stock_data = None
        try:
            stock_data = financial_get(code)
        except Exception as error:
            failures.append((
                code,
                f"股票财务容器读取异常: {type(error).__name__}: {error}",
                f"顶层容器类型={type(financial).__name__}",
            ))
            continue
        if stock_data is None:
            failures.append((
                code,
                "缺少股票财务容器",
                f"顶层容器类型={type(financial).__name__}",
            ))
            continue
        stock_get = getattr(stock_data, 'get', None)
        if not callable(stock_get):
            failures.append((
                code,
                f"股票财务容器不支持 get(字段名): {type(stock_data).__name__}",
                f"股票容器原始值={_short_diagnostic_repr(stock_data)}",
            ))
            continue
        try:
            series = stock_get('du_profit_rate')
        except Exception as error:
            failures.append((
                code,
                f"du_profit_rate 字段读取异常: {type(error).__name__}: {error}",
                f"股票容器类型={type(stock_data).__name__}; 股票容器原始值={_short_diagnostic_repr(stock_data)}",
            ))
            continue
        if series is None:
            failures.append((
                code,
                "缺少 du_profit_rate 字段",
                f"股票容器类型={type(stock_data).__name__}; 股票容器原始值={_short_diagnostic_repr(stock_data)}",
            ))
            continue
        ordered = None
        raw_growth = None
        try:
            ordered = series.sort_index()
            if len(ordered) == 0:
                failures.append((
                    code,
                    "du_profit_rate 无有效数据",
                    _financial_value_diagnostic(stock_data, series, ordered),
                ))
                continue
            raw_growth = ordered.iloc[-1]
            growth = float(raw_growth)
        except Exception as error:
            failures.append((
                code,
                f"du_profit_rate 解析失败: {type(error).__name__}: {error}",
                _financial_value_diagnostic(stock_data, series, ordered, raw_growth),
            ))
            continue
        if math.isnan(growth):
            warnings.append((
                code,
                "du_profit_rate 为 NaN，按 0 处理",
                _financial_value_diagnostic(stock_data, series, ordered, raw_growth, growth),
            ))
            growth = 0.0
        elif not math.isfinite(growth):
            failures.append((
                code,
                "du_profit_rate 不是有效有限值",
                _financial_value_diagnostic(stock_data, series, ordered, raw_growth, growth),
            ))
            continue
        if abs(growth) > EXTREME_GROWTH_WARNING_ABS:
            warnings.append((
                code,
                f"du_profit_rate 数据异常: {growth}",
                _financial_value_diagnostic(stock_data, series, ordered, raw_growth, growth),
            ))
        picked = item.copy()
        picked['growth'] = growth
        result.append(picked)
    if failures:
        print(f"  [警告] 财务数据获取失败: {len(failures)}/{len(candidates)} 只")
        for code, reason, diagnostic in failures:
            print(f"    {code}: {reason}")
            print(f"      原始诊断: {diagnostic}")
    if warnings:
        print(f"  [提示] 财务数据警告: {len(warnings)}/{len(candidates)} 只")
        for code, reason, diagnostic in warnings:
            print(f"    {code}: {reason}")
            if _should_print_financial_diagnostic(reason):
                print(f"      原始诊断: {diagnostic}")
    result.sort(key=lambda item: (-item['growth'], item['code']))
    return result[:limit], len(result)


# ============================== 表格工具 ==============================
def _title_cell(value, width):
    """列表标题按中文2格、其他字符1格居中。"""
    return _mixed_text_cell(value, width, 'center')


def _stock_name_cell(value, width):
    """股票名称按中文2格、其他字符1格左对齐。"""
    return _mixed_text_cell(value, width, 'left')


def _mixed_text_cell(value, width, align):
    text = _truncate_mixed_text(str(value), width)
    return _align_cell(text, width, _mixed_text_width(text), align)


def _mixed_text_width(text):
    """计算文本宽度：中文字符占2格，其他所有字符占1格。"""
    return sum(2 if _is_chinese_character(character) else 1 for character in str(text))


def _truncate_mixed_text(text, width):
    result = []
    used = 0
    for character in str(text):
        character_width = 2 if _is_chinese_character(character) else 1
        if used + character_width > width:
            break
        result.append(character)
        used += character_width
    return ''.join(result)


def _is_chinese_character(character):
    codepoint = ord(character)
    return (
        0x3400 <= codepoint <= 0x4DBF
        or 0x4E00 <= codepoint <= 0x9FFF
        or 0xF900 <= codepoint <= 0xFAFF
        or 0x20000 <= codepoint <= 0x2FA1F
        or 0x30000 <= codepoint <= 0x323AF
    )


def _cell(value, width, align='right'):
    text = str(value)[:width]
    return _align_cell(text, width, len(text), align)


def _align_cell(text, width, text_width, align):
    padding = max(width - text_width, 0)
    if align == 'left':
        return text + ' ' * padding
    if align == 'center':
        left = padding // 2
        return ' ' * left + text + ' ' * (padding - left)
    return ' ' * padding + text


# ============================== 时间工具 ==============================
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


def _format_datetime(value, show_time):
    parsed = _dt.datetime.strptime(value, '%Y%m%d%H%M%S')
    return parsed.strftime('%Y-%m-%d %H:%M:%S' if show_time else '%Y-%m-%d')


def _parse_listed_date(value):
    """把 get_instrumentdetail 的上市时间(OpenDate)解析为 date；无法解析时返回 None。

    兼容 'YYYYMMDD' 字符串/整数、毫秒/秒时间戳、datetime 等格式。
    """
    if value is None or str(value).strip() == '':
        return None
    if hasattr(value, 'strftime'):
        try:
            if hasattr(value, 'date'):
                return value.date()
            return _dt.datetime.strptime(str(value)[:10], '%Y-%m-%d').date()
        except Exception:
            pass
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if not math.isfinite(number):
            return None
        if 19000101 <= number <= 20991231:
            try:
                return _dt.datetime.strptime(str(int(number)), '%Y%m%d').date()
            except ValueError:
                return None
        if number > 100000000000:
            number /= 1000.0
        try:
            return _dt.datetime.fromtimestamp(number).date()
        except (ValueError, OSError, OverflowError):
            return None
    digits = ''.join(character for character in str(value) if character.isdigit())
    if len(digits) >= 8:
        try:
            return _dt.datetime.strptime(digits[:8], '%Y%m%d').date()
        except ValueError:
            pass
    return None


def _is_daily_period(period):
    return str(period).strip().lower() in ('1d', 'd', 'day', 'daily')
