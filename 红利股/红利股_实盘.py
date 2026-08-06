#coding:gbk
# pyright: reportUndefinedVariable=false
"""
红利股实盘2
===========
盘中实时价一律走 get_full_tick(全推, 无订阅数量限制)，历史/前收价走
本地日线(subscribe=False)，去掉 set_universe 订阅依赖(handlebar 由主图K线驱动)。
若主图无法稳定驱动 handlebar，请改用 run_time / 主图设为沪深指数标的方式保证触发频率。

  - SELECT_START 开始选股时间: 过了该时间开始打印选股内容(每 SELECT_INTERVAL_MINUTES 分钟一次)
  - REBALANCE_TIME 调仓时间: 到点执行一键换仓，创建动态篮子并通过
    smart_algo_passorder 提交到「组合交易」(VWAP 智能算法，
    startTime/endTime 限 ALGO_FINISH_MINUTES 分钟完成下单)，同时打印调仓的选股内容；
    调仓完成后不再输出选股内容
  - MAX_REBALANCE_AMOUNT 最大调仓金额(元)，默认 100 万

选股逻辑(参考 红利股_模拟盘选股.py):
  1. 剔除北证、ST/PT、停牌、风险警示、上市不满 MIN_LISTED_DAYS 天
  2. 按近一年每股分红之和/当前5分钟收盘价计算股息率，取最高的 POOL_SIZE 只
  3. 按截至当日已公告的净利润同比增长率，取 TOP_GROWTH 只
  4. 按当前价格升序，取 TARGET_NUM 只

一键换仓(参考 微盘股_一篮子组合交易.py + 迅投文档 smart_algo_passorder):
  计算目标与当前持仓差额，创建动态篮子，通过 smart_algo_passorder 提交到
  「组合交易」一键买卖(组合交易 35/2101)并带 VWAP 智能算法，
  startTime/endTime 限制在 ALGO_FINISH_MINUTES 分钟(默认15)内完成下单。
"""

import datetime
import math


# ============================== 策略参数 ==============================
SECTOR = "沪深A股"
POOL_SIZE = 400
TOP_GROWTH = 80
TARGET_NUM = 40
MAX_REBALANCE_AMOUNT = 1000000   # 最大调仓金额(元)，默认 100 万
BUY_CASH_BUFFER = 0.02
MIN_LISTED_DAYS = 365            # 剔除上市不满该天数的股票

SELECT_START = '14:30'           # 开始选股时间 HH:MM，之后开始打印选股内容
SELECT_INTERVAL_MINUTES = 5      # 选股打印频率(分钟)
REBALANCE_TIME = '14:45'         # 调仓时间 HH:MM，到点执行一键换仓
REBALANCE_CUTOFF = '14:58'       # 调仓窗口截止时间，窗口内失败可重试
MARKET_END = '15:00'             # 收盘时间，之后不再输出
RETRY_INTERVAL_SECONDS = 60      # 调仓失败后的重试间隔

# 动态篮子名称在本客户端内复用;每日提交的remark仍带交易日,用于防止重启后重复下单。
BASKET_NAME = '红利股实盘2'
STRATEGY_NAME = '红利一篮子实盘2'
ACTIVE_ORDER_STATUS = {48, 49, 50, 51, 52, 55, 86, 255}
TERMINAL_ORDER_STATUS = {53, 54, 56, 57}

# 智能算法(需【智能算法】使用权限;参考迅投文档 smart_algo_passorder)
ALGO_NAME = 'VWAP'                 # 智能算法类型: VWAP/TWAP 等
ALGO_FINISH_MINUTES = 15           # 算法下单时限(分钟): endTime = 调仓时刻 + 15分钟
SMART_ALGO_LIMIT_OVER_RATE = 25    # 量比 0-100
SMART_ALGO_MIN_AMOUNT = 0          # 智能算法最小委托金额 0-100000
# =====================================================================

class _State:
    current_date = ''  # type: str
    last_print_slot = ''  # type: str
    last_rebalance_date = ''  # type: str
    last_attempt_ts = 0  # type: float
    instrument_cache = {}  # type: dict
    acct = ''  # type: str
    acct_type = 'STOCK'  # type: str

state = _State()

def init(C):
    # 数据源已全部改为 get_full_tick(全推) + 本地日线(subscribe=False)，
    # 不再通过 set_universe 订阅行情；handlebar 由主图K线(或 run_time)驱动。
    try:
        state.acct = account
        state.acct_type = accountType
    except Exception as e:
        state.acct = ''
        state.acct_type = 'STOCK'
        print(f"【红利实盘2】读取账号失败: {e}")

    state.current_date = ''
    state.last_print_slot = ''
    state.last_rebalance_date = ''
    state.last_attempt_ts = 0
    state.instrument_cache = {}

    print("=" * 72)
    print("  红利股实盘2")
    print(f"  板块: {SECTOR}")
    print(f"  选股: 股息率TOP{POOL_SIZE}->净利润增长TOP{TOP_GROWTH}->最低价{TARGET_NUM}只")
    print(f"  开始选股: {SELECT_START} 每{SELECT_INTERVAL_MINUTES}分钟打印")
    print(f"  调仓时间: {REBALANCE_TIME} (窗口至 {REBALANCE_CUTOFF})")
    print(f"  最大调仓金额: {MAX_REBALANCE_AMOUNT}")
    print(f"  委托方式: 组合交易篮子 + {ALGO_NAME}智能算法, {ALGO_FINISH_MINUTES}分钟内完成下单")
    print(f"  账号: {state.acct}  类型: {state.acct_type}")
    print("=" * 72)


def handlebar(C):
    if not C.is_last_bar():
        return

    now = datetime.datetime.now()
    day = now.strftime('%Y%m%d')
    if state.current_date != day:
        state.current_date = day
        state.last_print_slot = ''
        state.last_attempt_ts = 0

    minute_of_day = now.hour * 60 + now.minute
    select_start = _parse_hhmm(SELECT_START)
    rebalance_start = _parse_hhmm(REBALANCE_TIME)
    rebalance_cutoff = _parse_hhmm(REBALANCE_CUTOFF)
    market_end = _parse_hhmm(MARKET_END)

    if minute_of_day < select_start or minute_of_day > market_end:
        return
    if state.last_rebalance_date == day:
        # 调仓完成后不再输出选股内容
        return

    if rebalance_start <= minute_of_day <= rebalance_cutoff:
        now_ts = now.timestamp()
        if now_ts - state.last_attempt_ts < RETRY_INTERVAL_SECONDS:
            return
        state.last_attempt_ts = now_ts
        try:
            if _execute_rebalance(C, now):
                state.last_rebalance_date = day
        except Exception as e:
            print(f"  [错误] 换仓异常,将在一分钟后重试: {e}")
        return

    if minute_of_day > rebalance_cutoff:
        return

    # SELECT_START <= now < REBALANCE_TIME: 定时打印选股内容
    if (minute_of_day - select_start) % SELECT_INTERVAL_MINUTES != 0:
        return
    slot = now.strftime('%Y%m%d%H%M')
    if slot == state.last_print_slot:
        return
    try:
        _print_stock_info(C, now)
        state.last_print_slot = slot
    except Exception as e:
        print(f"  [错误] 选股异常,下根K线重试: {e}")


def _parse_hhmm(value):
    text = str(value).strip()
    hour_text, minute_text = text.split(':', 1)
    return int(hour_text) * 60 + int(minute_text)


def _print_stock_info(C, now=None):
    now = now or datetime.datetime.now()
    final, basis_time = _select_stocks(C, now)
    _print_selection(final, basis_time, now)


def _print_selection(final, basis_time, now=None):
    """模拟盘风格打印选股内容(对齐表格, 不落盘)。"""
    now = now or datetime.datetime.now()
    select_label = _display_datetime(basis_time)
    print(f"\n  选股价格基准: {select_label} 实时最新价")
    print('\n'.join(_picks_lines(final, select_label)))


def _picks_lines(picks, select_label):
    if not picks:
        return ['  无数据']

    rank_digits = len(str(len(picks)))
    columns = [
        ('序号', max(4, rank_digits), 'right'),
        ('选股时间', 19, 'center'),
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
    average_change = sum(item['change_pct'] for item in picks) / len(picks)
    lines.append(
        f"   平均股息率 {average_yield:.2f}% | 平均净利润增长 {average_growth:+.2f}% | "
        f"平均涨跌幅 {average_change:+.2f}%"
    )
    lines.append('──' + '─' * line_width)
    return lines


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


def _previous_close(frame, trade_date):
    """日线 frame → 最近一个早于 trade_date 的收盘价(前收价); 无则 None。"""
    if frame is None:
        return None
    try:
        row_count = len(frame)
    except Exception:
        return None
    closes = []
    for position in range(row_count):
        try:
            bar_time = _format_datetime(frame.index[position])
            close = float(frame.iloc[position]['close'])
            if bar_time and bar_time[:8] < trade_date and _valid_price(close):
                closes.append(close)
        except Exception:
            continue
    return closes[-1] if closes else None


def _execute_rebalance(C, now=None):
    now = now or datetime.datetime.now()
    day = now.strftime('%Y%m%d')
    print(f"\n  ===== {now.strftime('%Y-%m-%d %H:%M:%S')} 执行一篮子换仓 =====")

    if not state.acct:
        print("  [错误] 未获取到账号信息,将重试")
        return False
    if str(state.acct_type).upper() != 'STOCK':
        print(f"  [错误] 算法单仅用于普通股票账户,当前类型为{state.acct_type}")
        return False

    final, basis_time = _select_stocks(C, now)
    if len(final) != TARGET_NUM:
        print(f"  [错误] 最终股票池仅{len(final)}只,要求{TARGET_NUM}只,禁止换仓")
        return False
    # 打印调仓的选股内容(模拟盘风格)
    _print_selection(final, basis_time, now)

    try:
        accounts = get_trade_detail_data(state.acct, state.acct_type, 'account')
    except Exception as e:
        print(f"  [错误] 获取账户资金失败,禁止下单: {e}")
        return False
    if not accounts:
        print("  [错误] 未查询到账户资金,禁止下单")
        return False

    account_info = accounts[0]
    available_cash = _finite_number(getattr(account_info, 'm_dAvailable', None))
    total_asset = _finite_number(getattr(account_info, 'm_dBalance', None))
    instrument_value = _finite_number(getattr(account_info, 'm_dInstrumentValue', None))
    if available_cash is None or available_cash < 0:
        print("  [错误] 可用资金字段无效,禁止下单")
        return False
    if total_asset is None or total_asset <= 0:
        if instrument_value is not None and instrument_value >= 0:
            total_asset = available_cash + instrument_value
        else:
            print("  [错误] 总资产字段无效,禁止下单")
            return False

    try:
        positions = get_trade_detail_data(state.acct, state.acct_type, 'position')
    except Exception as e:
        print(f"  [错误] 获取持仓失败,禁止下单: {e}")
        return False
    current_holdings = _read_holdings(positions)

    try:
        orders = get_trade_detail_data(state.acct, state.acct_type, 'order')
    except Exception as e:
        print(f"  [错误] 获取委托失败,无法防止重复下单: {e}")
        return False
    active = _active_strategy_orders(orders, day)
    if active:
        print(f"  [警告] 已有{len(active)}笔本策略当日活动委托,本次不重复下单")
        return True

    target_codes = {item['code'] for item in final}
    current_codes = set(current_holdings)
    all_codes = sorted(target_codes | current_codes)
    price_map = {item['code']: item['price'] for item in final}
    price_map.update(_get_execution_prices(C, all_codes))

    missing_prices = [code for code in current_codes if not _valid_price(price_map.get(code))]
    if missing_prices:
        print(f"  [错误] {len(missing_prices)}只持仓缺少有效价格,禁止换仓: {missing_prices[:5]}")
        return False

    basket_stocks, failed, summary = _build_rebalance_basket(
        final, current_holdings, price_map, total_asset, available_cash,
    )

    print(f"  总资产: {total_asset:.2f}  可用资金: {available_cash:.2f}  目标资金: {summary['capital_limit']:.2f}")
    if summary['locked_outside_value'] > 0:
        print(f"  池外不可卖市值: {summary['locked_outside_value']:.2f},目标池预算扣减为 {summary['target_capital']:.2f}")
    print(f"  当前持仓: {len(current_codes)}只  目标持仓: {len(target_codes)}只  每只目标: {summary['per_stock_value']:.2f}")
    print(f"  篮子差额: 买入{summary['buy_legs']}腿/{summary['buy_value']:.2f}元  卖出{summary['sell_legs']}腿/{summary['sell_value']:.2f}元")

    if failed:
        print(f"  [错误] 有{len(failed)}条差额腿无法装入篮子,为避免不完整换仓,本次禁止提交")
        for label, code, volume, reason in failed:
            print(f"  {label:>6} {code:>10} {volume:>10}  {reason}")
        return False

    if not basket_stocks:
        print("  当前持仓已达到目标,无需下单")
        return True

    basket = {'name': BASKET_NAME, 'stocks': basket_stocks}
    try:
        set_basket(basket)
    except Exception as e:
        print(f"  [错误] 创建动态篮子失败,禁止提交: {e}")
        return False

    try:
        saved = get_basket(BASKET_NAME)
    except Exception as e:
        print(f"  [错误] 回读动态篮子失败,禁止提交: {e}")
        return False
    if not _basket_matches(saved, basket_stocks):
        print("  [错误] 动态篮子回读内容与预期差额不一致,禁止提交")
        return False

    remark = _basket_remark(day)
    algo_start = now.strftime('%H:%M:%S')
    algo_end = (now + datetime.timedelta(minutes=ALGO_FINISH_MINUTES)).strftime('%H:%M:%S')
    try:
        smart_algo_passorder(
            35,                        # opType: 普通账号一键买卖(组合交易)
            2101,                      # orderType: 组合、单账号、按组合股票数量(篮子份数)
            state.acct,                # 资金账号
            BASKET_NAME,               # orderCode: 篮子名称
            12,                        # prType: 市价(组合交易不支持11限价)
            0,                         # price: 市价时占位
            1,                         # volume: 篮子份数
            STRATEGY_NAME,             # 策略名
            2,                         # quickTrade: 立即下单
            remark,                    # userOrderId: 投资备注(防重)
            ALGO_NAME,                 # smartAlgoType: VWAP
            SMART_ALGO_LIMIT_OVER_RATE,  # 量比
            SMART_ALGO_MIN_AMOUNT,     # 智能算法最小委托金额
            1,                         # targetPriceLevel(冰山专用, 其他算法缺省)
            algo_start,                # startTime: 算法开始时间(当前)
            algo_end,                  # endTime: 限时完成下单
            1,                         # limitControl: 涨停不卖跌停不买
            C,
        )
    except Exception as e:
        print(f"  [错误] 智能算法组合委托提交失败: {e}")
        return False

    print(
        f"  [已提交] {ALGO_NAME}智能算法 一键买卖篮子 {BASKET_NAME},"
        f"共{len(basket_stocks)}条差额腿,1份 | 下单窗口 {algo_start}~{algo_end}"
    )
    _print_basket_order_details(basket_stocks, current_holdings, target_codes)
    print(f"  限{ALGO_FINISH_MINUTES}分钟内完成下单, 由VWAP算法拆单执行")
    return True


def _print_basket_order_details(basket_stocks, current_holdings, target_codes):
    print(f"  订单明细（组合提交1笔，共{len(basket_stocks)}条差额腿；提交不代表成交）")
    print(f"  {'序号':>2} {'类型':>6} {'代码':>10} {'数量(股)':>10} {'状态':>16}")
    for rank, leg in enumerate(basket_stocks, 1):
        code = leg['stock']
        opt_type = leg['optType']
        if opt_type == 23:
            holding = current_holdings.get(code)
            label = '加仓' if holding and holding['total'] > 0 else '买入'
        else:
            label = '减仓' if code in target_codes else '清仓'
        print(f"  {rank:02d} {label:>6} {code:>10} {int(leg['quantity']):>10} {'篮子已提交':>16}")


def _build_rebalance_basket(final, current_holdings, price_map, total_asset, available_cash):
    target_codes = {item['code'] for item in final}
    current_codes = set(current_holdings)

    locked_outside_value = 0.0
    for code in current_codes - target_codes:
        holding = current_holdings[code]
        locked_volume = max(holding['total'] - holding['can_use'], 0)
        locked_outside_value += locked_volume * price_map[code]

    capital_limit = total_asset if MAX_REBALANCE_AMOUNT is None else min(total_asset, float(MAX_REBALANCE_AMOUNT))
    target_capital = max(capital_limit - locked_outside_value, 0.0)
    per_stock_value = target_capital / TARGET_NUM
    buy_cash_left = available_cash * (1.0 - BUY_CASH_BUFFER)

    legs = []
    failed = []
    buy_value = 0.0
    sell_value = 0.0

    for code in sorted(current_codes - target_codes):
        holding = current_holdings[code]
        sell_volume = holding['can_use']
        if sell_volume <= 0:
            failed.append(('清仓', code, holding['total'], '无可用持仓'))
            continue
        legs.append({'stock': code, 'weight': 0.0, 'quantity': int(sell_volume), 'optType': 24})
        sell_value += sell_volume * price_map[code]

    for code in sorted(target_codes):
        price = price_map.get(code)
        if not _valid_price(price):
            failed.append(('调仓', code, 0, '无有效执行价格'))
            continue
        lot = _buy_lot(code)
        target_volume = int(per_stock_value / price / lot) * lot
        holding = current_holdings.get(code, {'total': 0, 'can_use': 0})
        diff = target_volume - holding['total']
        if diff >= lot:
            affordable = int(buy_cash_left / price / lot) * lot
            buy_volume = min(diff, affordable)
            if buy_volume < lot:
                failed.append(('买入', code, diff, '可用资金不足一个买入单位'))
                continue
            legs.append({'stock': code, 'weight': 0.0, 'quantity': int(buy_volume), 'optType': 23})
            buy_cash_left -= buy_volume * price
            buy_value += buy_volume * price
        elif diff <= -100:
            sell_volume = min((-diff // 100) * 100, holding['can_use'])
            if sell_volume < 100:
                failed.append(('减仓', code, -diff, '无足够可用持仓'))
                continue
            legs.append({'stock': code, 'weight': 0.0, 'quantity': int(sell_volume), 'optType': 24})
            sell_value += sell_volume * price

    summary = {
        'capital_limit': capital_limit,
        'target_capital': target_capital,
        'locked_outside_value': locked_outside_value,
        'per_stock_value': per_stock_value,
        'buy_legs': sum(leg['optType'] == 23 for leg in legs),
        'sell_legs': sum(leg['optType'] == 24 for leg in legs),
        'buy_value': buy_value,
        'sell_value': sell_value,
    }
    return legs, failed, summary


def _basket_matches(saved, expected_stocks):
    if not isinstance(saved, dict):
        return False
    actual = saved.get('stocks')
    if not isinstance(actual, (list, tuple)) or len(actual) != len(expected_stocks):
        return False

    def normalize(rows):
        result = []
        for row in rows:
            try:
                result.append((
                    str(row.get('stock', '')),
                    int(row.get('quantity', 0) or 0),
                    int(row.get('optType', 0) or 0),
                ))
            except Exception:
                return None
        return sorted(result)

    return normalize(actual) == normalize(expected_stocks)


def _basket_remark(day):
    return f"HP2{day[2:]}"


# ============================== 选股 ==============================
def _select_stocks(C, now=None):
    now = now or datetime.datetime.now()
    basis_time = now.strftime('%Y%m%d%H%M%S')   # 选股时点(显示用)
    cutoff_date = basis_time[:8]

    state.instrument_cache = {}
    all_stocks = C.get_stock_list_in_sector(SECTOR)
    filtered = _filter_stocks(C, all_stocks)
    print(f"  股票池: 全市场{len(all_stocks)} -> 合格{len(filtered)}")
    if len(filtered) < POOL_SIZE:
        raise RuntimeError(f'合格股票仅{len(filtered)}只,不足{POOL_SIZE}只')

    by_dividend = _pick_highest_dividend(C, filtered, POOL_SIZE, cutoff_date, basis_time)
    print(f"  当前实时价: 有效{len(by_dividend)},要求{POOL_SIZE}")
    if len(by_dividend) != POOL_SIZE:
        raise RuntimeError(f'当前实时有效价格仅{len(by_dividend)}只,不足{POOL_SIZE}只')

    by_growth = _pick_top_growth(C, by_dividend, TOP_GROWTH, cutoff_date)
    print(f"  财务数据: 入选{len(by_growth)},要求{TOP_GROWTH}")
    if len(by_growth) != TOP_GROWTH:
        raise RuntimeError(f'有效净利润同比数据不足{TOP_GROWTH}只')

    final = _pick_lowest_price(by_growth, TARGET_NUM)
    if len(final) != TARGET_NUM:
        raise RuntimeError(f'最终股票池仅{len(final)}只,不足{TARGET_NUM}只')
    return final, basis_time


def _filter_stocks(C, stocks):
    valid = []
    errors = 0
    for code in stocks:
        if code.endswith('.BJ'):
            continue
        try:
            info = C.get_instrumentdetail(code)
        except Exception:
            errors += 1
            continue
        if not info:
            errors += 1
            continue
        state.instrument_cache[code] = info
        name = str(info.get('InstrumentName', ''))
        if 'ST' in name.upper() or 'PT' in name.upper():
            continue
        status = info.get('InstrumentStatus')
        if status is not None and status > 0:
            continue
        if info.get('IsTrading') is False:
            continue
        listed_date = _parse_listed_date(info.get('OpenDate'))
        if listed_date is None or (datetime.datetime.now().date() - listed_date).days < MIN_LISTED_DAYS:
            continue
        valid.append(code)
    if errors:
        print(f"  [警告] {errors}只股票详情读取失败,已剔除")
    return valid


def _pick_highest_dividend(C, stocks, n, cutoff_date, basis_time):
    batch_size = 200
    trade_date = cutoff_date
    result = []
    failed_batches = 0
    invalid_rows = 0
    for start in range(0, len(stocks), batch_size):
        batch = stocks[start:start + batch_size]
        try:
            # 实时价走 get_full_tick(全推, 无订阅数量限制; 避免订阅超限返回前值填充)
            ticks = C.get_full_tick(batch)
        except Exception as e:
            failed_batches += 1
            print(f"  [警告] 行情批次{start // batch_size + 1}失败: {e}")
            continue
        try:
            # 前收价读本地日线即可(历史数据, 不占用订阅额度)
            daily = C.get_market_data_ex(
                fields=['close'], stock_code=batch, period='1d',
                end_time=trade_date, count=10, subscribe=False, fill_data=True,
            )
        except Exception:
            daily = None
        for code in batch:
            try:
                price = _tick_price(ticks.get(code) if ticks else None)
                if price is None:
                    invalid_rows += 1
                    continue
                factors = C.get_divid_factors(code) or {}
                dividend_ps = _trailing_year_dividend(factors, cutoff_date)
                if dividend_ps <= 0:
                    invalid_rows += 1
                    continue
                info = state.instrument_cache.get(code) or C.get_instrumentdetail(code)
                prev_close = _previous_close(daily.get(code) if daily else None, trade_date)
                change_pct = (price / prev_close - 1.0) * 100.0 if prev_close and price else 0.0
                result.append({
                    'code': code,
                    'name': _name_from_info(info, code),
                    'price': price,
                    'dividend_ps': dividend_ps,
                    'yield': dividend_ps / price * 100.0,
                    'change_pct': change_pct,
                })
            except Exception:
                invalid_rows += 1
    if failed_batches or invalid_rows:
        print(f"  [警告] 行情失败批次{failed_batches},无分红/无效股票{invalid_rows}")
    result.sort(key=lambda item: item['yield'], reverse=True)
    return result[:n]


def _trailing_year_dividend(factors, trade_date):
    end_date = datetime.datetime.strptime(trade_date, '%Y%m%d').date()
    try:
        start_date = end_date.replace(year=end_date.year - 1)
    except ValueError:
        start_date = end_date.replace(year=end_date.year - 1, day=28)

    dividend_ps = 0.0
    for timestamp, values in factors.items():
        try:
            event_date = datetime.datetime.fromtimestamp(float(timestamp) / 1000.0).date()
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


def _pick_top_growth(C, candidates, n, cutoff_date):
    codes = [item['code'] for item in candidates]
    start_date = _shift_date(cutoff_date, -550)
    try:
        raw = C.get_financial_data(
            ['PERSHAREINDEX.du_profit_rate'], codes, start_date, cutoff_date,
            report_type='announce_time',
        )
    except Exception as e:
        raise RuntimeError(f'财务数据读取失败: {e}')

    result = []
    invalid = 0
    for item in candidates:
        try:
            stock_data = raw.get(item['code'])
            series = stock_data.get('du_profit_rate') if stock_data is not None else None
            if series is None:
                invalid += 1
                continue
            valid = series.dropna().sort_index()
            if len(valid) == 0:
                invalid += 1
                continue
            growth = float(valid.iloc[-1])
            if not math.isfinite(growth) or growth <= -9999:
                invalid += 1
                continue
            row = dict(item)
            row['growth'] = growth
            result.append(row)
        except Exception:
            invalid += 1
    if invalid:
        print(f"  [警告] {invalid}只股票无有效净利润同比数据")
    result.sort(key=lambda item: (-item['growth'], item['code']))
    return result[:n]


def _pick_lowest_price(candidates, n):
    return sorted(candidates, key=lambda item: (item['price'], item['code']))[:n]


# ============================== 交易 ==============================
def _read_holdings(positions):
    holdings = {}
    for position in positions or []:
        code = str(position.m_strInstrumentID) + '.' + str(position.m_strExchangeID)
        total = int(getattr(position, 'm_nVolume', 0) or 0)  # type: ignore
        can_use = int(getattr(position, 'm_nCanUseVolume', 0) or 0)  # type: ignore
        if total <= 0:
            continue
        holdings[code] = {'total': total, 'can_use': max(min(can_use, total), 0)}
    return holdings


def _get_execution_prices(C, codes):
    prices = {}
    if not codes:
        return prices
    try:
        ticks = C.get_full_tick(codes)
    except Exception as e:
        print(f"  [警告] 实时行情读取失败,将使用选股收盘价: {e}")
        return prices
    for code in codes:
        price = _tick_price(ticks.get(code) if ticks else None)
        if price is not None:
            prices[code] = price
    return prices


def _active_strategy_orders(orders, day):
    prefix = _basket_remark(day)
    active = []
    for order in orders or []:
        remark = str(getattr(order, 'm_strRemark', '') or '')
        if not remark.startswith(prefix):
            continue
        status = getattr(order, 'm_nOrderStatus', None)
        try:
            status = int(status)
        except Exception:
            status = None
        if status in ACTIVE_ORDER_STATUS or status not in TERMINAL_ORDER_STATUS:
            active.append(order)
    return active


def _buy_lot(code):
    number = code.split('.')[0]
    if code.endswith('.SH') and (number.startswith('688') or number.startswith('689')):
        return 200
    return 100


def _tick_price(tick):
    """全推快照 → 最新价(实时); 无效返回 None。"""
    if not tick:
        return None
    price = _finite_number(tick.get('lastPrice'))
    return price if price is not None and price > 0 else None


# ============================== 工具 ==============================
def _format_datetime(value):
    if hasattr(value, 'strftime'):
        try:
            return value.strftime('%Y%m%d%H%M%S')
        except Exception:
            pass
    digits = ''.join(ch for ch in str(value) if ch.isdigit())
    return digits[:14] if len(digits) >= 14 else str(value)


def _display_datetime(value):
    if len(value) == 14:
        return f'{value[:4]}-{value[4:6]}-{value[6:8]} {value[8:10]}:{value[10:12]}:{value[12:14]}'
    return value


def _shift_date(value, days):
    date_value = datetime.datetime.strptime(value, '%Y%m%d') + datetime.timedelta(days=days)
    return date_value.strftime('%Y%m%d')


def _finite_number(value):
    try:
        number = float(value)
    except Exception:
        return None
    return number if math.isfinite(number) else None


def _valid_price(value):
    number = _finite_number(value)
    return number is not None and number > 0


def _name_from_info(info, code):
    name = str(info.get('InstrumentName', '') or '') if info else ''
    return name[:10] if name else code.split('.')[0]


def _parse_listed_date(value):
    """把 get_instrumentdetail 的上市时间(OpenDate)解析为 date；无法解析时返回 None。"""
    if value is None or str(value).strip() == '':
        return None
    if hasattr(value, 'strftime'):
        try:
            if hasattr(value, 'date'):
                return value.date()
            return datetime.datetime.strptime(str(value)[:10], '%Y-%m-%d').date()
        except Exception:
            pass
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if not math.isfinite(number):
            return None
        if 19000101 <= number <= 20991231:
            try:
                return datetime.datetime.strptime(str(int(number)), '%Y%m%d').date()
            except ValueError:
                return None
        if number > 100000000000:
            number /= 1000.0
        try:
            return datetime.datetime.fromtimestamp(number).date()
        except (ValueError, OSError, OverflowError):
            return None
    digits = ''.join(ch for ch in str(value) if ch.isdigit())
    if len(digits) >= 8:
        try:
            return datetime.datetime.strptime(digits[:8], '%Y%m%d').date()
        except ValueError:
            pass
    return None
