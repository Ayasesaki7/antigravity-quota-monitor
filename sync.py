#!/usr/bin/env python3
"""Antigravity Ultra 拼车额度本地采集脚本 (原生 Stop Hook + SQLite 单步账号锁死版 · macOS/Linux/Windows)
1. 挂载 ~/.gemini/config/hooks.json 的 Stop 钩子，零后台常驻轮询进程；
2. 每次对话结束读取 state.vscdb 当前实时邮箱，以 (conversation_id, step_index) 为主键写入本地 SQLite，中途切号绝不串号；
3. Hook 同步落盘后派生后台子进程异步上报看板，立即向 stdout 输出 {"decision":"allow"} 零延迟放行。
"""
import argparse
import datetime as dt
import json
import os
import platform
import re
import shutil
import sqlite3
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

INSTALL_DIR = Path.home() / '.gemini' / 'ultra-quota-sync'
CONFIG_PATH = INSTALL_DIR / 'config.json'
SCRIPT_PATH = INSTALL_DIR / 'sync.py'
LEDGER_DB = INSTALL_DIR / 'ledger.sqlite'
LOG_PATH = INSTALL_DIR / 'sync.log'
QUOTA_CACHE_PATH = INSTALL_DIR / 'official_quota_cache.json'
HOOKS_JSON = Path.home() / '.gemini' / 'config' / 'hooks.json'
T3_PROVIDERS_DIR = Path.home() / '.t3' / 'userdata' / 'providers' / 'antigravity'

PRODUCT_BRAIN_ROOTS = [
    Path.home() / '.gemini' / 'antigravity' / 'brain',
    Path.home() / '.gemini' / 'antigravity-ide' / 'brain',
    Path.home() / '.gemini' / 'antigravity-cli' / 'brain',
]


def get_t3_provider_dirs() -> list[Path]:
    if not T3_PROVIDERS_DIR.is_dir():
        return []
    try:
        return [p for p in sorted(T3_PROVIDERS_DIR.iterdir()) if p.is_dir()]
    except OSError:
        return []


def get_product_brain_roots() -> list[Path]:
    roots = list(PRODUCT_BRAIN_ROOTS)
    for p in get_t3_provider_dirs():
        brain = p / 'antigravity-acp' / 'brain'
        if brain.is_dir():
            roots.append(brain)
    return roots


def write_sync_log(msg: str):
    try:
        INSTALL_DIR.mkdir(parents=True, exist_ok=True)
        ts = dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        with LOG_PATH.open('a', encoding='utf-8') as f:
            f.write(f'[{ts}] {msg}\n')
        lines = LOG_PATH.read_text(encoding='utf-8', errors='ignore').splitlines()
        if len(lines) > 150:
            LOG_PATH.write_text('\n'.join(lines[-100:]) + '\n', encoding='utf-8')
    except Exception:
        pass


def read_token_file_email(token_file: Path) -> str:
    if not token_file.is_file():
        return ''
    try:
        data = json.loads(token_file.read_text(encoding='utf-8', errors='ignore'))
        if isinstance(data, dict):
            em = str(data.get('id_token_email') or '').strip().lower()
            if '@' in em:
                return em
    except Exception:
        pass
    return ''


def get_t3_provider_email(t3_dir: Path) -> str:
    for rel in (
        Path('antigravity-acp') / 'antigravity-oauth-token',
        Path('usage-home') / '.gemini' / 'antigravity-cli' / 'antigravity-oauth-token',
    ):
        em = read_token_file_email(t3_dir / rel)
        if em:
            return em
    return ''


def get_current_t3_env_email() -> str:
    app_data_dir = os.environ.get('ANTIGRAVITY_APP_DATA_DIR', '').strip()
    if app_data_dir:
        em = read_token_file_email(Path(app_data_dir) / 'antigravity-oauth-token')
        if em:
            return em
    gemini_home = os.environ.get('GEMINI_HOME', '').strip()
    if gemini_home:
        em = read_token_file_email(Path(gemini_home) / 'antigravity-acp' / 'antigravity-oauth-token')
        if em:
            return em
    return ''


def get_t3_provider_dir_for_path(target_path: Path) -> Path | None:
    try:
        resolved = target_path.resolve()
    except OSError:
        resolved = target_path
    for p in get_t3_provider_dirs():
        try:
            p_res = p.resolve()
        except OSError:
            p_res = p
        if resolved == p_res or p_res in resolved.parents:
            return p
    return None


def _get_desktop_email_candidates() -> list[tuple[float, str]]:
    sys_name = platform.system()
    if sys_name == 'Windows':
        base = Path(os.environ.get('APPDATA', '')) / 'Antigravity'
    elif sys_name == 'Darwin':
        base = Path.home() / 'Library' / 'Application Support' / 'Antigravity'
    else:
        base = Path.home() / '.config' / 'Antigravity'

    candidates: list[tuple[float, str]] = []
    app_json = base / 'app_storage.json'
    if app_json.is_file():
        try:
            mtime = app_json.stat().st_mtime
            data = json.loads(app_json.read_text(encoding='utf-8', errors='ignore'))
            em = str(data.get('agy.onboarding.lastLoginUsername') or '').strip().lower()
            if '@' in em:
                candidates.append((mtime, em))
        except Exception:
            pass

    vdb = base / 'User' / 'globalStorage' / 'state.vscdb'
    try:
        if vdb.is_file():
            mtime = vdb.stat().st_mtime
            if mtime >= (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30)).timestamp():
                raw = vdb.read_bytes().decode('utf-8', errors='ignore')
                m = re.search(r'antigravityAuthStatus[\s\S]{0,600}?"email"\s*:\s*"([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})"', raw)
                if m:
                    candidates.append((mtime, m.group(1).strip().lower()))
    except OSError:
        pass
    return candidates


def get_desktop_email() -> str:
    candidates = _get_desktop_email_candidates()
    if candidates:
        candidates.sort(key=lambda x: x[0], reverse=True)
        return candidates[0][1]
    return ''


def get_active_email() -> str:
    # 1. 若当前由 T3 Code 隔离实例触发，直接以该实例的 antigravity-oauth-token 邮箱为准
    t3_env_email = get_current_t3_env_email()
    if t3_env_email:
        return t3_env_email

    # 2. 否则综合比较桌面端 Antigravity 与各 T3 Code 实例的最近活跃凭证时间
    candidates = _get_desktop_email_candidates()
    for p in get_t3_provider_dirs():
        for rel in (
            Path('antigravity-acp') / 'antigravity-oauth-token',
            Path('usage-home') / '.gemini' / 'antigravity-cli' / 'antigravity-oauth-token',
        ):
            tok = p / rel
            if tok.is_file():
                em = read_token_file_email(tok)
                if em:
                    try:
                        candidates.append((tok.stat().st_mtime, em))
                    except OSError:
                        pass
                    break

    if candidates:
        candidates.sort(key=lambda x: x[0], reverse=True)
        return candidates[0][1]
    return ''


def is_carpool_email(em: str, allowed: list[str]) -> bool:
    return True if (not allowed or not em) else (em in allowed)


def mask_email(em: str) -> str:
    if not em or '@' not in em:
        return ''
    u, d = em.split('@', 1)
    prefix = u[:1] if len(u) <= 2 else u[:2]
    return f'{prefix}***@{d}'


def find_agy_executable() -> str | None:
    found = shutil.which('agy')
    if found:
        return found
    if platform.system() == 'Windows':
        cands = [
            Path(os.environ.get('LOCALAPPDATA', '')) / 'agy' / 'bin' / 'agy.exe',
            Path.home() / '.agy' / 'bin' / 'agy.exe',
        ]
    else:
        cands = [
            Path.home() / '.local' / 'bin' / 'agy',
            Path.home() / '.agy' / 'bin' / 'agy',
            Path('/usr/local/bin/agy'),
            Path('/opt/homebrew/bin/agy'),
        ]
    for p in cands:
        if p.is_file():
            return str(p)
    return None


def _run_agy_usage(agy_exe: str, override_home: Path | None = None, force_file_storage: bool = False) -> dict | None:
    env = dict(os.environ)
    had_t3_file_storage = 'AGY_ACP_FORCE_FILE_STORAGE' in env
    ssh_conn_val = env.get('SSH_CONNECTION', '')
    for k in ('GEMINI_HOME', 'ANTIGRAVITY_APP_DATA_DIR', 'AGY_ACP_FORCE_FILE_STORAGE'):
        env.pop(k, None)
    if override_home is not None:
        env['HOME'] = str(override_home)
        if platform.system() == 'Windows':
            env['USERPROFILE'] = str(override_home)
        env['GEMINI_HOME'] = str(override_home / '.gemini')
        if force_file_storage:
            env['SSH_CONNECTION'] = '127.0.0.1 0 127.0.0.1 0'
    elif had_t3_file_storage or ssh_conn_val == '127.0.0.1 0 127.0.0.1 0':
        # T3 Code 启动 agy acp 时会注入伪造的 SSH_CONNECTION，导致 agy usage 跳过系统钥匙串
        for k in ('SSH_CONNECTION', 'SSH_CLIENT', 'SSH_TTY'):
            env.pop(k, None)
    try:
        proc = subprocess.run(
            [agy_exe, 'usage', '--output-format', 'json'],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='ignore',
            timeout=12,
            env=env,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        parsed = json.loads(proc.stdout)
        if parsed.get('status') != 'SUCCESS':
            return None
        raw_groups = ((parsed.get('command') or {}).get('data') or {}).get('groups')
        if not isinstance(raw_groups, list):
            return None
        groups = []
        for g in raw_groups:
            if not isinstance(g, dict):
                continue
            g_name = str(g.get('name') or '').strip()
            if not g_name:
                continue
            rem_5h = None
            rst_5h = ''
            rem_7d = None
            rst_7d = ''
            for b in (g.get('buckets') or []):
                if not isinstance(b, dict) or b.get('remaining_fraction') is None:
                    continue
                win = str(b.get('window') or '').lower()
                bid = str(b.get('id') or '').lower()
                try:
                    pct = round(max(0.0, min(100.0, float(b['remaining_fraction']) * 100.0)), 1)
                except (TypeError, ValueError):
                    continue
                rt = str(b.get('reset_time') or '').strip()
                if rt.startswith('1970-01-01'):
                    rt = ''
                if win == '5h' or bid.endswith('-5h'):
                    rem_5h, rst_5h = pct, rt
                elif win in ('weekly', '7d') or bid.endswith('-weekly'):
                    rem_7d, rst_7d = pct, rt
            if rem_5h is not None or rem_7d is not None:
                groups.append({
                    'name': g_name,
                    'remaining_5h_pct': rem_5h,
                    'reset_5h': rst_5h,
                    'remaining_7d_pct': rem_7d,
                    'reset_7d': rst_7d,
                })
        if not groups:
            return None
        return {
            'source': 'agy-cli',
            'fetched_at': int(time.time()),
            'groups': groups,
        }
    except Exception:
        return None


def _run_agy_usage_with_token_file(agy_exe: str, token_file: Path) -> dict | None:
    if not token_file.is_file():
        return None
    tmp_dir = Path(tempfile.mkdtemp(prefix='agy-quota-'))
    try:
        data = token_file.read_bytes()
        if not data:
            return None
        cli_dir = tmp_dir / '.gemini' / 'antigravity-cli'
        cli_dir.mkdir(parents=True, exist_ok=True)
        dst = cli_dir / 'antigravity-oauth-token'
        dst.write_bytes(data)
        try:
            dst.chmod(0o600)
        except OSError:
            pass
        return _run_agy_usage(agy_exe, override_home=tmp_dir, force_file_storage=True)
    except Exception:
        return None
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def get_official_quota(force_refresh: bool = False, allowed_emails: list[str] | None = None) -> dict | None:
    allowed = allowed_emails or []
    now_ts = int(time.time())
    if not force_refresh and QUOTA_CACHE_PATH.is_file():
        try:
            cached = json.loads(QUOTA_CACHE_PATH.read_text(encoding='utf-8'))
            if isinstance(cached, dict):
                if cached.get('failed_at') and (now_ts - int(cached.get('failed_at') or 0)) < 300:
                    return None
                if cached.get('groups') and (now_ts - int(cached.get('fetched_at') or 0)) < 180:
                    return cached
        except Exception:
            pass

    agy_exe = find_agy_executable()
    if not agy_exe:
        return None

    res = None
    tried_tokens: set[str] = set()

    # 1. 若当前由 T3 Code 隔离实例触发，优先读取该实例自身的 antigravity-oauth-token（且必须命中拼车邮箱白名单）
    active_t3_tokens: list[Path] = []
    app_data_dir = os.environ.get('ANTIGRAVITY_APP_DATA_DIR', '').strip()
    if app_data_dir:
        cand = Path(app_data_dir) / 'antigravity-oauth-token'
        if cand.is_file():
            active_t3_tokens.append(cand)
    gemini_home = os.environ.get('GEMINI_HOME', '').strip()
    if gemini_home:
        cand2 = Path(gemini_home) / 'antigravity-acp' / 'antigravity-oauth-token'
        if cand2.is_file():
            active_t3_tokens.append(cand2)
    for tok in active_t3_tokens:
        key = str(tok.resolve()).lower() if platform.system() == 'Windows' else str(tok.resolve())
        if key not in tried_tokens:
            tried_tokens.add(key)
            tok_em = read_token_file_email(tok)
            if tok_em and not is_carpool_email(tok_em, allowed):
                continue
            res = _run_agy_usage_with_token_file(agy_exe, tok)
            if res is not None:
                break

    # 2. 若已配置拼车邮箱白名单，优先匹配显式属于拼车邮箱的 T3 Code 实例 token，避免误读系统全局私人号
    token_cands: list[tuple[float, str, Path]] = []
    if res is None:
        for p in get_t3_provider_dirs():
            for rel in (
                Path('antigravity-acp') / 'antigravity-oauth-token',
                Path('usage-home') / '.gemini' / 'antigravity-cli' / 'antigravity-oauth-token',
            ):
                tok = p / rel
                if tok.is_file():
                    try:
                        tok_em = read_token_file_email(tok)
                        if tok_em and not is_carpool_email(tok_em, allowed):
                            continue
                        token_cands.append((tok.stat().st_mtime, tok_em, tok))
                    except OSError:
                        continue
        token_cands.sort(key=lambda x: x[0], reverse=True)
        if allowed:
            for _, tok_em, tok in token_cands:
                if not tok_em:
                    continue
                key = str(tok.resolve()).lower() if platform.system() == 'Windows' else str(tok.resolve())
                if key not in tried_tokens:
                    tried_tokens.add(key)
                    res = _run_agy_usage_with_token_file(agy_exe, tok)
                    if res is not None:
                        break

    # 3. 默认调用系统 agy CLI（自动剥离 T3 注入的隔离环境变量；若桌面端已知为非拼车号则跳过）
    if res is None:
        desk_em = get_desktop_email()
        if not desk_em or is_carpool_email(desk_em, allowed):
            res = _run_agy_usage(agy_exe)

    # 4. 兜底尝试其余未排除的 T3 Code 实例 token（优先 antigravity-acp，再兼容旧版 usage-home）
    if res is None:
        for _, _, tok in token_cands:
            key = str(tok.resolve()).lower() if platform.system() == 'Windows' else str(tok.resolve())
            if key not in tried_tokens:
                tried_tokens.add(key)
                res = _run_agy_usage_with_token_file(agy_exe, tok)
                if res is not None:
                    break

    try:
        INSTALL_DIR.mkdir(parents=True, exist_ok=True)
        if res is not None:
            QUOTA_CACHE_PATH.write_text(json.dumps(res, ensure_ascii=False), encoding='utf-8')
        else:
            QUOTA_CACHE_PATH.write_text(json.dumps({'failed_at': now_ts}), encoding='utf-8')
    except OSError:
        pass
    return res


def open_ledger() -> sqlite3.Connection:
    INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(LEDGER_DB), timeout=5)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS steps (
            conv_id TEXT NOT NULL,
            step_idx INTEGER NOT NULL,
            hour_utc TEXT NOT NULL,
            model TEXT NOT NULL,
            inp INTEGER NOT NULL,
            crd INTEGER NOT NULL,
            out INTEGER NOT NULL,
            is_carpool INTEGER NOT NULL,
            PRIMARY KEY (conv_id, step_idx)
        );
    """)
    return conn


def resolve_transcript_path(conv_id: str, raw_path: str = '') -> Path | None:
    if raw_path:
        p = Path(raw_path)
        if p.is_file():
            return p
    if not conv_id:
        return None
    for root in get_product_brain_roots():
        cand = root / conv_id / '.system_generated' / 'logs' / 'transcript.jsonl'
        if cand.is_file():
            return cand
    return None


def sync_transcript(conn: sqlite3.Connection, conv_id: str, tpath: Path, is_carpool: bool, cutoff_hours: int = 2, installed_at_ts: float = 0.0) -> int:
    if not tpath.is_file():
        return 0
    cutoff_ts = max((dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=cutoff_hours)).timestamp(), installed_at_ts or 0.0)
    existing = {r[0] for r in conn.execute('SELECT step_idx FROM steps WHERE conv_id = ?', (conv_id,)).fetchall()}
    rows = []
    try:
        with tpath.open('r', encoding='utf-8', errors='ignore') as f:
            for line in f:
                if '"model"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                mdl = obj.get('model')
                cat = obj.get('created_at')
                sidx = obj.get('step_index')
                if not mdl or not cat or sidx is None or int(sidx) in existing:
                    continue
                try:
                    t = dt.datetime.fromisoformat(cat.replace('Z', '+00:00')).astimezone(dt.timezone.utc)
                except ValueError:
                    continue
                if t.timestamp() < cutoff_ts:
                    continue
                rows.append((
                    conv_id, int(sidx), t.strftime('%Y-%m-%dT%H:00:00Z'), str(mdl),
                    int(obj.get('input_tokens') or 0),
                    int(obj.get('cache_read_tokens') or 0),
                    int(obj.get('output_tokens') or 0),
                    1 if is_carpool else 0,
                ))
    except OSError as exc:
        write_sync_log(f'sync_transcript({conv_id}): {exc}')
        return 0
    if rows:
        conn.executemany('INSERT OR IGNORE INTO steps VALUES(?,?,?,?,?,?,?,?)', rows)
        conn.commit()
    return len(rows)


def sync_recent_transcripts(conn: sqlite3.Connection, cur_email: str, allowed_emails: list[str], cutoff_hours: int = 6, installed_at_ts: float = 0.0) -> int:
    added = 0
    cutoff_ts = dt.datetime.now(dt.timezone.utc).timestamp() - cutoff_hours * 3600
    desktop_email = get_desktop_email()
    for root in get_product_brain_roots():
        if not root.is_dir():
            continue
        t3_owner = get_t3_provider_dir_for_path(root)
        if t3_owner is not None:
            root_email = get_t3_provider_email(t3_owner) or cur_email
        else:
            root_email = desktop_email or cur_email
        root_is_carpool = is_carpool_email(root_email, allowed_emails)
        try:
            for d in root.iterdir():
                if not d.is_dir():
                    continue
                tp = d / '.system_generated' / 'logs' / 'transcript.jsonl'
                try:
                    if tp.is_file() and tp.stat().st_mtime >= cutoff_ts:
                        added += sync_transcript(conn, d.name, tp, root_is_carpool, cutoff_hours=cutoff_hours, installed_at_ts=installed_at_ts)
                except OSError:
                    continue
        except OSError as exc:
            write_sync_log(f'sync_recent_transcripts({root}): {exc}')
    return added


def _update_hooks_json_file(target_path: Path, enable: bool):
    if not target_path.parent.is_dir():
        if not enable:
            return
        target_path.parent.mkdir(parents=True, exist_ok=True)
    data = {}
    if target_path.is_file():
        try:
            data = json.loads(target_path.read_text(encoding='utf-8') or '{}')
        except Exception:
            data = {}
    elif not enable:
        return
    if enable:
        data['ultra-quota-tracker'] = {
            'Stop': [{
                'type': 'command',
                'command': f'"{sys.executable}" "{SCRIPT_PATH}" --hook',
                'timeout': 15,
            }],
        }
    else:
        data.pop('ultra-quota-tracker', None)
    target_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')


def set_native_hook(enable: bool) -> int:
    _update_hooks_json_file(HOOKS_JSON, enable)
    t3_count = 0
    for p in get_t3_provider_dirs():
        cfg_dir = p / 'config'
        acp_dir = p / 'antigravity-acp'
        if cfg_dir.is_dir() or acp_dir.is_dir():
            _update_hooks_json_file(cfg_dir / 'hooks.json', enable)
            t3_count += 1
    return t3_count


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--server', default='')
    ap.add_argument('--key', default='')
    ap.add_argument('--name', default='')
    ap.add_argument('--email', default='')
    ap.add_argument('--hook', action='store_true')
    ap.add_argument('--upload-only', action='store_true')
    ap.add_argument('--install', action='store_true')
    ap.add_argument('--uninstall', action='store_true')
    args = ap.parse_args()

    if args.uninstall:
        if CONFIG_PATH.is_file():
            try:
                old_cfg = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
                if old_cfg.get('server') and old_cfg.get('key') and old_cfg.get('member_id'):
                    req = urllib.request.Request(
                        f"{old_cfg['server'].rstrip('/')}/api/member/delete",
                        data=json.dumps({'member_id': old_cfg['member_id']}).encode('utf-8'),
                        headers={'Authorization': f"Bearer {old_cfg['key']}", 'Content-Type': 'application/json'},
                        method='POST',
                    )
                    urllib.request.urlopen(req, timeout=5).close()
            except Exception:
                pass
        set_native_hook(False)
        if INSTALL_DIR.is_dir():
            for p in INSTALL_DIR.glob('*'):
                p.unlink(missing_ok=True)
            INSTALL_DIR.rmdir()
        print('[OK] 已移除 ~/.gemini/config/hooks.json 钩子并清理本地账本及服务端成员。')
        return

    cfg = {}
    if CONFIG_PATH.is_file():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
        except Exception:
            cfg = {}

    server = (args.server or cfg.get('server') or '').rstrip('/')
    key = args.key or cfg.get('key') or ''
    name = args.name or cfg.get('name') or ''
    carpool_email = args.email or cfg.get('carpool_email') or ''
    installed_at_str = cfg.get('installed_at') or ''
    installed_at_ts = 0.0
    if installed_at_str:
        try:
            installed_at_ts = dt.datetime.fromisoformat(installed_at_str.replace('Z', '+00:00')).timestamp()
        except ValueError:
            installed_at_ts = 0.0
    allowed = [x.strip().lower() for x in re.split(r'[,;\s]+', carpool_email) if x.strip()]

    def check_carpool(em: str) -> bool:
        return is_carpool_email(em, allowed)

    if args.hook:
        try:
            raw_in = sys.stdin.read()
            cur_em = get_active_email()
            if raw_in.strip():
                hin = json.loads(raw_in)
                cid = str(hin.get('conversationId') or '')
                tp = resolve_transcript_path(cid, str(hin.get('transcriptPath') or ''))
                if cid and tp is not None:
                    t3_owner = get_t3_provider_dir_for_path(tp)
                    if t3_owner is not None:
                        step_em = get_t3_provider_email(t3_owner) or cur_em
                    else:
                        step_em = get_desktop_email() or cur_em
                    with open_ledger() as conn:
                        sync_transcript(conn, cid, tp, check_carpool(step_em), cutoff_hours=2, installed_at_ts=installed_at_ts)
            subprocess.Popen(
                [sys.executable, str(SCRIPT_PATH), '--upload-only'],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception as exc:
            write_sync_log(f'Hook error: {exc}')
        sys.stdout.write('{"decision":"allow"}')
        sys.stdout.flush()
        return

    if not (server and key and name):
        sys.exit('缺少 --server / --key / --name 参数')

    if args.install:
        INSTALL_DIR.mkdir(parents=True, exist_ok=True)
        seed = f'{socket.gethostname()}-{os.environ.get("USER") or os.environ.get("USERNAME") or "u"}-{name}'
        if not installed_at_str:
            installed_at_str = dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        CONFIG_PATH.write_text(json.dumps({
            'server': server, 'key': key, 'name': name, 'carpool_email': carpool_email,
            'member_id': seed, 'installed_at': installed_at_str,
        }, ensure_ascii=False), encoding='utf-8')
        src = Path(__file__).resolve()
        if src.is_file() and src != SCRIPT_PATH:
            SCRIPT_PATH.write_text(src.read_text(encoding='utf-8'), encoding='utf-8')
        elif not SCRIPT_PATH.is_file():
            with urllib.request.urlopen(f'{server}/sync.py', timeout=15) as r:
                SCRIPT_PATH.write_bytes(r.read())
        SCRIPT_PATH.chmod(0o755)
        t3_hooks = set_native_hook(True)
        t3_note = f'（含 {t3_hooks} 个 T3 Code 隔离实例）' if t3_hooks > 0 else ''
        print(f'[OK] 已挂载 Antigravity 原生全局 Stop Hook (~/.gemini/config/hooks.json){t3_note}，零后台进程驻留！')

    cur_em = get_active_email()
    is_cp = check_carpool(cur_em)
    cutoff_h = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=12)).strftime('%Y-%m-%dT%H:00:00Z')
    catchup_hours = 3 if args.upload_only else 6
    buckets = {}
    with open_ledger() as conn:
        synced_steps = sync_recent_transcripts(conn, cur_em, allowed, cutoff_hours=catchup_hours, installed_at_ts=installed_at_ts)
        conn.execute('DELETE FROM steps WHERE hour_utc < ?', (cutoff_h,))
        conn.commit()
        for h_utc, mdl, inp, crd, out, cp_flag in conn.execute(
            'SELECT hour_utc, model, inp, crd, out, is_carpool FROM steps'
        ).fetchall():
            b = buckets.setdefault((h_utc, mdl), {
                'hour_utc': h_utc, 'model': mdl, 'steps': 0, 'exempt_steps': 0,
                'input_tokens': 0, 'cache_read_tokens': 0, 'output_tokens': 0, 'max_ctx_tokens': 0,
            })
            if cp_flag:
                b['steps'] += 1
                b['input_tokens'] += inp
                b['cache_read_tokens'] += crd
                b['output_tokens'] += out
                if inp + crd > b['max_ctx_tokens']:
                    b['max_ctx_tokens'] = inp + crd
            else:
                b['exempt_steps'] += 1

    has_email_filter = bool(allowed)
    cfg = json.loads(CONFIG_PATH.read_text(encoding='utf-8')) if CONFIG_PATH.is_file() else {}
    seed = cfg.get('member_id') or f'{socket.gethostname()}-{name}'
    official_quota = get_official_quota(force_refresh=not args.upload_only, allowed_emails=allowed) if is_cp else None
    body = {
        'member_id': seed,
        'member_name': name,
        'client_os': f'{platform.system()} (Hook)',
        'account_hint': mask_email(cur_em),
        'exact_filtered': has_email_filter,
        'pause': (not is_cp) if has_email_filter else None,
        'active_convs': 0,
        'buckets': list(buckets.values()),
    }
    if official_quota is not None:
        body['official_quota'] = official_quota
    req = urllib.request.Request(
        f'{server}/api/report',
        data=json.dumps(body).encode('utf-8'),
        headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'},
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            res = json.loads(resp.read().decode('utf-8'))
            if not args.upload_only:
                if not has_email_filter:
                    st = '[未设邮箱过滤·全量统计]'
                elif not is_cp:
                    st = '[非拼车号·单步自动豁免]'
                else:
                    st = '[拼车号·单步锁死记账]'
                sync_note = f' | 新补录 {synced_steps} 步' if synced_steps > 0 else ''
                oq_note = ''
                if official_quota and official_quota.get('groups'):
                    pg = next((g for g in official_quota['groups'] if 'gemini' in g['name'].lower()), official_quota['groups'][0])
                    parts = []
                    if pg.get('remaining_5h_pct') is not None:
                        parts.append(f"5h {pg['remaining_5h_pct']}%")
                    if pg.get('remaining_7d_pct') is not None:
                        parts.append(f"周 {pg['remaining_7d_pct']}%")
                    if parts:
                        oq_note = f" | 官方余量: {' / '.join(parts)}"
                print(f"[OK] 同步成功 ({name}) | 当前账号: {mask_email(cur_em) or '未知'} {st}{sync_note}{oq_note} | 已上报 {res.get('upserted')} 块")
    except Exception as exc:
        write_sync_log(f'Upload failed: {exc}')
        if not args.upload_only:
            raise


if __name__ == '__main__':
    main()
