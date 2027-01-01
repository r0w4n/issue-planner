"""Only tracked regular files at the checked-out commit are readable by tools."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import PurePosixPath

from .contract import ContractError, canonical, fields, require
from .limits import LIMITS


EMPTY_SEARCH_FEEDBACK = (
    "No search matches; do not continue searching; synthesize a proposal "
    "from evidence already gathered or read a known relevant file."
)


def visible_path(path):
    parts = PurePosixPath(path).parts
    return bool(parts) and PurePosixPath(path).as_posix() == path and all(
        part not in (".", "..", "/") and part != ".git"
        and not part.lower().startswith((".env", "id_rsa", "id_ed25519"))
        and not part.lower().endswith((".pem", ".p12", ".pfx", ".key"))
        and not any(ord(character) < 32 or ord(character) == 127 for character in part)
        for part in parts
    )


class Checkout:
    def __init__(self, root):
        self.root = root
        self.paths = self._tracked()
        self.bytes_read = 0
        self.calls = 0
        self.seen = {}
        self.results = set()
        self.stalled_calls = 0
        self.inspected = set()
        self._prefixes = {}

    def _tracked(self):
        with subprocess.Popen(
            ["git", "-C", self.root, "ls-tree", "-rz", "--full-tree", "HEAD"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ) as tree:
            try:
                data = tree.stdout.read(LIMITS.tree_bytes + 1)
                require(len(data) <= LIMITS.tree_bytes, "checkout tree exceeds metadata byte limit")
                require(tree.wait(timeout=5) == 0, "could not read the checked-out Git tree")
            finally:
                if tree.poll() is None:
                    tree.kill()
                    tree.wait()
        result = set()
        for entry in data.split(b"\0")[:-1]:
            metadata, name = entry.split(b"\t", 1)
            mode, kind, _ = metadata.split()
            if kind != b"blob" or mode not in (b"100644", b"100755"):
                continue
            try:
                path = name.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if visible_path(path):
                result.add(path)
        require(len(result) <= LIMITS.tree_paths, "checkout tree exceeds path count limit")
        return frozenset(result)

    def _read(self, path, maximum):
        require(path in self.paths, "tool path is not a tracked, readable regular file")
        cached = self._prefixes.get(path)
        if cached is not None:
            prefix, complete = cached
            if len(prefix) >= maximum or complete:
                return prefix[:maximum]
        remaining = LIMITS.repository_bytes - self.bytes_read
        require(remaining > 0, "repository read byte budget exhausted")
        # A cached prefix may be reread to verify it is unchanged, but only
        # bytes beyond that verified prefix consume the remaining budget.
        allowance = min(maximum, remaining + (len(cached[0]) if cached else 0))
        flags = os.O_RDONLY | os.O_NOFOLLOW
        descriptor = os.open(self.root, flags | os.O_DIRECTORY)
        try:
            folders = PurePosixPath(path).parts
            for part in folders[:-1]:
                next_fd = os.open(part, flags | os.O_DIRECTORY, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = next_fd
            child = os.open(folders[-1], flags | os.O_NONBLOCK, dir_fd=descriptor)
            with os.fdopen(child, "rb") as file:
                require(stat.S_ISREG(os.fstat(file.fileno()).st_mode), "tool path is not a regular file")
                data = file.read(allowance)
        finally:
            os.close(descriptor)
        already_read = len(cached[0]) if cached and data.startswith(cached[0]) else 0
        new_bytes = len(data) - already_read
        require(new_bytes <= remaining, "repository read byte budget exhausted")
        self.bytes_read += new_bytes
        self.inspected.add(path)
        # Searches often revisit the same first N files with distinct literal
        # queries. Reuse only bytes already fetched from a tracked regular file;
        # a longer read must still open the file safely and charge new bytes.
        self._prefixes[path] = (data, len(data) < allowance)
        return data

    @staticmethod
    def _text(data):
        return "" if b"\0" in data else data.decode("utf-8", errors="replace")

    def call(self, name, parameters):
        self.calls += 1
        require(self.calls <= LIMITS.tool_calls, "tool call budget exhausted")
        identity = canonical([name, parameters])
        repeated_request = identity in self.seen
        if repeated_request:
            result = self.seen[identity]
        elif name == "read":
            fields(parameters, "path")
            path = parameters["path"]
            require(isinstance(path, str), "tool path must be a string")
            result = self._text(self._read(path, LIMITS.tool_read_bytes))
        elif name == "search":
            fields(parameters, "query", "prefix")
            result = self._search(parameters["query"], parameters["prefix"])
        else:
            raise ContractError("unknown model exploration tool")
        if not repeated_request:
            self.seen[identity] = result
        # No progress means no new information: an empty result, or one the
        # model has already received. A capped scan reports territory it
        # eliminated plus a query-specific narrowing instruction, so distinct
        # capped searches are progress, not stalls.
        if repeated_request:
            category = "identical-repeat"
        elif not result:
            category = "empty-result"
        elif result in self.results:
            category = "already-seen"
        else:
            category = "new-information"
        self.stalled_calls = self.stalled_calls + 1 if category != "new-information" else 0
        self.results.add(result)
        # Only fixed labels and integer counters may enter the Actions log.
        # Never print model parameters, paths, checkout content or tool output.
        tool_type = "read" if name == "read" else "search" if name == "search" else "unknown"
        print(f"Exploration: tool={tool_type} category={category} calls={self.calls} "
              f"stalled={self.stalled_calls} bytes={self.bytes_read} "
              f"inspected={len(self.inspected)}", file=sys.stderr)
        require(self.stalled_calls < LIMITS.no_progress_calls, "exploration made no progress")
        response = EMPTY_SEARCH_FEEDBACK if name == "search" and not result else result
        if repeated_request:
            guidance = ("Repeated identical request: cached result above. "
                        "Narrow the search or read a different tracked file.")
            if not result:
                guidance = ("Repeated identical request: cached empty result above. "
                            "Use known evidence or read a different tracked file.")
            return response + ("\n" if response else "") + guidance
        return response

    def _search(self, query, prefix):
        require(isinstance(query, str) and 1 <= len(query) <= LIMITS.search_query,
                "invalid literal search query")
        require(isinstance(prefix, str), "invalid search prefix")
        # Directory prefixes commonly arrive with a trailing separator. Accept
        # one canonical trailing slash while keeping the underlying path
        # subject to the same traversal and sensitive-path checks as reads.
        directory = prefix[:-1] if prefix.endswith("/") else prefix
        require(not prefix.endswith("//") and (not prefix or (directory and visible_path(directory))),
                "invalid search prefix")
        paths = sorted(path for path in self.paths
                       if not directory or path == directory or path.startswith(directory + "/"))
        needle = query.casefold()
        matches = [path for path in paths if needle in path.casefold()]
        if matches:
            return "\n".join(matches[:LIMITS.search_hits])
        remaining = LIMITS.repository_bytes - self.bytes_read
        require(remaining > 0, "repository read byte budget exhausted")
        allowance = min(LIMITS.search_scan_bytes, max(0, remaining - LIMITS.tool_read_bytes))
        end = self.bytes_read + allowance
        hits = []
        for index, path in enumerate(paths):
            if index >= LIMITS.search_scan_files or self.bytes_read == end:
                hits.append(f"Content scan capped at {min(index, LIMITS.search_scan_files)} files "
                            f"for {query!r} under {directory or 'the checkout'}. "
                            "Narrow the prefix or read a candidate file.")
                return "\n".join(hits)
            content = self._text(self._read(path, min(LIMITS.search_file_bytes, end - self.bytes_read)))
            match = next((line for line in content.splitlines() if needle in line.casefold()), "")
            if match:
                hits.append(f"{path}: {match[:LIMITS.search_excerpt]}")
                if len(hits) == LIMITS.search_hits:
                    break
        return "\n".join(hits)
