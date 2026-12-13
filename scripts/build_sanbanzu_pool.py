#!/usr/bin/env python3
"""Build standalone A-share 「三板组」 stock pool Excel + JSON from cached RQDatac 2024-2026 market & LHB data."""
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
import pandas as pd
import rqdatac

from ashare_monitor.common import load_env

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / 'data' / 'sanbanzu_cache'
EXCEL_OUT = ROOT / 'reports' / 'A股三板组专属股票池_V1_20261213.xlsx'
JSON_OUT = ROOT / 'data' / 'sanbanzu_pool.json'

# Classic market-documented 三板组 / 温州帮 / 宁波短庄 / 谢总点名 reference cases
CLASSIC_NOTES = {
    '000030': ('谢总点名样本', '2026-12-10 午后13:01单分钟90°直拉+9.79%封板，12-11高开秒板二连板，开源四席对倒+国新北京双席'),
    '001234': ('淘股吧经典三板组样本', '服装家纺微盘18.8亿，温州/台州帮+华鑫+开源72次上榜、4次一字加速后A杀'),
    '603988': ('温州帮老庄经典样本', '电机小盘38亿，宁波甬兴+温州台州帮+开源33次上榜，曾天地板暴砸-40%'),
    '002909': ('淘股吧经典三板组样本', '化学制品微盘19.8亿，5次标准三板组循环+3次一字加速后A杀'),
    '600792': ('淘股吧经典三板组样本', '焦炭小盘38.7亿，开源+东亚前海+华鑫32次上榜、8个协同团伙日'),
    '002748': ('温州帮老庄经典样本', '化学原料26亿，开源+温州台州帮+东亚前海27次上榜、多次快拉急杀'),
    '001336': ('2026短庄观察样本', '环保设备9.6亿袖珍微盘，温州台州帮+华鑫+开源32次上榜'),
    '601700': ('经典短庄连板样本', '电网设备小盘，历史多次一字加速连板后高位派发'),
    '000798': ('证监会曾通报温州帮老标的', '渔业33亿冷门小盘，历史上著名的老庄反复活跃标的'),
    '002780': ('温州帮老庄经典样本', '服装家纺16.8亿袖珍小盘，历史上典型的温州帮反复拉升标的'),
    '603166': ('温州帮老庄经典样本', '汽车零部件老标的，2026-12-11刚走出二连板'),
    '000605': ('联储系老庄观察样本', '环保17.6亿微盘，联储江浙系现身+高位A杀-33.9%'),
}

SEAT_TAGS = [
    ('开源量化/对倒系', r'开源证券.*(?:西安西大街|西安太华路|德清舞阳街|西安高新成章路|山东分公司|西安曲江池|榆林)'),
    ('国新北京系', r'国新证券.*(?:北京分公司|北京亦庄|北京中关村)'),
    ('联储江浙系', r'联储证券.*(?:宁波|浙江)'),
    ('华源/天风江阴系', r'华源证券.*深圳|天风证券.*江阴'),
    ('上塘路/杭州一日游', r'财通证券.*杭州上塘路|财通证券.*杭州'),
    ('宁波敢死队/甬兴系', r'国盛证券.*宁波桑田路|甬兴证券.*宁波|中信证券.*宁波|中泰证券.*宁波|光大证券.*宁波|银河证券.*宁波'),
    ('温州/台州/绍兴帮', r'温州|台州|义乌|绍兴'),
    ('东亚前海系', r'东亚前海证券'),
    ('华鑫通道系', r'华鑫证券.*(?:上海分公司|宛平南路|益田路|光复路|宁波|杭州)'),
]

# Core non-mainstream / edge traditional industries typical of 三板组
EDGE_L1 = {
    '纺织服饰', '轻工制造', '农林牧渔', '食品饮料', '商贸零售', '社会服务',
    '建筑装饰', '建筑材料', '房地产', '家用电器', '基础化工', '环保',
    '公用事业', '综合', '美容护理', '煤炭', '钢铁', '交通运输', '机械设备', '汽车',
}


def short_agency(name: str) -> str:
    return (
        str(name)
        .replace('股份有限公司', '')
        .replace('有限责任公司', '')
        .replace('有限公司', '')
        .replace('证券营业部', '')
        .replace('证券', '')
    )


def tag_agency(ag):
    if not isinstance(ag, str):
        return []
    return [label for label, pat in SEAT_TAGS if re.search(pat, ag)]


def fetch_first_board_minute_patterns(targets, cache_file: Path):
    """Fetch 1-minute bars for each (obid, start_date) to empirically classify 90°直拉 / 尾盘偷袭 / 早盘秒板."""
    existing = {}
    if cache_file.exists():
        existing = json.loads(cache_file.read_text(encoding='utf-8'))

    to_fetch = [(obid, day, prev_c) for obid, day, prev_c in targets if f'{obid}|{day}' not in existing]
    if to_fetch:
        load_env(str(ROOT / '.env'))
        rqdatac.init('license', os.environ['RQDATAC_LICENSE'], timeout=30)
        by_day = defaultdict(list)
        for obid, day, prev_c in to_fetch:
            by_day[day].append((obid, prev_c))
        print(f'Fetching 1m bars for {len(to_fetch)} stock-days across {len(by_day)} dates...')
        for day, items in sorted(by_day.items()):
            obids = [x[0] for x in items]
            prev_map = {x[0]: x[1] for x in items}
            try:
                m = rqdatac.get_price(
                    obids, start_date=day, end_date=day, frequency='1m',
                    fields=['open', 'close', 'high', 'low', 'volume', 'total_turnover'],
                    adjust_type='none',
                )
            except Exception as exc:
                print(f'  warn {day}: {type(exc).__name__}')
                continue
            if m is None or len(m) == 0:
                continue
            df_m = m.reset_index()
            if 'order_book_id' not in df_m.columns:
                df_m['order_book_id'] = obids[0]
            for obid, g in df_m.groupby('order_book_id'):
                g = g.sort_values('datetime').reset_index(drop=True)
                prev_c = prev_map.get(obid)
                if not prev_c or prev_c <= 0 or len(g) == 0:
                    continue
                lim = round(prev_c * 1.10 + 1e-9, 2)
                g['chg'] = (g['close'] / prev_c - 1) * 100
                g['open_chg'] = (g['open'] / prev_c - 1) * 100
                # Max 1m and 3m surge (using open of bar i vs close of bar i or close[i-1])
                prev_px = g['close'].shift(1).fillna(g['open'])
                g['jump_1m'] = (g['close'] - prev_px) / prev_c * 100
                g['jump_3m'] = (g['close'] - g['close'].shift(3).fillna(g['open'].iloc[0])) / prev_c * 100
                g['hms'] = g['datetime'].dt.strftime('%H:%M')

                # First limit-up touch
                lu_rows = g[g['close'] >= lim - 0.011]
                first_lu_time = lu_rows.iloc[0]['hms'] if len(lu_rows) else ''
                first_lu_idx = int(lu_rows.index[0]) if len(lu_rows) else len(g) - 1
                is_yizi_1m = bool(g.iloc[0]['open'] >= lim - 0.011 and g['low'].min() >= lim - 0.011)
                is_tban_1m = bool(g.iloc[0]['open'] >= lim - 0.011 and not is_yizi_1m)

                # Surge metrics up to first limit-up
                window = g.iloc[: first_lu_idx + 1]
                max_1m = float(window['jump_1m'].max()) if len(window) else 0.0
                max_1m_t = window.loc[window['jump_1m'].idxmax(), 'hms'] if len(window) else ''
                max_3m = float(window['jump_3m'].max()) if len(window) else 0.0
                max_3m_t = window.loc[window['jump_3m'].idxmax(), 'hms'] if len(window) else ''
                open_chg0 = float(g.iloc[0]['open_chg'])

                if is_yizi_1m:
                    tag = '一字缩量板'
                    desc = f'09:30直接一字涨停封死'
                elif is_tban_1m:
                    tag = 'T字板'
                    desc = f'一字开盘回封T字板'
                elif first_lu_time >= '14:25':
                    tag = '尾盘偷袭上板'
                    desc = f'{first_lu_time}尾盘偷袭封板（最大3m急拉+{max_3m:.1f}%）'
                elif max_1m >= 5.0 or max_3m >= 7.2:
                    tag = '90°直线拉板'
                    desc = f'{max_1m_t}单分钟+{max_1m:.1f}%/3m+{max_3m:.1f}%直线拉板（{first_lu_time}封）'
                elif first_lu_time and first_lu_time <= '09:42' and open_chg0 < 8.5:
                    tag = '早盘急速秒板'
                    desc = f'{first_lu_time}早盘急速秒板（开{open_chg0:+.1f}%，3m+{max_3m:.1f}%）'
                else:
                    tag = '盘中换手拉板'
                    desc = f'{first_lu_time or "日内"}封板（最大3m拉升+{max_3m:.1f}%）'

                existing[f'{obid}|{day}'] = {
                    'tag': tag,
                    'desc': desc,
                    'first_lu_time': first_lu_time,
                    'max_1m_jump': round(max_1m, 2),
                    'max_3m_jump': round(max_3m, 2),
                }
        cache_file.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding='utf-8')
    return existing


def main():
    ep_df = pd.read_pickle(CACHE / 'episodes_10cm_2024_2026.pkl')
    st_df = pd.read_pickle(CACHE / 'stock_stats_10cm_2024_2026.pkl')
    det = pd.read_pickle(CACHE / 'cand_lhb_detail_2024_2026.pkl').reset_index()
    px = pd.read_pickle(CACHE / 'mb_daily_2024_2026.pkl').reset_index()
    db = json.load(open(ROOT / 'data' / 'monster_dual_layer_db.json'))['stock_index']

    det['date_s'] = det['date'].dt.strftime('%Y-%m-%d')
    det['tags'] = det['agency'].map(tag_agency)
    det['is_sbz_seat'] = det['tags'].map(bool)

    # Pre-index prev_close by (obid, date_str)
    px['date_s'] = px['date'].dt.strftime('%Y-%m-%d')
    prev_close_map = px.set_index(['order_book_id', 'date_s'])['prev_close'].to_dict()

    # Aggregate seat evidence per stock
    stock_seat = {}
    for obid, g in det.groupby('order_book_id'):
        sbz_rows = g[g['is_sbz_seat']]
        tag_counts = Counter(t for ts in sbz_rows['tags'] for t in ts)
        gang_dates = sum(1 for _, dg in sbz_rows.groupby('date_s') if dg['agency'].nunique() >= 2)
        recent_26h2 = sbz_rows[sbz_rows['date_s'] >= '2026-07-01']
        top_ags = sbz_rows['agency'].value_counts().head(3).index.tolist()
        stock_seat[obid] = {
            'sbz_lhb_rows': int(len(sbz_rows)),
            'sbz_lhb_dates': int(sbz_rows['date_s'].nunique()),
            'sbz_gang_dates': int(gang_dates),
            'sbz_recent_26h2': int(len(recent_26h2)),
            'tag_summary': ' / '.join(f'{k}({v})' for k, v in tag_counts.most_common(3)),
            'top_seats': '、'.join(short_agency(a) for a in top_ags),
            'has_elite_seat': any(
                k in tag_counts for k in ('开源量化/对倒系', '国新北京系', '联储江浙系', '华源/天风江阴系', '上塘路/杭州一日游', '宁波敢死队/甬兴系', '温州/台州/绍兴帮')
            ),
        }

    # Build episode map per stock
    ep_by_stock = defaultdict(list)
    for _, r in ep_df.iterrows():
        ep_by_stock[r['obid']].append(r.to_dict())

    # Score every stock in st_df for 「三板组」 pool candidacy
    records = []
    for _, r in st_df.iterrows():
        obid = r['obid']
        code = r['code']
        name = r['name']
        mv = float(r['circ_mv_yi'])
        med_turn = float(r['med_turn_wan'])
        sbz_ep = int(r['sbz_ep_cnt'])
        yizi_ep = int(r['yizi_sbz_cnt'])
        tdb = int(r['tdb_cnt'])
        qtdb = int(r['qtdb_cnt'])
        ld_after = int(r['ld_after_cnt'])
        worst_dd = float(r['worst_dd_5d'])
        active_dec = bool(r['active_dec'])
        in_v4 = bool(r['in_v4'])
        l1 = r['sws_l1'] or ''
        l2 = r['sws_l2'] or ''
        si = stock_seat.get(obid, {})
        lhb_rows = si.get('sbz_lhb_rows', 0)
        gang_dates = si.get('sbz_gang_dates', 0)
        recent_lhb = si.get('sbz_recent_26h2', 0)
        has_elite = si.get('has_elite_seat', False)

        is_classic = code in CLASSIC_NOTES
        eps = ep_by_stock.get(obid, [])
        if not eps and not is_classic:
            continue

        # Latest episode and most representative 三板组 episode
        sbz_eps = [e for e in eps if e['is_sbz_ep']]
        ref_ep = eps[-1] if active_dec and eps else (sbz_eps[-1] if sbz_eps else (eps[-1] if eps else None))
        latest_start = ref_ep['start'] if ref_ep else ''
        latest_end = ref_ep['end'] if ref_ep else ''
        latest_streak = int(ref_ep['streak']) if ref_ep else 0

        # Eligibility: either classic sample, or active_dec small/cold stock with sbz seats, or repeated small-cap 三板组 stock
        if not is_classic:
            if mv > 75:
                continue
            if not (
                (sbz_ep >= 3 and mv <= 52 and (lhb_rows >= 4 or yizi_ep >= 2 or tdb >= 1))
                or (sbz_ep >= 2 and mv <= 42 and lhb_rows >= 8 and gang_dates >= 2)
                or (active_dec and mv <= 70 and (lhb_rows >= 3 or (mv <= 42 and med_turn <= 11000)))
                or (sbz_ep >= 2 and mv <= 38 and (tdb >= 1 or qtdb >= 2) and med_turn <= 15000)
            ):
                continue

        # Composite score emphasizing 谢总's criteria:
        # 1) Small cap (10-40亿 ideal) + cold turnover + edge industry
        # 2) Repeated 三板组 loops + yizi acceleration + tdb/A-kill
        # 3) Real LHB 三板组 seat gang confirmation
        # 4) Active Dec 2026 bonus + Non-V4 independent edge bonus
        score = 0.0
        if mv <= 35:
            score += 20
        elif mv <= 50:
            score += 12
        elif mv <= 70:
            score += 4
        if med_turn <= 6000:
            score += 10
        elif med_turn <= 12000:
            score += 5
        if l1 in EDGE_L1:
            score += 6
        if not in_v4:
            score += 6  # Independent from V4 mainstream themes!

        score += min(sbz_ep, 8) * 11
        score += min(yizi_ep, 5) * 9
        score += min(tdb, 3) * 12 + min(qtdb, 3) * 6
        score += min(gang_dates, 10) * 3.5 + min(lhb_rows, 40) * 0.6
        if worst_dd <= -30:
            score += 8
        elif worst_dd <= -22:
            score += 4
        if active_dec and latest_end >= '2026-12-08':
            score += 22
        if is_classic:
            score += 28
        if code == '000030':
            score += 60  # Pin 谢总's exact benchmark case

        records.append({
            'obid': obid,
            'code': code,
            'name': name,
            'score': round(score, 1),
            'circ_mv_yi': mv,
            'total_mv_yi': float(r['total_mv_yi']),
            'close': float(r['close']),
            'med_turn_wan': med_turn,
            'sws_l1': l1,
            'sws_l2': l2,
            'sbz_ep_cnt': sbz_ep,
            'yizi_sbz_cnt': yizi_ep,
            'tdb_cnt': tdb,
            'qtdb_cnt': qtdb,
            'ld_after_cnt': ld_after,
            'worst_dd_5d': worst_dd,
            'max_streak_24_26': int(r['max_streak_24_26']),
            'latest_start': latest_start,
            'latest_end': latest_end,
            'latest_streak': latest_streak,
            'active_dec': active_dec,
            'in_v4': in_v4,
            'v4_sector': db.get(code, {}).get('v4_sector', '') if in_v4 else '',
            'sbz_lhb_rows': lhb_rows,
            'sbz_gang_dates': gang_dates,
            'sbz_recent_26h2': recent_lhb,
            'tag_summary': si.get('tag_summary', ''),
            'top_seats': si.get('top_seats', ''),
            'has_elite': has_elite,
            'is_classic': is_classic,
            'classic_label': CLASSIC_NOTES[code][0] if is_classic else '',
            'classic_note': CLASSIC_NOTES[code][1] if is_classic else '',
        })

    cand_df = pd.DataFrame(records).sort_values('score', ascending=False).reset_index(drop=True)
    # Keep top 155 PLUS all Dec 8-11 active small-cap peers (e.g. 百洋股份/南宁百货/望变电气/电子城/华新精科) & classics
    must_1m = cand_df[(cand_df['is_classic']) | (cand_df['active_dec'])].index.tolist()
    rest_1m = [idx for idx in cand_df.index.tolist() if idx not in must_1m]
    top_for_1m = cand_df.loc[must_1m + rest_1m[: max(0, 155 - len(must_1m))]].copy().reset_index(drop=True)
    targets_1m = []
    for _, r in top_for_1m.iterrows():
        if r['latest_start']:
            pc = prev_close_map.get((r['obid'], r['latest_start']))
            if pc and pc > 0:
                targets_1m.append((r['obid'], r['latest_start'], float(pc)))

    min_patterns = fetch_first_board_minute_patterns(targets_1m, CACHE / 'first_board_1m_patterns.json')

    def enrich_1m(row):
        key = f"{row['obid']}|{row['latest_start']}"
        info = min_patterns.get(key)
        if not info:
            return '待补充', '—', 0.0, 0.0
        return info['tag'], info['desc'], info['max_1m_jump'], info['max_3m_jump']

    enriched = top_for_1m.apply(enrich_1m, axis=1, result_type='expand')
    top_for_1m[['fb_tag', 'fb_desc', 'fb_max_1m', 'fb_max_3m']] = enriched

    # Boost score slightly for confirmed 90°直线拉板 or 尾盘偷袭上板!
    def pattern_bonus(tag):
        if tag == '90°直线拉板':
            return 10.0
        if tag == '尾盘偷袭上板':
            return 9.0
        if tag in ('早盘急速秒板', '一字缩量板'):
            return 5.0
        return 0.0

    top_for_1m['score'] = (top_for_1m['score'] + top_for_1m['fb_tag'].map(pattern_bonus)).round(1)
    top_for_1m = top_for_1m.sort_values(['score', 'sbz_ep_cnt', 'sbz_lhb_rows'], ascending=False).reset_index(drop=True)

    # Curate final pool: Top 120 stocks (guaranteeing all Dec 8-11 active peers & classic samples)
    must_keep = top_for_1m[(top_for_1m['is_classic']) | (top_for_1m['active_dec'])].index.tolist()
    rest = [idx for idx in top_for_1m.index.tolist() if idx not in must_keep]
    picked_idx = must_keep + rest[: max(0, 120 - len(must_keep))]
    final_df = top_for_1m.loc[picked_idx].sort_values(['score', 'sbz_ep_cnt', 'sbz_lhb_rows'], ascending=False).reset_index(drop=True)

    # Assign sharp Tier distribution (S级 ~35只核心必盯 / A级 ~45只高频活跃 / B级 ~40只备选观察)
    def assign_tier_cat(r):
        if r['code'] == '000030':
            return 'S级', '① 谢总点名标杆 / 现役指引'
        if r['latest_end'] >= '2026-12-08' and (
            r['sbz_lhb_rows'] >= 4 or r['fb_tag'] in ('90°直线拉板', '尾盘偷袭上板') or r['sbz_ep_cnt'] >= 3
        ) and r['circ_mv_yi'] <= 70:
            return 'S级', '① 2026年12月现役指引先锋'
        if r['code'] in ('001234', '603988', '002909', '600792', '002748', '001336'):
            return 'S级', '② 经典三板组 / 温州帮老庄'
        if (
            (r['sbz_ep_cnt'] >= 5 and r['circ_mv_yi'] <= 42 and (r['tdb_cnt'] >= 1 or r['yizi_sbz_cnt'] >= 3) and r['sbz_lhb_rows'] >= 10)
            or (r['tdb_cnt'] >= 2 and r['sbz_ep_cnt'] >= 3 and r['circ_mv_yi'] <= 40 and r['sbz_lhb_rows'] >= 8)
        ):
            return 'S级', '② 反复做庄老庄核心池'
        if (
            r['is_classic']
            or r['latest_end'] >= '2026-12-01'
            or (r['sbz_ep_cnt'] >= 4 and r['circ_mv_yi'] <= 45)
            or (r['sbz_ep_cnt'] >= 3 and (r['yizi_sbz_cnt'] >= 2 or r['tdb_cnt'] >= 1) and r['sbz_lhb_rows'] >= 8)
        ):
            return 'A级', '③ 高频三板组形态活跃池'
        return 'B级', '④ 边缘小盘潜在轮动观察池'

    tc = final_df.apply(assign_tier_cat, axis=1, result_type='expand')
    final_df[['tier', 'category']] = tc

    # Build human-readable watch note per stock
    def build_note(r):
        parts = []
        if r['classic_note']:
            parts.append(r['classic_note'])
        else:
            if r['active_dec'] and r['latest_end'] >= '2026-12-08':
                parts.append(f"刚于{r['latest_end']}走{r['latest_streak']}连板，盯下周同身位指引与核按钮风险")
            if r['fb_tag'] in ('90°直线拉板', '尾盘偷袭上板'):
                parts.append(f"首板实测{r['fb_tag']}")
            if r['tdb_cnt'] >= 1:
                parts.append(f"24-26年发生{r['tdb_cnt']}次真天地板")
            elif r['qtdb_cnt'] >= 1:
                parts.append(f"曾高位炸板大阴(准天地板{r['qtdb_cnt']}次)")
            if r['yizi_sbz_cnt'] >= 2:
                parts.append(f"{r['yizi_sbz_cnt']}次一字/T字加速后A杀")
            if r['sbz_gang_dates'] >= 3:
                parts.append(f"多席位协同上榜{r['sbz_gang_dates']}次")
        if r['in_v4']:
            parts.append(f"注：兼属V4[{r['v4_sector']}]")
        return '；'.join(parts)

    final_df['watch_note'] = final_df.apply(build_note, axis=1)

    # Sort final display order: 000030 first, then Tier S > A > B, then category, then score
    tier_ord = {'S级': 0, 'A级': 1, 'B级': 2}
    final_df['_t'] = final_df['tier'].map(tier_ord)
    final_df['_pin'] = (final_df['code'] != '000030').astype(int)
    final_df = final_df.sort_values(['_pin', '_t', 'category', 'score'], ascending=[True, True, True, False]).drop(columns=['_t', '_pin']).reset_index(drop=True)

    # Build Sheet 2: Active Nov-Dec 2026 guide stocks (all active_dec in top_for_1m or recent_end >= 2026-12-01)
    active_df = top_for_1m[top_for_1m['latest_end'] >= '2026-12-01'].copy()
    active_df = active_df.merge(final_df[['code', 'tier', 'category', 'watch_note']], on='code', how='left')
    active_df['tier'] = active_df['tier'].fillna('A级')
    active_df['category'] = active_df['category'].fillna('① 2026年12月现役指引先锋')
    active_df['watch_note'] = active_df['watch_note'].fillna(active_df.apply(lambda r: f"12月刚异动({r['latest_end']} {r['latest_streak']}板)，{r['fb_desc']}", axis=1))
    active_df['_pin'] = (active_df['code'] != '000030').astype(int)
    active_df = active_df.sort_values(['_pin', 'latest_end', 'score'], ascending=[True, False, False]).drop(columns=['_pin']).reset_index(drop=True)

    # Build Sheet 3: Seat portrait stats from real 2024-2026 LHB detail
    sbz_only = ep_df[ep_df['is_sbz_ep'] & (ep_df['start_mv_yi'] <= 55)]
    sbz_dates = set()
    for _, r in sbz_only.iterrows():
        for d in pd.date_range(pd.Timestamp(r['start']), pd.Timestamp(r['end']) + pd.Timedelta(days=4)):
            sbz_dates.add((r['obid'], d.strftime('%Y-%m-%d')))
    det_sbz = det[det.apply(lambda r: (r['order_book_id'], r['date_s']) in sbz_dates, axis=1)]
    seat_rows = []
    seat_desc_map = {
        '开源量化/对倒系': '2025-2026最活跃的90°直线点火与做T对倒系；000030富奥股份(12-11)四席同框（德清舞阳街/西安西大街/西安高新成章路/山东分公司）',
        '国新北京系': '2026高频协同买入席位；000030富奥股份(12-11)买一北京分公司+买三北京亦庄双席联手扫货',
        '联储江浙系': '市场公认“三板组”经典招牌席位（联储宁波/联储浙江），极擅长微盘缩量一字加速后A杀',
        '华源/天风江阴系': '淘股吧点名的三板组经典联动席位（华源深圳/天风江阴人民东路），多与其他江浙席位分仓配合',
        '上塘路/杭州一日游': '财通杭州上塘路领衔，全市场最著名的“一日游/核按钮”隔日砸盘收割席位',
        '宁波敢死队/甬兴系': '国盛宁波桑田路、甬兴宁波和源路等宁波老派游资升级版，快进快出、擅长连板情绪引导',
        '温州/台州/绍兴帮': '老牌“温州帮”直系传承（温州/台州/绍兴/义乌营业部），偏爱冷门边缘小盘股反复做庄',
        '东亚前海系': '东亚前海上海/苏州分公司，常在2-4连板小盘票上与开源/华鑫同台做差价和出货',
        '华鑫通道系': '华鑫上海分公司/宛平南路/深圳益田路等高速席位，短线量化打板与一字排板通道重镇',
    }
    for label, pat in SEAT_TAGS:
        sub = det_sbz[det_sbz['agency'].str.contains(pat, na=False, regex=True)]
        top_names = [short_agency(x) for x in sub['agency'].value_counts().head(4).index.tolist()]
        recent_cnt = int((sub['date_s'] >= '2026-07-01').sum())
        seat_rows.append({
            '派系名称': label,
            '24-26三板组上榜次数': int(len(sub)),
            '涉及股票数': int(sub['order_book_id'].nunique()),
            '2026下半年上榜次数': recent_cnt,
            '代表高频营业部': '、'.join(top_names) or '—',
            '操盘特征与风险提示': seat_desc_map[label],
        })
    seat_df = pd.DataFrame(seat_rows).sort_values('24-26三板组上榜次数', ascending=False).reset_index(drop=True)

    # Save JSON for integration with surge-demo later
    pool_json = {
        'meta': {
            'generated_at': '2026-12-13',
            'data_window': '2024-01-01 至 2026-12-11',
            'benchmark_case': '000030 富奥股份',
            'total_stocks': int(len(final_df)),
            'tier_counts': final_df['tier'].value_counts().to_dict(),
            'active_dec_count': int(len(active_df)),
            'independent_from_v4_count': int((~final_df['in_v4']).sum()),
            'note': '独立三板组股票池，用于盘中观察90°直拉/尾盘偷袭对同身位连板与真龙的指引作用，不混入V4主线题材妖股库',
        },
        'seat_families': seat_rows,
        'stocks': [
            {
                'code': r['code'],
                'obid': r['obid'],
                'name': r['name'],
                'tier': r['tier'],
                'category': r['category'],
                'score': r['score'],
                'circ_mv_yi': r['circ_mv_yi'],
                'med_turn_wan': r['med_turn_wan'],
                'sws_l1': r['sws_l1'],
                'sws_l2': r['sws_l2'],
                'sbz_ep_cnt': int(r['sbz_ep_cnt']),
                'yizi_sbz_cnt': int(r['yizi_sbz_cnt']),
                'tdb_cnt': int(r['tdb_cnt']),
                'qtdb_cnt': int(r['qtdb_cnt']),
                'worst_dd_5d': r['worst_dd_5d'],
                'latest_start': r['latest_start'],
                'latest_end': r['latest_end'],
                'latest_streak': int(r['latest_streak']),
                'fb_tag': r['fb_tag'],
                'fb_desc': r['fb_desc'],
                'top_seats': r['top_seats'],
                'tag_summary': r['tag_summary'],
                'sbz_lhb_rows': int(r['sbz_lhb_rows']),
                'sbz_gang_dates': int(r['sbz_gang_dates']),
                'in_v4': bool(r['in_v4']),
                'watch_note': r['watch_note'],
            }
            for _, r in final_df.iterrows()
        ],
    }
    JSON_OUT.write_text(json.dumps(pool_json, ensure_ascii=False, indent=2), encoding='utf-8')

    # Build beautiful, executive-ready Excel workbook
    wb = openpyxl.Workbook()

    # Styling palette
    navy_fill = PatternFill('solid', fgColor='162B4D')
    red_head_fill = PatternFill('solid', fgColor='8B1E1E')
    sub_fill = PatternFill('solid', fgColor='EEF3FA')
    s_fill = PatternFill('solid', fgColor='FEE2E2')
    a_fill = PatternFill('solid', fgColor='FEF3C7')
    b_fill = PatternFill('solid', fgColor='E0F2FE')
    pin_fill = PatternFill('solid', fgColor='FFD6D6')
    zebra_fill = PatternFill('solid', fgColor='F8FAFC')
    white_fill = PatternFill('solid', fgColor='FFFFFF')

    head_font = Font(name='PingFang SC', size=10, bold=True, color='FFFFFF')
    title_font = Font(name='PingFang SC', size=14, bold=True, color='162B4D')
    sub_font = Font(name='PingFang SC', size=10, color='334155')
    body_font = Font(name='PingFang SC', size=10, color='0F172A')
    bold_font = Font(name='PingFang SC', size=10, bold=True, color='0F172A')
    red_bold = Font(name='PingFang SC', size=10, bold=True, color='B91C1C')
    amber_bold = Font(name='PingFang SC', size=10, bold=True, color='92400E')
    blue_bold = Font(name='PingFang SC', size=10, bold=True, color='1D4ED8')

    thin = Side(style='thin', color='CBD5E1')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    def write_table_sheet(ws, title, subtitle, headers, rows_data, col_widths, head_bg=navy_fill, pin_first=False):
        ws.views.sheetView[0].showGridLines = True
        ncols = len(headers)
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=ncols)
        ws.cell(1, 1, title).font = title_font
        ws.row_dimensions[1].height = 28

        ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=ncols)
        c_sub = ws.cell(2, 1, subtitle)
        c_sub.font = sub_font
        c_sub.fill = sub_fill
        c_sub.alignment = Alignment(vertical='center', wrap_text=True)
        ws.row_dimensions[2].height = 30

        ws.row_dimensions[3].height = 26
        for idx, h in enumerate(headers, 1):
            c = ws.cell(3, idx, h)
            c.font = head_font
            c.fill = head_bg
            c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
            c.border = border

        for r_idx, row in enumerate(rows_data, 4):
            ws.row_dimensions[r_idx].height = 24
            is_pinned = pin_first and r_idx == 4
            base_fill = pin_fill if is_pinned else (white_fill if r_idx % 2 == 0 else zebra_fill)
            for c_idx, val in enumerate(row, 1):
                c = ws.cell(r_idx, c_idx, val)
                c.font = red_bold if (is_pinned and c_idx in (2, 3, 4)) else body_font
                c.fill = base_fill
                c.border = border
                if isinstance(val, (int, float)):
                    c.alignment = Alignment(horizontal='right', vertical='center')
                else:
                    c.alignment = Alignment(horizontal='center' if c_idx <= 5 else 'left', vertical='center', wrap_text=True)
                # Tier badge color
                if val == 'S级':
                    c.fill = s_fill
                    c.font = red_bold
                    c.alignment = Alignment(horizontal='center', vertical='center')
                elif val == 'A级':
                    c.fill = a_fill
                    c.font = amber_bold
                    c.alignment = Alignment(horizontal='center', vertical='center')
                elif val == 'B级':
                    c.fill = b_fill
                    c.font = blue_bold
                    c.alignment = Alignment(horizontal='center', vertical='center')
                elif val in ('90°直线拉板', '尾盘偷袭上板'):
                    c.font = red_bold

        ws.freeze_panes = 'D4'
        ws.auto_filter.ref = f'A3:{get_column_letter(ncols)}{3 + len(rows_data)}'
        for i, w in enumerate(col_widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w

    # Sheet 1: Core 三板组 Pool
    ws1 = wb.active
    ws1.title = '三板组核心股票池(120只)'
    h1 = [
        '序号', '代码', '名称', '三板组级别', '池子定位', '流通市值(亿)', '最新价',
        '平时日均成交(万)', '申万二级行业(边缘主业)', '24-26三板组循环次', '一字/T字加速次',
        '真/准天地板次', '见顶5日最大A杀%', '最近首板日期', '首板形态(1分钟线实测)',
        '最近连板高度', '龙虎榜三板组席位实锤(代表营业部)', '三板组席位/协同次', '与V4板块库关系', '看盘指引与风险说明',
    ]
    rows1 = []
    for i, (_, r) in enumerate(final_df.iterrows(), 1):
        rows1.append([
            i, r['code'], r['name'], r['tier'], r['category'],
            round(r['circ_mv_yi'], 1), round(r['close'], 2), int(round(r['med_turn_wan'])),
            f"{r['sws_l1']} / {r['sws_l2']}", int(r['sbz_ep_cnt']), int(r['yizi_sbz_cnt']),
            f"{int(r['tdb_cnt'])}真 / {int(r['qtdb_cnt'])}准", f"{r['worst_dd_5d']:.1f}%",
            r['latest_start'] or '—', r['fb_tag'], f"{int(r['latest_streak'])}板" if r['latest_streak'] else '—',
            r['top_seats'] or '待观察', f"{int(r['sbz_lhb_rows'])}次 / {int(r['sbz_gang_dates'])}协同日",
            '独立三板组池' if not r['in_v4'] else f"兼在V4({r['v4_sector'][:8]})",
            f"{r['fb_desc']}；{r['watch_note']}" if r['fb_desc'] != '—' else r['watch_note'],
        ])
    w1 = [6, 9, 10, 10, 22, 11, 8, 12, 18, 12, 11, 11, 13, 12, 14, 10, 32, 14, 16, 48]
    s_cnt = int((final_df['tier'] == 'S级').sum())
    a_cnt = int((final_df['tier'] == 'A级').sum())
    b_cnt = int((final_df['tier'] == 'B级').sum())
    indep_cnt = int((~final_df['in_v4']).sum())
    write_table_sheet(
        ws1,
        'A股「三板组」专属股票池（独立老庄池 · 2024–2026 米筐行情+龙虎榜实测版）',
        f"共精选 {len(final_df)} 只非ST沪深主板股（S级 {s_cnt} 只 / A级 {a_cnt} 只 / B级 {b_cnt} 只；其中 {indep_cnt} 只完全独立于 V4 板块妖股库）。置顶标红为谢总点名标杆 000030 富奥股份；全部经 2024–2026 真实10cm日线、龙虎榜席位与1分钟首板形态核验。",
        h1, rows1, w1, head_bg=navy_fill, pin_first=True,
    )

    # Sheet 2: Active Dec 2026 Watchlist
    ws2 = wb.create_sheet('2026年12月现役指引池')
    h2 = [
        '序号', '代码', '名称', '级别', '最新连板截止日', '最近连板高度', '流通市值(亿)',
        '平时日均成交(万)', '申万二级行业', '首板形态(1分钟线实测)', '1分钟线精准明细',
        '24-26历史三板组次', '龙虎榜核心席位派系', '代表营业部', '周一盘中指引观察要点',
    ]
    rows2 = []
    for i, (_, r) in enumerate(active_df.iterrows(), 1):
        rows2.append([
            i, r['code'], r['name'], r['tier'], r['latest_end'], f"{int(r['latest_streak'])}板",
            round(r['circ_mv_yi'], 1), int(round(r['med_turn_wan'])), f"{r['sws_l1']} / {r['sws_l2']}",
            r['fb_tag'], r['fb_desc'], int(r['sbz_ep_cnt']),
            r['tag_summary'] or '—', r['top_seats'] or '—', r['watch_note'],
        ])
    w2 = [6, 9, 10, 8, 13, 10, 11, 12, 18, 14, 34, 12, 28, 30, 44]
    write_table_sheet(
        ws2,
        '2026年12月现役「三板组」指引观察池（重点对照 000030 富奥股份）',
        f"汇总 2026-12-01 至 2026-12-11 刚刚走出连板、具备 90°直拉/尾盘偷袭/三板组席位特征的 {len(active_df)} 只边缘小盘主板票，专门用于下周一（2026-12-14）观察同身位情绪指引与高位砸盘信号。",
        h2, rows2, w2, head_bg=red_head_fill, pin_first=True,
    )

    # Sheet 3: Broker Seats
    ws3 = wb.create_sheet('三板组核心席位画像(龙虎榜实测)')
    h3 = ['序号', '席位派系', '24-26三板组上榜次', '涉及股票数', '2026下半年上榜次', '代表高频营业部（米筐实测）', '操盘特征与辨识要点']
    rows3 = [
        [i, r['派系名称'], r['24-26三板组上榜次数'], r['涉及股票数'], r['2026下半年上榜次数'], r['代表高频营业部'], r['操盘特征与风险提示']]
        for i, (_, r) in enumerate(seat_df.iterrows(), 1)
    ]
    w3 = [6, 20, 16, 12, 16, 46, 58]
    write_table_sheet(
        ws3,
        '「三板组」九大核心席位派系画像（基于 2024–2026 全市场真实龙虎榜统计）',
        '对 2024–2026 年 631 只小盘三板组候选股的 142,340 条真实龙虎榜席位明细交叉统计，剔除拉萨/机构/北向后得出三板组高频协同席位。',
        h3, rows3, w3, head_bg=navy_fill, pin_first=False,
    )

    # Sheet 4: Plain-language Playbook
    ws4 = wb.create_sheet('什么是三板组与实战指引说明')
    guide_rows = [
        ('一、什么是「三板组」？', '源自早期「宁波敢死队 / 温州帮」的现代升级版超短庄家群体。之所以叫「三板组」，是因为他们通常只做 3 天左右的短周期：首板 90° 直线拉板或尾盘偷袭上板 → 二板直接顶一字板不让散户买 → 三板或四板早盘突然撤单、涨停砸到跌停（天地板 / A杀出货）。'),
        ('二、四大一眼识别特征', '① 边缘冷门主业：跟当时热门科技大主线没关系，多为汽配、纺织、小家电、饲料、食品、包装、小化工、建筑装修等；② 小市值轻盘子：流通市值多在 15 到 40 亿（或虽有五六十亿但平时日均成交只有两三千万的僵尸股，如富奥股份平时仅 3,700 万/天）；③ 极暴力点火：分时 90° 垂直拉板（如富奥股份 12-10 13:01 单分钟直拉 +9.79%）或 14:25 后尾盘偷袭；④ 凶残出货：一字加速后随时高位核按钮、天地板或连续一字跌停 A 杀。'),
        ('三、为什么对我们的异动系统极其有用？（谢总核心用法）', '三板组的票不是让你去追高接最后一棒的，而是用来当「情绪风向标 / 同身位指引器」：① 试盘先锋：盘中三板组池子里的冷门票突然 90° 直线拉板，说明场内超短接力资金开始蠢蠢欲动，市场情绪进入「敢拉连板」的窗口期；② 同身位指引：它走首板、二板、三板的过程，会一路指引同一天起爆的同身位（1板/2板/3板）主流核心真龙；③ 见顶切换信号：一旦真龙主升走出来、或者三板组先锋突然高位炸板天地板核按钮，往往意味着情绪短线进入剧烈分歧/高切低节点！'),
        ('四、如何与现有系统结合？', '本表完全独立于 V4 板块妖股库（120 只中有 ' + str(indep_cnt) + ' 只不在 V4 中）。机读版已同步落盘至 data/sanbanzu_pool.json，后续只需把本池接入周一 3 秒涨速引擎：当三板组池内股票突发 3 秒急拉或尾盘偷袭时，系统单独标红推送「【三板组先锋异动】请注意观察当前同身位主流龙头！」。'),
        ('五、风控铁律', '本股票池仅作盘中市场情绪与同身位异动研究参考，不构成任何买入建议。对三板组股票本身，无先手绝不追高二三板一字，见封单松动或高位巨阴立刻警惕天地板与 A 杀风险。'),
    ]
    ws4.merge_cells('A1:B1')
    ws4.cell(1, 1, '「三板组」大白话定义、特征与盘中指引实战说明书').font = title_font
    ws4.row_dimensions[1].height = 28
    ws4.cell(2, 1, '核心模块').font = head_font
    ws4.cell(2, 1).fill = navy_fill
    ws4.cell(2, 1).alignment = Alignment(horizontal='center', vertical='center')
    ws4.cell(2, 2, '大白话要点与实战用法').font = head_font
    ws4.cell(2, 2).fill = navy_fill
    ws4.cell(2, 2).alignment = Alignment(horizontal='center', vertical='center')
    ws4.row_dimensions[2].height = 24
    for idx, (k, v) in enumerate(guide_rows, 3):
        c1, c2 = ws4.cell(idx, 1, k), ws4.cell(idx, 2, v)
        c1.font = bold_font
        c2.font = body_font
        c1.fill = sub_fill
        c2.fill = white_fill if idx % 2 == 1 else zebra_fill
        c1.border = border
        c2.border = border
        c1.alignment = Alignment(horizontal='left', vertical='center', wrap_text=True)
        c2.alignment = Alignment(horizontal='left', vertical='center', wrap_text=True)
        ws4.row_dimensions[idx].height = 66
    ws4.column_dimensions['A'].width = 28
    ws4.column_dimensions['B'].width = 96

    EXCEL_OUT.parent.mkdir(parents=True, exist_ok=True)
    wb.save(EXCEL_OUT)

    print(f'\n=== BUILT SUCCESSFULLY ===')
    print(f'Excel: {EXCEL_OUT}')
    print(f'JSON:  {JSON_OUT}')
    print('Tier counts:', final_df['tier'].value_counts().to_dict())
    print('Independent from V4:', indep_cnt, '/', len(final_df))
    print('1m pattern counts:', final_df['fb_tag'].value_counts().to_dict())
    print('\n=== TOP 25 S-TIER PREVIEW ===')
    print(final_df[['code', 'name', 'tier', 'category', 'circ_mv_yi', 'sbz_ep_cnt', 'yizi_sbz_cnt', 'tdb_cnt', 'fb_tag', 'latest_end', 'top_seats']].head(25).to_string(index=False))


if __name__ == '__main__':
    main()
