# Antigravity Quota Monitor · Team Pool

自托管的 **Antigravity Ultra 拼车额度监控看板**。通过 Antigravity 原生 `Stop` 钩子在每轮对话结束时无感采集本地 Token 与模型步数统计，零常驻轮询进程，零聊天正文上传，搭配 Obsidian Prism 光学玻璃风格单文件看板。

![Obsidian Dark Preview](docs/preview-obsidian.png)
![Crystal Light Preview](docs/preview-crystal.png)

## 核心特性

- **零外部依赖栈**：后端仅使用 Python 标准库 + SQLite (`server.py`)；前端为单文件 HTML/CSS/SVG/JS (`index.html`)，无任何第三方 CDN 或构建步骤。
- **Obsidian Prism 光学界面**：
  - 支持 4 套实时切换的光学主题：**深空黑曜** (`obsidian`)、**暖炭玄岩** (`charcoal`)、**白昼冷晶** (`crystal`)、**暖白画册** (`alabaster`)。
  - **物理液体互动试管**：60fps 阻尼弹簧波浪液面与上升气泡，支持鼠标悬停倾斜、点击轻摇涟漪、上下拖拽直接校准水位。
  - 遥测分时面积曲线（带 SVG 激光准星定位）、切面水晶个人额度进度条、键帽式模型消耗标签、跨面板同成员联动高亮。
- **原生 Hook 零驻留采集**：
  - 挂载于 `~/.gemini/config/hooks.json` 的 `Stop` 钩子，无常驻后台守护进程。
  - **单步账号锁死防串号**：以 `(conversation_id, step_index)` 为主键绑定当下登录邮箱；中途切换私人谷歌号自动豁免计费，切回拼车号继续记账。
  - **Windows / 多端加固**：采用 `FileShare.ReadWrite` 共享读取与高性能头部正则解析（规避 PowerShell `ConvertFrom-Json` 大行异常），兼容 `antigravity` / `antigravity-ide` / `antigravity-cli` 以及 T3 Code 隔离目录（`~/.t3/userdata/providers/antigravity/*/antigravity-acp`），并在重装/上报时自动回补近期遗漏步骤。
- **同人多设备自动合算**：底层按设备 `member_id` 独立入库互不覆盖，看板汇总按昵称自动合并同一成员名下的多台电脑用量。
- **5h / 24h / 7d 多窗口与官方实测余量同步**：支持通过官方 `agy usage --output-format json` 自动同步真实剩余额度与刷新倒计时（支持 `Gemini Models` 与 `Claude and GPT models` 分组，兼容 T3 Code `usage-home` 凭据）；未安装 `agy` CLI 时自动回退为滑块/试管手工校准或默认估算。支持 2–12 人车位人均配额线。

## 快速部署（Docker Compose）

1. 克隆仓库并准备环境变量：

```bash
git clone https://github.com/Ayasesaki7/antigravity-quota-monitor.git
cd antigravity-quota-monitor
cp .env.example .env
# 编辑 .env，将 ROOM_KEY 改为你的强口令
```

2. 构建并启动服务：

```bash
docker compose up -d --build
```

默认仅监听 `127.0.0.1:8085`（可通过 `.env` 中的 `HOST_PORT` 调整）。建议在前面挂 Nginx / Caddy / OpenResty / Cloudflare Tunnel 并启用 HTTPS，因为客户端一键接入脚本会使用当前网页的 `https://your-domain` 作为上报地址。

### 本地直接运行（不用 Docker）

```bash
ROOM_KEY="your-strong-key" DATA_DIR="./data" PORT=8085 python3 server.py
```

## 客户端接入与兼容性说明

1. 浏览器打开部署好的看板，输入 `ROOM_KEY` 登录。
2. 点击右上角 **「接入本机客户端」**，填写显示昵称与拼车谷歌邮箱（可选；填写后切换非拼车邮箱自动豁免不计费，点击「存为本车默认」可让其他车友打开弹窗自动带出）。
3. 按平台复制页面生成的一键命令运行即可：
   - **Windows (PowerShell)**：拉取 `sync.ps1`，配置 `~/.gemini/config/hooks.json` 的 `Stop` 钩子并同步最近 6 小时账本。
   - **macOS / Linux**：拉取 `sync.py`，挂载同等原生 `Stop` 钩子并同步。

> [!NOTE]
> **客户端兼容性说明**：本方案依赖 Antigravity 原生 `Stop` 钩子并读取标准 `transcript.jsonl`。已支持官方 `antigravity` / `antigravity-ide` / `antigravity-cli`，以及 **T3 Code** 的隔离 Provider 目录（安装/卸载时会自动同步 `~/.t3/userdata/providers/antigravity/*/config/hooks.json` 并扫描其 `antigravity-acp/brain`；注意 T3 Code 场景下登录邮箱仍从官方 Antigravity 客户端存储读取，如仅在 T3 Code 内切换非拼车账号请同步切换官方客户端或手动暂停）。其他未挂载原生 Hook 或未写入标准 `transcript.jsonl` 的第三方封装客户端不会自动采集。

## 隐私与数据模型

- **绝不上传聊天正文**：`sync.ps1` / `sync.py` 仅在本地提取 `(hour_utc, model)` 维度的步数与 `input_tokens` / `cache_read_tokens` / `output_tokens` / `max_ctx_tokens` 汇总数字，以及（当本机安装官方 `agy` CLI 且当前为拼车号时）通过官方 `agy usage --output-format json` 读取的剩余额度百分比与刷新时间，不上传任何对话文本、思考过程、文件路径、凭据或工具参数。
- **鉴权方式**：所有看板读写与客户端上报接口通过 `Authorization: Bearer <ROOM_KEY>`（或首次打开看板 URL `?key=`）校验，服务端使用恒定时间比对（`hmac.compare_digest`）。

## HTTP API 概览

| 路径 | 方法 | 说明 |
| --- | --- | --- |
| `/` | `GET` | 看板页面 (`index.html`) |
| `/sync.ps1` | `GET` | Windows PowerShell 采集脚本 |
| `/sync.py` | `GET` | macOS / Linux Python 采集脚本 |
| `/healthz` | `GET` | 健康检查（返回 `{"ok": true}`，无需口令） |
| `/api/summary?window=5h\|24h\|7d` | `GET` | 获取合并后的车队汇总、分时曲线与成员明细 |
| `/api/report` | `POST` | 客户端单设备小时桶增量/快照上报 |
| `/api/meta` | `POST` | 更新车位人数、校准 5h/7d 剩余水位、默认拼车邮箱 |
| `/api/member/pause` | `POST` | 暂停或恢复成员（含多设备 `member_ids`）记账 |
| `/api/member/delete` | `POST` | 删除成员/设备及对应统计桶 |

## License

[MIT](LICENSE)
