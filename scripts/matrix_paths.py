#!/usr/bin/env python3
"""旧单仓包路径 → 新矩阵 import 路径的唯一构造规则。

**为什么要有这个文件**：import 路径怎么拼是整个拆分里最反直觉、后果最严重的一条规则。
规律只有一句——**新路径 = github.com/{org}/{仓名}/{包名末段}**，旧路径的中间层目录会被丢掉。
迁移实测 246 处 import 改写，如果任何一个仓（或任何一处脚本）没推导出这条规则，
结果不是「不好看」，而是**整仓构建断裂**。

历史上这条规则被复制在 `rewrite_imports.py` 与迁移期临时脚本里，两边各自推导。
谁少推一条、谁改一次，全靠人记。现在它是本文件里的一个函数，
`rewrite_imports.py` / `gen_versions.py` / `gen_llms_txt.py` 全部 import 它，
文档与机器输出都从同一个函数生成——**改规则只改这一处**。

⚠️ 唯一的例外：包名末段 **等于** 仓名时，包落在 **module 根**，路径不再重复末段。
Go 惯例要求包名不重复 import 路径末段（`llm/llm` 是 stutter），
而 `llm` / `rag` 这两个仓恰好仓名=包名，所以规则必须在这里收口，
否则产出 `github.com/oagentkit/llm/llm` 这种永远打嗝的公开路径。
这是**唯一**的例外，写在这里是为了让所有推导者只能从这里读到它。

反直觉的四点（真实数据，来自 modules.json）：

    agentkit/knowledge/rag  ->  oagentkit/rag           中间层 knowledge 丢掉，且末段=仓名 → 落 module 根
    agentkit/worker/pglease ->  oagentkit/queue/pglease  中间层 worker 丢掉，且换仓
    agentkit/llm            ->  oagentkit/llm           末段=仓名 → 落 module 根，不重复
    agentkit/llm/wrap       ->  oagentkit/llm/wrap      末段≠仓名 → 照常挂在仓下

用法:
    python3 scripts/matrix_paths.py --matrix modules.json --org oagentkit --print-rules
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent

# 旧单仓 module 根，与 rewrite_imports.py 共用同一常量（这里定义，那边 import）
OLD_ROOT = "git.enjoye.top/enjoydream/agentkit"
DEFAULT_ORG = "oagentkit"

# 矩阵**内部**的历史 import 路径表（曾经发布过、现已退役的路径 → 当前路径）。
# 与旧单仓路径不是一类东西：旧单仓路径由 modules.json 的 packages 列表天然覆盖，
# 矩阵内部的历史路径（某仓发版时自己改了包路径，如 llm v0.9.0）不覆盖 ⇒ 单独一张表。
HISTORICAL_PATHS_FILE = Path(__file__).resolve().parent / "historical_paths.json"


# 入口冒烟声明（通用守卫 scripts/verify_cli_smoke.py 会真跑一次）
# ⚠️ 这组参数必须**无副作用**、且能让脚本**真正走完入口**（不能只让 argparse 早退）。
SMOKE_ARGS = []

def load_historical_paths() -> list[dict]:
    """读历史 import 路径表；文件缺失 ⇒ 空表（不报错，保持数据源可选）。"""
    if not HISTORICAL_PATHS_FILE.is_file():
        return []
    data = json.loads(HISTORICAL_PATHS_FILE.read_text(encoding="utf-8"))
    return list(data.get("paths", []))


def build_historical_mapping(org: str) -> dict[str, str]:
    """{历史路径: 当前路径}。路径模板里的 `{org}` 按 org 替换。

    `org` 传字面量 `"{org}"` 时两侧都留占位符（rewrite_imports.py 在匹配时才替换，
    因为它要同时服务多个 org）；传真实 org 时直接展开（--print-rules 的输出）。
    """
    out: dict[str, str] = {}
    for entry in load_historical_paths():
        out[entry["from"].replace("{org}", org)] = entry["to"].replace("{org}", org)
    return out


def leaf(pkg: str) -> str:
    """包路径的末段。`knowledge/rag` -> `rag`，`llm` -> `llm`。"""
    return pkg.rsplit("/", 1)[-1]


def new_import_path(org: str, repo: str, pkg: str,
                    nested_dirs: set[str] | frozenset[str] | tuple[str, ...] | None = None) -> str:
    """**核心规则**：github.com/{org}/{repo}/{pkg 末段}，末段==仓名时收口到 module 根。

    仓名一律用 modules.json 的 repo，包名一律取末段——旧单仓里的中间层目录
    （knowledge/、worker/、llm/）在新矩阵里由**仓**承担，因此必须丢弃。

    例外一：`leaf(pkg) == repo`——包直接住在 module 根，import 路径就是 module
    路径本身，不再拼末段（llm / rag 两个仓的包名恰好等于仓名，不收口就会产出
    `oagentkit/llm/llm` 这种 stutter 路径作为长期公开 API）。

    例外二：`nested_dirs` 显式声明的**真实嵌套子目录包**——中间层是路径的一部分，
    必须保留（`notifyx/hook` → `github.com/oagentkit/runtime/notifyx/hook`，
    仓里真实的包目录就是 `notifyx/hook`，没有顶层 `hook`；issue #287）。
    声明的事实源是各仓真实目录（`verify_import_paths.py` 用独立取数对账，
    与规则不同源）；凭空按路径形状猜会把 `llm/port` 这类旧单仓路径误判成嵌套。
    """
    if nested_dirs and pkg in nested_dirs:
        return f"github.com/{org}/{repo}/{pkg}"
    l = leaf(pkg)
    if l == repo:
        return f"github.com/{org}/{repo}"
    return f"github.com/{org}/{repo}/{l}"


def legacy_import_path(pkg: str) -> str:
    """旧单仓里的完整 import 路径，用于 fromLegacy 字段与 --print-rules 的左列。"""
    return f"{OLD_ROOT}/{pkg}"


LEGACY_LEAVES = HERE / "legacy_agentkit_leaves.json"


def legacy_agentkit_leaves() -> set[str]:
    """旧单仓真实包面的叶子集（快照见 legacy_agentkit_leaves.json 的 source 注记）。

    判不了（文件缺失/结构异常）返回空集——调用方必须当「判不了」处理，
    不得当成「0 个包」而把全部包判成无旧路径。
    """
    try:
        data = json.loads(LEGACY_LEAVES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    out = {str(x) for x in data.get("leaves", [])}
    return out


def has_old_agentkit_path(pkg: str) -> bool:
    """`OLD_ROOT/<pkg>` 是否真实存在过（旧单仓时代的包）。

    判据 = 包路径末段 ∈ 旧单仓包面叶子集快照（facade v1.0.0 树 ∪ 冻结基线）。
    门面目录是单仓包面的**扁平化**（knowledge/rag → 目录 rag、worker/pglease
    → 目录 pglease），所以按末段比；kernel/runtime（agent-harness 源）、
    trace/bridge/上抛七包等后起包两源皆无 ⇒ 合成 `agentkit/<pkg>` 会把一个
    从未存在过的路径发布成可机械替换的旧路径（issue matrix-tools#260，
    toolname 先例的同形面）。

    判不了（快照缺失）→ 保守返回 True：维持既有合成形态，由 versions 漂移
    门禁兜住确定性；宁可少改标签，不可在判不了时静默清空全部 fromLegacy。
    """
    leaves = legacy_agentkit_leaves()
    if not leaves:
        return True
    return pkg.split("/")[-1] in leaves


def short_legacy(pkg: str) -> str:
    """省略 module 根的旧包路径，文档里读起来更短：`agentkit/knowledge/rag`。"""
    return f"agentkit/{pkg}"


def legacy_exclusions() -> dict[str, str]:
    """{新路径模板: 真实旧路径}——来自 historical_paths.json 里标了 notFromLegacyRepo 的条目。

    这些包**不是旧单仓拆出来的**（典型：toolname 自 oekit/pkg 归位而来）⇒
    旧单仓路径从未存在过 ⇒ 不能合成 `agentkit/<pkg>` 这样的旧路径：
    那会把一个**从未存在过**的路径当成「可机械替换的旧路径」发布出去
    （下游照着 fromLegacy 做替换时，它会指向一个不存在的模块）。
    """
    out: dict[str, str] = {}
    for entry in load_historical_paths():
        if entry.get("notFromLegacyRepo"):
            out[entry["to"]] = entry["from"]
    return out


def legacy_label(repo: str, pkg: str, org: str,
                 nested_dirs: set[str] | frozenset[str] | tuple[str, ...] | None = None) -> str:
    """该包在**旧路径**里的短形态（去掉 github.com/ 前缀）——供 versions.json 的
    fromLegacy 字段用。

    - 常态：旧单仓路径 `agentkit/<pkg>`；
    - 例外（historical_paths.json 标了 notFromLegacyRepo）：真实旧路径
      （如 `oekit/pkg/toolname`）——旧单仓路径从未存在过，不能合成。
    """
    old = legacy_exclusions().get(new_import_path("{org}", repo, pkg, nested_dirs))
    if old:
        return old[len("github.com/"):] if old.startswith("github.com/") else old
    if not has_old_agentkit_path(pkg):
        # 旧单仓从未有过这个包 ⇒ 不发布 fromLegacy（缺席 = 无旧路径可改写）
        return ""
    return short_legacy(pkg)


def build_mapping(modules: list[dict], org: str) -> dict[str, str]:
    """返回 {旧完整 import 路径: 新 import 路径}。

    两类历史路径都在这里：
    ① 旧单仓路径（`git.enjoye.top/enjoydream/agentkit/<pkg>`）—— 由 modules.json 的
       packages 列表逐条生成；
    ② 矩阵内部的历史路径（见 historical_paths.json）—— 某仓发版时自己改掉的包路径，
       曾经发布过 ⇒ 下游可能正引用着 ⇒ 必须同样能机械改写。
    """
    mapping: dict[str, str] = {}
    excl = legacy_exclusions()
    for mod in modules:
        repo = mod["repo"]
        # 单仓可迁出默认 org（goagent-kernel/runtime 已迁回 yi-nology）：
        # 新侧路径必须用该仓自己的 org，否则改写规则会指向旧 org 的模块路径。
        morg = mod.get("org") or org
        nested = set(mod.get("nestedPackageDirs") or ())
        for pkg in mod["packages"]:
            # 该包若不是旧单仓拆出来的 ⇒ 旧单仓路径从未存在过 ⇒ 不合成这条规则
            if new_import_path("{org}", repo, pkg, nested) in excl:
                continue
            # 同判据的另一形态：后起包（kernel/runtime/trace…）叶子不在旧单仓
            # 包面快照里 ⇒ `OLD_ROOT/<pkg>` 从未存在，合成即假路径（#260）
            if not has_old_agentkit_path(pkg):
                continue
            mapping[legacy_import_path(pkg)] = new_import_path(morg, repo, pkg, nested)
    mapping.update(build_historical_mapping(org))
    return mapping


def misleading(modules: list[dict], org: str) -> list[tuple[str, str]]:
    """挑出「直觉会写错」的条目，用于在 llms.txt 里展示真实对照。

    两类坑：
      1. 中间层被丢弃（knowledge/rag -> oagentkit/rag）—— 直觉会保留 knowledge
      2. 末段与仓名相同（llm -> oagentkit/llm）—— 直觉会以为要重复成 llm/llm，
         实际是收口到 module 根

    保留第 2 类不是为了讲历史，是因为它现在是规则的唯一例外，
    下一个人重新怀疑时，这里就是答案。
    """
    out: list[tuple[str, str]] = []
    for mod in modules:
        repo = mod["repo"]
        morg = mod.get("org") or org
        nested = set(mod.get("nestedPackageDirs") or ())
        for pkg in mod["packages"]:
            if leaf(pkg) != pkg or repo == leaf(pkg):
                # 对照表的旧侧也必须真实存在（#260）：后起包没有旧单仓路径
                if not has_old_agentkit_path(pkg):
                    continue
                out.append((short_legacy(pkg), new_import_path(morg, repo, pkg, nested)))
    return out


def main() -> int:
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description="打印 旧→新 import 路径映射表（权威输出）")
    ap.add_argument("--matrix", default=str(here.parent / "modules.json"))
    ap.add_argument("--org", default=DEFAULT_ORG)
    ap.add_argument("--print-rules", action="store_true", default=True,
                    help="打印映射表（本脚本默认行为，保留此参数只为与 rewrite_imports.py 对齐）")
    args = ap.parse_args()

    data = json.loads(Path(args.matrix).read_text(encoding="utf-8"))
    org = args.org or data.get("defaultOrg") or DEFAULT_ORG
    mapping = build_mapping(data["modules"], org)

    print(f"# {len(mapping)} 条规则  org={org}\n")
    width = max(len(k) for k in mapping)
    for src in sorted(mapping):
        print(f"{src:<{width}}  ->  {mapping[src]}")
    print(f"\n# {len({m['repo'] for m in data['modules']})} 个仓: "
          f"{', '.join(sorted({m['repo'] for m in data['modules']}))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
