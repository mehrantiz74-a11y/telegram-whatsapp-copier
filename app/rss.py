"""Process RSS from /proc, including Chromium children spawned by this service."""

from __future__ import annotations

import os
from pathlib import Path


def _vm_rss_kb(pid: int) -> int:
    try:
        text = Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1])
    return 0


def _comm(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _children_map() -> dict[int, list[int]]:
    mapping: dict[int, list[int]] = {}
    proc = Path("/proc")
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            text = (entry / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # comm is wrapped in parentheses and may contain spaces; ppid follows ") ".
        end = text.rfind(")")
        if end < 0:
            continue
        tail = text[end + 2 :].split()
        if len(tail) < 2 or not tail[1].isdigit():
            continue
        ppid = int(tail[1])
        mapping.setdefault(ppid, []).append(pid)
    return mapping


def rss_report(root_pid: int | None = None) -> dict[str, int]:
    """Return kilobytes for this service, browser-related processes, and the sum."""

    root = root_pid or os.getpid()
    children = _children_map()
    stack = [root]
    seen: set[int] = set()
    python_kb = 0
    browser_kb = 0
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        name = _comm(pid).lower()
        kb = _vm_rss_kb(pid)
        # The Playwright driver is a Node process. Count it with the browser so the
        # panel's "browser" figure is the cost of WhatsApp Web, not of the queue.
        if any(token in name for token in ("chrom", "headless", "playwright", "node")):
            browser_kb += kb
        else:
            python_kb += kb
        stack.extend(children.get(pid, []))
    return {
        "python_kb": python_kb,
        "browser_kb": browser_kb,
        "total_kb": python_kb + browser_kb,
    }
