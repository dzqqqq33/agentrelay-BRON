#!/usr/bin/env python3
"""Generic repository sanitization audit for secrets and hardcoded personal paths.

Uses purely structural regex rules so the audit script itself contains no
private identifiers, hostnames, ports, or paths.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys
from typing import Iterable

PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "raw API key (sk-*)"),
    (re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"), "raw GitHub personal access token"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "raw Google API key"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "raw AWS access key ID"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]+PRIVATE KEY-----"), "raw private key header"),
    (re.compile(r"(?<![A-Za-z0-9_])/(?:home|Users)/[A-Za-z0-9._-]+/"), "hardcoded personal home path"),
    (
        re.compile(r"(?<![A-Za-z0-9_])/[a-z][a-z0-9_-]{1,15}/workspace/[A-Za-z0-9._-]+"),
        "hardcoded workspace absolute path",
    ),
    (
        re.compile(r"(?<![A-Za-z0-9_])/[a-z][a-z0-9_-]{1,15}/usercache[0-9]*/[A-Za-z0-9._-]+"),
        "hardcoded shared cache path",
    ),
)


def _is_binary(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            chunk = stream.read(8192)
        return b"\x00" in chunk
    except OSError:
        return True


def scan_file(path: Path, display_name: str | None = None) -> list[tuple[str, int, str]]:
    if not path.is_file() or _is_binary(path):
        return []
    label_path = display_name or str(path)
    findings: list[tuple[str, int, str]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for regex, label in PATTERNS:
            if regex.search(line):
                findings.append((label_path, lineno, label))
    return findings


def iter_repo_files(repo_root: Path, include_untracked: bool = True) -> list[Path]:
    cmds = [["git", "-C", str(repo_root), "ls-files", "-z"]]
    if include_untracked:
        cmds.append(["git", "-C", str(repo_root), "ls-files", "--others", "--exclude-standard", "-z"])
    seen: set[str] = set()
    files: list[Path] = []
    for cmd in cmds:
        out = subprocess.check_output(cmd)
        for raw in out.split(b"\x00"):
            if not raw:
                continue
            rel = raw.decode("utf-8", errors="surrogateescape")
            if rel in seen:
                continue
            seen.add(rel)
            p = repo_root / rel
            if p.is_file():
                files.append(p)
    return files


def check_files(paths: Iterable[Path], repo_root: Path | None = None) -> tuple[int, list[tuple[str, int, str]]]:
    scanned = 0
    findings: list[tuple[str, int, str]] = []
    for path in paths:
        if not path.is_file():
            continue
        scanned += 1
        try:
            disp = str(path.resolve().relative_to(repo_root.resolve())) if repo_root else str(path)
        except ValueError:
            disp = str(path)
        findings.extend(scan_file(path, display_name=disp))
    return scanned, findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit repository files for raw secrets or hardcoded personal paths.")
    parser.add_argument("paths", nargs="*", type=Path, help="optional explicit files to scan instead of git repository files")
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--tracked-only", action="store_true", help="scan only git-tracked files")
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    if args.paths:
        targets = [p.resolve() for p in args.paths]
        scanned, findings = check_files(targets)
    else:
        targets = iter_repo_files(repo_root, include_untracked=not args.tracked_only)
        scanned, findings = check_files(targets, repo_root=repo_root)

    if findings:
        print("SANITIZATION AUDIT FAILED:", file=sys.stderr)
        for path_s, lineno, label in findings:
            print(f"  - {path_s}:{lineno}: {label}", file=sys.stderr)
        return 1
    print(f"Sanitization audit passed across {scanned} files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
