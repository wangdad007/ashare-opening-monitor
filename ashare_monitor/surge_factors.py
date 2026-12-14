"""Point-in-time inputs and pluggable factors for the three-second monitor."""
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, time
from importlib import import_module
import math
from typing import Mapping, Protocol

from .common import DataError

INDEX_NAMES = {'000001.XSHG': '上证指数', '399001.XSHE': '深证成指',
               '399006.XSHE': '创业板指', '000300.XSHG': '沪深300'}
SH_INDEX = '000001.XSHG'
INDEX_IDS = set(INDEX_NAMES) | {'000001.SH'}
KEY_WINDOWS = {'09:25': ('09:25:02', '09:27:00', '集合竞价出炉'),
               '13:00': ('13:00:00', '13:02:00', '午后开盘'),
               '14:30': ('14:30:00', '14:32:00', '尾盘扫描')}
LI_FIELDS = {'ths_limit_up_rank_score': '同花顺涨停排序分', 'limit_up_count': '涨停家数',
             'intraday_max_return_zscore': '日内最大回报 Z-score', 'turning_point_signal': '上涨转折点'}


def numeric(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def in_window(clock, start, end):
    return time.fromisoformat(start) <= clock <= time.fromisoformat(end)


def resolve_tick_price(raw_tick, session_clock):
    """Return (effective_price, is_virtual_auction, virtual_volume)."""
    clock = session_clock.time() if isinstance(session_clock, datetime) else session_clock
    if isinstance(clock, str):
        clock = time.fromisoformat(clock)
    ask, bid = numeric(raw_tick.get('a1')), numeric(raw_tick.get('b1'))
    if (time(9, 15) <= clock < time(9, 25) and numeric(raw_tick.get('volume')) == 0
            and ask and ask > 0 and bid and bid > 0 and abs(ask - bid) < 1e-6):
        return ask, True, numeric(raw_tick.get('a1_v'))
    for key in ('last', 'price'):
        value = numeric(raw_tick.get(key))
        if value is not None and value > 0:
            return value, False, None
    return None, False, None


@dataclass(frozen=True)
class QuoteTick:
    code: str
    tick_time: datetime
    price: float
    pre_close: float
    amount: float | None = None  # Cumulative actual turnover; not virtual auction amount.
    volume: float | None = None
    limit_up: float | None = None
    is_virtual_auction: bool = False
    virtual_volume: float | None = None
    received_at: datetime | None = None
    open_price: float | None = None
    limit_down: float | None = None
    b1: float | None = None
    b1_v: float | None = None
    trading_phase_code: str | None = None
    high: float | None = None
    low: float | None = None
    a1: float | None = None
    a1_v: float | None = None
    bid_vol_sum: float | None = None
    ask_vol_sum: float | None = None
    order_book: tuple = ()

    def __post_init__(self):
        # JSON caches round-trip tuples as lists. Keep frozen ticks immutable.
        if isinstance(self.order_book, list):
            object.__setattr__(self, 'order_book', tuple(map(tuple, self.order_book)))

    @property
    def gain_pct(self):
        return (self.price - self.pre_close) / self.pre_close * 100 if self.pre_close > 0 else None

    @property
    def is_limit_up(self):
        return bool(not self.is_virtual_auction and self.limit_up and abs(self.price - self.limit_up) < 1e-6)

    @property
    def is_limit_down(self):
        return bool(not self.is_virtual_auction and self.limit_down and self.limit_down > 0
                    and abs(self.price - self.limit_down) < 1e-6)

    @property
    def seal_amount(self):
        if (self.is_limit_up and self.b1 is not None and self.b1 > 0
                and abs(self.b1 - self.limit_up) < 1e-6 and self.b1_v and self.b1_v > 0):
            return self.b1 * self.b1_v
        return None

    @property
    def gap_to_limit_up_pct(self):
        if not self.limit_up or self.pre_close <= 0:
            return None
        if self.is_limit_up:
            return 0.0
        return max(0.0, (self.limit_up - self.price) / self.pre_close * 100)


@dataclass(frozen=True)
class RankedQuote:
    tick: QuoteTick
    speed_pct: float | None = None
    speed_per_sec: float | None = None
    delta_amount: float | None = None
    interval_s: float | None = None

    @property
    def code(self):
        return self.tick.code


@dataclass
class MarketTickContext:
    tick_time: datetime
    received_at: datetime
    quotes: Mapping[str, QuoteTick]
    previous_quotes: Mapping[str, QuoteTick] = field(default_factory=dict)
    rankings: list[RankedQuote] = field(default_factory=list)
    # Real point-in-time inputs supplied by a plugin/data integration, never fabricated.
    extensions: Mapping[str, Mapping[str, float | int | bool | None]] = field(default_factory=dict)


@dataclass
class TriggerSignal:
    factor: str
    trigger_type: str
    label: str
    codes: tuple[str, ...] = ()
    score: float | None = None
    window: str | None = None
    metrics: dict = field(default_factory=dict)


class TriggerFactor(Protocol):
    name: str
    description: str

    def evaluate(self, ctx: MarketTickContext) -> list[TriggerSignal]: ...


class Speed3sSurgeFactor:
    name = 'speed_3s'
    description = '点时涨速排名与急拉启动'

    def __init__(self, threshold_pct=1.2, *, top_n=10, min_gain_pct=None, min_amount_delta=None, allow_auction=False):
        self.threshold_pct = threshold_pct
        self.top_n = top_n
        self.min_gain_pct = min_gain_pct
        self.min_amount_delta = min_amount_delta
        self.allow_auction = allow_auction

    def measure(self, tick, previous):
        if (previous is None or numeric(previous.price) is None or previous.price <= 0
                or tick.pre_close <= 0 or previous.tick_time.date() != tick.tick_time.date()):
            return None
        seconds = (tick.tick_time - previous.tick_time).total_seconds()
        # Allow exchange timestamp jitter, but never turn a stale quote into a zero-speed sample.
        if not 2 <= seconds <= 6 or (previous.is_limit_up and tick.is_limit_up and previous.price == tick.price):
            return None
        if not self.allow_auction and (tick.is_virtual_auction or previous.is_virtual_auction
                                      or tick.tick_time.time() < time(9, 25) or previous.tick_time.time() < time(9, 25)):
            return None
        speed = (tick.price - previous.price) / previous.price * 100
        delta = None
        if (not (tick.is_virtual_auction or previous.is_virtual_auction) and tick.amount is not None
                and previous.amount is not None and tick.amount >= previous.amount):
            delta = tick.amount - previous.amount
        return RankedQuote(tick, speed, speed / seconds, delta, seconds)

    def evaluate(self, ctx):
        ranks = (self.measure(t, ctx.previous_quotes.get(c)) for c, t in ctx.quotes.items() if c not in INDEX_IDS)
        ctx.rankings = sorted((r for r in ranks if r is not None), key=lambda r: (-r.speed_pct, r.code))
        signals = []
        for r in ctx.rankings:
            if r.speed_pct + 1e-9 < self.threshold_pct:
                break
            if self.min_gain_pct is not None and r.tick.gain_pct < self.min_gain_pct:
                continue
            if self.min_amount_delta is not None and (r.delta_amount is None or r.delta_amount < self.min_amount_delta):
                continue
            label = '短窗急拉启动' if r.interval_s is not None and r.interval_s > 4.0 else '3秒急拉启动'
            signals.append(TriggerSignal(self.name, 'surge', label, (r.code,), r.speed_pct))
            if len(signals) >= self.top_n:
                break
        return signals


class KeyTimeWindowFactor:
    name = 'key_time'
    description = '交易日固定三次截面扫描'

    def __init__(self, top_n=10):
        self.top_n = top_n
        self.day = None
        self.fired = set()

    def evaluate(self, ctx):
        if self.day != ctx.tick_time.date():
            self.day = ctx.tick_time.date()
            self.fired.clear()
        for window, (start, end, label) in KEY_WINDOWS.items():
            if window in self.fired or not in_window(ctx.tick_time.time(), start, end):
                continue
            equity = [t for c, t in ctx.quotes.items() if c not in INDEX_IDS and t.gain_pct is not None and not t.is_virtual_auction
                      and t.tick_time.time() >= time.fromisoformat('09:25:00' if window == '09:25' else start)
                      and (window != '09:25' or (t.volume is not None and t.volume > 0))]
            gains = sorted(equity, key=lambda t: (-t.gain_pct, t.code))
            if gains:
                speeds = [r.code for r in ctx.rankings if r.speed_pct > 0][:self.top_n]
                leaders = tuple(dict.fromkeys([*(t.code for t in gains[:self.top_n]), *speeds]))
                self.fired.add(window)
                return [TriggerSignal(self.name, 'key_window', label, leaders, window=window)]
        return []


class IndexReversalFactor:
    name = 'index_reversal'
    description = '上证指数由跌转涨防抖与短窗急拉'

    def __init__(self, neg_threshold_pct=-0.05, pos_threshold_pct=0.02, confirm_ticks=2,
                 short_seconds=30, short_rise_pct=0.18, top_n=10):
        if confirm_ticks < 1 or short_seconds < 3:
            raise ValueError('指数确认帧数或短窗无效')
        self.neg_threshold_pct, self.pos_threshold_pct = neg_threshold_pct, pos_threshold_pct
        self.confirm_ticks, self.short_seconds, self.short_rise_pct = confirm_ticks, short_seconds, short_rise_pct
        self.top_n = top_n
        self.day = None
        self.history = deque()
        self.armed = self.short_active = False
        self.streak = 0

    def evaluate(self, ctx):
        tick = ctx.quotes.get(SH_INDEX) or ctx.quotes.get('000001.SH')
        if not tick or tick.gain_pct is None or tick.tick_time.time() < time(9, 25):
            return []
        date, gain = tick.tick_time.date(), tick.gain_pct
        if self.day != date:
            self.history.clear()
            self.armed = self.short_active = False
            self.streak = 0
            self.day = date
        last = self.history[-1] if self.history else None
        if last:
            distance = (tick.tick_time - last[0]).total_seconds()
            if distance <= 0:
                return []
            if distance > 6:
                self.streak = 0
                self.history.clear()
                self.armed = self.short_active = False
        self.history.append((tick.tick_time, gain))
        while len(self.history) > 1 and (tick.tick_time - self.history[1][0]).total_seconds() >= self.short_seconds:
            self.history.popleft()
        age = (tick.tick_time - self.history[0][0]).total_seconds()
        rise = gain - self.history[0][1] if self.short_seconds - 3 <= age <= self.short_seconds + 6 else None
        codes = tuple(r.code for r in ctx.rankings if r.speed_pct > 0)[:self.top_n]
        causes = []
        if (gain <= self.neg_threshold_pct or (last and 0 < (tick.tick_time - last[0]).total_seconds() <= 6
                                               and last[1] < 0)):
            self.armed = True
        self.streak = self.streak + 1 if gain + 1e-9 >= self.pos_threshold_pct else 0
        if self.armed and self.streak >= self.confirm_ticks:
            causes.append('上证由跌转涨')
            self.armed = False
        fast = rise is not None and rise + 1e-9 >= self.short_rise_pct
        if fast and not self.short_active:
            causes.append(f'上证{self.short_seconds}秒急拉')
        self.short_active = fast
        return ([TriggerSignal(self.name, 'index_reversal', ' / '.join(causes), codes, gain,
                               metrics={'index_pct': gain, 'short_rise_pct': rise})] if causes else [])


class ProfessorLiFactorSlot:
    """No invented Step 2 model. A plugin may subclass and consume ctx.extensions[code]."""
    name = 'professor_li'
    description = '李教授步骤二因子预留（默认不产生信号）'
    extension_fields = tuple(LI_FIELDS)

    def evaluate(self, ctx):
        return []


def load_factor_plugin(spec: str) -> TriggerFactor:
    module, sep, classname = spec.partition(':')
    if not sep or not module or not classname.isidentifier():
        raise DataError('因子插件格式为 module.path:ClassName')
    try:
        factor = getattr(import_module(module), classname)()
        if not (isinstance(factor.name, str) and factor.name and isinstance(factor.description, str)
                and callable(factor.evaluate)):
            raise TypeError
    except Exception:
        raise DataError('因子插件加载失败；请检查模块、无参构造器与 TriggerFactor 契约') from None
    return factor
