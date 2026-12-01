#!/bin/bash
# 打印可直接粘贴到 Cube Agent「MCP → 导入配置」的 JSON（含当前 token）
set -euo pipefail
TOKEN_FILE=${TOKEN_FILE:-/opt/dev-sidebar-mcp/.mcp-token}
TOKEN=$(cat "$TOKEN_FILE")
cat <<JSON
{
  "mcpServers": {
    "dev-sidebar": {
      "type": "http",
      "url": "https://st.momoniu.cn/dev-sidebar/mcp",
      "headers": {
        "Authorization": "Bearer ${TOKEN}"
      }
    }
  }
}
JSON
