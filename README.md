# mihomo-proxy-pool

面向多出口检索与抓取链路（如 [`web-research-mcp`](https://github.com/NatsUIJM/web-research-mcp)、[`scholar-hub-mcp`](https://github.com/NatsUIJM/scholar-hub-mcp) 及任意按出口 IP 限流的客户端）的本地多出口代理池方案。

本仓库定位为 **Agent 可按 `README.md` 装配的解决方案**，不附带第三方内核源码或二进制，也不包含任何个人订阅、节点列表或运行态数据。

## 架构与端口约定

```text
自备 Clash YAML 订阅（~/.config/clash/*.yaml）
        │
        ▼  derive_pool.py（按出口 IP 去重 / 剔除信息伪节点 / 哈希稳定抽样）
~/.config/mihomo/runtime.yaml
        │
        ▼  MetaCubeX/mihomo (独立运行，不干扰系统代理 7890)
        ├── 127.0.0.1:17700   全局 mixed-port 兜底出口
        ├── 127.0.0.1:19090   External Controller REST API（热重载 / 测速）
        └── 127.0.0.1:21000+i 每节点独占 mixed listener（1 端口 = 1 出口 IP）
                │
                ├──► 下游并发直连（如 Exa Gateway hedged request / Jina Reader X-Proxy-Url）
                └──► rotate_slots_proxy.py
                       ├── 127.0.0.1:17800  按连接轮换 HTTP/HTTPS CONNECT 代理
                       └── 127.0.0.1:17811  控制口（GET /state、POST /drain）
```

### 与配套仓库的协作约定

- **常规检索方案**：[`NatsUIJM/web-research-mcp`](https://github.com/NatsUIJM/web-research-mcp) — 其 `exa-gateway` 与 `web-research` MCP 默认读取 `~/.config/mihomo/runtime.yaml`（`21000+i` 独立出口）与 `127.0.0.1:17800` / `17700` 兜底代理。
- **学术检索方案**：[`NatsUIJM/scholar-hub-mcp`](https://github.com/NatsUIJM/scholar-hub-mcp) — 其全文/专利抓取链通过本地 Jina Reader + 本池多出口绕过单 IP 限流。

## 外部依赖版本指定（不含源码）

| 组件 | 上游仓库 | 锁定版本 | 获取方式 |
|---|---|---|---|
| **mihomo** (Clash Meta 内核) | https://github.com/MetaCubeX/mihomo | **`v1.19.32`** | 从 GitHub Releases 下载对应平台二进制至 `~/bin/mihomo` |
| Python 工具链 | [uv](https://github.com/astral-sh/uv) | Python `>=3.11`（推荐 `3.13`） | `uv sync` |

## Agent 安装与配置步骤

> 面向 Coding Agent / 运维自动化：按顺序执行以下步骤即可完成本地多出口代理池装配。

### 1. 安装锁定版本的 `mihomo`

从 `https://github.com/MetaCubeX/mihomo/releases/tag/v1.19.32` 下载与当前系统架构匹配的二进制（例如 macOS Apple Silicon 为 `mihomo-darwin-arm64-v1.19.32.gz`，Linux amd64 为 `mihomo-linux-amd64-v1.19.32.gz`），解压并放置到 `~/bin/mihomo`：

```bash
mkdir -p ~/bin ~/.config/mihomo ~/.config/clash
# 示例（macOS arm64，按实际平台替换文件名）：
curl -fL "https://github.com/MetaCubeX/mihomo/releases/download/v1.19.32/mihomo-darwin-arm64-v1.19.32.gz" \
  | gunzip > ~/bin/mihomo
chmod +x ~/bin/mihomo
~/bin/mihomo -v   # 期望包含 v1.19.32
```

### 2. 初始化 Python 环境

```bash
uv sync
# 如需使用 source_probe.py --exa 对候选免费源发真实 Exa 探针：
uv sync --extra probe
```

### 3. 配置自备 Clash 订阅源

将你的 Clash 格式 YAML 订阅放入 `~/.config/clash/`，并配置 `sources.txt`：

```bash
cp sources.txt.example sources.txt
# 编辑 sources.txt，每行填一个位于 ~/.config/clash/ 的文件名，第二列为可选抽样上限（默认 64）：
# provider_a.yaml 64
# provider_b.yaml 32
```

> 可选：接入新订阅源前，用 `uv run python source_probe.py <订阅URL或本地yaml>` 做可达率实测。

### 4. 派生 `runtime.yaml` 并启动 `mihomo`

```bash
uv run python derive_pool.py
cp scripts/mihomo-start.sh ~/.config/mihomo/start.sh
cp scripts/mihomo-stop.sh ~/.config/mihomo/stop.sh
chmod +x ~/.config/mihomo/start.sh ~/.config/mihomo/stop.sh

bash ~/.config/mihomo/start.sh
```

后续更新订阅后只需重新派生并热重载（无需重启 `mihomo`）：

```bash
uv run python derive_pool.py --reload
```

### 5. 延迟测活与启动轮换代理（`:17800`）

```bash
# 生成按延迟排序的 slots_live.txt（可选，未生成时轮换代理自动使用全部 21000+i 端口）
uv run python rank_slots.py --keep 40

# 前台调试启动轮换代理
uv run python rotate_slots_proxy.py
```

### 6. 常驻部署（macOS `launchd` 模板）

将 `deploy/launchd/com.example.mihomo.plist` 与 `deploy/launchd/com.example.rotate-slots.plist` 中的 `__HOME__`、`__PYTHON__`、`__PROJECT_DIR__`、`__LABEL__` 替换为实际绝对路径后，拷贝至 `~/Library/LaunchAgents/` 并 `launchctl bootstrap gui/$(id -u) <plist>`。

## 验证命令

```bash
# 1. 验证 mihomo 控制口
curl -s http://127.0.0.1:19090/version

# 2. 验证轮换代理状态（应返回 slots 数量与 active 数）
curl -s http://127.0.0.1:17811/state

# 3. 验证通过轮换出口访问外网（连续两次通常返回不同出口 IP）
curl -s --proxy http://127.0.0.1:17800 https://api.ipify.org && echo
curl -s --proxy http://127.0.0.1:17800 https://api.ipify.org && echo

# 4. 强制断开在途连接以立即换出口
curl -s -X POST http://127.0.0.1:17811/drain && echo
```

## 环境变量速查

| 变量 | 默认值 | 说明 |
|---|---|---|
| `MIHOMO_BIN` | `~/bin/mihomo` | `mihomo` 二进制路径 |
| `CLASH_DIR` | `~/.config/clash` | Clash 订阅 YAML 目录 |
| `MIHOMO_CONFIG` | `~/.config/mihomo/runtime.yaml` | 派生配置路径 |
| `PROXY_POOL_SOURCES` | （读 `sources.txt`） | 逗号分隔订阅源，如 `a.yaml:64,b.yaml:32` |
| `ROTATE_PORT` / `CONTROL_PORT` | `17800` / `17811` | 轮换代理端口 / 控制口 |
| `SLOTS_LIVE_FILE` | `./slots_live.txt` | 优选可用端口列表 |
| `ROTATE_COOLDOWN_SEC` | `300` | 失败端口冷却秒数 |

## 目录结构

```text
mihomo-proxy-pool/
├── derive_pool.py            # 多源 Clash 订阅合并、IP 去重与 21000+i 独占出口派生
├── rotate_slots_proxy.py     # HTTP/HTTPS CONNECT 轮换代理（:17800 + 控制口 :17811）
├── rank_slots.py             # 出口延迟探活并生成 slots_live.txt
├── source_probe.py           # 候选订阅源质量探针
├── sources.txt.example       # 订阅源清单模板
├── scripts/                  # mihomo 启停与订阅原子刷新模板
└── deploy/launchd/           # macOS launchd 常驻模板
```

## 免责声明

本仓库仅提供本地代理调度与配置派生工具，不提供任何代理节点、订阅地址或网络穿透服务。请使用者自备合规节点并遵守目标服务条款。
