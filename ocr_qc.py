#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
OCR 全文 .txt 质检门禁（零第三方依赖）
用途：每产生一个新的 OCR .txt 就立即跑一次，定位疑似错别字/OCR 损伤，人工确认后才允许同步到 ima。

用法：
  python ocr_qc.py --scan              # 全量扫描，产出报告 + 更新状态
  python ocr_qc.py --new               # 只扫上次检查后新增/修改的文件（每产生一个文件就跑这个）
  python ocr_qc.py --file <文件名>     # 单文件检测
  python ocr_qc.py --mark <文件名> passed|pending   # 人工复核后标记
  python ocr_qc.py --gate              # 输出未通过质检的文件（同步前拦截用，退出码 1 表示有未通过）

原则：只检测、只报告，绝不自动改写原文。修正必须人工确认后定点做，且改前备份。
参考：shibing624/pycorrector 对 OCR 形似错误的检测/纠正分离思路（不引入 2.8G 模型，避免批量自动改误伤术语）。
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = r"E:\Work Buddy\交易学习\raw\distilled"
STATE_PATH = os.path.join(BASE_DIR, ".workbuddy", "memory", "ocr_qc_state.json")
REPORT_PATH = os.path.join(BASE_DIR, "OCR错别字排查报告.md")
VALID_EXT = {".txt"}
MAX_DETAIL_PER_RULE = 8  # 每文件每类最多列几条，避免报告爆炸

# ---- 确定性检测规则（与内容无关，OCR 特有损伤） ----
RE_REPLACEMENT = re.compile(r"[\uFFFD\uE000-\uF8FF\u0000-\u0008\u000B\u000C\u000E-\u001F]")
RE_HAN = re.compile(r"[\u4e00-\u9fff]")
RE_REPEAT_HAN = re.compile(r"([\u4e00-\u9fff])\1{2,}")  # 连续 3+ 相同汉字
# 收紧：仅当英文串紧邻中文（无空格）才提示，避免版权页/英文书名刷屏
RE_LATIN_RUN = re.compile(r"[\u4e00-\u9fff][A-Za-z]{4,}[\u4e00-\u9fff]")
RE_HAN_SPACE_HAN = re.compile(r"[\u4e00-\u9fff] +[\u4e00-\u9fff]")
RE_PAGE = re.compile(r"^=+\s*第\s*(\d+)\s*页\s*=+\s*$", re.M)

# 高频繁体字（简体 OCR 产物里出现即提示；繁体版原书跳过此规则）
TRAD_CHARS = set("裡後為這個們時過說對與並將從應該於無萬專業東馬買賣種樣經統樂盤觀點線圖態勢機構價格產發實現討論認識價格環")
# 常见 OCR 形近误识（用正则避免子串误报，如「自己经常」不应命中「己经」）
# 每条：(正则, 建议, 置信度) high=基本可判定为错字，mid=需看上下文
CONFUSABLE = [
    (r"轮廊", "轮廓", "high"),
    (r"抗空工业", "航空工业", "high"),
    (r"永世号出版|红世界出版|而永世号", "新世界出版", "high"),
    (r"自已|白己", "自己", "high"),
    (r"(?<!自)己经", "已经", "high"),   # 「自己经常/自己经历」不报，「都己经」才报
    (r"既使", "即使", "mid"),
    (r"按装", "安装", "mid"),
    (r"迫不急待", "迫不及待", "mid"),
    (r"一如继往", "一如既往", "mid"),
    (r"不径而走", "不胫而走", "mid"),
]
# 繁体版原书：跳过 R2
TRAD_BOOK_RE = re.compile(r"繁[體体]")


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def load_state():
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"files": {}, "last_scan": None}


def save_state(st):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)


def list_txt():
    out = []
    for name in sorted(os.listdir(SRC_DIR)):
        if name.startswith("_") or name.startswith("__残缺勿用_") or name == "README.md":
            continue
        if os.path.splitext(name)[1].lower() not in VALID_EXT:
            continue
        p = os.path.join(SRC_DIR, name)
        if os.path.isfile(p):
            out.append(name)
    return out


def scan_file(name):
    path = os.path.join(SRC_DIR, name)
    stat = os.stat(path)
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    lines = text.splitlines()
    issues = []  # (rule, line_no, snippet)

    def add(rule, ln, snippet, cap=MAX_DETAIL_PER_RULE):
        if sum(1 for x in issues if x[0] == rule) < cap:
            issues.append((rule, ln, snippet[:120]))

    # R1 乱码 / 替换符 / 控制字符
    for m in RE_REPLACEMENT.finditer(text):
        ln = text.count("\n", 0, m.start()) + 1
        add("R1 乱码/替换符", ln, repr(m.group(0)))

    # R2 繁简混排（行内繁体字 >= 2）；繁体版原书跳过
    if not TRAD_BOOK_RE.search(name):
        for i, line in enumerate(lines, 1):
            trad = sum(1 for c in line if c in TRAD_CHARS)
            if trad >= 2:
                add("R2 繁体字混入(简繁混排?)", i, line.strip())

    # R3 连续重复汉字（OCR 重复识别）
    for i, line in enumerate(lines, 1):
        for m in RE_REPEAT_HAN.finditer(line):
            add("R3 连续重复汉字", i, line.strip())

    # R4 形近误识（正则 + 置信度分级；仍只报告不自动改）
    for i, line in enumerate(lines, 1):
        for pat, right, conf in CONFUSABLE:
            for m in re.finditer(pat, line):
                tag = "R4a 形近错字(高置信)" if conf == "high" else "R4b 形近错字(待判断)"
                add(tag, i, f"{m.group(0)} → {right}? | {line.strip()}")

    # R5 中文紧邻长英文串（OCR 把中文识成乱码英文）；已收紧避免版权页刷屏
    for i, line in enumerate(lines, 1):
        for m in RE_LATIN_RUN.finditer(line):
            add("R5 中文紧邻异常英文串", i, line.strip())

    # R6 汉字之间插入空格（OCR 断字）
    for i, line in enumerate(lines, 1):
        m = RE_HAN_SPACE_HAN.search(line)
        if m:
            add("R6 汉字间空格(断字)", i, line.strip())

    # R7 页标记缺失/跳页
    pages = [int(x) for x in RE_PAGE.findall(text)]
    if pages:
        expected = list(range(pages[0], pages[-1] + 1))
        missing = sorted(set(expected) - set(pages))
        if missing:
            add("R7 页标记缺失", 0, f"缺页 {missing[:20]}{'...' if len(missing) > 20 else ''}（共 {len(missing)} 页）")

    # R8 孤立单字行（可能断行/掉字）
    for i, line in enumerate(lines, 1):
        s = line.strip()
        if len(s) == 1 and RE_HAN.match(s):
            add("R8 孤立单字行", i, s)

    # 精确计数（不受明细上限影响）
    counts = {}
    for rule, _, _ in issues:
        counts[rule] = counts.get(rule, 0) + 1
    return {
        "name": name,
        "mtime": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "size": stat.st_size,
        "lines": len(lines),
        "issues": [{"rule": r, "line": ln, "snippet": s} for r, ln, s in issues],
        "issue_count": len(issues),
        "has_issues": len(issues) > 0,
    }


def build_report(results, state):
    total_issues = sum(r["issue_count"] for r in results)
    flagged = [r for r in results if r["has_issues"]]
    by_rule = {}
    for r in results:
        for it in r["issues"]:
            by_rule[it["rule"]] = by_rule.get(it["rule"], 0) + 1
    lines = []
    lines.append("# OCR 错别字排查报告")
    lines.append("")
    lines.append(f"> 生成：{now_iso()}｜扫描目录：`{SRC_DIR}`｜文件数：{len(results)}｜检出疑似问题条目：{total_issues}（明细按每文件每类最多 {MAX_DETAIL_PER_RULE} 条截断）")
    lines.append(">")
    lines.append("> **原则：只检测、不自动改写。** 每条疑似项需人工看上下文确认；确认无误的修正要逐条定点做，改前备份原文件，改后重跑本脚本并标记 passed，才允许同步到 ima。")
    lines.append("")
    lines.append("## 一、汇总")
    lines.append("")
    lines.append("| 规则 | 命中条目 | 说明 |")
    lines.append("|---|---|---|")
    desc = {
        "R1 乱码/替换符": "编码损坏，高危，必改",
        "R2 繁体字混入(简繁混排?)": "简繁混排；繁体版原书已跳过此规则",
        "R3 连续重复汉字": "OCR 重复识别，人工看上下文",
        "R4a 形近错字(高置信)": "基本可判定为错字，优先处理",
        "R4b 形近错字(待判断)": "需看上下文",
        "R5 中文紧邻异常英文串": "中文被识成乱码英文（已排除版权页独立英文）",
        "R6 汉字间空格(断字)": "OCR 断字",
        "R7 页标记缺失": "可能漏页/漏内容",
        "R8 孤立单字行": "可能断行/掉字，也可能是正常排版",
    }
    for k, v in sorted(by_rule.items()):
        lines.append(f"| {k} | {v} | {desc.get(k, '')} |")
    lines.append("")
    lines.append("## 二、按文件（疑似条目降序）")
    lines.append("")
    lines.append("| 文件 | 疑似条目 | 质检状态 | 主要命中规则 |")
    lines.append("|---|---|---|---|")
    for r in sorted(results, key=lambda x: -x["issue_count"]):
        st = state["files"].get(r["name"], {}).get("status", "pending")
        rules = sorted({it["rule"].split(" ")[0] for it in r["issues"]})
        lines.append(f"| {r['name']} | {r['issue_count']} | {st} | {','.join(rules) if rules else '—'} |")
    lines.append("")
    lines.append("## 三、明细（需人工逐条看）")
    lines.append("")
    for r in sorted(results, key=lambda x: -x["issue_count"]):
        if not r["issues"]:
            continue
        lines.append(f"### {r['name']}（{r['issue_count']} 条）")
        lines.append("")
        lines.append("| 规则 | 行 | 上下文 |")
        lines.append("|---|---|---|")
        for it in r["issues"]:
            snippet = it["snippet"].replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {it['rule']} | {it['line']} | {snippet} |")
        lines.append("")
    lines.append("## 四、状态说明")
    lines.append("")
    lines.append("- `pending`：检出疑似项或尚未人工复核 → **禁止同步到 ima**")
    lines.append("- `passed`：人工已看完并确认（含已定点修正）→ 允许同步")
    lines.append(f"- 标记命令：`python ocr_qc.py --mark \"<文件名>\" passed`")
    lines.append(f"- 同步前门禁：`python ocr_qc.py --gate`（有 pending 即返回退出码 1）")
    lines.append("")
    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return total_issues, len(flagged)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scan", action="store_true", help="全量扫描")
    ap.add_argument("--new", action="store_true", help="只扫新增/修改的文件")
    ap.add_argument("--file", help="单文件检测")
    ap.add_argument("--mark", nargs=2, metavar=("FILE", "STATUS"))
    ap.add_argument("--gate", action="store_true", help="输出未通过质检的文件")
    args = ap.parse_args()

    state = load_state()

    if args.mark:
        name, status = args.mark
        if status not in ("passed", "pending"):
            print("status must be passed|pending")
            sys.exit(2)
        if name not in state["files"]:
            print("file not in state:", name)
            sys.exit(2)
        state["files"][name]["status"] = status
        state["files"][name]["reviewed_at"] = now_iso()
        state["files"][name]["reviewed_by"] = "人工"
        save_state(state)
        print(f"marked {name} -> {status}")
        return

    if args.gate:
        # 门禁：所有待同步 .txt 必须 status=passed
        blocking = []
        for name in list_txt():
            rec = state["files"].get(name)
            if not rec or rec.get("status") != "passed":
                blocking.append(name)
        print(json.dumps({"blocking": blocking, "count": len(blocking)}, ensure_ascii=False))
        sys.exit(1 if blocking else 0)

    if args.file:
        targets = [args.file]
    elif args.new:
        targets = []
        for name in list_txt():
            p = os.path.join(SRC_DIR, name)
            m = datetime.fromtimestamp(os.stat(p).st_mtime, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            s = os.stat(p).st_size
            rec = state["files"].get(name)
            if not rec or rec.get("mtime") != m or rec.get("size") != s:
                targets.append(name)
    else:
        targets = list_txt()

    results = []
    for name in targets:
        try:
            r = scan_file(name)
        except Exception as e:
            print("scan failed:", name, e, file=sys.stderr)
            continue
        results.append(r)
        prev = state["files"].get(name, {})
        # 只在人工标记过 passed 且文件未变时保留；文件变了自动回退 pending
        unchanged = prev.get("mtime") == r["mtime"] and prev.get("size") == r["size"]
        state["files"][name] = {
            "mtime": r["mtime"],
            "size": r["size"],
            "issue_count": r["issue_count"],
            "status": prev.get("status", "passed") if unchanged and prev.get("status") == "passed" else "pending",
            "checked_at": now_iso(),
        }

    state["last_scan"] = now_iso()
    save_state(state)
    # 全量扫描写全量报告；增量/单文件只写「新文件质检提示」，不覆盖全量报告
    if args.scan:
        total, flagged = build_report(results, state)
        print(json.dumps({
            "scanned": len(results), "issues_listed": total, "flagged_files": flagged,
            "report": REPORT_PATH, "state": STATE_PATH,
        }, ensure_ascii=False))
    else:
        tip_path = os.path.join(BASE_DIR, "OCR新文件质检提示.md")
        with open(tip_path, "w", encoding="utf-8") as f:
            f.write(f"# OCR 新文件落地即检 · {now_iso()}\n\n")
            if not results:
                f.write("无新增/修改的 .txt 文件。\n")
            for r in results:
                f.write(f"## {r['name']} — 疑似 {r['issue_count']} 条 · 状态 pending\n\n")
                for it in r["issues"]:
                    f.write(f"- [{it['rule']}] 第 {it['line']} 行：{it['snippet']}\n")
                f.write("\n> 人工逐条看 → 确认后定点修正（改前备份）→ 重跑 `--file` → `--mark passed` → 才允许同步到 ima。\n\n")
        print(json.dumps({
            "scanned": len(results),
            "issues_listed": sum(r["issue_count"] for r in results),
            "tip": tip_path, "state": STATE_PATH,
        }, ensure_ascii=False))


if __name__ == "__main__":
    main()
