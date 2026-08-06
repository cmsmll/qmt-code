#coding:gbk
"""
微盘净利润增长轮动策略 - 一篮子组合交易
===========================================
运行方式:在模型交易界面添加此策略并选择模拟账号。
时间线:
  09:30~14:45 按自然时钟每5分钟打印一次选股信息
  14:45~14:58 计算目标仓位与当前持仓差额,创建一个动态股票篮子,
               再通过一次普通账户一键买卖组合委托提交全部买卖腿。

选股价格统一使用当前5分钟K线的最新价;财务数据使用截至当前日期已公告的数据。
组合委托采用QMT set_basket + passorder(35, 2101)契约:篮子中每腿quantity为差额股数,
optType为23(买入)或24(卖出),passorder的volume固定为1份。
"""

import datetime
import math


class _State:
    pass


state = _State()
state.current_date = ''
state.last_print_slot = ''
state.last_rebalance_date = ''
state.last_attempt_ts = 0
state.instrument_cache = {}

# ============================== 策略参数 ==============================
SECTOR = "沪深A股"
POOL_SIZE = 400
TOP_GROWTH = 80
TARGET_NUM = 40
MAX_CAPITAL = 1000000
BUY_CASH_BUFFER = 0.02

REBALANCE_HOUR = 14
REBALANCE_MIN = 45
REBALANCE_CUTOFF_HOUR = 14
REBALANCE_CUTOFF_MIN = 58
PRINT_INTERVAL_MINUTES = 5
RETRY_INTERVAL_SECONDS = 60

# 动态篮子名称在本客户端内复用;每日提交的remark仍带交易日,用于防止重启后重复下单。
BASKET_NAME = '微盘净利轮动一键篮子'
STRATEGY_NAME = '微盘一篮子模拟盘'
ACTIVE_ORDER_STATUS = {48, 49, 50, 51, 52, 55, 86, 255}
TERMINAL_ORDER_STATUS = {53, 54, 56, 57}
# =====================================================================


def init(C):
    try:
        C.set_universe(['000001.SH'])
    except Exception as e:
        print(f"【一篮子模拟盘】set_universe 失败: {e}")

    try:
        state.acct = account
        state.acct_type = accountType
    except Exception as e:
        state.acct = ''
        state.acct_type = 'STOCK'
        print(f"【一篮子模拟盘】读取账号失败: {e}")

    state.current_date = ''
    state.last_print_slot = ''
    state.last_rebalance_date = ''
    state.last_attempt_ts = 0
    state.instrument_cache = {}

    print("=" * 72)
    print("  微盘净利润增长轮动策略 - 一篮子组合交易")
    print(f"  板块: {SECTOR}")
    print(f"  选股: 市值最小{POOL_SIZE}->净利润增长TOP{TOP_GROWTH}->最低价{TARGET_NUM}只")
    print(f"  换仓窗口: {REBALANCE_HOUR:02d}:{REBALANCE_MIN:02d}~{REBALANCE_CUTOFF_HOUR:02d}:{REBALANCE_CUTOFF_MIN:02d}")
    print(f"  资金上限: {'不限制' if MAX_CAPITAL is None else MAX_CAPITAL}")
    print(f"  委托方式: set_basket + passorder(35, 2101), 1个一键买卖组合")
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
    market_open = 9 * 60 + 30
    rebalance_start = REBALANCE_HOUR * 60 + REBALANCE_MIN
    rebalance_cutoff = REBALANCE_CUTOFF_HOUR * 60 + REBALANCE_CUTOFF_MIN
    if minute_of_day < market_open or minute_of_day >= 15 * 60:
        return

    if rebalance_start <= minute_of_day <= rebalance_cutoff:
        if state.last_rebalance_date == day:
            return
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

    slot_minute = (now.minute // PRINT_INTERVAL_MINUTES) * PRINT_INTERVAL_MINUTES
    slot = now.strftime('%Y%m%d%H') + f'{slot_minute:02d}'
    if slot == state.last_print_slot:
        return
    try:
        _print_stock_info(C, now)
        state.last_print_slot = slot
    except Exception as e:
        print(f"  [错误] 选股异常,下根K线重试: {e}")


def _print_stock_info(C, now=None):
    now = now or datetime.datetime.now()
    final, basis_time = _select_stocks(C, now)
    dt_str = now.strftime('%Y-%m-%d %H:%M:%S')
    print(f"\n  选股价格基准: {_display_datetime(basis_time)} 当前5分钟K线")
    print(f"  {'序号':>2} {'日期时间':>19} {'股票名称':<10} {'代码':>10} {'总市值(亿)':>12} {'净利润同比%':>12} {'最新价':>8}")
    print(f"  {'-'*2} {'-'*19} {'-'*10} {'-'*10} {'-'*12} {'-'*12} {'-'*8}")
    for rank, item in enumerate(final, 1):
        print(
            f"  {rank:02d}  {dt_str:>19} {item['name']:<10} {item['code']:>10} "
            f"{item['mcap']/1e8:>12.2f} {item['growth']:>+11.1f}% {item['price']:>8.2f}"
        )


def _execute_rebalance(C, now=None):
    now = now or datetime.datetime.now()
    day = now.strftime('%Y%m%d')
    print(f"\n  ===== {now.strftime('%Y-%m-%d %H:%M:%S')} 执行一篮子换仓 =====")

    if not state.acct:
        print("  [错误] 未获取到账号信息,将重试")
        return False
    if str(state.acct_type).upper() != 'STOCK':
        print(f"  [错误] passorder(35)仅用于普通股票账户,当前类型为{state.acct_type}")
        return False

    final, basis_time = _select_stocks(C, now)
    if len(final) != TARGET_NUM:
        print(f"  [错误] 最终股票池仅{len(final)}只,要求{TARGET_NUM}只,禁止换仓")
        return False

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

    print(f"  选股价格基准: {_display_datetime(basis_time)} 当前5分钟K线")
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
    try:
        passorder(
            35, 2101, state.acct, BASKET_NAME, 5, -1, 1,
            STRATEGY_NAME, 2, remark, C,
        )
    except Exception as e:
        print(f"  [错误] 一篮子组合委托提交失败: {e}")
        return False

    print(f"  [已提交] 一键买卖篮子 {BASKET_NAME},共{len(basket_stocks)}条差额腿,1份")
    _print_basket_order_details(basket_stocks, current_holdings, target_codes)
    print("  提交不代表成交;买卖腿由QMT组合任务按篮子差额执行")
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

    capital_limit = total_asset if MAX_CAPITAL is None else min(total_asset, float(MAX_CAPITAL))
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
    return f"MPB{day[2:]}"


def _select_stocks(C, now=None):
    now = now or datetime.datetime.now()
    basis_time = _current_bar_time(C, now)
    cutoff_date = basis_time[:8]

    state.instrument_cache = {}
    all_stocks = C.get_stock_list_in_sector(SECTOR)
    filtered = _filter_stocks(C, all_stocks)
    print(f"  股票池: 全市场{len(all_stocks)} -> 合格{len(filtered)}")
    if len(filtered) < POOL_SIZE:
        raise RuntimeError(f'合格股票仅{len(filtered)}只,不足{POOL_SIZE}只')

    by_mcap = _pick_smallest_mcap(C, filtered, POOL_SIZE, basis_time)
    print(f"  当前5分钟价格: 有效{len(by_mcap)},要求{POOL_SIZE}")
    if len(by_mcap) != POOL_SIZE:
        raise RuntimeError(f'当前5分钟有效价格仅{len(by_mcap)}只,不足{POOL_SIZE}只')

    by_growth = _pick_top_growth(C, by_mcap, TOP_GROWTH, cutoff_date)
    print(f"  财务数据: 入选{len(by_growth)},要求{TOP_GROWTH}")
    if len(by_growth) != TOP_GROWTH:
        raise RuntimeError(f'有效净利润同比数据不足{TOP_GROWTH}只')

    final = _pick_lowest_price(by_growth, TARGET_NUM)
    if len(final) != TARGET_NUM:
        raise RuntimeError(f'最终股票池仅{len(final)}只,不足{TARGET_NUM}只')
    return final, basis_time


def _current_bar_time(C, now):
    try:
        value = timetag_to_datetime(C.get_bar_timetag(C.barpos), '%Y%m%d%H%M%S')
        digits = ''.join(ch for ch in str(value) if ch.isdigit())
        if len(digits) >= 14:
            return digits[:14]
    except Exception:
        pass
    return now.strftime('%Y%m%d%H%M%S')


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
        valid.append(code)
    if errors:
        print(f"  [警告] {errors}只股票详情读取失败,已剔除")
    return valid


def _pick_smallest_mcap(C, stocks, n, basis_time):
    batch_size = 200
    result = []
    failed_batches = 0
    invalid_rows = 0
    for start in range(0, len(stocks), batch_size):
        batch = stocks[start:start + batch_size]
        try:
            data = C.get_market_data_ex(
                fields=['close'], stock_code=batch, period='5m',
                count=1, subscribe=False,
            )
        except Exception as e:
            failed_batches += 1
            print(f"  [警告] 行情批次{start // batch_size + 1}失败: {e}")
            continue
        for code in batch:
            try:
                info = state.instrument_cache.get(code) or C.get_instrumentdetail(code)
                shares = info.get('TotalVolume') or info.get('TotalVolumn', 0)
                shares = float(shares)
                price = _latest_intraday_price(data.get(code), basis_time)
                if not math.isfinite(shares) or shares <= 0 or price is None:
                    invalid_rows += 1
                    continue
                result.append({
                    'code': code,
                    'name': _name_from_info(info, code),
                    'mcap': shares * price,
                    'price': price,
                })
            except Exception:
                invalid_rows += 1
    if failed_batches or invalid_rows:
        print(f"  [警告] 行情失败批次{failed_batches},无效股票{invalid_rows}")
    result.sort(key=lambda item: (item['mcap'], item['code']))
    return result[:n]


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


def _read_holdings(positions):
    holdings = {}
    for position in positions or []:
        code = str(position.m_strInstrumentID) + '.' + str(position.m_strExchangeID)
        total = int(getattr(position, 'm_nVolume', 0) or 0)
        can_use = int(getattr(position, 'm_nCanUseVolume', 0) or 0)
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
        tick = ticks.get(code) if ticks else None
        if not tick:
            continue
        price = _finite_number(tick.get('lastPrice'))
        if price is not None and price > 0:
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


def _latest_intraday_price(df, basis_time):
    if df is None or df.empty:
        return None
    if _format_datetime(df.index[-1]) != basis_time:
        return None
    try:
        price = float(df.iloc[-1]['close'])
    except Exception:
        return None
    return price if _valid_price(price) else None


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
