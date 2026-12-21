"""Tests for scripts/check_docs.py — against the real repo and synthetic failing fixtures."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import check_docs  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_real_repo_passes_with_nonzero_scan():
    errors, count = check_docs.run(REPO_ROOT)
    assert count > 0, "must scan at least one file"
    assert errors == [], f"real repo should pass, got: {errors}"


def _write(tmp_path: Path, rel: str, content: str) -> None:
    p = tmp_path / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def test_broken_relative_link_fails(tmp_path):
    _write(tmp_path, "docs/guide.md", "See [missing](does-not-exist.md).")
    errors, count = check_docs.run(tmp_path)
    assert count > 0
    assert any("broken relative link" in e for e in errors)


def test_valid_relative_link_passes(tmp_path):
    _write(tmp_path, "docs/guide.md", "See [other](other.md) and [up](../README.md#x).")
    _write(tmp_path, "docs/other.md", "content")
    _write(tmp_path, "README.md", "readme")
    errors, _ = check_docs.run(tmp_path)
    assert errors == []


def test_duplicate_open_question_id_fails(tmp_path):
    _write(tmp_path, "docs/open-questions.md", (
        "| ID | Question |\n|---|---|\n"
        "| Q-001 | first |\n"
        "| Q-001 | duplicate |\n"
    ))
    errors, _ = check_docs.run(tmp_path)
    assert any("duplicate open-question ID: Q-001" in e for e in errors)


def test_duplicate_lt_id_fails(tmp_path):
    _write(tmp_path, "docs/recovery-findings.md", (
        "| ID | Summary |\n|---|---|\n"
        "| LT-1 | first |\n"
        "| LT-1 | duplicate |\n"
    ))
    errors, _ = check_docs.run(tmp_path)
    assert any("duplicate recovery-finding ID: LT-1" in e for e in errors)


def test_duplicate_adr_id_fails(tmp_path):
    _write(tmp_path, "docs/adr/0001-first.md", "a")
    _write(tmp_path, "docs/adr/0001-second.md", "b")
    errors, _ = check_docs.run(tmp_path)
    assert any("duplicate ADR ID: 0001" in e for e in errors)


def test_retired_term_fails(tmp_path):
    _write(tmp_path, "docs/guide.md", "This referenced Georg Passwords historically.")
    errors, _ = check_docs.run(tmp_path)
    assert any("retired term" in e and "Georg Passwords" in e for e in errors)


def test_retired_term_slug_fails(tmp_path):
    _write(tmp_path, "docs/guide.md", "see georg-passwords repo")
    errors, _ = check_docs.run(tmp_path)
    assert any("retired term" in e for e in errors)


def test_documented_exception_passes(tmp_path):
    _write(tmp_path, "docs/guide.md",
           "Historical note about Georg Passwords. <!-- retired-term-ok -->")
    errors, _ = check_docs.run(tmp_path)
    assert errors == []


def test_empty_directory_fails(tmp_path):
    errors, count = check_docs.run(tmp_path)
    assert count == 0
    assert any("0 documentation files scanned" in e for e in errors)


def test_link_with_title_passes_when_valid(tmp_path):
    _write(tmp_path, "docs/guide.md", 'See [other](other.md "a title").')
    _write(tmp_path, "docs/other.md", "content")
    errors, _ = check_docs.run(tmp_path)
    assert errors == []


def test_link_syntax_in_code_examples_ignored(tmp_path):
    _write(tmp_path, "docs/guide.md", (
        "Example: `[text](placeholder.md)` inline.\n"
        "```\n[text](fenced-placeholder.md)\n```\n"
    ))
    errors, _ = check_docs.run(tmp_path)
    assert errors == []


def test_broken_reference_style_link_fails(tmp_path):
    _write(tmp_path, "docs/guide.md", "See [x][ref].\n\n[ref]: missing-target.md\n")
    errors, _ = check_docs.run(tmp_path)
    assert any("missing-target.md" in e for e in errors)


def test_valid_reference_style_link_passes(tmp_path):
    _write(tmp_path, "docs/guide.md", "See [x][ref].\n\n[ref]: other.md\n")
    _write(tmp_path, "docs/other.md", "content")
    errors, _ = check_docs.run(tmp_path)
    assert errors == []


def test_indented_duplicate_register_row_fails(tmp_path):
    _write(tmp_path, "docs/open-questions.md", (
        "| ID | Question |\n|---|---|\n"
        "| Q-001 | first |\n"
        "  | Q-001 | indented duplicate |\n"
    ))
    errors, _ = check_docs.run(tmp_path)
    assert any("duplicate open-question ID: Q-001" in e for e in errors)


def test_four_backtick_fence_with_inner_triple_backticks(tmp_path):
    _write(tmp_path, "docs/guide.md", (
        "````\nexample outer\n```\ninner fence example\n```\n"
        "still example [x](placeholder.md)\n````\n"
        "live link after close: [ok](other.md)\n"
    ))
    _write(tmp_path, "docs/other.md", "content")
    errors, _ = check_docs.run(tmp_path)
    assert errors == []


def test_link_between_escaped_backticks_still_checked(tmp_path):
    _write(tmp_path, "docs/guide.md", "pre \\`[x](missing.md)\\` post\n")
    errors, _ = check_docs.run(tmp_path)
    assert any("missing.md" in e for e in errors)


def test_deeply_indented_register_example_not_counted(tmp_path):
    _write(tmp_path, "docs/open-questions.md", (
        "| ID | Question |\n|---|---|\n"
        "| Q-001 | first |\n"
        "\n"
        "    | Q-001 | four-space indented code example, not a row |\n"
    ))
    errors, _ = check_docs.run(tmp_path)
    assert not any("duplicate" in e for e in errors)


def test_deeply_indented_ref_def_example_ignored(tmp_path):
    _write(tmp_path, "docs/guide.md", (
        "text\n\n    [ref]: placeholder.md\n"
    ))
    errors, _ = check_docs.run(tmp_path)
    assert errors == []


def test_indented_tilde_example_not_a_fence(tmp_path):
    _write(tmp_path, "docs/guide.md", (
        "text\n\n    ~~~\n    example, not a fence\n\n[x](missing.md)\n"
    ))
    errors, _ = check_docs.run(tmp_path)
    assert any("missing.md" in e for e in errors)


def test_tilde_close_with_trailing_text_not_a_close(tmp_path):
    _write(tmp_path, "docs/guide.md", (
        "~~~\nexample\n~~~ trailing text, still inside\n"
        "[y](inner-placeholder.md)\n~~~\n[x](missing.md)\n"
    ))
    errors, _ = check_docs.run(tmp_path)
    assert any("missing.md" in e for e in errors)
    assert not any("inner-placeholder" in e for e in errors)
