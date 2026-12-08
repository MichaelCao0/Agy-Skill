'use strict';

let data = null;
let busy = false;
let currentMode = 'active';
let selectedProject = null;
let chartWindowSec = 900;
let activeLogTarget = null;

const IDLE_WARN_SEC = 600; // 10 minutes continuous <15% triggers orange warning badge
const projKey = (p) => (p && String(p).trim()) || '未归类';
const fmtIdleShort = (sec) => {
  if (!sec || sec < 60) return '';
  const m = Math.floor(sec / 60);
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  return `${h}h${m % 60 ? `${m % 60}m` : ''}`;
};
const fmtIdleTag = (sec) => {
  if (!sec || sec < 60) return '';
  const txt = fmtIdleShort(sec);
  if (sec >= IDLE_WARN_SEC) {
    return `<span class="idle-warn-tag" title="单卡连续低于 15% 利用率已持续 ${fmtDuration(sec)}">空跑 ${txt}</span>`;
  }
  return `<span class="idle-soft-tag" title="当前低载持续 ${fmtDuration(sec)}">低载 ${txt}</span>`;
};

const $ = (id) => document.getElementById(id);

const esc = (s) =>
  String(s ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  }[c]));

const fmtNum = (n, decimals = 0, suffix = '') =>
  n == null || Number.isNaN(Number(n)) ? '—' : Number(n).toFixed(decimals) + suffix;

const fmtDuration = (sec) => {
  if (sec == null) return '—';
  const s = Math.max(0, Math.floor(sec));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h}h ${m % 60}m`;
  const d = Math.floor(h / 24);
  return `${d}d ${h % 24}h`;
};

const fmtRelTime = (iso) => {
  if (!iso) return '—';
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return iso;
  const diff = Math.max(0, Math.floor((Date.now() - t) / 1000));
  if (diff < 60) return '刚刚';
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
  return `${Math.floor(diff / 86400)} 天前`;
};

const phaseMap = {
  Running: '运行中',
  Pending: '排队中',
  Succeeded: '已完成',
  Failed: '失败',
  Unknown: '未知',
};

const heatLevel = (util) => {
  if (util == null || util < 15) return 'l0';
  if (util < 65) return 'l1';
  if (util < 90) return 'l2';
  return 'l3';
};

const statusPillClass = (status, isWs) => {
  if (isWs && status === '运行中') return 'ws';
  if (status === '运行' || status === '运行中') return 'running';
  if (status === '等待' || status === '排队中' || status === '暂停' || status === '等卡位') return 'pending';
  if (status === '失败') return 'failed';
  return 'done';
};

/* Theme */
function initTheme() {
  const saved = localStorage.getItem('cluster_dash_theme');
  if (saved) document.documentElement.setAttribute('data-theme', saved);
  $('themeBtn').onclick = () => {
    const cur = document.documentElement.getAttribute('data-theme');
    const next = cur === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', next);
    localStorage.setItem('cluster_dash_theme', next);
  };
}

/* Trend SVG Chart */
function renderChart(timeline) {
  const el = $('trendChart');
  const now = Date.now() / 1000;
  const pts = (timeline || []).filter((p) => p.t >= now - chartWindowSec);

  if (!pts.length) {
    el.innerHTML = '<div class="empty-box" style="padding:36px 0">等待采样积累趋势数据…</div>';
    return;
  }

  const W = 640;
  const H = 112;
  const padL = 28;
  const padR = 8;
  const padT = 8;
  const padB = 18;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const minT = pts.length === 1 ? pts[0].t - 60 : pts[0].t;
  const maxT = Math.max(pts[pts.length - 1].t, minT + 1);

  const xOf = (t) => padL + ((t - minT) / (maxT - minT)) * plotW;
  const yOf = (v) => padT + (1 - Math.max(0, Math.min(100, v)) / 100) * plotH;

  const buildPath = (key) => {
    let d = '';
    pts.forEach((p) => {
      const v = p[key];
      if (v == null) return;
      d += `${d ? 'L' : 'M'}${xOf(p.t).toFixed(1)},${yOf(v).toFixed(1)} `;
    });
    return d.trim();
  };

  const utilPath = buildPath('avg_util');
  const memPath = buildPath('mem_pct');

  let areaPath = '';
  const validUtil = pts.filter((p) => p.avg_util != null);
  if (validUtil.length >= 2) {
    areaPath = `${utilPath} L${xOf(validUtil[validUtil.length - 1].t).toFixed(1)},${(padT + plotH).toFixed(1)} L${xOf(validUtil[0].t).toFixed(1)},${(padT + plotH).toFixed(1)} Z`;
  }

  const gridLines = [0, 50, 100]
    .map((v) => {
      const y = yOf(v).toFixed(1);
      return `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="var(--border)" stroke-dasharray="${v === 0 ? '' : '3,3'}"/>
              <text x="${padL - 5}" y="${Number(y) + 3}" text-anchor="end" fill="var(--ink-3)" font-size="9.5" font-family="var(--font-mono)">${v}%</text>`;
    })
    .join('');

  const last = pts[pts.length - 1];
  const lastDot =
    last && last.avg_util != null
      ? `<circle cx="${xOf(last.t).toFixed(1)}" cy="${yOf(last.avg_util).toFixed(1)}" r="3.5" fill="var(--accent)"/>`
      : '';

  const tStart = new Date(minT * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  const tEnd = new Date(maxT * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

  el.innerHTML = `
    <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
      ${gridLines}
      ${areaPath ? `<path d="${areaPath}" fill="var(--accent-soft)"/>` : ''}
      ${memPath ? `<path d="${memPath}" fill="none" stroke="var(--mem)" stroke-width="1.6" stroke-dasharray="4,3"/>` : ''}
      ${utilPath ? `<path d="${utilPath}" fill="none" stroke="var(--accent)" stroke-width="2" stroke-linejoin="round"/>` : ''}
      ${lastDot}
      <text x="${padL}" y="${H - 2}" fill="var(--ink-3)" font-size="9.5" font-family="var(--font-mono)">${tStart}</text>
      <text x="${W - padR}" y="${H - 2}" text-anchor="end" fill="var(--ink-3)" font-size="9.5" font-family="var(--font-mono)">${tEnd}</text>
    </svg>
  `;

  if (last) {
    $('chartTooltip').textContent =
      last.avg_util != null
        ? `最新: 算力 ${fmtNum(last.avg_util, 1, '%')} · 显存 ${fmtNum(last.mem_pct, 1, '%')} (${last.sampled}/${last.gpus} 卡)`
        : '当前无运行中的 GPU 遥测';
  }
}

/* Render Everything */
function render() {
  if (!data) return;

  const pods = data.pods || [];
  const jobs = data.jobs || [];
  const queues = data.queues || [];
  const timeline = data.timeline || [];

  const runningPods = pods.filter((p) => p.phase === 'Running');
  const pendingPods = pods.filter((p) => p.phase === 'Pending');
  const activePods = pods.filter((p) => p.phase === 'Running' || p.phase === 'Pending');

  const uniqueCards = [
    ...new Map(runningPods.flatMap((p) => p.cards || []).map((c) => [c.uuid, c])).values(),
  ];
  const validCards = uniqueCards.filter((c) => c.util != null && c.util >= 0 && c.util <= 100);
  const runningGpus = runningPods.reduce((s, p) => s + (p.gpu || 0), 0);
  const pendingGpus = pendingPods.reduce((s, p) => s + (p.gpu || 0), 0);

  const pollInterval = Number(data.poll_interval) || 3;
  const staleThreshold = Math.max(60, pollInterval * 2 + 15);
  const stale = !data.updated || Date.now() / 1000 - data.updated > staleThreshold;
  const hasErr = (data.errors || []).length > 0;

  // Header
  $('nsBadge').textContent = data.namespace || 'user';
  const mainQ = queues[0];
  $('queueBadge').textContent = mainQ
    ? `${mainQ.cluster_queue || mainQ.name}`
    : 'Kubernetes 集群';

  const dot = $('liveDot');
  dot.className = 'live-dot' + (hasErr ? ' error' : stale ? ' stale' : '');
  $('updatedText').textContent = data.updated
    ? `${stale ? '数据过期 · ' : ''}${new Date(data.updated * 1000).toLocaleTimeString()} 更新`
    : '首次采集中…';
  $('durationText').textContent = data.duration != null
    ? `采集耗时 ${data.duration}s · ${data.poll_mode === 'idle' ? '空闲降频' : '实时'} ${pollInterval}s`
    : '';

  const alertEl = $('alertBanner');
  alertEl.hidden = !(hasErr || stale);
  alertEl.textContent = hasErr
    ? data.errors.join('；')
    : '采样尚未完成或超过 60 秒未更新，页面数值可能不是最新状态。';

  // Hero Readings (Admin-grade sliding window avg + power + memory)
  const nowSec = Date.now() / 1000;
  const winPts = timeline.filter(
    (p) => p.t >= nowSec - chartWindowSec && p.avg_util != null && p.avg_util >= 0 && p.avg_util <= 100
  );
  const windowAvgUtil = winPts.length
    ? winPts.reduce((s, p) => s + p.avg_util, 0) / winPts.length
    : null;
  const instantUtil = validCards.length
    ? validCards.reduce((s, c) => s + c.util, 0) / validCards.length
    : null;
  const primaryUtil = windowAvgUtil != null ? windowAvgUtil : instantUtil;

  const memUsedMiB = uniqueCards.reduce((s, c) => s + (c.used || 0), 0);
  const memTotalMiB = uniqueCards.reduce((s, c) => s + (c.total || 0), 0);
  const memPct = memTotalMiB > 0 ? (memUsedMiB / memTotalMiB) * 100 : null;

  const pwrCards = uniqueCards.filter((c) => c.power != null && c.power_limit);
  const totalPwr = pwrCards.reduce((s, c) => s + c.power, 0);
  const totalLim = pwrCards.reduce((s, c) => s + c.power_limit, 0);
  const pwrPct = totalLim > 0 ? (totalPwr / totalLim) * 100 : null;
  const avgPwrW = pwrCards.length ? totalPwr / pwrCards.length : null;
  const avgLimW = pwrCards.length ? totalLim / pwrCards.length : null;
  const idleCount = validCards.filter((c) => c.util < 15).length;

  const winLabels = {
    900: '15 分钟滑动均载',
    3600: '1 小时滑动均载',
    21600: '6 小时滑动均载',
    86400: '24 小时滑动均载',
  };
  $('windowLabel').textContent = winLabels[chartWindowSec] || '滑动均载';
  $('heroUtil').textContent = stale || primaryUtil == null ? '—' : primaryUtil.toFixed(1);
  $('heroUtilBar').style.width = stale || primaryUtil == null ? '0%' : `${Math.min(100, primaryUtil)}%`;

  const hb = $('healthBadge');
  if (stale || primaryUtil == null) {
    hb.className = 'pill done';
    hb.textContent = runningGpus ? '等待采样' : '无占卡';
  } else if (primaryUtil >= 60) {
    hb.className = 'pill running';
    hb.textContent = '高效利用';
  } else if (primaryUtil >= 25) {
    hb.className = 'pill pending';
    hb.textContent = '中低负载';
  } else {
    hb.className = 'pill failed';
    hb.textContent = '低效预警';
  }

  $('heroCoverage').textContent = runningGpus
    ? `瞬时 ${fmtNum(instantUtil, 1, '%')} · 遥测 ${validCards.length}/${runningGpus} 卡 · ${idleCount ? `${idleCount} 张空转(<15%)` : '无空转卡'}`
    : '当前无运行中的 GPU 任务';

  $('heroPowerPct').textContent = stale || pwrPct == null ? '—' : pwrPct.toFixed(1);
  $('heroPowerBar').style.width = stale || pwrPct == null ? '0%' : `${Math.min(100, pwrPct)}%`;
  $('heroPowerSub').textContent =
    avgPwrW != null
      ? `单卡均值 ${avgPwrW.toFixed(0)} W / ${avgLimW.toFixed(0)} W`
      : '无功耗遥测';

  $('heroMemPct').textContent = stale || memPct == null ? '—' : memPct.toFixed(1);
  $('heroMemBar').style.width = stale || memPct == null ? '0%' : `${Math.min(100, memPct)}%`;
  $('heroMemSub').textContent =
    memTotalMiB > 0
      ? `${(memUsedMiB / 1024).toFixed(1)} / ${(memTotalMiB / 1024).toFixed(1)} GiB`
      : '无显存分配';

  renderChart(timeline);

  // KPI Cards
  const gpuNodes = new Set(activePods.filter((p) => p.gpu > 0 && p.node).map((p) => p.node));
  const allNodes = new Set(activePods.filter((p) => p.node).map((p) => p.node));
  const workspaces = runningPods.filter((p) => p.is_workspace);
  const pendingJobNames = new Set(pendingPods.map((p) => p.job).filter(Boolean));
  const runningPodJobNames = new Set(runningPods.map((p) => p.job).filter(Boolean));
  const trulyRunningJobs = jobs.filter(
    (j) => j.status === '运行' && (runningPodJobNames.has(j.name) || !pendingJobNames.has(j.name))
  );
  const queuedJobs = jobs.filter(
    (j) =>
      j.status === '暂停' ||
      j.status === '等待' ||
      (j.status === '运行' && pendingJobNames.has(j.name) && !runningPodJobNames.has(j.name))
  );
  const failedJobs = jobs.filter((j) => j.status === '失败');

  $('kpiGpus').textContent = runningGpus;
  $('kpiGpusSub').textContent = pendingGpus
    ? `另有 ${pendingGpus} 张 GPU 排队等待调度`
    : `${runningPods.filter((p) => p.gpu > 0).length} 个 GPU Pod 运行中`;

  $('kpiNodes').textContent = allNodes.size;
  $('kpiNodesSub').textContent = `${gpuNodes.size} 个 GPU 节点 · ${workspaces.length} 个开发工作区`;

  $('kpiJobs').textContent = trulyRunningJobs.length;
  $('kpiJobsSub').textContent = `${queuedJobs.length} 个排队中 · ${failedJobs.length} 个历史失败`;

  if (mainQ) {
    $('kpiQueue').textContent = mainQ.name;
    const f = (mainQ.flavors || [])[0];
    $('kpiQueueSub').textContent =
      `已准入 ${mainQ.admitted} · 排队 ${mainQ.pending}` +
      (f ? ` · 占用 ${f.gpu} 卡 / ${f.cpu} 核` : '');
  } else {
    $('kpiQueue').textContent = '—';
    $('kpiQueueSub').textContent = '未检测到 Kueue LocalQueue';
  }

  renderProjects(runningPods, data.usage_summary);
  renderNodes(activePods);
  renderTasks(pods, jobs);

  $('footerMeta').textContent = `Pods: ${pods.length} · Jobs: ${jobs.length} · Samples: ${timeline.length}`;
}

/* Render Per-Project Aggregation & GPU-Hours */
function renderProjects(runningPods, usageSummary) {
  const today = usageSummary?.today || { gpu_hours: 0, avg_util: null, by_project: [] };
  const week = usageSummary?.week || { gpu_hours: 0, avg_util: null, by_project: [] };

  $('gpuHoursMeta').textContent =
    `今日 ${fmtNum(today.gpu_hours, 1)} 卡时` +
    (today.avg_util != null ? ` (均载 ${today.avg_util}%)` : '') +
    ` · 近 7 天 ${fmtNum(week.gpu_hours, 1)} 卡时` +
    (week.avg_util != null ? ` (均载 ${week.avg_util}%)` : '');

  const map = new Map();
  const ensure = (name) => {
    if (!map.has(name)) {
      map.set(name, {
        name,
        gpus: 0,
        pods: 0,
        utils: [],
        warnPods: 0,
        todayGh: 0,
        weekGh: 0,
      });
    }
    return map.get(name);
  };

  for (const p of runningPods) {
    if (!p.gpu) continue;
    const rec = ensure(projKey(p.project));
    rec.gpus += p.gpu;
    rec.pods += 1;
    if ((p.max_idle_sec || 0) >= IDLE_WARN_SEC) rec.warnPods += 1;
    for (const c of p.cards || []) {
      if (c.util != null && c.util >= 0 && c.util <= 100) rec.utils.push(c.util);
    }
  }
  for (const row of today.by_project || []) {
    ensure(row.project).todayGh = row.gpu_hours || 0;
  }
  for (const row of week.by_project || []) {
    ensure(row.project).weekGh = row.gpu_hours || 0;
  }

  const list = [...map.values()].sort(
    (a, b) => b.gpus - a.gpus || b.todayGh - a.todayGh || b.weekGh - a.weekGh || a.name.localeCompare(b.name)
  );

  if (selectedProject && !map.has(selectedProject)) {
    selectedProject = null;
  }

  const totalGpus = list.reduce((s, x) => s + x.gpus, 0);
  const allBtn = `
    <button type="button" class="proj-card ${selectedProject == null ? 'active' : ''}" data-select-project="">
      <div class="proj-card-head">
        <span class="proj-card-name">全部项目</span>
        <span class="proj-card-gpus">${totalGpus} GPU</span>
      </div>
      <div class="proj-card-sub">
        <span>${list.length} 个项目</span>
        <span>今日 ${fmtNum(today.gpu_hours, 1)}h</span>
      </div>
    </button>`;

  const cardsHtml = list
    .map((p) => {
      const avg = p.utils.length ? (p.utils.reduce((a, b) => a + b, 0) / p.utils.length).toFixed(0) : null;
      const isSel = selectedProject === p.name;
      return `
        <button type="button" class="proj-card ${isSel ? 'active' : ''} ${p.warnPods ? 'warn' : ''}" data-select-project="${esc(p.name)}">
          <div class="proj-card-head">
            <span class="proj-card-name">${esc(p.name)}</span>
            <span class="proj-card-gpus">${p.gpus} GPU</span>
          </div>
          <div class="proj-card-sub">
            ${avg != null ? `<span>均载 ${avg}%</span>` : `<span>${p.gpus ? '待采样' : '当前空闲'}</span>`}
            <span>今日 ${fmtNum(p.todayGh, 1)}h</span>
            ${p.weekGh > p.todayGh ? `<span>7天 ${fmtNum(p.weekGh, 1)}h</span>` : ''}
            ${p.warnPods ? `<span class="idle-warn-tag">${p.warnPods} 空跑</span>` : ''}
          </div>
        </button>`;
    })
    .join('');

  $('projectStrip').innerHTML = list.length
    ? allBtn + cardsHtml
    : '<div class="mono-sub">暂无活跃项目或卡时记录（随采样自动累计）</div>';
}

/* Render Node & GPU Distribution Matrix */
function renderNodes(activePods) {
  const byNode = new Map();
  for (const p of activePods) {
    if (!p.node) continue;
    if (selectedProject && projKey(p.project) !== selectedProject) continue;
    if (!byNode.has(p.node)) byNode.set(p.node, []);
    byNode.get(p.node).push(p);
  }

  const gpuNodes = [];
  const cpuNodes = [];
  for (const [node, ps] of byNode.entries()) {
    const gpuSum = ps.reduce((s, p) => s + p.gpu, 0);
    const maxIdle = Math.max(0, ...ps.map((p) => p.max_idle_sec || 0));
    if (gpuSum > 0) gpuNodes.push([node, ps, gpuSum, maxIdle]);
    else cpuNodes.push([node, ps]);
  }

  gpuNodes.sort((a, b) => {
    const aw = a[3] >= IDLE_WARN_SEC ? 1 : 0;
    const bw = b[3] >= IDLE_WARN_SEC ? 1 : 0;
    if (aw !== bw) return bw - aw;
    if (aw && a[3] !== b[3]) return b[3] - a[3];
    return b[2] - a[2] || a[0].localeCompare(b[0]);
  });
  cpuNodes.sort((a, b) => a[0].localeCompare(b[0]));

  if (!gpuNodes.length && !cpuNodes.length) {
    $('nodeGrid').innerHTML = selectedProject
      ? `<div class="panel empty-box">项目 <strong>${esc(selectedProject)}</strong> 当前没有活跃的调度节点。</div>`
      : '<div class="panel empty-box">当前没有已调度的活跃 Pod 或工作区。</div>';
    return;
  }

  const gpuHtml = gpuNodes
    .map(([node, ps, gpuSum, nodeMaxIdle]) => {
      const cpuSum = ps.reduce((s, p) => s + p.cpu, 0);
      const memSum = ps.reduce((s, p) => s + p.memory, 0);
      const cards = ps.flatMap((p) => p.cards || []);
      const validUtils = cards.filter((c) => c.util != null);
      const avgUtil = validUtils.length
        ? (validUtils.reduce((s, c) => s + c.util, 0) / validUtils.length).toFixed(0)
        : null;
      const usedGb = cards.reduce((s, c) => s + (c.used || 0), 0) / 1024;
      const totalGb = cards.reduce((s, c) => s + (c.total || 0), 0) / 1024;

      const stripHtml = cards.length
        ? `<div class="gpu-strip">
            ${cards
              .map((c, idx) => {
                const memPct = c.total ? Math.min(100, Math.round((c.used / c.total) * 100)) : 0;
                const lvl = heatLevel(c.util);
                const idleTip = c.idle_sec >= 60 ? ` · 连续低载 ${fmtDuration(c.idle_sec)}` : '';
                const tip = `${c.model} #${c.index ?? idx} · 算力 ${fmtNum(c.util, 0, '%')} · 显存 ${c.used != null ? (c.used / 1024).toFixed(1) : '—'}/${c.total != null ? (c.total / 1024).toFixed(0) : '—'} GiB (${memPct}%) · 温度 ${fmtNum(c.temp, 0, '°C')} · 功耗 ${fmtNum(c.power, 0, 'W')}${idleTip} · ${c.uuid}`;
                return `<div class="gpu-cell ${lvl}" title="${esc(tip)}">
                  <div class="gpu-cell-id">G${esc(c.index ?? idx)}</div>
                  <div class="gpu-cell-val">${fmtNum(c.util, 0, '%')}</div>
                  <div class="gpu-cell-membar"><i style="width:${memPct}%"></i></div>
                </div>`;
              })
              .join('')}
          </div>`
        : '<div class="mono-sub">等待容器 GPU 遥测…</div>';

      const podsHtml = ps
        .map(
          (p) => `
          <div class="node-pod-row">
            <span class="node-pod-name" title="${esc(p.name)}${p.script ? ` · ${esc(p.script)}` : ''}">${p.project ? `<span class="proj-tag">${esc(p.project)}</span>` : ''}${esc(p.job || p.name)}${fmtIdleTag(p.max_idle_sec)}</span>
            <div style="display:flex;align-items:center;gap:6px;flex-shrink:0">
              <span class="pill ${statusPillClass(phaseMap[p.phase] || p.phase, p.is_workspace)}">${esc(phaseMap[p.phase] || p.phase)}</span>
              <button class="btn btn-ghost btn-xs" data-log-pod="${esc(p.name)}" data-log-container="${esc((p.containers || [])[0] || '')}">日志</button>
              ${p.job && !p.is_workspace ? `<button class="btn btn-danger btn-xs" data-stop-job="${esc(p.job)}" data-stop-project="${esc(p.project || '')}" data-stop-node="${esc(p.node || '')}" data-stop-gpu="${esc(p.gpu || 0)}">停止</button>` : ''}
            </div>
          </div>`
        )
        .join('');

      return `
        <article class="node-card gpu-node ${nodeMaxIdle >= IDLE_WARN_SEC ? 'has-idle-warn' : ''}">
          <div class="node-top">
            <div class="node-title-group">
              <span class="node-name">${esc(node)}</span>
              ${avgUtil != null ? `<span class="node-avg-badge">均载 ${avgUtil}% · 显存 ${usedGb.toFixed(0)}/${totalGb.toFixed(0)}G</span>` : ''}
            </div>
            <span class="node-specs">${gpuSum} GPU · ${fmtNum(cpuSum, 0)} CPU · ${fmtNum(memSum, 0)} GiB</span>
          </div>
          ${stripHtml}
          <div class="node-pods">${podsHtml}</div>
        </article>`;
    })
    .join('');

  const wsHtml = cpuNodes.length
    ? `<div class="ws-strip" style="grid-column: 1 / -1">
        <span class="ws-strip-label">开发工作区 / 无卡节点</span>
        <div class="ws-chips">
          ${cpuNodes
            .map(([node, ps]) =>
              ps
                .map(
                  (p) => `<div class="ws-chip">
                    <strong>${esc(node)}</strong>
                    <span>${esc(p.name.replace(/^coder-workspace-/, ''))}</span>
                    <span>${fmtNum(p.cpu, 0)}C / ${fmtNum(p.memory, 0)}G</span>
                  </div>`
                )
                .join('')
            )
            .join('')}
        </div>
      </div>`
    : '';

  $('nodeGrid').innerHTML = gpuHtml + wsHtml;
}

/* Render Queue Pipeline (FIFO order) */
function fmtWaitTime(createdIso) {
  if (!createdIso) return '—';
  const sec = Math.max(0, Math.floor((Date.now() - new Date(createdIso).getTime()) / 1000));
  if (!Number.isFinite(sec)) return '—';
  if (sec < 60) return `${sec}s`;
  if (sec < 3600) return `${Math.floor(sec / 60)}m`;
  if (sec < 86400) return `${Math.floor(sec / 3600)}h ${Math.floor((sec % 3600) / 60)}m`;
  return `${Math.floor(sec / 86400)}d ${Math.floor((sec % 86400) / 3600)}h`;
}

function summarizePendingReason(pods) {
  const p = pods.find((x) => x.message || x.reason);
  if (!p) return '等待调度中';
  const msg = p.message || '';
  if (msg.includes('Insufficient nvidia.com/gpu')) return '节点 GPU 空位不足';
  if (p.reason === 'Unschedulable') return '暂不可调度';
  return p.reason || '等待调度';
}

function renderQueuePipeline(allItems) {
  const sec = $('queueSection');
  const container = $('queuePipeline');
  const metaEl = $('queueSummaryMeta');
  if (!sec || !container) return;

  const admitted = allItems
    .filter((x) => x.queueStage === 'admitted')
    .sort((a, b) => a.createdMs - b.createdMs);
  const suspended = allItems
    .filter((x) => x.queueStage === 'suspended')
    .sort((a, b) => a.createdMs - b.createdMs);

  if (!admitted.length && !suspended.length) {
    sec.hidden = true;
    container.innerHTML = '';
    return;
  }

  sec.hidden = false;
  const admittedGpus = admitted.reduce((s, x) => s + (x.gpuTotal || 0), 0);
  const suspendedGpus = suspended.reduce((s, x) => s + (x.gpuTotal || 0), 0);
  const totalCount = admitted.length + suspended.length;
  const totalGpus = admittedGpus + suspendedGpus;
  metaEl.textContent = `共 ${totalCount} 个排队任务 · ${totalGpus} GPU（等卡位 ${admitted.length} / 待准入 ${suspended.length}）`;

  const renderCard = (item, idx, stage) => {
    const label = item.sbatch_name || item.name;
    const gpus = item.gpuTotal || item.requested_gpus || 0;
    const reason =
      stage === 'admitted' ? summarizePendingReason(item.pods) : 'Kueue 队列待准入';
    const projTag = item.project ? `<span class="proj-tag">${esc(item.project)}</span>` : '';
    const sbatchTag =
      item.sbatch_name && item.sbatch_name !== label
        ? `<span class="sbatch-tag">${esc(item.sbatch_name)}</span>`
        : '';
    return `
      <div class="queue-card ${stage}" data-focus-job="${esc(item.name)}" title="点击定位任务 ${esc(item.name)}">
        <div class="queue-card-top">
          <span class="queue-rank">#${idx + 1}</span>
          <span class="queue-gpu-pill">${gpus ? `${gpus} GPU` : 'CPU'}</span>
        </div>
        <div class="queue-card-name">${esc(label)}</div>
        ${projTag || sbatchTag ? `<div class="queue-card-tags">${projTag}${sbatchTag}</div>` : ''}
        <div class="queue-card-reason" title="${esc(reason)}">${esc(reason)}</div>
        <div class="queue-card-meta">
          <span>已等 ${fmtWaitTime(item.created)}</span>
          <span>${esc(item.name.replace(/^slurm-profile-slurm-/, ''))}</span>
        </div>
      </div>`;
  };

  const lanes = [];
  if (admitted.length) {
    lanes.push(`
      <div class="queue-lane">
        <div class="queue-lane-head">
          <span class="queue-lane-title"><i class="queue-lane-dot pending-pod"></i>阶段 1 · 已准入等卡位（${admitted.length} 个 · ${admittedGpus} GPU）</span>
          <span class="mono-sub">按提交先后顺序（FIFO）→</span>
        </div>
        <div class="queue-track">${admitted.map((it, i) => renderCard(it, i, 'admitted')).join('')}</div>
      </div>`);
  }
  if (suspended.length) {
    lanes.push(`
      <div class="queue-lane">
        <div class="queue-lane-head">
          <span class="queue-lane-title"><i class="queue-lane-dot suspended"></i>阶段 2 · 队列排队待准入（${suspended.length} 个 · ${suspendedGpus} GPU）</span>
          <span class="mono-sub">按提交先后顺序（FIFO）→</span>
        </div>
        <div class="queue-track">${suspended.map((it, i) => renderCard(it, i, 'suspended')).join('')}</div>
      </div>`);
  }
  container.innerHTML = lanes.join('');
}

/* Render Jobs & Workspaces */
function renderTasks(pods, jobs) {
  const openKeys = new Set([...document.querySelectorAll('.task-item[open]')].map((el) => el.dataset.key));

  const groups = new Map();
  for (const j of jobs) {
    groups.set(j.name, { ...j, pods: [], is_workspace: false });
  }
  for (const p of pods) {
    const key = p.job || p.name;
    if (!groups.has(key)) {
      groups.set(key, {
        name: key,
        status: phaseMap[p.phase] || p.phase,
        created: p.created || p.started,
        started: p.started,
        duration_sec: p.started ? Math.floor((Date.now() - new Date(p.started).getTime()) / 1000) : null,
        is_workspace: p.is_workspace,
        queue: p.queue,
        pods: [],
      });
    }
    groups.get(key).pods.push(p);
  }

  const allItems = [...groups.values()].map((g) => {
    const hasRunningPod = g.pods.some((p) => p.phase === 'Running');
    const hasPendingPod = g.pods.some((p) => p.phase === 'Pending');
    const isActive =
      !['完成', '已完成', '失败'].includes(g.status) ||
      hasRunningPod ||
      hasPendingPod;
    const podGpuTotal = g.pods.reduce((s, p) => s + (p.gpu || 0), 0);
    const gpuTotal = podGpuTotal > 0 ? podGpuTotal : Number(g.requested_gpus || 0);
    const activeGpu = g.pods
      .filter((p) => p.phase === 'Running' || p.phase === 'Pending')
      .reduce((s, p) => s + (p.gpu || 0), 0);
    const isWs = g.is_workspace || g.pods.some((p) => p.is_workspace);
    const createdMs = g.created ? new Date(g.created).getTime() : 0;
    const maxIdleSec = Math.max(0, ...g.pods.map((p) => p.max_idle_sec || 0));

    let queueStage = null;
    if (!isWs && isActive) {
      if (g.status === '暂停' || g.status === '等待') queueStage = 'suspended';
      else if (hasPendingPod && !hasRunningPod) queueStage = 'admitted';
    }
    const displayStatus =
      queueStage === 'admitted' && g.status === '运行' ? '等卡位' : g.status;

    return {
      ...g,
      status: displayStatus,
      isActive,
      gpuTotal,
      activeGpu,
      isWs,
      createdMs,
      maxIdleSec,
      queueStage,
      queueRank: null,
    };
  });

  // Assign FIFO rank within each queue stage
  for (const stage of ['admitted', 'suspended']) {
    allItems
      .filter((x) => x.queueStage === stage)
      .sort((a, b) => a.createdMs - b.createdMs)
      .forEach((x, idx) => {
        x.queueRank = idx + 1;
      });
  }

  renderQueuePipeline(allItems);

  // Sort: in queued mode sort FIFO; otherwise active first, idle warnings, GPU tasks, newest first
  allItems.sort((a, b) => {
    if (currentMode === 'queued') {
      const stageOrder = { admitted: 0, suspended: 1 };
      const sa = stageOrder[a.queueStage] ?? 2;
      const sb = stageOrder[b.queueStage] ?? 2;
      if (sa !== sb) return sa - sb;
      return a.createdMs - b.createdMs;
    }
    if (a.isActive !== b.isActive) return a.isActive ? -1 : 1;
    const aw = a.isActive && a.maxIdleSec >= IDLE_WARN_SEC ? 1 : 0;
    const bw = b.isActive && b.maxIdleSec >= IDLE_WARN_SEC ? 1 : 0;
    if (aw !== bw) return bw - aw;
    if (aw && a.maxIdleSec !== b.maxIdleSec) return b.maxIdleSec - a.maxIdleSec;
    if (a.activeGpu !== b.activeGpu) return b.activeGpu - a.activeGpu;
    return b.createdMs - a.createdMs;
  });

  // Update tab counts
  $('cnt-active').textContent = allItems.filter((x) => x.isActive).length;
  $('cnt-queued').textContent = allItems.filter((x) => x.queueStage !== null).length;
  $('cnt-gpu').textContent = allItems.filter((x) => x.gpuTotal > 0).length;
  $('cnt-workspaces').textContent = allItems.filter((x) => x.isWs && x.isActive).length;
  $('cnt-failed').textContent = allItems.filter((x) => x.status === '失败').length;
  $('cnt-all').textContent = allItems.length;

  const q = $('searchInput').value.trim().toLowerCase();
  const filtered = allItems.filter((item) => {
    if (selectedProject && projKey(item.project) !== selectedProject) return false;
    if (currentMode === 'active' && !item.isActive) return false;
    if (currentMode === 'queued' && item.queueStage === null) return false;
    if (currentMode === 'gpu' && item.gpuTotal <= 0) return false;
    if (currentMode === 'workspaces' && !(item.isWs && item.isActive)) return false;
    if (currentMode === 'failed' && item.status !== '失败') return false;
    if (q) {
      const hay = `${item.name} ${item.sbatch_name || ''} ${item.project || ''} ${item.script || ''} ${item.session_title || ''} ${item.session_id || ''} ${item.task_desc || ''} ${item.progress || ''} ${item.pods.map((p) => `${p.name} ${p.node || ''} ${p.project || ''} ${p.progress || ''}`).join(' ')}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  // Cap rendered history to 80 items for snappy DOM
  const visible = filtered.slice(0, 80);

  if (!visible.length) {
    $('taskList').innerHTML =
      '<div class="empty-box">当前筛选条件下没有任务。可切换「全部历史」查看过往记录。</div>';
    return;
  }

  $('taskList').innerHTML = visible
    .map((item) => {
      const nodes = [...new Set(item.pods.map((p) => p.node).filter(Boolean))].join(', ');
      const cards = item.pods.flatMap((p) =>
        (p.cards || []).map((c) => ({ ...c, _node: p.node, _pod: p.name }))
      );
      const pillCls = statusPillClass(item.status, item.isWs);
      const shouldOpen = openKeys.has(item.name) || (item.isActive && item.activeGpu > 0 && openKeys.size === 0);

      const podsHtml = item.pods
        .map((p) => {
          const diag = [p.reason, p.message, ...(p.errors || [])].filter(Boolean).join(' — ');
          return `
            <div class="pod-strip">
              <div>
                <div class="pod-info">
                  <strong>${esc(p.name)}</strong> · ${esc(p.node || '未调度')} · ${esc(phaseMap[p.phase] || p.phase)} · ${fmtNum(p.cpu, 0)} CPU / ${fmtNum(p.memory, 0)} GiB${p.restarts ? ` · 重启 ${p.restarts} 次` : ''}
                </div>
                ${diag ? `<div class="pod-diag">⚠ ${esc(diag)}</div>` : ''}
              </div>
              <div style="display:flex;align-items:center;gap:6px;flex-shrink:0">
                <button class="btn btn-ghost btn-xs" data-log-pod="${esc(p.name)}" data-log-container="${esc((p.containers || [])[0] || '')}">查看日志</button>
                ${item.isActive && !item.isWs && (p.job || item.name) ? `<button class="btn btn-danger btn-xs" data-stop-job="${esc(p.job || item.name)}" data-stop-project="${esc(item.project || p.project || '')}" data-stop-node="${esc(p.node || '')}" data-stop-gpu="${esc(p.gpu || item.activeGpu || 0)}">停止任务</button>` : ''}
              </div>
            </div>`;
        })
        .join('');

      const tableHtml = cards.length
        ? `<div class="card-table-wrap">
            <table class="card-table">
              <thead>
                <tr>
                  <th>节点 / GPU</th>
                  <th>算力利用率</th>
                  <th>显存占用</th>
                  <th>温度</th>
                  <th>功耗</th>
                </tr>
              </thead>
              <tbody>
                ${cards
                  .map((c) => {
                    const memPct = c.total ? (c.used / c.total) * 100 : 0;
                    return `<tr>
                      <td>
                        <div>${esc(c._node || '')} · #${esc(c.index ?? '')} ${esc(c.model)}</div>
                        <div class="mono-sub">${esc(c.uuid)}</div>
                      </td>
                      <td>
                        <div class="inline-bar">
                          <div class="mini-track"><div class="mini-fill" style="width:${Math.min(100, c.util || 0)}%"></div></div>
                          <span>${fmtNum(c.util, 0, '%')}</span>
                        </div>
                      </td>
                      <td>
                        <div class="inline-bar">
                          <div class="mini-track"><div class="mini-fill mem" style="width:${Math.min(100, memPct)}%"></div></div>
                          <span>${c.used != null ? (c.used / 1024).toFixed(1) : '—'} / ${c.total != null ? (c.total / 1024).toFixed(0) : '—'} GiB</span>
                        </div>
                      </td>
                      <td>${fmtNum(c.temp, 0, ' °C')}</td>
                      <td>${fmtNum(c.power, 0, ' W')}${c.power_limit ? ` / ${fmtNum(c.power_limit, 0, 'W')}` : ''}</td>
                    </tr>`;
                  })
                  .join('')}
              </tbody>
            </table>
          </div>`
        : '';

      const projBadge = item.project
        ? `<span class="proj-tag" title="项目: ${esc(item.project)}">${esc(item.project)}</span>`
        : '';
      const sbatchBadge = item.sbatch_name
        ? `<span class="sbatch-tag" title="SBATCH Job Name">${esc(item.sbatch_name)}</span>`
        : '';
      const sessionLabel = item.session_title || (item.session_id ? item.session_id.slice(0, 8) : '');
      const sessionBadge = sessionLabel
        ? `<span class="session-tag" title="Session: ${esc(item.session_title || '-')}${item.session_id ? ` (${esc(item.session_id)})` : ''}">Session: ${esc(sessionLabel)}</span>`
        : '';
      const scriptMeta = item.script ? ` · <span class="task-script" title="${esc(item.script_raw || item.script)}">${esc(item.script)}</span>` : '';
      const taskDescHtml = item.task_desc
        ? `<div class="task-desc" title="${esc(item.task_desc)}">${esc(item.task_desc)}</div>`
        : '';
      const liveProgress = item.progress || (item.pods.find((p) => p.progress) || {}).progress || '';
      const progressHtml = item.isActive && liveProgress
        ? `<div class="task-progress" title="${esc(liveProgress)}"><span class="live-dot"></span>${esc(liveProgress)}</div>`
        : '';

      const queueOrderTag = item.queueRank
        ? `<span class="queue-order-tag ${item.queueStage === 'suspended' ? 'suspended' : ''}" title="按提交时间排队序号">#${item.queueRank} ${item.queueStage === 'admitted' ? '等卡位' : '待准入'}</span>`
        : '';

      return `
        <details class="task-item" data-key="${esc(item.name)}" ${shouldOpen ? 'open' : ''}>
          <summary>
            <div>
              <div class="task-title">${queueOrderTag}${projBadge}${sbatchBadge}${sessionBadge}${esc(item.name)}${item.isActive ? fmtIdleTag(item.maxIdleSec) : ''}</div>
              <div class="task-meta">
                ${item.pods.length} Pod · ${fmtRelTime(item.created)}${item.queue ? ` · ${esc(item.queue)}` : ''}${item.mode ? ` · ${esc(item.mode)}` : ''}${scriptMeta}
              </div>
              ${taskDescHtml}
              ${progressHtml}
            </div>
            <span class="pill ${pillCls}">${item.isWs ? '工作区' : esc(item.status)}</span>
            <span class="task-num hide-sm">${item.activeGpu || item.gpuTotal} GPU</span>
            <span class="task-node hide-sm" title="${esc(nodes)}">${esc(nodes || '未调度')}</span>
            <span class="task-num hide-sm">${fmtDuration(item.duration_sec)}</span>
          </summary>
          <div class="task-body">
            ${podsHtml || '<p class="mono-sub">该 Job 当前无关联 Pod 记录。</p>'}
            ${tableHtml}
          </div>
        </details>`;
    })
    .join('');
}

/* Pod Logs Drawer */
async function openLogs(pod, container) {
  activeLogTarget = { pod, container };
  $('logModal').hidden = false;
  $('logTitle').textContent = container ? `${pod} (${container})` : pod;
  $('logContent').textContent = '正在拉取最新日志…';
  try {
    const qs = new URLSearchParams({ pod, container: container || '', tail: '150' });
    const res = await fetch(`api/logs?${qs}`);
    const body = await res.json();
    if (!res.ok) throw new Error(body.error || `HTTP ${res.status}`);
    $('logContent').textContent = body.logs || '(暂无日志输出)';
    $('logContent').scrollTop = $('logContent').scrollHeight;
  } catch (e) {
    $('logContent').textContent = `日志拉取失败：${e.message}`;
  }
}

function closeLogs() {
  $('logModal').hidden = true;
  activeLogTarget = null;
}

/* Data Fetching */
async function fetchStatus(triggerBackend = false) {
  if (busy) return;
  busy = true;
  if (triggerBackend) $('refreshBtn').disabled = true;
  try {
    if (triggerBackend) {
      await fetch('api/refresh', { method: 'POST' });
      await new Promise((r) => setTimeout(r, 900));
    }
    const r = await fetch('api/status');
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    data = await r.json();
    render();
  } catch (e) {
    $('alertBanner').hidden = false;
    $('alertBanner').textContent = '无法连接监控服务：' + e.message;
    $('liveDot').className = 'live-dot error';
    $('updatedText').textContent = '连接中断';
  } finally {
    busy = false;
    $('refreshBtn').disabled = false;
  }
}

/* Events */
initTheme();

$('refreshBtn').onclick = () => fetchStatus(true);
$('searchInput').oninput = () => data && renderTasks(data.pods || [], data.jobs || []);

$('tabBar').addEventListener('click', (e) => {
  const btn = e.target.closest('.tab-btn');
  if (!btn) return;
  currentMode = btn.dataset.mode;
  document.querySelectorAll('.tab-btn').forEach((b) => b.classList.toggle('active', b === btn));
  if (data) renderTasks(data.pods || [], data.jobs || []);
});

document.querySelectorAll('.seg-btn').forEach((btn) => {
  btn.onclick = () => {
    chartWindowSec = Number(btn.dataset.window);
    document.querySelectorAll('.seg-btn').forEach((b) => b.classList.toggle('active', b === btn));
    if (data) render();
  };
});

async function stopJob(btn) {
  const job = btn.dataset.stopJob;
  if (!job) return;
  const proj = btn.dataset.stopProject;
  const node = btn.dataset.stopNode;
  const gpu = btn.dataset.stopGpu;
  const lines = [
    `确定要停止该 Job 并释放 GPU 吗？`,
    ``,
    `Job: ${job}`,
    proj ? `项目: ${proj}` : null,
    node ? `节点: ${node}` : null,
    Number(gpu) > 0 ? `占卡: ${gpu} GPU` : null,
    ``,
    `（将执行 kubectl delete job，不可撤销）`,
  ].filter((x) => x !== null);
  if (!window.confirm(lines.join('\n'))) return;

  const origText = btn.textContent;
  btn.disabled = true;
  btn.textContent = '停止中…';
  try {
    const res = await fetch('api/stop', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ job }),
    });
    const d = await res.json();
    if (!res.ok || !d.ok) throw new Error(d.error || `HTTP ${res.status}`);
    btn.textContent = '已停止';
    setTimeout(() => fetchStatus(true), 1200);
  } catch (err) {
    alert(`停止失败：${err.message}`);
    btn.disabled = false;
    btn.textContent = origText;
  }
}

document.addEventListener('click', (e) => {
  const focusJobEl = e.target.closest('[data-focus-job]');
  if (focusJobEl) {
    const jobName = focusJobEl.dataset.focusJob;
    if (jobName) {
      const queuedBtn = document.querySelector('.tab-btn[data-mode="queued"]');
      if (queuedBtn && currentMode !== 'queued' && currentMode !== 'active') {
        queuedBtn.click();
      }
      const target = document.querySelector(`.task-item[data-key="${CSS.escape(jobName)}"]`);
      if (target) {
        target.open = true;
        target.scrollIntoView({ behavior: 'smooth', block: 'center' });
      }
    }
    return;
  }
  const projBtn = e.target.closest('[data-select-project]');
  if (projBtn) {
    const val = projBtn.dataset.selectProject || null;
    selectedProject = selectedProject === val ? null : val;
    if (data) render();
    return;
  }
  const stopBtn = e.target.closest('[data-stop-job]');
  if (stopBtn) {
    e.preventDefault();
    e.stopPropagation();
    stopJob(stopBtn);
    return;
  }
  const logBtn = e.target.closest('[data-log-pod]');
  if (logBtn) {
    e.preventDefault();
    e.stopPropagation();
    openLogs(logBtn.dataset.logPod, logBtn.dataset.logContainer);
  }
});

$('closeLogBtn').onclick = closeLogs;
$('logModal').addEventListener('click', (e) => {
  if (e.target === $('logModal')) closeLogs();
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && !$('logModal').hidden) closeLogs();
});

$('reloadLogBtn').onclick = () => {
  if (activeLogTarget) openLogs(activeLogTarget.pod, activeLogTarget.container);
};

$('copyLogCmd').onclick = async () => {
  if (!activeLogTarget) return;
  const ns = data?.namespace || 'default';
  const cArg = activeLogTarget.container ? ` -c ${activeLogTarget.container}` : '';
  const cmd = `kubectl logs -n ${ns} ${activeLogTarget.pod}${cArg} --tail=200 -f`;
  try {
    await navigator.clipboard.writeText(cmd);
    $('copyLogCmd').textContent = '已复制 ✓';
    setTimeout(() => ($('copyLogCmd').textContent = '复制 kubectl 命令'), 1500);
  } catch {
    prompt('复制命令：', cmd);
  }
};

fetchStatus(false);
setInterval(() => fetchStatus(false), 2000);
