"""Tool execution handlers for Model Context Protocol (MCP) integrations with Multi-Project support."""

from datetime import datetime, timezone
from functools import wraps
import math
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
import uuid

from ..core.memory_node import MemoryNode
from ..core.storage import MemoryStorage, count_memories_readonly
from ..search.full_text import FullTextSearch
from ..search.temporal import TemporalSearch
from ..utils.config import Config, ProjectRootError
from ..utils.scope import node_matches_scope, resolve_scope_hints


def _guarded(method: Callable[..., Dict[str, Any]]) -> Callable[..., Dict[str, Any]]:
    """Turn a refused project root into an actionable tool result.

    A server started without a workspace must not answer from whichever store
    happens to sit above its working directory; every call instead reports how to
    name the project, which is visible to the agent in the tool result.
    """

    @wraps(method)
    def wrapper(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        try:
            return method(self, *args, **kwargs)
        except ProjectRootError as exc:
            message = f"[TACIT] {exc}"
            return {
                "error": str(exc),
                "count": 0,
                "results": [],
                "success": False,
                "message": message,
                "formatted": message,
            }

    return wrapper


class MemoryMCPHandlers:
    """Core handler logic for Tacit MCP tools supporting multiple projects."""

    def __init__(
        self,
        default_storage: Optional[MemoryStorage] = None,
        project_root: Optional[Path] = None,
        unresolved_reason: Optional[str] = None,
    ):
        self._storage_cache: Dict[str, MemoryStorage] = {}
        #: Which project root owns which database file, so scope hints resolve
        #: against the project actually being read.
        self._storage_roots: Dict[str, Path] = {}
        if default_storage:
            self._default_storage = default_storage
            # Cache default storage under its db path
            self._storage_cache[str(default_storage.db_path.resolve())] = default_storage
        else:
            self._default_storage = None
        #: Pinned once at server start. Resolving the project from the process
        #: CWD on every call let a client that changes directory answer from a
        #: different project's database mid-session.
        self._project_root = Path(project_root).resolve() if project_root else None
        if default_storage and self._project_root is not None:
            self._storage_roots[str(Path(default_storage.db_path).resolve())] = self._project_root
        #: Set when no workspace could be identified at startup. Calls that name a
        #: project explicitly still work; the rest report this instead of guessing.
        self._unresolved_reason = unresolved_reason

    @property
    def project_root(self) -> Path:
        """The project this handler serves, resolved once and then stable."""
        if self._project_root is None:
            try:
                self._project_root = Config.find_project_root()
            except Exception:
                self._project_root = Path.cwd()
        return self._project_root

    def _resolve_storage(self, project: Optional[str] = None) -> MemoryStorage:
        """Resolve or initialize SQLite storage for a given project path or active workspace."""
        if self._default_storage and not project:
            return self._default_storage

        if project:
            registered = Config.list_registered_projects()
            target_path_str = registered.get(project, project)
            try:
                project_root = Config.find_project_root(target_path_str)
            except Exception:
                project_root = Path(target_path_str)
        elif self._default_storage:
            return self._default_storage
        else:
            # No explicit project: use the pinned workspace rather than whatever
            # the CWD happens to be at call time.
            if self._unresolved_reason:
                raise ProjectRootError(self._unresolved_reason)
            project_root = self.project_root

        key = str(project_root.resolve())
        if self._default_storage and self._default_storage.db_path.parent == project_root:
            return self._default_storage

        if key not in self._storage_cache:
            Config.ensure_directories(project_root)
            db_path = Config.get_db_path(project_root)
            self._storage_cache[key] = MemoryStorage(db_path)
            self._storage_roots[str(db_path.resolve())] = Path(project_root).resolve()

        return self._storage_cache[key]

    def _root_for(self, storage: MemoryStorage) -> Path:
        """The project root that owns ``storage`` — scope hints are relative to it.

        A caller may name a different project per call, so the hints must be
        sanitised against *that* root rather than the one pinned at startup.
        """
        try:
            key = str(Path(storage.db_path).resolve())
        except (OSError, TypeError):
            return self.project_root
        recorded = self._storage_roots.get(key)
        if recorded is not None:
            return recorded
        if self._project_root is not None:
            return self._project_root
        return self.project_root

    @staticmethod
    def _no_match_message(prefix: str, scope: Optional[List[str]]) -> str:
        """Explain an empty result, naming the scope filter that emptied it.

        Scope is a filter, so an empty answer is often correct rather than a bug;
        saying which scope produced it (and how to widen it) prevents an agent
        from concluding the memory does not exist.
        """
        if not scope:
            return prefix + "."
        return (
            f"{prefix} within scope [{', '.join(scope)}].\n"
            "Scope filters memories: entries recorded against other subsystems are "
            "excluded. Retry without scope_hint to read the whole workspace."
        )

    @staticmethod
    def _exhaustive_fallback(
        query: str,
        total: int,
        project_root: Optional[Path] = None,
        scope: Optional[List[str]] = None,
        diagnostics: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build the mandatory five-sub-agent sweep for an empty search.

        ``memory_search`` can only see titles, summaries, tags and vectors. A
        genuine memory may use different wording, live in a superseded node, or
        sit in content that was never embedded. Treating an empty page as "this
        project never learned that" is the expensive failure mode: the agent
        silently re-proposes a design that was already rejected. So an empty
        result returns an executable protocol, not a shrug.
        """
        prefix = f"No memory entries found matching query: '{query}'"
        scope_note = ""
        if scope:
            scope_note = (
                f" (Scope [{', '.join(scope)}] filtered this search; retry once without "
                "scope_hint before concluding anything.)"
            )

        if total <= 0:
            return {
                "count": 0,
                "results": [],
                "total_memories": 0,
                "scope": scope,
                "diagnostics": diagnostics or {},
                "fallback": {"strategy": "none", "total": 0},
                "formatted": (
                    f"{prefix}{scope_note}.\n"
                    "The store is empty, so there is genuinely nothing to recall."
                ),
            }

        agent_count = min(5, total)
        chunk_size = max(1, math.ceil(total / agent_count))
        chunks = []
        for index in range(agent_count):
            offset = index * chunk_size
            if offset >= total:
                break
            chunks.append(
                {
                    "agent": len(chunks) + 1,
                    "offset": offset,
                    "limit": min(chunk_size, total - offset),
                }
            )

        project_arg = (
            f'project="{project_root}"'
            if project_root is not None
            else "project=<your absolute workspace root>"
        )
        lines = [
            f"{prefix}{scope_note}.",
            "",
            "[TACIT EXHAUSTIVE FALLBACK — MANDATORY BEFORE SAYING 'NOT FOUND']",
            f"Search is not proof of absence. This store holds {total} memories, and the query "
            "only inspected titles, summaries, tags and vectors.",
            "",
            "Do this now, in order:",
            "1. Retry `memory_search` once WITHOUT `scope_hint`, and try `memory_grep` on the "
            "exact symbol, error code or component name.",
            f"2. If still empty, split the ENTIRE store into {len(chunks)} chunks of about "
            f"{chunk_size} memories (20% each) and spawn {len(chunks)} sub-agents in parallel. "
            "Give sub-agent i exactly the matching call below.",
            "3. Each sub-agent must read its whole chunk and return every node relevant to "
            "the task, with its full UUID and a short verbatim quote as evidence. Nodes marked "
            "[RETRACTED] are included so a wrong turn is visible; do not revive them as guidance.",
            "4. Merge the reports and cite the matching `memory_get(id=...)` nodes. Do not "
            "conclude 'Tacit has nothing' until every chunk has reported.",
            "5. If one chunk is still too large for a context window, split that chunk again "
            "into 20% sub-chunks; never skip a chunk.",
            "",
            "Exact sub-agent calls:",
        ]
        for chunk in chunks:
            lines.append(
                f"  - sub-agent {chunk['agent']}: "
                f"memory_chronicle(limit={chunk['limit']}, offset={chunk['offset']}, "
                f"brief=false, content_chars=0, include_superseded=true, "
                f"include_retracted=true, {project_arg})"
            )

        if diagnostics:
            provider = diagnostics.get("embedding_provider") or "none"
            if diagnostics.get("vector_error"):
                lines.append(
                    f"\nVector channel: FAILED ({diagnostics['vector_error']}). Keyword matching "
                    "was the only channel for this query, which makes the sweep above more "
                    "important, not less."
                )
            elif not diagnostics.get("vector_used") and provider != "none":
                lines.append(
                    "\nVector channel: not used for this query; keyword matching only."
                )
            elif provider == "none":
                lines.append(
                    "\nVector channel: unavailable (GEMINI_API_KEY is not set). Keyword matching "
                    "was the only channel; the sweep above still covers all content."
                )
            if diagnostics.get("stale_embeddings"):
                lines.append(
                    f"\nEmbedding index gap: {diagnostics['stale_embeddings']} memories have no "
                    "usable vector (another model, or never embedded). Run `tacit reindex` to "
                    "repair them; the sweep above circumvents the gap for this query."
                )

        return {
            "count": 0,
            "results": [],
            "total_memories": total,
            "scope": scope,
            "diagnostics": diagnostics or {},
            "fallback": {
                "strategy": "exhaustive_chunked_scan",
                "total": total,
                "chunk_size": chunk_size,
                "agents": len(chunks),
                "chunks": chunks,
            },
            "formatted": "\n".join(lines),
        }

    @_guarded
    def handle_memory_add(
        self,
        content: str,
        type: str = "decision",
        summary: str = "",
        title: str = "",
        tags: Optional[List[str]] = None,
        scope: Optional[List[str]] = None,
        impact: str = "medium",
        parents: Optional[List[str]] = None,
        supersedes: Optional[List[str]] = None,
        related: Optional[List[str]] = None,
        author: str = "ai-agent",
        relation_note: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        project: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create and store an immutable memory node in target project storage."""
        storage = self._resolve_storage(project)
        project_root = self._root_for(storage)
        tags = tags or []
        # Scope is mandatory: it is the filter every read applies, so an unscoped
        # memory would be invisible to every scoped briefing. Fall back to the
        # project's own name, which every scope filter keeps (project-wide).
        scope = [str(entry).strip() for entry in (scope or []) if str(entry).strip()]
        scope_notice = ""
        if not scope:
            scope = [project_root.name]
            scope_notice = (
                f"\n[TACIT SCOPE NOTICE] No `scope` was supplied, so this entry was recorded as "
                f"project-wide knowledge for '{project_root.name}'. Pass the file or directory "
                "paths it affects (or the project name) next time."
            )
        parents = parents or []
        supersedes = supersedes or []
        related = related or []
        metadata = metadata or {}

        # Interactive orphan warning & Intelligent auto-link
        warning_msg = ""
        linked_hint = ""
        suggested_candidates: List[Dict[str, Any]] = []

        if not parents and not supersedes:
            # Look up high-confidence candidate parents across scope, tags, and content
            candidates = storage.find_candidate_parents(
                scope=scope,
                tags=tags,
                title=title,
                summary=summary,
                content=content,
                limit=3,
            )
            if candidates:
                top_cand = candidates[0]
                # If confidence is high (>= 0.38), auto-link instead of leaving an orphan
                if top_cand["score"] >= 0.38:
                    top_node = top_cand["node"]
                    parents = [top_node.id]
                    reasons_str = ", ".join(top_cand["reasons"])
                    linked_hint = f" (Auto-linked to parent: '{top_node.title or top_node.summary}' [`{top_node.id}`] via {reasons_str})"
                else:
                    # Provide interactive warning with suggested parent candidates and memory_link instructions
                    suggested_candidates = candidates
                    cand_lines = []
                    for c in candidates:
                        cn = c["node"]
                        reasons_str = ", ".join(c["reasons"])
                        # Full UUIDs: the notice asks the agent to call
                        # memory_link, which will not accept a prefix.
                        cand_lines.append(f"  • [`{cn.id}`] ({cn.type}) \"{cn.title or cn.summary}\" (affinity: {c['score']:.2f}, {reasons_str})")
                    
                    warning_msg = (
                        f"\n\n[TACIT GRAPH NOTICE]: This entry was created as an isolated ORPHAN node (no `parents` provided).\n"
                        f"Found {len(candidates)} potential causal parent(s) in this scope/subsystem:\n"
                        + "\n".join(cand_lines) + "\n"
                        f"If this memory is derived from or resolves one of these, please link it using:\n"
                        f"  `memory_link(child_id=\"{{node_id_placeholder}}\", parent_id=\"<candidate-id>\")`"
                    )

        # Validate scope paths against the root that will own the memory, not
        # against whatever the process CWD happens to resolve to.
        from ..core.memory_node import validate_scope_paths
        try:
            validate_scope_paths(scope, str(project_root))
        except ValueError as exc:
            return {
                "success": False,
                "scope": scope,
                "message": f"[TACIT] Memory NOT recorded: {exc}",
            }

        node_id = str(uuid.uuid4())
        if warning_msg:
            warning_msg = warning_msg.replace("{node_id_placeholder}", node_id)

        # Titles are embedded into the vector index alongside the summary, so a
        # missing or generic title directly degrades semantic recall. Warn rather
        # than reject: losing the memory outright would be worse.
        title_notice = ""
        if not title or not title.strip():
            title_notice = (
                "\n[TACIT TITLE NOTICE] No `title` was supplied, so an auto-derived snippet is being "
                "embedded instead. Semantic search quality depends on the title — re-record future "
                "entries with a specific, self-contained title."
            )
        elif len(title.strip()) < 15:
            title_notice = (
                f"\n[TACIT TITLE NOTICE] Title '{title.strip()}' is very short. Titles are embedded into "
                "the vector index; a specific phrase is far easier to retrieve later."
            )

        node = MemoryNode(
            id=node_id,
            timestamp=datetime.now().astimezone().timestamp(),
            content=content,
            summary=summary,
            title=title,
            type=type,
            tags=tags,
            scope=scope,
            impact=impact,
            parents=parents,
            related=related,
            author=author,
            metadata=metadata,
        )

        success = storage.add_memory(
            node,
            supersedes=supersedes if supersedes else None,
            relation_reason=relation_note,
        )
        proj_label = f" (Project: {project})" if project else ""
        sup_label = f" [Supersedes: {', '.join(f'`{s[:8]}`' for s in supersedes)}]" if supersedes else ""
        if success:
            file_notice = ""
            try:
                from ..core import project_tree

                store_dir = Config.get_memory_dir(project_root)
                rows = project_tree.load_file_table(store_dir)
                stale_or_missing: List[str] = []
                for sc in scope:
                    rel = project_tree.normalise_rel_path(sc)
                    if not rel:
                        continue
                    target_file = project_root / rel
                    if not target_file.is_file():
                        continue
                    row = rows.get(rel) or {}
                    facts = project_tree.file_facts(project_root, rel)
                    stored_hash = str(row.get("hash") or "")
                    desc = str(row.get("description") or "").strip()
                    if not desc or (stored_hash and stored_hash != str(facts.get("hash") or "")):
                        stale_or_missing.append(rel)
                if stale_or_missing:
                    listed = ", ".join(stale_or_missing[:5])
                    file_notice = (
                        f"\n[TACIT FILE TABLE NOTICE] Scoped file(s) missing/stale in file table: {listed}. "
                        "Call `project_files_update` to keep their descriptions current."
                    )
            except Exception:
                file_notice = ""

            return {
                "success": True,
                "id": node.id,
                "summary": node.summary,
                "type": node.type,
                "scope": scope,
                "parents": parents,
                "supersedes": supersedes,
                "content_hash": node.content_hash,
                "suggested_parents": [
                    {"id": c["node"].id, "summary": c["node"].summary, "type": c["node"].type, "score": c["score"]}
                    for c in suggested_candidates
                ],
                "message": f"Memory recorded [{node.type}]{proj_label}{sup_label}: {node.summary} (ID: {node.id}){linked_hint}{warning_msg}{title_notice}{scope_notice}{file_notice}",
            }
        else:
            return {
                "success": False,
                "id": node.id,
                "scope": scope,
                "message": f"Failed to record memory{proj_label}: duplicate or integrity error.",
            }

    @_guarded
    def handle_memory_link(
        self,
        child_id: str,
        parent_id: str,
        relation: str = "derives_from",
        reason: Optional[str] = None,
        project: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Explicitly link two memory nodes together in the causal graph."""
        storage = self._resolve_storage(project)
        success = storage.link_nodes(
            child_id=child_id,
            parent_id=parent_id,
            relation=relation,
            reason=reason,
        )
        if success:
            return {
                "success": True,
                "child_id": child_id,
                "parent_id": parent_id,
                "relation": relation,
                "message": f"Successfully linked `{child_id[:8]}` -> `{parent_id[:8]}` (relation: '{relation}')",
            }
        else:
            return {
                "success": False,
                "child_id": child_id,
                "parent_id": parent_id,
                "message": f"Failed to link `{child_id}` -> `{parent_id}`: one or both nodes do not exist.",
            }

    @_guarded
    def handle_memory_add_batch(
        self,
        entries: List[Dict[str, Any]],
        project: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Record multiple memory nodes in a single call with intra-batch parent referencing."""
        if not entries:
            return {
                "success": False,
                "count": 0,
                "results": [],
                "message": "No memory entries provided in batch.",
            }

        created_nodes: List[Dict[str, Any]] = []
        created_ids: List[str] = []
        messages: List[str] = []

        for idx, entry in enumerate(entries):
            # Resolve intra-batch parent/supersedes/related references like "$prev", "$0", "#0"
            def resolve_refs(ref_list: Optional[List[str]]) -> List[str]:
                if not ref_list:
                    return []
                resolved = []
                for r in ref_list:
                    if isinstance(r, str):
                        if r in ("$prev", "$previous") and created_ids:
                            resolved.append(created_ids[-1])
                        elif (r.startswith("$") or r.startswith("#")) and r[1:].isdigit():
                            target_idx = int(r[1:])
                            if 0 <= target_idx < len(created_ids):
                                resolved.append(created_ids[target_idx])
                            else:
                                resolved.append(r)
                        else:
                            resolved.append(r)
                    else:
                        resolved.append(str(r))
                return resolved

            entry_parents = resolve_refs(entry.get("parents"))
            entry_supersedes = resolve_refs(entry.get("supersedes"))
            entry_related = resolve_refs(entry.get("related"))

            res = self.handle_memory_add(
                content=entry.get("content", ""),
                type=entry.get("type", "decision"),
                summary=entry.get("summary", ""),
                title=entry.get("title", ""),
                tags=entry.get("tags"),
                scope=entry.get("scope"),
                impact=entry.get("impact", "medium"),
                parents=entry_parents,
                supersedes=entry_supersedes,
                related=entry_related,
                author=entry.get("author", "ai-agent"),
                relation_note=entry.get("relation_note"),
                metadata=entry.get("metadata"),
                project=project,
            )
            if res.get("success"):
                created_nodes.append(res)
                created_ids.append(res["id"])
                messages.append(res.get("message", f"Entry {idx+1} recorded"))
            else:
                messages.append(f"Entry {idx+1} failed: {res.get('message', 'Unknown error')}")

        all_success = len(created_nodes) == len(entries)
        return {
            "success": all_success,
            "count": len(created_nodes),
            "results": created_nodes,
            "message": f"Recorded {len(created_nodes)}/{len(entries)} memory entries in batch:\n" + "\n".join(f"- {m}" for m in messages),
        }

    @_guarded
    def handle_memory_search(
        self,
        query: str,
        type: Optional[str] = None,
        tags: Optional[List[str]] = None,
        limit: int = 10,
        mode: str = "hybrid",
        scope_hint: Optional[List[str]] = None,
        include_superseded: bool = False,
        debug: bool = False,
        project: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Search memories via hybrid FTS5/dense vector engine with RRF fusion."""
        storage = self._resolve_storage(project)
        # Sanitise whatever the agent passed: absolute paths outside this project
        # are dropped, and with no usable hint the active directory is inferred.
        project_root = self._root_for(storage)
        scope_hint = resolve_scope_hints(scope_hint, project_root=project_root)
        diagnostics: Dict[str, Any] = {}
        results = storage.search_hybrid(
            query=query,
            limit=limit,
            mode=mode,
            scope_hint=scope_hint,
            memory_type=type,
            tags=tags,
            include_superseded=include_superseded,
            debug=debug,
            diagnostics=diagnostics,
        )
        # A hosted key can be present while old rows still carry another model's
        # vector width. Saying so turns "search feels bad" into an action
        # (`tacit reindex`) instead of a mystery.
        try:
            from ..search.embeddings import EmbeddingService

            if EmbeddingService.get().available:
                diagnostics["stale_embeddings"] = storage.count_stale_embeddings()
        except Exception:
            pass
        if not results:
            total = storage.get_count()
            return self._exhaustive_fallback(
                query=query,
                total=total,
                project_root=project_root,
                scope=scope_hint,
                diagnostics=diagnostics,
            )

        formatted_lines = [f"Found {len(results)} memory entries for '{query}':\n"]
        items = []
        for item in results:
            node = item["node"]
            score = item.get("score", 0.0)
            date_str = datetime.fromtimestamp(node.timestamp).astimezone().strftime("%Y-%m-%d %H:%M")
            tags_str = f" [tags: {', '.join(node.tags)}]" if node.tags else ""
            prov_str = ""
            if debug and "provenance" in item:
                p = item["provenance"]
                prov_str = f" [bm25_rank: {p.get('bm25_rank')}, vec_rank: {p.get('vec_rank')}]"

            status_flag = f" [{node.status.upper()}]" if node.status != "active" else ""
            formatted_lines.append(f"- [{date_str}] ({node.type.upper()}){status_flag} {node.title or node.summary}")
            formatted_lines.append(f"  Summary: {node.summary}")
            formatted_lines.append(f"  ID: `{node.id}` (Score: {score:.3f}){tags_str}{prov_str}\n")

            entry: Dict[str, Any] = {
                "id": node.id,
                "timestamp": node.timestamp,
                "type": node.type,
                "title": node.title,
                "summary": node.summary,
                "tags": node.tags,
                "impact": node.impact,
                "status": node.status,
                "score": score,
            }
            if debug and "provenance" in item:
                entry["provenance"] = item["provenance"]
            items.append(entry)

        if diagnostics.get("vector_error"):
            formatted_lines.append(
                "\n[Note] The semantic channel failed for this query, so these are "
                "keyword-only results. If they look incomplete, use the exhaustive "
                "five-chunk sweep described by `memory_chronicle`."
            )
        elif diagnostics.get("stale_embeddings"):
            formatted_lines.append(
                f"\n[Note] {diagnostics['stale_embeddings']} memories have no usable vector "
                "(another model, or never embedded), so semantic recall is partial. Run "
                "`tacit reindex`; the exhaustive five-chunk sweep covers the gap meanwhile."
            )

        return {
            "count": len(results),
            "total_memories": storage.get_count(),
            "results": items,
            "diagnostics": diagnostics,
            "formatted": "\n".join(formatted_lines),
        }

    @_guarded
    def handle_memory_get(self, node_id: str, project: Optional[str] = None) -> Dict[str, Any]:
        """Retrieve full details of a single memory by exact UUID, with its lineage.

        Deliberately exact-match only: this tool retrieves one specific node's
        content, and resolving a partial id risks returning a different memory
        than the caller meant. Use ``memory_grep`` or ``memory_search`` to find
        an id first; both print full UUIDs.
        """
        from ..core.memory_dag import MemoryDAG

        storage = self._resolve_storage(project)
        node = storage.get_memory(node_id)
        if not node:
            message = (
                f"No memory node with the exact UUID '{node_id}'. "
                "memory_get requires the complete UUID; use memory_grep or memory_search "
                "to locate the node first."
            )
            # A dropped leading character is the usual slip; name the candidates
            # rather than resolving them, since get must stay exact.
            candidates = storage.find_id_candidates(node_id)
            if candidates:
                listing = "\n".join(
                    f"  {c.id} [{c.type}] {c.title or c.summary}" for c in candidates
                )
                message += f"\nDid you mean one of these?\n{listing}"
            return {"found": False, "message": message}

        # Build lineage tree
        all_nodes = storage.get_all(limit=1000)
        dag = MemoryDAG()
        for n in sorted(all_nodes, key=lambda x: x.timestamp):
            try:
                dag.add_node(n)
            except Exception:
                pass

        ancestors = [dag.get_node(aid) for aid in dag.get_ancestors(node.id) if dag.get_node(aid)]
        descendants = [dag.get_node(did) for did in dag.get_descendants(node.id) if dag.get_node(did)]

        ancestry_tree_lines = []
        if ancestors:
            ancestry_tree_lines.append("CAUSAL ANCESTORS (Foundations):")
            for a in sorted(ancestors, key=lambda x: x.timestamp):
                ancestry_tree_lines.append(f"  └── [{a.type}] {a.title or a.summary} (`{a.id}`)")
        else:
            ancestry_tree_lines.append("CAUSAL ANCESTORS: None (Root Decision)")

        if descendants:
            ancestry_tree_lines.append("\nCAUSAL DESCENDANTS (Derived):")
            for d in sorted(descendants, key=lambda x: x.timestamp):
                ancestry_tree_lines.append(f"  └── [{d.type}] {d.title or d.summary} (`{d.id}`)")
        else:
            ancestry_tree_lines.append("CAUSAL DESCENDANTS: None")

        lineage_block = "\n".join(ancestry_tree_lines)

        # Status alert banner if node is not active
        status_banner = ""
        if node.status == "superseded":
            # Search for successor edge or event
            edges = storage.get_edges()
            successor_edges = [e for e in edges if e.get("parent_id") == node.id and e.get("relation") == "supersedes"]
            if successor_edges:
                succ = successor_edges[0]
                succ_id = succ.get("child_id", "unknown")
                succ_node = storage.get_memory(succ_id)
                succ_title = f' "{succ_node.title or succ_node.summary}"' if succ_node else ""
                reason_str = f': "{succ.get("reason")}"' if succ.get("reason") else ""
                status_banner = f"\n⚠️ SUPERSEDED by {succ_id}{succ_title}{reason_str}\n(This entry is kept for historical lineage; do NOT treat as active guidance.)\n"
            else:
                status_banner = "\n⚠️ SUPERSEDED: This decision has been superseded by a newer entry.\n"
        elif node.status == "retracted":
            status_banner = "\n⚠️ RETRACTED: This entry was recorded in error or invalidated.\n"

        date_str = datetime.fromtimestamp(node.timestamp).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        formatted = f"""==================================================
MEMORY NODE: {node.id}
Type: {node.type.upper()} | Impact: {node.impact.upper()} | Status: {node.status.upper()}
Recorded: {date_str} by {node.author}
Title: {node.title}
=================================================={status_banner}
SUMMARY:
{node.summary}

CONTENT:
{node.content}

TAXONOMY & LINEAGE:
Tags: {', '.join(node.tags) if node.tags else 'None'}
Scope: {', '.join(node.scope) if node.scope else 'Global'}
Parents: {', '.join(node.parents) if node.parents else 'None'}
Children: {', '.join(node.children) if node.children else 'None'}
Related: {', '.join(node.related) if node.related else 'None'}

DECISION TREE / CAUSALITY:
{lineage_block}

INTEGRITY:
Content Hash: {node.content_hash}
Merkle Root: {node.merkle_root}
=================================================="""

        return {
            "found": True,
            "memory": node.to_dict(),
            "formatted": formatted,
        }

    @_guarded
    def handle_memory_grep(
        self,
        keyword: str,
        type: Optional[str] = None,
        limit: int = 50,
        include_superseded: bool = False,
        project: Optional[str] = None,
        scope_hint: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Find memories whose title or summary contains ``keyword`` (substring).

        Cheaper and more literal than ``memory_search``: no embeddings, no
        ranking, no content scan. Useful for locating a known phrase or an exact
        symbol when semantic search is unavailable or too fuzzy.
        """
        storage = self._resolve_storage(project)
        scope_hint = resolve_scope_hints(scope_hint, project_root=self._root_for(storage))
        matches = storage.grep_memories(
            keyword,
            limit=limit,
            memory_type=type,
            include_superseded=include_superseded,
            scope_hint=scope_hint,
        )

        if not matches:
            return {
                "count": 0,
                "results": [],
                "scope": scope_hint,
                "formatted": self._no_match_message(
                    f"No memory title or summary contains '{keyword}'", scope_hint
                )
                + "\ngrep matches titles and summaries only; use memory_search to search "
                "content semantically.",
            }

        needle = keyword.strip().lower()
        lines = [f"{len(matches)} memories matching '{keyword}' in title or summary:\n"]
        items = []
        for node in matches:
            date_str = datetime.fromtimestamp(node.timestamp).astimezone().strftime("%Y-%m-%d %H:%M")
            hit = "title" if needle in (node.title or "").lower() else "summary"
            lines.append(
                f"- [{date_str}] ({node.type.upper()}) {node.title or node.summary} "
                f"[{hit} match] (ID: `{node.id}`)"
            )
            lines.append(f"  Summary: {node.summary}")
            items.append({
                "id": node.id,
                "timestamp": node.timestamp,
                "type": node.type,
                "title": node.title,
                "summary": node.summary,
                "matched_in": hit,
            })

        return {"count": len(matches), "results": items, "formatted": "\n".join(lines)}

    @_guarded
    def handle_memory_recent(
        self,
        days: int = 7,
        limit: int = 20,
        project: Optional[str] = None,
        scope_hint: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Get recent memory items within the specified days in target project."""
        storage = self._resolve_storage(project)
        scope_hint = resolve_scope_hints(scope_hint, project_root=self._root_for(storage))
        temporal = TemporalSearch(storage)
        recent = temporal.get_recent(days=days, limit=limit * 5 if scope_hint else limit)
        if scope_hint:
            project_root = Config.project_root_for_db(storage.db_path)
            recent = [
                node for node in recent
                if node_matches_scope(node.scope or [], scope_hint, project_root=project_root)
            ][:limit]
        if not recent:
            return {
                "count": 0,
                "results": [],
                "scope": scope_hint,
                "formatted": self._no_match_message(
                    f"No memory entries recorded in the last {days} days", scope_hint
                ),
            }

        lines = [f"Recent Memories (Last {days} days - {len(recent)} entries):\n"]
        items = []
        for node in recent:
            date_str = datetime.fromtimestamp(node.timestamp).astimezone().strftime("%Y-%m-%d %H:%M")
            lines.append(f"- [{date_str}] ({node.type}) {node.summary} (ID: `{node.id}`)")
            items.append({
                "id": node.id,
                "timestamp": node.timestamp,
                "type": node.type,
                "summary": node.summary,
            })

        return {
            "count": len(recent),
            "results": items,
            "formatted": "\n".join(lines),
        }

    @_guarded
    def handle_memory_context(
        self,
        timeframe: str = "all",
        budget: Optional[int] = None,
        scope_hint: Optional[List[str]] = None,
        project: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Aggregate relevance-ranked, token-budgeted institutional briefing for agent session bootstrap."""
        from ..core.bootstrap import BootstrapEngine
        storage = self._resolve_storage(project)
        scope_hint = resolve_scope_hints(scope_hint, project_root=self._root_for(storage))
        briefing_res = BootstrapEngine.generate_briefing(
            storage=storage,
            budget=budget if budget is not None else Config.TOKEN_BUDGET,
            scope_hint=scope_hint,
            timeframe=timeframe,
        )
        return briefing_res

    @_guarded
    def handle_memory_chronicle(
        self,
        scope_hint: Optional[List[str]] = None,
        type: Optional[str] = None,
        timeframe: str = "all",
        limit: int = 100,
        offset: int = 0,
        brief: bool = False,
        include_superseded: bool = True,
        include_retracted: bool = False,
        content_chars: int = 4000,
        project: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Return the project's entire memory history, oldest first.

        The deliberate opposite of ``memory_context``: no ranking, no budget, no
        diversity guard — every memory in the order it was recorded, including
        the superseded ones, for "how did this project get here" analysis.
        ``offset`` makes the timeline pageable, which is what lets five
        sub-agents split the store into 20% chunks after a search misses.
        """
        from ..core.chronicle import ChronicleEngine

        storage = self._resolve_storage(project)
        scope_hint = resolve_scope_hints(scope_hint, project_root=self._root_for(storage))
        return ChronicleEngine.build(
            storage=storage,
            scope_hint=scope_hint or None,
            memory_type=type,
            timeframe=timeframe,
            include_superseded=include_superseded,
            include_retracted=include_retracted,
            limit=limit,
            offset=offset,
            brief=brief,
            content_chars=content_chars,
        )

    @_guarded
    def handle_project_structure(
        self,
        refresh: bool = False,
        path: str = "",
        include_gists: bool = True,
        max_lines: int = 400,
        project: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Return the workspace's structural map (names and nesting, never source).

        Captured at ``tacit init`` and refreshable: this is what lets a new
        session learn where things live in one call instead of exploring.
        """
        from ..core import project_tree

        storage = self._resolve_storage(project)
        root = self._root_for(storage)
        store_dir = Config.get_memory_dir(root)

        if refresh:
            # Asking for a refresh is a request for the map to exist: never
            # rebuild a snapshot the workspace has switched off.
            project_tree.update_tree_settings(store_dir, enabled=True)
            project_tree.refresh_snapshot(root, store_dir)

        text = project_tree.render_stored(
            root,
            store_dir,
            path_prefix=path,
            include_gists=include_gists,
            max_lines=max(20, int(max_lines or 400)),
        )
        snapshot = project_tree.load_snapshot(store_dir) or {}
        settings = project_tree.tree_settings(store_dir)
        if snapshot and not settings.get("enabled"):
            text += (
                "\n(Project-tree capture is disabled for this workspace. "
                "Enable it with `tacit structure --enable`.)"
            )
        return {
            "count": int(snapshot.get("entry_count") or 0),
            "repos": snapshot.get("repos") or [],
            "project": str(root),
            "formatted": text,
        }

    @_guarded
    def handle_project_gist(
        self,
        path: str,
        gist: str = "",
        author: str = "ai-agent",
        project: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Attach (or clear) a one-line note describing what a file contains."""
        from ..core import project_tree

        storage = self._resolve_storage(project)
        root = self._root_for(storage)
        store_dir = Config.get_memory_dir(root)

        # Normalised once here, so a dotfile keeps its dot (`.env`, not `env`).
        relative = project_tree.normalise_rel_path(path)
        if not relative:
            return {
                "success": False,
                "message": "[TACIT] project_gist needs a `path` relative to the project root.",
            }
        target = (root / relative)
        try:
            exists = target.exists()
        except OSError:
            exists = False
        if not exists:
            return {
                "success": False,
                "path": relative,
                "message": (
                    f"[TACIT] No such file or directory: '{relative}' under {root}. "
                    "Gists are keyed by project-relative path, and the path must exist."
                ),
            }

        try:
            # The file table is the source of truth; this also records lines,
            # size and content hash so the row can be detected as stale later.
            stored = project_tree.set_file_row(
                root, store_dir, relative, description=gist, by=author
            )
        except OSError as exc:
            return {
                "success": False,
                "path": relative,
                "message": f"[TACIT] Could not store the file row: {exc}",
            }

        if stored is None or not str(stored.get("description") or "").strip():
            return {
                "success": True,
                "path": relative,
                "removed": True,
                "message": f"Description cleared for '{relative}'.",
            }
        return {
            "success": True,
            "path": relative,
            "description": stored.get("description"),
            "lines": stored.get("lines"),
            "message": (
                f"File row updated for '{relative}' "
                f"({project_tree.format_lines(int(stored.get('lines') or 0))} LOC, "
                f"by {stored.get('by')}): {stored.get('description')}\n"
                "It now appears beside that file in `project_structure`."
            ),
        }

    @_guarded
    def handle_project_files_pending(
        self,
        limit: int = 25,
        include_facts: bool = True,
        project: Optional[str] = None,
    ) -> Dict[str, Any]:
        """List files whose row is missing or stale, ready for an agent to fill.

        Line counts, sizes and hashes are computed here, so the agent only has to
        supply a description — and it can supply many at once through
        ``project_files_update``, which is what "fill the table in parallel"
        means in practice.
        """
        from ..core import project_tree

        storage = self._resolve_storage(project)
        root = self._root_for(storage)
        store_dir = Config.get_memory_dir(root)

        res = project_tree.pending_files(root, store_dir, limit=limit, include_facts=include_facts)
        if res["total_pending"] == 0:
            res["formatted"] = (
                f"File table is current: all {res['total_files']} files have a fresh row "
                "with a description. Nothing to fill."
            )
            return res

        lines = [
            f"{res['total_pending']} file(s) need a row "
            f"({res['described']}/{res['total_files']} described). Showing {res['returned']}:",
            "",
        ]
        for entry in res["files"]:
            facts = ""
            if include_facts:
                facts = f" ({project_tree.format_lines(entry.get('lines', 0))} LOC"
                if entry.get("language"):
                    facts += f", {entry['language']}"
                facts += ")"
            reasons = ", ".join(entry.get("reasons") or [])
            lines.append(f"- {entry['path']}{facts} — {reasons}")
        lines += [
            "",
            "Write descriptions in parallel batches with `project_files_update`, e.g.",
            '  project_files_update(entries=[{"path": "...", "description": "contains the payment logic; 12.4k LOC of gateway + refund handling"}, ...])',
            "One compact sentence per file saying what actually lives there. Line counts,",
            "sizes and hashes are recorded by Tacit — do not include them in the description.",
        ]
        res["formatted"] = "\n".join(lines)
        return res

    @_guarded
    def handle_project_files_update(
        self,
        entries: List[Dict[str, Any]],
        by: str = "ai-agent",
        project: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Write many file-table rows at once, recording who and when."""
        from ..core import project_tree

        storage = self._resolve_storage(project)
        root = self._root_for(storage)
        store_dir = Config.get_memory_dir(root)

        res = project_tree.update_file_rows(root, store_dir, entries or [], by=by)
        lines = [
            f"File table updated: {res['count']} row(s) by {by}."
        ]
        for row in res["written"]:
            lines.append(
                f"- {row['path']} ({project_tree.format_lines(int(row.get('lines') or 0))} LOC): "
                f"{row.get('description') or '(facts only)'}"
            )
        for error in res["errors"]:
            lines.append(f"- REJECTED {error['path'] or '(empty path)'}: {error['error']}")
        if res["errors"]:
            lines.append(
                "Rejected entries were skipped, so the others were still recorded. "
                "Paths must exist and be project-relative."
            )
        if res["count"]:
            remaining = project_tree.pending_files(root, store_dir, limit=1)
            lines.append(
                f"{remaining['total_pending']} file(s) still pending."
                if remaining["total_pending"]
                else "The file table is now complete."
            )
        res["formatted"] = "\n".join(lines)
        return res

    @_guarded
    def handle_memory_projects(self) -> Dict[str, Any]:
        """List all discovered / registered project workspaces and their memory counts."""
        registered = Config.list_registered_projects()
        current_root = Config.find_project_root()
        registered[current_root.name] = str(current_root.resolve())

        projects_summary = []
        formatted_lines = ["# Registered Projects & Memory Counts\n"]

        for name, path_str in sorted(registered.items()):
            root = Path(path_str)
            db_path = Config.get_db_path(root)
            # Read-only: listing projects must not migrate the stores it reports
            # on, and must not pay a schema bootstrap for each of them.
            count = count_memories_readonly(db_path)

            projects_summary.append({
                "name": name,
                "path": path_str,
                "memory_count": count,
                "active": (root == current_root),
            })
            active_marker = " *(active)*" if root == current_root else ""
            formatted_lines.append(f"- **{name}**{active_marker}: `{path_str}` — **{count} memories**")

        return {
            "count": len(projects_summary),
            "projects": projects_summary,
            "formatted": "\n".join(formatted_lines),
        }

    @_guarded
    def handle_memory_delete(self, node_id: str, project: Optional[str] = None) -> Dict[str, Any]:
        """Delete a memory node by ID from the project."""
        storage = self._resolve_storage(project)
        deleted = storage.delete_memory(node_id)
        if deleted:
            return {
                "success": True,
                "node_id": node_id,
                "message": f"Memory node `{node_id}` successfully deleted.",
            }
        else:
            return {
                "success": False,
                "node_id": node_id,
                "message": f"Memory node `{node_id}` not found or could not be deleted.",
            }

    @_guarded
    def handle_memory_clear(self, project: Optional[str] = None) -> Dict[str, Any]:
        """Clear all memories in a project."""
        storage = self._resolve_storage(project)
        count = storage.clear_all_memories()
        return {
            "success": True,
            "count": count,
            "message": f"Cleared all {count} memories from project storage.",
        }

    @_guarded
    def handle_memory_pin(
        self,
        ids: Any = None,
        unpin: bool = False,
        project: Optional[str] = None,
        memory_ids: Any = None,
    ) -> Dict[str, Any]:
        """Pin or unpin an array of memory IDs so they appear at the end of memory_context."""
        storage = self._resolve_storage(project)

        raw_ids = ids if ids is not None else memory_ids
        if raw_ids is None:
            raw_ids = []

        if isinstance(raw_ids, str):
            stripped = raw_ids.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                import json
                try:
                    target_ids = json.loads(stripped)
                except Exception:
                    target_ids = [s.strip().strip("'\"") for s in stripped[1:-1].split(",") if s.strip()]
            else:
                target_ids = [s.strip().strip("'\"") for s in stripped.split(",") if s.strip()]
        elif isinstance(raw_ids, (list, tuple, set)):
            target_ids = [str(i).strip() for i in raw_ids if str(i).strip()]
        else:
            target_ids = [str(raw_ids).strip()]

        if not target_ids:
            return {
                "success": False,
                "count": 0,
                "error": "No memory IDs provided to pin.",
                "message": "[TACIT] No memory IDs provided to pin.",
                "formatted": "[TACIT] No memory IDs provided to pin.",
            }

        if unpin:
            res = storage.unpin_memories(target_ids)
            unpinned = res.get("unpinned", [])
            msg = (
                f"Successfully unpinned {len(unpinned)} memory node(s): {', '.join(unpinned)}"
                if unpinned
                else "No matching pinned memories were found to unpin."
            )
            return {
                "success": len(unpinned) > 0,
                "action": "unpin",
                "count": len(unpinned),
                "unpinned": unpinned,
                "message": f"[TACIT] {msg}",
                "formatted": msg,
            }
        else:
            res = storage.pin_memories(target_ids, pinned_by="dev")
            pinned = res.get("pinned", [])
            not_found = res.get("not_found", [])
            lines = []
            if pinned:
                lines.append(f"Successfully pinned {len(pinned)} memory node(s): {', '.join(pinned)}")
                lines.append("These memories will appear at the end of memory_context regardless of score.")
            if not_found:
                lines.append(f"Warning: {len(not_found)} ID(s) not found in memory storage: {', '.join(not_found)}")
            formatted = "\n".join(lines)
            return {
                "success": len(pinned) > 0,
                "action": "pin",
                "count": len(pinned),
                "pinned": pinned,
                "not_found": not_found,
                "message": f"[TACIT] {formatted}",
                "formatted": formatted,
            }
