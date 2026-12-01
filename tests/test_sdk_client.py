#!/usr/bin/env python3
"""用官方 MCP SDK 以 stdio 方式连接 server.py 的集成测试。

与 test_server.py（自己拼 JSON-RPC）不同，这里走官方客户端：
    pip install mcp
    python tests/test_sdk_client.py

覆盖：握手与版本协商、tools/list、按 schema 调用工具、错误结果、协议级 isError。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "server.py"

results: list[tuple[str, bool, str]] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    results.append((label, bool(ok), detail))
    print(("PASS  " if ok else "FAIL  ") + label + ("" if ok else f"\n      {detail}"), flush=True)


def git(cwd: Path, *args: str) -> int:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True).returncode


def build_fixture(project: Path) -> None:
    (project / "src" / "utils").mkdir(parents=True)
    (project / "tests").mkdir()
    (project / "README.md").write_text("# Demo\n", encoding="utf-8")
    (project / "src" / "app.py").write_text(
        "def run(items):\n    # TODO: 接入数据\n    return items\n", encoding="utf-8"
    )
    (project / "src" / "utils" / "fmt.py").write_text(
        "def fmt(v):\n    return f'[{v}]'\n", encoding="utf-8"
    )
    (project / "tests" / "test_app.py").write_text("def test_run():\n    assert True\n", encoding="utf-8")

    if git(project, "init") != 0:
        return
    git(project, "add", "-A")
    git(project, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-m", "init")
    (project / "src" / "app.py").write_text(
        "def run(items):\n    # TODO: 接入数据\n    return [x for x in items]\n", encoding="utf-8"
    )
    (project / "src" / "cache.py").write_text("CACHE = {}\n", encoding="utf-8")


async def run_checks(project: Path) -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(SERVER)],
        env={**os.environ, "DEV_SIDEBAR_ROOT": str(project)},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            with anyio.fail_after(30):
                init = await session.initialize()
            check("官方 SDK 完成 initialize", True)
            check("serverInfo.name 正确", init.server_info.name == "dev-sidebar", str(init.server_info))
            check("tools 能力已声明", init.capabilities.tools is not None, str(init.capabilities))

            with anyio.fail_after(30):
                listed = await session.list_tools()
            names = sorted(tool.name for tool in listed.tools)
            expected = sorted(["sidebar", "locate", "overview", "tree", "changes", "diff", "read", "search"])
            check("tools/list 返回 8 个工具", names == expected, str(names))

            schema = {tool.name: tool.input_schema for tool in listed.tools}
            check("diff 必填参数为 file", schema["diff"].get("required") == ["file"], str(schema["diff"].get("required")))
            check("sidebar 的 schema 是 object", schema["sidebar"].get("type") == "object", str(schema["sidebar"])[:120])

            with anyio.fail_after(30):
                card = await session.call_tool("sidebar", {"depth": 2, "max_entries": 20})
            text = "\n".join(getattr(item, "text", "") for item in card.content)
            check("call_tool(sidebar) 正常返回", card.is_error is not True, text[:200])
            check("状态卡内容正确", "## 📊 项目状态 · demo" in text, text[:300])
            check("状态卡含结构与改动", "**结构**" in text and "**改动" in text, text[:300])

            with anyio.fail_after(30):
                located = await session.call_tool("locate", {"query": "def ", "include": "*.py", "context": 1})
            located_text = "\n".join(getattr(item, "text", "") for item in located.content)
            check("call_tool(locate) 命中函数", "def run" in located_text, located_text[:200])

            with anyio.fail_after(30):
                escaped = await session.call_tool("read", {"file": "../../etc/passwd"})
            escaped_text = "\n".join(getattr(item, "text", "") for item in escaped.content)
            check("越界路径返回 isError", escaped.is_error is True and "越界" in escaped_text, escaped_text[:160])

            with anyio.fail_after(30):
                missing = await session.call_tool("diff", {"file": "nope.txt"})
            missing_text = "\n".join(getattr(item, "text", "") for item in missing.content)
            check("缺失文件返回 isError", missing.is_error is True, missing_text[:160])


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="mcp-sdk-"))
    project = work / "demo"
    try:
        build_fixture(project)
        anyio.run(run_checks, project)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n通过 {passed}/{len(results)}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
