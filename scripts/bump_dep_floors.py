#!/usr/bin/env python3
"""第一方依赖地板**施作器**：把各仓落后的地板抬到最新可用版本，并开 PR。

## 为什么要有这个工具

矩阵的依赖地板是**跑步机**：`oekit` 基座（pkg / concurrency / logx）与矩阵自身的
模块都在高频发版（实测 2026-10-28 一天内 pkg 发了 4 版、concurrency 发了 3 版）。
每发一版，依赖它的仓的地板就落后一格 ⇒ 门禁 `verify_tag_floor --ref HEAD`
（宽口径：判「各仓 HEAD 相对该时刻的依赖最新版本」）立刻判红。

手工处理一轮要 20+ 个仓、30+ 个 PR（实测 2026-10-29 用了约 2 小时），
而且**基座发版节奏快过人工节奏** ⇒ 下一轮又落后。本工具把这件事变成一条命令。

## 口径（与门禁的关系）

- **事实共享**：go.mod 的 require 解析走 `matrix_facts.parse_go_mod`，
  依赖的最新版本走 `repo_meta.latest_tag` —— 与门禁**同一份事实**。
- **判定独立**：版本比较、第一方筛选、「落后」的判法都在**本文件**里实现，
  **不 import `verify_tag_floor.py`** —— 守卫之间互相 import 判定函数，
  会变成「一处漏收、处处漏收」的共同盲区（matrix-tools/AGENTS.md 硬规则）。
- 本工具的判定比门禁**更宽**：门禁判「在该仓 HEAD 提交时刻是否已落后」，
  本工具判「**此刻**是否落后」⇒ 刚发过版的依赖也会被抬（抬到更新版本永远安全）。

## 用法

```bash
# ① 只报告（默认，不写任何东西）
python3 scripts/bump_dep_floors.py --root <矩阵根>

# ② 落地：改 go.mod → 验证 → 提交 → 推分支 → 开 PR（**不合并**）
python3 scripts/bump_dep_floors.py --root <矩阵根> --apply

# 只看某几个仓
python3 scripts/bump_dep_floors.py --root <矩阵根> --repo guardx --repo tools
```

## 安全边界

- 默认**只报告**；`--apply` 才写文件、才推分支、才开 PR；**任何情况下都不合并**；
- 每个仓动手前要求**工作树干净**（有未提交改动就跳过并报告，不覆盖别人的东西）；
- 改完必须 `go build` / `go vet` / `go test -race` 全绿，**红 ⇒ 跳过那个仓**（不提交）；
- 推到的是**新分支**（`chore/deps-floor-<stamp>`），不动 `main`；
- 取不到依赖的最新版本 ⇒ 判「判不了」并跳过（**不拿本地清单冒充事实**）。
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gh_push_branch  # noqa: E402  （同目录模块：Git Data API 推送通道）

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import matrix_facts  # noqa: E402  事实层：go.mod 解析
import repo_meta  # noqa: E402  事实层：远端 tag / 版本排序
# 生成器（**不是**门禁）：待发版段重刷用生成器自己的口径，不另写一份。
# ⚠️ 本仓的硬规则是「守卫之间不互相 import 判定函数」——那是**判定**函数的
# 共同盲区问题；这里 import 的是**生成器**（它产内容、不下判定），
# 与 release.py import gen_changelogs 是同一形态。
import gen_changelogs  # noqa: E402

# 第一方模块前缀（**本文件自己的实现**，不 import 门禁的判定函数）。
#
# 认三个 org：矩阵自己的模块（github.com/oagentkit/*）、基座（github.com/oekit/*，
# oagentkit 的模块大量以 oekit/pkg、oekit/concurrency 为基座），以及
# **org 回迁后的矩阵内仓**（goagent-kernel / goagent-runtime 的 module path 是
# github.com/yi-nology/*——不认它，这条依赖对抬地板工具完全不可见，#293）。
# 第三方依赖（eino、mcp-go…）**不归本工具管** —— 升级它们是另一件事
# （会牵动 go 指令地板与 API 兼容性），不该混在「追地板」里。
FIRST_PARTY_OWNERS = ("oagentkit", "oekit", "yi-nology")

# 模块路径 → (owner, repo)；取不到就返回 None。
_MODULE_RE = re.compile(r"^github\.com/(?P<owner>[^/]+)/(?P<repo>[^/]+)$")


def split_module(path: str) -> tuple[str, str] | None:
    """`github.com/oagentkit/guardx` → `("oagentkit", "guardx")`；不像第一方 ⇒ None。"""
    m = _MODULE_RE.match(path.strip())
    if not m:
        return None
    owner, repo = m.group("owner"), m.group("repo")
    if owner not in FIRST_PARTY_OWNERS:
        return None
    return owner, repo


def parse_version(v: str) -> tuple[int, ...] | None:
    """`v0.31.0` → `(0, 31, 0)`；解析不了 ⇒ None。

    **必须按数字比**：字符串比较会把 `v0.9.0` 判成大于 `v0.10.0`
    （"9" > "1"）⇒ 门禁与施作器会同时把版本关系判反。
    """
    m = re.match(r"^v(\d+)(?:\.(\d+))?(?:\.(\d+))?", v.strip())
    if not m:
        return None
    return tuple(int(x) if x else 0 for x in m.groups(default="0"))


def version_lt(a: str, b: str) -> bool | None:
    """a < b ⇒ True；a >= b ⇒ False；任一解析不了 ⇒ None（判不了）。"""
    va, vb = parse_version(a), parse_version(b)
    if va is None or vb is None:
        return None
    return va < vb


def stale_floors(requires: dict[str, str], latest: dict[str, str]) -> list[tuple[str, str, str]]:
    """落后的地板 → [(依赖路径, 现地板, 目标版本)]，按路径排序。

    `requires` 是 {模块路径: 现地板}，`latest` 是 {模块路径: 远端最新 tag}。
    目标版本取不到 ⇒ **不产出**（判不了 ≠ 落后，由调用方按「判不了」报告）。
    """
    out: list[tuple[str, str, str]] = []
    for path in sorted(requires):
        cur = requires[path]
        tgt = latest.get(path)
        if not tgt:
            continue
        lt = version_lt(cur, tgt)
        if lt is None:
            continue
        if lt:
            out.append((path, cur, tgt))
    return out


def first_party_requires(go_mod_text: str) -> dict[str, str]:
    """go.mod → {第一方模块路径: 现地板}。

    解析走事实层（`matrix_facts.parse_go_mod`）——**不自写第二份解析器**：
    自写的那份只认 require **块**形式，单行 `require X v` 形式会被静默丢弃
    ⇒ 六个仓的第一方依赖对本工具**完全不可见**（事实层踩过的坑，见其 docstring）。
    """
    parsed = matrix_facts.parse_go_mod(go_mod_text or "")
    out: dict[str, str] = {}
    for item in sorted(parsed.get("requires", ())):
        parts = item.split()
        if len(parts) < 2:
            continue
        path, ver = parts[0], parts[1]
        if split_module(path):
            out[path] = ver
    return out


_GO_DIRECTIVE_RE = re.compile(r"^go\s+(\d+\.\d+(?:\.\d+)?)\s*$", re.M)


def go_directive_of(go_mod_text: str) -> str:
    """go.mod 的 `go` 指令值（如 "1.26.0"）；缺失按 Go 语义取 "1.16"。

    依赖抬升会把它顶高（`go mod tidy` 按 deps 的最低要求上浮），ci.yml 的
    go-version 输入不会自己跟——#210 的同 PR 同步就锚定在这里。
    """
    m = _GO_DIRECTIVE_RE.search(go_mod_text or "")
    return m.group(1) if m else "1.16"


def latest_versions(paths: list[str], org_default: str) -> tuple[dict[str, str], list[str]]:
    """→ ({模块路径: 远端最新 tag}, [取不到的模块路径])。

    版本清单**一律以远端为准**（本地克隆只贡献日期精度）——本地清单可能是陈旧的，
    而陈旧清单会让本工具「看不见」新版本（比门禁更危险：门禁只判红，本工具会
    静默不抬）。取不到 ⇒ 列入「判不了」，由调用方报告。
    """
    got: dict[str, str] = {}
    unknown: list[str] = []
    for path in paths:
        parts = split_module(path)
        if not parts:
            continue
        owner, repo = parts
        try:
            tag = repo_meta.latest_tag(owner, repo)
        except Exception:
            tag = None
        if tag:
            got[path] = tag
        else:
            unknown.append(path)
    return got, unknown


def matrix_repos(root: Path) -> list[str]:
    """矩阵里的仓（13 个模块 + 门面）。

    数据源是矩阵的**单一数据源**（modules.json 与 versions.json 的 facades），
    不扫目录 —— 目录里可能躺着别人的克隆。
    """
    repos: list[str] = []
    # 根目录**本身**可能就是 matrix-tools（CI 里 checkout 出来就是这个仓）⇒
    # 两处都找，找不到才算没有。
    mtx = root if (root / "modules.json").exists() else root / "matrix-tools"
    mod = mtx / "modules.json"
    if mod.exists():
        try:
            data = json.loads(mod.read_text(encoding="utf-8"))
            for m in data.get("modules", []) or []:
                r = m.get("repo")
                if r:
                    repos.append(r)
        except Exception:
            pass
    vers = mtx / "versions.json"
    if vers.exists():
        try:
            data = json.loads(vers.read_text(encoding="utf-8"))
            for f in data.get("facades", []) or []:
                r = f.get("repo")
                if r:
                    repos.append(r)
        except Exception:
            pass
    seen, out = set(), []
    for r in repos:
        if r not in seen:
            seen.add(r)
            out.append(r)
    return out


def api_report(root: Path, org: str, repos: list[str]) -> tuple[list[tuple[str, list[tuple[str, str, str]], list[str]]], list[str]]:
    """**不经本地克隆**的报告：各仓 go.mod 从 GitHub API 读。

    → ([(仓, [(依赖, 现地板, 目标)], [判不了的依赖])], [读不到的仓])

    为什么要有这一路：CI 里没有克隆（克隆 14 个仓 + 装 Go 工具链很贵），
    而**检测**不需要克隆（go.mod 与依赖的最新 tag 都能从 API 拿）。
    检测与修复分开 ⇒ 检测可以很便宜地每小时跑。
    """
    out: list[tuple[str, list[tuple[str, str, str]], list[str]]] = []
    unreadable: list[str] = []
    for repo in repos:
        text = repo_meta.fetch_file(org, repo, "go.mod")
        if not text:
            unreadable.append(repo)
            continue
        requires = first_party_requires(text)
        if not requires:
            continue
        latest, unknown = latest_versions(list(requires), org)
        stale = stale_floors(requires, latest)
        if stale:
            out.append((repo, stale, unknown))
    return out, unreadable


# 跟踪 issue 的标题前缀（**必须稳定** ⇒ 靠它去重，而不是每次开新单）。
TRACKING_TITLE_PREFIX = "[地板] 依赖地板落后"


def _gh_run(args: list[str]) -> subprocess.CompletedProcess:
    """跑一条 gh 命令（**单独成函数** ⇒ 自测可替换它，全程不碰网络）。"""
    return subprocess.run(args, capture_output=True, text=True)


def tracking_taken_at() -> str:
    """本轮读数的取数时刻（UTC，秒级）——标题、正文、评论都要带它。

    为什么要有：跟踪 issue 的标题与正文是**结构化字段**，读者第一眼只看这两处
    ⇒ 不带时刻就不知道这是哪一刻的读数（issue #285）。
    """
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stale_entries(report) -> list[tuple[str, str, str, str]]:
    """[(repo, path, cur, tgt)]——清单的机器可读形态（差分用）。"""
    out: list[tuple[str, str, str, str]] = []
    for repo, stale, _unknown in report:
        for path, cur, tgt in stale:
            out.append((repo, path, cur, tgt))
    return out


def _clean_token(text: str) -> str:
    """清掉反引号与星号（正文条目里包着路径/版本号/加粗标记）。"""
    return text.replace(chr(96), "").replace("*", "").strip()


def _parse_stale_entries(body: str) -> set[tuple[str, str, str, str]]:
    """从**旧正文**里解析清单条目（用于算差分）。解析不了就当空集（⇒ 不假装有差分）。

    正文条目形态：每个条目行形如「- <bt>path<bt>：<bt>cur<bt> → **<bt>tgt<bt>**」，
    上一级是「### repo」分组行。
    """
    out: set[tuple[str, str, str, str]] = set()
    repo = ""
    for raw in (body or "").splitlines():
        line = raw.strip()
        if line.startswith("### "):
            repo = line[4:].strip()
            continue
        if not line.startswith("- ") or "→" not in line:
            continue
        left, _, right = line.partition("→")
        left = _clean_token(left.lstrip("- ").strip())
        right = _clean_token(right)
        if "：" not in left:
            continue
        path, cur = left.rsplit("：", 1)
        path = _clean_token(path)
        cur = _clean_token(cur)
        if not path or not cur or not right:
            continue
        out.add((repo, path, cur, right))
    return out


def _tracking_body(report, unreadable, taken_at: str) -> tuple[str, int]:
    """跟踪 issue 的正文（**每轮整体替换**）与本轮总处数。

    正文顶部必带取数时刻（UTC）⇒ 任何时候回看都知道这是哪一刻的读数。
    """
    bt = "`"
    lines: list[str] = [f"取数时刻：{taken_at}（UTC）", ""]
    total = 0
    for repo, stale, unknown in report:
        total += len(stale)
        lines.append(f"### {repo}")
        for path, cur, tgt in stale:
            lines.append(f"- {bt}{path}{bt}：{bt}{cur}{bt} → **{bt}{tgt}{bt}**")
        for path in unknown:
            lines.append(f"- {bt}{path}{bt}：取不到最新版本（判不了，不动）")
        lines.append("")
    if total == 0:
        lines.append("✅ 各仓第一方依赖地板都是最新的（无待抬）。")
    else:
        lines.append("### 怎么修\n\n"
                     "一条命令（默认只报告；" + bt + "--apply" + bt + " 才落地并开 PR）：\n\n"
                     + bt + bt + bt + "bash\n"
                     "python3 scripts/bump_dep_floors.py --root <矩阵根> --apply\n"
                     + bt + bt + bt + "\n\n"
                     "它会逐仓改 go.mod → build/vet/test 全绿才提交 → 推新分支 → 开 PR（**不合并**）。")
    return "\n".join(lines), total


def _delta_summary(added, removed, taken_at: str, old_body: str) -> str:
    """变更摘要（评论正文）——**只说变化**，不再承载完整清单。

    完整清单在正文里（每轮整体替换）；评论只回答「这次多了什么、少了什么」。
    """
    bt = "`"
    lines: list[str] = [f"### 本轮变更（取数时刻 {taken_at}（UTC））", ""]
    if not old_body:
        lines.append("- 上一轮正文读不到 ⇒ 算不出差分（本轮清单已整体替换）")
    else:
        lines.append(f"- 新增落后 {len(added)} 处")
        for repo, path, cur, tgt in added:
            lines.append(f"  - {bt}{repo}{bt}：{bt}{path}{bt}：{bt}{cur}{bt} → **{bt}{tgt}{bt}**")
        lines.append(f"- 已消除 {len(removed)} 处")
        for repo, path, cur, tgt in removed:
            lines.append(f"  - {bt}{repo}{bt}：{bt}{path}{bt}：{bt}{cur}{bt} → **{bt}{tgt}{bt}**")
    lines.append("")
    lines.append("标题与正文已按本轮读数整体更新（最新清单与取数时刻见正文）。")
    return "\n".join(lines)


def open_tracking_issue(org: str, tracking_repo: str, report, unreadable: list[str]) -> str:
    """开/更新跟踪 issue（去重：同名开着就更新它，而不是每次开新单）。

    **标题与正文每轮都按当前读数整体重写**（issue #285）：

    - 标题："[地板] 依赖地板落后：{N} 处"（N = 本轮实际处数）；
    - 正文：最新清单 + 取数时刻（UTC）；
    - 评论：**只留变更摘要**（新增/消除了哪几条），不再承载完整清单。

    去重口径不变（标题前缀匹配）⇒ 改标题不影响「下一轮仍更新同一单」。
    落后归零时仍走既有路径：更新标题与正文 → 发回执 → 关单。

    → 一句话说明（做了什么 / 没做什么）。
    """
    repo_full = f"{org}/{tracking_repo}"
    taken_at = tracking_taken_at()
    body, total = _tracking_body(report, unreadable, taken_at)
    title = f"{TRACKING_TITLE_PREFIX}：{total} 处"

    # 找同名的开着单：有 ⇒ 更新（改标题 + 改正文 + 留变更摘要；若无落后则关单）；没有 ⇒ 开新的。
    existing = _gh_run(
        ["gh", "issue", "list", "--repo", repo_full, "--state", "open",
         "--search", f"in:title {TRACKING_TITLE_PREFIX}", "--json", "number,title",
         "--limit", "5"])
    nums: list[int] = []
    if existing.returncode == 0:
        try:
            for it in json.loads(existing.stdout or "[]"):
                if it.get("title", "").startswith(TRACKING_TITLE_PREFIX):
                    nums.append(int(it["number"]))
        except Exception:
            pass

    if total == 0:
        if nums:
            _gh_run(["gh", "issue", "edit", str(nums[0]), "--repo", repo_full,
                     "--title", title, "--body", body])
            _gh_run(["gh", "issue", "comment", str(nums[0]), "--repo", repo_full,
                     "--body", f"✅ 地板已追平（本次巡检无待抬项），关单。\n\n"
                              f"取数时刻：{taken_at}（UTC）"])
            _gh_run(["gh", "issue", "close", str(nums[0]), "--repo", repo_full,
                     "--reason", "completed"])
            return f"已更新并关闭跟踪 issue #{nums[0]}（地板已追平）"
        return "无待抬项，也没有开着的跟踪 issue"

    if nums:
        num = nums[0]
        # 先读旧正文 ⇒ 算差分（评论只留摘要）
        prev = _gh_run(["gh", "issue", "view", str(num), "--repo", repo_full, "--json", "body"])
        old_body = ""
        if prev.returncode == 0:
            try:
                old_body = (json.loads(prev.stdout or "{}") or {}).get("body") or ""
            except Exception:
                old_body = ""
        old = _parse_stale_entries(old_body)
        new = set(_stale_entries(report))
        added = sorted(new - old)
        removed = sorted(old - new)
        edit = _gh_run(["gh", "issue", "edit", str(num), "--repo", repo_full,
                        "--title", title, "--body", body])
        if edit.returncode != 0:
            return f"更新失败：{(edit.stderr or edit.stdout).strip()[:160]}"
        _gh_run(["gh", "issue", "comment", str(num), "--repo", repo_full,
                 "--body", _delta_summary(added, removed, taken_at, old_body)])
        return f"已更新跟踪 issue #{num}（{total} 处落后）"

    r = _gh_run(["gh", "issue", "create", "--repo", repo_full,
                 "--title", title, "--body", body])
    if r.returncode != 0:
        return f"创建失败：{(r.stderr or r.stdout).strip()[:160]}"
    return (r.stdout or r.stderr).strip()[:200]

def git(repo: Path, *args: str, check: bool = True) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败：{(p.stderr or p.stdout).strip()[:200]}")
    return (p.stdout or "").strip()


def remote_main_sha(org: str, repo: str) -> str | None:
    """远端 main 的 commit sha（走 api.github.com，**不依赖 git 传输层**）。

    取不到 ⇒ 返回 None（**判不了**，不是「取到空」）。
    """
    try:
        out = subprocess.run(
            ["gh", "api", f"repos/{org}/{repo}/commits/main", "--jq", ".sha"],
            capture_output=True, text=True)
    except OSError:
        return None
    if out.returncode != 0:
        return None
    sha = (out.stdout or "").strip()
    return sha or None


def ensure_baseline(repo_dir: Path, org: str, repo: str, mode: str) -> tuple[bool, str]:
    """确保本地基线 == 远端 main。→ (成功?, 说明)

    为什么要在 API 模式下也核对基线：传���层不可用时**不能 fetch** ⇒ 本地
    `origin/main` 可能是**陈旧**的 ⇒ 在陈旧基线上改依赖并推分支 ⇒ PR 的 diff 会
    混进「远端 main 已有的新提交」⇒ 审阅者看到一堆无关变更。
    ⇒ 这里**不比对就拒绝**（判不了 ≠ 没问题），而不是冒险推。
    """
    local_main = git(repo_dir, "rev-parse", "origin/main", check=False)
    remote = remote_main_sha(org, repo)
    if remote and local_main == remote:
        return True, "基线已是最新（API 核对 origin/main == 远端 main）"
    if mode == "api":
        return False, (f"本地 origin/main({local_main[:8] or '缺失'}) 与远端 main"
                       f"({remote[:8] if remote else '取不到'}) 不一致 ⇒ 传输层不可用时"
                       f"无法安全同步基线 ⇒ 拒绝（请在能 fetch 的环境里先同步）")
    # git 模式（或 auto 的快路径）：先试传输层
    git(repo_dir, "fetch", "origin", "--tags")
    local_main = git(repo_dir, "rev-parse", "origin/main", check=False)
    remote = remote_main_sha(org, repo)
    if remote and local_main != remote:
        return False, (f"fetch 后本地 origin/main({local_main[:8]}) 仍与远端 main"
                       f"({remote[:8]}) 不一致 ⇒ 拒绝")
    return True, "已 fetch origin --tags（基线已核对）"


def push_with_fallback(repo_dir: Path, org: str, repo: str, branch: str,
                       base: str, mode: str) -> tuple[bool, str]:
    """把分支推上去。→ (成功?, 说明)

    `mode`：
    - ``git``：只用 git push（传输层必须可用）
    - ``api``：只用 Git Data API（**不依赖传输层**）
    - ``auto``（默认）：先试 git push，失败 ⇒ 回退 API 通道
      （⚠️ 不靠错误字符串判断「是不是传输层问题」——那种匹配脆且会误判；
        直接换通道，失败原因由 API 通道自己报）
    """
    if mode in ("git", "auto"):
        r = subprocess.run(["git", "-C", str(repo_dir), "push", "-q", "-u", "origin", branch],
                           capture_output=True, text=True)
        if r.returncode == 0:
            return True, "git push"
        if mode == "git":
            return False, "git push 失败：" + (r.stderr or r.stdout).strip()[:200]
    try:
        out = gh_push_branch.push_branch(repo_dir, f"{org}/{repo}", branch, base)
    except SystemExit as exc:
        return False, "Git Data API 通道也失败：" + str(exc).replace("\n", " ")[:240]
    return True, f"Git Data API 推送（commit {out['commit'][:8]}，树逐路径核对过）"


def go(repo: Path, *args: str) -> subprocess.CompletedProcess:
    """跑一条 go 命令。

    ⚠️ **必须 `GOWORK=off`**（与 matrix_facts.py / verify_go_floor.py 同口径）：
    宿主工作区根目录有 `go.work`（本机多仓工作区、CI 的 checkout 布局都可能带），
    而那个 workspace 只 `use` 了别的仓 ⇒ `go build ./...` 报
    `pattern ./...: directory prefix . does not contain modules listed in go.work`
    ⇒ **每个仓都被判「build 失败」而跳过**（实测 2026-12-11：7/7 仓全红，落地 0 个，
    而逐仓 build 其实是通过的）⇒ 地板永远抬不上、跟踪 issue 永远挂着。
    模块自身 go.mod 说了算，不由外部 workspace 决定。
    """
    env = dict(os.environ)
    env["GOWORK"] = "off"
    return subprocess.run(["go", *args], cwd=str(repo), capture_output=True, text=True, env=env)


# 站点生成物生成器（相对仓根）。生成器只依赖 node 内置模块 ⇒ 不需要 npm ci
#（devDependencies 只服务 vuepress 构建，不参与生成）。
SITE_GENERATORS = ("site/scripts/gen_reference_pages.mjs",)


def regen_site_artifacts(repo_dir: Path) -> tuple[bool, str]:
    """重生产该仓的**站点生成物**（若它有）⇒ (成功?, 说明)。

    为什么必须有这一步（issue matrix-tools#298）：某些仓的站点页把 **go.mod 的依赖版本**
    写进生成物（yi-nology/goagent-runtime 的 site/src/reference/packages.md）
    ⇒ 地板一抬，生成物立刻过期 ⇒ 该仓 CI 的「站点构建」job 必红
    ⇒ **本工具开的 PR 在这些仓上必然带病上 CI**
    （实测 4 个自动 PR 全红过，3 个靠人补一笔 docs(site) 提交才合入、1 个被弃用重做）。

    跑不动（node 不可用 / 生成器报错）⇒ 返回 False ⇒ 调用方**跳过该仓**，
    绝不推一个注定红的 PR（宁可少抬一格，也不推红）。
    """
    gens = [repo_dir / rel for rel in SITE_GENERATORS if (repo_dir / rel).exists()]
    if not gens:
        return True, "无站点生成物（该仓不需要）"
    done = []
    for gen in gens:
        try:
            r = subprocess.run(["node", str(gen)], cwd=str(repo_dir),
                               capture_output=True, text=True)
        except FileNotFoundError:
            return False, "node 不可用 ⇒ 无法同步站点生成物 ⇒ 跳过该仓"
        if r.returncode != 0:
            return False, (f"站点生成物重生成失败（{gen.relative_to(repo_dir)}）："
                           f"{(r.stderr or r.stdout).strip()[:200]}")
        done.append(str(gen.relative_to(repo_dir)))
    return True, "站点生成物已重生成：" + "、".join(done)


def verify_changelog_fresh(repo_dir: Path, repo: str) -> tuple[bool, str]:
    """跑一遍生成器侧的 `--check`（真实门禁口径）→ (绿?, 说明)。

    ⚠️ 「判不了」不等于「红」：本地克隆没有版本 tag 时生成器**拒绝判**
    （浅克隆没有 tag ⇒ 0 个版本段 ⇒ 比对必然假红）⇒ 那种情形报「判不了」
    并放行，但**如实标注**——判不了 ≠ 通过。
    """
    script = Path(__file__).resolve().parent / "gen_changelogs.py"
    proc = subprocess.run(
        [sys.executable, str(script), "--root", str(repo_dir.parent),
         "--repo", repo, "--check"], capture_output=True, text=True)
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode == 0:
        return True, "生成器判据绿"
    if "找不到任何版本 tag" in out:
        return True, "判不了（本地无版本 tag ⇒ 跳过自检；判不了 ≠ 通过）"
    return False, out[-400:]


def refresh_pending_changelog(repo_dir: Path, repo: str) -> tuple[bool, str]:
    """地板 bump 落地后，把该仓的**待发版段**重刷到含本次提交的状态。

    ## 为什么必须有这一步（issue matrix-tools#350）

    待发版段是**预写**出来的（发版流程第一步），而预写之后落地的提交都落在
    该段的区间内 ⇒ 生成器判据（各仓 CHANGELOG 未过期）当场多一处缺失
    ⇒ 跨仓审计红。实测**已复发两次**（obs#139 / obs#158），每次都让
    oagentkit/.github 的 matrix-docs job 红、连带停摆整个矩阵的跨仓审计约 10 小时。

    ⇒ 修法：同一 PR 内重刷待发版段（生成物，**单独**成一个只改 CHANGELOG.md 的提交）。

    自检：重刷后跑一遍生成器侧的 `--check`（真实门禁口径）⇒ 仍红就判失败，
    **不推一个注定让跨仓审计红的 PR**（本工具一贯纪律：不推带病的 PR）。
    """
    state, note = gen_changelogs.refresh_pending_section(repo_dir, repo)
    if state == "noop":
        return True, note                      # 「没得刷」不是失败
    if state == "error":
        return False, f"待发版段重刷失败：{note}"
    msg_path = repo_dir / ".git" / "CHANGELOG_MSG"
    msg_path.write_text(
        "docs(changelog): 重刷待发版段——纳入本次地板 bump\n\n"
        "由 bump_dep_floors.py 自动重刷（matrix-tools#350）。\n"
        "本提交**只**改 CHANGELOG.md——生成器按「实际改了哪些文件」剔除零信息量\n"
        "提交，混入别的文件会让该判据失效。\n",
        encoding="utf-8")
    try:
        git(repo_dir, "add", "CHANGELOG.md")
        staged = git(repo_dir, "diff", "--cached", "--name-only")
        if staged.strip() != "CHANGELOG.md":
            git(repo_dir, "reset", "--quiet")
            # 还原文件（不留脏工作树给下一轮）：重刷失败 ⇒ 这个仓本轮不做。
            subprocess.run(["git", "-C", str(repo_dir), "checkout", "--",
                            "CHANGELOG.md"], capture_output=True, text=True)
            return False, "暂存区不只 CHANGELOG.md（已撤销暂存）⇒ 待发版段重刷失败"
        git(repo_dir, "commit", "-q", "-F", str(msg_path))
    finally:
        msg_path.unlink(missing_ok=True)
    ok, chk = verify_changelog_fresh(repo_dir, repo)
    if not ok:
        return False, (f"重刷后生成器判据仍红 ⇒ 不推一个注定让跨仓审计红的 PR：{chk}")
    return True, note


def apply_repo(repo_dir: Path, repo: str, floors: list[tuple[str, str, str]],
               org: str, stamp: str, open_pr: bool, push: bool = True,
               push_mode: str = "auto") -> tuple[bool, str]:
    """把一个仓的地板抬上去并开 PR。→ (成功?, 说明)。

    任何一步红 ⇒ **不动那个仓**（不提交、不推、不开 PR），并把原因报出来。
    """
    if git(repo_dir, "status", "--porcelain", check=False):
        return False, "工作树不干净（有人正在改这个仓）⇒ 跳过"
    ok, base_note = ensure_baseline(repo_dir, org, repo, push_mode)
    if not ok:
        return False, base_note
    git(repo_dir, "checkout", "main")
    git(repo_dir, "reset", "--hard", "origin/main")
    branch = f"chore/deps-floor-{stamp}"
    git(repo_dir, "checkout", "-B", branch)

    gomod_path = repo_dir / "go.mod"
    try:
        go_before = go_directive_of(gomod_path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return False, f"读 go 指令失败：{e}"

    for path, _cur, tgt in floors:
        # ⚠️ 必须用**完整模块路径**（github.com/oekit/pkg）——`go mod edit` 认的是
        # module path，不是仓库短名。写成 `oekit/pkg@v…` 会被 `go mod tidy` 当成
        # 一个没人 import 的模块**悄悄删掉** ⇒ 提交时空 ⇒ 工具「跑通了」却什么都没改
        # （本轮端到端实测抓到的真 bug：所以下面还要复核改完的 go.mod）。
        r = go(repo_dir, "mod", "edit", f"-require={path}@{tgt}")
        if r.returncode != 0:
            return False, f"go mod edit {path}@{tgt} 失败：{(r.stderr or '').strip()[:160]}"
    r = go(repo_dir, "mod", "tidy")
    if r.returncode != 0:
        return False, f"go mod tidy 失败：{(r.stderr or '').strip()[:200]}"

    # go 指令若被依赖抬升顶高，必须同 PR 同步 ci.yml 的 go-version 输入（#210）——
    # 共享 CI（oagentkit/.github go-ci.yml）setup-go 装的是薄调用层声明的版本且
    # GOTOOLCHAIN=local，不同步 ⇒ bump PR 自己红在 CI（go.mod requires go >= …），
    # 2026-11-12 八仓实录。找不到锚点就黄灯提示人工，不让 PR 带病上 CI。
    ci_note = ""
    try:
        go_after = go_directive_of(gomod_path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return False, f"复核 go 指令失败：{e}"
    if go_before != go_after:
        ci = repo_dir / ".github" / "workflows" / "ci.yml"
        if not ci.exists():
            ci_note = (f"⚠️ go 指令 {go_before} → {go_after}，但本仓没有 "
                       f".github/workflows/ci.yml——若走共享 CI，请人工确认 go-version 输入")
        else:
            ci_text = ci.read_text(encoding="utf-8")
            new_ci, n = re.subn(
                rf"(go-version:\s*['\"]){re.escape(go_before)}(['\"])",
                rf"\g<1>{go_after}\g<2>", ci_text)
            if n:
                ci.write_text(new_ci, encoding="utf-8")
                ci_note = f"ci.yml go-version {go_before} → {go_after}（{n} 处，同 PR 同步）"
            else:
                ci_note = (f"⚠️ go 指令 {go_before} → {go_after}，但 ci.yml 里没有 "
                           f"go-version: '{go_before}' 锚点——go-version 输入需人工同步")
    # 复核：改完的 go.mod 里地板必须真的到目标版本（防「编辑被回滚」这类静默 no-op）。
    try:
        after = first_party_requires((repo_dir / "go.mod").read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return False, f"复核 go.mod 失败：{e}"
    missed = [f"{p} 仍是 {after.get(p)}（要 {t}）" for p, _c, t in floors if after.get(p) != t]
    if missed:
        return False, "编辑未生效（被 tidy 回滚？）⇒ 跳过：" + "; ".join(missed)

    # ── 站点生成物同步（#298）────────────────────────────────────────────
    #   地板一抬 ⇒ 站点页里的依赖版本立刻过期 ⇒ 该仓 CI 的「站点构建」job 必红
    #   ⇒ 本工具开的 PR 在这些仓上**必然带病上 CI**。生成物与 go.mod **同一次提交**。
    ok_site, site_note = regen_site_artifacts(repo_dir)
    if not ok_site:
        return False, f"{site_note} ⇒ 跳过（不推一个注定红的 PR）"

    for step, args in (("build", ("build", "./...")), ("vet", ("vet", "./...")),
                       ("test", ("test", "-race", "-count=1", "./..."))):
        r = go(repo_dir, *args)
        if r.returncode != 0:
            return False, f"{step} 失败 ⇒ 跳过（不改这个仓）：{(r.stderr or r.stdout).strip()[:200]}"
    r = go(repo_dir, "mod", "tidy", "-diff")
    if r.returncode != 0:
        return False, "go mod tidy -diff 有漂移 ⇒ 跳过"

    rows = "\n".join(f"| `{p}` | `{c}` | `{t}` |" for p, c, t in floors)
    msg = f"""chore(deps): 依赖地板追到最新——{floors[0][0]} {floors[0][2]}

| 依赖 | 现地板 | 抬到 |
|---|---|---|
{rows}

## 为什么

矩阵的**发版时刻地板时效**门禁（`verify_tag_floor --ref HEAD`）要求：各仓 HEAD
（= 下次发版会发出去的内容）的依赖地板，相对那一刻的依赖最新版本，不能已落后。
oekit 基座与矩阵模块都在高频发版 ⇒ 地板是**跑步机**，落后一格就会判红。

## 兼容性实测

本工具在提交前跑完 `go build` / `go vet` / `go test -race -count=1 ./...`（全绿才提交）
与 `go mod tidy -diff`（无漂移）⇒ 改动**只影响依赖版本**，零行为差异。

只改 `go.mod` / `go.sum` ⇒ 不需要 CHANGELOG **条目**（版本段由发版的 `prewrite` 生成；本仓已有待发版段时，同 PR 会把它重刷到含本次提交——见 PR 正文「待发版段」一节）。
{site_note}
{ci_note}"""
    body = f"""## 依赖地板抬升

| 依赖 | 现地板 | 抬到 |
|---|---|---|
{rows}

## 为什么

矩阵的**发版时刻地板时效**门禁（`verify_tag_floor --ref HEAD`）要求：各仓 HEAD（= 下次发版会发出去的内容）的依赖地板，相对那一刻的依赖最新版本，不能已落后。

本 PR 由 `matrix-tools/scripts/bump_dep_floors.py` 生成（地板施作器）：基座与矩阵模块都在高频发版 ⇒ 地板是**跑步机**，人工追平赶不上发版节奏。

## 兼容性实测

提交前跑完 `go build` / `go vet` / `go test -race -count=1 ./...`（全绿才提交）与 `go mod tidy -diff`（无漂移）⇒ **零行为差异**。

只改 `go.mod` / `go.sum` ⇒ 不需要 CHANGELOG **条目**（版本段由发版的 `prewrite` 生成）。

## 待发版段

<<CHANGELOG_NOTE>>

{site_note}
{ci_note}
"""
    # 提交信息与 PR 正文先落盘。⚠️ **PR 正文文件必须活到 gh pr create 之后**——
    # 提前删掉 ⇒ `gh pr create --body-file <不存在>` ⇒ **提交与分支都推了、PR 却没开**
    # （本轮端到端实测抓到的第二个 bug）。
    msg_path = repo_dir / ".git" / "DEPS_FLOOR_MSG"
    msg_path.write_text(msg, encoding="utf-8")
    body_path = repo_dir / ".git" / "DEPS_FLOOR_BODY"
    title = f"chore(deps): 依赖地板追到最新——{floors[0][0]} {floors[0][2]}"
    try:
        git(repo_dir, "add", "-A")
        git(repo_dir, "commit", "-q", "-F", str(msg_path))
        # ── 待发版段重刷（issue matrix-tools#350）──────────────────────
        # 地板 bump 落在**预写段之后**时，本次提交落在待发版段的区间内
        # ⇒ 生成器判据（各仓 CHANGELOG 未过期）当场多一处缺失 ⇒ 跨仓审计红
        # （实测已复发两次：obs#139 / obs#158）。
        # ⇒ 同 PR 内重刷该仓的待发版段（生成物，单独成一个只改 CHANGELOG.md 的提交）。
        ok_cl, cl_note = refresh_pending_changelog(repo_dir, repo)
        if not ok_cl:
            return False, f"{cl_note} ⇒ 跳过（不推一个会让跨仓审计红的 PR）"
        body_path.write_text(body.replace("<<CHANGELOG_NOTE>>", cl_note),
                             encoding="utf-8")
        if push:
            base_sha = git(repo_dir, "rev-parse", "origin/main")
            ok, note = push_with_fallback(repo_dir, org, repo, branch, base_sha, push_mode)
            if not ok:
                return False, f"推分支失败 ⇒ {note}（本地提交已留在分支 {branch}）"

        if not push:
            return True, f"已在本地提交（分支 {branch}，**未推远端**）"
        if not open_pr:
            return True, f"已在本地提交并推到分支 {branch}（未开 PR）"
        pr = subprocess.run(["gh", "pr", "create", "--repo", f"{org}/{repo}", "--base", "main",
                             "--head", branch, "--title", title, "--body-file", str(body_path)],
                            capture_output=True, text=True)
        existing = find_existing_pr(org, repo, branch)
        ok, note = classify_pr_create(pr.returncode, pr.stdout, pr.stderr, existing)
        if not ok:
            # 提交与分支已经推出去了，但 PR **真的**没开 ⇒ 算失败。报「成功」会让调用方
            # 以为这轮做完了，而矩阵里多了一个没人看的分支（本轮实测踩过）。
            return False, note
        return True, note
    finally:
        msg_path.unlink(missing_ok=True)
        body_path.unlink(missing_ok=True)


def find_existing_pr(org: str, repo: str, branch: str) -> str | None:
    """这个分支上**已经开着的 PR** 的 URL（没有 ⇒ None）。

    为什么需要（2026-12-12 实测）：推分支走 API 通道时**顺带把 PR 开了** ⇒
    随后的 `gh pr create` 必然撞「a pull request for branch X into main already
    exists」⇒ 不查就判红 ⇒ 明明 PR 已落地却记「0/5 个仓成功」。
    """
    p = subprocess.run(["gh", "pr", "list", "--repo", f"{org}/{repo}", "--head", branch,
                        "--state", "open", "--json", "url", "--jq", ".[0].url"],
                       capture_output=True, text=True)
    if p.returncode != 0:
        return None
    return (p.stdout or "").strip() or None


def classify_pr_create(rc: int, stdout: str, stderr: str, existing_pr: str | None) -> tuple[bool, str]:
    """PR 创建结果的判定：**已有 PR ⇒ 成功**；真失败 ⇒ 失败。

    为什么必须单独判定（2026-12-12 实测）：`--push-mode auto` 在 git push 失败时
    回退 API 通道，而 API 通道**顺带把 PR 开了** ⇒ 随后的 `gh pr create` 必然撞
    「already exists」⇒ 旧实现一律当失败 ⇒ 收尾打印「落地完成：0/5 个仓成功」
    ⇒ **成功口径不可信**（调用方按计数判成败 ⇒ 假红：PR 都在、工具却报全败）。

    三条判据：
    ① `gh pr create` 退出码 0 ⇒ 成功；
    ② 退出码非 0 但**该分支上确实有开着的 PR** ⇒ 也是成功（PR 已落地 ⇒ 报失败是误报）；
    ③ 两者都不成立 ⇒ 真失败（分支推了但没人看 ⇒ 必须报出来，不能吞）。
    """
    if rc == 0:
        return True, (stdout or "").strip()
    if existing_pr:
        return True, f"PR 已存在（推分支的 API 通道顺带开的）⇒ {existing_pr}"
    return False, (f"已推到分支，但**开 PR 失败** ⇒ {(stderr or stdout or '').strip()[:160]}")



def selftest_push_modes() -> int:
    """自测：**通道选择与回退**必须符合契约（带反证样本）。

    契约：
    - ``mode=api``  ⇒ 不许碰 git push，直接走 Git Data API；
    - ``mode=git``  ⇒ 只走 git push，失败就失败（**不许**偷偷回退）；
    - ``mode=auto`` ⇒ 先 git push，失败**回退** API（不许静默放弃）；
    - 基线与远端 main 不一致 ⇒ 拒绝（在陈旧基线上推分支会让 PR diff 混进无关变更）。

    变异验证（退回旧写法 ⇒ 自测必须转红）：
    - 「auto 失败不回退」⇒ ③ 转红；
    - 「api 模式也先试 git push」⇒ ① 转红；
    - 「基线不一致也放行」⇒ ④ 转红。
    """
    import shutil
    import tempfile

    # ⚠️ 必须 global：下面要把模块级 remote_main_sha 换成假实现 ⇒ 不声明的话
    # Python 把它当**局部**变量 ⇒ `orig_main_sha = remote_main_sha` 直接 UnboundLocalError。
    global remote_main_sha

    fails = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        if not ok:
            fails.append("%s%s" % (name, ("：" + detail) if detail else ""))

    def make_repo(td: str, name: str = "r", with_remote: bool = True) -> Path:
        """with_remote=True  ⇒ 有一个**可用**的 bare remote（git push 会成功）
        with_remote=False ⇒ 没有 remote（git push 必然失败 ⇒ 模拟传输层不可用）
        """
        d = Path(td) / name
        d.mkdir()
        subprocess.run(["git", "-C", str(d), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(d), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(d), "config", "user.name", "t"], check=True)
        (d / "f.txt").write_text("x\n", encoding="utf-8")
        # 一个**可用**的 bare remote（本地路径）⇒ git push 会成功
        # ⇒ 于是「api 模式到底有没有偷偷用 git push」变得可观测。
        bare = Path(td) / (name + "-remote.git")
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        subprocess.run(["git", "-C", str(d), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(d), "commit", "-q", "-m", "base"], check=True)
        if with_remote:
            subprocess.run(["git", "-C", str(d), "remote", "add", "origin", str(bare)], check=True)
            subprocess.run(["git", "-C", str(d), "push", "-q", "origin",
                            "HEAD:refs/heads/main"], check=True)
        return d

    orig_api = gh_push_branch.push_branch
    orig_main_sha = remote_main_sha
    seen = []

    def fake_api(*_a, **_k):
        seen.append("api")
        return {"branch": "br", "commit": "a" * 40, "files": 1}

    try:
        gh_push_branch.push_branch = fake_api
        with tempfile.TemporaryDirectory() as td:
            d = make_repo(td)
            base = git(d, "rev-parse", "HEAD")

            # ① mode=api ⇒ 必须走 API，且 git push 不该被调用
            #    （这个仓**没有** remote ⇒ git push 必然失败 ⇒ 若仍成功，只能是 API 兜住了）
            # 建出 br 分支并推到 bare remote ⇒ 之后 git push **会成功**
            # ⇒ 「api 模式有没有偷偷用 git push」才可观测（否则必然失败 ⇒ 断言没区分力）。
            subprocess.run(["git", "-C", str(d), "checkout", "-q", "-b", "br"], check=True)
            subprocess.run(["git", "-C", str(d), "push", "-q", "origin", "br"], check=True)
            # 删掉远端那个分支（本地分支留着无妨）⇒ bare 里没有 refs/heads/br
            subprocess.run(["git", "-C", str(d), "push", "-q", "origin", ":refs/heads/br"], check=True)
            seen.clear()
            ok, note = push_with_fallback(d, "o", "r", "br", base, "api")
            check("① mode=api 走 API 通道", ok and seen == ["api"], note)
            # 加强：api 模式下**不许碰 git push**（bare remote 是可用的 ⇒ 若偷偷推了会留下分支）
            bare_refs = git(d, "ls-remote", "--heads", "origin", check=False)
            check("①b mode=api 没有偷偷 git push", "refs/heads/br" not in bare_refs, bare_refs)

            # ② mode=git 且传输层不可用 ⇒ 必须失败，**且不许回退**
            #    用「没有 remote」的仓 ⇒ git push 必然失败（= 传输层不可用的形态）
            d_noremote = make_repo(td, name="r2", with_remote=False)
            seen.clear()
            ok, note = push_with_fallback(d_noremote, "o", "r", "br", base, "git")
            check("② mode=git 失败且不回退", (not ok) and seen == [], note)

            # ③ mode=auto 且传输层不可用 ⇒ 必须回退到 API 并成功
            seen.clear()
            ok, note = push_with_fallback(d_noremote, "o", "r", "br", base, "auto")
            check("③ mode=auto 回退到 API", ok and seen == ["api"], note)

            # ④ 基线与远端 main 不一致 ⇒ 拒绝（api 模式下不许 fetch）
            remote_main_sha = lambda _o, _r: "b" * 40
            ok, note = ensure_baseline(d, "o", "r", "api")
            check("④ 基线不一致 ⇒ 拒绝", (not ok) and "不一致" in note, note)

            # ⑥ auto 模式：fetch 之后仍与远端 main 不一致 ⇒ 拒绝
            remote_main_sha = lambda _o, _r: "c" * 40
            ok, note = ensure_baseline(d, "o", "r", "auto")
            check("⑥ fetch 后仍不一致 ⇒ 拒绝", (not ok) and "不一致" in note, note)

            # ⑤ 基线一致 ⇒ 放行（且说明里要说清是 API 核对的）
            subprocess.run(["git", "-C", str(d), "update-ref",
                            "refs/remotes/origin/main", base], check=True)
            remote_main_sha = lambda _o, _r: base
            ok, note = ensure_baseline(d, "o", "r", "api")
            check("⑤ 基线一致 ⇒ 放行", ok and "API 核对" in note, note)
    finally:
        gh_push_branch.push_branch = orig_api
        remote_main_sha = orig_main_sha

    if fails:
        print("❌ 自测失败：")
        for f in fails:
            print("   -", f)
        return 1
    print("✅ 推送通道自测通过（7 条断言：api 只走 API 且不碰 git push / git 模式不回退 / "
          "auto 会回退 / 基线不一致拒绝 / fetch 后仍不一致拒绝 / 基线一致放行）")
    return 0


# 入口冒烟声明（通用守卫 scripts/verify_cli_smoke.py 会真跑一次）
# ⚠️ 这组参数必须**无副作用**：--root 指向临时目录 ⇒ 读不到矩阵清单 ⇒ 直接退出，
#    **不克隆、不联网、不写文件**。
SMOKE_ARGS = ["--root", "@tmpdir"]


def selftest_changelog_refresh() -> int:
    """自测：地板 bump 落地后，**待发版段**必须被同 PR 重刷（issue matrix-tools#350）。

    判据是**端到端**：在临时仓里造出「预写段已存在 + bump 落在预写段之后」的
    形态（这正是线上复发形态），跑一遍 refresh_pending_changelog，断言：

      ① 重刷前生成器判据**红**（形态复现——不复现就没有判据）；
      ② 重刷后生成器判据**绿**（真实门禁口径：直接跑 gen_changelogs.py --check）；
      ③ 待发版段含本次 bump 的条目；
      ④ 重刷提交**只**改 CHANGELOG.md（生成器按「实际改了哪些文件」剔除
         零信息量提交，混进别的文件会让该判据失效）。

    **变异自证**：把重刷退化成 no-op ⇒ ② ③ ④ 全部转红。
    """
    import shutil
    import tempfile

    fails: list[str] = []

    def check(name: str, got, want) -> None:
        if got != want:
            fails.append("%s: got=%r want=%r" % (name, got, want))

    script = Path(__file__).resolve().parent / "gen_changelogs.py"
    tmp = Path(tempfile.mkdtemp(prefix="bump-cl-refresh-"))
    try:
        repo = tmp / "demo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
        (repo / "a.go").write_text("package a\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m",
                        "feat(x): 第一个功能"], check=True)
        subprocess.run(["git", "-C", str(repo), "tag", "-a", "v0.1.0", "-m", "v0.1.0"], check=True)
        # 预写 v0.2.0 待发版段（发版流程第一步）
        (repo / "CHANGELOG.md").write_text(
            gen_changelogs.render(repo, "demo", "v0.2.0"), encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m",
                        "docs(changelog): 预写 v0.2.0 段"], check=True)
        # 地板 bump 落在预写段**之后** ⇒ 生成器判据当场红
        (repo / "go.mod").write_text("module x\n\ngo 1.22\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m",
                        "chore(deps): 依赖地板追到最新——github.com/oekit/pkg v0.79.0"],
                       check=True)

        def run_check() -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, str(script), "--root", str(tmp),
                 "--repo", "demo", "--check"], capture_output=True, text=True)

        before = run_check()
        check("重刷前生成器判据红（复发形态复现）", before.returncode != 0, True)

        ok, note = refresh_pending_changelog(repo, "demo")
        check("重刷: 返回成功", ok, True)
        cl = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
        check("重刷: 待发版段含 bump 条目", "依赖地板追到最新" in cl, True)
        files = subprocess.run(
            ["git", "-C", str(repo), "show", "--pretty=", "--name-only", "HEAD"],
            capture_output=True, text=True).stdout.strip()
        check("重刷提交只改 CHANGELOG.md", files, "CHANGELOG.md")
        after = run_check()
        check("重刷后生成器判据绿", after.returncode, 0)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    if fails:
        print("❌ bump_dep_floors 待发版段重刷自测失败：")
        for f in fails:
            print(f"   - {f}")
        return 1
    print("✅ 待发版段重刷自测通过（复发形态复现 → 重刷 → 门禁由红转绿）")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="第一方依赖地板施作器（默认只报告）")
    ap.add_argument("--root", required=True, help="矩阵根目录（各仓克隆的父目录）")
    ap.add_argument("--org", default="oagentkit", help="组织名（默认 oagentkit）")
    ap.add_argument("--repo", action="append", default=[], help="只处理这些仓（可重复）")
    ap.add_argument("--apply", action="store_true", help="真的落地（改文件/提交/推分支/开 PR）")
    ap.add_argument("--no-pr", action="store_true", help="落地但不��� PR")
    ap.add_argument("--push-mode", choices=("git", "api", "auto"), default="auto",
                    help="推分支用哪条通道：git=只走传输层；api=只走 GitHub REST Git Data API"
                         "（**不依赖传输层**）；auto=先 git push，失败回退 API")
    ap.add_argument("--no-push", action="store_true",
                    help="落地但**不推远端**（本地试跑；隐含 --no-pr）")
    ap.add_argument("--api-report", action="store_true",
                    help="**不经本地克隆**的报告（go.mod 从 GitHub API 读）——CI 里用")
    ap.add_argument("--open-tracking-issue", action="store_true",
                    help="把落后的清单开/更新成跟踪 issue（去重：同名开着就更新它）")
    ap.add_argument("--tracking-repo", default="matrix-tools",
                    help="跟踪 issue 开在哪个仓（默认 matrix-tools）")
    args = ap.parse_args()

    # ⚠️ **不要**在这里写 `if args.selftest:` —— argparse **没有注册** `--selftest`
    # （自测走的是模块末尾 `if "--selftest" in sys.argv` 那条早期分支）⇒
    # 那句会抛 `AttributeError: 'Namespace' object has no attribute 'selftest'`
    # ⇒ **每一次正常调用都崩**（实测：schedule 的「Dep floor watch」巡检每小时红，
    #    而 CI 全绿 —— 因为 CI 只跑 --selftest 那条早期分支，从不走这里）。
    # ⇒ CLI 入口路径现在由 selftest 里的「入口不崩」断言守住。

    root = Path(args.root).resolve()
    repos = args.repo or matrix_repos(root)
    if not repos:
        print("❌ 矩阵清单读不到（matrix-tools/modules.json 与 versions.json 都没找到？）")
        return 1

    stamp = datetime.datetime.now().strftime("%Y%m%d")
    if args.api_report:
        report, unreadable = api_report(root, args.org, repos)
        if report:
            print(f"⚠️ 落后 {sum(len(s) for _r, s, _u in report)} 处，涉及 {len(report)} 个仓：\n")
            for repo, stale, unknown in report:
                print(f"  {repo}:")
                for path, cur, tgt in stale:
                    print(f"    {path}: {cur} → {tgt}")
                for path in unknown:
                    print(f"    {path}: 取不到最新版本（判不了，不动）")
                print()
        else:
            print("✅ 各仓第一方依赖地板都是最新的（无待抬）")
        if unreadable:
            print(f"ℹ️ 读不到 go.mod 的仓（跳过）：{', '.join(unreadable)}")
        if args.open_tracking_issue:
            print("=== 跟踪 issue ===")
            msg = open_tracking_issue(args.org, args.tracking_repo, report, unreadable)
            print("  " + msg)
            # 开/更新失败 ⇒ **非零退出**：静默失败比红更糟（门禁一旦开始骗人，
            # 就没人再看它了）。
            if msg.startswith(("创建失败", "更新失败")) or "失败" in msg:
                return 1
        return 0
    report: list[tuple[str, list[tuple[str, str, str]], list[str]]] = []
    total = 0
    for repo in repos:
        repo_dir = root / repo
        gomod = repo_dir / "go.mod"
        if not gomod.exists():
            continue
        try:
            text = gomod.read_text(encoding="utf-8")
        except Exception:
            continue
        requires = first_party_requires(text)
        if not requires:
            continue
        latest, unknown = latest_versions(list(requires), args.org)
        stale = stale_floors(requires, latest)
        if stale:
            total += len(stale)
            report.append((repo, stale, unknown))

    if not report:
        print("✅ 各仓第一方依赖地板都是最新的（无待抬）")
        return 0

    print(f"⚠️ 落后 {total} 处，涉及 {len(report)} 个仓：\n")
    for repo, stale, unknown in report:
        print(f"  {repo}:")
        for path, cur, tgt in stale:
            print(f"    {path}: {cur} → {tgt}")
        for path in unknown:
            print(f"    {path}: 取不到最新版本（判不了，不动）")
        print()

    if not args.apply:
        print("（只报告模式；加 --apply 落地）")
        return 0

    print("=== --apply：逐仓落地 ===")
    ok = 0
    for repo, stale, _unknown in report:
        repo_dir = root / repo
        try:
            good, why = apply_repo(repo_dir, repo, stale, args.org, stamp,
                                   not (args.no_pr or args.no_push),
                                   push=not args.no_push)
        except Exception as e:  # noqa: BLE001
            good, why = False, f"异常：{e}"
        print(f"  {repo}: {'✅' if good else '❌'} {why}")
        ok += 1 if good else 0
    print(f"\n落地完成：{ok}/{len(report)} 个仓成功")
    return 0


def selftest_tracking_issue() -> int:
    """自测：跟踪 issue 的**标题与正文**每轮都被更新（issue #285）。

    合成：已有一个开着的跟踪 issue（标题停在旧处数）+ 本轮读数（处数不同）
    ⇒ 断言 title 与 body 都按本轮读数重写，评论只留变更摘要。

    **变异自证**：把更新路径退回「只加评论」⇒ 本自测必须转红
    （edit 调用缺失 ⇒ 断言失败）——即这条自测对被测行为有牙齿。

    → 一句话说明（做了什么 / 没做什么）。
    """
    global _gh_run

    fails: list[str] = []

    def check(name: str, got, want) -> None:
        if got != want:
            fails.append(f"{name}: 期望 {want!r}，实得 {got!r}")

    prev_body = ("### textx\n"
                 "- `github.com/oekit/pkg`：`v0.70.0` → `v0.70.1`\n\n")
    calls: list[list[str]] = []

    class R:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake(args):
        calls.append(list(args))
        r = R()
        if args[:3] == ["gh", "issue", "list"]:
            r.stdout = json.dumps([{"number": 283,
                                     "title": f"{TRACKING_TITLE_PREFIX}：15 处"}])
        elif args[:3] == ["gh", "issue", "view"]:
            r.stdout = json.dumps({"body": prev_body})
        return r

    report = [("textx", [("github.com/oekit/pkg", "v0.70.0", "v0.70.1"),
                          ("github.com/oekit/logx", "v0.14.0", "v0.15.0")], [])]
    orig = _gh_run
    try:
        _gh_run = fake
        out = open_tracking_issue("oagentkit", "matrix-tools", report, [])
    finally:
        _gh_run = orig

    check("返回语含本轮处数", "2 处落后" in out, True)
    edits = [c for c in calls if c[:3] == ["gh", "issue", "edit"]]
    check("更新路径调用了 issue edit", len(edits), 1)
    if edits:
        e = edits[0]
        check("edit 传了新标题（处数随读数变）",
              e[e.index("--title") + 1], f"{TRACKING_TITLE_PREFIX}：2 处")
        b = e[e.index("--body") + 1]
        check("正文带取数时刻", "取数时刻：" in b, True)
        check("正文含本轮清单（旧处数不再残留）",
              ("v0.70.0" in b) and ("v0.15.0" in b), True)
        entry_lines = [ln for ln in b.splitlines() if ln.startswith("- ")]
        check("正文含全部落后项（2 条）", len(entry_lines), 2)
        check("正文条目带加粗版本标记", any("**" in ln for ln in entry_lines), True)
    comments = [c for c in calls if c[:3] == ["gh", "issue", "comment"]]
    check("评论只留摘要（一条）", len(comments), 1)
    if comments:
        cb = comments[0][comments[0].index("--body") + 1]
        check("评论含新增计数", "新增落后 1 处" in cb, True)
        check("评论不再承载完整清单（不含修复命令段）", "怎么修" not in cb, True)

    # 零落后：标题与正文照样更新，且**仍要发回执 + 关单**（不得回归）
    calls.clear()
    try:
        _gh_run = fake
        open_tracking_issue("oagentkit", "matrix-tools", [], [])
    finally:
        _gh_run = orig
    check("零落后也改标题与正文",
          any(c[:3] == ["gh", "issue", "edit"] for c in calls), True)
    check("零落后仍发回执",
          any(c[:3] == ["gh", "issue", "comment"] for c in calls), True)
    check("零落后仍关单",
          any(c[:3] == ["gh", "issue", "close"] for c in calls), True)

    if fails:
        print("❌ 跟踪 issue 更新自测失败：")
        for f in fails:
            print(f"   - {f}")
        return 1
    print("✅ 跟踪 issue 更新自测通过"
          "（标题随读数变 / 正文带取数时刻与最新清单 / 评论只留摘要 / 零落后仍回执关单）")
    return 0


# ---------------------------------------------------------------- 自测

def selftest_site_regen() -> int:
    """自测：站点生成物必须随地板一起重生产（issue matrix-tools#298）。

    合成一个带 site 生成器的 fixture 仓：
      - 生成器把 go.mod 里的 pkg 版本写进 site/src/reference/packages.md；
      - 跑一次 ⇒ 生成物出现且版本与 go.mod 一致；
      - 改 go.mod 再跑 ⇒ 生成物**跟着变**（否则等于「只跑一次、版本不跟随」＝没做）；
      - 生成器失败 ⇒ 必须判 False（调用方据此跳过该仓，不推红 PR）；
      - 没有生成器的仓 ⇒ 无事发生（ok=True）。

    **变异自证**：把 regen_site_artifacts 退化成「什么都不做」⇒ 本自测必须转红。
    """
    import shutil
    import tempfile
    fails: list[str] = []

    def check(name: str, got, want) -> None:
        if got != want:
            fails.append(f"{name}: 期望 {want!r}，实得 {got!r}")

    if not shutil.which("node"):
        print("⚠ 环境无 node ⇒ 站点生成物自测跳过（CI 有 node ⇒ 那条线上覆盖）")
        return 0

    gen = r"""#!/usr/bin/env node
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs'
const gomod = readFileSync('go.mod', 'utf8')
const m = gomod.match(/github.com\/oekit\/pkg (v[0-9.]+)/)
mkdirSync('site/src/reference', { recursive: true })
writeFileSync('site/src/reference/packages.md', 'pkg=' + (m ? m[1] : 'none') + '\n')
"""

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "site" / "scripts").mkdir(parents=True)
        (root / "site" / "scripts" / "gen_reference_pages.mjs").write_text(gen, encoding="utf-8")
        (root / "go.mod").write_text("module x\n\nrequire github.com/oekit/pkg v0.70.1\n",
                                     encoding="utf-8")
        ok, _note = regen_site_artifacts(root)
        out = root / "site" / "src" / "reference" / "packages.md"
        check("生成器跑得起来", ok, True)
        check("生成物出现且与 go.mod 一致",
              out.read_text(encoding="utf-8").strip() if out.exists() else "(缺)",
              "pkg=v0.70.1")
        (root / "go.mod").write_text("module x\n\nrequire github.com/oekit/pkg v0.71.0\n",
                                     encoding="utf-8")
        regen_site_artifacts(root)
        check("改 go.mod 后生成物跟着变",
              out.read_text(encoding="utf-8").strip() if out.exists() else "(缺)",
              "pkg=v0.71.0")
        (root / "site" / "scripts" / "gen_reference_pages.mjs").write_text("process.exit(1)\n",
                                                                         encoding="utf-8")
        ok3, note3 = regen_site_artifacts(root)
        check("生成器失败必须判 False（⇒ 跳过该仓，不推红 PR）", ok3, False)
        check("失败原因要带生成器路径", "gen_reference_pages.mjs" in note3, True)
        empty = root / "empty-repo"
        empty.mkdir()
        ok4, note4 = regen_site_artifacts(empty)
        check("无生成器 ⇒ ok=True", ok4, True)
        check("无生成器 ⇒ 说明要说清", "无站点生成物" in note4, True)

    if fails:
        print("❌ 站点生成物自测失败：")
        for f in fails:
            print(f"   - {f}")
        return 1
    print("✅ 站点生成物自测通过（生成物出现 / 随 go.mod 变 / 生成器失败判 False / 无生成器无事发生）")
    return 0


def selftest_gowork_off() -> int:
    """自测：逐仓 go 命令必须带 `GOWORK=off`（否则在多仓工作区里逐仓 build 假失败）。

    形态（假 go 探针，不依赖真 go）：把 PATH 前置一个假 `go` 脚本，它把自己看到的
    `GOWORK` 环境变量写进文件 ⇒ 断言 `go()` 真的跑了**且**真的带上了 GOWORK=off。

    为什么用探针而不是直接断言源码里有那行字：源码断言是**排版断言**
    （改个写法就假红 / 假绿），而探针验的是**行为**——
    「被测物存在且真被执行了」这一步也在同一处证掉
    （探针文件没被写出 ⇒ 判失败，而不是默默跳过）。

    **变异自证**：把 `go()` 里的 `GOWORK=off` 去掉 ⇒ 本自测必须转红。
    """
    import os
    import shutil
    import tempfile

    fails: list[str] = []

    def check(name: str, got, want) -> None:
        if got != want:
            fails.append(f"{name}: 期望 {want!r}，实得 {got!r}")

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        bindir = root / "bin"
        bindir.mkdir(parents=True)
        probe = bindir / "go"
        probe.write_text(
            "#!/bin/sh\n"
            "printf '%s' \"${GOWORK-<unset>}\" > \"$PROBE_OUT\"\n"
            "exit 0\n",
            encoding="utf-8")
        probe.chmod(0o755)
        out_file = root / "gowork_seen.txt"

        old_path = os.environ.get("PATH", "")
        old_out = os.environ.get("PROBE_OUT")
        os.environ["PATH"] = str(bindir) + os.pathsep + old_path
        os.environ["PROBE_OUT"] = str(out_file)
        try:
            go(root, "build", "./...")
        finally:
            os.environ["PATH"] = old_path
            if old_out is None:
                os.environ.pop("PROBE_OUT", None)
            else:
                os.environ["PROBE_OUT"] = old_out

        seen = out_file.read_text(encoding="utf-8") if out_file.exists() else "(探针没被执行)"
        check("go() 真的被执行了（探针写出了文件）", out_file.exists(), True)
        check("go() 注入 GOWORK=off", seen, "off")

    if fails:
        print("❌ GOWORK=off 自测失败：")
        for f in fails:
            print(f"   - {f}")
        return 1
    print("✅ GOWORK=off 自测通过（go() 被执行且带 GOWORK=off）")
    return 0


def selftest() -> int:
    fails: list[str] = []

    def check(name: str, got, want) -> None:
        if got != want:
            fails.append(f"{name}: 期望 {want!r}，实得 {got!r}")

    # PR 创建判定（2026-12-12 实测修复点）：已有 PR ⇒ 成功，别报「0/5 落地」
    ok_exist, note_exist = classify_pr_create(
        1, "", 'a pull request for branch "chore/deps-floor-20261212" into branch "main" already exists',
        "https://github.com/oagentkit/queue/pull/170")
    check("PR 已存在判成功", ok_exist, True)
    check("PR 已存在给出 URL", "pull/170" in note_exist, True)
    ok_fail, note_fail = classify_pr_create(1, "", "boom", None)
    check("真失败判失败", ok_fail, False)
    check("真失败带原因", "boom" in note_fail, True)
    ok_created, _ = classify_pr_create(0, "https://github.com/oagentkit/queue/pull/171", "", None)
    check("创建成功判成功", ok_created, True)

    # 版本比较：必须按数字比（字符串比较会把 v0.9.0 判成大于 v0.10.0）
    check("v0.9.0 < v0.10.0", version_lt("v0.9.0", "v0.10.0"), True)
    check("v0.10.0 > v0.9.0", version_lt("v0.10.0", "v0.9.0"), False)
    check("相等不算落后", version_lt("v0.31.0", "v0.31.0"), False)
    check("解析不了判不了", version_lt("abc", "v1.0.0"), None)

    # 第一方筛选
    check("oagentkit 模块算第一方", split_module("github.com/oagentkit/guardx"), ("oagentkit", "guardx"))
    check("oekit 基座算第一方", split_module("github.com/oekit/pkg"), ("oekit", "pkg"))
    check("第三方不算", split_module("github.com/cloudwego/eino"), None)
    check("非 github 路径不算", split_module("golang.org/x/sync"), None)

    # 落后判定
    req = {"github.com/oagentkit/guardx": "v0.15.0", "github.com/oekit/pkg": "v0.31.0"}
    latest = {"github.com/oagentkit/guardx": "v0.17.0", "github.com/oekit/pkg": "v0.31.0"}
    check("只挑出落后的", stale_floors(req, latest),
          [("github.com/oagentkit/guardx", "v0.15.0", "v0.17.0")])
    check("取不到目标版本就不产出", stale_floors(req, {}), [])

    # go.mod 解析：事实层要同时认「单行 require」与「require 块」两种形态
    single = "module x\n\ngo 1.26.0\n\nrequire github.com/oekit/pkg v0.20.0\n"
    block = ("module x\n\ngo 1.26.0\n\nrequire (\n\tgithub.com/oekit/concurrency v0.19.0\n)\n")
    check("单行 require 认得出", first_party_requires(single), {"github.com/oekit/pkg": "v0.20.0"})
    check("require 块认得出", first_party_requires(block),
          {"github.com/oekit/concurrency": "v0.19.0"})
    mixed = single + "\nrequire (\n\tgithub.com/oekit/logx v0.8.0\n)\n"
    check("两种形态同时认", len(first_party_requires(mixed)), 2)

    # go 指令解析（#210）：抬依赖会顶高 go 指令，ci.yml 的 go-version 输入必须同 PR 同步
    check("go 指令三段认得出", go_directive_of(single), "1.26.0")
    check("go 指令两段认得出", go_directive_of("module x\n\ngo 1.26\n"), "1.26")
    check("缺指令回退 1.16（Go 语义）", go_directive_of("module x\n"), "1.16")
    ci_old = "jobs:\n  call:\n    uses: oagentkit/.github/.github/workflows/go-ci.yml@main\n    with:\n      go-version: '1.24'\n"
    ci_new, n_sub = re.subn(r"(go-version:\s*['\"])1\.24(['\"])",
                            r"\g<1>1.26\g<2>", ci_old)
    check("ci.yml go-version 锚点可替换", n_sub == 1 and "go-version: '1.26'" in ci_new,
          n_sub)

    # ⚠️ **CLI 入口路径必须能走通**（2026-11-01 实测事故）
    #
    # 形态：`main()` 里写了 `if args.selftest:`，而 argparse **从没注册** `--selftest`
    # ⇒ 每次**正常调用**都抛 `AttributeError` ⇒ schedule 的「Dep floor watch」巡检
    #   **每小时红**；而 CI 全绿 —— 因为 CI 只跑 `--selftest` 那条早期分支
    #   （`if "--selftest" in sys.argv`），**从不走 main()** ⇒ CI 对 CLI 入口零覆盖。
    # ⇒ 这里用 subprocess 真跑一次「正常调用」，断言它**没有崩**。
    #    判定口径：不看退出码（业务失败也是 1），看输出里有没有 Traceback / AttributeError。
    import subprocess
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--root", td, "--api-report"],
            capture_output=True, text=True)
    cli_out = (proc.stdout or "") + (proc.stderr or "")
    check("CLI 入口不崩（输出无 Traceback）", "Traceback" in cli_out, False)
    check("CLI 入口不崩（输出无 AttributeError）", "AttributeError" in cli_out, False)
    check("CLI 入口走到了业务逻辑（矩阵清单读不到）",
          "矩阵清单读不到" in cli_out, True)

    if fails:
        print("❌ bump_dep_floors 自测失败：")
        for f in fails:
            print(f"   - {f}")
        return 1
    rc = selftest_tracking_issue()
    if rc != 0:
        return rc
    rc = selftest_push_modes()
    if rc != 0:
        return rc
    rc = selftest_site_regen()
    if rc != 0:
        return rc
    rc = selftest_gowork_off()
    if rc != 0:
        return rc
    rc = selftest_changelog_refresh()
    if rc != 0:
        return rc
    print("✅ bump_dep_floors 自测通过"
          "（版本按数字比 / 第一方筛选 / 落后判定 / go.mod 两种 require 形态 / CLI 入口不崩"
          " / 地板 bump 后待发版段重刷）")
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        raise SystemExit(selftest())
    raise SystemExit(main())
