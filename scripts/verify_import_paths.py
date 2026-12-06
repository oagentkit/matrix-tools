#!/usr/bin/env python3
"""import 路径对账门禁：矩阵登记的 importPath == 各仓**真实**的模块路径与包目录。

## 背景（2026-10-19 实测）

`versions.json` 的 `packages[].importPath` 曾登记**变更前**的旧路径
（`github.com/oagentkit/llm/llm`，而实际发布路径是 `github.com/oagentkit/llm`）。

这条比「漏收一条变更」更严重：importPath 是给**机器**用的权威路径，
机器照着它写 import 就直接编译不过——而矩阵不报错、不告警。

所以本门禁不看「规则算出来应该是什么」，而是**去各仓的 go.mod 与目录里看
实际是什么**，两边对不上就红：

1. 仓里 go.mod 的 module 路径 == github.com/{org}/{repo}（模块改名了矩阵要知道）；
2. 矩阵登记的 importPath == 规则算出来的（matrix_paths 是唯一构造点）；
3. 矩阵登记的包**在仓里真实存在**（有 .go 文件的目录）；
4. 嵌套 module 的路径 == 它自己的 go.mod 里的 module 路径
   （guardx 拆出 guardx/audit、guardx/bashguard 之后，这条是新加的）。

## 边界

- 「仓里存在但矩阵没登记」的**幽灵包**由 verify_ghost_packages.py 守，本脚本不重复。
- 本地模式（--root）读工作区；联网模式（--org）读远端 main 分支。

用法:
    verify_import_paths.py --root /path/to/oagentkit
    verify_import_paths.py --org oagentkit
    verify_import_paths.py --selftest

退出码: 0 = 一致；1 = 有出入 / 判不了。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from matrix_paths import leaf  # noqa: E402
import repo_meta  # noqa: E402

DEFAULT_MATRIX = HERE.parent / "modules.json"
DEFAULT_VERSIONS = HERE.parent / "versions.json"


# 入口冒烟声明（通用守卫 scripts/verify_cli_smoke.py 会真跑一次）
# ⚠️ 这组参数必须**无副作用**、且能让脚本**真正走完入口**（不能只让 argparse 早退）。
SMOKE_ARGS = []

def local_repo_facts(root: str, repo: str) -> dict | None:
    """本地取某仓的事实：module 路径 / 包目录 / 嵌套 module 路径。取不到返回 None。

    pkg_dirs 收集**全相对路径**（如 `notifyx`、`notifyx/hook`）——合法嵌套包
    （runtime/notifyx/hook，import 路径 github.com/oagentkit/runtime/notifyx/hook）
    用「末段=顶层目录」的 leaf 规则会误报「登记了但仓里没有」。
    """
    base = Path(root) / repo
    if not base.is_dir():
        return None
    gomod = base / "go.mod"
    module_path = repo_meta.module_path_from_gomod(
        gomod.read_text(encoding="utf-8")) if gomod.is_file() else None
    pkg_dirs = set()
    nested = {}
    for cur, _dirs, files in os.walk(base):
        _dirs[:] = [d for d in _dirs if not d.startswith((".", "_"))]
        rel = os.path.relpath(cur, base)
        if any(f.endswith(".go") for f in files):
            pkg_dirs.add(repo if rel == "." else rel)
        gomod_sub = Path(cur) / "go.mod"
        if gomod_sub.is_file() and rel != ".":
            nested[rel] = repo_meta.module_path_from_gomod(
                gomod_sub.read_text(encoding="utf-8"))
    return {"module_path": module_path, "pkg_dirs": pkg_dirs, "nested": nested}


def remote_repo_facts(org: str, repo: str) -> dict | None:
    """联网取某仓的事实。取不到返回 None（判不了）。"""
    gomod = repo_meta.fetch_file(org, repo, "go.mod")
    paths = repo_meta.fetch_tree_paths(org, repo)
    if gomod is None or paths is None:
        return None
    module_path = repo_meta.module_path_from_gomod(gomod)
    # package_dirs 把仓根记成 "."，这里换回仓名（包名末段 == 仓名时包落 module 根）；
    # 再补 .go 文件的**全目录相对路径**（合法嵌套包登记形态，见 local_repo_facts）。
    pkg_dirs = {repo if d == "." else d for d in repo_meta.package_dirs(paths)}
    for p in paths:
        if p.endswith(".go") and "/" in p:
            pkg_dirs.add(p.rsplit("/", 1)[0])
    nested = {}
    for p in paths:
        parts = p.split("/")
        if len(parts) == 2 and parts[1] == "go.mod":
            text = repo_meta.fetch_file(org, repo, p)
            nested[parts[0]] = repo_meta.module_path_from_gomod(text) if text else None
    return {"module_path": module_path, "pkg_dirs": pkg_dirs, "nested": nested}


def check_repo(org: str, repo: str, packages: list[dict], facts: dict,
               nested_decl: list[dict]) -> list[str]:
    """→ 问题描述列表（空 = 一致）"""
    problems: list[str] = []
    expected_module = f"github.com/{org}/{repo}"

    if facts["module_path"] is None:
        problems.append(f"{repo}: 取不到 go.mod 的 module 路径（判不了）")
    elif facts["module_path"] != expected_module:
        problems.append(f"{repo}: go.mod 的 module 路径是 {facts['module_path']}，"
                        f"矩阵期望 {expected_module}（模块改名了矩阵要知道）")

    for p in packages:
        pkg = p["pkg"]
        recorded = p.get("importPath")
        # 期望路径由**事实**推（仓里真实的包目录 + module 路径），**不拿
        # new_import_path 比自己**——同源自绿是 #287 的判据盲区：规则写错时
        # 判据跟着一起错、永远绿。双形态解析：
        #   - 整段相对路径存在 ⇒ 真实嵌套子目录（notifyx/hook 保留中间层）；
        #   - 否则按 leaf（旧单仓中间层在拆分时被丢弃：knowledge/rag → 顶层 rag）。
        if pkg in facts["pkg_dirs"]:
            dir_rel = pkg
        elif leaf(pkg) in facts["pkg_dirs"]:
            dir_rel = leaf(pkg)
        else:
            dir_rel = None
            problems.append(f"{repo}/{pkg}: 矩阵登记了这个包，仓里却没有对应的 .go 目录")
        if dir_rel is not None and recorded is not None:
            module = facts["module_path"] or expected_module
            expected = module if dir_rel == repo else f"{module}/{dir_rel}"
            if recorded != expected:
                problems.append(f"{repo}/{pkg}: 矩阵登记的 importPath 是 {recorded}，"
                                f"按仓里真实目录应是 {expected}")
        # 由嵌套 module 提供的包：路径必须落在那个 module 上
        # （嵌套 module 路径与它自己 go.mod 是否一致，在下面的 nested 循环里统一查，
        #   这里再查一遍就是同一条问题报两次）
        owner = p.get("module")
        if owner and not any(n["module"] == owner for n in nested_decl):
            problems.append(f"{repo}/{pkg}: 声明由 {owner} 提供，但 nestedModules 里没有它")

    # 嵌套 module 自身的路径也要对
    for n in nested_decl:
        real = facts["nested"].get(n["path"])
        if real is None:
            problems.append(f"{repo}: 声明了嵌套 module {n['module']}，"
                            f"但仓里 {n['path']}/go.mod 不存在")
        elif real != n["module"]:
            problems.append(f"{repo}: 嵌套 module 路径是 {real}，矩阵登记 {n['module']}")

    return problems


def main() -> int:
    ap = argparse.ArgumentParser(description="import 路径与各仓真实状态的对账门禁")
    ap.add_argument("--matrix", default=str(DEFAULT_MATRIX))
    ap.add_argument("--versions", default=str(DEFAULT_VERSIONS))
    ap.add_argument("--root", help="各仓本地目录的父目录")
    ap.add_argument("--org", help="联网读各仓 go.mod 与目录树")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        return selftest()

    if not args.root and not args.org:
        print("❌ 必须给 --root 或 --org")
        return 1

    matrix = json.loads(Path(args.matrix).read_text(encoding="utf-8"))
    versions = json.loads(Path(args.versions).read_text(encoding="utf-8"))
    org = args.org or matrix.get("defaultOrg")

    by_repo = {m["repo"]: m for m in versions.get("modules", [])}

    problems: list[str] = []
    checked = 0
    for m in matrix["modules"]:
        repo = m["repo"]
        # per-repo org：modules.json 的 org 字段覆盖命令行 --org（仓不在矩阵
        # org 时用，如 goagent-kernel 回迁 yi-nology 后——2026-11-26）。
        repo_org = m.get("org") or org
        facts = local_repo_facts(args.root, repo) if args.root else remote_repo_facts(repo_org, repo)
        if facts is None:
            problems.append(f"{repo}: 取不到仓的真实状态（判不了，不能当成「一致」）")
            continue
        checked += 1
        recorded = by_repo.get(repo, {}).get("packages", [])
        problems.extend(check_repo(repo_org, repo, recorded, facts, m.get("nestedModules", [])))

    if checked == 0:
        print("❌ 一个仓都没检查到（拒绝判定）")
        return 1

    if problems:
        print(f"❌ import 路径对账失败：{len(problems)} 处\n")
        for p in problems:
            print(f"  - {p}")
        print("\n修法：矩阵与仓里的真实状态对不上时，先定哪边是真相（多半是仓里改了"
              "模块路径/拆了包），再改 modules.json 并重跑 gen_versions.py。")
        return 1

    print(f"✅ import 路径与 {checked} 个仓的真实 go.mod / 包目录一致")
    return 0


# ---------------------------------------------------------------- 自测

def selftest() -> int:
    fails = []

    def check(name: str, got, want) -> None:
        if got != want:
            fails.append(f"{name}: 期望 {want!r}，实得 {got!r}")

    org = "oagentkit"
    facts = {
        "module_path": "github.com/oagentkit/llm",
        "pkg_dirs": {"llm", "wrap", "llmtest"},
        "nested": {},
    }
    pkgs = [
        {"pkg": "llm", "importPath": "github.com/oagentkit/llm"},
        {"pkg": "wrap", "importPath": "github.com/oagentkit/llm/wrap"},
    ]
    check("一致无问题", check_repo(org, "llm", pkgs, facts, []), [])

    # 负向：登记的 importPath 是旧路径
    stale = check_repo(org, "llm", [{"pkg": "llm", "importPath": "github.com/oagentkit/llm/llm"}],
                       facts, [])
    check("旧路径被抓到", len(stale), 1)

    # 负向：登记了仓里没有的包
    ghost = check_repo(org, "llm", [{"pkg": "nope", "importPath": "github.com/oagentkit/llm/nope"}],
                       facts, [])
    check("幽灵包被抓到", len(ghost), 1)

    # 负向：go.mod 的 module 路径与矩阵不符
    wrong = check_repo(org, "llm", pkgs,
                       dict(facts, module_path="git.enjoye.top/enjoydream/agentkit/llm"), [])
    check("模块路径改名被抓到",
          any("go.mod 的 module 路径" in x for x in wrong), True)

    # 负向：取不到 go.mod
    check("判不了即红", len(check_repo(org, "llm", pkgs, dict(facts, module_path=None), [])), 1)

    # 嵌套 module：路径对得上 / 对不上
    nf = {"module_path": "github.com/oagentkit/guardx",
          "pkg_dirs": {"fence", "logredact", "audit", "bashguard"},
          "nested": {"audit": "github.com/oagentkit/guardx/audit",
                     "bashguard": "github.com/oagentkit/guardx/bashguard"}}
    decl = [{"path": "audit", "module": "github.com/oagentkit/guardx/audit"},
            {"path": "bashguard", "module": "github.com/oagentkit/guardx/bashguard"}]
    npkgs = [{"pkg": "fence", "importPath": "github.com/oagentkit/guardx/fence"},
             {"pkg": "audit", "importPath": "github.com/oagentkit/guardx/audit",
              "module": "github.com/oagentkit/guardx/audit"}]
    check("嵌套 module 一致", check_repo(org, "guardx", npkgs, nf, decl), [])
    bad_nested = check_repo(org, "guardx", npkgs,
                            dict(nf, nested=dict(nf["nested"], audit="github.com/oagentkit/audit")),
                            decl)
    check("嵌套 module 路径不符被抓到", len(bad_nested), 1)

    # #287：真实嵌套子目录包——期望路径由事实（整段相对目录）推，保留中间层
    rf = {"module_path": "github.com/oagentkit/runtime",
          "pkg_dirs": {"runtime", "notifyx", "notifyx/hook"}, "nested": {}}
    ok_nested = [{"pkg": "notifyx/hook",
                  "importPath": "github.com/oagentkit/runtime/notifyx/hook"}]
    check("嵌套子目录包一致", check_repo(org, "runtime", ok_nested, rf, []), [])
    bad_nested_pkg = [{"pkg": "notifyx/hook",
                       "importPath": "github.com/oagentkit/runtime/hook"}]
    check("嵌套子目录包被按 leaf 折叠被抓到",
          len(check_repo(org, "runtime", bad_nested_pkg, rf, [])), 1)
    # 旧单仓路径仍按 leaf 折叠（knowledge/rag → module 根）
    lf = {"module_path": "github.com/oagentkit/rag",
          "pkg_dirs": {"rag", "wiki", "wiki/fsstore"}, "nested": {}}
    check("旧路径按 leaf 折叠仍成立",
          check_repo(org, "rag", [{"pkg": "knowledge/rag",
                                   "importPath": "github.com/oagentkit/rag"}], lf, []), [])

    if fails:
        print("❌ verify_import_paths 自测失败：")
        for f in fails:
            print(f"   - {f}")
        return 1
    print("✅ verify_import_paths 自测通过（旧路径 / 幽灵包 / 模块改名 / 判不了 / 嵌套 module）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
