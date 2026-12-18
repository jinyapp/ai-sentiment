# -*- coding: utf-8 -*-
"""生成软著补正佐证材料：源程序目录结构 + 每文件 SHA-256 清单。

对应《软件登记补正通知书》要求的「源程序文件目录结构（每个文件附哈希值）」。

设计要点：
- 主表严格读取 build_source_doc.py 的 ORDER（单一真源，不手抄），与
  02-源程序文档.pdf 收录的鉴别材料一一对应，便于「功能—代码—文档」交叉核验。
- 附表为项目自研源码全量目录，标注哪些收录进 02。
- 第三方 vendor/、web/vendor/、运行产物、文档材料一律排除。
- 二进制读取计算 SHA-256，路径统一为 POSIX 分隔符并按字典序排序，保证可重放。

产出：
  04-源程序目录结构与哈希清单.md    （人读 / 打印签章）
  04-源程序目录结构与哈希清单.csv   （机器核对 / 附件）

用法：python gen_source_manifest.py
"""
import ast
import csv
import hashlib
import os
import subprocess
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
MD_OUT = os.path.join(HERE, "04-源程序目录结构与哈希清单.md")
CSV_OUT = os.path.join(HERE, "04-源程序目录结构与哈希清单.csv")

SOFT_NAME = "网络舆情属地化监测与事件分析系统 V1.0"

# 顶层白名单：只有这些目录属于「网络舆情属地化监测与事件分析系统」的自研源码。
# 根目录的源码文件另行单独扫描。这样 edu/（另一独立项目）、output/（汇报产物）、
# browser_data/（Chrome 用户配置与扩展 JS，第三方）等不会被误计入自研源码。
SCAN_TOP_DIRS = {"pipeline", "scripts", "web", "config"}

# 各层扫描时跳过的目录（第三方代码、运行环境、运行产物、材料包自身）
EXCLUDE_DIRS = {
    ".git", ".venv", "venv", "__pycache__", "node_modules", "vendor",
    "data", "logs", "reports", "shots", ".workbuddy", ".tmp", "dist",
    "build", ".pytest_cache", ".idea", ".vscode", "docs",
    "browser_data", "edu", "output", "raw",
}
# 视为「源程序」的扩展名；配置/词库/数据文件不列入（不属于源程序鉴别材料）
SOURCE_EXT = {".py", ".js", ".html", ".css", ".ps1", ".cmd", ".sh", ".sql"}


def read_order():
    """从 build_source_doc.py 用 AST 提取 ORDER 字面量，避免执行模块或手抄漂移。"""
    src_path = os.path.join(HERE, "build_source_doc.py")
    with open(src_path, "r", encoding="utf-8") as f:
        tree = ast.parse(f.read(), filename=src_path)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "ORDER":
                    return ast.literal_eval(node.value)
    raise RuntimeError("build_source_doc.py 中未找到 ORDER 常量")


def stat_one(rel_path):
    """返回 (bytes, lines, sha256, mtime)；文件不存在返回 None。"""
    abs_path = os.path.join(ROOT, rel_path.replace("/", os.sep))
    if not os.path.isfile(abs_path):
        return None
    with open(abs_path, "rb") as f:
        data = f.read()
    text = data.decode("utf-8", errors="replace")
    return (
        len(data),
        len(text.splitlines()),
        hashlib.sha256(data).hexdigest(),
        datetime.fromtimestamp(os.path.getmtime(abs_path)).strftime("%Y-%m-%d %H:%M"),
    )


def scan_all():
    """扫描项目自研源码全量（排除第三方与运行产物）。"""
    found = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        rel_dir = os.path.relpath(dirpath, ROOT).replace(os.sep, "/")
        at_root = rel_dir == "."
        top = "" if at_root else rel_dir.split("/")[0]
        if not at_root and top not in SCAN_TOP_DIRS:
            dirnames[:] = []
            continue
        if at_root:
            dirnames[:] = [d for d in dirnames if d in SCAN_TOP_DIRS]
        else:
            dirnames[:] = [d for d in dirnames if d not in EXCLUDE_DIRS]
        for fn in filenames:
            if os.path.splitext(fn)[1].lower() in SOURCE_EXT:
                rel = os.path.relpath(os.path.join(dirpath, fn), ROOT)
                found.append(rel.replace(os.sep, "/"))
    return sorted(found)


def git_summary():
    """版本管理记录摘要（对应补正通知书第三类要件）。"""
    try:
        out = subprocess.check_output(
            ["git", "-C", ROOT, "log", "--format=%ad %h %s", "--date=short"],
            stderr=subprocess.DEVNULL,
        ).decode("utf-8", errors="replace").strip().splitlines()
        return out
    except Exception:
        return []


def build_tree(paths):
    root = {}
    for p in paths:
        node = root
        for part in p.split("/"):
            node = node.setdefault(part, {})
    return root


def render_tree(node, prefix=""):
    lines = []
    items = sorted(node.items())
    for i, (name, child) in enumerate(items):
        last = i == len(items) - 1
        lines.append(prefix + ("└── " if last else "├── ") + name)
        if child:
            lines.extend(render_tree(child, prefix + ("    " if last else "│   ")))
    return lines


def main():
    order = read_order()
    all_paths = scan_all()
    order_set = set(order)

    # 主表：与 02 提交件对应
    submitted = []
    missing = []
    for rel in order:
        s = stat_one(rel)
        if s is None:
            missing.append(rel)
        else:
            submitted.append((rel, *s))

    # 附表：全量
    full = []
    for rel in all_paths:
        s = stat_one(rel)
        if s is None:
            continue
        full.append((rel, *s, "是" if rel in order_set else "否"))

    git_lines = git_summary()
    now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z")

    # ---- CSV ----
    with open(CSV_OUT, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["relative_path", "bytes", "lines", "sha256", "last_modified", "in_submitted_doc"])
        for rel, size, lines, sha, mtime, flag in full:
            w.writerow([rel, size, lines, sha, mtime, flag])

    # ---- Markdown ----
    L = []
    L.append("# 源程序目录结构与哈希清单（软著补正佐证材料）")
    L.append("")
    L.append(f"> 软件：**{SOFT_NAME}**")
    L.append(f"> 生成时间：{now}")
    L.append("> 生成方式：`docs/软著申请/gen_source_manifest.py`，二进制读取后计算 SHA-256；路径字典序排列，可重复生成")
    L.append("> 用途：对应《软件登记补正通知书》所列「源程序文件目录结构（每个文件附哈希值）」等独创性真实开发证明文件")
    L.append("> **本清单须打印后由申请人签章**，与补正材料一并提交（通知书要求证明文件「均需申请人签章」）")
    L.append("")
    L.append("---")
    L.append("")

    L.append("## 一、与提交件对应的源程序文件（主表）")
    L.append("")
    L.append("下表严格取自 `build_source_doc.py` 的 `ORDER` 常量，与 `02-源程序文档.pdf` 收录的鉴别材料一一对应。")
    L.append("")
    L.append("| # | 相对路径 | 字节 | 行数 | SHA-256 | 最后修改 |")
    L.append("|---|---|---:|---:|---|---|")
    for i, (rel, size, lines, sha, mtime) in enumerate(submitted, 1):
        L.append(f"| {i} | `{rel}` | {size} | {lines} | `{sha}` | {mtime} |")
    L.append("")
    L.append(f"**合计 {len(submitted)} 个文件**，总 {sum(x[1] for x in submitted)} 字节、{sum(x[2] for x in submitted)} 行。")
    if missing:
        L.append("")
        L.append(f"> ⚠️ ORDER 中以下文件在磁盘上未找到，请核对：`{'`、`'.join(missing)}`")
    L.append("")

    L.append("## 二、项目自研源码全量目录（附表）")
    L.append("")
    L.append("「收录进 02」为「是」即主表文件；「否」为未纳入本次提交鉴别材料、但同属本软件自研源码的文件。")
    L.append("")
    L.append("| # | 相对路径 | 字节 | 行数 | SHA-256 | 收录进 02 |")
    L.append("|---|---|---:|---:|---|---|")
    for i, (rel, size, lines, sha, mtime, flag) in enumerate(full, 1):
        L.append(f"| {i} | `{rel}` | {size} | {lines} | `{sha}` | {flag} |")
    L.append("")
    L.append(f"**合计 {len(full)} 个文件**，总 {sum(x[1] for x in full)} 字节、{sum(x[2] for x in full)} 行。")
    L.append("")

    L.append("## 三、目录结构")
    L.append("")
    L.append("```")
    L.extend(render_tree(build_tree(all_paths)))
    L.append("```")
    L.append("")

    L.append("## 四、版本管理记录摘要")
    L.append("")
    if git_lines:
        L.append(f"- 仓库提交总数：**{len(git_lines)}** 次；首条：`{git_lines[-1]}`；最近一条：`{git_lines[0]}`")
        L.append("- 最近 10 条提交：")
        L.append("")
        L.append("```")
        for line in git_lines[:10]:
            L.append(line)
        L.append("```")
        L.append("")
        L.append("> 完整提交记录可由 `git log` 导出，作为通知书所列「代码版本管理记录」的附件。")
    else:
        L.append("> 未获取到 git 记录（非 git 仓库或 git 不可用），请另行附版本管理记录。")
    L.append("")

    L.append("## 五、排除范围与统计口径")
    L.append("")
    L.append("- **扫描范围（顶层白名单）**：根目录源码文件 ＋ `pipeline/`、`scripts/`、`web/`、`config/`。仅这些属于本软件自研源码。")
    L.append("- **明确排除的顶层目录**：`edu/`（另一独立项目，含采集的原始网页快照，非本软件）、`output/`（汇报与文案产物）、`browser_data/`（Chrome 用户配置及扩展 JS，属第三方代码）、`vendor/`、`docs/`（材料包与文档本身）。三者的代码或快照若混入自研清单，会触发「第三方代码／模板化」审查预警。")
    L.append("- **各层排除目录**：`.git`、`.venv`、`__pycache__`、`node_modules`、`vendor`（含 `web/vendor/`）、`data`、`logs`、`reports`、`shots`、`raw`、`.workbuddy`、`.tmp`、`dist`、`build`、`.pytest_cache`、`.idea`、`.vscode`。")
    L.append("- **排除类型**：配置文件（`.yaml`／`.json` 等）、数据文件、材料包自身产出的 PDF 与网页源版（如 `docs/软著申请/02-源程序文档.html`、`03-软件说明书.html`）、图片与二进制文件。**软件自身的 `.html` 源码不排除**（主表第 23 项 `web/index.html` 即本软件前端源码）；`02-源程序文档.pdf` 已排除 `vendor/` 与 `web/vendor/`。")
    L.append("- 行数为按 UTF-8 解码后 `splitlines()` 计数（解码失败字符以替换符计）；哈希对**原始字节**计算，不受换行符与编码转换影响。")
    L.append("- 本清单只陈述文件构成与哈希，**不对代码作者身份、AI 参与程度作任何判断**；该等事项由申请人在签章承诺中自行声明并担责。")
    L.append("")

    L.append("## 六、签章栏")
    L.append("")
    L.append("| 项目 | 填写 |")
    L.append("|---|---|")
    L.append("| 申请人（签章） | ______________________ |")
    L.append("| 经办人亲笔签名 | ______________________ |")
    L.append("| 经办人身份证号码 | ______________________ |")
    L.append("| 日期 | ______ 年 ____ 月 ____ 日 |")
    L.append("")
    L.append("> 提示：本清单为备查佐证材料，通常**不随首次申请提交**；仅在收到补正通知书、或需主动说明研发真实性时按通知书要求附上。提交前请以中国版权保护中心官网口径为准。")
    L.append("")

    with open(MD_OUT, "w", encoding="utf-8") as f:
        f.write("\n".join(L))

    print(f"ORDER 文件: {len(order)}，实存 {len(submitted)}，缺失 {len(missing)}")
    print(f"全量源码: {len(full)} 个文件")
    print(f"git 提交: {len(git_lines)} 次")
    print("已生成:", MD_OUT)
    print("已生成:", CSV_OUT)
    if missing:
        print("缺失:", missing, file=sys.stderr)


if __name__ == "__main__":
    main()
