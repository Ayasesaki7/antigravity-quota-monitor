#!/usr/bin/env python3
"""Antigravity Ultra 拼车额度可视化服务（零第三方依赖，SQLite 持久化，支持切号豁免，隐私零收集）。

只接收和存储各成员本地聚合后的纯数字统计：(成员ID, 小时UTC, 模型) -> 步数与各类 Token 数，
绝不接收任何对话正文、思考内容、工具参数或文件路径。
支持「切号暂停记账」：暂停期间本地新增的消耗自动计入豁免偏移量（exempt_*），恢复切回拼车号后无缝继续累计。
"""
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PORT = int(os.environ.get('PORT', '8085'))
DATA_DIR = Path(os.environ.get('DATA_DIR', './data'))
ROOM_KEY = os.environ.get('ROOM_KEY', 'change-me-room-key').strip()
STATIC_DIR = Path(__file__).resolve().parent

DB_LOCK = threading.Lock()


def model_multiplier(model: str) -> float:
    m = (model or '').lower()
    if any(k in m for k in ('carbon', 'argon', 'opus', 'ultra', 'pro')):
        return 1.6
    if any(k in m for k in ('hydrogen', 'flash', 'lite', 'haiku')):
        return 0.35
    return 1.0


def calc_units(model: str, inp: int, cache_read: int, out: int) -> float:
    """计算等效额度点（综合模型档位、新输入 1x、缓存读取 0.08x、输出与思考 4x）。"""
    mult = model_multiplier(model)
    raw = max(0, inp) * 1.0 + max(0, cache_read) * 0.08 + max(0, out) * 4.0
    return round(mult * raw / 1000.0, 2)


def get_db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DATA_DIR / 'quota.db'), timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL;')
    conn.execute('PRAGMA synchronous=NORMAL;')
    conn.execute("""
        CREATE TABLE IF NOT EXISTS buckets (
            member_id TEXT NOT NULL,
            hour_utc TEXT NOT NULL,
            model TEXT NOT NULL,
            raw_steps INTEGER NOT NULL DEFAULT 0,
            raw_in INTEGER NOT NULL DEFAULT 0,
            raw_cache INTEGER NOT NULL DEFAULT 0,
            raw_out INTEGER NOT NULL DEFAULT 0,
            exempt_steps INTEGER NOT NULL DEFAULT 0,
            exempt_in INTEGER NOT NULL DEFAULT 0,
            exempt_cache INTEGER NOT NULL DEFAULT 0,
            exempt_out INTEGER NOT NULL DEFAULT 0,
            max_ctx_tokens INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (member_id, hour_utc, model)
        );
    """)
    conn.execute('CREATE INDEX IF NOT EXISTS idx_buckets_hour ON buckets(hour_utc);')
    conn.execute("""
        CREATE TABLE IF NOT EXISTS members (
            member_id TEXT PRIMARY KEY,
            member_name TEXT NOT NULL,
            client_os TEXT NOT NULL DEFAULT '',
            account_hint TEXT NOT NULL DEFAULT '',
            active_convs INTEGER NOT NULL DEFAULT 0,
            paused INTEGER NOT NULL DEFAULT 0,
            paused_since INTEGER NOT NULL DEFAULT 0,
            last_seen INTEGER NOT NULL
        );
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS room_meta (
            k TEXT PRIMARY KEY,
            v TEXT NOT NULL
        );
    """)
    return conn


DB = get_db()


DEFAULT_UPP_5H = 1600.0  # Ultra 档默认经验值：约 1600 等效点 ≈ 1% 官方 5h 池额度（满池约 16 万点）


def get_meta() -> dict:
    with DB_LOCK:
        rows = DB.execute('SELECT k, v FROM room_meta').fetchall()
    d = {r['k']: r['v'] for r in rows}
    official_quota = None
    if d.get('official_quota_json'):
        try:
            parsed = json.loads(d['official_quota_json'])
            if isinstance(parsed, dict) and isinstance(parsed.get('groups'), list):
                official_quota = parsed
        except Exception:
            official_quota = None
    return {
        'seat_count': max(1, min(12, int(d.get('seat_count', '4') or 4))),
        'pool_remaining_pct': float(d['pool_remaining_pct']) if 'pool_remaining_pct' in d else None,
        'pool_updated_by': d.get('pool_updated_by', ''),
        'pool_updated_at': int(d.get('pool_updated_at', '0') or 0),
        'pool_anchor_units_5h': float(d.get('pool_anchor_units_5h', '0') or 0),
        'units_per_pct_5h': float(d['units_per_pct_5h']) if 'units_per_pct_5h' in d else None,
        'pool_source': d.get('pool_source', ''),
        'pool_reset_at': d.get('pool_reset_at', ''),
        'pool7d_remaining_pct': float(d['pool7d_remaining_pct']) if 'pool7d_remaining_pct' in d else None,
        'pool7d_updated_by': d.get('pool7d_updated_by', ''),
        'pool7d_updated_at': int(d.get('pool7d_updated_at', '0') or 0),
        'pool7d_anchor_units': float(d.get('pool7d_anchor_units', '0') or 0),
        'units_per_pct_7d': float(d['units_per_pct_7d']) if 'units_per_pct_7d' in d else None,
        'pool7d_source': d.get('pool7d_source', ''),
        'pool7d_reset_at': d.get('pool7d_reset_at', ''),
        'official_quota': official_quota,
        'official_quota_updated_by': d.get('official_quota_updated_by', ''),
        'official_quota_updated_at': int(d.get('official_quota_updated_at', '0') or 0),
        'default_carpool_email': d.get('default_carpool_email', ''),
        'note': d.get('note', ''),
    }


def parse_iso_utc_ts(iso_str: str) -> int:
    if not iso_str or iso_str.startswith('1970-01-01'):
        return 0
    try:
        return int(dt.datetime.fromisoformat(iso_str.replace('Z', '+00:00')).timestamp())
    except ValueError:
        return 0


def normalize_official_quota(raw, now_ts: int) -> dict | None:
    if not isinstance(raw, dict):
        return None
    raw_groups = raw.get('groups')
    if not isinstance(raw_groups, list) or not raw_groups:
        return None
    clean_groups = []
    for g in raw_groups[:16]:
        if not isinstance(g, dict):
            continue
        name = clean_str(g.get('name'), 80)
        if not name:
            continue

        def _pct(v):
            if v is None or v == '':
                return None
            try:
                return round(max(0.0, min(100.0, float(v))), 1)
            except (TypeError, ValueError):
                return None

        def _rst(v):
            s = clean_str(v, 40)
            if not s or s.startswith('1970-01-01'):
                return ''
            return s if parse_iso_utc_ts(s) > 0 else ''

        rem_5h = _pct(g.get('remaining_5h_pct'))
        rem_7d = _pct(g.get('remaining_7d_pct'))
        if rem_5h is None and rem_7d is None:
            continue
        clean_groups.append({
            'name': name,
            'remaining_5h_pct': rem_5h,
            'reset_5h': _rst(g.get('reset_5h')),
            'remaining_7d_pct': rem_7d,
            'reset_7d': _rst(g.get('reset_7d')),
        })
    if not clean_groups:
        return None
    try:
        fetched_at = int(raw.get('fetched_at') or now_ts)
    except (TypeError, ValueError):
        fetched_at = now_ts
    if fetched_at <= 0 or fetched_at > now_ts + 300:
        fetched_at = now_ts
    return {
        'source': 'agy-cli',
        'fetched_at': fetched_at,
        'groups': clean_groups,
    }


def pick_primary_official_group(official: dict) -> dict | None:
    groups = official.get('groups') if isinstance(official, dict) else None
    if not groups:
        return None
    for g in groups:
        if 'gemini' in (g.get('name') or '').lower():
            return g
    return groups[0]


def set_meta(updates: dict):
    with DB_LOCK:
        for k, v in updates.items():
            if v is None:
                DB.execute('DELETE FROM room_meta WHERE k = ?', (k,))
            else:
                DB.execute('INSERT INTO room_meta(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v', (k, str(v)))
        DB.commit()


def net_vals(r) -> tuple[int, int, int, int]:
    s = max(0, int(r['raw_steps'] or 0) - int(r['exempt_steps'] or 0))
    i = max(0, int(r['raw_in'] or 0) - int(r['exempt_in'] or 0))
    c = max(0, int(r['raw_cache'] or 0) - int(r['exempt_cache'] or 0))
    o = max(0, int(r['raw_out'] or 0) - int(r['exempt_out'] or 0))
    return s, i, c, o


def window_cutoff_hour(window: str, reset_at: str = '', now: dt.datetime | None = None) -> tuple[str, bool, int, dt.datetime]:
    """返回统计窗口的 (cutoff_hour_utc, cycle_aligned, cycle_start_ts, start_dt_utc)。

    对 5h / 7d 窗口，若有有效的官方重置时间 reset_at，则按本轮真实周期起点
    (reset_at - 窗口时长) 截断，避免上一轮旧账混入，也避免滚动滑出导致等效点越同步越少。
    """
    if now is None:
        now = dt.datetime.now(dt.timezone.utc)
    now_ts = int(now.timestamp())
    if window == '5h':
        hours = 5
    elif window == '7d':
        hours = 24 * 7
    else:
        hours = 24

    if window in ('5h', '7d') and reset_at:
        duration = hours * 3600
        reset_ts = parse_iso_utc_ts(reset_at)
        if reset_ts > 0:
            if now_ts < reset_ts and (reset_ts - now_ts) <= duration + 600:
                cycle_start_ts = reset_ts - duration
                start_dt = dt.datetime.fromtimestamp(cycle_start_ts, tz=dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
                return start_dt.strftime('%Y-%m-%dT%H:00:00Z'), True, cycle_start_ts, start_dt
            if 0 <= (now_ts - reset_ts) < duration:
                reset_dt = dt.datetime.fromtimestamp(reset_ts, tz=dt.timezone.utc)
                start_dt = reset_dt.replace(minute=0, second=0, microsecond=0)
                if reset_dt.minute > 0 or reset_dt.second > 0:
                    start_dt += dt.timedelta(hours=1)
                return start_dt.strftime('%Y-%m-%dT%H:00:00Z'), True, reset_ts, start_dt

    start_dt = (now - dt.timedelta(hours=hours - 1)).replace(minute=0, second=0, microsecond=0)
    return start_dt.strftime('%Y-%m-%dT%H:00:00Z'), False, int(start_dt.timestamp()), start_dt


def current_cycle_total_units(window: str, reset_at: str = '') -> float:
    cutoff, _, _, _ = window_cutoff_hour(window, reset_at)
    with DB_LOCK:
        rows = DB.execute('SELECT * FROM buckets WHERE hour_utc >= ?', (cutoff,)).fetchall()
    total = 0.0
    for r in rows:
        _, i, c, o = net_vals(r)
        total += calc_units(r['model'], i, c, o)
    return round(total, 2)


def current_window_total_units(hours: int) -> float:
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).strftime('%Y-%m-%dT%H:00:00Z')
    with DB_LOCK:
        rows = DB.execute('SELECT * FROM buckets WHERE hour_utc >= ?', (cutoff,)).fetchall()
    total = 0.0
    for r in rows:
        _, i, c, o = net_vals(r)
        total += calc_units(r['model'], i, c, o)
    return round(total, 2)


def current_5h_total_units(reset_at: str = '') -> float:
    return current_cycle_total_units('5h', reset_at)


def extract_target_ids(body: dict) -> list[str]:
    """Collect deduplicated cleaned target member_ids from `member_ids` and/or `member_id`."""
    raw_list = []
    if isinstance(body.get('member_ids'), list):
        raw_list.extend(body['member_ids'][:32])
    if body.get('member_id'):
        raw_list.append(body['member_id'])
    out = []
    seen = set()
    for item in raw_list:
        cid = clean_str(item, 64)
        if cid and cid not in seen:
            seen.add(cid)
            out.append(cid)
    return out


def build_summary(window: str = '5h') -> dict:
    now = dt.datetime.now(dt.timezone.utc)
    now_ts = int(now.timestamp())
    if window == '5h':
        hours = 5
    elif window == '7d':
        hours = 24 * 7
    else:
        window = '24h'
        hours = 24

    meta = get_meta()
    win_reset_src = meta['pool_reset_at'] if window == '5h' else (meta['pool7d_reset_at'] if window == '7d' else '')
    cutoff_hour, cycle_aligned, cycle_start_ts, start_dt = window_cutoff_hour(window, win_reset_src, now)

    with DB_LOCK:
        members_raw = {r['member_id']: dict(r) for r in DB.execute('SELECT * FROM members').fetchall()}
        rows = DB.execute('SELECT * FROM buckets WHERE hour_utc >= ? ORDER BY hour_utc ASC', (cutoff_hour,)).fetchall()

    per_member = {}
    mid_to_gid = {}
    grouped_raw = {}
    for mid, m in members_raw.items():
        norm_name = (m.get('member_name') or '').strip()
        gid = f"name:{norm_name.lower()}" if norm_name else mid
        mid_to_gid[mid] = gid
        grouped_raw.setdefault(gid, []).append(m)

    for gid, group in grouped_raw.items():
        group_sorted = sorted(group, key=lambda x: int(x.get('last_seen') or 0), reverse=True)
        primary = group_sorted[0]
        raw_ids = [x['member_id'] for x in group_sorted]
        disp_name = (primary.get('member_name') or '').strip() or gid[:12]
        base_os = next((x.get('client_os', '') for x in group_sorted if x.get('client_os')), '')
        hint = next((x.get('account_hint', '') for x in group_sorted if x.get('account_hint')), '')
        dev_count = len(group_sorted)
        if base_os and dev_count > 1:
            os_label = f"{base_os} · {dev_count} 台设备"
        elif dev_count > 1:
            os_label = f"{dev_count} 台设备"
        else:
            os_label = base_os
        last_seen = max(int(x.get('last_seen') or 0) for x in group_sorted)
        all_paused = all(bool(x.get('paused')) for x in group_sorted)
        paused_since = max(int(x.get('paused_since') or 0) for x in group_sorted) if all_paused else 0
        per_member[gid] = {
            'member_id': gid,
            'member_ids': raw_ids,
            'device_count': dev_count,
            'member_name': disp_name,
            'client_os': os_label,
            'account_hint': hint,
            'active_convs': sum(int(x.get('active_convs') or 0) for x in group_sorted),
            'paused': all_paused,
            'paused_since': paused_since,
            'last_seen': last_seen,
            'online': (now_ts - last_seen) < 900,
            'steps': 0,
            'exempt_steps': 0,
            'input_tokens': 0,
            'cache_read_tokens': 0,
            'output_tokens': 0,
            'max_ctx_tokens': 0,
            'units': 0.0,
            'models': {},
        }

    cst = dt.timezone(dt.timedelta(hours=8))
    if window == '7d':
        if cycle_aligned:
            today_cst = now.astimezone(cst).date()
            start_date_cst = start_dt.astimezone(cst).date()
            if start_date_cst > today_cst:
                start_date_cst = today_cst
            span_days = min(8, (today_cst - start_date_cst).days + 1)
            slots = [(start_date_cst + dt.timedelta(days=d)).strftime('%m-%d') for d in range(span_days)]
        else:
            slots = [(now.astimezone(cst) - dt.timedelta(days=d_off)).strftime('%m-%d') for d_off in range(6, -1, -1)]
    elif window == '5h' and cycle_aligned:
        now_hour = now.replace(minute=0, second=0, microsecond=0)
        if start_dt > now_hour:
            slots = [now_hour.strftime('%Y-%m-%dT%H:00:00Z')]
        else:
            span_h = min(6, int((now_hour - start_dt).total_seconds() // 3600) + 1)
            slots = [(start_dt + dt.timedelta(hours=h)).strftime('%Y-%m-%dT%H:00:00Z') for h in range(span_h)]
    else:
        slots = [(now - dt.timedelta(hours=h_off)).replace(minute=0, second=0, microsecond=0).strftime('%Y-%m-%dT%H:00:00Z')
                 for h_off in range(hours - 1, -1, -1)]

    timeline_map = {s: {} for s in slots}
    model_totals = {}

    for r in rows:
        raw_mid = r['member_id']
        mid = mid_to_gid.get(raw_mid, raw_mid)
        if mid not in per_member:
            per_member[mid] = {
                'member_id': mid, 'member_ids': [raw_mid], 'device_count': 1,
                'member_name': raw_mid[:12], 'client_os': '', 'account_hint': '', 'active_convs': 0,
                'paused': False, 'paused_since': 0, 'last_seen': r['updated_at'], 'online': False,
                'steps': 0, 'exempt_steps': 0, 'input_tokens': 0, 'cache_read_tokens': 0,
                'output_tokens': 0, 'max_ctx_tokens': 0, 'units': 0.0, 'models': {},
            }
        pm = per_member[mid]
        stp, inp, crd, out = net_vals(r)
        pm['exempt_steps'] += int(r['exempt_steps'] or 0)
        if stp == 0 and inp == 0 and crd == 0 and out == 0:
            continue

        mctx = int(r['max_ctx_tokens'] or 0)
        mdl = r['model'] or 'unknown'
        u = calc_units(mdl, inp, crd, out)

        pm['steps'] += stp
        pm['input_tokens'] += inp
        pm['cache_read_tokens'] += crd
        pm['output_tokens'] += out
        if mctx > pm['max_ctx_tokens']:
            pm['max_ctx_tokens'] = mctx
        pm['units'] = round(pm['units'] + u, 2)

        ms = pm['models'].setdefault(mdl, {'steps': 0, 'units': 0.0, 'out': 0})
        ms['steps'] += stp
        ms['units'] = round(ms['units'] + u, 2)
        ms['out'] += out

        mt = model_totals.setdefault(mdl, {'model': mdl, 'steps': 0, 'units': 0.0, 'input_tokens': 0, 'output_tokens': 0, 'cache_read_tokens': 0})
        mt['steps'] += stp
        mt['units'] = round(mt['units'] + u, 2)
        mt['input_tokens'] += inp
        mt['output_tokens'] += out
        mt['cache_read_tokens'] += crd

        if window == '7d':
            try:
                h_parsed = dt.datetime.strptime(r['hour_utc'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.timezone.utc)
                slot_key = h_parsed.astimezone(cst).strftime('%m-%d')
            except ValueError:
                slot_key = None
        else:
            slot_key = r['hour_utc']

        if slot_key in timeline_map:
            timeline_map[slot_key][mid] = round(timeline_map[slot_key].get(mid, 0.0) + u, 2)

    total_units = round(sum(m['units'] for m in per_member.values()), 2)
    total_steps = sum(m['steps'] for m in per_member.values())
    total_in = sum(m['input_tokens'] for m in per_member.values())
    total_cache = sum(m['cache_read_tokens'] for m in per_member.values())
    total_out = sum(m['output_tokens'] for m in per_member.values())

    cur_5h = current_5h_total_units(meta['pool_reset_at'])
    seats = meta['seat_count']
    fair_pool_pct = round(100.0 / seats, 1)

    # 计算 1% 官方 5h / 7d 额度对应的等效点数（独立支持 5h 与 7d 校准）
    upp_5h = meta['units_per_pct_5h'] if (meta['units_per_pct_5h'] and meta['units_per_pct_5h'] > 0) else DEFAULT_UPP_5H
    upp_7d = meta['units_per_pct_7d'] if (meta['units_per_pct_7d'] and meta['units_per_pct_7d'] > 0) else (upp_5h * 8.0)

    def eval_pool(cur_u: float, rem_val, anchor_u: float, upd_at: int, max_age_sec: int, base_upp: float, source: str = '', reset_at: str = ''):
        cal = rem_val is not None
        age = (now_ts - upd_at) if upd_at else 99999999
        reset_ts = parse_iso_utc_ts(reset_at) if reset_at else 0
        reset_passed = bool(reset_ts > 0 and upd_at > 0 and reset_ts > upd_at and now_ts >= reset_ts)
        is_fresh = cal and age < max_age_sec and not reset_passed
        if is_fresh:
            a_used = max(0.0, 100.0 - float(rem_val))
            if source == 'agy-cli':
                used = a_used + max(0.0, cur_u - anchor_u) / base_upp
            elif a_used < 0.5:
                used = max(0.0, cur_u - anchor_u) / base_upp
            elif anchor_u >= 50.0:
                used = cur_u / (anchor_u / a_used)
            else:
                used = a_used + max(0.0, cur_u - anchor_u) / base_upp
        else:
            used = cur_u / base_upp
        used = round(max(0.0, min(100.0, used)), 1)
        rem = round(max(0.0, 100.0 - used), 1)
        eff_upp = (cur_u / used) if (used >= 0.5 and cur_u > 0) else base_upp
        return is_fresh, used, rem, max(10.0, round(eff_upp, 1))

    cal_5h, live_used_5h_pct, live_rem_5h_pct, eff_upp_5h = eval_pool(
        cur_5h, meta['pool_remaining_pct'], meta['pool_anchor_units_5h'], meta['pool_updated_at'],
        5 * 3600, upp_5h, source=meta['pool_source'], reset_at=meta['pool_reset_at'],
    )

    if window == '5h':
        win_calibrated = cal_5h
        win_updated_by = meta['pool_updated_by']
        win_updated_at = meta['pool_updated_at']
        win_source = meta['pool_source'] if cal_5h else ''
        win_reset_at = meta['pool_reset_at'] if cal_5h else ''
        win_pool_used_pct = live_used_5h_pct
        win_pool_rem_pct = live_rem_5h_pct
        win_upp = eff_upp_5h
    elif window == '7d':
        cal_7d, u7, r7, eff_upp_7d = eval_pool(
            total_units, meta['pool7d_remaining_pct'], meta['pool7d_anchor_units'], meta['pool7d_updated_at'],
            7 * 86400, upp_7d, source=meta['pool7d_source'], reset_at=meta['pool7d_reset_at'],
        )
        win_calibrated = cal_7d
        win_updated_by = meta['pool7d_updated_by']
        win_updated_at = meta['pool7d_updated_at']
        win_source = meta['pool7d_source'] if cal_7d else ''
        win_reset_at = meta['pool7d_reset_at'] if cal_7d else ''
        win_pool_used_pct = u7
        win_pool_rem_pct = r7
        win_upp = eff_upp_7d
    else:
        win_calibrated = False
        win_updated_by = ''
        win_updated_at = 0
        win_source = ''
        win_reset_at = ''
        win_upp = max(10.0, round(upp_5h * 3.0, 1))
        win_pool_used_pct = round(min(100.0, total_units / win_upp), 1)
        win_pool_rem_pct = round(max(0.0, 100.0 - win_pool_used_pct), 1)

    fair_units_budget = round(fair_pool_pct * win_upp, 1)

    member_list = sorted(per_member.values(), key=lambda x: (-x['units'], -x['steps'], x['member_name']))
    for m in member_list:
        m['share_pct'] = round((m['units'] / total_units * 100.0), 1) if total_units > 0 else 0.0
        # 严格按总池实际已用百分比 × 成员队内消耗权重分摊，杜绝「总池剩 100% 个人却显示已用 19.5%」
        m['pool_used_pct'] = round(win_pool_used_pct * (m['units'] / total_units), 1) if total_units > 0 else 0.0
        m['quota_limit_pct'] = fair_pool_pct
        m['personal_used_pct'] = round((m['pool_used_pct'] / fair_pool_pct * 100.0), 1) if fair_pool_pct > 0 else 0.0
        m['personal_rem_pct'] = round(max(0.0, 100.0 - m['personal_used_pct']), 1)
        denom = m['input_tokens'] + m['cache_read_tokens']
        m['cache_hit_pct'] = round((m['cache_read_tokens'] / denom * 100.0), 1) if denom > 0 else 0.0
        m['models'] = sorted([{'model': k, **v} for k, v in m['models'].items()], key=lambda x: -x['units'])

    timeline = []
    for s in slots:
        if window == '7d':
            label = s
        else:
            h_parsed = dt.datetime.strptime(s, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.timezone.utc)
            label = h_parsed.astimezone(cst).strftime('%H:00')
        by_m = timeline_map[s]
        timeline.append({'slot': s, 'label': label, 'total': round(sum(by_m.values()), 2), 'by_member': by_m})

    delta_since_anchor = round(cur_5h - meta['pool_anchor_units_5h'], 2) if cal_5h else 0.0
    total_denom = total_in + total_cache

    return {
        'window': window,
        'server_time': now_ts,
        'meta': {
            **meta,
            'effective_upp_5h': round(upp_5h, 1),
            'window_upp': win_upp,
            'fair_pool_pct': fair_pool_pct,
            'fair_units_budget': fair_units_budget,
            'live_remaining_5h_pct': live_rem_5h_pct,
            'live_used_5h_pct': live_used_5h_pct,
            'win_pool_used_pct': win_pool_used_pct,
            'win_pool_rem_pct': win_pool_rem_pct,
            'is_calibrated': win_calibrated,
            'is_official': bool(win_calibrated and win_source == 'agy-cli'),
            'win_source': win_source,
            'win_reset_at': win_reset_at,
            'win_updated_by': win_updated_by,
            'win_updated_at': win_updated_at,
            'cycle_aligned': cycle_aligned,
            'win_cycle_start': dt.datetime.fromtimestamp(cycle_start_ts, tz=dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ') if cycle_aligned else '',
            'delta_units_since_anchor': delta_since_anchor,
        },
        'totals': {
            'units': total_units,
            'steps': total_steps,
            'input_tokens': total_in,
            'cache_read_tokens': total_cache,
            'output_tokens': total_out,
            'cache_hit_pct': round((total_cache / total_denom * 100.0), 1) if total_denom > 0 else 0.0,
        },
        'members': member_list,
        'models': sorted(model_totals.values(), key=lambda x: -x['units']),
        'timeline': timeline,
    }


def check_auth(handler: BaseHTTPRequestHandler, query: dict) -> bool:
    if not ROOM_KEY:
        return True
    auth = handler.headers.get('Authorization', '')
    token = ''
    if auth.lower().startswith('bearer '):
        token = auth[7:].strip()
    elif handler.headers.get('X-Room-Key'):
        token = handler.headers.get('X-Room-Key', '').strip()
    elif 'key' in query and query['key']:
        token = query['key'][0].strip()
    return hmac.compare_digest(token, ROOM_KEY)


def clean_str(val, max_len: int = 64) -> str:
    if not isinstance(val, str):
        return ''
    return re.sub(r'[\x00-\x1f]', '', val).strip()[:max_len]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, code: int, obj: dict):
        raw = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_file(self, filename: str, content_type: str):
        p = STATIC_DIR / filename
        if not p.is_file():
            self._send_json(404, {'error': 'not found'})
            return
        raw = p.read_bytes()
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self, max_bytes: int = 2_000_000):
        length = int(self.headers.get('Content-Length') or 0)
        if length <= 0 or length > max_bytes:
            return None
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode('utf-8'))
        except Exception:
            return None

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path.startswith('/ultra/'):
            path = path[6:]
        elif path == '/ultra':
            path = '/'
        query = parse_qs(parsed.query)

        if path in ('/', '/index.html'):
            return self._send_file('index.html', 'text/html; charset=utf-8')
        if path == '/sync.ps1':
            return self._send_file('sync.ps1', 'text/plain; charset=utf-8')
        if path == '/sync.py':
            return self._send_file('sync.py', 'text/plain; charset=utf-8')
        if path == '/healthz':
            return self._send_json(200, {'ok': True})

        if not check_auth(self, query):
            return self._send_json(401, {'error': '房间口令不对'})

        if path == '/api/summary':
            win = (query.get('window') or ['5h'])[0]
            return self._send_json(200, build_summary(win))

        self._send_json(404, {'error': 'not found'})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path.startswith('/ultra/'):
            path = path[6:]
        query = parse_qs(parsed.query)

        if not check_auth(self, query):
            return self._send_json(401, {'error': '房间口令不对'})

        body = self._read_json()
        if not isinstance(body, dict):
            return self._send_json(400, {'error': '请求格式不对'})

        if path == '/api/report':
            member_name = clean_str(body.get('member_name'), 32)
            raw_id = clean_str(body.get('member_id'), 64)
            if not member_name:
                return self._send_json(400, {'error': '缺少成员昵称'})
            member_id = hashlib.sha256((raw_id or member_name).encode('utf-8')).hexdigest()[:16]
            client_os = clean_str(body.get('client_os'), 32)
            account_hint = clean_str(body.get('account_hint'), 40)
            active_convs = max(0, min(10000, int(body.get('active_convs') or 0)))
            pause_action = body.get('pause')  # True / False / None
            exact_filtered = bool(body.get('exact_filtered'))
            buckets = body.get('buckets')
            if buckets is not None and (not isinstance(buckets, list) or len(buckets) > 5000):
                return self._send_json(400, {'error': 'buckets 格式不对'})

            now_ts = int(time.time())
            cutoff_old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=15)).strftime('%Y-%m-%dT%H:00:00Z')

            with DB_LOCK:
                existing_m = DB.execute('SELECT paused, paused_since FROM members WHERE member_id = ?', (member_id,)).fetchone()
                is_paused = int(existing_m['paused']) if existing_m else 0
                paused_since = int(existing_m['paused_since']) if existing_m else 0

                if pause_action is True and not is_paused:
                    is_paused = 1
                    paused_since = now_ts
                elif pause_action is False and is_paused:
                    is_paused = 0
                    paused_since = 0

                DB.execute(
                    """
                    INSERT INTO members(member_id, member_name, client_os, account_hint, active_convs, paused, paused_since, last_seen)
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(member_id) DO UPDATE SET
                        member_name = excluded.member_name,
                        client_os = CASE WHEN excluded.client_os != '' THEN excluded.client_os ELSE members.client_os END,
                        account_hint = CASE WHEN excluded.account_hint != '' THEN excluded.account_hint ELSE members.account_hint END,
                        active_convs = excluded.active_convs,
                        paused = excluded.paused,
                        paused_since = excluded.paused_since,
                        last_seen = excluded.last_seen
                    """,
                    (member_id, member_name, client_os, account_hint, active_convs, is_paused, paused_since, now_ts),
                )

                upserted = 0
                if isinstance(buckets, list) and buckets:
                    # 取出该成员已有桶，若当前处于「切号暂停」状态，则对暂停起点所在小时及之后的新增量自动累加入 exempt_*！
                    cur_rows = {
                        (r['hour_utc'], r['model']): dict(r)
                        for r in DB.execute('SELECT * FROM buckets WHERE member_id = ?', (member_id,)).fetchall()
                    }
                    pause_hour_utc = (
                        dt.datetime.fromtimestamp(paused_since, tz=dt.timezone.utc).strftime('%Y-%m-%dT%H:00:00Z')
                        if (is_paused and paused_since > 0) else None
                    )
                    for b in buckets:
                        if not isinstance(b, dict):
                            continue
                        h_utc = clean_str(b.get('hour_utc'), 24)
                        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:00:00Z', h_utc):
                            continue
                        mdl = clean_str(b.get('model'), 80) or 'unknown'
                        stp = max(0, int(b.get('steps') or 0))
                        inp = max(0, int(b.get('input_tokens') or 0))
                        crd = max(0, int(b.get('cache_read_tokens') or 0))
                        out = max(0, int(b.get('output_tokens') or 0))
                        mctx = max(0, int(b.get('max_ctx_tokens') or 0))

                        prev = cur_rows.get((h_utc, mdl))
                        if exact_filtered:
                            # 客户端已按 (conversation_id, step_index) 单步锁死账号并过滤：
                            # steps / *_tokens 仅为拼车号净消耗，exempt_steps 为私人号豁免步数
                            ex_s = max(0, int(b.get('exempt_steps') or 0))
                            raw_s = stp + ex_s
                            raw_i, raw_c, raw_o = inp, crd, out
                            ex_i, ex_c, ex_o = 0, 0, 0
                        else:
                            raw_s, raw_i, raw_c, raw_o = stp, inp, crd, out
                            ex_s = int(prev['exempt_steps']) if prev else 0
                            ex_i = int(prev['exempt_in']) if prev else 0
                            ex_c = int(prev['exempt_cache']) if prev else 0
                            ex_o = int(prev['exempt_out']) if prev else 0

                            if is_paused and pause_hour_utc and h_utc >= pause_hour_utc:
                                prev_s = int(prev['raw_steps']) if prev else 0
                                prev_i = int(prev['raw_in']) if prev else 0
                                prev_c = int(prev['raw_cache']) if prev else 0
                                prev_o = int(prev['raw_out']) if prev else 0
                                if raw_s > prev_s:
                                    ex_s += (raw_s - prev_s)
                                if raw_i > prev_i:
                                    ex_i += (raw_i - prev_i)
                                if raw_c > prev_c:
                                    ex_c += (raw_c - prev_c)
                                if raw_o > prev_o:
                                    ex_o += (raw_o - prev_o)

                        DB.execute(
                            """
                            INSERT INTO buckets(
                                member_id, hour_utc, model,
                                raw_steps, raw_in, raw_cache, raw_out,
                                exempt_steps, exempt_in, exempt_cache, exempt_out,
                                max_ctx_tokens, updated_at
                            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(member_id, hour_utc, model) DO UPDATE SET
                                raw_steps = excluded.raw_steps,
                                raw_in = excluded.raw_in,
                                raw_cache = excluded.raw_cache,
                                raw_out = excluded.raw_out,
                                exempt_steps = excluded.exempt_steps,
                                exempt_in = excluded.exempt_in,
                                exempt_cache = excluded.exempt_cache,
                                exempt_out = excluded.exempt_out,
                                max_ctx_tokens = excluded.max_ctx_tokens,
                                updated_at = excluded.updated_at
                            """,
                            (member_id, h_utc, mdl, raw_s, raw_i, raw_c, raw_o, ex_s, ex_i, ex_c, ex_o, mctx, now_ts),
                        )
                        upserted += 1

                DB.execute('DELETE FROM buckets WHERE hour_utc < ?', (cutoff_old,))
                DB.commit()

            official_applied = False
            if not is_paused and body.get('official_quota') is not None:
                oq = normalize_official_quota(body.get('official_quota'), now_ts)
                if oq is not None:
                    cur_meta = get_meta()
                    if oq['fetched_at'] >= cur_meta['official_quota_updated_at']:
                        updates = {
                            'official_quota_json': json.dumps(oq, ensure_ascii=False),
                            'official_quota_updated_by': member_name,
                            'official_quota_updated_at': oq['fetched_at'],
                        }
                        pg = pick_primary_official_group(oq)
                        if pg:
                            if pg['remaining_5h_pct'] is not None:
                                cur_u5 = current_5h_total_units(pg['reset_5h'])
                                rem5 = pg['remaining_5h_pct']
                                updates['pool_remaining_pct'] = rem5
                                updates['pool_updated_by'] = member_name
                                updates['pool_updated_at'] = oq['fetched_at']
                                updates['pool_anchor_units_5h'] = cur_u5
                                updates['pool_source'] = 'agy-cli'
                                updates['pool_reset_at'] = pg['reset_5h']
                                used5 = 100.0 - rem5
                                if used5 >= 2.0 and cur_u5 >= 80.0:
                                    updates['units_per_pct_5h'] = max(20.0, min(15000.0, round(cur_u5 / used5, 2)))
                            if pg['remaining_7d_pct'] is not None:
                                cur_u7 = current_cycle_total_units('7d', pg['reset_7d'])
                                rem7 = pg['remaining_7d_pct']
                                updates['pool7d_remaining_pct'] = rem7
                                updates['pool7d_updated_by'] = member_name
                                updates['pool7d_updated_at'] = oq['fetched_at']
                                updates['pool7d_anchor_units'] = cur_u7
                                updates['pool7d_source'] = 'agy-cli'
                                updates['pool7d_reset_at'] = pg['reset_7d']
                                used7 = 100.0 - rem7
                                if used7 >= 2.0 and cur_u7 >= 200.0:
                                    updates['units_per_pct_7d'] = max(100.0, min(50000.0, round(cur_u7 / used7, 2)))
                        set_meta(updates)
                        official_applied = True
            return self._send_json(200, {
                'ok': True,
                'member_id': member_id,
                'paused': bool(is_paused),
                'upserted': upserted,
                'official_quota_applied': official_applied,
            })

        if path == '/api/member/pause':
            target_ids = extract_target_ids(body)
            paused = 1 if body.get('paused') else 0
            now_ts = int(time.time())
            if not target_ids:
                return self._send_json(400, {'error': 'missing member_id'})
            ph = ','.join('?' for _ in target_ids)
            with DB_LOCK:
                DB.execute(
                    f'UPDATE members SET paused = ?, paused_since = ? WHERE member_id IN ({ph})',
                    (paused, now_ts if paused else 0, *target_ids),
                )
                DB.commit()
            return self._send_json(200, {'ok': True, 'paused': bool(paused)})

        if path == '/api/meta':
            updates = {}
            if 'seat_count' in body:
                updates['seat_count'] = max(1, min(12, int(body['seat_count'] or 4)))
            if 'pool_remaining_pct' in body:
                val = body['pool_remaining_pct']
                target_win = '7d' if body.get('window') == '7d' else '5h'
                if target_win == '7d':
                    if val is None or val == '':
                        updates['pool7d_remaining_pct'] = None
                        updates['pool7d_updated_by'] = None
                        updates['pool7d_updated_at'] = None
                        updates['pool7d_anchor_units'] = None
                        updates['units_per_pct_7d'] = None
                        updates['pool7d_source'] = None
                        updates['pool7d_reset_at'] = None
                    else:
                        rem_f = max(0.0, min(100.0, round(float(val), 1)))
                        cur_u7 = current_cycle_total_units('7d', '')
                        updates['pool7d_remaining_pct'] = rem_f
                        updates['pool7d_updated_by'] = clean_str(body.get('updated_by') or '成员', 24)
                        updates['pool7d_updated_at'] = int(time.time())
                        updates['pool7d_anchor_units'] = cur_u7
                        updates['pool7d_source'] = 'manual'
                        updates['pool7d_reset_at'] = ''
                        used_f = 100.0 - rem_f
                        if used_f >= 2.0 and cur_u7 >= 200.0:
                            updates['units_per_pct_7d'] = max(100.0, min(50000.0, round(cur_u7 / used_f, 2)))
                else:
                    if val is None or val == '':
                        updates['pool_remaining_pct'] = None
                        updates['pool_updated_by'] = None
                        updates['pool_updated_at'] = None
                        updates['pool_anchor_units_5h'] = None
                        updates['units_per_pct_5h'] = None
                        updates['pool_source'] = None
                        updates['pool_reset_at'] = None
                    else:
                        rem_f = max(0.0, min(100.0, round(float(val), 1)))
                        cur_u5 = current_5h_total_units('')
                        updates['pool_remaining_pct'] = rem_f
                        updates['pool_updated_by'] = clean_str(body.get('updated_by') or '成员', 24)
                        updates['pool_updated_at'] = int(time.time())
                        updates['pool_anchor_units_5h'] = cur_u5
                        updates['pool_source'] = 'manual'
                        updates['pool_reset_at'] = ''
                        used_f = 100.0 - rem_f
                        if used_f >= 2.0 and cur_u5 >= 80.0:
                            updates['units_per_pct_5h'] = max(20.0, min(15000.0, round(cur_u5 / used_f, 2)))
            if 'default_carpool_email' in body:
                updates['default_carpool_email'] = clean_str(body.get('default_carpool_email') or '', 200)
            if 'note' in body:
                updates['note'] = clean_str(body.get('note') or '', 200)
            set_meta(updates)
            return self._send_json(200, {'ok': True, 'meta': get_meta()})

        if path == '/api/member/delete':
            target_ids = extract_target_ids(body)
            if not target_ids:
                return self._send_json(400, {'error': 'missing member_id'})
            expanded = []
            seen = set()
            for tid in target_ids:
                for cand in (tid, hashlib.sha256(tid.encode('utf-8')).hexdigest()[:16]):
                    if cand not in seen:
                        seen.add(cand)
                        expanded.append(cand)
            ph = ','.join('?' for _ in expanded)
            with DB_LOCK:
                DB.execute(f'DELETE FROM members WHERE member_id IN ({ph})', tuple(expanded))
                DB.execute(f'DELETE FROM buckets WHERE member_id IN ({ph})', tuple(expanded))
                DB.commit()
            return self._send_json(200, {'ok': True})

        self._send_json(404, {'error': 'not found'})


if __name__ == '__main__':
    if ROOM_KEY == 'change-me-room-key':
        print('[WARN] Using default ROOM_KEY ("change-me-room-key"). Set ROOM_KEY env var before exposing publicly.', flush=True)
    srv = ThreadingHTTPServer(('0.0.0.0', PORT), Handler)
    print(f'ultra-quota listening on 0.0.0.0:{PORT}', flush=True)
    srv.serve_forever()
