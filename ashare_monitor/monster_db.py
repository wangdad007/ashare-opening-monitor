"""Curated V4 linkage first; Shenwan industry and machine concept fallback."""
from dataclasses import dataclass, field
from pathlib import Path

from .common import read_json

DEFAULT_DB = Path('data/monster_dual_layer_db.json')
BSE_NOTE = '北交所30cm(需券商端观察)'
_SUFFIX = {'SH': 'XSHG', 'SZ': 'XSHE', 'BJ': 'BJ', 'XBSE': 'BJ', 'XSHG': 'XSHG', 'XSHE': 'XSHE'}
_ROLES = ('龙一', '龙二', '中军', '龙三', '小弟')


def rq_id(value):
    code, sep, suffix = str(value).strip().upper().partition('.')
    if len(code) != 6 or not code.isascii() or not code.isdecimal():
        return None
    if not sep:
        suffix = {'6': 'XSHG', '0': 'XSHE', '3': 'XSHE', '4': 'BJ', '8': 'BJ', '9': 'BJ'}.get(code[0], '')
    market = _SUFFIX.get(suffix)
    return f'{code}.{market}' if market else None


def tier_rank(tier):
    return {'S': 0, 'A': 1, 'B': 2}.get(str(tier)[:1], 3)


def _peer_key(peer):
    role = str(peer.get('role', ''))
    return (tier_rank(peer.get('tier')), next((i for i, r in enumerate(_ROLES) if role.startswith(r)), 5),
            not peer.get('in_v4'), -(peer.get('m60') or 0), -(peer.get('m30_24') or 0), peer['code'])


@dataclass
class LinkageMatch:
    code: str
    name: str
    layer: str
    sector: str
    tier: str | None = None
    source: str = ''
    v4_sector: str | None = None
    v4_role: str | None = None
    v4_tier: str | None = None
    v4_sub: str | None = None
    v4_related: str | None = None
    watch_note: str = ''
    note: str = ''
    peers: list[dict] = field(default_factory=list)
    concepts: list[str] = field(default_factory=list)


class MonsterDB:
    def __init__(self, path=DEFAULT_DB):
        data = read_json(path)
        self.meta = data['meta']
        self.stock_index = data['stock_index']
        self.sectors = data['layer1_sectors']
        self.industries = data['layer2_l2_industries']
        self.concepts = data['layer2_concepts']
        self.by_obid = {rq_id(stock['obid']): stock for stock in self.stock_index.values()}

    def normalize(self, value):
        # Bare codes use the authoritative database exchange. Explicit suffixes retain their identity.
        text = str(value).strip()
        return rq_id(self.stock_index.get(text, {}).get('obid', text))

    def rq_watchlist(self, scope='v4', extra_codes=()):
        if scope not in ('v4_s', 'v4', 'all'):
            raise ValueError('scope 必须为 v4_s、v4 或 all')
        ids = (
            code for code, stock in self.by_obid.items()
            if scope == 'all'
            or (stock['layer'] == 'L1_CURATED' and (scope == 'v4' or stock.get('v4_tier') == 'S级'))
        )
        return sorted({code for code in (*ids, *(self.normalize(c) for c in extra_codes))
                       if code and code.endswith(('.XSHG', '.XSHE'))})

    def _decorate(self, peer, quotes):
        item = dict(peer)
        code = self.normalize(item['code'])
        item.update(obid=code, note=BSE_NOTE if code and code.endswith('.BJ') else '')
        if quotes:
            item.update({k: v for k, v in quotes.get(code, {}).items()
                         if k in ('price', 'gain_pct', 'speed_pct', 'is_limit_up')})
        return item

    def _leaders(self, board):
        leaders = []
        for leader in board['leaders']:
            stock = self.stock_index.get(leader['code'], {})
            leaders.append(dict(leader, tier=leader.get('v4_tier') or board.get('tier_short'),
                                role=stock.get('v4_role') or '机器龙头'))
        # Keep peer tier/role ranking within an explicit priority for curated leaders.
        return sorted(leaders, key=lambda p: (not p.get('in_v4'), *_peer_key(p)))

    def _concept_key(self, name):
        board = self.concepts[name]
        return (tier_rank(board['tier_short']), -board['v4_cnt'], -(board.get('top1_m60') or 0), name)

    def match_stock(self, code, live_quotes=None, max_peers=8):
        obid = self.normalize(code)
        stock = self.by_obid.get(obid)
        if stock is None:
            return None
        bare = obid.split('.')[0]
        note = BSE_NOTE if obid.endswith('.BJ') else ''
        concepts = sorted({c for c in stock['concepts'] if c in self.concepts}, key=self._concept_key)
        if stock['layer'] == 'L1_CURATED':
            sector = stock['v4_sector']
            board = self.sectors[sector]
            candidates = sorted(board['stocks'], key=_peer_key)
            # Keep a visible cross-exchange watch item even when the primary list is capped.
            eligible = [p for p in candidates if p['code'] != bare]
            picked = eligible[:max(0, max_peers)]
            bse = next((p for p in eligible if (self.normalize(p['code']) or '').endswith('.BJ')), None)
            if picked and bse and bse not in picked:
                picked[-1] = bse
                picked.sort(key=_peer_key)
            return LinkageMatch(obid, stock['name'], 'L1_CURATED', sector, stock['v4_tier'], 'V4',
                                **{k: stock[k] for k in ('v4_sector', 'v4_role', 'v4_tier', 'v4_sub', 'v4_related')},
                                watch_note=board['watch_note'], note=note, concepts=concepts,
                                peers=[self._decorate(p, live_quotes) for p in picked])
        industry = stock['sws_l2']
        if industry in self.industries:
            sector, source, board = industry, '申万二级', self.industries[industry]
        elif concepts:
            sector, source, board = concepts[0], '核心概念', self.concepts[concepts[0]]
        else:
            return LinkageMatch(obid, stock['name'], 'L2_MACHINE', industry or '暂无分类', source='未覆盖', note=note)
        peers = [p for p in self._leaders(board) if p['code'] != bare][:max(0, max_peers)]
        return LinkageMatch(obid, stock['name'], 'L2_MACHINE', sector, board['tier_short'], source,
                            note=note, peers=[self._decorate(p, live_quotes) for p in peers], concepts=concepts)

    def aggregate_resonance(self, matches, live_quotes=None):
        groups = {}

        def add(source, sector, tier, match, note='', peers=()):
            card = groups.setdefault((source, sector), dict(source=source, sector=sector, tier=tier,
                                      watch_note=note, triggers=set(), peers={}))
            if tier_rank(tier) < tier_rank(card['tier']):
                card['tier'] = tier
            card['triggers'].add(match.code)
            for peer in peers:
                card['peers'][peer['code']] = self._decorate(peer, live_quotes)

        primary = set()
        for match in filter(None, matches):
            add(match.source, match.sector, match.tier, match, match.watch_note, match.peers)
            primary.add((match.source, match.sector))
            if match.layer == 'L2_MACHINE':
                for concept in match.concepts:
                    add('核心概念', concept, self.concepts[concept]['tier_short'], match)
        cards = []
        for key, card in groups.items():
            if key not in primary and len(card['triggers']) < 2:
                continue
            if key[0] == '核心概念':
                for peer in self._leaders(self.concepts[key[1]])[:8]:
                    card['peers'].setdefault(peer['code'], self._decorate(peer, live_quotes))
            card['peers'] = sorted((p for p in card['peers'].values() if p['obid'] not in card['triggers']), key=_peer_key)
            visible = card['peers'][:8]
            bse = next((p for p in card['peers'] if p['note'] == BSE_NOTE), None)
            card['peers'] = sorted([*visible[:7], bse], key=_peer_key) if bse and bse not in visible else visible
            card['triggers'] = sorted(card['triggers'])
            cards.append(card)
        return sorted(cards, key=lambda c: (-len(c['triggers']), c['source'] != 'V4', tier_rank(c['tier']), c['sector']))
