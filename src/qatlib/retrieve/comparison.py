"""Conservative evidence for comparing interfaces before sharing or migrating them."""
from __future__ import annotations

from collections import Counter
from difflib import unified_diff
from hashlib import sha256
import re

from .catalog import dump, version


def _typed_header(text):
    """Skip inferred return types. A binder by itself is not a declaration type."""
    depth = 0
    for index, char in enumerate(text):
        if char in "({[⦃":
            depth += 1
        elif char in ")}]⦄":
            depth -= 1
        elif char == ":" and depth == 0:
            tail = text[index + 1:].strip()
            return bool(tail) and not tail.startswith("=")
    return False


def signature(row):
    """Preserve every binder, including section variables of source-only declarations."""
    if row["evidence"] == "private" or not row["statement"].strip():
        return None
    text = row["statement"]
    context = row["variables"]
    if row["evidence"] == "registry":
        # Only remove the name in the inventory's theorem/lemma header. The
        # first colon of a source declaration can be inside an explicit binder.
        text = re.sub(r"^\s*(?:theorem|lemma)\s+\S+\s*:\s*", "", text, count=1)
        context = []
    elif not _typed_header(text):
        return None
    if not text.strip():
        return None
    kind = "theorem" if row["kind"] in ("theorem", "lemma") else row["kind"]
    key = (row["evidence"], kind, context, " ".join(text.split()))
    return sha256(dump(key).encode()).hexdigest()


def _users(cat, ident):
    rows = cat.db.execute(
        "SELECT i.lib,i.module,i.fqn FROM edges e JOIN inventory i ON e.src=i.id "
        "WHERE e.kind='proof' AND e.dst=? ORDER BY i.lib,i.module,i.fqn", (ident,))
    return [dict(library=lib, module=module, fqn=fqn) for lib, module, fqn in rows]


def _display(row):
    return [*row["variables"], *row["statement"].splitlines()]


def compare(cat, ids, *, sample=5):
    """Compare observed declarations. No conversion or equality is inferred."""
    entries, papers = [], set()
    for ident in ids[:sample]:
        row = cat.detail(ident)
        users = _users(cat, ident)
        for user in users:
            _, marker, rest = user["module"].partition(".Papers.")
            if marker:
                papers.add((cat.libs[user["library"]]["repository"], rest.split(".")[0]))
        entries.append(dict(declaration=row, proof_users=len(users), users=users,
                            normalized_signature=signature(row)))
    rows = [entry["declaration"] for entry in entries]
    anchor = rows[0]
    paths = Counter(path for row in rows for path in row["paths"])
    common = sorted(path for path, n in paths.items() if n == len(rows))
    for entry in entries[1:]:
        row = entry["declaration"]
        entry["differences"] = dict(
            against=dict(library=version(anchor["library"]), fqn=anchor["fqn"]),
            type_and_context=list(unified_diff(_display(anchor), _display(row),
                                               fromfile=anchor["fqn"], tofile=row["fqn"], lineterm="")),
            extra_tags=sorted(set(row["facets"])-set(anchor["facets"])),
            absent_tags=sorted(set(anchor["facets"])-set(row["facets"])))
    signatures = {entry["normalized_signature"] for entry in entries}
    same = None not in signatures and len(signatures) == 1
    identities = {(row["library"]["repository"], row["fqn"]) for row in rows}
    proofs = all(row["kind"] in ("theorem", "lemma") for row in rows)
    if len(identities) < 2:
        action = "check-version-history" if len(rows) > 1 else "inspect-single-declaration"
    elif not same:
        action = "check-representation-bridge" if common else "retain-separate-pending-review"
    elif not proofs:
        action = "compare-definition-bodies"
    elif any(".Papers." in row["module"] for row in rows):
        action = "review-shared-interface"
    else:
        action = "test-direct-reuse"
    return dict(action=action, entries=entries, total=len(ids), omitted=len(ids)-len(entries),
                common_paths=common, paper_callers=sorted(papers), matching_signature_text=same,
                possible_redundant_declarations=len(identities)-1 if same and proofs else None,
                verification="Compare all binders, model, direction and units. Replay each consumer "
                             "under its own lock and inspect the resulting proof references.",
                evidence="Displayed entries only. Signature text and tags cannot establish equivalence. "
                         "Consumer counts cover inspected proof bodies only.")


def focus(cat, names, limit):
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    ids, missing = {}, []
    for name in names:
        hits = cat.search(name, limit=1000, exact=True)["results"]
        if not hits:
            missing.append(name)
        for row in hits:
            ids[row["id"]] = None
    return dict(**cat.coverage(), requested=names, missing=missing,
                comparison=compare(cat, list(ids), sample=limit) if ids else None)
