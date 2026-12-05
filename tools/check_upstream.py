#!/usr/bin/env python3
"""Audit mole-zh catalog coverage against upstream tw93/Mole releases.

Supports local verification of the pinned base tag as well as scheduled CI
checks against the latest stable macOS release tag on GitHub.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

UPSTREAM_REPO = "https://github.com/tw93/Mole.git"
STABLE_MACOS_TAG_RE = re.compile(r"^V(\d+)\.(\d+)\.(\d+)$")

UI_LINE_PATTERNS = [
    re.compile(r"\becho\b"),
    re.compile(r"\bprintf\b"),
    re.compile(r"\blog_(info|success|warning|error)\b"),
    re.compile(r"\bstart_(section|inline_spinner|section_spinner)\b"),
    re.compile(r"\bupdate_inline_spinner_message\b"),
    re.compile(r"\bsafe_clean\b"),
    re.compile(r"\bsafe_find_delete\b"),
    re.compile(r"\bmole_safe_clean_app_cache\b"),
    re.compile(r"\bclean_project_cache_target\b"),
    re.compile(r"\bmole_review_row\b"),
    re.compile(r"\b_report_large_or_stop\b"),
    re.compile(r"\bensure_sudo_session\b"),
    re.compile(r"\b_xcode_ensure_sudo_session\b"),
    re.compile(r"\bfmt\.(Print|Fprint|Sprint)"),
]


def parse_version_tuple(tag: str) -> tuple[int, int, int] | None:
    match = STABLE_MACOS_TAG_RE.match(tag)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def latest_upstream_tag(repo_url: str) -> str:
    output = subprocess.check_output(
        ["git", "ls-remote", "--tags", "--refs", repo_url],
        text=True,
    )
    tags: list[tuple[tuple[int, int, int], str]] = []
    for line in output.splitlines():
        parts = line.split("\t")
        if len(parts) != 2:
            continue
        ref = parts[1]
        tag = ref.removeprefix("refs/tags/")
        ver = parse_version_tuple(tag)
        # V1 series only (matches mole-zh runtime compatibility guard).
        if ver is not None and ver[0] == 1:
            tags.append((ver, tag))
    if not tags:
        raise RuntimeError(f"no V1 stable macOS tags found in {repo_url}")
    tags.sort()
    return tags[-1][1]


def clone_tag(repo_url: str, tag: str, dest: Path) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "advice.detachedHead=false",
            "clone",
            "--quiet",
            "--depth=1",
            "--branch",
            tag,
            repo_url,
            str(dest),
        ],
        check=True,
    )


def translate_lines(text: str, rules: list[dict[str, str]]) -> tuple[str, int, list[str]]:
    lines = text.split("\n")
    replacements = {r["before"]: r["after"] for r in rules}
    counts = {r["before"]: 0 for r in rules}
    applied = 0
    for idx, line in enumerate(lines):
        after = replacements.get(line)
        if after is not None:
            lines[idx] = after
            counts[line] += 1
            applied += 1
    skipped = [
        f'{r["file"]}: {r["before"].strip()}'
        for r in rules
        if counts[r["before"]] == 0
    ]
    return "\n".join(lines), applied, skipped


def is_candidate_ui_line(path: str, line: str) -> bool:
    if path.endswith("_test.go") or path.startswith("lib/i18n/"):
        return False
    if path.startswith("cmd/status/metrics") or path in (
        "cmd/analyze/insights.go",
        "cmd/analyze/main.go",
        "lib/core/app_protection_data.sh",
    ):
        return False
    if "EXPORT_LIST_FILE" in line or "log_operation " in line or "debug_log " in line:
        return False
    stripped = line.strip()
    if not stripped or stripped.startswith(("#", "//", "/*", "*")):
        return False
    if not re.search(r'"[^"]*[A-Za-z]{3,}[^"]*"|\'[^\']*[A-Za-z]{3,}[^\']*\'', stripped):
        return False
    return any(pat.search(stripped) for pat in UI_LINE_PATTERNS)


def collect_new_candidates(
    base_dir: Path,
    target_dir: Path,
    matched_rules: set[tuple[str, str]],
) -> list[dict[str, str]]:
    candidates: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for root_rel in ("mole", "bin", "lib", "cmd"):
        target_path = target_dir / root_rel
        if not target_path.exists():
            continue
        files = [target_path] if target_path.is_file() else sorted(p for p in target_path.rglob("*") if p.is_file())
        for file_path in files:
            rel = file_path.relative_to(target_dir).as_posix()
            try:
                target_lines = file_path.read_text(encoding="utf-8").splitlines()
            except UnicodeDecodeError:
                continue
            base_file = base_dir / rel
            base_lines = set()
            if base_file.is_file():
                try:
                    base_lines = set(base_file.read_text(encoding="utf-8").splitlines())
                except UnicodeDecodeError:
                    base_lines = set()
            for line in target_lines:
                if line in base_lines or (rel, line) in matched_rules or (rel, line) in seen:
                    continue
                if is_candidate_ui_line(rel, line):
                    seen.add((rel, line))
                    candidates.append({"file": rel, "line": line})
    return candidates


def verify_patched_tree(tree: Path, grouped: dict[str, list[dict[str, str]]], verify_go: bool) -> list[str]:
    errors: list[str] = []
    go_touched = False
    for rel, rules in sorted(grouped.items()):
        path = tree / rel
        if not path.is_file():
            continue
        original = path.read_text(encoding="utf-8")
        translated, count, _ = translate_lines(original, rules)
        if count == 0:
            continue
        path.write_text(translated, encoding="utf-8")
        if rel.startswith("cmd/"):
            go_touched = True
        elif rel == "mole" or rel.endswith(".sh"):
            proc = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
            if proc.returncode != 0:
                errors.append(f"bash -n {rel} failed: {proc.stderr.strip()}")

    if verify_go and go_touched and shutil.which("go"):
        env = os.environ.copy()
        env.setdefault("GOOS", "darwin")
        env.setdefault("GOARCH", "arm64")
        for pkg in ("analyze", "status"):
            proc = subprocess.run(
                ["go", "build", "-o", os.devnull, f"./cmd/{pkg}"],
                cwd=tree,
                env=env,
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                errors.append(f"go build ./cmd/{pkg} failed: {proc.stderr.strip()}")
    return errors


def render_markdown(report: dict) -> str:
    lines = [
        f"## 官方 Mole 上游追更检测报告 `{report['target_tag']}`",
        "",
        f"- 当前词表基线：`{report['base_tag']}`",
        f"- 检测目标版本：`{report['target_tag']}`",
        f"- 规则总数：`{report['total_rules']}`",
        f"- 命中处数：`{report['applied_count']}`",
        f"- 未匹配旧规则数：`{report['unmatched_count']}`",
        f"- 新增候选展示行数：`{report['new_candidates_count']}`",
        f"- 语法与构建校验：`{'通过' if not report['build_errors'] else '失败'}`",
        "",
    ]
    if report["build_errors"]:
        lines.append("### 语法或编译错误")
        lines.append("")
        for err in report["build_errors"]:
            lines.append(f"- `{err}`")
        lines.append("")

    if report["unmatched"]:
        lines.append("### 未匹配的旧规则")
        lines.append("")
        lines.append("```text")
        for item in report["unmatched"][:80]:
            lines.append(item)
        if len(report["unmatched"]) > 80:
            lines.append(f"... 其余 {len(report['unmatched']) - 80} 条已省略")
        lines.append("```")
        lines.append("")

    if report["new_candidates"]:
        lines.append("### 新增待审校候选展示行")
        lines.append("")
        lines.append("```text")
        for item in report["new_candidates"][:80]:
            lines.append(f"{item['file']}: {item['line'].strip()}")
        if len(report["new_candidates"]) > 80:
            lines.append(f"... 其余 {len(report['new_candidates']) - 80} 条已省略")
        lines.append("```")
        lines.append("")

    lines.append("可通过本地运行 `python3 tools/check_upstream.py` 复现本次检测结果。")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-url", default=UPSTREAM_REPO, help="Upstream Mole Git repository URL")
    parser.add_argument("--tag", default="", help="Specific upstream tag to audit (defaults to latest V1 release)")
    parser.add_argument("--source", default="", help="Existing local Mole source directory for target tag")
    parser.add_argument("--check-base", action="store_true", help="Audit against the catalog's own base tag")
    parser.add_argument("--no-go-build", action="store_true", help="Skip Go cross-build verification")
    parser.add_argument("--json", dest="json_out", default="", help="Write JSON report to path")
    parser.add_argument("--markdown", dest="md_out", default="", help="Write Markdown report to path")
    parser.add_argument("--fail-on-drift", action="store_true", help="Exit 1 when version drift or unmatched rules exist")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[1]
    catalog = json.loads((repo_root / "internal/plugin/rules.json").read_text(encoding="utf-8"))
    base_tag = catalog["base"]
    rules: list[dict[str, str]] = catalog["rules"]

    grouped: dict[str, list[dict[str, str]]] = {}
    for rule in rules:
        grouped.setdefault(rule["file"], []).append(rule)

    if args.check_base:
        target_tag = base_tag
    elif args.tag:
        target_tag = args.tag
    else:
        target_tag = latest_upstream_tag(args.repo_url)

    with tempfile.TemporaryDirectory(prefix="mole-zh-audit-") as tmp:
        tmp_path = Path(tmp)
        target_dir = tmp_path / "target"
        if args.source:
            shutil.copytree(args.source, target_dir)
        else:
            clone_tag(args.repo_url, target_tag, target_dir)

        applied_total = 0
        unmatched: list[str] = []
        matched_pairs: set[tuple[str, str]] = set()

        for rel, file_rules in sorted(grouped.items()):
            file_path = target_dir / rel
            if not file_path.is_file():
                for r in file_rules:
                    unmatched.append(f"{rel}: file missing in {target_tag}")
                continue
            content = file_path.read_text(encoding="utf-8")
            lines_set = set(content.splitlines())
            for r in file_rules:
                if r["before"] in lines_set:
                    matched_pairs.add((rel, r["before"]))
            _, count, skipped = translate_lines(content, file_rules)
            applied_total += count
            unmatched.extend(skipped)

        new_candidates: list[dict[str, str]] = []
        if target_tag != base_tag and not args.source:
            base_dir = tmp_path / "base"
            try:
                clone_tag(args.repo_url, base_tag, base_dir)
                new_candidates = collect_new_candidates(base_dir, target_dir, matched_pairs)
            except subprocess.CalledProcessError:
                new_candidates = []

        build_errors = verify_patched_tree(target_dir, grouped, not args.no_go_build)

    needs_attention = (
        target_tag != base_tag
        or len(unmatched) > 0
        or len(build_errors) > 0
    )
    report = {
        "base_tag": base_tag,
        "target_tag": target_tag,
        "total_rules": len(rules),
        "applied_count": applied_total,
        "unmatched_count": len(unmatched),
        "unmatched": unmatched,
        "new_candidates_count": len(new_candidates),
        "new_candidates": new_candidates,
        "build_errors": build_errors,
        "up_to_date": not needs_attention,
    }

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.md_out:
        Path(args.md_out).write_text(render_markdown(report), encoding="utf-8")

    status_label = "UP-TO-DATE" if report["up_to_date"] else "DRIFT-DETECTED"
    print(
        f"[{status_label}] base={base_tag} target={target_tag} "
        f"applied={applied_total} unmatched={len(unmatched)} "
        f"new_candidates={len(new_candidates)} build_errors={len(build_errors)}"
    )

    if args.fail_on_drift and needs_attention:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
