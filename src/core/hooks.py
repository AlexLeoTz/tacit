"""Client lifecycle hooks for enforcing Tacit session briefing and file-table hygiene.

Passive markdown rules (``.agents/rules/tacit.md``, ``.cursorrules``) are
advisory: agents frequently skip ``memory_context`` at session start and forget
to update file descriptions before finishing.  Hooks close that gap by:

1. Injecting the project's Tacit briefing automatically at ``SessionStart``.
2. Checking modified files against ``file-table.json`` on ``Stop`` / git
   ``pre-commit`` so stale or undescribed files are surfaced immediately.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .bootstrap import BootstrapEngine
from . import project_tree
from .storage import MemoryStorage
from ..utils.config import Config


def session_start_context(
    project_root: Optional[str | Path] = None,
    max_tokens: int = 1800,
) -> str:
    """Return a compact Tacit briefing + file-table status for session start.

    Returns ``""`` when the directory has no initialized Tacit store so global
    hooks never break non-Tacit repositories.
    """
    try:
        root = Config.find_project_root(project_root)
    except Exception:
        return ""

    if not ((root / Config.DEFAULT_MEMORY_DIR_NAME).is_dir() or (root / ".project-memory").is_dir()):
        return ""

    db_path = Config.get_db_path(root)
    if not db_path.exists():
        return ""

    storage = MemoryStorage(db_path)
    result = BootstrapEngine.generate_briefing(
        storage=storage,
        budget=max_tokens,
    )
    briefing = str(result.get("formatted") or "")

    store_dir = Config.get_memory_dir(root)
    stats = project_tree.file_table_stats(root, store_dir)
    parts = [briefing]
    if stats["undescribed"] > 0 or stats["stale"] > 0:
        parts.append(
            f"\n[TACIT FILE TABLE] {stats['described']}/{stats['files']} files described, "
            f"{stats['stale']} stale. Call `project_files_pending` and batch-update with "
            "`project_files_update` before or after your changes."
        )
    return "\n".join(p for p in parts if p)


def _git_changed_files(root: Path, staged_only: bool = False) -> List[str]:
    """Return project-relative POSIX paths of modified/added files in git."""
    if not (root / ".git").exists():
        return []
    cmd = (
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"]
        if staged_only
        else ["git", "status", "--porcelain"]
    )
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []

    paths: List[str] = []
    for line in proc.stdout.splitlines():
        if staged_only:
            rel = line.strip()
        else:
            if len(line) < 4:
                continue
            status = line[:2]
            if "D" in status:
                continue
            rel = line[3:].strip()
            if " -> " in rel:
                rel = rel.split(" -> ", 1)[1].strip()
        norm = project_tree.normalise_rel_path(rel)
        if norm and not norm.startswith(".tacit/") and norm != ".tacit":
            target = root / norm
            if target.is_file():
                paths.append(norm)
    return sorted(set(paths))


def check_modified_files(
    project_root: Optional[str | Path] = None,
    staged_only: bool = False,
) -> Dict[str, Any]:
    """Check git-modified files against ``file-table.json``.

    Returns a dictionary with ``ok`` (bool), ``needs_update`` (list of
    ``{"path": ..., "reasons": [...]}``), and ``message`` (str).
    """
    try:
        root = Config.find_project_root(project_root)
    except Exception:
        return {"ok": True, "needs_update": [], "message": ""}

    if not ((root / Config.DEFAULT_MEMORY_DIR_NAME).is_dir() or (root / ".project-memory").is_dir()):
        return {"ok": True, "needs_update": [], "message": ""}

    changed = _git_changed_files(root, staged_only=staged_only)
    if not changed:
        return {"ok": True, "needs_update": [], "message": "No modified files to check."}

    store_dir = Config.get_memory_dir(root)
    rows = project_tree.load_file_table(store_dir)
    needs_update: List[Dict[str, Any]] = []

    for rel in changed:
        row = rows.get(rel)
        facts = project_tree.file_facts(root, rel)
        reasons: List[str] = []
        if not row:
            reasons.append("no row yet")
        else:
            if not str(row.get("description") or "").strip():
                reasons.append("no description")
            stored_hash = str(row.get("hash") or "")
            if stored_hash and facts and stored_hash != facts.get("hash"):
                reasons.append("content changed")
        if reasons:
            needs_update.append({"path": rel, "reasons": reasons})

    if not needs_update:
        return {"ok": True, "needs_update": [], "message": "All modified files have up-to-date descriptions."}

    lines = [
        f"[TACIT FILE TABLE] {len(needs_update)} modified file(s) need a description update:"
    ]
    for item in needs_update[:15]:
        lines.append(f"  - {item['path']} ({', '.join(item['reasons'])})")
    if len(needs_update) > 15:
        lines.append(f"  ... and {len(needs_update) - 15} more")
    lines.append(
        "Update via `project_files_update(entries=[...])` or `tacit files --set <path> --description \"...\"`."
    )
    return {
        "ok": False,
        "needs_update": needs_update,
        "message": "\n".join(lines),
    }


def _merge_json_hook(
    path: Path,
    event_key: str,
    command: str,
    matcher_shape: bool = True,
) -> bool:
    """Idempotently add a hook command to a JSON settings file. Returns True if modified."""
    data: Dict[str, Any] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, ValueError):
            data = {}

    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        hooks = {}
        data["hooks"] = hooks

    entries = hooks.setdefault(event_key, [])
    if not isinstance(entries, list):
        entries = []
        hooks[event_key] = entries

    # Check if already present
    serialized = json.dumps(entries)
    if command in serialized:
        return False

    if matcher_shape:
        entries.append(
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": command,
                    }
                ]
            }
        )
    else:
        entries.append({"command": command})

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return True


def install_client_hooks(
    project_root: str | Path,
    clients: Sequence[str] = ("claude", "cursor", "gemini"),
    include_git: bool = False,
) -> Dict[str, str]:
    """Install Tacit SessionStart and Stop/check-files hooks for requested clients."""
    root = Path(project_root).resolve()
    results: Dict[str, str] = {}
    normalized = {c.strip().lower() for c in clients}
    if "all" in normalized:
        normalized = {"claude", "cursor", "gemini"}

    if "claude" in normalized:
        p = root / ".claude" / "settings.json"
        c1 = _merge_json_hook(p, "SessionStart", "tacit hook session-start", matcher_shape=True)
        c2 = _merge_json_hook(p, "Stop", "tacit hook check-files", matcher_shape=True)
        results["claude"] = "updated" if (c1 or c2) else "already installed"

    if "gemini" in normalized or "agy" in normalized or "antigravity" in normalized:
        p = root / ".gemini" / "settings.json"
        c1 = _merge_json_hook(p, "SessionStart", "tacit hook session-start", matcher_shape=True)
        c2 = _merge_json_hook(p, "Stop", "tacit hook check-files", matcher_shape=True)
        results["gemini"] = "updated" if (c1 or c2) else "already installed"

    if "cursor" in normalized:
        p = root / ".cursor" / "hooks.json"
        c1 = _merge_json_hook(p, "sessionStart", "tacit hook session-start", matcher_shape=False)
        c2 = _merge_json_hook(p, "stop", "tacit hook check-files", matcher_shape=False)
        results["cursor"] = "updated" if (c1 or c2) else "already installed"

    if include_git and (root / ".git").is_dir():
        hook_path = root / ".git" / "hooks" / "pre-commit"
        marker = "# tacit-file-table-check"
        snippet = (
            f"\n{marker}\n"
            "if command -v tacit >/dev/null 2>&1; then\n"
            "  tacit hook check-files --staged || true\n"
            "fi\n"
        )
        existing = hook_path.read_text(encoding="utf-8") if hook_path.exists() else "#!/bin/sh\n"
        if marker in existing:
            results["git"] = "already installed"
        else:
            hook_path.parent.mkdir(parents=True, exist_ok=True)
            hook_path.write_text(existing.rstrip() + "\n" + snippet, encoding="utf-8")
            results["git"] = "updated"

    return results
