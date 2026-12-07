# 集群账号 GPU 监控面板（Cluster Dashboard）

轻量级个人 GPU / Job / Coder 工作区监控面板。**核心 Web 面板零第三方依赖**（只需系统自带 Python 3 + `kubectl`），在自己的 Coder 工作区里 30 秒就能跑起来。

- **默认模式（必选）**：本地只监听 `127.0.0.1:8877`，通过 **Coder Ports（私有链接）** 或 **SSH 端口转发**访问。
- **可选扩展 1**：公网访问域名（支持 Cloudflare 临时域名或你自己的永久域名）。
- **可选扩展 2**：飞书机器人（私聊/群聊查卡 + 空转/失败/OOM/排队超时自动告警）。

---

## 一、30 秒快速上手（默认本地模式，零额外依赖）

### 1. 获取代码
在你的 Coder 工作区终端克隆本仓库（任意目录均可，推荐 `~/tools/szs-gpu-monitor`）：

```bash
mkdir -p ~/tools
git clone https://github.com/YihDu/szs-gpu-monitor.git ~/tools/szs-gpu-monitor
cd ~/tools/szs-gpu-monitor
```

### 2. 启动后台常驻服务
面板会自动读取 Coder 工作区内置的 `KUBE_USER_NAMESPACE`（或 `kubectl` 当前上下文命名空间），**不需要修改任何代码**：

```bash
./daemon.sh start
./daemon.sh status
```

看到类似输出即启动成功：
```text
WEB:    RUNNING (pid=..., ns=user-你的账号, url=http://127.0.0.1:8877)
TUNNEL: STOPPED (mode=off)
FEISHU: STOPPED (optional)
```

> 如需临时前台调试，也可以直接运行 `./start.sh --port 8877`。

### 3. 打开网页查看（二选一）

- **方式 A：Coder Ports 私有代理（推荐，无需一直连 SSH）**
  1. 打开 Coder 网页控制台，进入你当前的工作区；
  2. 在 **Ports（端口）** 页面添加端口 `8877`，权限选 **Private（仅自己可见）**；
  3. 点击生成的 HTTPS 链接，收藏到 Mac / 手机浏览器即可随时访问。
- **方式 B：SSH 本地端口转发**
  在自己电脑终端执行：
  ```bash
  ssh -L 8877:127.0.0.1:8877 <你的工作区SSH别名>
  ```
  然后浏览器打开 `http://127.0.0.1:8877/`。

---

## 二、可选配置：外置配置文件说明

**所有可选功能（域名 Tunnel / 飞书机器人）都通过同一个外置配置文件管理**，路径默认在代码目录之外（避免误提交或分享泄露）：

```text
~/.local/state/cluster-dashboard/config.json
```

首次启用任一可选功能时，从模板复制一份并设好权限：

```bash
mkdir -p ~/.local/state/cluster-dashboard
cp config.example.json ~/.local/state/cluster-dashboard/config.json
chmod 600 ~/.local/state/cluster-dashboard/config.json
```

---

## 三、可选扩展 1：公网访问域名（临时域名 / 永久域名）

如果你希望不走 Coder 登录/SSH，直接通过公网 HTTPS 链接在手机上免密看看板，可按需开启 Cloudflare Tunnel。

### 1. 安装 `cloudflared`（仅需一次）
```bash
mkdir -p ~/.local/bin
curl -fsSL https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 \
  -o ~/.local/bin/cloudflared
chmod +x ~/.local/bin/cloudflared
```

### 2. 生成一个随机访问路径 Token（强烈建议）
面板支持 `--path-token` 隐藏路径：外网访问必须带 `/d/<path_token>/`，否则返回 404（本机 `127.0.0.1` 直连不受影响）：
```bash
python3 -c "import secrets; print(secrets.token_urlsafe(18))"
```

### 3. 二选一配置模式

#### 选项 3A：临时域名（Quick Tunnel，免费、无需自己有域名）
编辑 `~/.local/state/cluster-dashboard/config.json`：
```json
{
  "tunnel_mode": "quick",
  "path_token": "把上一步生成的随机token填这里"
}
```
重启并查看生成的随机网址：
```bash
./daemon.sh restart
./daemon.sh status
# 会输出：TUNNEL: RUNNING (pid=..., mode=quick, url=https://xxx.trycloudflare.com/d/<token>/)
```
*(注：临时域名在 tunnel 重启后会变化；如果同时配了飞书机器人，机器人会自动推送新链接。)*

#### 选项 3B：永久固定域名（Named Tunnel，需要你自己在 Cloudflare 托管的域名）
1. 在 Cloudflare Zero Trust 控制台创建一条 Tunnel，复制它的 **Tunnel Token**；
2. 在该 Tunnel 的 Public Hostname 里将你的固定域名（如 `https://gpu.yourdomain.com`）指向 `http://127.0.0.1:8877`；
3. 编辑 `~/.local/state/cluster-dashboard/config.json`：
   ```json
   {
     "tunnel_mode": "named",
     "tunnel_token": "你的Cloudflare_Tunnel_Token",
     "public_base_url": "https://gpu.yourdomain.com",
     "path_token": "把随机token填这里"
   }
   ```
4. 重启生效：
   ```bash
   ./daemon.sh restart
   ./daemon.sh status
   ```

> **关闭 Tunnel**：把 `tunnel_mode` 改回 `"off"`（或清空 `tunnel_token` 与 `path_token`）并 `./daemon.sh restart` 即可。

---

## 四、可选扩展 2：飞书机器人（查卡 + 自动告警）

不配置 `app_id` / `app_secret` 时，飞书模块会自动跳过，不影响 Web 面板使用。

### 1. 安装飞书 SDK（独立 `.venv`，不污染系统 Python）
```bash
cd ~/tools/szs-gpu-monitor
python3 -m venv .venv
.venv/bin/pip install -r requirements-feishu.txt
```

### 2. 在飞书开放平台创建自建应用
1. 打开飞书开放平台创建一个企业自建应用，启用 **机器人** 能力；
2. 权限管理开通：`im:message`、`im:message:send_as_bot`、`im:message.p2p_msg:readonly`、`im:message.group_at_msg:readonly`；
3. 事件订阅选择 **使用长连接接收事件（WebSocket）**（无需公网回调地址），添加事件 `im.message.receive_v1`；
4. 发布应用版本，记录 **App ID** 和 **App Secret**。

### 3. 填入配置并重启
编辑 `~/.local/state/cluster-dashboard/config.json`：
```json
{
  "app_id": "cli_xxxxxxxx",
  "app_secret": "xxxxxxxxxxxxxxxx",
  "alerts": {
    "idle_util_threshold": 10,
    "idle_minutes": 15,
    "pending_minutes": 30,
    "temp_threshold_c": 85,
    "cooldown_minutes": 30,
    "daily_summary_hours": [9, 21]
  }
}
```
重启服务：
```bash
./daemon.sh restart
./daemon.sh status
```
在飞书里给机器人发 **`帮助`** 查看所有指令，发 **`订阅`** 开启当前会话的自动告警（支持 `状态`、`卡`、`任务`、`工作区`、`看板`、`日志 <pod名>` 等）。

---

## 五、常用运维命令与环境变量

```bash
./daemon.sh start      # 启动（幂等，已运行不会重复起）
./daemon.sh status     # 查看 Web / Tunnel / Feishu 状态与访问地址
./daemon.sh restart    # 重启全部组件（改代码或改 config.json 后执行）
./daemon.sh stop       # 停止全部组件
./daemon.sh rotate     # 手动触发日志轮转（默认单文件 >5MiB 自动轮转，保留 3 份）
```

常用环境变量（均可选，按需覆盖默认值）：

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `CLUSTER_DASHBOARD_PORT` | `8877` | Web 监听端口（始终绑定 `127.0.0.1`） |
| `KUBE_USER_NAMESPACE` | 自动检测 | 监控的 K8s 命名空间 |
| `CLUSTER_DASHBOARD_INTERVAL` | `15` | 有人看页面时的采样间隔（秒） |
| `CLUSTER_DASHBOARD_IDLE_INTERVAL` | `60` | 无人看页面时的自动降频间隔（秒） |
| `CLUSTER_DASHBOARD_IDLE_AFTER` | `120` | 多久无前端访问后切入空闲降频（秒） |
| `CLUSTER_DASHBOARD_TUNNEL_MODE` | 自动判断 | 强制指定 `off` / `quick` / `named` |
| `CLUSTER_DASHBOARD_CONFIG` | `~/.local/state/cluster-dashboard/config.json` | 外置配置文件路径 |

---

## 六、更新与分享

- **后续更新**：在仓库目录执行 `git pull && ./daemon.sh restart` 即可，外置配置 `~/.local/state/cluster-dashboard/config.json` 与历史数据 `var/history.db` 均不受影响。
- **分享给其他同事**：直接把本仓库地址发给对方，按「一、30 秒快速上手」在各自工作区运行即可。

> **安全提醒**：看板包含查看 Pod 日志与停止自己命名空间下 Job 的功能。**不要**把带自己 `path_token` 的公网链接或 `~/.local/state/cluster-dashboard/config.json` 发给不信任的人。

---

## 七、目录结构与功能边界

- [server.py](server.py)：后端采集与 HTTP API（自动降频采样 + SQLite 历史持久化到 `var/history.db`）
- `static/`：`index.html`、`app.js`、`style.css`（原生静态前端，支持 15m/1h 均载趋势、逐卡热度矩阵、Pod 日志抽屉、明暗主题）
- [daemon.sh](daemon.sh)：基于 `tmux`（无 `tmux` 时回退 `nohup`）的守护进程与日志轮转脚本
- [feishu_bot.py](feishu_bot.py)：可选飞书长连接机器人与告警引擎
- [config.example.json](config.example.json)：可选配置模板
- 更多细节参考 [docs/CLUSTER_GUIDE.md](docs/CLUSTER_GUIDE.md) 与 [docs/DESIGN.md](docs/DESIGN.md)
