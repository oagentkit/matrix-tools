#!/usr/bin/env python3
"""幽灵包检测：仓里存在、但 modules.json 未登记的包。

背景（2026-10-18 实测）：
    `guardx/injectband` 提交时带了完整代码 + 测试 + README 段落，
    CI 也是绿的（`go test ./...` 自动覆盖新包），**唯独没进 modules.json**。

    后果不是「编译不过」，而是它变成了**矩阵外的存在**：
      - versions.json / llms.txt 的包清单里没有它 → 消费方根本看不到这个包
      - gen_docs.py 不会为它生成文档
      - 门禁的分层不变量、依赖闭包校验对它**完全失效**（它不在矩阵里）
    而这一切全绿 —— 这正是它危险的地方：CI 绿 ≠ 矩阵完整。

    `verify_split.py` 的第 1 项（覆盖度）本来管这事，但它要求 agentkit 单仓布局，
    跑不了「13 个独立仓 + 一份矩阵文件」的新形态。所以这里另起一个。

用法:
    verify_ghost_packages.py --root <各仓父目录> --matrix modules.json
    verify_ghost_packages.py --root ... --verbose
    verify_ghost_packages.py --selftest

判定：**按路径**比对仓内含 *.go 的包目录 vs modules.json 登记的包，双向。

⚠️ 为什么必须按路径而不是按末段（2026-12-11 实测的四个绕过向量）：
    旧实现把登记路径**截末段**再比对，于是
      ① 仓里新增 `sub/core`（末段与已登记的 `core` 相同）→ **不报幽灵**；
      ② `x/core` 与 `y/core` 同时存在、只登记 `core` → **两个都不报**；
      ③ 新增名为 `api`/`config` 的包（旧 SKIP 名单按路径段豁免）→ **不报**；
      ④ 登记了 `core`、仓里只有 `sub/core` → **不报「登记了但仓里没有」**。
    四条都是**同一个根因**：末段比对把「目录」降维成了「字符串」，
    于是路径前缀、重复叶子名、名单吞包全部绕过。
    现在改成：登记包先**解析**成它应当落在的仓内相对路径，再做集合差。

路径解析规则（与 matrix_paths 的 import 路径规则**同源不同码**——本脚本不 import
它，见「为什么不共享」）：
      · modules.json 的 `nestedPackageDirs` 登记的 → 就在那个嵌套目录里
        （runtime/notifyx/hook、rag/wiki/fsstore、tools/acpx/codexparse）；
      · 登记路径末段 == 仓名 → 落 **module 根**（llm / rag / toolname 的形态）；
      · 其余（旧单仓形态 `knowledge/rag`、`worker/pglease`、`llm/port`）→
        落在**仓根一级**、目录名 = 末段（拆分时中间层目录被丢掉）。
    两个登记包解析到同一目录 ⇒ **登记歧义**，判红（否则「两个名字抢一个目录」，
    比对时互相顶掉，等于凭空多出一个不被登记的目录）。

⚠️ 为什么不 import matrix_paths 的规则函数：
    判定层之间共享**判定**函数 = 共同盲区（本仓 AGENTS.md 硬规则）。本脚本的
    解析规则是**判定**（判定某目录是不是幽灵包），matrix_paths 的
    new_import_path 是**路径构造规则**——两者语义相近但用途不同，共享会让
    「路径规则改了一处」直接变成「幽灵包判定跟着变」，而没人看见那次改动。
    代价是规则要**手工保持一致**：本脚本的 --selftest 里有针对真实形态的
    样本（ROOT 收口 / 嵌套目录 / 旧单仓形态），改 matrix_paths 时必须一起改这里。

**兼容壳暂缓**（2026-11-10，issue matrix-tools#198）：modules.json **`compatShells`
段登记的兼容壳路径**（如 `toolgate/invoke`）**暂缓判幽灵**——它是待删的
Deprecated 转发壳，不是忘了登记（给它登记进 `packages` 等于把「该删的壳」
洗白成正式包，方向正好相反）。豁免**数据驱动**：哪条路径暂缓、什么时候失效，
全部读 `compatShells` 登记，不在本脚本里写死仓名。与 toolgate#93 的联动：

  · `compatShells` 段是 toolgate#93 建立的**机器可读兼容壳登记**
    （`{repo, path, module, until, removedIn}`）——migration.md 的兼容壳列
    同步指向它（「机器可读登记见 modules.json 的 compatShells 段」）。
  · 首条登记 `toolgate/invoke`（until v0.16.0 / removedIn v0.17.0）：
    壳随 toolgate v0.17.0 删除（toolgate#94）⇒ 壳目录消失 ⇒ 本豁免对该条
    **自然熄灭**（没有目录就没有幽灵可暂缓），无需任何人来摘豁免。
  · 「兼容期已过（版本号 > until）而壳还在」的**到期即删**判定是 #93 的
    另一条门禁（消费 compatShells 的 until / removedIn），不在本脚本越权——
    本门禁只回答「这个目录是不是忘了登记」。
  · `compatShells` 段不存在 / 为空 ⇒ 零豁免（fail-closed）。
  · 豁免按**路径**生效（不是整仓）：同仓其它未登记目录照报。

退出码: 0 = 一致；1 = 有幽灵包或缺包。

⚠️ **口径必须与 CONTRIBUTING 一致**：`go list ./...` 的每个包都登记在 modules.json。
   `go list ./...` 会把三种形态都算成包，而它们全都**编译/测试全绿**：
     ① 仓根的直接子目录         （旧实现能看见）
     ② 嵌套包 repo/foo/bar      （旧实现看不见）
     ③ 测试专用目录（只有 _test.go）（旧实现看不见）
   实测（2026-10-22）：旧实现漏掉 ②③，两种形态 `go build ./... && go test ./...`
   都绿，即「幽灵包存在于 CI 完全看不见」——这正是本守卫要防的东西。
   所以这里按 `go list ./...` 的口径取数：递归 + 任何 .go 文件（含 _test.go）。

⚠️ **SKIP 名单只收结构标记**（2026-12-11 修正）：
   旧名单把 `api`/`config`/`web`/`tools`/`gen`/`proto`/`docs` 等
   **普通词**也当豁免理由，于是「仓根新增一个叫 api 的包」守卫完全看不见
   （绕过 ③）。现在只保留 Go 生态的结构标记（cmd / internal / testdata /
   vendor / third_party / node_modules）——它们的名字本身就是「这里不是库包」
   的约定。普通词不再是豁免理由：真出现时按「登记进 packages / 显式登记进
   testOnlyPackages 段 / 把目录移走」三选一处理（fail-closed）。
   ⚠️ SKIP 只对**含 .go 的目录**有意义（不含 .go 的目录根本不是包）。
"""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path

# 仓根（module 根）标记：登记包落在这里时，实际目录就是仓根本身。
ROOT = "<root>"

# 结构性豁免（任意层级生效）：这些目录名在 Go 生态里是**结构标记**，
# 其子树不是可 import 的库包——vendor 不进 go list、go tool 忽略 testdata、
# internal 不可被外部 import、cmd/ 装的是 main 包。
# ⚠️ **只放结构标记**，不放「也可能只是普通包名」的词（见模块 docstring）。
SKIP = {
    "cmd", "internal", "testdata", "vendor", "third_party", "node_modules",
}


# 入口冒烟声明（通用守卫 scripts/verify_cli_smoke.py 会真跑一次）
# ⚠️ 这组参数必须**无副作用**、且能让脚本**真正走完入口**（不能只让 argparse 早退）。
SMOKE_ARGS = []

def has_go(dirpath: Path) -> bool:
    """目录是否是一个 Go 包。

    口径对齐 `go list ./...`：**任何** .go 文件都算，包括只有 _test.go 的
    测试专用目录（go list 把它列为包，go test 也会跑它）。
    旧实现排除 _test.go，于是这类目录对门禁完全不可见。
    """
    try:
        return any(f.suffix == ".go" for f in dirpath.iterdir() if f.is_file())
    except OSError:
        return False


def skip_dir(name: str) -> bool:
    """该目录名是否应当整棵跳过（SKIP 名单 / 隐藏目录 / 下划线开头）。"""
    return name in SKIP or name.startswith((".", "_"))


def actual_packages(repo_dir: Path) -> set[str]:
    """仓内所有包目录的**相对路径**（相对仓根，posix 分隔；仓根用 ROOT 标记）。

    - 仓根本身就可能是包 —— 路径规则在「包名末段==仓名」时要求包落 module 根
      （llm / rag / toolname 三个仓）。只扫子目录会把它们误报成「登记了但仓里没有」。
    - 递归查找：嵌套包（repo/foo/bar）也是包（`go list ./...` 认它）。
    - SKIP 名单按**路径段**豁免：`cmd/`、`internal/` 整棵不算库包。
    """
    out: set[str] = set()
    if has_go(repo_dir):
        out.add(ROOT)
    for p in repo_dir.rglob("*"):
        if not p.is_dir():
            continue
        rel = p.relative_to(repo_dir).as_posix()
        if any(skip_dir(seg) for seg in rel.split("/")):
            continue
        if has_go(p):
            out.add(rel)
    return out


def declared_packages(matrix: Path) -> dict[str, list[str]]:
    """modules.json → {仓名: 登记的包路径列表（原样，保留目录层级）}。

    ⚠️ **不再截末段**：末段比对是四个绕过向量的共同根因（见模块 docstring）。
    """
    data = json.loads(matrix.read_text(encoding="utf-8"))
    return {m["repo"]: list(m.get("packages") or []) for m in data["modules"]}


def nested_dirs(matrix: Path) -> dict[str, set[str]]:
    """modules.json 的 nestedPackageDirs 段 → {仓名: 真实嵌套子目录包路径集合}。

    这三个（runtime/notifyx/hook、rag/wiki/fsstore、tools/acpx/codexparse）
    是全矩阵**仅有的**嵌套包目录——它们的中间层是路径的一部分，不丢。
    段缺失 ⇒ 空集合（fail-closed：嵌套目录必须显式登记）。
    """
    data = json.loads(matrix.read_text(encoding="utf-8"))
    out: dict[str, set[str]] = {}
    for m in data["modules"]:
        nd = set(m.get("nestedPackageDirs") or ())
        if nd:
            out[m["repo"]] = nd
    return out


def resolve_declared(repo: str, pkg: str, nested: set[str]) -> str:
    """登记包 → 它在仓里**应当落在**的相对路径。

      · nestedPackageDirs 登记的 → 就在那个嵌套目录里；
      · 末段 == 仓名 → 落 module 根（ROOT）；
      · 其余（旧单仓形态 knowledge/rag、worker/pglease、llm/port）→ 落在
        **仓根一级**、目录名 = 末段（拆分时中间层目录被丢掉）。
    """
    if pkg in nested:
        return pkg
    leaf = pkg.rsplit("/", 1)[-1]
    if leaf == repo:
        return ROOT
    return leaf


def compat_shells(matrix: Path) -> dict[str, set[str]]:
    """modules.json 的 compatShells 段 → {仓名: 兼容壳包相对路径集合}。

    compatShells 是 toolgate#93 建立的机器可读兼容壳登记（`{repo, path, module,
    until, removedIn}`）。本门禁只消费 `repo` + `path`——「这条路径是**有意**
    保留的转发壳，不是忘了登记」；until / removedIn 的「到期即删」判定属于
    #93 的另一条门禁，这里不越权。

    判据（窄口）：逐条取登记项，**没有** compatShells 段 ⇒ 空集合
    （fail-closed：豁免的最危险失效形态是「一直豁免、从没核对过」）。
    豁免自熄：壳真被删掉后目录消失 ⇒ 没有幽灵可暂缓 ⇒ 登记条目自然失效，
    不需要任何人来摘豁免。

    路径归一：登记里可能写成 `invoke` 或 `toolgate/invoke`（仓名前缀），
    两种都归一到**仓内相对路径**再比对。
    """
    out: dict[str, set[str]] = {}
    data = json.loads(matrix.read_text(encoding="utf-8"))
    for entry in data.get("compatShells") or []:
        repo, path = entry.get("repo"), entry.get("path")
        if repo and path:
            out.setdefault(repo, set()).add(_normalize_exempt(repo, path))
    return out


def test_only_packages(matrix: Path) -> dict[str, set[str]]:
    """modules.json 的 testOnlyPackages 段 → {仓名: 测试专用目录相对路径集合}。

    这些目录**是** Go 包（go list 列为包、go test 会跑它们），但**不可被
    import**——只有 _test.go，编译器报「no non-test Go files in <dir>」。
    它们不是库包：登记进矩阵会发布一条机器照着 import 就编译失败的路径；
    不登记 ⇒ 本门禁会把它报成幽灵包（它确实在仓里、确实不在 packages 里）。

    ⇒ 显式声明段是两条同时成立的唯一形态：「矩阵登记的包必须可 import」
    +「仓里的测试目录仍要被人看见」。段缺失 ⇒ 零豁免（fail-closed）。
    """
    out: dict[str, set[str]] = {}
    data = json.loads(matrix.read_text(encoding="utf-8"))
    for entry in data.get("testOnlyPackages") or []:
        repo, path = entry.get("repo"), entry.get("path")
        if repo and path:
            out.setdefault(repo, set()).add(_normalize_exempt(repo, path))
    return out


def _normalize_exempt(repo: str, path: str) -> str:
    """豁免路径归一：去掉仓名前缀（toolgate/invoke → invoke）。"""
    p = path.strip("/")
    prefix = repo + "/"
    if p.startswith(prefix):
        p = p[len(prefix):]
    return p


def judge(base: Path, declared: dict[str, list[str]],
          defer: dict[str, set[str]] | None = None,
          test_only: dict[str, set[str]] | None = None,
          nested: dict[str, set[str]] | None = None
          ) -> tuple[list[str], dict[str, list[str]], dict[str, list[str]],
                     dict[str, list[str]], int, list[str],
                     dict[str, list[str]], dict[str, list[str]]]:
    """判定本体。

    返回 (不一致的仓, 幽灵包, 缺失包, 兼容壳暂缓, 实际检查到的仓数,
    跳过的仓, 测试专用目录暂缓, 登记歧义)。

    `defer` 是 compat_shells() 的产物：{仓名: 暂缓判幽灵的包相对路径}
    （来源：modules.json 的 compatShells 段，toolgate#93 建立的机器可读登记）。
    暂缓不等于放过——暂缓的路径单独返回、由调用方显式打印（豁免必须可见，
    「安静地跳过」会让豁免名单变成没人核对的黑洞）。

    `nested` 是 nested_dirs() 的产物：{仓名: 真实嵌套包目录}。
    判定登记包落在哪，只用这一份登记 + 仓名，不猜路径形状。

    抽成独立函数是为了能离线自测——判据必须能对着**故意造坏**的样本跑。
    """
    defer = defer or {}
    test_only = test_only or {}
    nested = nested or {}
    bad: list[str] = []
    ghosts: dict[str, list[str]] = {}
    missings: dict[str, list[str]] = {}
    deferred: dict[str, list[str]] = {}
    testonly_deferred: dict[str, list[str]] = {}
    ambiguous: dict[str, list[str]] = {}
    checked = 0
    skipped: list[str] = []
    for repo, pkgs in sorted(declared.items()):
        d = base / repo
        if not d.is_dir():
            skipped.append(repo)
            continue
        checked += 1
        actual = actual_packages(d)
        nd = nested.get(repo, set())
        # 登记包 → 应当落地的相对路径；两个登记包撞同一目录 = 登记歧义。
        resolved: dict[str, list[str]] = {}
        for pkg in pkgs:
            resolved.setdefault(resolve_declared(repo, pkg, nd), []).append(pkg)
        amb = {path: sorted(v) for path, v in resolved.items() if len(v) > 1}
        covered = set(resolved)
        # 兼容壳暂缓按**完整相对路径**匹配（窄口：不是整仓豁免——
        # 同仓其它未登记目录照报，壳路径多出来一层也不算）
        shells = defer.get(repo, set())
        # 测试专用目录（testOnlyPackages 段登记）：不是库包，不算幽灵；
        # 但**可见**——单独列出，不静默跳过（两类暂缓分开报，标签要说准）。
        tonly = test_only.get(repo, set())
        raw_ghost = sorted(rel for rel in actual if rel not in covered)
        held = sorted(rel for rel in raw_ghost if rel in shells)
        tonly_held = sorted(rel for rel in raw_ghost
                            if rel in tonly and rel not in shells)
        ghost = sorted(rel for rel in raw_ghost
                       if rel not in shells and rel not in tonly)
        # 缺包：登记包解析出来的路径在仓里不存在（报**登记名**，不是路径）
        missing = sorted(pkg for path, v in resolved.items() if path not in actual
                         for pkg in v)
        if held:
            deferred[repo] = held
        if tonly_held:
            testonly_deferred[repo] = tonly_held
        if amb:
            ambiguous[repo] = [f"{path} ← {'/'.join(v)}"
                                for path, v in sorted(amb.items())]
        if ghost or missing or amb:
            bad.append(repo)
            if ghost:
                ghosts[repo] = ghost
            if missing:
                missings[repo] = missing
    return (bad, ghosts, missings, deferred, checked, skipped,
            testonly_deferred, ambiguous)


def selftest() -> int:
    """反证自测：拿**故意造坏**的被检对象跑一遍，要求它报出来。

    「跑通即绿」的自测是摆设——它证明不了门禁能抓住它要防的东西
    （matrix-tools/AGENTS.md 硬规则 2）。所以样本必须覆盖：

      ① 幽灵包（仓里有、矩阵没登记）      → 必须报出
      ② 嵌套幽灵包（repo/foo/bar）        → 必须报出（旧实现漏）
      ③ 测试专用包（只有 _test.go）        → 必须报出（旧实现漏）
      ④ 登记了但仓里没有                   → 必须报出
      ⑤ 一个仓都没查到                     → 必须判红（不得「全部跳过显示全绿」）
      ⑥ 全合规                            → 必须不报
      ⑦ SKIP 名单里的目录（cmd/…）         → 必须**不**报（不得误报）
      ⑧ 兼容壳（modules.json compatShells 段登记）→ 暂缓不报（toolgate/invoke 形态）
      ⑨ 兼容壳豁免必须窄：同仓其它幽灵     → 仍必报；未登记的路径 → 不豁免；
         compatShells 段缺失 ⇒ 零豁免（fail-closed）
      ⑩ 测试专用目录（testOnlyPackages 段登记）→ 不判幽灵、未登记 ⇒ 照报
      ⑪ 路径前缀绕过：仓里有 sub/core、登记 core → 必须报幽灵（旧实现漏）
      ⑫ 同叶子名多目录：x/core 与 y/core、只登记 core → 两个都报 + 报缺包
      ⑬ SKIP 名单吞包：仓根新增 api / config → 必须报幽灵（旧实现漏）
      ⑭ 登记了 core、仓里只有 sub/core → 必须报「登记了但仓里没有」
      ⑮ 大小写差异（NewPkg vs 登记 newpkg）→ 必须报幽灵 + 报缺包
      ⑯ 登记歧义（两个登记包解析到同一目录）→ 必须判红
    """
    fails: list[str] = []

    def check(name: str, got, want) -> None:
        if got != want:
            fails.append(f"{name}: 期望 {want!r}，实得 {got!r}")

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        matrix = base / "modules.json"
        # ⑧ compatShells 登记（toolgate/invoke 形态的镜像）：delta 仓除合规包外
        #    只有一个壳目录；alpha 仓的 shell 同样登记，但同仓还有**未登记**的
        #    realexghost 与 noshell（⑨ 窄口反证）
        matrix.write_text(json.dumps({"modules": [
            {"repo": "alpha", "packages": ["alpha", "alpha/core"], "tier": 0},
            {"repo": "beta", "packages": ["beta/core"], "tier": 0},
        ], "compatShells": [
            {"repo": "alpha", "path": "shell",
             "module": "github.com/oagentkit/alpha/shell",
             "until": "v0.2.0", "removedIn": "v0.3.0"},
            {"repo": "delta", "path": "shell",
             "module": "github.com/oagentkit/delta/shell",
             "until": "v0.2.0", "removedIn": "v0.3.0"},
        ]}, ensure_ascii=False), encoding="utf-8")

        def mk(repo: str, rel: str, body: str = "package p\n", fname: str = "p.go"):
            d = base / repo / rel
            d.mkdir(parents=True, exist_ok=True)
            (d / fname).write_text(body, encoding="utf-8")
            return d

        # alpha：仓根 + 合规包 + 两个未登记幽灵 + 一个已登记兼容壳
        mk("alpha", ".", "package alpha\n", "a.go")
        mk("alpha", "core")
        mk("alpha", "shell")
        mk("alpha", "realexghost")
        mk("alpha", "noshell")
        # beta：合规包 + 四种异常
        mk("beta", "core")
        mk("beta", "ghostplain")                              # ① 普通幽灵包
        mk("beta", "ghostnest/sub", "package sub\n", "s.go")   # ② 嵌套幽灵包
        mk("beta", "ghosttest", "package ghosttest\n", "t_test.go")  # ③ 测试专用包
        # ⑦ SKIP 名单里的目录：有 .go 但不是库包，不得误报
        mk("beta", "cmd/tool", "package main\n", "m.go")
        # ⑧ delta：合规包 + 只有壳（toolgate/invoke 形态：壳在、矩阵 packages 没它）
        mk("delta", "core")
        mk("delta", "shell")
        # ④ 登记了但仓里没有：给 matrix 加一个仓（gamma），但仓目录不存在
        matrix.write_text(json.dumps({"modules": [
            {"repo": "alpha", "packages": ["alpha", "alpha/core"], "tier": 0},
            {"repo": "beta", "packages": ["beta/core"], "tier": 0},
            {"repo": "delta", "packages": ["delta/core"], "tier": 0},
            {"repo": "gamma", "packages": ["gamma/core"], "tier": 0},
        ], "compatShells": [
            {"repo": "alpha", "path": "shell",
             "module": "github.com/oagentkit/alpha/shell",
             "until": "v0.2.0", "removedIn": "v0.3.0"},
            {"repo": "delta", "path": "shell",
             "module": "github.com/oagentkit/delta/shell",
             "until": "v0.2.0", "removedIn": "v0.3.0"},
        ]}, ensure_ascii=False), encoding="utf-8")

        # ⑧ 解析层：登记项逐条进豁免；段缺失 ⇒ 零豁免（fail-closed）
        shells = compat_shells(matrix)
        check("⑧ compatShells 登记项被解析", shells.get("alpha"), {"shell"})
        check("⑧ 第二条登记被解析", shells.get("delta"), {"shell"})
        check("⑧ 未登记的路径不在豁免里",
              "noshell" in shells.get("alpha", set()), False)
        nomatrix = base / "empty-matrix.json"
        nomatrix.write_text(json.dumps({"modules": []}), encoding="utf-8")
        check("⑧ 无 compatShells 段 ⇒ 零豁免（fail-closed）", compat_shells(nomatrix), {})

        declared = declared_packages(matrix)
        defer = compat_shells(matrix)
        (bad, ghosts, missings, held, checked, skipped, _, _) = judge(
            base, declared, defer)

        # ① 普通幽灵包
        check("① 普通幽灵包被报出", "ghostplain" in ghosts.get("beta", []), True)
        # ② 嵌套幽灵包（旧实现漏）
        check("② 嵌套幽灵包被报出", "ghostnest/sub" in ghosts.get("beta", []), True)
        # ③ 测试专用包（旧实现漏）
        check("③ 测试专用包被报出", "ghosttest" in ghosts.get("beta", []), True)
        # ④ 登记了但仓里没有 → gamma 目录不存在 ⇒ 跳过，不算 missing
        check("④ 仓不存在的仓被跳过", "gamma" in skipped, True)
        check("④ 仓不存在的仓不算缺失", "gamma" in missings, False)
        # ⑦ SKIP 名单不得误报
        check("⑦ cmd/ 目录不误报", "cmd/tool" in ghosts.get("beta", []), False)
        check("⑦ cmd/ 目录不计入缺失", "cmd" in missings.get("beta", []), False)
        # ⑧ 兼容壳暂缓：不进幽灵名单，单独可见；只有壳的仓不判不一致（toolgate 形态）
        check("⑧ 兼容壳不判幽灵", "shell" in ghosts.get("delta", []), False)
        check("⑧ 兼容壳暂缓单独可见", held.get("delta"), ["shell"])
        check("⑧ 只有合规包 + 壳的仓不判不一致", "delta" in bad, False)
        # ⑨ 豁免必须窄：同仓未登记的幽灵照报，仓仍判不一致
        check("⑨ 同仓未登记的幽灵仍报出", "realexghost" in ghosts.get("alpha", []), True)
        check("⑨ 同仓另一个未登记路径也报出", "noshell" in ghosts.get("alpha", []), True)
        check("⑨ 同仓未登记的幽灵使仓判不一致", "alpha" in bad, True)
        # ⑥ 豁免不扩散：暂缓只落在登记的两仓；不一致名单恰好 alpha+beta
        check("⑥ 暂缓清单恰好两仓", sorted(held), ["alpha", "delta"])
        check("⑥ 不一致名单恰好 alpha+beta", sorted(bad), ["alpha", "beta"])

        # ⑨ fail-closed：defer 为空（compatShells 段被删）⇒ 兼容壳立刻变回真幽灵
        (bad_nc, ghosts_nc, _, held_nc, _, _, _, _) = judge(base, declared, {})
        check("⑨ 无豁免时兼容壳报幽灵", "shell" in ghosts_nc.get("delta", []), True)
        check("⑨ 无豁免时暂缓清单为空", held_nc, {})

        # ④ 反向样本：把 beta/core 删掉 ⇒ 「登记了但仓里没有」必须报出
        (base / "beta" / "core" / "p.go").unlink()
        (base / "beta" / "core").rmdir()
        bad2, _, missings2, _, _, _, _, _ = judge(base, declared, defer)
        check("④ 登记了但仓里没有 → 报出", "beta/core" in missings2.get("beta", []), True)
        check("④ 该仓判为不一致", "beta" in bad2, True)
        # 复原（后面的样本要它存在）
        mk("beta", "core")

        # ⑩ 测试专用目录（testOnlyPackages 段登记）：不是库包 ⇒ 不算幽灵；
        #    未登记 ⇒ 照报（fail-closed：豁免必须窄口、必须显式）
        mk("delta", "onlytest", "package onlytest\n", "t_test.go")
        matrix.write_text(json.dumps({"modules": [
            {"repo": "alpha", "packages": ["alpha", "alpha/core"], "tier": 0},
            {"repo": "beta", "packages": ["beta/core"], "tier": 0},
            {"repo": "delta", "packages": ["delta/core"], "tier": 0},
            {"repo": "gamma", "packages": ["gamma/core"], "tier": 0},
        ], "compatShells": [
            {"repo": "alpha", "path": "shell",
             "module": "github.com/oagentkit/alpha/shell",
             "until": "v0.2.0", "removedIn": "v0.3.0"},
            {"repo": "delta", "path": "shell",
             "module": "github.com/oagentkit/delta/shell",
             "until": "v0.2.0", "removedIn": "v0.3.0"},
        ], "testOnlyPackages": [
            {"repo": "delta", "path": "onlytest",
             "module": "github.com/oagentkit/delta/onlytest",
             "reason": "只有 _test.go 的测试专用目录"},
        ]}, ensure_ascii=False), encoding="utf-8")
        tonly = test_only_packages(matrix)
        check("⑩ testOnlyPackages 登记项被解析", tonly.get("delta"), {"onlytest"})
        check("⑩ 无 testOnlyPackages 段 ⇒ 零豁免（fail-closed）",
              test_only_packages(nomatrix), {})
        declared10 = declared_packages(matrix)
        defer10 = compat_shells(matrix)
        (bad10, ghosts10, _, held10, _, _,
         tonly_held10, _) = judge(base, declared10, defer10, tonly)
        check("⑩ 已登记的测试专用目录不判幽灵",
              "onlytest" in ghosts10.get("delta", []), False)
        check("⑩ 已登记的测试专用目录不算兼容壳",
              sorted(held10.get("delta", [])), ["shell"])
        check("⑩ 已登记的测试专用目录单独可见",
              sorted(tonly_held10.get("delta", [])), ["onlytest"])
        # 未登记的测试专用目录 ⇒ 照报（豁免必须窄口）
        (bad10b, ghosts10b, _, _, _, _, _, _) = judge(base, declared10, defer10, {})
        check("⑩ 未登记的测试专用目录照报幽灵",
              "onlytest" in ghosts10b.get("delta", []), True)

        # ── ⑪⑬⑮⑯：2026-12-11 新增的四个绕过向量（末段比对的共同根因）──
        # 形态对照（真实形态）：
        #   epsilon/core 已登记 + epsilon/sub/core 未登记 → sub/core 是幽灵
        #   zeta 只有 x/core、y/core（只登记 core）        → 两个都是幽灵 + 缺包
        #   eta 有 core + api + config                     → api/config 是幽灵
        #   iota 有 NewPkg（登记 newpkg）                  → 大小写不同 ⇒ 幽灵 + 缺包
        #   kappa 只有 sub/core（登记 core）               → 缺包 + 幽灵
        #   lambda 登记 core 与 x/core（解析撞车）          → 登记歧义
        mk("epsilon", "core")
        mk("epsilon", "sub/core")
        mk("zeta", "x/core")
        mk("zeta", "y/core")
        mk("eta", "core")
        mk("eta", "api")
        mk("eta", "config")
        mk("iota", "NewPkg")
        mk("kappa", "sub/core")
        mk("lambda", "core")
        matrix.write_text(json.dumps({"modules": [
            {"repo": "alpha", "packages": ["alpha", "alpha/core"], "tier": 0},
            {"repo": "beta", "packages": ["beta/core"], "tier": 0},
            {"repo": "delta", "packages": ["delta/core"], "tier": 0},
            {"repo": "epsilon", "packages": ["epsilon/core"], "tier": 0},
            {"repo": "zeta", "packages": ["zeta/core"], "tier": 0},
            {"repo": "eta", "packages": ["eta/core"], "tier": 0},
            {"repo": "iota", "packages": ["iota/newpkg"], "tier": 0},
            {"repo": "kappa", "packages": ["kappa/core"], "tier": 0},
            {"repo": "lambda", "packages": ["lambda/core", "lambda/x/core"],
             "tier": 0},
        ], "compatShells": [
            {"repo": "alpha", "path": "shell",
             "module": "github.com/oagentkit/alpha/shell",
             "until": "v0.2.0", "removedIn": "v0.3.0"},
            {"repo": "delta", "path": "shell",
             "module": "github.com/oagentkit/delta/shell",
             "until": "v0.2.0", "removedIn": "v0.3.0"},
        ], "testOnlyPackages": [
            {"repo": "delta", "path": "onlytest",
             "module": "github.com/oagentkit/delta/onlytest",
             "reason": "只有 _test.go 的测试专用目录"},
        ]}, ensure_ascii=False), encoding="utf-8")
        declaredB = declared_packages(matrix)
        deferB = compat_shells(matrix)
        tonlyB = test_only_packages(matrix)
        (badB, ghostsB, missingsB, _, _, _, _, ambB) = judge(
            base, declaredB, deferB, tonlyB)

        # ⑪ 路径前缀绕过：sub/core 不因末段与 core 相同而豁免
        check("⑪ 路径前缀绕过 → sub/core 报幽灵",
              "sub/core" in ghostsB.get("epsilon", []), True)
        check("⑪ 已登记的 core 不报幽灵",
              "core" in ghostsB.get("epsilon", []), False)
        check("⑪ 仓判为不一致", "epsilon" in badB, True)
        # ⑫ 同叶子名多目录：两个都报，且 core 判缺包
        check("⑫ 同叶子名多目录 → x/core 报幽灵",
              "x/core" in ghostsB.get("zeta", []), True)
        check("⑫ 同叶子名多目录 → y/core 报幽灵",
              "y/core" in ghostsB.get("zeta", []), True)
        check("⑫ 同叶子名多目录 → 登记的 core 判缺包",
              "zeta/core" in missingsB.get("zeta", []), True)
        # ⑬ SKIP 名单吞包：api / config 不再被豁免
        check("⑬ SKIP 名单吞包 → api 报幽灵",
              "api" in ghostsB.get("eta", []), True)
        check("⑬ SKIP 名单吞包 → config 报幽灵",
              "config" in ghostsB.get("eta", []), True)
        check("⑬ 已登记的 core 不报幽灵",
              "core" in ghostsB.get("eta", []), False)
        # ⑮ 大小写差异：NewPkg ≠ newpkg
        check("⑮ 大小写差异 → NewPkg 报幽灵",
              "NewPkg" in ghostsB.get("iota", []), True)
        check("⑮ 大小写差异 → newpkg 判缺包",
              "iota/newpkg" in missingsB.get("iota", []), True)
        # ⑭ 登记了 core、仓里只有 sub/core → 缺包必须报出
        check("⑭ 只有嵌套同名目录 → 登记的 core 判缺包",
              "kappa/core" in missingsB.get("kappa", []), True)
        check("⑭ 只有嵌套同名目录 → sub/core 报幽灵",
              "sub/core" in ghostsB.get("kappa", []), True)
        # ⑯ 登记歧义：两个登记包解析到同一目录
        check("⑯ 登记歧义被报出", "lambda" in ambB, True)
        check("⑯ 登记歧义使仓判为不一致", "lambda" in badB, True)

        # ⑤ 一个仓都没查到 ⇒ 不得显示全绿（main 里判红）
        empty = base / "empty"
        empty.mkdir()
        bad3, _, _, _, checked3, _, _, _ = judge(empty, declared, defer)
        check("⑤ 一个仓都没查到 → checked==0", checked3, 0)
        check("⑤ 一个仓都没查到 → 判为不一致", bool(bad3) or checked3 == 0, True)

    if fails:
        print("❌ verify_ghost_packages 自测失败：")
        for f in fails:
            print(f"   - {f}")
        return 1
    print("✅ verify_ghost_packages 自测通过"
          "（幽灵包 / 嵌套幽灵包 / 测试专用包 / 缺包 必报；路径前缀、同叶子名多目录、"
          "SKIP 吞包、大小写差异、登记歧义全部判红；合规与结构标记目录不误报；"
          "兼容壳按 compatShells 登记暂缓且豁免窄口、段缺失即 fail-closed）")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", help="各仓工作目录的父目录")
    ap.add_argument("--repos-dir", default="",
                    help="各仓实际所在子目录（相对 --root）。CI 里各仓 checkout 到 "
                         "matrix/<repo>/，本地是平铺的 <repo>/ —— 不指定则按平铺处理")
    ap.add_argument("--matrix", default=None, help="modules.json 路径（默认自动定位）")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--selftest", action="store_true",
                    help="离线反证自测（带故意造坏的样本）")
    args = ap.parse_args()

    if args.selftest:
        return selftest()

    if not args.root:
        print("❌ 缺少 --root（或用 --selftest）")
        return 1

    here = Path(__file__).resolve().parent
    matrix = Path(args.matrix) if args.matrix else here.parent / "modules.json"
    if not matrix.is_file():
        print(f"❌ 找不到 modules.json: {matrix}")
        return 1
    defer = compat_shells(matrix)
    if defer:
        print("兼容壳暂缓（modules.json compatShells 段登记，toolgate#93；"
              "壳删除后豁免自然熄灭）:")
        for repo in sorted(defer):
            print(f"  {repo:<12} ⏳ {sorted(defer[repo])}")
        print()
    tonly = test_only_packages(matrix)
    if tonly:
        print("测试专用目录（modules.json testOnlyPackages 段登记，#300；"
              "是 Go 包但不可被 import ⇒ 不是库包、不登记进矩阵）:")
        for repo in sorted(tonly):
            print(f"  {repo:<12} 🧪 {sorted(tonly[repo])}")
        print()

    declared = declared_packages(matrix)
    nested = nested_dirs(matrix)
    root = Path(args.root).expanduser().resolve()
    # 各仓可能平铺在 root 下，也可能统一放在 root/<repos-dir>/ 下。
    # 两种都认：先试平铺，再试子目录——否则传错参数会「全部跳过」并显示全绿，
    # 那是最糟的失效方式（看起来在检查，其实什么都没查）。
    base = (root / args.repos_dir) if args.repos_dir else root
    if args.repos_dir and not base.is_dir():
        print(f"❌ --repos-dir 指定的目录不存在: {base}")
        return 1

    print(f"矩阵登记 {len(declared)} 个仓 / "
          f"{sum(len(v) for v in declared.values())} 包")
    print(f"各仓目录: {base}\n")

    (bad, ghosts, missings, deferred, checked, skipped,
     testonly_deferred, ambiguous) = judge(base, declared, defer, tonly, nested)
    for repo in skipped:
        print(f"  {repo:<12} ⏭  工作目录不存在（跳过）：{base / repo}")
    for repo in sorted(deferred):
        print(f"  {repo:<12} ⏳ 兼容壳暂缓（compatShells 登记）: {deferred[repo]}")
    for repo in sorted(testonly_deferred):
        print(f"  {repo:<12} 🧪 测试专用目录暂缓（testOnlyPackages 登记）:"
              f" {testonly_deferred[repo]}")
    for repo in bad:
        print(f"  {repo:<12} ⚠️")
        if repo in ambiguous:
            print(f"      🧩 登记歧义（两个登记包解析到同一目录）: {ambiguous[repo]}")
        if repo in ghosts:
            print(f"      👻 幽灵包（仓里有、矩阵没登记）: {ghosts[repo]}")
            for g in ghosts[repo]:
                if "/" in g:
                    print(f"          （{g} 是嵌套目录：真要在那里放库包，"
                          f"须在 modules.json 的 nestedPackageDirs 段登记）")
        if repo in missings:
            print(f"      ❌ 登记了但仓里没有: {missings[repo]}")
    if not bad and args.verbose:
        for repo in sorted(declared):
            d = base / repo
            if d.is_dir():
                print(f"  {repo:<12} ✅ {len(actual_packages(d))} 包一致")

    # 一个仓都没查到 = 参数传错，不是「一致」。必须显式失败，
    # 否则这条门禁会变成又一个「一直绿但从没生效过」的摆设。
    if checked == 0:
        print(f"\n❌ 一个仓都没检查到（共 {len(declared)} 个登记仓全部找不到目录）。")
        print(f"   --root={root}  --repos-dir={args.repos_dir!r}")
        print("   请确认各仓的实际 checkout 路径。本地通常是平铺的 <repo>/，"
              "CI 里是 matrix/<repo>/。")
        return 1

    if bad:
        print(f"\n❌ {len(bad)} 个仓不一致：{', '.join(bad)}\n")
        print("幽灵包是「矩阵外的存在」：")
        print("  · 消费方从 versions.json / llms.txt 里看不到它")
        print("  · gen_docs.py 不会为它生成文档")
        print("  · 门禁的分层不变量与依赖闭包校验对它完全失效")
        print("  · 而 CI 仍然是绿的 —— 绿不代表矩阵完整")
        print("\n修法：把它补进 modules.json（packages + pkgDesc，必要时 tier/dependsOn），")
        print("     或从仓里删掉。补完后跑 gen_versions.py / gen_llms_txt.py 重新生成产物。")
        return 1

    print("✅ 全部一致，无幽灵包")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
