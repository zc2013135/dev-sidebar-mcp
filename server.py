#!/usr/bin/env python3
"""dev-sidebar-mcp —— 只读的项目“侧栏”MCP Server（stdio 传输，仅标准库）。

用途：把仓库状态、目录树、改动列表、diff、文件片段、正则搜索结果
以结构化文本交给模型，让对话里能像 IDE 侧边栏一样查看当前项目。

协议：MCP over stdio，每行一个 JSON-RPC 2.0 消息（换行分隔，非 LSP 分帧）。
日志一律写 stderr，stdout 只允许出现协议消息。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
# 新版 MCP 客户端（2026-07-28 起）先用 server/discover 探测能力，不再走 initialize。
# 工具相关方法在各版本间一致，这里如实声明支持的版本集合。
DISCOVER_VERSIONS = ["2026-07-28", "2025-11-25", *SUPPORTED_PROTOCOLS]
SERVER_INFO = {"name": "dev-sidebar", "version": "1.1.0"}

SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__",
    "dist", "build", ".next", ".nuxt", "target", ".idea", ".vscode",
    ".mypy_cache", ".pytest_cache", ".ruff_cache",
}
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_OUTPUT_CHARS = 60000


# ---------------------------------------------------------------- 基础工具

def log(message: str) -> None:
    print(f"[dev-sidebar] {message}", file=sys.stderr, flush=True)


def clip(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…（已截断，共 {len(text)} 字符，请求更小的范围可看全）"


def resolve_path(root_value: str | None, rel: str | None = None) -> Path:
    """把用户给的根目录 / 相对路径解析成绝对路径，并阻止跳出根目录。"""
    base = root_value or os.environ.get("DEV_SIDEBAR_ROOT") or os.getcwd()
    root = Path(base).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"目录不存在或不是目录：{root}")
    locked = os.environ.get("DEV_SIDEBAR_LOCK") == "1"
    allowed_value = os.environ.get("DEV_SIDEBAR_ROOT")
    if locked and allowed_value:
        allowed = Path(allowed_value).expanduser().resolve()
        if root != allowed and allowed not in root.parents:
            raise ValueError(f"目录锁定：只允许访问 {allowed} 及其子目录")
    if not rel:
        return root
    candidate = (root / rel).resolve()
    if candidate != root and root not in candidate.parents:
        raise ValueError(f"路径越界：{rel} 不在 {root} 之内")
    return candidate


def human_size(size: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024.0
    return f"{size}B"


def is_probably_binary(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return b"\x00" in fh.read(4096)
    except OSError:
        return True


# ---------------------------------------------------------------- git 封装

def git(root: Path, *args: str, timeout: int = 25) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True, text=True, timeout=timeout,
            env={**os.environ, "GIT_PAGER": "cat", "LC_ALL": "C.UTF-8"},
        )
        return proc.returncode, proc.stdout, proc.stderr.strip()
    except FileNotFoundError:
        return 127, "", "未找到 git 可执行文件"
    except subprocess.TimeoutExpired:
        return 124, "", "git 执行超时"
    except OSError as exc:  # pragma: no cover - 环境相关
        return 126, "", f"git 启动失败：{exc}"


def git_root(root: Path) -> Path | None:
    """优先用 git 自己判断仓库根目录，失败时向上找 .git（兼容精简版 git）。"""
    code, out, _ = git(root, "rev-parse", "--show-toplevel")
    if code == 0 and out.strip():
        return Path(out.strip()).resolve()
    for candidate in (root, *root.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def git_branch(root: Path) -> str:
    code, out, _ = git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if code == 0 and out.strip():
        return out.strip()
    code, out, _ = git(root, "branch")
    if code == 0:
        lines = [line for line in out.splitlines() if line.strip()]
        for line in lines:
            if line.startswith("*"):
                return line[1:].strip() or "(未知分支)"
        if lines:
            return lines[0].strip()
    return "(未知分支)"


_PORCELAIN_SUPPORT: dict[str, bool] = {}


def supports_porcelain(root: Path) -> bool:
    key = str(root)
    if key not in _PORCELAIN_SUPPORT:
        code, _, _ = git(root, "status", "--porcelain=v1", "--untracked-files=all")
        _PORCELAIN_SUPPORT[key] = code == 0
    return _PORCELAIN_SUPPORT[key]


PLAIN_SECTIONS = {
    "Changes to be committed": "staged",
    "Changes not staged for commit": "unstaged",
    "Untracked files": "untracked",
}

PLAIN_PREFIX = {
    "new file:": "A", "modified:": "M", "deleted:": "D",
    "renamed:": "R", "copied:": "C", "typechange:": "T",
}


def parse_plain_status(text: str) -> list[dict]:
    """解析 git status 的普通输出，供不支持 --porcelain 的 git 使用。"""
    items: list[dict] = []
    section: str | None = None
    pending = "M"
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        header = stripped.rstrip(":")
        if stripped.endswith(":") and header in PLAIN_SECTIONS:
            section = PLAIN_SECTIONS[header]
            pending = "M"
            continue
        if section is None:
            continue
        if line.startswith("\t") or (line[:1].isspace() and stripped):
            if section == "untracked":
                code = "??"
            else:
                code = pending if section == "staged" else ("M" if pending in ("A", "??") else pending)
            items.append({"status": code, "file": unquote_git_path(stripped)})
            pending = "M"
        elif section == "staged" and line.startswith(tuple(PLAIN_PREFIX)):
            prefix = line.split(":", 1)[0] + ":"
            pending = PLAIN_PREFIX.get(prefix, "M")
    return items


def parse_porcelain(text: str) -> list[dict]:
    items: list[dict] = []
    for line in text.splitlines():
        if len(line) < 4:
            continue
        code, path = line[:2], line[3:]
        if " -> " in path:  # 重命名
            path = path.split(" -> ", 1)[1]
        items.append({"status": code, "file": unquote_git_path(path)})
    return items


STATUS_LABEL = {
    "M": "修改", "A": "新增", "D": "删除", "R": "重命名", "C": "复制",
    "U": "冲突", "??": "未跟踪", "!!": "忽略", "T": "类型变更",
}


def status_label(code: str) -> str:
    code = code.strip() or "??"
    if code in STATUS_LABEL:
        return STATUS_LABEL[code]
    first = code[0]
    return STATUS_LABEL.get(first, code)


# ---------------------------------------------------------------- 只读遍历

def walk_files(root: Path, limit: int = 5000):
    """按稳定顺序产出 (相对路径, 大小)，跳过依赖/缓存目录。"""
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            try:
                size = path.stat().st_size
            except OSError:
                continue
            yield path.relative_to(root).as_posix(), size
            count += 1
            if count >= limit:
                return


# ---------------------------------------------------------------- 工具实现

def collect_changes(root: Path) -> tuple[list[dict], str]:
    """返回 (改动列表, 模式)：git / git-plain / none / error。"""
    repo = git_root(root)
    if not repo:
        return [], "none"
    if supports_porcelain(repo):
        code, out, _ = git(repo, "status", "--porcelain=v1", "--untracked-files=all")
        if code == 0:
            return parse_porcelain(out), "git"
    code, out, _ = git(repo, "status")
    if code == 0:
        return parse_plain_status(out), "git-plain"
    return [], "error"


def iter_text_files(root: Path, include: str | None = None):
    """按稳定顺序产出 (相对路径, 文本内容)，跳过二进制与超大文件。"""
    glob_regex = re.compile(_glob_to_regex(include)) if include else None
    for rel, size in walk_files(root, limit=20000):
        if glob_regex and not glob_regex.search(rel):
            continue
        if size > MAX_FILE_BYTES:
            continue
        path = root / rel
        if is_probably_binary(path):
            continue
        try:
            yield rel, path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue


def tool_overview(args: dict) -> str:
    root = resolve_path(args.get("path"))
    files = list(walk_files(root, limit=20000))
    total = sum(size for _, size in files)
    recent = sorted(
        ((p, (root / p).stat().st_mtime) for p, _ in files),
        key=lambda item: item[1], reverse=True,
    )[:5]

    lines = [f"# 项目概览 · {root.name}", "", f"- 根目录：`{root}`", f"- 文件数：{len(files)}（不含依赖/缓存目录）", f"- 总体积：{human_size(total)}"]

    repo = git_root(root)
    if repo:
        items, mode = collect_changes(root)
        lines += ["- 版本库：git", f"- 分支：`{git_branch(repo)}`"]
        if mode == "error":
            lines.append("- 改动文件：git status 不可用")
        else:
            lines.append(f"- 改动文件：{len(items)} 个")
    else:
        lines.append("- 版本库：未检测到 git（改动列表将回退为按修改时间判断）")

    if recent:
        lines += ["", "## 最近修改"]
        for path, mtime in recent:
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime))
            lines.append(f"- `{path}` · {stamp}")

    top = sorted({p.split("/", 1)[0] for p, _ in files})
    if top:
        lines += ["", "## 顶层条目", "、".join(f"`{name}`" for name in top[:30])]
    return "\n".join(lines)


def render_tree(root: Path, depth: int, max_entries: int) -> tuple[list[str], bool]:
    """渲染目录树，返回 (行列表, 是否被截断)。"""
    lines = [f"{root.name}/"]
    shown = 0
    truncated = False

    def walk(directory: Path, prefix: str, level: int) -> None:
        nonlocal shown, truncated
        if level > depth or truncated:
            return
        try:
            entries = sorted(
                (e for e in os.scandir(directory) if e.name not in SKIP_DIRS),
                key=lambda e: (not e.is_dir(follow_symlinks=False), e.name.lower()),
            )
        except OSError:
            return
        for index, entry in enumerate(entries):
            if shown >= max_entries:
                truncated = True
                return
            last = index == len(entries) - 1
            branch = "└── " if last else "├── "
            if entry.is_dir(follow_symlinks=False):
                lines.append(f"{prefix}{branch}{entry.name}/")
                shown += 1
                walk(Path(entry.path), prefix + ("    " if last else "│   "), level + 1)
            else:
                try:
                    size = entry.stat().st_size
                except OSError:
                    size = 0
                lines.append(f"{prefix}{branch}{entry.name}  ({human_size(size)})")
                shown += 1

    walk(root, "", 1)
    return lines, truncated


def tool_tree(args: dict) -> str:
    root = resolve_path(args.get("path"))
    depth = max(0, min(int(args.get("depth", 2)), 8))
    max_entries = max(1, min(int(args.get("max_entries", 200)), 2000))
    lines, truncated = render_tree(root, depth, max_entries)
    body = "\n".join(lines)
    if truncated:
        body += f"\n… 已达 {max_entries} 条上限，缩小 depth 或指定子目录再看"
    return f"```text\n{body}\n```"


def tool_sidebar(args: dict) -> str:
    """一次调用输出紧凑的项目状态卡：概览 + 结构 + 改动。"""
    root = resolve_path(args.get("path"))
    depth = max(1, min(int(args.get("depth", 2)), 4))
    max_entries = max(5, min(int(args.get("max_entries", 60)), 500))
    max_changes = max(1, min(int(args.get("max_changes", 10)), 50))

    files = list(walk_files(root, limit=20000))
    total = sum(size for _, size in files)
    repo = git_root(root)

    head = [f"## 📊 项目状态 · {root.name}", f"`{root}`"]
    meta = [f"{len(files)} 个文件", human_size(total)]
    if repo:
        meta.insert(1, f"分支 `{git_branch(repo)}`")
    head.append(" · ".join(meta))

    tree_lines, truncated = render_tree(root, depth, max_entries)
    if truncated:
        tree_lines.append(f"… 已截断（上限 {max_entries} 条）")

    blocks = ["\n".join(head), "**结构**", "```text\n" + "\n".join(tree_lines) + "\n```"]

    if repo:
        items, mode = collect_changes(root)
        if mode == "error":
            blocks.append("**改动**\n- git status 不可用")
        elif items:
            rows = [f"**改动 · {len(items)} 个文件**"]
            for item in items[:max_changes]:
                rows.append(f"- `{item['status']}` {status_label(item['status'])} · `{item['file']}`")
            if len(items) > max_changes:
                rows.append(f"- … 还有 {len(items) - max_changes} 个")
            blocks.append("\n".join(rows))
        else:
            blocks.append("**改动**\n- 工作区干净")
    else:
        blocks.append("**改动**\n- 未检测到 git")

    blocks.append("需要细节：`tree` 全貌 · `diff` 单文件差异 · `locate` 定位代码 · `search` 关键词")
    return "\n\n".join(blocks)


def tool_changes(args: dict) -> str:
    root = resolve_path(args.get("path"))
    limit = max(1, min(int(args.get("limit", 200)), 1000))

    items, mode = collect_changes(root)
    if mode in ("git", "git-plain"):
        repo = git_root(root) or root
        label = "git" if mode == "git" else "git（兼容模式）"
        if not items:
            return f"工作区干净：`{repo}` 没有未提交的改动（分支 {git_branch(repo)}）。"
        lines = [f"# 改动 · {len(items)} 个文件（分支 {git_branch(repo)}）", ""]
        for item in items[:limit]:
            lines.append(f"- `{item['status']}` {status_label(item['status'])} · `{item['file']}`")
        if len(items) > limit:
            lines.append(f"- … 还有 {len(items) - limit} 个未列出")
        lines += ["", f"模式：{label}（相对仓库根目录 `{repo}`）"]
        return "\n".join(lines)
    if mode == "error":
        return f"git status 执行失败：`{root}` 可能是损坏的仓库或 git 不可用。"

    window = max(1, min(int(args.get("minutes", 1440)), 60 * 24 * 30))
    cutoff = time.time() - window * 60
    changed = []
    for path, _ in walk_files(root, limit=20000):
        try:
            mtime = (root / path).stat().st_mtime
        except OSError:
            continue
        if mtime >= cutoff:
            changed.append((path, mtime))
    changed.sort(key=lambda item: item[1], reverse=True)
    if not changed:
        return f"最近 {window} 分钟没有文件改动：`{root}`\n模式：mtime（未检测到 git）"
    lines = [f"# 改动 · 最近 {window} 分钟", ""]
    for path, mtime in changed[:limit]:
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime))
        lines.append(f"- {stamp} · `{path}`")
    lines += ["", "模式：mtime（未检测到 git，按修改时间推断，不含内容差异）"]
    return "\n".join(lines)


def synthesize_untracked(target: Path, rel: str, max_chars: int) -> str:
    try:
        raw = target.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"读取失败：{exc}"
    body = "".join(f"+{line}\n" for line in raw.splitlines())
    header = f"--- /dev/null\n+++ b/{rel}\n"
    note = "（未跟踪文件，按新增内容展示，不是 git 原始 diff）\n"
    return clip(note + header + body, max_chars)


def unquote_git_path(line: str) -> str:
    """还原 git 输出里被引号包裹的路径（core.quotePath 默认开启时会转义非 ASCII）。

    同时兼容极简 git 实现把路径打印成 b'path' 的情况。
    """
    line = line.strip()
    if len(line) >= 2 and line[0] == '"' and line[-1] == '"':
        body, out, i = line[1:-1], bytearray(), 0
        simple = {"n": 10, "t": 9, "r": 13, '"': 34, "\\": 92, "a": 7, "b": 8, "f": 12}
        while i < len(body):
            char = body[i]
            if char != "\\":
                out.extend(char.encode("utf-8"))
                i += 1
                continue
            nxt = body[i + 1] if i + 1 < len(body) else ""
            if nxt in simple:
                out.append(simple[nxt])
                i += 2
            elif nxt and nxt in "01234567":
                digits = body[i + 1:i + 4]
                out.append(int(digits, 8) & 0xFF)
                i += 1 + len(digits)
            else:
                out.extend(nxt.encode("utf-8"))
                i += 2
        return out.decode("utf-8", "replace")
    if len(line) >= 3 and line[0] == "b" and line[1] in "'\"" and line[-1] == line[1]:
        return line[2:-1]
    return line


def tool_diff(args: dict) -> str:
    root = resolve_path(args.get("path"))
    rel = args.get("file")
    if not rel:
        raise ValueError("缺少参数 file（相对项目根目录的文件路径）")
    target = resolve_path(str(root), str(rel))
    if target.is_dir():
        raise ValueError(f"这是目录，不是文件：{rel}")
    max_chars = max(1000, min(int(args.get("max_chars", 20000)), MAX_OUTPUT_CHARS))
    staged = bool(args.get("staged", False))

    repo = git_root(root)
    if not repo:
        if not target.is_file():
            raise ValueError(f"文件不存在：{rel}")
        return synthesize_untracked(target, str(rel).replace("\\", "/"), max_chars)

    try:
        path_in_repo = target.relative_to(repo).as_posix()
    except ValueError:
        path_in_repo = str(rel).replace("\\", "/")

    diff_args = ["diff", "--color=never"]
    if staged:
        diff_args.append("--cached")
    diff_args += ["--", path_in_repo]
    code, out, err = git(repo, *diff_args)

    if code == 0 and out.strip():
        return clip(out, max_chars)

    # diff 为空：可能是未跟踪文件，也可能是已跟踪但无差异（或已删除）
    items, _ = collect_changes(repo)
    untracked = any(
        item["status"].strip() == "??" and item["file"] == path_in_repo for item in items
    )
    if untracked:
        if not target.is_file():
            raise ValueError(f"文件不存在：{rel}")
        return synthesize_untracked(target, path_in_repo, max_chars)
    if not target.is_file():
        raise ValueError(f"文件不存在：{rel}")
    if code != 0:
        return f"git diff 失败：{err or '未知错误'}"
    return f"`{path_in_repo}` 没有{'已暂存' if staged else '未暂存'}的内容差异。"


def tool_read(args: dict) -> str:
    root = resolve_path(args.get("path"))
    rel = args.get("file")
    if not rel:
        raise ValueError("缺少参数 file")
    target = resolve_path(str(root), str(rel))
    if not target.is_file():
        raise ValueError(f"不是文件：{rel}")
    size = target.stat().st_size
    if size > MAX_FILE_BYTES:
        raise ValueError(f"文件过大（{human_size(size)}），上限 {human_size(MAX_FILE_BYTES)}")
    if is_probably_binary(target):
        raise ValueError(f"看起来是二进制文件：{rel}")

    start = max(1, int(args.get("start_line", 1)))
    max_lines = max(1, min(int(args.get("max_lines", 200)), 2000))
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    chunk = lines[start - 1:start - 1 + max_lines]
    numbered = "\n".join(f"{start + i:>5}  {line}" for i, line in enumerate(chunk))
    total = len(lines)
    tail = f"\n（第 {start}–{start + len(chunk) - 1} 行，共 {total} 行）" if total else "\n（空文件）"
    return f"# {rel}\n```text\n{numbered}\n```{tail}"


def tool_search(args: dict) -> str:
    root = resolve_path(args.get("path"))
    pattern = args.get("query")
    if not pattern:
        raise ValueError("缺少参数 query（正则表达式）")
    try:
        regex = re.compile(str(pattern))
    except re.error as exc:
        raise ValueError(f"正则无效：{exc}") from exc

    max_results = max(1, min(int(args.get("max_results", 50)), 500))
    include = args.get("include")

    hits: list[str] = []
    scanned = 0
    for rel, text in iter_text_files(root, str(include) if include else None):
        scanned += 1
        for lineno, line in enumerate(text.splitlines(), 1):
            if regex.search(line):
                hits.append(f"{rel}:{lineno}: {line.strip()[:240]}")
                if len(hits) >= max_results:
                    break
        if len(hits) >= max_results:
            break

    if not hits:
        return f"未命中：`{pattern}`（扫描 {scanned} 个文本文件）" + (f"，过滤 {include}" if include else "")
    body = "\n".join(hits)
    suffix = f"\n（最多 {max_results} 条，扫描 {scanned} 个文件）"
    return f"# 搜索 `{pattern}`\n```text\n{body}\n```{suffix}"


def tool_locate(args: dict) -> str:
    """带上下文的代码定位，按文件分组，适合直接跳读。"""
    root = resolve_path(args.get("path"))
    pattern = args.get("query")
    if not pattern:
        raise ValueError("缺少参数 query（正则表达式）")
    try:
        regex = re.compile(str(pattern))
    except re.error as exc:
        raise ValueError(f"正则无效：{exc}") from exc

    include = args.get("include")
    max_files = max(1, min(int(args.get("max_files", 5)), 50))
    per_file = max(1, min(int(args.get("max_matches", 3)), 20))
    context = max(0, min(int(args.get("context", 2)), 10))

    blocks: list[str] = []
    total = 0
    scanned = 0
    for rel, text in iter_text_files(root, str(include) if include else None):
        scanned += 1
        lines = text.splitlines()
        positions = [i for i, line in enumerate(lines) if regex.search(line)]
        if not positions:
            continue
        selected = positions[:per_file]
        total += len(positions)
        rendered: list[str] = [f"### `{rel}`（{len(positions)} 处命中）"]
        for index, pos in enumerate(selected):
            lo = max(0, pos - context)
            hi = min(len(lines), pos + context + 1)
            body = []
            for offset in range(lo, hi):
                marker = ">" if offset == pos else " "
                body.append(f"{marker}{offset + 1:>5}  {lines[offset]}")
            rendered.append(f"```text\n" + "\n".join(body) + "\n```")
            if index != len(selected) - 1:
                rendered.append("")
        if len(positions) > len(selected):
            rendered.append(f"（其余 {len(positions) - len(selected)} 处未展开）")
        blocks.append("\n".join(rendered))
        if len(blocks) >= max_files:
            break

    if not blocks:
        return f"未定位到：`{pattern}`（扫描 {scanned} 个文本文件）" + (f"，过滤 {include}" if include else "")
    header = f"# 定位 `{pattern}` · {len(blocks)} 个文件 / {total} 处命中"
    footer = f"\n（最多 {max_files} 个文件 × {per_file} 处，context={context}）"
    return clip(header + "\n\n" + "\n\n".join(blocks) + footer)


def _glob_to_regex(pattern: str) -> str:
    out = []
    for char in pattern:
        if char == "*":
            out.append(".*")
        elif char == "?":
            out.append(".")
        elif char in ".^$+{}[]|()\\":
            out.append("\\" + char)
        else:
            out.append(char)
    return "".join(out) + "$"


# ---------------------------------------------------------------- 工具声明

TOOLS = [
    {
        "name": "overview",
        "description": "项目侧栏概览：根目录、文件数与体积、git 分支与改动数量、最近修改的文件、顶层条目。适合对话开始时先看清项目全貌。",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "项目根目录绝对路径，省略时用环境变量 DEV_SIDEBAR_ROOT 或服务进程当前目录"}},
        },
    },
    {
        "name": "sidebar",
        "description": "项目状态卡：一次返回概览（分支/文件数/体积）、目录结构与改动列表，用于在对话里快速看清项目当前状态。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "项目根目录绝对路径，可省略（回退到 DEV_SIDEBAR_ROOT）"},
                "depth": {"type": "integer", "description": "结构树深度，默认 2，最大 4"},
                "max_entries": {"type": "integer", "description": "结构树最多条目，默认 60"},
                "max_changes": {"type": "integer", "description": "最多列出的改动文件数，默认 10"},
            },
        },
    },
    {
        "name": "tree",
        "description": "输出目录树（自动跳过 .git、node_modules、虚拟环境、构建产物等），带文件体积。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "项目根目录绝对路径，可省略（回退到 DEV_SIDEBAR_ROOT）"},
                "depth": {"type": "integer", "description": "递归深度，默认 2，最大 8"},
                "max_entries": {"type": "integer", "description": "最多展示条目数，默认 200"},
            },
        },
    },
    {
        "name": "changes",
        "description": "列出当前改动：有 git 时使用 porcelain 状态（含未跟踪文件），无 git 时回退为按修改时间列出最近变更文件。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "项目根目录绝对路径，可省略（回退到 DEV_SIDEBAR_ROOT）"},
                "limit": {"type": "integer", "description": "最多返回条数，默认 200"},
                "minutes": {"type": "integer", "description": "无 git 时的时间窗口（分钟），默认 1440"},
            },
        },
    },
    {
        "name": "diff",
        "description": "查看单个文件的 diff：已跟踪文件走 git diff（可选 --cached），未跟踪文件按新增内容展示。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "项目根目录绝对路径，可省略（回退到 DEV_SIDEBAR_ROOT）"},
                "file": {"type": "string", "description": "相对项目根目录的文件路径"},
                "staged": {"type": "boolean", "description": "true 查看已暂存差异"},
                "max_chars": {"type": "integer", "description": "输出字符上限，默认 20000"},
            },
            "required": ["file"],
        },
    },
    {
        "name": "read",
        "description": "按行范围读取文本文件，带行号，便于定位代码。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "项目根目录绝对路径，可省略（回退到 DEV_SIDEBAR_ROOT）"},
                "file": {"type": "string", "description": "相对项目根目录的文件路径"},
                "start_line": {"type": "integer", "description": "起始行，从 1 开始"},
                "max_lines": {"type": "integer", "description": "最多行数，默认 200"},
            },
            "required": ["file"],
        },
    },
    {
        "name": "search",
        "description": "在项目内按正则搜索文本，返回 文件:行号: 内容，可选用 include 通配符过滤文件名。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "项目根目录绝对路径，可省略（回退到 DEV_SIDEBAR_ROOT）"},
                "query": {"type": "string", "description": "正则表达式"},
                "include": {"type": "string", "description": "文件名通配符，如 *.py"},
                "max_results": {"type": "integer", "description": "最多命中数，默认 50"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "locate",
        "description": "带上下文的代码定位：按正则搜索并分组展示命中行的上下文，适合找函数、常量、调用点。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "项目根目录绝对路径，可省略（回退到 DEV_SIDEBAR_ROOT）"},
                "query": {"type": "string", "description": "正则表达式"},
                "include": {"type": "string", "description": "文件名通配符，如 *.py"},
                "max_files": {"type": "integer", "description": "最多返回文件数，默认 5"},
                "max_matches": {"type": "integer", "description": "每个文件最多展开的命中数，默认 3"},
                "context": {"type": "integer", "description": "命中行上下各显示几行，默认 2"},
            },
            "required": ["query"],
        },
    },
]

HANDLERS = {
    "overview": tool_overview,
    "sidebar": tool_sidebar,
    "tree": tool_tree,
    "changes": tool_changes,
    "diff": tool_diff,
    "read": tool_read,
    "search": tool_search,
    "locate": tool_locate,
}


# ---------------------------------------------------------------- JSON-RPC

def respond(message_id, result=None, error=None) -> None:
    payload = {"jsonrpc": "2.0", "id": message_id}
    if error is not None:
        payload["error"] = error
    else:
        payload["result"] = result
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle_initialize(params: dict) -> dict:
    requested = (params or {}).get("protocolVersion")
    version = requested if requested in SUPPORTED_PROTOCOLS else PROTOCOL_VERSION
    log(f"initialize: client={requested} -> {version}")
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": SERVER_INFO,
        "instructions": "只读项目侧栏：sidebar / overview / tree / changes / diff / read / search / locate。",
    }


def handle_discover(params: dict) -> dict:
    """新版协议的探测入口：返回版本集合与能力，客户端据此选定协议版本。"""
    version_hint = (params or {}).get("_meta", {}).get("io.modelcontextprotocol/protocolVersion")
    log(f"discover: client_version={version_hint} -> {DISCOVER_VERSIONS[0]}")
    return {
        "supportedVersions": DISCOVER_VERSIONS,
        "capabilities": {"tools": {"listChanged": False}},
        "instructions": "只读项目侧栏：sidebar / overview / tree / changes / diff / read / search / locate。",
        "ttlMs": 0,
        "cacheScope": "private",
    }


def handle_tools_call(params: dict) -> dict:
    name = (params or {}).get("name")
    arguments = (params or {}).get("arguments") or {}
    handler = HANDLERS.get(name or "")
    if handler is None:
        return {"content": [{"type": "text", "text": f"未知工具：{name}"}], "isError": True, "resultType": "complete"}
    if not isinstance(arguments, dict):
        return {"content": [{"type": "text", "text": "arguments 必须是对象"}], "isError": True, "resultType": "complete"}
    try:
        text = handler(arguments)
    except ValueError as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True, "resultType": "complete"}
    except Exception as exc:  # 兜底：绝不让单个工具异常打断服务
        log(f"tool {name} 异常：{exc!r}")
        return {"content": [{"type": "text", "text": f"{name} 执行失败：{exc}"}], "isError": True, "resultType": "complete"}
    return {"content": [{"type": "text", "text": text}], "isError": False, "resultType": "complete"}


def dispatch(message: dict) -> None:
    method = message.get("method")
    message_id = message.get("id")
    params = message.get("params") or {}
    is_notification = "id" not in message

    if method == "initialize" and not is_notification:
        respond(message_id, handle_initialize(params))
    elif method in ("notifications/initialized", "initialized"):
        log("client initialized")
    elif method == "server/discover" and not is_notification:
        respond(message_id, handle_discover(params))
    elif method == "server/ping" and not is_notification:
        respond(message_id, {})
    elif method == "ping" and not is_notification:
        respond(message_id, {})
    elif method == "tools/list" and not is_notification:
        # resultType / ttlMs 是 2026-07-28 起的新字段，旧客户端会忽略
        respond(message_id, {"tools": TOOLS, "ttlMs": 0, "cacheScope": "private", "resultType": "complete"})
    elif method == "tools/call" and not is_notification:
        respond(message_id, handle_tools_call(params))
    elif is_notification:
        log(f"忽略通知：{method}")
    else:
        respond(message_id, error={"code": -32601, "message": f"Method not found: {method}"})


def main() -> None:
    log(f"started pid={os.getpid()} python={sys.version.split()[0]} cwd={os.getcwd()}")
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            log(f"非法 JSON：{exc}")
            respond(None, error={"code": -32700, "message": "Parse error"})
            continue
        if isinstance(message, list):
            for item in message:
                dispatch(item)
        else:
            dispatch(message)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
