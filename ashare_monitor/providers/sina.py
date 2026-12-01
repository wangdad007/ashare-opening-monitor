"""Read-only Sina concept lists; parse JSON, never execute supplier JavaScript."""
import json
import re
from datetime import date
from .public_sources import code_for, symbol, numeric
from ..common import DataError, iso, now

BASE = 'https://vip.stock.finance.sina.com.cn/'
API = BASE + 'quotes_service/api/json_v2.php/Market_Center.'


def normalize_sina_daily(rows, day, observed):
    if not isinstance(rows,list):raise DataError('新浪日线返回类型错误')
    result=[];seen=set()
    for row in rows:
        try: actual=date.fromisoformat(row['day']).isoformat()
        except (KeyError,TypeError,ValueError):raise DataError('新浪日线日期无效') from None
        if actual in seen:raise DataError('新浪日线重复日期')
        seen.add(actual)
        if actual>=day:continue
        op,close,high,low,volume=[numeric(row.get(k)) for k in ('open','close','high','low','volume')]
        if (any(v is None for v in (op,close,high,low,volume)) or min(op,close,high,low)<=0 or
                volume<0 or high<max(op,close) or low>min(op,close)):
            raise DataError('新浪日线OHLC或成交量无效')
        # Daily volumes are already shares, not lots. No amount is inferred.
        result.append({'date':actual,'open':op,'close':close,'high':high,'low':low,
            'volume':volume,'amount':None,'available_at':iso(observed),'source':'新浪公开不复权日线'})
    if not result:raise DataError('新浪没有返回决策日前日线')
    return sorted(result,key=lambda b:b['date'])


def sina_daily(client, code, day):
    rows=client.json('https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData',
        params={'symbol':symbol(code),'scale':240,'ma':'no','datalen':90})
    return normalize_sina_daily(rows,day,now())


def sina_boards(client):
    text = client.bytes(BASE + 'q/view/newFLJK.php', params={'param': 'class'}).decode('gb18030')
    match = re.fullmatch(r'\s*var\s+S_Finance_bankuai_class\s*=\s*(\{.*\})\s*;?\s*', text, re.S)
    if not match:
        raise DataError('新浪概念目录不是预期的JSON赋值；未执行返回脚本')
    try:
        data = json.loads(match[1])
    except ValueError:
        raise DataError('新浪概念目录JSON无效') from None
    boards = []
    for node, value in data.items():
        parts = str(value).split(',')
        if not re.fullmatch(r'gn_[A-Za-z0-9_]+', node) or len(parts) < 3 or parts[0] != node or not parts[1]:
            raise DataError('新浪概念目录代码或名称无效')
        # The catalogue's displayed count can differ from the membership API.
        # Only the independently queried count is used to validate pagination.
        boards.append({'node': node, 'name': parts[1]})
    if not boards:
        raise DataError('新浪概念目录为空')
    return sorted(boards, key=lambda b: b['node'])


def sina_members(client, node):
    if not re.fullmatch(r'gn_[A-Za-z0-9_]+', node):
        raise DataError('无效的新浪概念代码')
    def count():
        value = client.json(API + 'getHQNodeStockCount', params={'node': node})
        if isinstance(value, bool) or not str(value).isdigit() or not 0 < int(value) <= 10000:
            raise DataError('新浪板块成分总数无效或为空')
        return int(value)
    expected = count()
    codes = set()
    for page in range(1, (expected + 79) // 80 + 1):
        rows = client.json(API + 'getHQNodeData', params={'page': page, 'num': 80,
            'sort': 'symbol', 'asc': 1, 'node': node})
        if not isinstance(rows, list) or not rows or len(rows) > 80:
            raise DataError('新浪板块分页缺失或格式错误')
        for row in rows:
            code = code_for(str(row.get('code', '')))
            if symbol(code) != row.get('symbol') or code in codes:
                raise DataError('新浪板块分页代码不匹配或重复')
            codes.add(code)
    if len(codes) != expected or count() != expected:
        raise DataError('新浪板块分页不完整或下载期间总数变化')
    return {'codes': sorted(codes), 'expected_count': expected, 'complete': True}
