#!/usr/bin/env python3
"""spec_check.py — Amia 插件生态技术规范的公开门禁工具（仅 Python 3.10+ 标准库）。

三种模式（互斥，必选其一）：
  --doc <README.md>        审查规范文档本身（章节/编号/四段/NB出处/别名/红线/禁词）
  --component <README.md>  审查组件 README 的合规声明
  --extract <README.md>    把四段结构抽取为机读条款表（配合 --json 输出）
红线清单：L1 为入库的类别级文件 spec-redlines.txt（真源唯一，脚本不内建副本）；
L2 为不入库的专有清单，CI 解码后以 --redlines 追加。--redlines 可重复传多个路径，
文件不存在时打印一行提示并跳过。行语法：
  <正则> | sev=block|warn | owner=<团队或角色> | note=<为什么>
无 | 时默认 sev=block、owner=unassigned；未知键与非法正则报错并带 文件名:行号。
--fail-on block|any|never（默认 block）控制 warn 命中是否判失败。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

SECTION_COUNT = 17  # 章节 0..16
SEG_ORDER = ("断言：", "依据：", "判据：", "反例：")
BANNED_WORDS = ("等等", "尽量", "合理", "必要时", "酌情", "原则上", "适当", "一般来说")
INTERNAL_ALIASES = (
    (r"(?i)\b[a-z0-9][a-z0-9._-]*-recon\b", "内部取证报告别名（*-recon 类）"),
    (r"(?<![A-Za-z])nb\d{2,4}\b", "内部取证报告别名（nb+数字类）"),
    (r"(?i)\bbaseline\s*§", "内部报告章号指向（baseline § 类）"),
    (r"opencode-team", "内部会话目录名"),
    (r"§\s*取证|取证\s*§", "内部取证指针（§取证 类）"),
)
META_KEYS = ("sev", "owner", "note")
RESIDUE_MARKS = re.compile("TO" "DO|FI" "XME|XX" "X")
CLAUSE_HEAD = re.compile(r"^#### (SPEC-(\d+)\.(\d+)) · (.+?)  \[(MUST|SHOULD|MAY)\]\s*$")
CLAUSE_ID = re.compile(r"SPEC-\d+\.\d+")
FENCE = re.compile(r"^\s*```")


@dataclass
class Rule:
    pat: str
    label: str
    sev: str = "block"


@dataclass
class Clause:
    cid: str
    chapter: int
    number: int
    title: str
    level: str
    line: int
    segs: dict = field(default_factory=dict)
    texts: dict = field(default_factory=dict)
    block: list = field(default_factory=list)


def read_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        print(f"[FAIL] 无法读取 {path}: {exc}")
        sys.exit(1)


def code_fence_mask(lines: list[str]) -> list[bool]:
    mask, open_ = [], False
    for ln in lines:
        inside = open_
        if FENCE.match(ln):
            open_ = not open_
        mask.append(inside or bool(FENCE.match(ln)))
    return mask


def parse_clauses(lines: list[str]) -> tuple[list[Clause], list[tuple[int, str]]]:
    clauses: list[Clause] = []
    malformed: list[tuple[int, str]] = []
    cur: Clause | None = None
    for idx, raw in enumerate(lines, 1):
        if raw.startswith("#### "):
            m = CLAUSE_HEAD.match(raw.rstrip())
            if m:
                cur = Clause(m.group(1), int(m.group(2)), int(m.group(3)),
                             m.group(4).strip(), m.group(5), idx)
                clauses.append(cur)
            else:
                cur = None
                malformed.append((idx, raw.strip()[:80]))
            continue
        if raw.startswith("## "):
            cur = None
            continue
        if cur is None:
            continue
        cur.block.append((idx, raw))
        stripped = raw.lstrip("- ").strip()
        for seg in SEG_ORDER:
            if stripped.startswith(seg):
                cur.segs.setdefault(seg, idx)
                cur.texts[seg] = stripped[len(seg):].strip()
                break
    return clauses, malformed


def _parse_rule_files(files: list[Path], errors: list[str]) -> list[Rule]:
    rules: list[Rule] = []
    for fp in files:
        for i, raw in enumerate(fp.read_text(encoding="utf-8").splitlines(), 1):
            ln = raw.strip()
            if not ln or ln.startswith("#"):
                continue
            sep_at = ln.find(" | ")
            if sep_at == -1:
                pat, meta = ln, ""
            else:
                pat, meta = ln[:sep_at], ln[sep_at + 3:]
            sev, owner, note = "block", "unassigned", ""
            for frag in (m.strip() for m in re.split(r"\s*\|\s*", meta)):
                if not frag:
                    continue
                k, sep, v = frag.partition("=")
                if not sep or k.strip().lower() not in META_KEYS:
                    errors.append(f"{fp.name}:{i} 未知元数据项 {frag!r}（允许 sev/owner/note）")
                    continue
                key = k.strip().lower()
                v = v.strip()
                if key == "sev":
                    if v not in ("block", "warn"):
                        errors.append(f"{fp.name}:{i} sev 取值非法 {v!r}（仅 block|warn）")
                    sev = v
                elif key == "owner":
                    owner = v or "unassigned"
                else:
                    note = v
            try:
                re.compile(pat.strip())
            except re.error as exc:
                errors.append(f"{fp.name}:{i} 正则非法: {exc}")
                continue
            rules.append(Rule(pat.strip(),
                              f"{fp.name}:{i} owner={owner} sev={sev} note={note or '-'}", sev))
    return rules


def load_redlines(paths: list[Path], quiet: bool) -> tuple[list[Rule], list[str]]:
    errors: list[str] = []
    files: list[Path] = []
    for p in paths:
        if p.is_file():
            files.append(p)
        elif not quiet:
            print(f"[INFO] 红线清单文件不存在，跳过（不报错）：{p}")
    return _parse_rule_files(files, errors), errors


def pattern_hits(lines: list[str], rules: list[Rule]) -> tuple[list[str], list[str]]:
    blocked: list[str] = []
    warned: list[str] = []
    for r in rules:
        target = blocked if r.sev == "block" else warned
        for i, ln in enumerate(lines, 1):
            if re.search(r.pat, ln):
                target.append(f"L{i}({r.label})")
    return blocked, warned


def redline_results(lines: list[str], fail_on: str, redline_paths: list[Path],
                    quiet: bool) -> list[tuple]:
    rules, errors = load_redlines(redline_paths, quiet)
    out: list[tuple] = [("红线清单合法", not errors, "; ".join(errors[:6]))]
    blocked, warned = pattern_hits(lines, rules)
    if fail_on == "never":
        out.append(("红线扫描(--fail-on=never 全观察)", True,
                    f"block 命中 {len(blocked)}、warn 命中 {len(warned)}，均不判失败"))
    elif fail_on == "any":
        out.append(("红线扫描(block+warn)", not blocked and not warned,
                    "; ".join((blocked + warned)[:8])))
    else:
        out.append(("红线扫描(block)", not blocked, "; ".join(blocked[:8])))
        out.append(("红线告警(warn，不计失败)", True,
                    "; ".join(warned[:8]) if warned else "无命中"))
    return out


def check_doc(path: Path, max_lines: int, redline_paths: list[Path],
              quiet: bool, fail_on: str) -> list[tuple]:
    lines = read_lines(path)
    mask = code_fence_mask(lines)
    body = [ln for i, ln in enumerate(lines) if not mask[i]]
    clauses, malformed = parse_clauses(lines)
    results: list[tuple] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        results.append((name, ok, detail))

    add("文件行数", len(lines) <= max_lines, f"实际 {len(lines)} / 上限 {max_lines}")
    chapters = {int(m.group(1)) for m in (re.match(r"^## (\d+)\.", ln) for ln in body) if m}
    missing = sorted(set(range(SECTION_COUNT)) - chapters)
    add("章节 0..16 齐全", not missing, f"缺失 {missing}" if missing else "")
    add("条款标题格式", not malformed, "; ".join(f"L{i}: {t}" for i, t in malformed))

    ids = [c.cid for c in clauses]
    dup = sorted({x for x in ids if ids.count(x) > 1})
    add("SPEC 编号唯一", not dup, f"重复 {dup}")
    per_chap: dict[int, list[Clause]] = {}
    for c in clauses:
        per_chap.setdefault(c.chapter, []).append(c)
    gaps = [f"ch{ch}:{[c.number for c in cs]}" for ch, cs in per_chap.items()
            if sorted(c.number for c in cs) != list(range(1, len(cs) + 1))]
    add("章内编号连续无跳号", not gaps, "; ".join(gaps))
    over = [f"ch{ch}:{len(cs)}" for ch, cs in per_chap.items() if len(cs) > 12]
    add("每章条款 ≤12", not over, "; ".join(over))

    noseg = [c.cid for c in clauses if not all(s in c.segs for s in SEG_ORDER)]
    add("四段结构完整", not noseg, f"缺段 {noseg}")
    pending = [c.cid for c in clauses
               if "[待取证]" in "\n".join(t for _, t in c.block) and c.level != "SHOULD"]
    add("待取证仅限 SHOULD", not pending, f"违规 {pending}")

    def _strip_refs(s: str) -> dict:
        code_free = re.sub(r"`[^`]*`", "", s)
        return {"code_free": code_free,
                "link_free": re.sub(r"\]\([^)]*\)", "", code_free)}
    tokens = {i: _strip_refs(ln) for i, ln in enumerate(lines, 1) if not mask[i - 1]}
    nb = [i for i, t in tokens.items() if "[NB]" in t["code_free"]]
    nb_linked = re.compile("\\[NB\\]\\(https?://")
    nbad = [i for i in nb if not nb_linked.search(lines[i - 1])]
    add("[NB] 引用一律成链 [NB](URL)", not nbad, f"含[NB]行 {len(nb)}，未成链 {nbad}")
    bare = [i for i, t in tokens.items() if re.search(r"https?://", t["link_free"])]
    add("围栏外无裸 URL 残留", not bare, f"行 {bare[:10]}")
    alias = pattern_hits(lines, [Rule(p, lbl) for p, lbl in INTERNAL_ALIASES])
    add("内部别名残留 0", not alias[0], "; ".join(alias[0][:10]))
    banned = pattern_hits(lines, [Rule(re.escape(w), "禁词") for w in BANNED_WORDS])
    add("行文禁词 0", not banned[0], "; ".join(banned[0][:10]))
    results.extend(redline_results(lines, fail_on, redline_paths, quiet))

    seen: dict[str, str] = {}
    dups: list[str] = []
    for c in clauses:
        norm = re.sub(r"\W+", "", c.texts.get("断言：", ""))
        if len(norm) >= 20 and norm in seen:
            dups.append(f"{c.cid}≈{seen[norm]}")
        else:
            seen[norm] = c.cid
    add("断言查重（无第二真源）", not dups, "; ".join(dups))
    return results


def check_component(path: Path, quiet: bool, redline_paths: list[Path],
                    fail_on: str) -> list[tuple]:
    lines = read_lines(path)
    mask = code_fence_mask(lines)
    results: list[tuple] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        results.append((name, ok, detail))

    h2 = [ln[3:].strip() for i, ln in enumerate(lines) if ln.startswith("## ") and not mask[i]]
    add("首个二级标题为「规范遵循」", bool(h2) and h2[0] == "规范遵循", f"实际 {h2[:1]}")
    slots: dict[str, str | None] = {}
    slot_lines: dict[str, int] = {}
    for name in ("遵循级别", "规范版本", "例外清单", "最后核对日期"):
        for i, ln in enumerate(lines, 1):
            m = re.match(rf"^- {name}[：:]\s*(.*)$", ln)
            if m:
                slots[name], slot_lines[name] = m.group(1).strip(), i
                break
        slots.setdefault(name, None)
    miss = [k for k, v in slots.items() if v is None]
    add("四槽位齐全", not miss, f"缺失 {miss}")
    lvl = slots.get("遵循级别") or ""
    add("级别取值白名单", lvl.startswith(("完全遵循", "部分遵循", "尚未评估")), f"实际 {lvl!r}")
    ver = slots.get("规范版本") or ""
    add("规范版本形态 spec-vX.Y", bool(re.fullmatch(r"spec-v\d+\.\d+", ver)), f"实际 {ver!r}")
    exc = slots.get("例外清单") or ""
    exc_ln = slot_lines.get("例外清单", 0)
    exc_ids = CLAUSE_ID.findall(exc)
    add("例外清单形态（`无` 或 SPEC-x.y 列表）",
        bool(re.fullmatch(r"无|SPEC-\d+\.\d+(, ?SPEC-\d+\.\d+)*", exc)), f"行 {exc_ln} 实际 {exc!r}")
    if lvl.startswith("部分遵循"):
        add("部分遵循须逐条列出例外条款编号", bool(exc_ids),
            f"行 {exc_ln} 例外清单为空——须写 SPEC-x.y 列表")
    if lvl.startswith("完全遵循"):
        add("完全遵循不得列例外条款编号", not exc_ids, f"行 {exc_ln} 列了 {exc_ids}")
    date = slots.get("最后核对日期") or ""
    add("最后核对日期形态", bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}|YYYY-MM-DD", date)), f"实际 {date!r}")
    unver = pattern_hits(lines, [Rule(r"完全兼容|100\s*%|百分百", "不可验证措辞")])
    add("无「完全兼容/100%」类措辞", not unver[0], "; ".join(unver[0]))
    alias = pattern_hits(lines, [Rule(p, lbl) for p, lbl in INTERNAL_ALIASES])
    add("内部别名残留 0", not alias[0], "; ".join(alias[0][:10]))
    banned = pattern_hits(lines, [Rule(re.escape(w), "禁词") for w in BANNED_WORDS])
    add("行文禁词 0", not banned[0], "; ".join(banned[0][:10]))
    residue = [i for i, ln in enumerate(lines, 1)
               if not mask[i - 1] and RESIDUE_MARKS.search(ln)]
    add("无 TODO/FIXME/XXX 残留标记", not residue, f"行 {residue[:10]}")
    results.extend(redline_results(lines, fail_on, redline_paths, quiet))
    return results


def do_extract(path: Path, out: Path | None) -> int:
    lines = read_lines(path)
    clauses, _ = parse_clauses(lines)
    records, errors = [], []
    for c in clauses:
        if not all(s in c.segs for s in SEG_ORDER):
            errors.append(f"{c.cid} 缺段 {[s for s in SEG_ORDER if s not in c.segs]}")
        records.append({"id": c.cid, "title": c.title, "level": c.level, "chapter": c.chapter,
                        "assertion": c.texts.get("断言：", ""), "basis": c.texts.get("依据：", ""),
                        "criterion": c.texts.get("判据：", ""), "counter": c.texts.get("反例：", "")})
    payload = json.dumps({"source": str(path), "clause_count": len(records), "clauses": records},
                         ensure_ascii=False, indent=1)
    if out:
        out.write_text(payload + "\n", encoding="utf-8")
        print(f"已写入 {out}")
    else:
        print(payload)
    print(f"SUMMARY 抽取条款 {len(records)} 条；四段缺失 {len(errors)} 条")
    for e in errors:
        print(f"[FAIL] {e}")
    return 1 if errors else 0


def report(results: list[tuple], quiet: bool) -> int:
    fails = [r for r in results if not r[1]]
    for name, ok, detail in results:
        if quiet and ok:
            continue
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" —— {detail}" if detail else ""))
    print(f"SUMMARY {len(results) - len(fails)} PASS / {len(fails)} FAIL")
    return 1 if fails else 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--doc", metavar="README", help="审查规范文档本身")
    mode.add_argument("--component", metavar="README", help="审查组件合规声明")
    mode.add_argument("--extract", metavar="README", help="抽取四段结构为机读条款表")
    ap.add_argument("--json", metavar="OUT", help="配合 --extract 的输出文件路径")
    ap.add_argument("--max-lines", type=int, default=900, help="--doc 行数上限（默认 900）")
    ap.add_argument("--redlines", metavar="PATH", action="append",
                    help="红线清单文件，可重复传多个（默认 spec-redlines.txt；缺失提示并跳过）")
    ap.add_argument("--fail-on", choices=("block", "any", "never"), default="block",
                    help="判失败的红线严重度范围（默认 block；新接入团队可先 any 观察）")
    ap.add_argument("--quiet", action="store_true", help="只输出结论行")
    args = ap.parse_args()
    paths = [Path(x) for x in (args.redlines or ["spec-redlines.txt"])]

    if args.extract:
        return do_extract(Path(args.extract), Path(args.json) if args.json else None)
    if args.doc:
        return report(check_doc(Path(args.doc), args.max_lines, paths,
                                args.quiet, args.fail_on), args.quiet)
    return report(check_component(Path(args.component), args.quiet, paths, args.fail_on),
                  args.quiet)


if __name__ == "__main__":
    sys.exit(main())
