"""Canonical identities and the version 1 proposal and manifest schemas."""

import hashlib
import json
import math
import re
import unicodedata


class ContractError(ValueError):
    pass


MAX_SLICES = 8
MAX_COMMENT_BYTES = 60_000
MARKER = "<!-- issue-planner:v1:"
OUTCOMES = ("no_split", "split", "needs_clarification")
HEX = re.compile(r"[0-9a-f]{64}")
SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
KEY = re.compile(r"[a-z][a-z0-9_-]{0,39}")
CRITERION = re.compile(r"(?:owner|derived)-[0-9a-f]{64}")
CHECKLIST = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\[[ xX]\]\s+(.+?)\s*$")
HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+?)\s*$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
ADMIN_SYNTAX = re.compile(
    r"[@<>\[\]]|(?:^|\n)\s*(?:/|::)|"
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)(?:\s*:\s*|\s+)"
    r"(?:\S+\s*)?#\d+",
    re.IGNORECASE,
)


def require(condition, reason):
    if not condition:
        raise ContractError(reason)


def strict_json(source):
    def object_from_pairs(pairs):
        value = {}
        for key, entry in pairs:
            require(key not in value, "duplicate JSON field")
            value[key] = entry
        return value

    def reject_constant(_):
        raise ContractError("non-JSON numeric constant")

    def finite_float(value):
        parsed = float(value)
        require(math.isfinite(parsed), "non-JSON numeric constant")
        return parsed

    try:
        return json.loads(
            source, object_pairs_hook=object_from_pairs,
            parse_constant=reject_constant, parse_float=finite_float,
        )
    except (ValueError, RecursionError) as error:
        raise ContractError("malformed or ambiguous JSON") from error


def canonical(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def lf(value):
    return value.replace("\r\n", "\n").replace("\r", "\n")


def issue_contract(title, body):
    return {"title": lf(title), "body": lf(body or "")}


def requirements(title, body, amendments=(), answers=()):
    return {
        **issue_contract(title, body),
        "amendments": [lf(text) for text in amendments],
        "answers": [lf(text) for text in answers],
    }


def criterion_id(origin, text, occurrence=1):
    return f"{origin}-{digest([text, occurrence])}"


def owner_criteria(sources):
    """Recognise checklists and lists under Acceptance Criteria headings."""
    result = {}
    occurrences = {}
    for source in [sources["body"], *sources["amendments"], *sources["answers"]]:
        section_depth = None
        fence = None
        for line in source.split("\n"):
            match = FENCE.match(line)
            if match:
                delimiter = match[1]
                if fence is None:
                    fence = delimiter
                elif delimiter.startswith(fence) and not line[match.end():].strip():
                    fence = None
                continue
            if fence or line.startswith(("    ", "\t", ">")):
                continue
            heading = HEADING.match(line)
            if heading:
                depth = len(heading[1])
                if section_depth is not None and depth <= section_depth:
                    section_depth = None
                if heading[2].casefold() == "acceptance criteria":
                    section_depth = depth
                continue
            item = CHECKLIST.match(line)
            if item is None and section_depth is not None:
                item = LIST_ITEM.match(line)
            if item:
                text = item[1]
                occurrences[text] = occurrences.get(text, 0) + 1
                result[criterion_id("owner", text, occurrences[text])] = text
    return result


def slice_identity(repository, parent, generation, key):
    return digest([repository, parent, generation, key])


def fields(value, *names):
    require(type(value) is dict and set(value) == set(names), "unexpected or missing fields")


def integer(value, minimum=1):
    require(type(value) is int and value >= minimum, "invalid integer")


def token(value, pattern):
    require(isinstance(value, str) and pattern.fullmatch(value), "invalid identifier")


def node_id(value):
    token(value, re.compile(r"[A-Za-z0-9_+=:/-]{1,128}"))


def text(value, maximum=2_000, *, generated=False, single_line=False):
    require(isinstance(value, str) and bool(value.strip()), "missing text")
    require(len(canonical(value)) <= maximum, "text exceeds size limit")
    if generated:
        # Reject instead of rewriting text so the checked and published contracts agree.
        require(
            not ADMIN_SYNTAX.search(value)
            and not any(unicodedata.category(ch).startswith("C") and ch != "\n" for ch in value),
            "generated text contains administrative syntax or control characters",
        )
    if single_line:
        require(not any(ch in value for ch in "\r\n"), "single-line text expected")


def array(value, maximum, minimum=0):
    require(type(value) is list and minimum <= len(value) <= maximum, "invalid list size")


def unique(values):
    require(len(set(values)) == len(values), "duplicate list entry")


def references(values, allowed, maximum):
    array(values, maximum)
    require(all(isinstance(value, str) and value in allowed for value in values), "unknown reference")
    unique(values)


def acyclic(graph):
    """Graph edges go from an issue to the issues it is blocked by."""
    pending = {node: set(blockers) for node, blockers in graph.items()}
    require(all(blockers <= pending.keys() for blockers in pending.values()), "incomplete dependency graph")
    roots = [node for node, blockers in pending.items() if not blockers]
    while roots:
        root = roots.pop()
        del pending[root]
        for node, blockers in pending.items():
            if root in blockers:
                blockers.remove(root)
                if not blockers:
                    roots.append(node)
    require(not pending, "dependency cycle")


def _criteria(criteria):
    array(criteria, 64)
    result = {}
    for entry in criteria:
        fields(entry, "id", "text")
        identifier = entry["id"]
        token(identifier, CRITERION)
        require(identifier not in result, "duplicate acceptance criterion")
        text(entry["text"], generated=identifier.startswith("derived-"))
        if identifier.startswith("derived-"):
            require(identifier == criterion_id("derived", entry["text"]), "invalid derived criterion ID")
        result[identifier] = entry["text"]
    return result


def _coverage(coverage, criteria, owners):
    require(type(coverage) is dict and coverage.keys() == criteria.keys(), "incomplete criterion coverage")
    for entry in coverage.values():
        fields(entry, "owner", "contributors", "evidence")
        references([entry["owner"]], owners, 1)
        references(entry["contributors"], owners, MAX_SLICES)
        require(entry["owner"] not in entry["contributors"], "owner repeated as contributor")
        text(entry["evidence"], generated=True)


def _completion(completion, criteria, owners, coverage):
    fields(completion, "integration_criterion")
    integration = completion["integration_criterion"]
    if integration is not None:
        references([integration], criteria, 1)
        require(coverage[integration]["owner"] in owners, "integration criterion has no owner")


def _integration_dependencies(completion, graph, coverage):
    integration = completion["integration_criterion"]
    if integration is None:
        return
    entry = coverage[integration]
    reachable = set()
    pending = list(graph[entry["owner"]])
    while pending:
        key = pending.pop()
        if key not in reachable:
            reachable.add(key)
            pending.extend(graph[key])
    require(set(entry["contributors"]) <= reachable, "integration contributor is not a predecessor")


def _questions(questions):
    array(questions, 8, 1)
    for question in questions:
        text(question, generated=True)
    unique(questions)


def validate_proposal(proposal, sources, available_paths):
    """Check all untrusted proposal data before any publication work."""
    require(type(proposal) is dict and proposal.get("outcome") in OUTCOMES, "unknown outcome")
    outcome = proposal["outcome"]
    if outcome == "needs_clarification":
        fields(proposal, "outcome", "questions")
        _questions(proposal["questions"])
        return
    extra = ("slices",) if outcome == "split" else ()
    fields(proposal, "outcome", "criteria", "coverage", "completion", *extra)
    criteria = _criteria(proposal["criteria"])
    stated = owner_criteria(sources)
    require(
        {key: value for key, value in criteria.items() if key.startswith("owner-")} == stated,
        "owner-stated criteria do not match the effective requirements",
    )
    require(criteria, "missing acceptance criteria")
    graph = {}
    if outcome == "split":
        array(proposal["slices"], MAX_SLICES, 2)
        for item in proposal["slices"]:
            fields(item, "key", "title", "outcome", "acceptance", "validation", "paths",
                   "depends_on", "constraints", "exclusions")
            key = item["key"]
            token(key, KEY)
            require(key not in graph, "duplicate slice ID")
            text(item["title"], 240, generated=True, single_line=True)
            for name in ("outcome", "validation"):
                text(item[name], generated=True)
            for name in ("acceptance", "constraints", "exclusions"):
                array(item[name], 16, 1 if name == "acceptance" else 0)
                for entry in item[name]:
                    text(entry, generated=True)
            references(item["paths"], available_paths, 16)
            for path in item["paths"]:
                text(path, generated=True, single_line=True)
            require(type(item["depends_on"]) is dict, "dependencies must include reasons")
            graph[key] = item["depends_on"]
            for dependency, reason in item["depends_on"].items():
                token(dependency, KEY)
                text(reason, generated=True)
        acyclic(graph)
    owners = graph.keys() if outcome == "split" else {"parent"}
    coverage = proposal["coverage"]
    _coverage(coverage, criteria, owners)
    _completion(proposal["completion"], criteria, owners, coverage)
    if outcome == "split":
        _integration_dependencies(proposal["completion"], graph, coverage)


def validate_manifest(manifest):
    require(type(manifest) is dict and type(manifest.get("version")) is int
            and manifest["version"] == 1, "unsupported manifest version")
    outcome = manifest.get("outcome")
    require(outcome in OUTCOMES, "unknown outcome")
    common = (
        "version", "repository", "parent", "publisher", "requirements", "generation",
        "proposal", "base", "outcome", "parent_blockers",
    )
    if outcome == "needs_clarification":
        fields(manifest, *common, "questions")
        _questions(manifest["questions"])
    else:
        extra = ("children",) if outcome == "split" else ("original", "original_digest")
        fields(manifest, *common, "criteria", "coverage", "completion", *extra)
    node_id(manifest["repository"])
    node_id(manifest["parent"])
    fields(manifest["publisher"], "app_id", "bot_id", "installation_id")
    for identifier in manifest["publisher"].values():
        integer(identifier)
    token(manifest["requirements"], HEX)
    token(manifest["proposal"], HEX)
    token(manifest["base"], SHA)
    integer(manifest["generation"])
    _node_list(manifest["parent_blockers"])
    require(manifest["parent"] not in manifest["parent_blockers"], "parent blocks itself")
    if outcome == "needs_clarification":
        return
    criteria = _criteria(manifest["criteria"])
    require(criteria, "missing acceptance criteria")
    if outcome == "no_split":
        contract = manifest["original"]
        fields(contract, "title", "body")
        require(all(isinstance(value, str) and value == lf(value) for value in contract.values()),
                "invalid original issue contract")
        require(digest(contract) == manifest["original_digest"], "invalid original contract digest")
        owners = {"parent"}
    else:
        children = manifest["children"]
        array(children, MAX_SLICES, 2)
        graph = {}
        identities = {}
        for child in children:
            fields(child, "key", "issue", "identity", "content", "blocked_by")
            key = child["key"]
            token(key, KEY)
            require(key not in identities, "duplicate slice ID")
            node_id(child["issue"])
            token(child["content"], HEX)
            _node_list(child["blocked_by"])
            require(child["identity"] == slice_identity(
                manifest["repository"], manifest["parent"], manifest["generation"], key,
            ), "incorrect deterministic slice identity")
            identities[key] = child["issue"]
        unique(identities.values())
        external = set(manifest["parent_blockers"])
        require(not (external | {manifest["parent"]}) & set(identities.values()),
                "slice identity collides with an existing issue")
        for child in children:
            blockers = set(child["blocked_by"])
            require(blockers == external or bool(blockers) and blockers <= set(identities.values()),
                    "root must inherit parent blockers; other slices depend only on slices")
            graph[child["issue"]] = blockers - external
        acyclic(graph)
        keys_by_issue = {issue: key for key, issue in identities.items()}
        key_graph = {key: [keys_by_issue[issue] for issue in graph[node]]
                     for key, node in identities.items()}
        owners = identities.keys()
    coverage = manifest["coverage"]
    _coverage(coverage, criteria, owners)
    _completion(manifest["completion"], criteria, owners, coverage)
    if outcome == "split":
        _integration_dependencies(manifest["completion"], key_graph, coverage)


def _node_list(values):
    array(values, 100)
    for value in values:
        node_id(value)
    unique(values)


def encode_record(kind, payload):
    raw = canonical(payload)
    # Keep any user-authored Markdown (including comment delimiters) inside the marker.
    body = f"{MARKER}{kind}\n" + raw.decode().replace("<", "\\u003c").replace(">", "\\u003e") + "\n-->"
    require(len(body.encode()) <= MAX_COMMENT_BYTES, "record exceeds comment size limit")
    return body


def decode_record(body, kind):
    header = f"{MARKER}{kind}\n"
    require(body.startswith(header) and body.endswith("\n-->"), "malformed or unsupported record")
    require(len(body.encode()) <= MAX_COMMENT_BYTES, "record exceeds comment size limit")
    record = strict_json(body[len(header):-4])
    require(body == encode_record(kind, record), "non-canonical record")
    return record
