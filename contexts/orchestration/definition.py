"""
contexts/orchestration/definition.py

The canonical form of a workflow definition, its digest, and the comparison of
two of them (CHY-291, US-060).

Why a canonical form: a reviewer validates a version and a run executes one,
and the only thing that connects the two statements is the definition itself.
`workflow.activated` carries the digest computed here; whoever asks later
whether the productive version is the validated one recomputes it from the
rows and compares two strings.

What goes in is **what a copy carries, minus the ids that change on a copy**:
every column of the definition and of its nodes that `store.copy_graph` copies,
and every edge, named by the refs of its ends. `id`, `lineage_id`, `version`,
`status`, `superseded_by_version`, `created_by` and `created_at` are the
version's identity and history, not its content; two versions with the same
graph have the same digest and differ only there. `scope_id` stays in: the same
graph in another scope composes other context and routes to other models, so
it is a different definition.

The comparison works on the same form, so what the digest says is identical
the comparison shows as identical, by construction.

Pure: rows in, dicts and models out. The digest itself comes from
kernel/digest.py, which CHY-282, CHY-287 and CHY-290 share.

Called by:
  - contexts/orchestration/service.py

Dependencies:
  - kernel.digest · contexts.orchestration.schema · contexts.orchestration.store
"""
from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

from contexts.orchestration import store
from contexts.orchestration.schema import ConnectionChangeOut, NodeChangeOut
from kernel import digest

#: The definition's own content; the rest of its row is identity and history.
DEFINITION_FIELDS: tuple[str, ...] = (
    "name", "description", "scope_id", "risk_class", "risk_classification",
)

#: A node's identity within its version, and its row id: not content.
_NODE_IDENTITY = frozenset({"id", "workflow_id"})

#: Node columns added after the digest was first recorded (CHY-291), each in
#: the form only when set. A definition activated before the column existed
#: has NULL there, and its `workflow.activated` entry carries the digest of a
#: form without the key: leaving an unset value out keeps that digest
#: recomputable, while a set value — which no old definition has — changes the
#: digest as content must. Migration 053: the meaning of a signature (CHY-281).
_NODE_FIELDS_ONLY_WHEN_SET = frozenset({"signature_meaning"})

#: An edge's ends and row id are replaced by the refs of its ends.
_EDGE_IDENTITY = frozenset({"id", "workflow_id", "source_node_id", "target_node_id"})


def canonical_definition(definition_row: Mapping, node_rows: Iterable[Mapping],
                         connection_rows: Iterable[Mapping]) -> dict[str, Any]:
    """The definition as content only, in a fixed order.

    Nodes are sorted by ref and edges by their canonical text, so the same
    graph stored in another row order is the same form. JSONB columns are
    parsed (`store.row_to_dict`) so a value and its text are one thing.
    """
    definition = store.row_to_dict(definition_row)
    refs = {row["id"]: row["node_ref"] for row in node_rows}
    nodes = sorted((node_content(row) for row in node_rows), key=lambda node: node["node_ref"])
    edges = sorted(
        (_edge(dict(row), refs) for row in connection_rows),
        key=digest.canonical_json,
    )
    return {
        **{key: definition.get(key) for key in DEFINITION_FIELDS},
        "nodes": nodes,
        "connections": edges,
    }


def node_content(row: Mapping) -> dict[str, Any]:
    """A node row without its ids: what a copy carries and what an edit changes."""
    return {key: value for key, value in store.row_to_dict(row).items()
            if key not in _NODE_IDENTITY
            and not (key in _NODE_FIELDS_ONLY_WHEN_SET and value is None)}


def definition_digest(canonical: Mapping) -> str:
    """The SHA-256 of a canonical form, as the audit entry carries it."""
    return digest.sha256_hex(canonical)


def _edge(row: dict, refs: Mapping) -> dict[str, Any]:
    edge = {key: value for key, value in row.items() if key not in _EDGE_IDENTITY}
    if isinstance(edge.get("condition"), str):
        # asyncpg hands JSONB back as text on some versions (store.row_to_dict).
        edge["condition"] = json.loads(edge["condition"])
    return {
        "source_node_ref": refs[row["source_node_id"]],
        "target_node_ref": refs[row["target_node_id"]],
        **edge,
    }


# ── comparing two forms ───────────────────────────────────────────────────────

def changed_fields(before: Mapping, after: Mapping) -> list[str]:
    """The keys whose canonical values differ, sorted. Keys only on one side count."""
    keys = set(before) | set(after)
    return sorted(
        key for key in keys
        if digest.canonical_json(before.get(key)) != digest.canonical_json(after.get(key))
    )


def compare_nodes(before: Mapping, after: Mapping) -> list[NodeChangeOut]:
    """Nodes of two canonical forms, matched by ref."""
    old = {node["node_ref"]: node for node in before["nodes"]}
    new = {node["node_ref"]: node for node in after["nodes"]}
    out: list[NodeChangeOut] = []
    for ref in sorted(set(old) | set(new)):
        if ref not in new:
            out.append(NodeChangeOut(node_ref=ref, change="removed"))
        elif ref not in old:
            out.append(NodeChangeOut(node_ref=ref, change="added"))
        else:
            fields = changed_fields(old[ref], new[ref])
            if fields:
                out.append(NodeChangeOut(node_ref=ref, change="changed", fields=fields))
    return out


def _edge_key(edge: Mapping) -> tuple[str, str, str | None]:
    return edge["source_node_ref"], edge["target_node_ref"], edge.get("label")


def compare_connections(before: Mapping, after: Mapping) -> list[ConnectionChangeOut]:
    """Edges of two canonical forms, matched by (source ref, target ref, label).

    An edge that exists on both sides with another condition, mode or limit is
    `changed`. Where one key names several edges on a side — two unlabelled
    edges between the same nodes — they are matched by their full text: equal
    ones are unchanged, the rest are `removed` and `added`, because there is no
    saying which one became which.
    """
    old = _by_key(before["connections"])
    new = _by_key(after["connections"])
    out: list[ConnectionChangeOut] = []
    for key in sorted(set(old) | set(new), key=lambda k: (k[0], k[1], k[2] or "")):
        source, target, label = key
        before_edges, after_edges = old.get(key, []), new.get(key, [])
        if len(before_edges) == 1 and len(after_edges) == 1:
            fields = changed_fields(before_edges[0], after_edges[0])
            if fields:
                out.append(ConnectionChangeOut(source_node_ref=source, target_node_ref=target,
                                               label=label, change="changed", fields=fields))
            continue
        before_texts = Counter(digest.canonical_json(edge) for edge in before_edges)
        after_texts = Counter(digest.canonical_json(edge) for edge in after_edges)
        for _ in (before_texts - after_texts).elements():
            out.append(ConnectionChangeOut(source_node_ref=source, target_node_ref=target,
                                           label=label, change="removed"))
        for _ in (after_texts - before_texts).elements():
            out.append(ConnectionChangeOut(source_node_ref=source, target_node_ref=target,
                                           label=label, change="added"))
    return out


def _by_key(edges: Iterable[Mapping]) -> dict[tuple, list[Mapping]]:
    grouped: dict[tuple, list[Mapping]] = {}
    for edge in edges:
        grouped.setdefault(_edge_key(edge), []).append(edge)
    return grouped
