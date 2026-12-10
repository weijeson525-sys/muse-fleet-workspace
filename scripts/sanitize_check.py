#!/usr/bin/env python3
"""Sanitization scanner: fail if a tree looks like it contains private data.

Generic patterns only (no private wordlists): public/private IPs other than
loopback and documentation ranges, e-mail addresses other than example
domains, personal home paths, common token shapes, private-key blocks, and
cloud-host naming patterns. Run before every public release:

    python3 scripts/sanitize_check.py [path ...]   # default: repo root

Exit code 0 = clean, 1 = findings (printed as file:line: category).
"""
import pathlib
import re
import sys

# Patterns are assembled so this file does not itself contain the literals
# it searches for.
IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
ALLOWED_IPS = {"127.0.0.1", "0.0.0.0"}
DOC_PREFIXES = ("192.0.2.", "198.51.100.", "203.0.113.")  # RFC 5737
EMAIL = re.compile(r"[\w.+-]+@([\w-]+\.[\w.-]+)")
ALLOWED_EMAIL_DOMAINS = ("example.com", "example.org", "example.net")
HOME_PATH = re.compile("/" + r"(?:Users|home)/(?!user\b|you\b)[A-Za-z0-9._-]+")
TOKEN_SHAPES = [
    re.compile(r"\b" + "fws" + r"_[A-Za-z0-9_-]{20,}"),
    re.compile(r"\b" + "sk" + r"-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\b" + "ghp" + r"_[A-Za-z0-9]{20,}"),
    re.compile(r"\b" + "AKIA" + r"[0-9A-Z]{16}\b"),
    re.compile(r"\b" + "xox[baprs]" + r"-[A-Za-z0-9-]{10,}"),
    re.compile(r"(?i)(api[_-]?key|secret|password|passwd|access[_-]?token)"
               r"\s*[:=]\s*[\"']?[A-Za-z0-9_\-]{12,}"),
    re.compile("BEGIN [A-Z ]*" + "PRIVATE" + " KEY"),
]
HOST_PATTERNS = [
    re.compile(r"(?i)\b" + "o"+"ci" + r"-[a-z0-9-]+\b"),
    re.compile(r"(?i)\b" + "ora"+"cle" + r"-\d+\b"),
    re.compile(r"(?i)\b" + "tailnet" + r"[^.\s]*\.ts\.net\b"),
    re.compile(r"(?i)\b[a-z0-9-]+\." + "internal" + r"\b"),
]
SKIP_DIRS = {".git", "__pycache__", "node_modules"}
SKIP_SUFFIXES = {".pyc", ".zip", ".png", ".jpg", ".jpeg", ".gif", ".pdf"}


def scan_file(path):
    findings = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return findings
    for i, line in enumerate(lines, 1):
        for m in IPV4.finditer(line):
            ip = m.group(0)
            if ip not in ALLOWED_IPS and not ip.startswith(DOC_PREFIXES):
                findings.append((i, "ip-address"))
        for m in EMAIL.finditer(line):
            if not m.group(1).endswith(ALLOWED_EMAIL_DOMAINS):
                findings.append((i, "email"))
        if HOME_PATH.search(line):
            findings.append((i, "personal-home-path"))
        if any(p.search(line) for p in TOKEN_SHAPES):
            findings.append((i, "token-shape"))
        if any(p.search(line) for p in HOST_PATTERNS):
            findings.append((i, "internal-hostname"))
    return findings


def main():
    roots = [pathlib.Path(a) for a in sys.argv[1:]] or \
        [pathlib.Path(__file__).resolve().parent.parent]
    total = 0
    for root in roots:
        files = [root] if root.is_file() else sorted(
            p for p in root.rglob("*")
            if p.is_file() and p.suffix not in SKIP_SUFFIXES
            and not (set(p.parts) & SKIP_DIRS))
        for f in files:
            for line_no, category in scan_file(f):
                print(f"{f}:{line_no}: {category}")
                total += 1
    print(f"sanitize_check: {total} finding(s)")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())
