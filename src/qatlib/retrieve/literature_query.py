"""Pure, bounded queries shared by the literature CLI and MCP tools."""

from __future__ import annotations

import re

from qatlib._errors import QueryInputError
from qatlib.retrieve.index import tokens

from .literature import Snapshot, canonical_json, parse_identifier, source_link

DEFAULT_LIMIT = 10
MAX_LIMIT = 100
MAX_TEXT = 2048
MAX_IDENTIFIER = 256
MAX_RESULTS_BYTES = 512 * 1024
VERSION_INPUT = r"[vV]?[1-9][0-9]{0,8}"
SEARCH_FIELDS = {"text": None, "concept": "concepts", "oracle": "oracle", "resource_field": "resource_fields"}
QUERY_FIELDS = {
    "lookup": ("identifier", "version"),
    "search": tuple(SEARCH_FIELDS),
    "audit": ("identifier", "version", "locator"),
}
DESCRIPTIONS = {
    "lookup": "Resolve an arXiv ID, publisher DOI, or paper alias. Select an exact arXiv version for findings.",
    "search": "Find lexical Lean interface candidates with pinned source locations and coverage.",
    "audit": "Find recorded errata for one exact arXiv version, optionally narrowed to a locator.",
}


def _query_arguments(action, arguments):
    fields = QUERY_FIELDS[action]
    if not isinstance(arguments, dict) or arguments.keys() - set(fields) - {"limit"}:
        raise QueryInputError("unexpected literature query parameter")
    if action != "search" and "identifier" not in arguments:
        raise QueryInputError("a paper identifier is required")
    if action == "search" and not any(field in arguments for field in fields):
        raise QueryInputError("provide text, --concept, --oracle or --resource-field")
    limit = arguments.get("limit", DEFAULT_LIMIT)
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise QueryInputError(f"limit must be an integer in 1..{MAX_LIMIT}")

    query = {"limit": limit}
    for field in fields:
        if field not in arguments:
            continue
        value = arguments[field]
        length = MAX_IDENTIFIER if field == "identifier" else MAX_TEXT
        if not isinstance(value, str) or not value.strip() or len(value) > length:
            raise QueryInputError(f"{field} must be nonblank text of at most {length} characters")
        if field == "version" and not re.fullmatch(VERSION_INPUT, value):
            raise QueryInputError("version must be a positive arXiv revision such as v3")
        try:
            value.encode("utf-8")
        except UnicodeError as error:
            raise QueryInputError(f"{field} must be valid UTF-8 text") from error
        query[field] = value.strip()
    if "version" in query:
        query["version"] = "v" + query["version"].lower().removeprefix("v")
    return query


def _locator(value):
    value = " ".join(value.casefold().split())
    match = re.fullmatch(r"(eq(?:uation)?|thm|theorem)\.?\s*(\(?[0-9].*)", value)
    if match:
        label, number = match.groups()
        if re.fullmatch(r"\([0-9][0-9.a-z]*\)", number):
            number = number[1:-1]
        return ("eq" if label.startswith("eq") else "theorem", number)
    return value


def _errata(snapshot, paper, source, locator=None):
    interfaces = {row["fqn"]: row for row in paper["interfaces"]}
    target = _locator(locator) if locator is not None else None
    for finding in paper["errata"]:
        for field, disposition in (("affected", "AFFECTED"), ("fixed_in", "FIXED_IN")):
            for location in finding[field]:
                if location["version"] != source["version"]:
                    continue
                matched = next((value for value in location["locators"] if _locator(value) == target), None)
                if target is not None and matched is None:
                    continue
                correction = interfaces.get(finding["correction_fqn"])
                yield {key: value for key, value in finding.items() if key not in ("affected", "fixed_in")} | {
                    "paper_id": paper["paper_id"], "disposition": disposition, "source": source,
                    "matched_location": location, "matched_locator": matched,
                    "correction_url": source_link(snapshot._manifest, correction) if correction else None,
                }


def _interface(snapshot, paper, item):
    return {**item, "paper_id": paper["paper_id"], "arxiv_id": paper["arxiv_id"],
            "import": "import " + item["module"], "source_commit": snapshot._manifest["source_commit"],
            "source_url": source_link(snapshot._manifest, item)}


def _paper_query(snapshot, action, query):
    try:
        key, embedded, kind = parse_identifier(query["identifier"])
    except ValueError as error:
        raise QueryInputError(str(error)) from error
    explicit = query.get("version")
    if embedded and explicit and embedded != explicit:
        raise QueryInputError("identifier and version select different arXiv revisions")
    version = embedded or explicit
    paper = snapshot._identities.get(key)
    if paper is None:
        return "NO_MATCH", [], [], "No matching paper in this snapshot."

    versions = {source["version"]: source for source in paper["sources"]}
    source = versions.get(version)
    known = list(versions)
    if (action == "audit" or version) and (source is None or kind == "doi"):
        return ("SOURCE_VERSION_UNKNOWN", [], known,
                "Select an indexed arXiv version via its arXiv ID or paper alias. Publisher DOIs identify works.")

    findings = list(_errata(snapshot, paper, source, query.get("locator"))) if source else []
    if action == "audit":
        return ("MATCH" if findings else "NO_MATCH", findings, known,
                "Findings apply to the selected text and locators. Coverage is partial.")
    claims = [row for row in paper["claims"] if row["version"] == version]
    fqns = {fqn for claim in claims for fqn in claim["interfaces"]}
    fqns.update(row["correction_fqn"] for row in findings)
    interfaces = [_interface(snapshot, paper, row) for row in paper["interfaces"] if row["fqn"] in fqns]
    result = {key: paper[key] for key in ("paper_id", "title", "arxiv_id", "dois", "aliases")}
    result.update(source_versions=paper["sources"], selected_source=source, claims=claims,
                  interfaces=interfaces, errata=findings)
    return ("MATCH", [result], known,
            "A bibliographic match contains version-specific findings only when the version is selected.")


def _search(snapshot, query):
    text = query.get("text", "")
    words = set(tokens(text))
    if len(words) > 32:
        raise QueryInputError("search supports at most 32 distinct tokens")
    filters = [(field, query[key].casefold()) for key, field in SEARCH_FIELDS.items() if field and key in query]
    matches = []
    for paper in snapshot._papers:
        for item in paper["interfaces"]:
            if any(needle not in {tag.casefold() for tag in item[field]} for field, needle in filters):
                continue
            exact = text.casefold() == item["fqn"].casefold()
            searchable = " ".join((item["fqn"], item["source_signature"], item["machine_scope"],
                                   *item["concepts"], *item["oracle"], *item["resource_fields"]))
            overlap = len(words.intersection(tokens(searchable))) if words else 0
            if not text or exact or overlap:
                matches.append(((not exact, -overlap, item["fqn"], paper["arxiv_id"]), paper, item))
    matches.sort(key=lambda match: match[0])
    results = []
    for _, paper, item in matches[:query["limit"]]:
        claims = [{"id": claim["id"], "version": claim["version"], "coverage": claim["coverage"]}
                  for claim in paper["claims"] if item["fqn"] in claim["interfaces"]]
        results.append({**_interface(snapshot, paper, item), "mapped_claims": claims})
    return results, len(matches)


def _bounded_copy(value, limit, truncated):
    """Give the caller independent result data and cap every variable-length result list."""
    if isinstance(value, dict):
        return {key: _bounded_copy(item, limit, truncated) for key, item in value.items()}
    if isinstance(value, list):
        if len(value) > limit:
            truncated.append(True)
        return [_bounded_copy(item, limit, truncated) for item in value[:limit]]
    return value


def execute(snapshot: Snapshot, action: str, arguments: dict) -> dict:
    query = _query_arguments(action, arguments)
    if action == "search":
        rows, total = _search(snapshot, query)
        status = "RELATED_ONLY" if rows else "NO_MATCH"
        versions = []
        note = "Interface hits are lexical candidates. Check Lean types, premises and consumers separately."
    else:
        status, rows, versions, note = _paper_query(snapshot, action, query)
        total = len(rows)

    limit = query["limit"]
    truncated = []
    results = []
    size = 2  # JSON array brackets
    for row in rows[:limit]:
        item = _bounded_copy(row, limit, truncated)
        # A record's terminating LF accounts for its separator in the array.
        size += len(canonical_json(item))
        if size > MAX_RESULTS_BYTES:
            truncated.append(True)
            break
        results.append(item)
    known = _bounded_copy(versions, limit, truncated)
    manifest = snapshot._manifest
    return {
        "schema_version": manifest["schema_version"], "snapshot_id": manifest["snapshot_id"],
        "source_repository": manifest["source_repository"], "source_commit": manifest["source_commit"],
        "source_date": manifest["source_date"], "lean_toolchain": manifest["lean_toolchain"],
        "dependency_lock_sha256": manifest["dependency_lock_sha256"], "status": status, "query": query,
        "results": results, "known_versions": known, "total": total, "truncated": len(results) < total or bool(truncated),
        "limitations": [manifest["scope"], note, "Proof audit and scientific review are not attested."],
    }
