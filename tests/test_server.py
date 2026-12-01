#!/usr/bin/env python3
"""dev-sidebar-mcp 端到端测试：真实启动 server.py，喂 JSON-RPC 流，校验响应。

不依赖 pytest 或任何第三方库：python3 tests/test_server.py
成功打印 PASS 并返回 0，失败打印 FAIL 并返回 1。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SERVER = Path(__file__).resolve().parent.parent / "server.py"


def run_server(messages: list[dict], env: dict | None = None):
    payload = "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in messages)
    payload += "{not json}\n"
    proc = subprocess.Popen(
        [sys.executable, str(SERVER)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={**os.environ, **(env or {})},
    )
    out, err = proc.communicate(payload.encode("utf-8"))
    if isinstance(out, str):
        out = out.encode("utf-8")
    if isinstance(err, str):
        err = err.encode("utf-8")
    responses = [json.loads(line) for line in out.decode("utf-8").splitlines() if line.strip()]
    return responses, err.decode("utf-8", "replace"), proc.returncode


def build_fixture(root: Path) -> None:
    (root / "src" / "utils").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "node_modules" / "left-pad").mkdir(parents=True)
    (root / "README.md").write_text("# Demo\n", encoding="utf-8")
    (root / "src" / "app.py").write_text(
        "def run(items):\n    # TODO: 接入数据\n    return items\n", encoding="utf-8"
    )
    (root / "src" / "utils" / "fmt.py").write_text(
        "def fmt(v):\n    return f'[{v}]'\n", encoding="utf-8"
    )
    (root / "tests" / "test_app.py").write_text(
        "def test_run():\n    assert True\n", encoding="utf-8"
    )
    (root / "node_modules" / "left-pad" / "index.js").write_text("module.exports=1\n", encoding="utf-8")


def git(repo: Path, *args: str) -> int:
    proc = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True)
    return proc.returncode


def has_porcelain(repo: Path) -> bool:
    return git(repo, "status", "--porcelain=v1", "--untracked-files=all") == 0


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="dev-sidebar-test-"))
    project = work / "demo"
    build_fixture(project)

    with_repo = git(project, "init") == 0
    if with_repo:
        git(project, "add", "-A")
        git(project, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-m", "init")
        (project / "src" / "app.py").write_text(
            "def run(items):\n    # TODO: 接入数据\n    return [x for x in items]\n", encoding="utf-8"
        )
        (project / "src" / "cache.py").write_text("CACHE = {}\n", encoding="utf-8")

    calls = [
        ("init", "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}}),
        ("discover", "server/discover", {}),
        ("list", "tools/list", {}),
        ("ping", "ping", {}),
        ("unknown-method", "resources/list", {}),
        ("sidebar", "tools/call", {"name": "sidebar", "arguments": {"path": str(project), "depth": 2}}),
        ("tree", "tools/call", {"name": "tree", "arguments": {"path": str(project), "depth": 2}}),
        ("locate", "tools/call", {"name": "locate", "arguments": {"path": str(project), "query": "def ", "include": "*.py", "context": 1}}),
        ("search", "tools/call", {"name": "search", "arguments": {"path": str(project), "query": "TODO", "include": "*.py"}}),
        ("read", "tools/call", {"name": "read", "arguments": {"path": str(project), "file": "src/app.py", "max_lines": 2}}),
        ("changes", "tools/call", {"name": "changes", "arguments": {"path": str(project)}}),
        ("escape", "tools/call", {"name": "read", "arguments": {"path": str(project), "file": "../../etc/passwd"}}),
        ("missing", "tools/call", {"name": "diff", "arguments": {"path": str(project), "file": "nope.txt"}}),
    ]
    messages, ids = [], {}
    for index, (label, method, params) in enumerate(calls, start=1):
        messages.append({"jsonrpc": "2.0", "id": index, "method": method, "params": params})
        ids[label] = index
    messages.insert(1, {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})

    responses, stderr, code = run_server(messages, env={"DEV_SIDEBAR_ROOT": str(project)})
    by_id = {item.get("id"): item for item in responses if item.get("id") is not None}

    results: list[tuple[str, bool]] = []

    def check(label: str, ok: bool) -> None:
        results.append((label, bool(ok)))
        print(("PASS  " if ok else "FAIL  ") + label)

    def text_of(label: str) -> str:
        result = by_id.get(ids[label], {}).get("result", {})
        return "\n".join(item.get("text", "") for item in result.get("content", []))

    check("进程正常退出", code == 0)
    check("initialize 协商协议版本", by_id[ids["init"]]["result"]["protocolVersion"] == "2025-06-18")
    check("声明 tools 能力", "tools" in by_id[ids["init"]]["result"]["capabilities"])
    discover = by_id[ids["discover"]]["result"]
    check("server/discover 声明现代协议版本", "2026-07-28" in discover.get("supportedVersions", []))
    check("discover 声明 tools 能力", "tools" in discover.get("capabilities", {}))

    check("tools/list 返回 8 个工具", len(by_id[ids["list"]]["result"]["tools"]) == 8)
    check("ping 返回空对象", by_id[ids["ping"]].get("result") == {})
    check("未知方法 -32601", by_id[ids["unknown-method"]].get("error", {}).get("code") == -32601)
    check("非法 JSON -32700", any(r.get("error", {}).get("code") == -32700 for r in responses))
    check("sidebar 输出状态卡", "## 📊 项目状态 · demo" in text_of("sidebar"))
    check("tree 跳过 node_modules", "node_modules" not in text_of("tree"))
    check("locate 标出命中行", ">    1  def run(items):" in text_of("locate"))
    check("search 返回 file:line", "src/app.py:2:" in text_of("search"))
    check("read 限行生效", "    1  def run(items):" in text_of("read") and "    3" not in text_of("read"))
    check("越界路径被拒绝", by_id[ids["escape"]]["result"]["isError"] is True)
    check("缺失文件 isError", by_id[ids["missing"]]["result"]["isError"] is True)

    if with_repo:
        check("改动列表含已改与未跟踪", "app.py" in text_of("sidebar"))
        if has_porcelain(project):
            check("porcelain 可用时走 git 模式", "模式：git（" in text_of("changes"))
        else:
            check("porcelain 不可用时明确标注兼容模式", "兼容模式" in text_of("changes"))

    lock_messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "overview", "arguments": {"path": "/"}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "overview", "arguments": {}}},
    ]
    lock_responses, _, _ = run_server(
        lock_messages, env={"DEV_SIDEBAR_LOCK": "1", "DEV_SIDEBAR_ROOT": str(project)}
    )
    lock_by_id = {item.get("id"): item for item in lock_responses if item.get("id") is not None}
    locked_text = "\n".join(
        c.get("text", "") for c in lock_by_id[2]["result"].get("content", [])
    )
    check("目录锁定拒绝根目录之外的 path", lock_by_id[2]["result"]["isError"] is True and "目录锁定" in locked_text)
    check("目录锁定下默认根目录仍可用", lock_by_id[3]["result"].get("isError") is False)

    shutil.rmtree(work, ignore_errors=True)
    passed = sum(1 for _, ok in results if ok)
    print(f"\n通过 {passed}/{len(results)}")
    if passed != len(results):
        print("\n--- server stderr ---\n" + stderr[-1500:])
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
