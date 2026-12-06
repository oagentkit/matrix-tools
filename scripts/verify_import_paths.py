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

def test_only_packages(matrix: dict) -> dict[str, set[str]]:
    """modules.json 的 testOnlyPackages 段 → {仓名: 测试专用目录相对路径集合}。

    这些目录是 Go 包（go list 列为包）但**不可被 import**（只有 _test.go ⇒
    编译器报「no non-test Go files in <dir>」）⇒ 不是库包，不该登记成
    带 importPath 的矩阵包（issue matrix-tools#300）。

    段缺失 ⇒ 空集合（fail-closed：豁免必须显式登记）。
    """
    out: dict[str, set[str]] = {}
    for entry in matrix.get("testOnlyPackages") or []:
        repo, path = entry.get("repo"), entry.get("path")
        if repo and path:
            out.setdefault(repo, set()).add(path)
    return out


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
    importable_dirs = set()
    nested = {}
    for cur, _dirs, files in os.walk(base):
        _dirs[:] = [d for d in _dirs if not d.startswith((".", "_"))]
        rel = os.path.relpath(cur, base)
        if any(f.endswith(".go") for f in files):
            pkg_dirs.add(repo if rel == "." else rel)
        # **可 import** 的包目录：至少一个非测试 .go 文件。只有 _test.go 的目录
        # 不能被 import（编译器报「no non-test Go files in <dir>」）。
        if any(f.endswith(".go") and not f.endswith("_test.go") for f in files):
            importable_dirs.add(repo if rel == "." else rel)
        gomod_sub = Path(cur) / "go.mod"
        # testdata/ 下的 go.mod 是**测试夹具**（实测 textx/gotyped/testdata/probe 的
        # module 是 example.com/probe），不是发布面的嵌套 module ⇒ 不算事实。
        if gomod_sub.is_file() and rel != "." and "testdata" not in rel.split(os.sep):
            nested[rel] = repo_meta.module_path_from_gomod(
                gomod_sub.read_text(encoding="utf-8"))
    return {"module_path": module_path, "pkg_dirs": pkg_dirs,
            "importable_dirs": importable_dirs, "nested": nested}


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
    # **可 import** 的包目录：至少一个非测试 .go 文件（只有 _test.go 的目录
    # 不能被 import——编译器报「no non-test Go files in <dir>」）。
    importable_dirs = set()
    for p in paths:
        if not p.endswith(".go") or p.endswith("_test.go"):
            continue
        rel = p.rsplit("/", 1)[0] if "/" in p else repo
        importable_dirs.add(rel)
    nested = {}
    for p in paths:
        parts = p.split("/")
        # 收**任意深度**的 go.mod（与 local_repo_facts 口径一致——否则本地能查出的
        # 深层嵌套 module，远端模式看不见，两种模式覆盖面就不一样了）；
        # testdata/ 下的 go.mod 是测试夹具，不是发布面（见 local_repo_facts）。
        if (len(parts) >= 2 and parts[-1] == "go.mod"
                and "testdata" not in parts[:-1]):
            rel = "/".join(parts[:-1])
            text = repo_meta.fetch_file(org, repo, p)
            nested[rel] = repo_meta.module_path_from_gomod(text) if text else None
    return {"module_path": module_path, "pkg_dirs": pkg_dirs,
            "importable_dirs": importable_dirs, "nested": nested}


def check_repo(org: str, repo: str, packages: list[dict], facts: dict,
               nested_decl: list[dict],
               test_only: set[str] | None = None) -> list[str]:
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
        # 登记进矩阵的包必须**可被 import**：至少有一个非测试 .go 文件。
        # 只有 _test.go 的目录不能被 import（编译器报「no non-test Go files
        # in <dir>」）⇒ 把它登记成包就等于发布一条机器照着 import 就编译
        # 失败的路径（issue matrix-tools#300：goagent-kernel/worker/faultmatrix
        # 16 个 .go 全是 _test.go、非测试 .go 为 0）。
        if dir_rel is not None and facts.get("importable_dirs") is not None:
            # 已声明的测试专用目录（modules.json testOnlyPackages 段）
            # ⇒ 本来就不是库包，不要求可 import
            if dir_rel in (test_only or set()):
                pass
            elif dir_rel not in facts["importable_dirs"]:
                problems.append(f"{repo}/{pkg}: 矩阵登记了这个包，但它不是**可 import** 的包"
                                f"（目录里没有非测试 .go 文件——只有 _test.go 的目录"
                                f"被 import 时编译器报 no non-test Go files）"
                                f"⇒ 这条 importPath 机器照着用会编译失败")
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

    # ⚠️ 反向也要判：**仓里真实存在的嵌套 module 必须被矩阵登记**
    # （issue matrix-tools#300）。上面那条只判「已登记的对不对」，
    # 判不到「该登记却没登记」——实测 goagent-runtime/bridge 有自己的 go.mod、
    # 却没进 nestedModules ⇒ bridge 三包拿不到 versions.json 的 module 字段、
    # 机器按**仓级版本**去取包必然失败（主仓 vX.Y.Z 的模块 zip 不含 bridge 目录）。
    # 事实取自各仓真实目录（本地磁盘 / 远端树），不复用生成器 ⇒ 与被测对象不同源。
    declared_paths = {n["path"] for n in nested_decl}
    for path in sorted(facts["nested"]):
        if path not in declared_paths:
            problems.append(f"{repo}: 仓里有嵌套 module {path}"
                            f"（{facts['nested'][path]}），但矩阵 nestedModules 没登记它"
                            "——它提供的包的版本线独立，矩阵必须登记，"
                            "否则机器按仓级版本取包会失败")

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
    tonly = test_only_packages(matrix)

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
        problems.extend(check_repo(repo_org, repo, recorded, facts,
                                      m.get("nestedModules", []),
                                      tonly.get(repo, set())))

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
        "importable_dirs": {"llm", "wrap", "llmtest"},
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
          "importable_dirs": {"fence", "logredact", "audit", "bashguard"},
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
          "pkg_dirs": {"runtime", "notifyx", "notifyx/hook"},
          "importable_dirs": {"runtime", "notifyx", "notifyx/hook"}, "nested": {}}
    ok_nested = [{"pkg": "notifyx/hook",
                  "importPath": "github.com/oagentkit/runtime/notifyx/hook"}]
    check("嵌套子目录包一致", check_repo(org, "runtime", ok_nested, rf, []), [])
    bad_nested_pkg = [{"pkg": "notifyx/hook",
                       "importPath": "github.com/oagentkit/runtime/hook"}]
    check("嵌套子目录包被按 leaf 折叠被抓到",
          len(check_repo(org, "runtime", bad_nested_pkg, rf, [])), 1)
    # 旧单仓路径仍按 leaf 折叠（knowledge/rag → module 根）
    lf = {"module_path": "github.com/oagentkit/rag",
          "pkg_dirs": {"rag", "wiki", "wiki/fsstore"},
          "importable_dirs": {"rag", "wiki", "wiki/fsstore"}, "nested": {}}
    check("旧路径按 leaf 折叠仍成立",
          check_repo(org, "rag", [{"pkg": "knowledge/rag",
                                   "importPath": "github.com/oagentkit/rag"}], lf, []), [])

    # #300：仓里有嵌套 module 但矩阵没登记 ⇒ 必须判红（反向覆盖）
    ur = {"module_path": "github.com/yi-nology/goagent-runtime",
          "pkg_dirs": {"goagent-runtime", "bridge", "bridge/llmchat"},
          "importable_dirs": {"goagent-runtime", "bridge/llmchat"},
          "nested": {"bridge": "github.com/yi-nology/goagent-runtime/bridge"}}
    ur_pkgs = [{"pkg": "bridge/llmchat",
                "importPath": "github.com/yi-nology/goagent-runtime/bridge/llmchat"}]
    unreg = check_repo("yi-nology", "goagent-runtime", ur_pkgs, ur, [])
    check("未登记的嵌套 module 被抓到",
          any("bridge" in x and "nestedModules" in x for x in unreg), True)
    # 已登记 ⇒ 不报
    ur_decl = [{"path": "bridge", "module": "github.com/yi-nology/goagent-runtime/bridge"}]
    check("已登记的嵌套 module 不报",
          check_repo("yi-nology", "goagent-runtime", ur_pkgs, ur, ur_decl), [])
    # 反证：把反向检查掐掉 ⇒ 结论必须变（否则这条判据没有牙齿）
    _orig_nested = facts["nested"]
    try:
        ur_no_nested = dict(ur, nested={})
        check("反证：仓里无嵌套 module 时不报",
              any("nestedModules" in x
                  for x in check_repo("yi-nology", "goagent-runtime", ur_pkgs,
                                     ur_no_nested, [])), False)
    finally:
        pass

    # #300：登记的包必须**可 import**——只有 _test.go 的目录不能被 import
    tf = {"module_path": "github.com/yi-nology/goagent-kernel",
          "pkg_dirs": {"goagent-kernel", "worker", "worker/faultmatrix",
                       "taskboard/boardtest"},
          "importable_dirs": {"goagent-kernel", "taskboard/boardtest"},
          "nested": {}}
    test_only = check_repo("yi-nology", "goagent-kernel",
                           [{"pkg": "worker/faultmatrix",
                             "importPath":
                             "github.com/yi-nology/goagent-kernel/worker/faultmatrix"}],
                           tf, [])
    check("只有 _test.go 的目录被登记时被抓到",
          any("no non-test Go files" in x for x in test_only), True)
    ok_importable = check_repo("yi-nology", "goagent-kernel",
                               [{"pkg": "taskboard/boardtest",
                                 "importPath":
                                 "github.com/yi-nology/goagent-kernel/taskboard/boardtest"}],
                               tf, [])
    check("可 import 的测试类包不报", ok_importable, [])
    # ⑩ 已声明的测试专用目录（modules.json testOnlyPackages 段）⇒ 不要求可 import
    declared_only = check_repo("yi-nology", "goagent-kernel",
                               [{"pkg": "worker/faultmatrix",
                                 "importPath":
                                 "github.com/yi-nology/goagent-kernel/worker/faultmatrix"}],
                               tf, [], {"worker/faultmatrix"})
    check("⑩ 已声明的测试专用目录不判不可 import", declared_only, [])
    # 反证：未声明 ⇒ 照报（豁免必须窄口、必须显式登记）
    undeclared_only = check_repo("yi-nology", "goagent-kernel",
                                 [{"pkg": "worker/faultmatrix",
                                   "importPath":
                                   "github.com/yi-nology/goagent-kernel/worker/faultmatrix"}],
                                 tf, [], set())
    check("⑩ 未声明的测试专用目录照报不可 import",
          any("no non-test Go files" in x for x in undeclared_only), True)
    # 反证：事实层缺 importable_dirs ⇒ 不判（判不了 ≠ 有问题，不许假红）
    no_ia = check_repo("yi-nology", "goagent-kernel",
                      [{"pkg": "worker/faultmatrix",
                        "importPath":
                        "github.com/yi-nology/goagent-kernel/worker/faultmatrix"}],
                      dict(tf, importable_dirs=None), [])
    check("事实层缺 importable_dirs 时不误报", no_ia, [])

    if fails:
        print("❌ verify_import_paths 自测失败：")
        for f in fails:
            print(f"   - {f}")
        return 1
    print("✅ verify_import_paths 自测通过（旧路径 / 幽灵包 / 模块改名 / 判不了 / 嵌套 module）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
