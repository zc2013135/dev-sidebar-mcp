# dev-sidebar-mcp

[![tests](https://github.com/zc2013135/MCP-codeside/actions/workflows/test.yml/badge.svg)](https://github.com/zc2013135/MCP-codeside/actions/workflows/test.yml)
[![license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![python](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/)

给 Cube Agent（或任何 MCP 客户端）用的**只读项目侧栏** MCP Server。只用 Python 标准库，零第三方依赖。

它把项目状态卡、目录树、改动列表、单文件 diff、代码片段、正则搜索与上下文定位交给模型，让对话里能像 IDE 侧边栏一样查看当前项目。

![状态卡预览](assets/preview.svg)

## 项目简介

一个只读的「项目侧栏」MCP Server：单文件 Python、纯标准库，把“当前项目长什么样”变成模型可以直接调用的 8 个工具。

**解决什么问题**：让 AI 看代码时，它常常要先猜目录、猜文件名、反复读整份文件。把这些动作固化成工具后——状态卡、目录树、改动列表、单文件 diff、按行读取、正则搜索、带上下文的代码定位——模型一次调用就能拿到结构化结果，既省 token 也更少跑偏。

**典型场景**

- 让 AI 快速接手陌生仓库：先 `overview` / `sidebar`
- 改完代码核对影响面：`changes` + `diff`
- 找函数、常量、调用点：`locate` / `search`
- 远程服务器上的项目巡检：`supergateway` + nginx + token，手机端也能连

**不做什么**

- 不写文件、不执行 shell，全部只读
- 不提供自己的界面：MCP 只暴露工具，渲染发生在客户端对话框里
- 不含模型调用逻辑，不绑定某一家客户端

> 先说清楚边界：MCP 只能扩展**模型能调用的工具**，不能往 Cube Agent 的 WebUI 里插入面板、按钮或页面。这里的“侧栏”是指**数据**（文件树 / 改动 / diff），渲染仍发生在对话里。

## 文件

| 文件 | 说明 |
|---|---|
| `server.py` | MCP Server 本体，stdio 传输，单文件 |
| `mcp.json` | 可直接粘贴到 Cube Agent「导入配置」的示例 |
| `tests/test_server.py` | 端到端测试，零依赖，真实拉起进程跑 JSON-RPC |
| `tests/test_sdk_client.py` | 官方 MCP SDK 客户端集成测试（需要 `mcp>=2.0`） |

## 环境要求

- Python 3.9+（`python3 -V`）
- git 可选：有 git 时用 `git status` / `git diff`；没有 git 时改动列表回退为按 mtime 推断
- 协议：兼容 `initialize`（2024-11-05 / 2025-03-26 / 2025-06-18）与 `server/discover`（2026-07-28 起的现代握手）；Cube Agent 新版客户端走后者

## 三步接入 Cube Agent

1. 把 `server.py` 放到本机任意目录，记下绝对路径，例如 `/Users/you/mcp/dev-sidebar-mcp/server.py`。
2. 打开 **设置 → 助手与能力 → 工具服务 → MCP → 新增**，点右上角 **导入配置** 粘贴下面的 JSON（或手填命令、参数、环境变量）：

```json
{
  "mcpServers": {
    "dev-sidebar": {
      "command": "python3",
      "args": ["/Users/you/mcp/dev-sidebar-mcp/server.py"],
      "env": {
        "DEV_SIDEBAR_ROOT": "/Users/you/your-project",
        "PYTHONUNBUFFERED": "1"
      }
    }
  }
}
```

3. 保存后进详情页点刷新，应看到 8 个工具。聊天里打开 **工具 → 选择工具 → MCP 服务 · 仅当前对话**，启用 `dev-sidebar`，然后直接说“看一下当前项目状态”。

`DEV_SIDEBAR_ROOT` 是这个服务的默认项目根目录；不配也行，但每次调用就要让模型带上 `path` 参数。

## 远程部署（HTTP + Bearer token）

默认走 stdio，只在本机用不需要开端口。要让手机或其他设备连，可用 `supergateway` 把 stdio 转成 Streamable HTTP，再套一层 nginx 做 token 校验。

```bash
export DEV_SIDEBAR_ROOT=/opt/dev-sidebar-mcp
export DEV_SIDEBAR_LOCK=1   # 关键：锁死可访问目录

npx -y supergateway --stdio "python3 /opt/dev-sidebar-mcp/server.py" \
  --outputTransport streamableHttp --host 127.0.0.1 --port 8765 --streamableHttpPath /mcp \
  --stateful false
```

`--stateful false` 很关键：网关默认是有状态的，重启后旧会话全部失效，客户端再发 `tools/list` 会拿到 404（有的客户端会把它显示成 `-32601`）。无状态模式每个请求单独拉起子进程并自动初始化，重启后不会留下这种残留状态。

nginx 只加一个 location（token 换成你自己的随机串）：

```nginx
location /dev-sidebar/ {
    if ($http_authorization != "Bearer YOUR_TOKEN") { return 401; }
    proxy_pass http://127.0.0.1:8765/;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_buffering off;
    proxy_read_timeout 3600s;
}
```

客户端地址填 `https://你的域名/dev-sidebar/mcp`，请求头加 `Authorization: Bearer YOUR_TOKEN`。

**token 文件不要放在 `DEV_SIDEBAR_ROOT` 目录里**（模型能通过 `read` 读到它），建议放在服务目录之外并 `chmod 600`。

**务必打开 `DEV_SIDEBAR_LOCK=1`**：否则任何能访问到端点的人都能用 `path` 参数读取服务器上的任意目录（本服务以运行用户身份读取，root 下就是整台机器）。

## 工具清单

| 工具 | 作用 | 关键参数 |
|---|---|---|
| `sidebar` | **状态卡**：分支/文件数/体积 + 目录结构 + 改动列表，一次调用看清项目 | `path` `depth` `max_entries` `max_changes` |
| `locate` | **代码定位**：正则搜索 + 命中行上下文，按文件分组，适合找函数/调用点 | `query` `include` `max_files` `max_matches` `context` |
| `overview` | 概览：统计、最近修改、顶层条目 | `path` |
| `tree` | 目录树，自动跳过 `.git`、`node_modules`、虚拟环境、构建产物 | `path` `depth` `max_entries` |
| `changes` | 改动列表：git porcelain → git 普通 status → mtime 三级回退 | `path` `limit` `minutes` |
| `diff` | 单文件 diff；未跟踪文件按新增内容展示 | `path` `file` `staged` `max_chars` |
| `read` | 按行范围读文本，带行号 | `path` `file` `start_line` `max_lines` |
| `search` | 正则搜索，返回 `文件:行号: 内容` | `path` `query` `include` `max_results` |

所有工具只读，不改文件、不执行 shell，调用一律受 `path` 根目录约束（越界路径直接报错）。

## 本地自测

```bash
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{}}}' \
  '{"jsonrpc":"2.0","method":"notifications/initialized","params":{}}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
| python3 server.py
```

应输出两行 JSON：`initialize` 结果（含 `capabilities.tools`）、`tools/list`（8 个工具）。日志全部写 stderr，stdout 只放协议消息。

## 运行测试

零依赖的端到端测试：

```bash
python3 tests/test_server.py
```

会临时建一个示例项目（含 git 仓库、node_modules、二进制文件），逐条校验握手、工具清单、状态卡、目录树、定位、搜索、读取、越界拒绝、坏 JSON 等，最后打印 `通过 N/N`。

想验证与官方 MCP SDK 的兼容性：

```bash
pip install "mcp>=2.0"
python tests/test_sdk_client.py
```

用官方 `ClientSession` 通过 stdio 拉起 `server.py`，校验握手、工具清单、状态卡与错误返回。

CI 在每次 push 与 PR 时自动跑 Python 3.9 / 3.10 / 3.13 三档（见 `.github/workflows/test.yml`），其中 3.13 额外执行上面这个 SDK 集成测试。

## 自己加工具

1. 在 `TOOLS` 里加一条声明（`name`、`description`、`inputSchema`）。
2. 写一个 `tool_xxx(args) -> str` 函数，返回 Markdown 文本即可。
3. 把函数注册进 `HANDLERS`。

服务端已统一处理：参数不是对象、抛 `ValueError`、任意异常都会变成 `isError: true` 的工具结果，不会打断连接；未知方法回 `-32601`，非法 JSON 回 `-32700`。

## 常见问题

**提示零工具或连接失败**：先按上面的命令手工跑一遍，确认 `python3` 能找到脚本；Cube Agent 的 stdio MCP 里 `command` 必须是本机可执行文件，找不到就把 `python3` 换成绝对路径（`which python3` 的结果，Windows 用 `python.exe` 全路径）。

**分支显示未知**：精简版 git 的 `branch` 输出没有 `*` 标记，代码已兼容；仍失败说明该目录不是仓库。

**改动列表是 mtime 模式**：说明 git 不可用或不支持 `status --porcelain`，此时只按修改时间推断，不含内容差异。

**大仓库很慢**：`tree` / `search` 有上限（默认 200 条 / 50 命中 / 扫描 2 万个文件），先指定子目录再看。

## 许可

MIT，见 [LICENSE](LICENSE)。
