#!/usr/bin/env python3
"""Feishu long-connection bot & admin-perspective GPU alert engine for cluster-dashboard."""

from __future__ import annotations

import argparse
import collections
import datetime
import json
import os
import pathlib
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

import lark_oapi as lark
from lark_oapi.api.application.v6 import P2ApplicationBotMenuV6
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    P2ImMessageReceiveV1,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)

STATE_DIR = pathlib.Path.home() / ".local" / "state" / "cluster-dashboard"
DEFAULT_CONFIG = STATE_DIR / "config.json"

LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
BAD_POD_REASONS = (
    "OOMKilled",
    "CrashLoopBackOff",
    "ImagePullBackOff",
    "ErrImagePull",
    "CreateContainerConfigError",
    "RunContainerError",
    "Error",
)


def log(msg: str) -> None:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] [feishu-bot] {msg}", flush=True)


def parse_iso(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def fmt_duration(sec: int | float | None) -> str:
    if sec is None or sec < 0:
        return "-"
    s = int(sec)
    days, rem = divmod(s, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {mins}m"
    if mins:
        return f"{mins}m {secs}s"
    return f"{secs}s"


def local_get_json(url: str, timeout: float = 8.0) -> dict[str, Any]:
    req = urllib.request.Request(url, method="GET")
    with LOCAL_OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def local_post_json(url: str, timeout: float = 5.0) -> dict[str, Any]:
    req = urllib.request.Request(url, data=b"{}", method="POST")
    with LOCAL_OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class ConfigStore:
    def __init__(self, path: pathlib.Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self.data = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.path.is_file():
            raise FileNotFoundError(f"缺少配置文件: {self.path}")
        return json.loads(self.path.read_text(encoding="utf-8"))

    def reload(self) -> dict[str, Any]:
        with self._lock:
            self.data = self._load()
            return dict(self.data)

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.chmod(tmp, 0o600)
            tmp.replace(self.path)

    def add_chat(self, chat_id: str) -> bool:
        with self._lock:
            chats = list(self.data.get("chat_ids") or [])
            if chat_id in chats:
                return False
            chats.append(chat_id)
            self.data["chat_ids"] = chats
        self.save()
        return True

    def remove_chat(self, chat_id: str) -> bool:
        with self._lock:
            chats = list(self.data.get("chat_ids") or [])
            if chat_id not in chats:
                return False
            chats.remove(chat_id)
            self.data["chat_ids"] = chats
        self.save()
        return True

    @property
    def chat_ids(self) -> list[str]:
        with self._lock:
            return list(self.data.get("chat_ids") or [])

    @property
    def alerts(self) -> dict[str, Any]:
        with self._lock:
            return dict(self.data.get("alerts") or {})


class ClusterFeishuBot:
    def __init__(
        self,
        store: ConfigStore,
        dashboard_url: str,
        tunnel_metrics_url: str,
        poll_seconds: int = 30,
    ) -> None:
        self.store = store
        self.dashboard_url = dashboard_url.rstrip("/")
        self.tunnel_metrics_url = tunnel_metrics_url.rstrip("/")
        self.poll_seconds = max(10, poll_seconds)

        app_id = self.store.data["app_id"]
        app_secret = self.store.data["app_secret"]
        self.client = lark.Client.builder().app_id(app_id).app_secret(app_secret).log_level(lark.LogLevel.WARNING).build()

        self._seen_msgs: collections.deque[str] = collections.deque(maxlen=256)
        self._seen_lock = threading.Lock()

        # Alert state tracking
        self._baseline_ready = False
        self._last_job_status: dict[str, str] = {}
        self._last_pod_restarts: dict[str, int] = {}
        self._last_pod_reason: dict[str, str] = {}
        self._idle_since: dict[str, float] = {}
        self._idle_alerted: set[str] = set()
        self._telemetry_fail_streak: dict[str, int] = {}
        self._cooldown: dict[str, float] = {}
        self._last_public_url: str | None = None
        self._last_summary_key: str | None = None

    def get_public_url(self) -> str | None:
        fixed = (self.store.data.get("public_base_url") or "").strip().rstrip("/")
        token = (self.store.data.get("path_token") or "").strip().strip("/")
        if fixed:
            return f"{fixed}/d/{token}/" if token else f"{fixed}/"
        try:
            data = local_get_json(f"{self.tunnel_metrics_url}/quicktunnel", timeout=2.5)
            host = (data.get("hostname") or "").strip()
            if host:
                base = f"https://{host}"
                return f"{base}/d/{token}/" if token else f"{base}/"
        except Exception:
            pass
        return None

    def fetch_status(self, refresh: bool = False) -> dict[str, Any]:
        if refresh:
            try:
                local_post_json(f"{self.dashboard_url}/api/refresh", timeout=3.0)
                time.sleep(0.5)
            except Exception:
                pass
        return local_get_json(f"{self.dashboard_url}/api/status", timeout=8.0)

    def fetch_logs(self, pod: str, tail: int = 35) -> tuple[bool, str]:
        qs = urllib.parse.urlencode({"pod": pod, "tail": str(tail)})
        try:
            data = local_get_json(f"{self.dashboard_url}/api/logs?{qs}", timeout=16.0)
            if "error" in data:
                return False, str(data["error"])
            return True, str(data.get("logs") or "")
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode("utf-8"))
                return False, str(body.get("error") or e)
            except Exception:
                return False, f"HTTP {e.code}"
        except Exception as e:
            return False, str(e)

    def _kpi_column(self, label: str, value: str, sub: str = "", color: str = "") -> dict[str, Any]:
        val_txt = f"<font color='{color}'>**{value}**</font>" if color else f"**{value}**"
        lines = [f"<font color='grey'>{label}</font>", val_txt]
        if sub:
            lines.append(f"<font color='grey'>{sub}</font>")
        return {
            "tag": "column",
            "width": "weighted",
            "weight": 1,
            "vertical_align": "top",
            "elements": [{"tag": "markdown", "content": "\n".join(lines), "text_align": "center"}],
        }

    def _field(self, label: str, value: str, short: bool = True) -> dict[str, Any]:
        return {
            "is_short": short,
            "text": {"tag": "lark_md", "content": f"<font color='grey'>{label}</font>\n{value}"},
        }

    def build_rich_card(
        self,
        title: str,
        elements: list[dict[str, Any]],
        template: str = "blue",
        note: str = "",
        include_dashboard_btn: bool = True,
    ) -> dict[str, Any]:
        body = list(elements)
        url = self.get_public_url() if include_dashboard_btn else None
        if url:
            body.append({"tag": "hr"})
            body.append(
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "📱 打开实时看板（免密）"},
                            "type": "primary",
                            "url": url,
                        }
                    ],
                }
            )
        if note:
            body.append({"tag": "note", "elements": [{"tag": "plain_text", "content": note}]})
        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": template,
            },
            "elements": body,
        }

    def build_card(
        self,
        title: str,
        markdown_body: str,
        template: str = "blue",
        include_dashboard_btn: bool = True,
        note: str = "",
    ) -> dict[str, Any]:
        return self.build_rich_card(
            title=title,
            elements=[{"tag": "markdown", "content": markdown_body.strip()}],
            template=template,
            note=note,
            include_dashboard_btn=include_dashboard_btn,
        )

    def send_card_to_chat(self, chat_id: str, card: dict[str, Any]) -> bool:
        return self._send_card("chat_id", chat_id, card)

    def send_card_to_open_id(self, open_id: str, card: dict[str, Any]) -> bool:
        return self._send_card("open_id", open_id, card)

    def _send_card(self, receive_id_type: str, receive_id: str, card: dict[str, Any]) -> bool:
        req = (
            CreateMessageRequest.builder()
            .receive_id_type(receive_id_type)
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(receive_id)
                .msg_type("interactive")
                .content(json.dumps(card, ensure_ascii=False))
                .build()
            )
            .build()
        )
        resp = self.client.im.v1.message.create(req)
        if not resp.success():
            log(f"send_card failed {receive_id_type}={receive_id} code={resp.code} msg={resp.msg}")
            return False
        return True

    def reply_card(self, message_id: str, card: dict[str, Any]) -> bool:
        req = (
            ReplyMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                ReplyMessageRequestBody.builder()
                .msg_type("interactive")
                .content(json.dumps(card, ensure_ascii=False))
                .build()
            )
            .build()
        )
        resp = self.client.im.v1.message.reply(req)
        if not resp.success():
            log(f"reply_card failed message_id={message_id} code={resp.code} msg={resp.msg}")
            return False
        return True

    def broadcast_card(self, card: dict[str, Any]) -> None:
        chats = self.store.chat_ids
        if not chats:
            log("no subscribed chat_ids yet, skip broadcast")
            return
        for cid in chats:
            self.send_card_to_chat(cid, card)

    # ---------- Formatting views (Admin GPU efficiency perspective) ----------

    def _summarize_metrics(self, st: dict[str, Any]) -> dict[str, Any]:
        pods = st.get("pods") or []
        jobs = st.get("jobs") or []
        timeline = st.get("timeline") or []
        running_pods = [p for p in pods if p.get("phase") == "Running"]
        pending_pods = [p for p in pods if p.get("phase") == "Pending"]
        gpu_pods = [p for p in running_pods if p.get("gpu", 0) > 0]
        workspaces = [p for p in running_pods if p.get("is_workspace")]

        running_gpus = sum(p.get("gpu", 0) for p in running_pods)
        cards = [c for p in gpu_pods for c in (p.get("cards") or [])]
        utils = [c["util"] for c in cards if c.get("util") is not None]
        mem_used = sum(c["used"] for c in cards if c.get("used") is not None)
        mem_total = sum(c["total"] for c in cards if c.get("total") is not None)
        idle_threshold = float(self.store.alerts.get("idle_util_threshold", 10.0))
        idle_cards = [c for c in cards if c.get("util") is not None and c["util"] < idle_threshold]

        # 15m average utilization from timeline
        now = time.time()
        recent_pts = [pt["avg_util"] for pt in timeline if pt.get("t", 0) >= now - 900 and pt.get("avg_util") is not None]
        avg_15m = round(sum(recent_pts) / len(recent_pts), 1) if recent_pts else (round(sum(utils) / len(utils), 1) if utils else None)

        pwr_pairs = [(c["power"], c["power_limit"]) for c in cards if c.get("power") is not None and c.get("power_limit")]
        pwr_pct = round(sum(p for p, _ in pwr_pairs) / sum(l for _, l in pwr_pairs) * 100, 1) if pwr_pairs else None

        active_jobs = [j for j in jobs if j.get("status") == "运行"]
        pending_jobs = [j for j in jobs if j.get("status") == "等待"]
        failed_jobs = [j for j in jobs if j.get("status") == "失败"]

        nodes = sorted({p.get("node") for p in gpu_pods if p.get("node")})

        return {
            "updated": st.get("updated"),
            "namespace": st.get("namespace") or os.environ.get("KUBE_USER_NAMESPACE") or "default",
            "running_gpus": running_gpus,
            "sampled_gpus": len(utils),
            "avg_util_now": round(sum(utils) / len(utils), 1) if utils else None,
            "avg_util_15m": avg_15m,
            "mem_used_gb": round(mem_used / 1024.0, 1) if mem_total else 0.0,
            "mem_total_gb": round(mem_total / 1024.0, 1) if mem_total else 0.0,
            "mem_pct": round(mem_used / mem_total * 100, 1) if mem_total else None,
            "pwr_pct": pwr_pct,
            "idle_cards": len(idle_cards),
            "gpu_pods": gpu_pods,
            "pending_pods": pending_pods,
            "workspaces": workspaces,
            "active_jobs": active_jobs,
            "pending_jobs": pending_jobs,
            "failed_jobs": failed_jobs,
            "nodes": nodes,
            "errors": st.get("errors") or [],
        }

    def format_status_card(self, st: dict[str, Any], title: str = "集群用卡总览") -> dict[str, Any]:
        m = self._summarize_metrics(st)
        upd = datetime.datetime.fromtimestamp(m["updated"]).strftime("%H:%M:%S") if m["updated"] else "未采样"

        if m["running_gpus"] == 0:
            health_md = "<font color='green'>**空闲 · 当前无占卡**</font>"
            template = "green"
            util_color = "grey"
        elif m["idle_cards"] > 0:
            health_md = f"<font color='orange'>**注意 · {m['idle_cards']} 张卡疑似空跑**</font>"
            template = "orange"
            util_color = "orange"
        elif m["avg_util_15m"] is not None and m["avg_util_15m"] >= 50:
            health_md = "<font color='green'>**健康 · 算力高效利用中**</font>"
            template = "green"
            util_color = "green"
        else:
            health_md = "<font color='blue'>**运行中 · 中等负载**</font>"
            template = "blue"
            util_color = ""

        util_15m = f"{m['avg_util_15m']}%" if m["avg_util_15m"] is not None else "—"
        util_now = f"实时 {m['avg_util_now']}%" if m["avg_util_now"] is not None else "无遥测"
        mem_pct = f"{m['mem_pct']}%" if m["mem_pct"] is not None else "—"
        mem_sub = f"{m['mem_used_gb']}/{m['mem_total_gb']} GiB" if m["mem_total_gb"] else "0 GiB"
        pwr_str = f"{m['pwr_pct']}%" if m["pwr_pct"] is not None else "—"
        idle_str = (
            f"<font color='red'>**{m['idle_cards']} 张**</font>"
            if m["idle_cards"] > 0
            else "<font color='green'>0 张</font>"
        )

        elements: list[dict[str, Any]] = [
            {
                "tag": "column_set",
                "flex_mode": "bisect",
                "background_style": "grey",
                "columns": [
                    self._kpi_column("运行占卡", f"{m['running_gpus']} 张", f"{len(m['nodes'])} 个节点"),
                    self._kpi_column("15m 算力均载", util_15m, util_now, color=util_color),
                    self._kpi_column("显存占用", mem_pct, mem_sub),
                ],
            },
            {
                "tag": "div",
                "fields": [
                    self._field("健康评估", health_md),
                    self._field("低利用 / 空跑", f"{idle_str}（功耗 {pwr_str}）"),
                    self._field(
                        "任务状态",
                        f"运行 **{len(m['active_jobs'])}** · 排队 **{len(m['pending_jobs'])}** · 失败 **{len(m['failed_jobs'])}**",
                    ),
                    self._field(
                        "开发工作区",
                        f"**{len(m['workspaces'])}** 个（{round(sum(w.get('cpu', 0) for w in m['workspaces']), 1)}C / {round(sum(w.get('memory', 0) for w in m['workspaces']), 1)}G）",
                    ),
                ],
            },
        ]

        if m["gpu_pods"]:
            elements.append({"tag": "hr"})
            pod_lines = ["**占卡 Pod 明细**"]
            idle_th = float(self.store.alerts.get("idle_util_threshold", 10.0))
            for p in m["gpu_pods"][:8]:
                cards = p.get("cards") or []
                utils = [c["util"] for c in cards if c.get("util") is not None]
                if utils:
                    low = any(u < idle_th for u in utils)
                    dot = "🟠" if low else "🟢"
                    u_str = " / ".join(
                        f"<font color='red'>{int(u)}%</font>" if u < idle_th else f"{int(u)}%"
                        for u in utils
                    )
                else:
                    dot = "⚪"
                    u_str = "<font color='orange'>遥测异常</font>" if p.get("errors") else "<font color='grey'>待采集</font>"
                node = p.get("node") or "-"
                proj_tag = f"[{p['project']}] " if p.get("project") else ""
                script_name = pathlib.Path(p["script"]).name if p.get("script") else ""
                script_sub = f" · {script_name}" if script_name else ""
                pod_lines.append(
                    f"{dot} **{proj_tag}{p['name']}**\n　　<font color='grey'>{p['gpu']}卡 · {node}{script_sub}</font> · 算力 {u_str}"
                )
            if len(m["gpu_pods"]) > 8:
                pod_lines.append(f"<font color='grey'>其余 {len(m['gpu_pods']) - 8} 个 Pod 请点下方看板查看</font>")
            elements.append({"tag": "markdown", "content": "\n".join(pod_lines)})

        if m["errors"]:
            elements.append(
                {
                    "tag": "markdown",
                    "content": f"<font color='orange'>⚠️ 采集提示：{'; '.join(m['errors'])[:180]}</font>",
                }
            )

        return self.build_rich_card(
            title=title,
            elements=elements,
            template=template,
            note=f"命名空间 {m['namespace']} · 采样于 {upd} · 回复「帮助」查看全部指令",
        )

    def format_gpu_card(self, st: dict[str, Any]) -> dict[str, Any]:
        pods = [p for p in (st.get("pods") or []) if p.get("phase") == "Running" and p.get("gpu", 0) > 0]
        upd = datetime.datetime.fromtimestamp(st["updated"]).strftime("%H:%M:%S") if st.get("updated") else "未采样"
        if not pods:
            return self.build_rich_card(
                title="逐卡实时状态",
                elements=[{"tag": "markdown", "content": "<font color='green'>当前账号没有运行中的 GPU Pod。</font>"}],
                template="green",
                note=f"采样于 {upd}",
            )

        idle_th = float(self.store.alerts.get("idle_util_threshold", 10.0))
        elements: list[dict[str, Any]] = []
        has_idle = False
        for idx, p in enumerate(pods[:8]):
            if idx > 0:
                elements.append({"tag": "hr"})
            proj_tag = f"[{p['project']}] " if p.get("project") else ""
            script_name = pathlib.Path(p["script"]).name if p.get("script") else ""
            script_sub = f" · {script_name}" if script_name else ""
            lines = [f"**{proj_tag}{p['name']}**  <font color='grey'>({p['gpu']}卡 · {p.get('node') or '-'}{script_sub})</font>"]
            cards = p.get("cards") or []
            if not cards:
                err = "; ".join(p.get("errors") or []) or "暂无遥测数据"
                lines.append(f"<font color='orange'>⚠️ {err[:140]}</font>")
            else:
                for c in cards:
                    util = c.get("util")
                    is_idle = util is not None and util < idle_th
                    if is_idle:
                        has_idle = True
                    dot = "🔴" if is_idle else "🟢"
                    util_s = (
                        f"<font color='red'>**{int(util)}%**</font>"
                        if is_idle
                        else (f"<font color='green'>**{int(util)}%**</font>" if util is not None else "—")
                    )
                    used_gb = round(c["used"] / 1024.0, 1) if c.get("used") is not None else "—"
                    tot_gb = round(c["total"] / 1024.0, 1) if c.get("total") is not None else "—"
                    temp = f"{int(c['temp'])}°C" if c.get("temp") is not None else "—"
                    pwr = f"{int(c['power'])}W" if c.get("power") is not None else "—"
                    lines.append(
                        f"{dot} GPU{c.get('index', '?')} · 算力 {util_s} · 显存 {used_gb}/{tot_gb}G · {temp} · {pwr}"
                    )
            elements.append({"tag": "markdown", "content": "\n".join(lines)})

        return self.build_rich_card(
            title="逐卡实时状态",
            elements=elements,
            template="orange" if has_idle else "blue",
            note=f"低利用阈值 <{int(idle_th)}% · 采样于 {upd}",
        )

    def format_jobs_card(self, st: dict[str, Any]) -> dict[str, Any]:
        jobs = st.get("jobs") or []
        if not jobs:
            return self.build_rich_card(
                title="Job 任务列表",
                elements=[{"tag": "markdown", "content": "<font color='grey'>当前命名空间没有 Job 记录。</font>"}],
                template="grey",
            )

        running = [j for j in jobs if j.get("status") == "运行"]
        pending = [j for j in jobs if j.get("status") in ("等待", "暂停")]
        failed = [j for j in jobs if j.get("status") == "失败"]
        done = [j for j in jobs if j.get("status") == "完成"]

        elements: list[dict[str, Any]] = [
            {
                "tag": "column_set",
                "flex_mode": "bisect",
                "background_style": "grey",
                "columns": [
                    self._kpi_column("运行中", str(len(running)), color="green" if running else "grey"),
                    self._kpi_column("排队 / 暂停", str(len(pending)), color="orange" if pending else "grey"),
                    self._kpi_column("历史失败", str(len(failed)), f"完成 {len(done)}", color="red" if failed else "grey"),
                ],
            }
        ]

        order = {"运行": 0, "等待": 1, "失败": 2, "暂停": 3, "完成": 4}
        jobs_sorted = sorted(jobs, key=lambda j: (order.get(j.get("status", ""), 9), -(parse_iso(j.get("created")) or 0)))
        icons = {"运行": "🟢", "等待": "⏳", "失败": "❌", "暂停": "⏸️", "完成": "✅"}

        lines = ["**最近任务（按状态排序）**"]
        for j in jobs_sorted[:12]:
            st_txt = j.get("status") or "-"
            dur = fmt_duration(j.get("duration_sec"))
            proj_tag = f"[{j['project']}] " if j.get("project") else ""
            script_name = pathlib.Path(j["script"]).name if j.get("script") else ""
            script_sub = f" · {script_name}" if script_name else ""
            lines.append(f"{icons.get(st_txt, '•')} **{proj_tag}{j['name']}**\n　　<font color='grey'>{st_txt} · 耗时 {dur}{script_sub}</font>")
        elements.append({"tag": "markdown", "content": "\n".join(lines)})

        return self.build_rich_card(
            title="Job 任务列表",
            elements=elements,
            template="blue",
            note=f"共 {len(jobs)} 个 Job，展示前 12 个 · 回复「日志 <pod名>」查看日志",
        )

    def format_workspaces_card(self, st: dict[str, Any]) -> dict[str, Any]:
        ws = [p for p in (st.get("pods") or []) if p.get("is_workspace") and p.get("phase") == "Running"]
        if not ws:
            return self.build_rich_card(
                title="Coder 开发工作区",
                elements=[{"tag": "markdown", "content": "<font color='grey'>当前没有运行中的 Coder 工作区。</font>"}],
                template="grey",
            )
        tot_cpu = round(sum(w.get("cpu", 0) for w in ws), 1)
        tot_mem = round(sum(w.get("memory", 0) for w in ws), 1)
        lines = []
        for w in ws:
            age = fmt_duration(time.time() - (parse_iso(w.get("started")) or time.time()))
            lines.append(
                f"💻 **{w['name']}**\n　　<font color='grey'>{w.get('node') or '-'} · {w.get('cpu', 0)}C / {w.get('memory', 0)}G · GPU {w.get('gpu', 0)} · 已运行 {age}</font>"
            )
        elements: list[dict[str, Any]] = [
            {
                "tag": "column_set",
                "flex_mode": "bisect",
                "background_style": "grey",
                "columns": [
                    self._kpi_column("运行中工作区", f"{len(ws)} 个"),
                    self._kpi_column("CPU 申请", f"{tot_cpu} 核"),
                    self._kpi_column("内存申请", f"{tot_mem} GiB"),
                ],
            },
            {"tag": "markdown", "content": "\n".join(lines)},
        ]
        return self.build_rich_card(title="Coder 开发工作区", elements=elements, template="blue")

    def format_help_card(self) -> dict[str, Any]:
        cfg = self.store.alerts
        elements: list[dict[str, Any]] = [
            {
                "tag": "markdown",
                "content": "\n".join(
                    [
                        "**一、主动查询指令**（私聊直接发，群里 `@我` 发）",
                        "• **状态** / `/status` — 管理员视角总览（占卡、15m均载、显存、空跑）",
                        "• **卡** / `/gpu` — 逐节点、逐卡利用率、显存、温度与功耗",
                        "• **任务** / `/jobs` — 运行中、排队中、失败与完成的 Job 列表",
                        "• **工作区** / `/ws` — 运行中的 Coder 开发工作区资源申请",
                        "• **看板** / `/url` — 获取当前最新免密手机看板直达链接",
                        "• **日志 <pod名>** / `/logs <pod名>` — 拉取指定 Pod 最近 35 行日志",
                        "• **订阅** / **退订** — 开启或关闭当前会话的主动告警推送",
                    ]
                ),
            },
            {"tag": "hr"},
            {
                "tag": "markdown",
                "content": "\n".join(
                    [
                        "**二、自动推送通知规则**",
                        f"• 🚨 **占卡空跑**：单卡连续 **{int(cfg.get('idle_minutes', 15))} 分钟** 算力 `< {int(cfg.get('idle_util_threshold', 10))}%`（恢复后通知）",
                        "• ❌ **任务/Pod 异常**：Job 失败、OOMKilled / CrashLoopBackOff / Error、容器重启增加",
                        f"• ⏳ **排队超时**：Pod 处于 Pending 超过 **{int(cfg.get('pending_minutes', 30))} 分钟**",
                        "• ✅ **任务完成**：运行/排队中的 Job 变为完成",
                        f"• 🌡️ **硬件/采集异常**：GPU 温度 `>= {int(cfg.get('temp_threshold_c', 85))}°C` 或遥测连续 3 轮失败",
                        f"• 📊 **定时巡检**：每天 **{', '.join(f'{h:02d}:00' for h in (cfg.get('daily_summary_hours') or []))}** 发总览日报",
                        "• 🔗 **链接变动**：隧道重启换域名时自动推新链接",
                    ]
                ),
            },
        ]
        return self.build_rich_card(
            title="集群监控机器人 · 使用说明",
            elements=elements,
            template="indigo",
            note=f"同类告警冷却 {int(cfg.get('cooldown_minutes', 30))} 分钟防刷屏",
        )

    # ---------- Inbound message & bot menu handlers ----------

    def _dispatch_command(self, cmd: str, arg: str = "", chat_id: str = "") -> dict[str, Any]:
        if cmd in ("", "状态", "总览", "/status", "status", "s"):
            st = self.fetch_status(refresh=True)
            return self.format_status_card(st)
        if cmd in ("卡", "gpu", "/gpu", "g"):
            st = self.fetch_status(refresh=True)
            return self.format_gpu_card(st)
        if cmd in ("任务", "jobs", "/jobs", "job", "j"):
            st = self.fetch_status(refresh=False)
            return self.format_jobs_card(st)
        if cmd in ("工作区", "ws", "/ws", "workspace"):
            st = self.fetch_status(refresh=False)
            return self.format_workspaces_card(st)
        if cmd in ("看板", "链接", "url", "/url", "web"):
            url = self.get_public_url()
            if url:
                return self.build_card(
                    "📱 集群实时看板（免密直达）",
                    f"点击下方按钮即可在飞书内直接打开（无需密码）：\n`{url}`",
                    template="blue",
                )
            return self.build_card(
                "⚠️ 暂未检测到公网隧道",
                "当前 `cloudflared` 隧道尚未就绪或离线，请稍后再试。",
                template="orange",
                include_dashboard_btn=False,
            )
        if cmd in ("日志", "logs", "/logs", "log"):
            if not arg:
                st = self.fetch_status(refresh=False)
                pods = [p["name"] for p in (st.get("pods") or []) if p.get("phase") == "Running"][:10]
                tip = "\n".join(f"- `{name}`" for name in pods) or "（当前无运行中 Pod）"
                return self.build_card(
                    "📄 查看 Pod 日志",
                    f"请发送 `日志 <pod名>`，当前运行中的 Pod：\n{tip}",
                    template="blue",
                )
            ok, text = self.fetch_logs(arg, tail=35)
            if ok:
                snippet = text[-3200:] if len(text) > 3200 else (text or "（日志为空）")
                return self.build_card(f"📄 日志：{arg}", f"```\n{snippet}\n```", template="blue")
            return self.build_card(f"❌ 获取日志失败：{arg}", f"原因：`{text}`", template="red")
        if cmd in ("订阅", "/sub", "sub") and chat_id:
            self.store.add_chat(chat_id)
            return self.build_card("✅ 已开启主动异常推送", "本会话将接收 GPU 空跑、任务失败/完成、Pod 异常及最新看板链接推送。", template="green")
        if cmd in ("退订", "/unsub", "unsub") and chat_id:
            self.store.remove_chat(chat_id)
            return self.build_card("🔕 已关闭主动推送", "本会话不再接收自动告警，但你仍可随时发指令查询。", template="grey")
        return self.format_help_card()

    def handle_menu(self, data: P2ApplicationBotMenuV6) -> None:
        try:
            ev = data.event
            if not ev or not ev.event_key or not ev.operator or not ev.operator.operator_id:
                return
            open_id = ev.operator.operator_id.open_id or ""
            key = ev.event_key.strip().lower()
            if not open_id:
                return
            log(f"Received bot menu click event_key={key!r} open_id={open_id}")
            card = self._dispatch_command(key)
            self.send_card_to_open_id(open_id, card)
        except Exception as e:
            log(f"handle_menu error: {type(e).__name__}: {e}")

    def handle_message(self, data: P2ImMessageReceiveV1) -> None:
        try:
            event = data.event
            if not event or not event.message:
                return
            msg = event.message
            msg_id = msg.message_id or ""
            chat_id = msg.chat_id or ""
            if not msg_id or not chat_id:
                return

            with self._seen_lock:
                if msg_id in self._seen_msgs:
                    return
                self._seen_msgs.append(msg_id)

            # Auto-subscribe the chat on first interaction
            newly_added = self.store.add_chat(chat_id)
            if newly_added:
                log(f"Auto-subscribed chat_id={chat_id}")

            raw_text = ""
            if msg.message_type == "text" and msg.content:
                try:
                    raw_text = (json.loads(msg.content).get("text") or "").strip()
                except Exception:
                    raw_text = ""
            # Strip @mentions like @_user_1
            clean = re.sub(r"@_user_\d+", "", raw_text).strip()
            parts = clean.split(maxsplit=1)
            cmd = (parts[0].lower() if parts else "")
            arg = (parts[1].strip() if len(parts) > 1 else "")

            log(f"Received command cmd={cmd!r} arg={arg!r} chat_id={chat_id}")
            card = self._dispatch_command(cmd, arg, chat_id=chat_id)
            self.reply_card(msg_id, card)
        except Exception as e:
            log(f"handle_message error: {type(e).__name__}: {e}")

    # ---------- Alert & tunnel monitor loop ----------

    def _can_alert(self, key: str, cooldown_sec: float) -> bool:
        now = time.time()
        last = self._cooldown.get(key, 0.0)
        if now - last < cooldown_sec:
            return False
        self._cooldown[key] = now
        return True

    def check_once(self) -> None:
        # 1. Watch tunnel URL changes
        cur_url = self.get_public_url()
        if cur_url and cur_url != self._last_public_url:
            prev = self._last_public_url
            self._last_public_url = cur_url
            if prev is not None:
                log(f"Tunnel URL changed -> {cur_url}")
                self.broadcast_card(
                    self.build_card(
                        "🔗 集群看板公网链接已更新",
                        f"隧道重连后已分配新地址（免密直达）：\n`{cur_url}`",
                        template="blue",
                    )
                )
            else:
                log(f"Initial tunnel URL detected -> {cur_url}")

        # 2. Fetch cluster status
        try:
            st = self.fetch_status(refresh=False)
        except Exception as e:
            log(f"fetch_status failed: {e}")
            return

        if not st.get("updated"):
            return

        cfg = self.store.alerts
        idle_util_th = float(cfg.get("idle_util_threshold", 10.0))
        idle_sec_th = float(cfg.get("idle_minutes", 15)) * 60.0
        pending_sec_th = float(cfg.get("pending_minutes", 30)) * 60.0
        temp_th = float(cfg.get("temp_threshold_c", 85.0))
        cooldown_sec = float(cfg.get("cooldown_minutes", 30)) * 60.0
        summary_hours = set(cfg.get("daily_summary_hours") or [])

        pods = st.get("pods") or []
        jobs = st.get("jobs") or []
        now = time.time()

        # First round: establish baseline without spamming historical states
        if not self._baseline_ready:
            for j in jobs:
                self._last_job_status[j["name"]] = j.get("status", "")
            for p in pods:
                self._last_pod_restarts[p["name"]] = int(p.get("restarts") or 0)
                self._last_pod_reason[p["name"]] = p.get("reason") or ""
            self._baseline_ready = True
            log(f"Baseline initialized ({len(pods)} pods, {len(jobs)} jobs)")
            return

        # 3. Job status transitions (Failed / Complete)
        for j in jobs:
            name = j["name"]
            cur = j.get("status", "")
            prev = self._last_job_status.get(name)
            self._last_job_status[name] = cur
            if prev == cur:
                continue
            proj = j.get("project") or "未识别项目"
            script = j.get("script") or "-"
            completed_ts = parse_iso(j.get("completed"))
            just_finished = prev is None and completed_ts is not None and (now - completed_ts) <= 300

            if cur == "失败" and (prev is not None or just_finished):
                self.broadcast_card(
                    self.build_rich_card(
                        title=f"❌ Job 失败 · [{proj}]",
                        elements=[
                            {
                                "tag": "div",
                                "fields": [
                                    self._field("来源项目", f"**{proj}**"),
                                    self._field("Job 名称", f"`{name}`"),
                                    self._field("提交脚本", f"`{script}`", short=False),
                                    self._field("状态变更", f"`{prev or '新建'}` → <font color='red'>**失败**</font>"),
                                    self._field("运行时长", f"**{fmt_duration(j.get('duration_sec'))}**"),
                                ],
                            }
                        ],
                        template="red",
                        note=f"队列 {j.get('queue') or '-'} · 可回复「日志 <pod名>」排查原因",
                    )
                )
            elif cur == "完成" and (prev in ("运行", "等待") or just_finished):
                self.broadcast_card(
                    self.build_rich_card(
                        title=f"✅ Job 已完成 · [{proj}]",
                        elements=[
                            {
                                "tag": "div",
                                "fields": [
                                    self._field("来源项目", f"**{proj}**"),
                                    self._field("Job 名称", f"`{name}`"),
                                    self._field("提交脚本", f"`{script}`", short=False),
                                    self._field("总耗时", f"**{fmt_duration(j.get('duration_sec'))}**"),
                                    self._field("队列", f"{j.get('queue') or '-'}"),
                                ],
                            }
                        ],
                        template="green",
                        note="任务已正常结束，GPU 资源已释放",
                    )
                )

        # 4. Pod anomalies, restarts, pending timeout, GPU idle, high temp, telemetry failure
        active_card_keys: set[str] = set()
        for p in pods:
            pname = p["name"]
            phase = p.get("phase") or ""
            reason = p.get("reason") or ""
            restarts = int(p.get("restarts") or 0)
            prev_restarts = self._last_pod_restarts.get(pname, restarts)
            prev_reason = self._last_pod_reason.get(pname, "")
            self._last_pod_restarts[pname] = restarts
            self._last_pod_reason[pname] = reason

            # 4a. Container restarts increased
            if restarts > prev_restarts and self._can_alert(f"restart:{pname}", cooldown_sec):
                self.broadcast_card(
                    self.build_card(
                        f"⚠️ Pod 发生重启：{pname}",
                        f"- **重启次数**：`{prev_restarts}` → **{restarts}**\n- **原因**：`{reason or '未知'}`\n- **节点**：`{p.get('node') or '-'}`\n- 可回复 `日志 {pname}` 查看最近日志。",
                        template="red",
                    )
                )

            # 4b. Bad pod reason newly appeared
            if reason and reason != prev_reason and any(b in reason for b in BAD_POD_REASONS):
                if self._can_alert(f"reason:{pname}:{reason}", cooldown_sec):
                    msg_snip = (p.get("message") or "")[:200]
                    self.broadcast_card(
                        self.build_card(
                            f"❌ Pod 异常：{pname}",
                            f"- **异常状态**：`{reason}`\n- **节点**：`{p.get('node') or '-'}`\n- **详情**：{msg_snip or '无'}",
                            template="red",
                        )
                    )

            # 4c. Pending timeout
            if phase == "Pending":
                created_ts = parse_iso(p.get("created"))
                if created_ts and (now - created_ts) >= pending_sec_th:
                    if self._can_alert(f"pending:{pname}", cooldown_sec * 2):
                        wait_s = fmt_duration(now - created_ts)
                        self.broadcast_card(
                            self.build_card(
                                f"⏳ Pod 排队超时：{pname}",
                                f"- **已等待**：`{wait_s}`（阈值 {int(pending_sec_th // 60)} 分钟）\n- **申请 GPU**：`{p.get('gpu', 0)}` 张 · **队列**：`{p.get('queue') or '-'}`\n- **调度信息**：`{reason or '等待资源'}` {(p.get('message') or '')[:160]}",
                                template="orange",
                            )
                        )

            # 4d. Running GPU pod checks
            if phase == "Running" and p.get("gpu", 0) > 0:
                errs = p.get("errors") or []
                if errs:
                    self._telemetry_fail_streak[pname] = self._telemetry_fail_streak.get(pname, 0) + 1
                    if self._telemetry_fail_streak[pname] >= 3 and self._can_alert(f"tel:{pname}", cooldown_sec):
                        self.broadcast_card(
                            self.build_card(
                                f"⚠️ GPU 遥测采集失败：{pname}",
                                f"- **节点**：`{p.get('node') or '-'}`\n- **连续失败**：`{self._telemetry_fail_streak[pname]}` 轮\n- **错误**：`{'; '.join(errs)[:200]}`",
                                template="orange",
                            )
                        )
                else:
                    self._telemetry_fail_streak[pname] = 0

                for c in p.get("cards") or []:
                    uuid = c.get("uuid") or f"idx-{c.get('index', '?')}"
                    ckey = f"{pname}:{uuid}"
                    active_card_keys.add(ckey)
                    util = c.get("util")
                    temp = c.get("temp")

                    # GPU idle detection
                    if util is not None and util < idle_util_th:
                        since = self._idle_since.setdefault(ckey, now)
                        if (now - since) >= idle_sec_th and self._can_alert(f"idle:{ckey}", cooldown_sec):
                            self._idle_alerted.add(ckey)
                            used_gb = round(c["used"] / 1024.0, 1) if c.get("used") is not None else "-"
                            tot_gb = round(c["total"] / 1024.0, 1) if c.get("total") is not None else "-"
                            proj = p.get("project") or "未识别项目"
                            script = p.get("script") or "-"
                            self.broadcast_card(
                                self.build_rich_card(
                                    title=f"🚨 占卡空跑告警 · [{proj}]",
                                    elements=[
                                        {
                                            "tag": "div",
                                            "fields": [
                                                self._field("来源项目", f"**{proj}**"),
                                                self._field("节点 / 卡", f"{p.get('node') or '-'} · GPU{c.get('index', '?')}"),
                                                self._field("Pod / 脚本", f"`{pname}`\n<font color='grey'>{script}</font>", short=False),
                                                self._field("连续低负载", f"<font color='red'>**{fmt_duration(now - since)}**</font> (<{int(idle_util_th)}%)"),
                                                self._field("当前读数", f"算力 **{int(util)}%** · 显存 {used_gb}/{tot_gb}G · {c.get('power') or '-'}W"),
                                            ],
                                        }
                                    ],
                                    template="orange",
                                    note="建议检查是否卡死或已跑完未释放，避免白占卡时",
                                )
                            )
                    elif util is not None and util >= idle_util_th:
                        self._idle_since.pop(ckey, None)
                        if ckey in self._idle_alerted:
                            self._idle_alerted.discard(ckey)
                            self.broadcast_card(
                                self.build_card(
                                    f"🟢 占卡负载已恢复：{pname}",
                                    f"- **节点 / 卡**：`{p.get('node') or '-'}` · `GPU{c.get('index', '?')}`\n- **当前算力利用率**：`{int(util)}%`",
                                    template="green",
                                )
                            )

                    # High temperature
                    if temp is not None and temp >= temp_th and self._can_alert(f"temp:{ckey}", cooldown_sec):
                        self.broadcast_card(
                            self.build_card(
                                f"🌡️ GPU 高温告警：{pname}",
                                f"- **节点 / 卡**：`{p.get('node') or '-'}` · `GPU{c.get('index', '?')}`\n- **当前温度**：**{int(temp)}°C**（阈值 {int(temp_th)}°C）",
                                template="red",
                            )
                        )

        # Clean up idle tracking for finished pods
        for stale in list(self._idle_since):
            if stale not in active_card_keys:
                self._idle_since.pop(stale, None)
                self._idle_alerted.discard(stale)

        # 5. Scheduled daily admin summary
        if summary_hours:
            dt = datetime.datetime.now()
            skey = f"{dt.strftime('%Y-%m-%d')}-{dt.hour}"
            if dt.hour in summary_hours and dt.minute == 0 and self._last_summary_key != skey:
                self._last_summary_key = skey
                self.broadcast_card(self.format_status_card(st, title=f"📊 每日用卡晨报（{dt.strftime('%H:%M')}）"))

    def monitor_loop(self) -> None:
        log(f"Alert monitor thread started (interval={self.poll_seconds}s)")
        while True:
            try:
                self.check_once()
            except Exception as e:
                log(f"monitor_loop error: {type(e).__name__}: {e}")
            time.sleep(self.poll_seconds)

    def run_forever(self) -> None:
        threading.Thread(target=self.monitor_loop, daemon=True).start()

        event_handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self.handle_message)
            .register_p2_application_bot_menu_v6(self.handle_menu)
            .build()
        )
        ws_client = lark.ws.Client(
            self.store.data["app_id"],
            self.store.data["app_secret"],
            event_handler=event_handler,
            log_level=lark.LogLevel.INFO,
        )
        log("Starting Feishu WebSocket long-connection client...")
        ws_client.start()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--dashboard-url", default=os.environ.get("CLUSTER_DASHBOARD_URL", "http://127.0.0.1:8877"))
    ap.add_argument("--tunnel-metrics-url", default=os.environ.get("CLUSTER_DASHBOARD_TUNNEL_METRICS", "http://127.0.0.1:20248"))
    ap.add_argument("--poll-seconds", type=int, default=30)
    args = ap.parse_args()

    store = ConfigStore(pathlib.Path(args.config))
    bot = ClusterFeishuBot(
        store=store,
        dashboard_url=args.dashboard_url,
        tunnel_metrics_url=args.tunnel_metrics_url,
        poll_seconds=args.poll_seconds,
    )
    bot.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
