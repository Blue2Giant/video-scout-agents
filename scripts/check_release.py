#!/usr/bin/env python3
"""Inspect the actual Git index or ZIP contents. Never print matching values."""
import argparse
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PRIVATE_DIRS = {
    ".git", ".config", ".codex", ".ssh", ".aws", ".runtime", "runs", "demos", "venv", ".venv",
    "outputs", "uploads", "data", "exports", "private", "credentials", "secrets",
    "node_modules", "__pycache__",
}
PRIVATE_NAME = re.compile(
    r"compass|\.env|api[-_]?key|profile.*\.json|credentials?|secrets?|"
    r"^\.(?:runtime|scout|video-scout)|^id_(rsa|ed25519)|"
    r"^(config|auth|report|checkpoint)\.json$|^config\.toml$|auth\.local|(?:access|refresh|id)[_-]token|"
    r"\.(?:key|pem|pfx|p12|token|sqlite.*|db(?:-.*)?|csv|tsv|xlsx?|xlsm|jsonl|log|onnx|zip|tgz)$", re.I)
CREDENTIALS = [
    re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(rb"\b(?:sk[-_]|gh[pousr]_|github_pat_|xox[baprs]-)[A-Za-z0-9_-]{20,}"),
    re.compile(rb"(?i)\bbearer\s+[a-z0-9._+/=-]{16,}"),
    re.compile(rb"(?i)\b(?:access|refresh|id)[_-]?token[\"']?\s*[:=]\s*[\"']?[a-z0-9_./+=-]{16,}"),
    re.compile(rb"\beyJ[\w-]{12,}\.[\w-]{12,}\.[\w-]{12,}"),
    re.compile(rb"""(?i)(?:[\w-]*(?:api[_-]?key|access[_-]?token|client[_-]?secret)|["']key)["']?\s*[:=]\s*["']?[a-z0-9_./+-]{20,}"""),
    re.compile(rb"https?://[^\s/@]+:[^\s/@]+@[^\s/]+"),
]


def inspect(name, data):
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or "\\" in name or any(ord(c)<32 for c in name):
        return "invalid path"
    parts = {p.lower() for p in path.parts}
    if parts & PRIVATE_DIRS or any(PRIVATE_NAME.search(p) for p in parts):
        return "private filename"
    if path.suffix.lower()==".json" and path.name not in {"package.json","package-lock.json"}:
        return "unapproved JSON file"
    if any(rule.search(data) for rule in CREDENTIALS):
        return "possible credential"
    if path.suffix.lower() not in {".png",".gif"} and re.search(
            rb"""(?:^|[\s"'=(])(?:/(?:Users|home)/[a-zA-Z0-9_.-]+/|[a-zA-Z]:\\+Users\\+[^\\\r\n]+\\+)""",
            data, re.M):
        return "personal home path"
    if b"\x00" in data and path.suffix.lower() not in {".png",".gif"}:
        return "unexpected binary"
    return None


def staged():
    def git(*args):
        return subprocess.check_output(["git",*args],cwd=ROOT)
    # Read the staged blobs even if someone has subsequently edited the file on disk.
    for entry in git("ls-files","--stage","-z").split(b"\0"):
        if not entry:
            continue
        fields,name=entry.split(b"\t",1)
        mode,oid,stage=fields.split()
        if mode not in (b"100644",b"100755") or stage!=b"0":
            raise ValueError("unsupported Git object or unresolved merge")
        yield name.decode(),git("cat-file","blob",oid.decode())


def archived(path):
    with zipfile.ZipFile(path) as z:
        seen=set()
        for item in z.infolist():
            if stat.S_ISLNK(item.external_attr >> 16) or item.filename in seen:
                raise ValueError("symlink or repeated ZIP member")
            seen.add(item.filename)
            if not item.is_dir():
                yield item.filename,z.read(item)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zip",type=Path,help="read this archive instead of the Git index")
    args=parser.parse_args()
    count=errors=0
    for name,data in (archived(args.zip) if args.zip else staged()):
        count+=1
        issue=inspect(name,data)
        if issue:
            print(f"Blocked file #{count} ({issue})",file=sys.stderr)
            errors+=1
    if not count or errors:
        return 1
    print(f"Checked {count} files. No blocked names or credential patterns found.")
    return 0


if __name__=="__main__":
    sys.exit(main())
