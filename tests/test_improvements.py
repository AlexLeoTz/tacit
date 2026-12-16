"""Tests for session hooks, search tokenization/literal channel, orphan auto-linking, and AST file table."""

from __future__ import annotations

import json
from pathlib import Path

from src.core import hooks, project_tree
from src.core.memory_node import MemoryNode
from src.core.storage import MemoryStorage
from src.search.hybrid import HybridSearchEngine, _fts_terms
from src.utils.config import Config


def _make_node(
    nid: str,
    title: str,
    summary: str,
    content: str = "Detailed content.",
    scope=None,
    tags=None,
    ts: float = 1000.0,
    parents=None,
) -> MemoryNode:
    return MemoryNode(
        id=nid,
        timestamp=ts,
        content=content,
        summary=summary,
        title=title,
        type="decision",
        tags=tags or ["core"],
        scope=scope or ["src"],
        impact="medium",
        parents=parents or [],
    )


def test_require_project_root_allows_existing_tacit_store_even_if_subdir_registered(
    tmp_path, monkeypatch
):
    project = tmp_path / "repo"
    (project / ".tacit").mkdir(parents=True)
    nested = project / "nested"
    nested.mkdir()

    monkeypatch.setattr(
        Config,
        "_load_projects_registry",
        classmethod(lambda cls: {"nested": str(nested)}),
    )
    resolved = Config.require_project_root(project, explicit=False)
    assert resolved == project.resolve()


def test_install_client_hooks_idempotent_and_session_start(tmp_path):
    project = tmp_path / "proj"
    (project / ".tacit").mkdir(parents=True)
    db_path = project / ".tacit" / "memory.db"
    storage = MemoryStorage(db_path)
    storage.add_memory(
        _make_node(
            "11111111-1111-1111-1111-111111111111",
            "Use SQLite WAL mode",
            "Enabled WAL mode for concurrent reads.",
            scope=["proj"],
        )
    )

    first = hooks.install_client_hooks(project)
    assert first["claude"] == "updated"
    assert first["gemini"] == "updated"
    assert first["cursor"] == "updated"

    second = hooks.install_client_hooks(project)
    assert second["claude"] == "already installed"
    assert second["gemini"] == "already installed"
    assert second["cursor"] == "already installed"

    claude_cfg = json.loads((project / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert len(claude_cfg["hooks"]["SessionStart"]) == 1
    assert len(claude_cfg["hooks"]["Stop"]) == 1

    ctx = hooks.session_start_context(project)
    assert "Use SQLite WAL mode" in ctx


def test_fts_terms_preserves_identifiers_and_paths():
    terms = _fts_terms("how does memory_search handle src/core/storage.py")
    assert "memory" in terms
    assert "search" in terms
    assert "storage" in terms
    assert "how" not in terms
    assert "does" not in terms


def test_hybrid_search_finds_scope_paths_and_snake_case_symbols(tmp_path):
    db_path = tmp_path / "memory.db"
    storage = MemoryStorage(db_path)
    storage.add_memory(
        _make_node(
            "aaaa1111-1111-1111-1111-111111111111",
            "Fix memory_search identifier matching",
            "Updated tokenization for snake_case symbols.",
            content="Fixed _fts_terms in hybrid search.",
            scope=["src/search/hybrid.py"],
            tags=["search", "fts5"],
            ts=2000.0,
        )
    )
    storage.add_memory(
        _make_node(
            "bbbb2222-2222-2222-2222-222222222222",
            "Unrelated UI theme note",
            "Dark mode colors.",
            content="How does the UI work with CSS.",
            scope=["src/ui/theme.css"],
            tags=["ui"],
            ts=2100.0,
        )
    )

    conn = storage._get_connection()
    try:
        res_sym = HybridSearchEngine.search(conn, "memory_search", mode="keyword")
        assert res_sym
        assert res_sym[0]["node"].id == "aaaa1111-1111-1111-1111-111111111111"

        res_path = HybridSearchEngine.search(conn, "src/search/hybrid.py", mode="keyword")
        assert res_path
        assert res_path[0]["node"].id == "aaaa1111-1111-1111-1111-111111111111"
    finally:
        conn.close()


def test_link_orphans_connects_sibling_subsystem_memories(tmp_path):
    db_path = tmp_path / "memory.db"
    storage = MemoryStorage(db_path)
    parent_id = "11111111-1111-1111-1111-111111111111"
    child_id = "22222222-2222-2222-2222-222222222222"

    storage.add_memory(
        _make_node(
            parent_id,
            "Hybrid search architecture",
            "Combines BM25 and vector retrieval.",
            scope=["src/search/hybrid.py"],
            tags=["search", "architecture"],
            ts=1000.0,
        )
    )
    storage.add_memory(
        _make_node(
            child_id,
            "Embedding provider precedence",
            "Gemini is default for hybrid search.",
            scope=["src/search/embeddings.py"],
            tags=["search", "embeddings"],
            ts=2000.0,
        )
    )

    dry = storage.link_orphans(min_score=0.35, dry_run=True)
    assert len(dry) == 1
    assert dry[0]["child_id"] == child_id
    assert dry[0]["parent_id"] == parent_id

    linked = storage.link_orphans(min_score=0.35, dry_run=False)
    assert len(linked) == 1
    child = storage.get_memory(child_id)
    assert child is not None
    assert parent_id in child.parents


def test_auto_populate_file_table_extracts_ast_and_preserves_manual(tmp_path):
    project = tmp_path / "proj"
    store_dir = project / ".tacit"
    (project / "src").mkdir(parents=True)
    store_dir.mkdir(parents=True)

    py_file = project / "src" / "alpha.py"
    py_file.write_text(
        '"""Alpha module docstring."""\n\nclass Engine:\n    pass\n\ndef run():\n    pass\n',
        encoding="utf-8",
    )
    md_file = project / "README.md"
    md_file.write_text("# My Project\n\nHello.\n", encoding="utf-8")

    # Pre-seed a manual description for README.md
    project_tree.set_file_row(
        project, store_dir, "README.md", description="Manual project readme", by="dev"
    )

    res = project_tree.auto_populate_file_table(project, store_dir)
    assert res["updated"] == 1

    rows = project_tree.load_file_table(store_dir)
    assert "Alpha module docstring" in rows["src/alpha.py"]["description"]
    assert "Engine" in rows["src/alpha.py"]["description"]
    assert rows["src/alpha.py"]["by"] == "auto-ast"
    assert rows["README.md"]["description"] == "Manual project readme"
    assert rows["README.md"]["by"] == "dev"
