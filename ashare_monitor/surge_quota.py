"""Conservative byte accounting; server usage can post with a delay."""
from collections import deque
import logging
from threading import RLock
from time import monotonic

from .common import DataError

MIB = 1024**2
LOG = logging.getLogger(__name__)


class QuotaGuard:
    def __init__(self, get_quota, daily_budget_mb=350, safety_floor_mb=150, *, refresh_seconds=60, clock=monotonic):
        if daily_budget_mb <= 0 or safety_floor_mb < 0 or refresh_seconds <= 0:
            raise ValueError('配额预算和刷新间隔必须为正；安全底线不得为负')
        self._lock = RLock()
        self.get_quota, self.clock = get_quota, clock
        self.daily_budget = int(daily_budget_mb * MIB)
        self.safety_floor = int(safety_floor_mb * MIB)
        self.normal_reserve = min(self.daily_budget // 6, 35 * MIB)
        self.refresh_seconds = refresh_seconds
        self.estimated_bytes = 0
        self.recent = deque()
        self.recent_bytes = 0
        self.server_limit = self.server_used = self.last_checked = None
        self.pending_on_refresh = self.estimate_on_refresh = 0
        self.persistent_degrade = False

    def refresh(self):
        # Do not hold the accounting lock during a potentially slow SDK call.
        with self._lock:
            current = self.clock()
            if self.last_checked is not None and current - self.last_checked < self.refresh_seconds:
                return
            self.last_checked = current
        try:
            q = self.get_quota()
            limit, used = int(q['bytes_limit']), int(q['bytes_used'])
            if min(limit, used) < 0:
                raise ValueError
        except Exception:
            limit = used = None
            LOG.warning('米筐配额无法核验，暂停行情请求直到下次配额检查')
        with self._lock:
            if self.last_checked != current:
                return
            self.server_limit, self.server_used = limit, used
            if limit is None:
                return
            # Include usage during the request and the preceding posting-delay period.
            while self.recent and current - self.recent[0][0] > 35:
                _, old = self.recent.popleft()
                self.recent_bytes -= old
            self.pending_on_refresh = self.recent_bytes
            self.estimate_on_refresh = self.estimated_bytes

    def try_record(self, amount, *, reserve=0):
        with self._lock:
            if self.available < amount + reserve:
                return False
            self.record(amount)
            return True

    def usage(self):
        with self._lock:
            return self.estimated_bytes, self.server_used, self.server_limit

    def record(self, estimated_bytes):
        with self._lock:
            amount = max(0, int(estimated_bytes))
            self.estimated_bytes += amount
            self.recent.append((self.clock(), amount))
            self.recent_bytes += amount

    @property
    def available(self):
        with self._lock:
            if self.server_limit is None:
                return 0
            pending = self.pending_on_refresh + self.estimated_bytes - self.estimate_on_refresh
            projected = self.server_used + pending
            if self.server_limit == 0:
                projected = max(self.estimated_bytes, projected)
            daily = self.daily_budget - projected
            if self.server_limit == 0:
                return max(0, daily)
            return max(0, min(daily, self.server_limit - self.server_used - self.safety_floor - pending))

    def allows(self, predicted_bytes, *, normal=False):
        with self._lock:
            if normal and self.persistent_degrade:
                return False
            return self.available >= predicted_bytes + (self.normal_reserve if normal else 0)

    def require_initial_quota(self):
        self.refresh()
        if self.server_limit is None:
            raise DataError('米筐配额不可核验，未启动实时行情')

    def degrade(self):
        with self._lock:
            self.persistent_degrade = True

    @staticmethod
    def snapshot_cost(stock_count):
        # Conservative relative to the measured 429-symbol batch; no assumption of linear billing downwards.
        return 1024 if not stock_count else 1024 + stock_count * 9000
