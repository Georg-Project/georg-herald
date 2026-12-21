#!/usr/bin/env python3
"""Documentation integrity checker for georg-herald.

Stdlib-only. Validates:
  - Relative Markdown links resolve to existing files (http(s)/mailto/anchor-only ignored).
  - Unique ADR IDs (docs/adr/NNNN-*.md), open-question IDs (Q-NNN), recovery-finding IDs (LT-N).
  - Retired terminology absent (Georg Passwords, georg-passwords, <georg-domain>).
  - A non-zero number of files was actually scanned.

Narrow documented exceptions: a line may carry the inline HTML comment
``<!-- retired-term-ok -->`` to allowlist retired terminology on that line
(e.g. a deliberate historical reference). Use sparingly and document why.
"""

import re
import sys
from pathlib import Path

RETIRED_TERMS = ["Georg Passwords", "georg-passwords", "<georg-domain>"]
ALLOWED_HISTORICAL: list[str] = []  # explicit documented allowlist, empty by default
EXCEPTION_MARKER = "retired-term-ok"

LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
REF_DEF_RE = re.compile(r"^ {0,3}\[[^\]]+\]:\s*(\S+)")
INLINE_CODE_RE = re.compile(r"(?<!\\)`[^`]*`")
FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
FENCE_CLOSE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})\s*$")
ADR_RE = re.compile(r"^(\d{4})-")


def scan_files(root: Path) -> list[Path]:
    files = []
    for name in ("AGENTS.md", "README.md"):
        p = root / name
        if p.exists():
            files.append(p)
    docs = root / "docs"
    if docs.is_dir():
        files.extend(sorted(docs.rglob("*.md")))
    return sorted(set(files))


def prose_lines(text: str) -> list[str]:
    """Return lines with fenced code blocks dropped and inline code spans removed,
    preserving line numbering so examples don't count as live links."""
    out = []
    fence: str | None = None
    for line in text.splitlines():
        m = FENCE_RE.match(line)
        if fence is None:
            if m:
                fence = m.group(1)
                out.append("")
                continue
        else:
            close = FENCE_CLOSE_RE.match(line)
            if close and close.group(1)[0] == fence[0] and len(close.group(1)) >= len(fence):
                fence = None
            out.append("")
            continue
        out.append(INLINE_CODE_RE.sub("", line))
    return out


def link_destination(raw: str) -> str:
    """Extract the destination from a link target, dropping an optional
    Markdown title (`path \"title\"`) and angle-bracket wrapping."""
    raw = raw.strip()
    if raw.startswith("<") and ">" in raw:
        return raw[1:raw.index(">")]
    return raw.split(None, 1)[0] if raw else ""


def _check_target(root: Path, f: Path, lineno: int, target: str, errors: list[str]) -> None:
    if not target or target.startswith(("http://", "https://", "mailto:", "#")):
        return
    path_part = target.split("#", 1)[0]
    if not path_part:
        return
    resolved = (f.parent / path_part).resolve()
    if not resolved.exists():
        errors.append(f"{f.relative_to(root)}:{lineno}: broken relative link: {target}")


def check_links(root: Path, files: list[Path]) -> list[str]:
    errors = []
    for f in files:
        text = f.read_text(encoding="utf-8")
        for lineno, line in enumerate(prose_lines(text), 1):
            for match in LINK_RE.finditer(line):
                _check_target(root, f, lineno, link_destination(match.group(1)), errors)
            ref = REF_DEF_RE.match(line)
            if ref:
                # reference-style link definition: validate only file-like (.md) targets
                target = link_destination(ref.group(1))
                if target.split("#", 1)[0].endswith(".md"):
                    _check_target(root, f, lineno, target, errors)
    return errors


def _dup_check(ids: list[str], label: str) -> list[str]:
    errors = []
    seen: set[str] = set()
    for i in ids:
        if i in seen:
            errors.append(f"duplicate {label} ID: {i}")
        seen.add(i)
    return errors


def check_ids(root: Path) -> list[str]:
    errors = []
    adr_dir = root / "docs" / "adr"
    if adr_dir.is_dir():
        ids = []
        for f in sorted(adr_dir.glob("*.md")):
            m = ADR_RE.match(f.name)
            if m:
                ids.append(m.group(1))
        errors.extend(_dup_check(ids, "ADR"))

    oq = root / "docs" / "open-questions.md"
    if oq.exists():
        # only count IDs in the leading ID column of table rows
        ids = []
        for line in oq.read_text(encoding="utf-8").splitlines():
            m = re.match(r" {0,3}\|\s*(Q-\d{3})\s*\|", line)
            if m:
                ids.append(m.group(1))
        errors.extend(_dup_check(ids, "open-question"))

    rf = root / "docs" / "recovery-findings.md"
    if rf.exists():
        ids = []
        for line in rf.read_text(encoding="utf-8").splitlines():
            m = re.match(r" {0,3}\|\s*(LT-\d+)\s*\|", line)
            if m:
                ids.append(m.group(1))
        errors.extend(_dup_check(ids, "recovery-finding"))
    return errors


def check_retired_terms(root: Path, files: list[Path]) -> list[str]:
    errors = []
    terms = [t for t in RETIRED_TERMS if t not in ALLOWED_HISTORICAL]
    for f in files:
        text = f.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            if EXCEPTION_MARKER in line:
                continue
            for term in terms:
                if term in line:
                    errors.append(f"{f.relative_to(root)}:{lineno}: retired term: {term!r}")
    return errors


def run(root: Path) -> tuple[list[str], int]:
    files = scan_files(root)
    errors: list[str] = []
    if not files:
        errors.append("0 documentation files scanned — refusing to pass an empty scan")
    else:
        errors.extend(check_links(root, files))
        errors.extend(check_ids(root))
        errors.extend(check_retired_terms(root, files))
    return errors, len(files)


def main() -> int:
    root = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path.cwd().resolve()
    errors, count = run(root)
    print(f"Scanned {count} documentation file(s) under {root}")
    if errors:
        print(f"FAILED with {len(errors)} error(s):")
        for e in errors:
            print(f"  - {e}")
        return 1
    print("Docs integrity: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
