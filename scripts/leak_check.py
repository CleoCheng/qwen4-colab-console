#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Automated repository hygiene & zero-secret leak guard (runs in CI and before release)."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_FILENAMES = {
    "colab_config.json",
    "config.json",
    "credentials.json",
    "sessions.json",
    "deploy_result.json",
    "deploy_config.json",
    "fixed_api_key.txt",
    "qwen4_api_key.txt",
    "colab_sg_tunnel_ed25519",
    "sg_known_hosts",
}

FORBIDDEN_SUFFIXES = (".pem", ".key", ".log", ".pid", ".STOP", ".db")

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Private key header", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("Live Qwen4 hex API key", re.compile(r"sk-qwen4-[0-9a-f]{32,}", re.IGNORECASE)),
    ("GitHub personal access token", re.compile(r"\b(?:ghp|gho|github_pat)_[A-Za-z0-9_]{20,}\b")),
    ("Google OAuth auth code", re.compile(r"\b4/0A[A-Za-z0-9_\-]{20,}\b")),
    ("Portable auth token", re.compile(r"\bqwen4-auth-v1:[A-Za-z0-9_\-]{20,}\b")),
    ("Hardcoded public IPv4 address", re.compile(
        r"\b(?!127\.0\.0\.1\b|0\.0\.0\.0\b|1\.2\.3\.4\b|192\.0\.2\.\d+\b|198\.51\.100\.\d+\b|203\.0\.113\.\d+\b|10\.\d+\.\d+\.\d+\b|192\.168\.\d+\.\d+\b|255\.\d+\.\d+\.\d+\b)"
        r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]\d?)(?:\.(?:25[0-5]|2[0-4]\d|1\d\d|\d)){3}\b"
    )),
    ("Hardcoded personal Gmail address", re.compile(
        r"\b(?!(?:user|alice|bob|demo|example|test|your[-_.]?email)@gmail\.com\b)[A-Za-z0-9._%+-]+@gmail\.com\b",
        re.IGNORECASE,
    )),
    ("Hardcoded Windows personal user path", re.compile(r"[A-Za-z]:\\Users\\(?!YOUR_USER|<user>|Example)[A-Za-z0-9._\-]+\\")),
]

SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", "build", "dist", ".venv", "venv"}
TEXT_EXTS = {".py", ".sh", ".ps1", ".bat", ".iss", ".spec", ".json", ".yml", ".yaml", ".md", ".txt", ".html", ".css", ".js"}


def main() -> int:
    findings: list[str] = []

    for path in sorted(ROOT.rglob("*")):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if not path.is_file():
            continue
        rel = path.relative_to(ROOT).as_posix()

        if path.name in FORBIDDEN_FILENAMES:
            findings.append(f"[FORBIDDEN FILE] {rel}")
            continue
        if any(path.name.endswith(sfx) for sfx in FORBIDDEN_SUFFIXES):
            findings.append(f"[FORBIDDEN EXT]  {rel}")
            continue

        if path.suffix.lower() not in TEXT_EXTS:
            continue
        if rel == "scripts/leak_check.py":
            continue

        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue

        for label, pat in SECRET_PATTERNS:
            for m in pat.finditer(text):
                line_no = text.count("\n", 0, m.start()) + 1
                findings.append(f"[SECRET MATCH: {label}] {rel}:{line_no} -> {m.group(0)[:48]}")

    if findings:
        print("LEAK CHECK FAILED:", file=sys.stderr)
        for f in findings:
            print("  " + f, file=sys.stderr)
        return 1

    print("OK: zero secrets, keys, logs, or personal paths detected.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
