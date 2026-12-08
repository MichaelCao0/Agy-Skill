#!/usr/bin/env python3
"""Cluster Account GPU & Job Dashboard backend (stdlib + kubectl)."""
from __future__ import annotations
import argparse
import concurrent.futures
import csv
import datetime
import gzip
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parent
PROXY_KEYS = {'http_proxy', 'https_proxy', 'HTTP_PROXY', 'HTTPS_PROXY', 'all_proxy', 'ALL_PROXY'}
SAFE_NAME_RE = re.compile(r'^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$')

state = {
    'updated': None,
    'namespace': '',
    'duration': 0.0,
    'poll_mode': 'idle',
    'poll_interval': 60,
    'errors': [],
    'queues': [],
    'pods': [],
    'jobs': [],
    'timeline': [],
    'samples': [],
    'usage_summary': {'today': {'gpu_hours': 0.0, 'avg_util': None, 'by_project': []}, 'week': {'gpu_hours': 0.0, 'avg_util': None, 'by_project': []}},
}
lock = threading.Lock()
history = []   # per-card samples (last 60m)
timeline = []  # aggregated account-level points (last 24h, tiered resolution)
card_idle_since = {}  # key: f"{pod}:{uuid}" -> unix timestamp when util dropped < 15%
last_sample_ts = None
history_db = None
refresh_event = threading.Event()
last_manual_trigger = 0.0
last_client_seen = 0.0
poll_config = {
    'active_interval': 15,
    'idle_interval': 60,
    'idle_after': 120,
}


def clean_env():
    return {k: v for k, v in os.environ.items() if k not in PROXY_KEYS}


def run(args, timeout=25):
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=clean_env())
    if r.returncode:
        raise RuntimeError(r.stderr.strip()[:400] or '命令执行失败')
    return r.stdout


def get_resource(resource, ns):
    out = run(['kubectl', 'get', resource, '-n', ns, '-o', 'json', '--request-timeout=15s'])
    return json.loads(out).get('items', [])


def gpu_count(container):
    r = container.get('resources', {}) or {}
    val = (r.get('requests') or {}).get('nvidia.com/gpu')
    if val is None:
        val = (r.get('limits') or {}).get('nvidia.com/gpu', 0)
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


def quantity(v, memory=False):
    if v is None or v == '':
        return 0.0
    s = str(v).strip()
    factors = {
        'Ki': 2**10, 'Mi': 2**20, 'Gi': 2**30, 'Ti': 2**40, 'Pi': 2**50,
        'K': 1000, 'M': 10**6, 'G': 10**9, 'T': 10**12, 'P': 10**15,
        'm': 0.001, 'k': 1000,
    }
    for suffix, f in factors.items():
        if s.endswith(suffix):
            return float(s[:-len(suffix)]) * f / (2**30 if memory else 1.0)
    return float(s) / (2**30 if memory else 1.0)


def parse_iso(ts):
    if not ts:
        return None
    try:
        return datetime.datetime.fromisoformat(ts.replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None


def pod_diagnostics(p):
    status = p.get('status', {}) or {}
    reason = status.get('reason') or ''
    message = status.get('message') or ''
    restarts = 0
    finished = None

    for cs in status.get('containerStatuses', []) or []:
        restarts += int(cs.get('restartCount', 0) or 0)
        st = cs.get('state', {}) or {}
        if 'waiting' in st:
            w = st['waiting'] or {}
            if w.get('reason'):
                reason = w.get('reason')
                message = w.get('message') or message
        elif 'terminated' in st:
            t = st['terminated'] or {}
            if t.get('finishedAt'):
                finished = t.get('finishedAt')
            if t.get('exitCode', 0) != 0 and t.get('reason'):
                reason = f"{t.get('reason')} (exit {t.get('exitCode')})"
                message = t.get('message') or message

    if not reason and status.get('phase') == 'Pending':
        for cond in status.get('conditions', []) or []:
            if cond.get('type') == 'PodScheduled' and cond.get('status') == 'False':
                reason = cond.get('reason') or 'Unschedulable'
                message = cond.get('message') or message
                break

    return reason, message[:260], restarts, finished


def pod_row(p):
    meta = p.get('metadata', {}) or {}
    spec = p.get('spec', {}) or {}
    status = p.get('status', {}) or {}
    cs = spec.get('containers', []) or []
    owners = meta.get('ownerReferences', []) or []
    job_name = next((o.get('name') for o in owners if o.get('kind') == 'Job'), None)
    name = meta.get('name', '')
    reason, message, restarts, finished = pod_diagnostics(p)
    labels = meta.get('labels', {}) or {}

    return {
        'name': name,
        'uid': meta.get('uid', ''),
        'node': spec.get('nodeName'),
        'ip': status.get('podIP'),
        'phase': status.get('phase', 'Unknown'),
        'job': job_name,
        'is_workspace': bool(not job_name and name.startswith('coder-workspace-')),
        'queue': labels.get('kueue.x-k8s.io/queue-name'),
        'gpu': sum(gpu_count(c) for c in cs),
        'cpu': round(sum(quantity((c.get('resources', {}) or {}).get('requests', {}).get('cpu', 0)) for c in cs), 2),
        'memory': round(sum(quantity((c.get('resources', {}) or {}).get('requests', {}).get('memory', 0), True) for c in cs), 2),
        'containers': [c.get('name', '') for c in cs],
        'created': meta.get('creationTimestamp'),
        'started': status.get('startTime'),
        'finished': finished,
        'restarts': restarts,
        'reason': reason,
        'message': message,
        'cards': [],
        'errors': [],
    }


def _to_float(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _bounded_float(s, lo, hi):
    v = _to_float(s)
    if v is None or v < lo or v > hi:
        return None
    return v


def parse_nvidia_rows(lines):
    parsed = []
    for row in csv.reader(lines):
        row = [v.strip() for v in row]
        if len(row) >= 10:
            # New format: index, uuid, name, util.gpu, util.mem, mem.used, mem.total, temp, power.draw, power.limit
            parsed.append({
                'index': row[0],
                'uuid': row[1],
                'model': row[2],
                'util': _bounded_float(row[3], 0.0, 100.0),
                'mem_util': _bounded_float(row[4], 0.0, 100.0),
                'used': _bounded_float(row[5], 0.0, 1e9),
                'total': _bounded_float(row[6], 0.0, 1e9),
                'temp': _bounded_float(row[7], 0.0, 150.0),
                'power': _bounded_float(row[8], 0.0, 5000.0),
                'power_limit': _bounded_float(row[9], 0.0, 5000.0),
            })
        elif len(row) >= 7:
            # Legacy 7-col format: uuid, name, util.gpu, mem.used, mem.total, temp, power.draw
            parsed.append({
                'index': None,
                'uuid': row[0],
                'model': row[1],
                'util': _bounded_float(row[2], 0.0, 100.0),
                'mem_util': None,
                'used': _bounded_float(row[3], 0.0, 1e9),
                'total': _bounded_float(row[4], 0.0, 1e9),
                'temp': _bounded_float(row[5], 0.0, 150.0),
                'power': _bounded_float(row[6], 0.0, 5000.0),
                'power_limit': None,
            })
    return parsed


def telemetry(p, ns):
    cards = []
    errors = []
    pod_name = p['metadata']['name']
    for c in p['spec']['containers']:
        req_gpus = gpu_count(c)
        if not req_gpus:
            continue
        try:
            cmd = (
                'printf "%s\\n" "$NVIDIA_VISIBLE_DEVICES"; '
                'nvidia-smi --query-gpu=index,uuid,name,utilization.gpu,utilization.memory,'
                'memory.used,memory.total,temperature.gpu,power.draw,power.limit '
                '--format=csv,noheader,nounits'
            )
            output = run(['kubectl', 'exec', '-n', ns, pod_name, '-c', c['name'], '--', 'sh', '-c', cmd], timeout=20)
            lines = [ln for ln in output.splitlines() if ln.strip() != '']
            if not lines:
                raise ValueError('容器未返回 GPU 信息')

            # First line is NVIDIA_VISIBLE_DEVICES (may be empty if original line 0 was blank)
            raw_lines = output.splitlines()
            vis_raw = (raw_lines[0] if raw_lines else '').strip()
            smi_lines = [ln for ln in raw_lines[1:] if ln.strip()]
            all_cards = parse_nvidia_rows(smi_lines)

            tokens = [t.strip() for t in vis_raw.split(',') if t.strip()]
            found = []

            if tokens and all(t.startswith('GPU-') for t in tokens):
                assigned = set(tokens)
                if len(assigned) != req_gpus:
                    raise ValueError(f'分配 UUID 数量({len(assigned)})与申请卡数({req_gpus})不一致')
                found = [x for x in all_cards if x['uuid'] in assigned]
                if {x['uuid'] for x in found} != assigned:
                    raise ValueError('GPU 查询结果与分配 UUID 不一致')
            elif tokens and all(t.isdigit() for t in tokens):
                if len(set(tokens)) != req_gpus:
                    raise ValueError(f'分配索引数量({len(set(tokens))})与申请卡数({req_gpus})不一致')
                idx_set = set(tokens)
                by_idx = [x for x in all_cards if x.get('index') in idx_set]
                if len(by_idx) == req_gpus:
                    found = by_idx
                elif len(all_cards) == req_gpus:
                    # Container cgroup already remapped visible GPUs to 0..req_gpus-1
                    found = all_cards
                else:
                    raise ValueError('无法按设备索引核验分配的 GPU')
            else:
                # NVIDIA_VISIBLE_DEVICES is empty / all / void:
                # Only trust nvidia-smi when container device isolation exposes exact req_gpus count.
                if len(all_cards) == req_gpus and all(x['uuid'].startswith('GPU-') for x in all_cards):
                    found = all_cards
                else:
                    raise ValueError('无法核验分配 UUID，未采集设备数据')

            cards.extend(found)
        except Exception as e:
            errors.append(str(e))
    return cards, errors


ANSI_RE = re.compile(r'\x1b\[[0-9;]*[mGKHF]')
PROJECTS_ROOT = pathlib.Path.home() / 'projects'
_SCRIPT_PROJECT_CACHE: dict[str, tuple[str | None, str | None]] = {}
_JOB_CM_CACHE: dict[str, dict] = {}
_POD_PROGRESS_CACHE: dict[str, tuple[float, str | None]] = {}


def _infer_project_from_path(raw: str) -> tuple[str | None, str | None]:
    raw = (raw or '').strip()
    if not raw:
        return None, None
    prefix = str(PROJECTS_ROOT) + '/'
    if raw.startswith(prefix):
        rel = raw[len(prefix):]
        parts = [p for p in rel.split('/') if p]
        if parts:
            return parts[0], '/'.join(parts[1:]) or parts[0]
    parts = [p for p in raw.strip('/').split('/') if p]
    if raw.startswith('/data/') and len(parts) >= 3:
        # /data/<user>/<project>/...
        return parts[2], '/'.join(parts[3:]) or pathlib.Path(raw).name
    if raw.startswith('/home/') and len(parts) >= 3:
        # /home/<user>/<project>/...
        return parts[2], '/'.join(parts[3:]) or pathlib.Path(raw).name
    return None, None


def resolve_job_project(script: str | None) -> tuple[str | None, str | None]:
    """Infer (project_name, short_script) from kjobctl.x-k8s.io/script annotation."""
    raw = (script or '').strip()
    if not raw:
        return None, None
    cached = _SCRIPT_PROJECT_CACHE.get(raw)
    if cached is not None:
        return cached

    proj, short = _infer_project_from_path(raw)
    if proj is None and not raw.startswith('/'):
        short = raw
        try:
            if PROJECTS_ROOT.is_dir():
                for child in PROJECTS_ROOT.iterdir():
                    if child.is_dir() and (child / raw).exists():
                        proj = child.name
                        break
        except OSError:
            pass
    elif short is None:
        short = pathlib.Path(raw).name

    res = (proj, short)
    _SCRIPT_PROJECT_CACHE[raw] = res
    return res


def parse_script_metadata(cm_data: dict | None, annotations: dict | None = None, pod_env: dict | None = None) -> dict:
    """Extract sbatch job name, AGY session attribution, task summary, and fallback project from ConfigMap/annotations/env."""
    cm_data = cm_data or {}
    annotations = annotations or {}
    pod_env = pod_env or {}

    sbatch_name = None
    session_id = (annotations.get('agy.dev/session-id') or pod_env.get('AGY_SESSION_ID') or '').strip() or None
    session_title = (annotations.get('agy.dev/session-title') or pod_env.get('AGY_SESSION_TITLE') or '').strip() or None
    task_desc = (annotations.get('agy.dev/task') or pod_env.get('AGY_TASK') or '').strip() or None
    fallback_project = None

    for key in ('entrypoint.sh', 'script'):
        body = cm_data.get(key) or ''
        for ln in body.splitlines():
            s = ln.strip()
            if not sbatch_name:
                if s.startswith('SBATCH_JOB_NAME='):
                    sbatch_name = s.split('=', 1)[1].strip().strip('"\'') or None
                elif s.startswith('#SBATCH') and '--job-name=' in s:
                    sbatch_name = s.split('--job-name=', 1)[1].split()[0].strip().strip('"\'') or None

    script_body = cm_data.get('script') or ''
    banner_hint = None
    cmd_hint = None
    skip_prefixes = (
        '#!/', '#SBATCH', 'set ', 'export ', 'unset ', 'mkdir ', 'cd ',
        'if ', 'elif ', 'else', 'fi', 'for ', 'done', 'echo ', 'nvidia-smi',
        'REPO_', 'PROJ_', 'ROOT_', 'PYTHONPATH=', 'CUDA_VISIBLE_DEVICES=',
    )
    for ln in script_body.splitlines():
        s = ln.strip()
        if not s:
            continue
        if s.startswith('#'):
            if s.startswith('#SBATCH') and not fallback_project:
                for flag in ('--output=', '--error=', '--chdir='):
                    if flag in s:
                        val = s.split(flag, 1)[1].split()[0].strip().strip('"\'')
                        proj, _ = _infer_project_from_path(val)
                        if proj:
                            fallback_project = proj
                            break
            comment = s.lstrip('#').strip()
            upper = comment.upper()
            if upper.startswith('AGY_SESSION:'):
                val = comment.split(':', 1)[1].strip()
                if '|' in val:
                    left, right = [x.strip() for x in val.split('|', 1)]
                    session_id = session_id or (left or None)
                    session_title = session_title or (right or None)
                elif val:
                    session_title = session_title or val
            elif upper.startswith('AGY_SESSION_ID:'):
                session_id = session_id or (comment.split(':', 1)[1].strip() or None)
            elif upper.startswith('AGY_SESSION_TITLE:'):
                session_title = session_title or (comment.split(':', 1)[1].strip() or None)
            elif upper.startswith(('AGY_TASK:', 'TASK_DESC:', 'TASK:', 'DESCRIPTION:')):
                task_desc = task_desc or (comment.split(':', 1)[1].strip() or None)
            continue

        if s.startswith('export '):
            kv = s[7:].strip()
            if kv.startswith('AGY_SESSION_ID='):
                session_id = session_id or kv.split('=', 1)[1].strip().strip('"\'') or None
            elif kv.startswith('AGY_SESSION_TITLE='):
                session_title = session_title or kv.split('=', 1)[1].strip().strip('"\'') or None
            elif kv.startswith('AGY_TASK='):
                task_desc = task_desc or kv.split('=', 1)[1].strip().strip('"\'') or None
            continue

        if s.startswith('cd ') and not fallback_project:
            cd_path = s[3:].strip().split('&&')[0].strip().strip('"\'')
            proj, _ = _infer_project_from_path(cd_path)
            fallback_project = proj or fallback_project
            continue

        if s.startswith('echo ') and not banner_hint:
            msg = s[5:].strip().strip('"\'')
            cleaned = msg.strip('= -').strip()
            if cleaned and '$' not in cleaned and len(cleaned) >= 4:
                banner_hint = cleaned[:140]
            continue

        if not cmd_hint and not s.startswith(skip_prefixes):
            cmd_hint = s[:140]
            if not fallback_project:
                env_markers = ('/bin/', '/env/', '/.venv/', '/.pixi/', '/conda/', '/miniconda', '/mambaforge')
                tokens = [tok.strip('"\'') for tok in s.split() if tok.strip('"\'').startswith(('/data/', '/home/'))]
                # Prefer actual target scripts over shared Python/env interpreter binaries
                ordered = sorted(
                    tokens,
                    key=lambda t: (
                        any(m in t for m in env_markers),
                        not t.endswith(('.py', '.sh', '.sbatch')),
                    ),
                )
                for tok in ordered:
                    proj, _ = _infer_project_from_path(tok)
                    if proj:
                        fallback_project = proj
                        break

    if not task_desc:
        task_desc = banner_hint or cmd_hint

    return {
        'sbatch_name': sbatch_name,
        'session_id': session_id,
        'session_title': session_title,
        'task_desc': task_desc,
        'fallback_project': fallback_project,
    }


def summarize_pod_log(raw_log: str) -> str | None:
    """Return the latest meaningful single-line progress string from pod logs."""
    noise = (
        'Defaulted container',
        'UserWarning:',
        'warnings.warn(',
        'use_cache=True',
        'composite_controller_factory.py',
    )
    lines = []
    for ln in (raw_log or '').splitlines():
        clean = ANSI_RE.sub('', ln).strip()
        if not clean or any(n in clean for n in noise):
            continue
        lines.append(clean)
    if not lines:
        return None
    last = lines[-1]
    return last[:137] + '...' if len(last) > 140 else last


def fetch_pod_progress(pod_name: str, ns: str, now: float | None = None) -> str | None:
    """Fetch throttled (10s) latest progress line for a running pod."""
    now = time.time() if now is None else now
    cached = _POD_PROGRESS_CACHE.get(pod_name)
    if cached is not None and now - cached[0] < 10.0:
        return cached[1]
    try:
        raw = run(['kubectl', 'logs', '-n', ns, pod_name, '--tail=12', '--request-timeout=5s'], timeout=8)
        summary = summarize_pod_log(raw)
    except Exception:
        summary = cached[1] if cached is not None else None
    _POD_PROGRESS_CACHE[pod_name] = (now, summary)
    if len(_POD_PROGRESS_CACHE) > 300:
        cutoff = now - 600.0
        for k in [k for k, (ts, _) in _POD_PROGRESS_CACHE.items() if ts < cutoff]:
            _POD_PROGRESS_CACHE.pop(k, None)
    return summary


def parse_job(j, cm_data=None, pod_env=None):
    meta = j.get('metadata', {}) or {}
    spec = j.get('spec', {}) or {}
    s = j.get('status', {}) or {}
    labels = meta.get('labels', {}) or {}
    annotations = meta.get('annotations', {}) or {}
    cond = {x['type'] for x in s.get('conditions', []) or [] if x.get('status') == 'True'}
    if 'Failed' in cond:
        status = '失败'
    elif 'Complete' in cond:
        status = '完成'
    elif s.get('active'):
        status = '运行'
    elif spec.get('suspend'):
        status = '暂停'
    else:
        status = '等待'

    start_ts = parse_iso(s.get('startTime'))
    end_ts = parse_iso(s.get('completionTime'))
    duration_sec = None
    if start_ts is not None:
        duration_sec = max(0, int((end_ts or time.time()) - start_ts))

    script_raw = annotations.get('kjobctl.x-k8s.io/script') or ''
    project, script_short = resolve_job_project(script_raw)
    extra = parse_script_metadata(cm_data, annotations=annotations, pod_env=pod_env)
    if not project and extra.get('fallback_project'):
        project = extra['fallback_project']

    pod_spec = ((spec.get('template') or {}).get('spec') or {})
    per_pod_gpus = sum(gpu_count(c) for c in pod_spec.get('containers', []) or [])
    parallelism = max(1, int(spec.get('parallelism') or 1))
    requested_gpus = per_pod_gpus * parallelism

    return {
        'name': meta.get('name', ''),
        'status': status,
        'project': project,
        'script': script_short,
        'script_raw': script_raw or None,
        'sbatch_name': extra.get('sbatch_name'),
        'session_id': extra.get('session_id'),
        'session_title': extra.get('session_title'),
        'task_desc': extra.get('task_desc'),
        'progress': None,
        'created': meta.get('creationTimestamp'),
        'started': s.get('startTime'),
        'completed': s.get('completionTime'),
        'duration_sec': duration_sec,
        'active': int(s.get('active') or 0),
        'succeeded': int(s.get('succeeded') or 0),
        'failed': int(s.get('failed') or 0),
        'completions': spec.get('completions', 1),
        'parallelism': parallelism,
        'requested_gpus': requested_gpus,
        'queue': labels.get('kueue.x-k8s.io/queue-name'),
        'priority_class': pod_spec.get('priorityClassName') or labels.get('kueue.x-k8s.io/priority-class'),
        'mode': labels.get('kjobctl.x-k8s.io/mode'),
    }


def parse_queue(q):
    meta = q.get('metadata', {}) or {}
    spec = q.get('spec', {}) or {}
    st = q.get('status', {}) or {}
    conds = st.get('conditions', []) or []
    active = any(c.get('type') == 'Active' and c.get('status') == 'True' for c in conds)
    flavors = []
    for f in st.get('flavorsUsage', []) or []:
        res_map = {r['name']: r.get('total', '0') for r in f.get('resources', []) or []}
        flavors.append({
            'name': f.get('name', ''),
            'gpu': int(quantity(res_map.get('nvidia.com/gpu', 0))),
            'cpu': round(quantity(res_map.get('cpu', 0)), 1),
            'memory': round(quantity(res_map.get('memory', 0), True), 1),
        })
    return {
        'name': meta.get('name', ''),
        'cluster_queue': spec.get('clusterQueue', ''),
        'active': active,
        'admitted': int(st.get('admittedWorkloads') or 0),
        'pending': int(st.get('pendingWorkloads') or 0),
        'reserving': int(st.get('reservingWorkloads') or 0),
        'flavors': flavors,
    }


IDLE_UTIL_THRESHOLD = 15.0


class HistoryDB:
    """Lightweight SQLite persistence for 24h timeline & 7d per-project GPU-hours."""

    def __init__(self, path: pathlib.Path):
        self.path = pathlib.Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._last_prune = 0.0
        self._init_schema()

    def _connect(self):
        conn = sqlite3.connect(str(self.path), timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self):
        with self._lock, self._connect() as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('''
                CREATE TABLE IF NOT EXISTS timeline_points (
                    t REAL PRIMARY KEY,
                    avg_util REAL,
                    mem_pct REAL,
                    mem_used_gb REAL,
                    mem_total_gb REAL,
                    power_pct REAL,
                    avg_power_w REAL,
                    idle_cards INTEGER,
                    gpus INTEGER,
                    sampled INTEGER
                )
            ''')
            conn.execute('''
                CREATE TABLE IF NOT EXISTS project_usage (
                    t REAL NOT NULL,
                    project TEXT NOT NULL,
                    gpus INTEGER NOT NULL,
                    avg_util REAL,
                    idle_cards INTEGER NOT NULL,
                    dt_sec REAL NOT NULL
                )
            ''')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_project_usage_t ON project_usage(t)')

    def record(self, point: dict, proj_rows: list[tuple[str, int, float | None, int]], dt_sec: float):
        now = point['t']
        with self._lock, self._connect() as conn:
            conn.execute(
                '''INSERT OR REPLACE INTO timeline_points
                   (t, avg_util, mem_pct, mem_used_gb, mem_total_gb, power_pct, avg_power_w, idle_cards, gpus, sampled)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (
                    point['t'], point['avg_util'], point['mem_pct'], point['mem_used_gb'],
                    point['mem_total_gb'], point['power_pct'], point['avg_power_w'],
                    point['idle_cards'], point['gpus'], point['sampled'],
                ),
            )
            if dt_sec > 0 and proj_rows:
                conn.executemany(
                    'INSERT INTO project_usage (t, project, gpus, avg_util, idle_cards, dt_sec) VALUES (?, ?, ?, ?, ?, ?)',
                    [(now, proj, gpus, avg_u, idle_c, dt_sec) for proj, gpus, avg_u, idle_c in proj_rows],
                )
            if now - self._last_prune > 1800:
                self._last_prune = now
                conn.execute('DELETE FROM timeline_points WHERE t < ?', (now - 86400 * 2,))
                conn.execute('DELETE FROM project_usage WHERE t < ?', (now - 86400 * 8,))

    def load_timeline(self, now: float | None = None) -> list[dict]:
        now = time.time() if now is None else now
        since_24h = now - 86400
        since_1h = now - 3600
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                '''SELECT t, avg_util, mem_pct, mem_used_gb, mem_total_gb,
                          power_pct, avg_power_w, idle_cards, gpus, sampled
                   FROM timeline_points WHERE t >= ? ORDER BY t ASC''',
                (since_24h,),
            ).fetchall()

        # Keep full resolution for last 1h; bucket 1h..24h into 120s averages to keep payload fast
        buckets: dict[int, list[sqlite3.Row]] = {}
        recent: list[dict] = []
        for r in rows:
            if r['t'] >= since_1h:
                recent.append(dict(r))
            else:
                b = int(r['t'] // 120)
                buckets.setdefault(b, []).append(r)

        def _avg(vals):
            v = [x for x in vals if x is not None]
            return round(sum(v) / len(v), 1) if v else None

        older = []
        for b in sorted(buckets):
            grp = buckets[b]
            last = grp[-1]
            older.append({
                't': round(sum(x['t'] for x in grp) / len(grp), 1),
                'avg_util': _avg([x['avg_util'] for x in grp]),
                'mem_pct': _avg([x['mem_pct'] for x in grp]),
                'mem_used_gb': _avg([x['mem_used_gb'] for x in grp]),
                'mem_total_gb': _avg([x['mem_total_gb'] for x in grp]),
                'power_pct': _avg([x['power_pct'] for x in grp]),
                'avg_power_w': _avg([x['avg_power_w'] for x in grp]),
                'idle_cards': int(round(sum(x['idle_cards'] or 0 for x in grp) / len(grp))),
                'gpus': int(round(sum(x['gpus'] or 0 for x in grp) / len(grp))),
                'sampled': int(round(sum(x['sampled'] or 0 for x in grp) / len(grp))),
            })
        return older + recent

    def _agg_window(self, conn, since_ts: float) -> dict:
        rows = conn.execute(
            '''SELECT project,
                      SUM(gpus * dt_sec) / 3600.0 AS gpu_hours,
                      SUM(CASE WHEN avg_util IS NOT NULL THEN avg_util * gpus * dt_sec ELSE 0 END) AS util_num,
                      SUM(CASE WHEN avg_util IS NOT NULL THEN gpus * dt_sec ELSE 0 END) AS util_den
               FROM project_usage
               WHERE t >= ?
               GROUP BY project
               ORDER BY gpu_hours DESC''',
            (since_ts,),
        ).fetchall()
        by_project = []
        tot_gh = 0.0
        tot_un = 0.0
        tot_ud = 0.0
        for r in rows:
            gh = float(r['gpu_hours'] or 0.0)
            un = float(r['util_num'] or 0.0)
            ud = float(r['util_den'] or 0.0)
            tot_gh += gh
            tot_un += un
            tot_ud += ud
            by_project.append({
                'project': r['project'],
                'gpu_hours': round(gh, 2),
                'avg_util': round(un / ud, 1) if ud > 0 else None,
            })
        return {
            'gpu_hours': round(tot_gh, 2),
            'avg_util': round(tot_un / tot_ud, 1) if tot_ud > 0 else None,
            'by_project': by_project,
        }

    def usage_summary(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        dt_now = datetime.datetime.fromtimestamp(now)
        today_start = dt_now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        week_start = now - 86400 * 7
        with self._lock, self._connect() as conn:
            return {
                'today': self._agg_window(conn, today_start),
                'week': self._agg_window(conn, week_start),
            }


def update_idle_tracking(rows, now):
    """Track continuous low-utilization duration (<15%) per Running GPU card and pod."""
    active_keys = set()
    for r in rows:
        if r.get('phase') != 'Running' or not r.get('gpu'):
            r['max_idle_sec'] = 0
            r['idle_cards'] = 0
            continue
        max_idle = 0
        idle_cnt = 0
        pname = r.get('name', '')
        for c in r.get('cards') or []:
            ckey = f"{pname}:{c.get('uuid') or c.get('index', '?')}"
            active_keys.add(ckey)
            util = c.get('util')
            if util is not None and util < IDLE_UTIL_THRESHOLD:
                since = card_idle_since.setdefault(ckey, now)
                dur = max(0, int(now - since))
                c['idle_sec'] = dur
                if dur > max_idle:
                    max_idle = dur
                idle_cnt += 1
            elif util is not None:
                card_idle_since.pop(ckey, None)
                c['idle_sec'] = 0
            else:
                c['idle_sec'] = None
        r['max_idle_sec'] = max_idle
        r['idle_cards'] = idle_cnt
    for stale_key in list(card_idle_since):
        if stale_key not in active_keys:
            card_idle_since.pop(stale_key, None)


def collect_once(ns, poll_mode='active', poll_interval=15):
    global state, history, timeline, last_sample_ts
    started = time.time()
    try:
        pods = get_resource('pods', ns)
        rows = [pod_row(p) for p in pods]
        errors = []

        pod_env_by_job: dict[str, dict] = {}
        for p in pods:
            owners = (p.get('metadata', {}) or {}).get('ownerReferences', []) or []
            jname = next((o.get('name') for o in owners if o.get('kind') == 'Job'), None)
            if not jname:
                continue
            env_map = pod_env_by_job.setdefault(jname, {})
            for c in (p.get('spec', {}) or {}).get('containers', []) or []:
                for e in c.get('env', []) or []:
                    k = e.get('name')
                    v = e.get('value')
                    if k in ('AGY_SESSION_ID', 'AGY_SESSION_TITLE', 'AGY_TASK') and v:
                        env_map.setdefault(k, v)

        try:
            raw_jobs = get_resource('jobs', ns)
            uncached_names = [
                (j.get('metadata', {}) or {}).get('name', '')
                for j in raw_jobs
                if (j.get('metadata', {}) or {}).get('name', '') not in _JOB_CM_CACHE
            ]
            if uncached_names:
                try:
                    for cm in get_resource('configmaps', ns):
                        cm_name = (cm.get('metadata', {}) or {}).get('name', '')
                        if cm_name:
                            _JOB_CM_CACHE[cm_name] = cm.get('data') or {}
                    if len(_JOB_CM_CACHE) > 500:
                        for k in list(_JOB_CM_CACHE)[:len(_JOB_CM_CACHE) - 400]:
                            _JOB_CM_CACHE.pop(k, None)
                except Exception:
                    pass
            jobs = [
                parse_job(
                    j,
                    cm_data=_JOB_CM_CACHE.get((j.get('metadata', {}) or {}).get('name', '')),
                    pod_env=pod_env_by_job.get((j.get('metadata', {}) or {}).get('name', '')),
                )
                for j in raw_jobs
            ]
        except Exception as e:
            jobs = []
            errors.append('Job 查询失败：' + str(e))

        job_meta_by_name = {j['name']: j for j in jobs}
        for r in rows:
            jm = job_meta_by_name.get(r.get('job') or '')
            r['project'] = jm.get('project') if jm else None
            r['script'] = jm.get('script') if jm else None
            r['sbatch_name'] = jm.get('sbatch_name') if jm else None
            r['session_id'] = jm.get('session_id') if jm else None
            r['session_title'] = jm.get('session_title') if jm else None
            r['task_desc'] = jm.get('task_desc') if jm else None

        try:
            queues = [parse_queue(q) for q in get_resource('localqueues', ns)]
        except Exception:
            queues = []

        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            tasks = [
                (
                    r,
                    pool.submit(telemetry, p, ns),
                    pool.submit(fetch_pod_progress, r['name'], ns, started) if r.get('job') else None,
                )
                for p, r in zip(pods, rows)
                if r['phase'] == 'Running' and r['gpu']
            ]
            for r, fut, prog_fut in tasks:
                r['cards'], r['errors'] = fut.result()
                if prog_fut is not None:
                    prog = prog_fut.result()
                    r['progress'] = prog
                    jm = job_meta_by_name.get(r.get('job') or '')
                    if jm is not None and prog and not jm.get('progress'):
                        jm['progress'] = prog

        now = time.time()
        update_idle_tracking(rows, now)
        unique = {c['uuid']: c for r in rows for c in r['cards'] if c.get('uuid')}

        # Keep 60 min of per-card samples in memory
        cutoff = now - 3600
        history = [x for x in history if x['t'] > cutoff]
        for c in unique.values():
            if c['util'] is not None:
                history.append({'t': now, 'uuid': c['uuid'], 'util': c['util']})

        running_gpus = sum(r['gpu'] for r in rows if r['phase'] == 'Running')
        valid_utils = [c['util'] for c in unique.values() if c['util'] is not None]
        mem_used = sum(c['used'] for c in unique.values() if c.get('used') is not None)
        mem_total = sum(c['total'] for c in unique.values() if c.get('total') is not None)
        pwr_pairs = [
            (c['power'], c['power_limit'])
            for c in unique.values()
            if c.get('power') is not None and c.get('power_limit')
        ]
        pwr_pct = (
            round(sum(p for p, _ in pwr_pairs) / sum(l for _, l in pwr_pairs) * 100, 1)
            if pwr_pairs else None
        )
        avg_pwr = round(sum(p for p, _ in pwr_pairs) / len(pwr_pairs), 0) if pwr_pairs else None
        idle_cards = sum(1 for u in valid_utils if u < IDLE_UTIL_THRESHOLD)

        point = {
            't': round(now, 1),
            'avg_util': round(sum(valid_utils) / len(valid_utils), 1) if valid_utils else None,
            'mem_pct': round((mem_used / mem_total) * 100, 1) if mem_total > 0 else None,
            'mem_used_gb': round(mem_used / 1024.0, 1) if mem_total > 0 else None,
            'mem_total_gb': round(mem_total / 1024.0, 1) if mem_total > 0 else None,
            'power_pct': pwr_pct,
            'avg_power_w': avg_pwr,
            'idle_cards': idle_cards,
            'gpus': running_gpus,
            'sampled': len(valid_utils),
        }

        # Aggregate per-project running GPU snapshot for persistent GPU-hours
        proj_acc: dict[str, dict] = {}
        for r in rows:
            if r['phase'] != 'Running' or not r['gpu']:
                continue
            pname = r.get('project') or '未归类'
            bucket = proj_acc.setdefault(pname, {'gpus': 0, 'utils': [], 'idle': 0})
            bucket['gpus'] += r['gpu']
            for c in r.get('cards') or []:
                if c.get('util') is not None:
                    bucket['utils'].append(c['util'])
                    if c['util'] < IDLE_UTIL_THRESHOLD:
                        bucket['idle'] += 1
        proj_rows = [
            (
                pname,
                b['gpus'],
                round(sum(b['utils']) / len(b['utils']), 1) if b['utils'] else None,
                b['idle'],
            )
            for pname, b in proj_acc.items()
        ]

        dt_sec = 0.0 if last_sample_ts is None else min(max(now - last_sample_ts, 0.0), 120.0)
        last_sample_ts = now

        usage_summary = state.get('usage_summary')
        if history_db is not None:
            try:
                history_db.record(point, proj_rows, dt_sec)
                timeline = history_db.load_timeline(now)
                usage_summary = history_db.usage_summary(now)
            except Exception as db_err:
                errors.append(f'历史落盘异常：{db_err}')
                timeline = [x for x in timeline if x['t'] > now - 86400]
                timeline.append(point)
        else:
            timeline = [x for x in timeline if x['t'] > now - 86400]
            timeline.append(point)

        with lock:
            state = {
                'updated': now,
                'namespace': ns,
                'duration': round(now - started, 1),
                'poll_mode': poll_mode,
                'poll_interval': poll_interval,
                'errors': errors,
                'queues': queues,
                'pods': rows,
                'jobs': jobs,
                'timeline': timeline.copy(),
                'samples': [],
                'usage_summary': usage_summary,
            }
    except Exception as e:
        with lock:
            state = {**state, 'errors': ['集群查询失败：' + str(e)]}


def current_poll_mode(now=None, active_interval=None, idle_interval=None, idle_after=None):
    now = time.time() if now is None else now
    active_interval = poll_config['active_interval'] if active_interval is None else active_interval
    idle_interval = poll_config['idle_interval'] if idle_interval is None else idle_interval
    idle_after = poll_config['idle_after'] if idle_after is None else idle_after
    if last_client_seen > 0 and (now - last_client_seen) <= idle_after:
        return 'active', active_interval
    return 'idle', idle_interval


def mark_client_seen(now=None):
    global last_client_seen, last_manual_trigger
    now = time.time() if now is None else now
    idle_after = poll_config['idle_after']
    active_interval = poll_config['active_interval']
    was_idle = last_client_seen <= 0 or (now - last_client_seen) > idle_after
    last_client_seen = now
    if was_idle and (now - last_manual_trigger) > 3.0:
        with lock:
            updated = state.get('updated') or 0
        if (now - updated) >= active_interval:
            last_manual_trigger = now
            refresh_event.set()
            return True
    return False


def collect_loop(ns, active_interval=15, idle_interval=60, idle_after=120):
    while True:
        t0 = time.time()
        mode, interval = current_poll_mode(t0, active_interval, idle_interval, idle_after)
        collect_once(ns, poll_mode=mode, poll_interval=interval)
        _, next_interval = current_poll_mode(time.time(), active_interval, idle_interval, idle_after)
        wait_s = max(1.0, next_interval - (time.time() - t0))
        refresh_event.wait(timeout=wait_s)
        refresh_event.clear()


def stop_job(ns, job):
    if not job or not SAFE_NAME_RE.match(job):
        raise ValueError('无效的 Job 名称')
    if job.startswith('coder-workspace-'):
        raise ValueError('禁止通过看板停止 Coder 开发工作区')
    cmd = ['kubectl', 'delete', 'job', job, '-n', ns, '--request-timeout=15s']
    out = run(cmd, timeout=20).strip()
    print(f"[{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] stop_job ns={ns} job={job} -> {out}", flush=True)
    return out


def fetch_pod_logs(ns, pod, container='', tail=120):
    if not pod or not SAFE_NAME_RE.match(pod):
        raise ValueError('无效的 Pod 名称')
    if container and not SAFE_NAME_RE.match(container):
        raise ValueError('无效的容器名称')
    tail = max(10, min(500, int(tail)))
    cmd = ['kubectl', 'logs', '-n', ns, pod, f'--tail={tail}', '--timestamps=true', '--request-timeout=10s']
    if container:
        cmd.extend(['-c', container])
    return run(cmd, timeout=15)


def detect_namespace():
    ns = (os.environ.get('KUBE_USER_NAMESPACE') or '').strip()
    if ns:
        return ns
    try:
        out = run(['kubectl', 'config', 'view', '--minify', '--output', 'jsonpath={..namespace}'], timeout=5).strip()
        if out:
            return out
    except Exception:
        pass
    return 'default'


class Handler(BaseHTTPRequestHandler):
    namespace = 'default'
    path_token = ''

    def _is_direct_local(self):
        if self.headers.get('CF-Connecting-IP') or self.headers.get('X-Forwarded-For'):
            return False
        host = (self.headers.get('Host') or '').split(':', 1)[0].lower()
        return host in ('127.0.0.1', 'localhost', '::1', '')

    def _resolve_path(self, raw_path):
        token = self.path_token
        if not token:
            return 'ok', raw_path
        prefix = f'/d/{token}'
        if raw_path == prefix:
            return 'redirect', prefix + '/'
        if raw_path.startswith(prefix + '/'):
            return 'ok', raw_path[len(prefix):]
        if self._is_direct_local():
            return 'ok', raw_path
        return 'deny', ''

    def _send(self, code, body, mime):
        use_gzip = len(body) > 1024 and 'gzip' in (self.headers.get('Accept-Encoding') or '')
        if use_gzip:
            body = gzip.compress(body, compresslevel=5)
        self.send_response(code)
        self.send_header('Content-Type', mime)
        if use_gzip:
            self.send_header('Content-Encoding', 'gzip')
            self.send_header('Vary', 'Accept-Encoding')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        global last_manual_trigger, last_client_seen
        parsed = urllib.parse.urlparse(self.path)
        action, path = self._resolve_path(parsed.path)
        if action != 'ok':
            self.send_error(404)
            return
        if path == '/api/refresh':
            now = time.time()
            last_client_seen = now
            if now - last_manual_trigger > 3.0:
                last_manual_trigger = now
                refresh_event.set()
            body = json.dumps({'ok': True}).encode()
            self._send(200, body, 'application/json; charset=utf-8')
            return
        if path == '/api/stop':
            try:
                length = int(self.headers.get('Content-Length') or '0')
                if length <= 0 or length > 4096:
                    raise ValueError('请求体无效')
                payload = json.loads(self.rfile.read(length).decode('utf-8'))
                job = str((payload or {}).get('job') or '').strip()
                out = stop_job(self.namespace, job)
                last_client_seen = time.time()
                last_manual_trigger = 0.0
                refresh_event.set()
                body = json.dumps({'ok': True, 'job': job, 'output': out}, ensure_ascii=False).encode()
                self._send(200, body, 'application/json; charset=utf-8')
            except Exception as e:
                body = json.dumps({'ok': False, 'error': str(e)}, ensure_ascii=False).encode()
                self._send(400, body, 'application/json; charset=utf-8')
            return
        self.send_error(404)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        action, path = self._resolve_path(parsed.path)
        if action == 'redirect':
            self.send_response(302)
            self.send_header('Location', path)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if action != 'ok':
            self.send_error(404)
            return
        if path == '/api/status':
            mark_client_seen()
            with lock:
                body = json.dumps(state, ensure_ascii=False).encode()
            self._send(200, body, 'application/json; charset=utf-8')
            return

        if path == '/api/logs':
            qs = urllib.parse.parse_qs(parsed.query)
            pod = (qs.get('pod') or [''])[0]
            container = (qs.get('container') or [''])[0]
            tail = (qs.get('tail') or ['120'])[0]
            try:
                text = fetch_pod_logs(self.namespace, pod, container, tail)
                body = json.dumps({'pod': pod, 'container': container, 'logs': text}, ensure_ascii=False).encode()
                self._send(200, body, 'application/json; charset=utf-8')
            except Exception as e:
                body = json.dumps({'error': str(e)}, ensure_ascii=False).encode()
                self._send(400, body, 'application/json; charset=utf-8')
            return

        if path in ('/', '/app.js', '/style.css'):
            if path == '/':
                mark_client_seen()
            fname = 'index.html' if path == '/' else path[1:]
            file = ROOT / 'static' / fname
            if not file.exists():
                self.send_error(404)
                return
            body = file.read_bytes()
            mime = {
                '.html': 'text/html; charset=utf-8',
                '.js': 'text/javascript; charset=utf-8',
                '.css': 'text/css; charset=utf-8',
            }[file.suffix]
            self._send(200, body, mime)
            return

        self.send_error(404)

    def log_message(self, *args):
        pass


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', type=int, default=8877)
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--namespace', default=detect_namespace())
    ap.add_argument('--interval', type=int, default=15, help='Active polling interval in seconds')
    ap.add_argument('--idle-interval', type=int, default=60, help='Idle polling interval in seconds when no viewer')
    ap.add_argument('--idle-after', type=int, default=120, help='Seconds without client requests before entering idle mode')
    ap.add_argument('--path-token', default=os.environ.get('CLUSTER_DASHBOARD_PATH_TOKEN', ''), help='Optional hidden URL path prefix /d/<token>/ for public proxy access')
    ap.add_argument('--db-path', default=os.environ.get('CLUSTER_DASHBOARD_DB', str(ROOT / 'var' / 'history.db')), help='SQLite history DB path')
    args = ap.parse_args()

    poll_config['active_interval'] = max(2, args.interval)
    poll_config['idle_interval'] = max(poll_config['active_interval'], args.idle_interval)
    poll_config['idle_after'] = max(30, args.idle_after)

    if args.db_path:
        history_db = HistoryDB(pathlib.Path(args.db_path))
        try:
            timeline = history_db.load_timeline()
            state['timeline'] = timeline.copy()
            state['usage_summary'] = history_db.usage_summary()
            print(f"[history-db] loaded {len(timeline)} timeline points from {args.db_path}", flush=True)
        except Exception as e:
            print(f"[history-db] init warning: {e}", flush=True)

    Handler.namespace = args.namespace
    Handler.path_token = (args.path_token or '').strip().strip('/')
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    threading.Thread(
        target=collect_loop,
        args=(
            args.namespace,
            poll_config['active_interval'],
            poll_config['idle_interval'],
            poll_config['idle_after'],
        ),
        daemon=True,
    ).start()
    print(
        f"Cluster dashboard: http://{args.host}:{args.port} "
        f"(ns={args.namespace}, interval={poll_config['active_interval']}s/"
        f"{poll_config['idle_interval']}s, idle_after={poll_config['idle_after']}s)",
        flush=True,
    )
    server.serve_forever()
