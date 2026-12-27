#!/usr/bin/env python3
"""从 git 历史生成 CHANGELOG.md。

## 为什么要有这个

CONTRIBUTING 的「矩阵卫生」要求各仓 `CHANGELOG.md` 在场且不过期，但 13 个模块仓
**一个都没有**（AGENTS.md 倒是都有，所以那条要求只塌了一半）。

手写 13 份 changelog 不现实：每个仓十几个版本，人工整理既慢又会漏。
但仓库的 **commit message 已经很规范**——全矩阵统一用 conventional commits
前缀（`feat(x):` / `fix(x):` / `chore(deps):` / `refactor!(x):` …），
而且每个版本都是 annotated tag，tag 就是天然的版本边界。

所以：本脚本按 tag 切段，每段取该段内的 commit，按 conventional commit 分类渲染，
格式对齐 `oekit/pkg` 的既有写法（带日期的 `## [vX.Y.Z] — YYYY-MM-DD` 段落 +
`### feat(scope)：标题` 小标题 + 要点列表）。

## 边界与已知限制

- **只覆盖 tag 之后的 commit**：没有 tag 的提交不会被收录。这是刻意的——
  changelog 记的是「发出去的东西」。
- **同 commit 多个 tag**：某些仓连着两个 tag 指向同一 commit（改版本号重打），
  这时后一个 tag 的区间为空，渲染成「无内容变更」，不编造条目。
- **不解析 issue 链接**：commit 里的 `(#13)` 原样带出，不去猜 issue URL。
- **首次生成会覆盖已有文件**：用 `--out` 指定路径；`--check` 只比对不写。

## `--check` 的判据：两级覆盖（不是逐字节相等）

逐字节相等会**逼人删掉手写发布说明**——手写的迁移步骤、补充说明在重生成结果里没有
对应行，于是「不一致」⇒ 人只能把手写内容删掉，或者干脆不写。而发布说明的价值恰恰
常常在这些**生成器写不出来**的内容上（issue matrix-tools#41）。

所以 `--check` 默认判「**覆盖**」：

- 提交版**可以更丰富**（多出来的手写内容不算问题）；
- **缺内容仍然是红的**（漏版本段 / 漏条目 / 漏正文都红）；
- **顺序仍然守**（按顺序做子序列匹配）⇒「段落张冠李戴」「条目顺序错乱」仍会被发现。

`--check --strict` 保留**逐字节相等**模式（守住格式一致性），默认不启用。

⚠️ 这道门禁只看「内容在不在」，**生成器自己算错**它看不见——那正是独立 oracle
`verify_changelog_coverage.py`（直接扫原始 git 历史）存在的理由。

用法:
    gen_changelogs.py --repo agent --root /path/to/oagentkit
    gen_changelogs.py --repo agent --root ... --next-version v0.6.1   # 预写待发版段
    gen_changelogs.py --repo agent --root ... --out /tmp/CHANGELOG.md
    gen_changelogs.py --repo agent --root ... --check   # 覆盖判据，不写
    gen_changelogs.py --repo agent --root ... --check --strict   # 逐字节相等

退出码: 0 = 成功 / --check 通过；1 = --check 发现缺失或出错。
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

# conventional commit：type(scope)!: subject
# ⚠️ 叹号位置有两种写法，都要认：
#   - 标准：feat(api)!: ...      （叹号在 scope 之后）
#   - 本矩阵实际在用：refactor!(agent): ...  （叹号在 scope 之前）
# 只认标准写法时，仓库里大量 refactor!/feat! 提交会退化成裸 bullet——
# 看着像「没分类」，实质是解析失败。
CC_RE = re.compile(
    r"^(?P<type>[a-z]+)(?P<bang1>!)?(?:\((?P<scope>[^)]*)\))?(?P<bang2>!)?:\s*(?P<subject>.+)$"
)

# 本矩阵的**派单流程**强制要求 PR 标题带 `[round-N] ` 前缀（round 账本靠它记账），
# 于是几乎每个 commit 的 subject 都长这样：`[round-2] feat(mcp): 自检原语`。
#
# ⚠️ 这个前缀会让 CC_RE **匹配失败** → render_entry 走 other 分支 → 返回空 body
# → **整个 commit body 静默丢失**（实测：body_lines=[]，而去掉前缀后是
# ['正文第一行','正文第二行']）。同时 type 退化成 other → 标题失去小节层级。
#
# 所以解析前**只剥离前缀**，再走 conventional commit 解析。body 照常保留。
#
# 为什么要「只剥离」而不是放宽 CC_RE：`[round-2] feat(mcp): x` 里 type 是 `feat`、
# scope 是 `mcp`、subject 是 `x` —— 与 `feat(mcp): x` 完全同构。前缀是**编排标记**，
# 不属于 conventional commit 本身，剥离它才是符合语义的解析。
ROUND_PREFIX_RE = re.compile(r"^\s*\[round-[^\]]*\]\s*")

# GitHub squash merge 给 subject 加的 PR 号后缀「(#N)」。
#
# ⚠️ 这个定义曾一度**丢失**（`strip_pr_suffix` 引用了它但没定义）——
# 模块 import 不报错（模块级不求值），只在**调用时**才 NameError ⇒ 潜伏的 P0。
# 凡是被函数引用的模块级常量，都要有「引用即定义」的检查。
PR_SUFFIX_RE = re.compile(r"\s*\(#\d+\)\s*$")

# 剥离 round 前缀后仍不匹配 conventional commit 的 subject —— 这类提交要**保留 body**。
#
# 旧实现在这里直接 `return "other", subject, []`：body 被丢弃 ⇒ 发布说明的正文
# （迁移步骤、代码块、判据锚点）整段消失，而**没有任何门禁能发现**——
# 门禁比的正是「丢 body 之后的结果」。
#
# 现在：解析不出 type 时，body 照常渲染（other 桶渲染时带上 body）。
OTHER_BODY_RENDERED = True

# 哪些类型值得单独起小标题（其余压成一行要点）
HEADING_TYPES = {"feat", "fix", "perf", "refactor", "security"}

# 类型 → 中文小标题
TYPE_LABEL = {
    "feat": "新增",
    "fix": "修复",
    "perf": "性能",
    "refactor": "重构",
    "docs": "文档",
    "test": "测试",
    "build": "构建",
    "chore": "杂务",
    "ci": "CI",
    "style": "格式",
    "security": "安全",
    "revert": "回滚",
}

VERSION_ORDER_HINT = "v"


# 入口冒烟声明（通用守卫 scripts/verify_cli_smoke.py 会真跑一次）
# ⚠️ 这组参数必须**无副作用**、且能让脚本**真正走完入口**（不能只让 argparse 早退）。
SMOKE_ARGS = ["--repo", "agentkit", "--root", "@repo", "--out", "@tmpdir/CHANGELOG.md", "--check"]

def run(cmd: list[str], cwd: Path) -> str:
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


def semver_key(tag: str) -> tuple:
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)(?:-(.+))?$", tag)
    if not m:
        return (0, 0, 0, 0, "")
    maj, mi, pa, pre = m.groups()
    return (int(maj), int(mi), int(pa), 0 if pre else 1, pre or "")


def tags_in_order(repo_dir: Path) -> list[str]:
    out = run(["git", "tag", "--list"], repo_dir)
    tags = [t.strip() for t in out.splitlines() if re.match(r"^v\d+\.\d+\.\d+", t.strip())]
    return sorted(tags, key=semver_key, reverse=True)


def tag_date(repo_dir: Path, tag: str) -> str:
    out = run(["git", "log", "-1", "--format=%cs", tag], repo_dir).strip()
    return out or "未知日期"


def head_date(repo_dir: Path) -> str:
    out = run(["git", "log", "-1", "--format=%cs", "HEAD"], repo_dir).strip()
    return out or "未知日期"


def commits_between(repo_dir: Path, prev: str | None, cur: str) -> list[dict]:
    rng = f"{prev}..{cur}" if prev else cur
    out = run(["git", "log", "--format=%H%x1f%s%x1f%b%x1e", rng], repo_dir)
    items = []
    for chunk in out.split("\x1e"):
        chunk = chunk.strip("\n")
        if not chunk.strip():
            continue
        parts = chunk.split("\x1f")
        if len(parts) < 2:
            continue
        sha, subject = parts[0].strip(), parts[1].strip()
        body = parts[2].strip() if len(parts) > 2 else ""
        items.append({"sha": sha, "subject": subject, "body": body})
    return items


def is_changelog_only(repo_dir: Path, sha: str) -> bool:
    """该提交是否**只**改了 CHANGELOG.md。

    为什么要判这个：CHANGELOG.md 由本脚本生成，于是「补 CHANGELOG」这个提交
    本身会落进版本段里——而它对读者零信息量（发布说明里写「发布说明已更新」）。

    更要命的是它让「预写 → 提交 → 打 tag」流程**自相矛盾**（实测）：
      - 预写时 HEAD 还没有那个提交 → 段里没有它
      - 提交后再重生成 → 那个提交已在区间里 → 段里多出它
    两者不一致 → `.github` 的「各仓 CHANGELOG 未过期」门禁（按 tag 切段重生成
    后与提交版逐字节比对）永远红，且**越修越红**。

    所以版本段内排除「只改 CHANGELOG.md」的提交。判据用**实际改了哪些文件**
    （不看 subject 文案）——文案会变，文件不会。
    """
    files = run(["git", "show", "--pretty=", "--name-only", sha], repo_dir)
    names = [ln.strip() for ln in files.splitlines() if ln.strip()]
    return names == ["CHANGELOG.md"]


def is_merge_commit(repo_dir: Path, sha: str) -> bool:
    """该提交是否是 merge commit（两个以上父提交）。"""
    parents = run(["git", "log", "-1", "--format=%P", sha], repo_dir).split()
    return len(parents) > 1


def filter_changelog_only(repo_dir: Path, commits: list[dict]) -> list[dict]:
    """从版本段里剔除两类零信息量的提交：

    1. **只改 CHANGELOG.md** 的提交（见 is_changelog_only 注释）；
    2. **merge commit**——「Merge pull request #N from …」对读者零信息量，
       它引入的 PR 的各个 commit 本来就单列在段里了；
    3. **空 diff 提交**——git show --name-only 对零差异返回空列表，提交本身
       没改任何文件（实测：PR squash 时 CHANGELOG 内容与父提交完全一致，
       GitHub 允许 squash 出空提交；subject/作者照写）。落进版本段就是一条
       「预写 v0.9.3 待发版段」正文重复两遍、且 tag 快照与重生成永远对不上。

    剔除 merge commit 还有第二个作用：让「预写 → 提交 → 打 tag」流程与
    「走 PR 合并后再打 tag」两种打法**产出同一份 CHANGELOG**——
    走 PR 会多一个 merge commit 落进段里（实测差一行），
    而 tag 快照必须是「预写时看到的那份」，两者必须逐字节一致。
    """
    out = []
    for c in commits:
        if is_changelog_only(repo_dir, c["sha"]):
            continue
        if is_merge_commit(repo_dir, c["sha"]):
            continue
        if is_empty_commit(repo_dir, c["sha"]):
            continue
        out.append(c)
    return out


def is_empty_commit(repo_dir: Path, sha: str) -> bool:
    """该提交是否零差异（没改任何文件）。

    实测形态：prewrite 分支被两个 PR 先后 squash、内容一致时，第二个 squash
    产出空提交（GitHub 允许）。git show --pretty= --name-only 返回**空**——
    is_changelog_only 的 names == ["CHANGELOG.md"] 判 False，空提交就会
    混进版本段（promptx v0.9.3 段折叠实例，2026-11-10）。
    """
    files = run(["git", "show", "--pretty=", "--name-only", sha], repo_dir)
    return not files.strip()


def dedent_body(body: str) -> list[str]:
    """去掉 git log --format=%b 给续行加的 4 空格缩进。

    不去的话，commit body 里的 markdown 表格会被缩成代码块——
    `| 熔断 | ... |` 变成 `    | 熔断 | ... |`，渲染出来完全不是表格。
    """
    lines = [ln.rstrip() for ln in body.splitlines() if ln.strip()]
    if not lines:
        return []
    # 只对「看起来是 git 续行缩进」的公共前缀生效：4 空格
    while lines and all(ln.startswith("    ") or not ln.strip() for ln in lines):
        lines = [ln[4:] if ln.startswith("    ") else ln for ln in lines]
    return lines


def drop_subject_echo(lines: list[str], subject: str) -> list[str]:
    """去掉 body 开头与 subject 重复的那一行。

    本矩阵的 commit 写法常见是「subject + 空行 + `* subject` + 空行 + 正文」
    ——body 的第一行是 subject 的 markdown 复述。渲染时若不去掉，
    版本段里会出现同一句话两遍（标题一次、正文一次）。

    判据是**去掉 markdown 列表符后与 subject 文字相同**，不看具体写法
    （`* feat(x): y` / `- feat(x): y` / `feat(x): y` 都算）。
    """
    if not lines or not subject:
        return lines
    # ⚠️ 要去**连续多行**，不能只去首行：实测 2026-10-20 有 commit 的 body 开头
    # 是**两行**都重复（第一行带 `* `、第二行不带）：
    #     * chore(deps): 依赖地板升到「历史最新 + 0.1.0」
    #     chore(deps): 依赖地板升到「历史最新 + 0.1.0」
    # 只去首行会留下一行冗余（实测 10 个仓各 1 处）。
    idx = 0
    while idx < len(lines):
        cand = lines[idx].strip()
        if not cand:
            break
        bare = cand
        for mark in ("* ", "- ", "+ "):
            if bare.startswith(mark):
                bare = bare[len(mark):].strip()
                break
        if not _echo_equals(bare, subject):
            break
        idx += 1
    if idx == 0:
        return lines
    return lines[idx:]


def _echo_equals(bare: str, subject: str) -> bool:
    """body 的一行是否与 subject 等值（去掉列表符 / round 前缀 / PR 号后缀后）。"""
    if not bare or not subject:
        return False
    # body 的 echo 是**完整 conventional commit 格式**（`feat(mcp): xxx`），
    # 而 subject 是**剥离后**的文字（`xxx`）——两者不可直接比较。
    # 判据：把该行按 conventional commit 解析，取其 subject 部分再比。
    head_subject = bare
    m2 = CC_RE.match(ROUND_PREFIX_RE.sub("", bare))
    if m2:
        head_subject = strip_pr_suffix(m2.group("subject").strip())
    target = subject.strip()
    # 比较时两边都去掉 PR 号后缀——body 里那句是**合并前**写的，
    # 可能还没有 GitHub 强加的「(#N)」。
    return (bare == target
            or strip_pr_suffix(bare) == strip_pr_suffix(target)
            or head_subject == target
            or strip_pr_suffix(head_subject) == strip_pr_suffix(target))



def strip_pr_suffix(subject: str) -> str:
    """去掉 subject 末尾的 GitHub PR 号后缀「(#N)」。

    为什么必须去：GitHub 的 **squash merge** 会把 PR 内的 commit 合成一个，
    并把 subject 改写成「<PR 标题> (#N)」。于是：

      - 预写待发版段时（`--next-version`）看到的是 PR **head** 的 subject，
        没有「(#N)」；
      - 事后重生成时（按 tag 切段）看到的是 squash 后 commit 的 subject，
        带「(#N)」。

    两者不一致 ⇒ tag 快照里的 CHANGELOG 与 main 上的**逐字节不同**
    ⇒ `.github` 的「各仓 CHANGELOG 未过期」门禁永远红，且**每次发版必红**
    （实测 2026-10-20：agentkit v1.8.16 段标题与重生成结果差一个「(#25)」）。

    在**渲染层**统一去掉后缀 ⇒ 预写与事后重生成必然一致，
    与「用哪种合并策略」解耦。

    顺带的好处：PR 号对读发布说明的人零信息量（得去 GitHub 上查才知道是什么），
    去掉后标题更干净。
    """
    return PR_SUFFIX_RE.sub("", subject).strip()


def render_entry(c: dict) -> tuple[str, str, list[str]]:
    """→ (type, heading, body_lines)

    body **原样保留**，不逐行加 "- " 前缀——commit body 本身已是 markdown
    （列表、表格、代码块），再套一层 "- " 会把表格和代码块拆坏。
    """
    raw = c["subject"]
    # 剥离派单流程的 `[round-N] ` 编排前缀（只剥前缀，body 与 subject 其余部分不动）
    raw = ROUND_PREFIX_RE.sub("", raw)
    m = CC_RE.match(raw)
    if not m:
        # 解析不出 conventional commit 时**仍要保留 body**——
        # 旧实现在这里返回空 body，正文（迁移步骤/代码块/判据锚点）整段消失，
        # 而没有任何门禁能发现（门禁比的正是丢 body 后的结果）。
        return ("other", strip_pr_suffix(raw),
                drop_subject_echo(dedent_body(c["body"]), strip_pr_suffix(raw)))
    ctype = m.group("type")
    scope = m.group("scope") or ""
    bang = "!" if (m.group("bang1") or m.group("bang2")) else ""
    subject = strip_pr_suffix(m.group("subject").strip())
    label = TYPE_LABEL.get(ctype, ctype)
    head = f"{label}({scope}){bang}：{subject}" if scope else f"{label}：{subject}"
    body = drop_subject_echo(dedent_body(c["body"]), subject)
    return ctype, head, body


# 版本段标题行：`## [vX.Y.Z]` / `## [vX.Y.Z-rc.1]`——发布层（semver_key /
# release.py 的 _MAIN_TAG_RE / repo_meta.MAIN_TAG_RE）明确支持预发布版本 ⇒
# 段头识别必须同样认预发布后缀；否则预写的 vX.Y.Z-rc.N 待发版段会被
# pending_version / _section_spans 漏掉 ⇒ 无参重生成把它吞掉（护栏失效）、
# --check 必红、refresh_pending_section 报「无待发版段」。
SECTION_HEADING_RE = re.compile(r"^## \[(v\d+\.\d+\.\d+(?:-[0-9A-Za-z.\-]+)?)\]", re.M)


def pending_version(repo_dir: Path, repo: str) -> str | None:
    """提交版 CHANGELOG 的**待发版段**版本号（若有）。

    发版流程是「预写 → 提交 → 打 tag」：预写段先落到 main，tag 是**之后**才打的。
    于是从预写到打 tag 之间，CHANGELOG 的首段版本号 **高于** 最高 tag。

    判据：首段版本号 > 最高 tag（按 semver 比较）。
    —— 只认**最高**的那一段，且必须严格高于最高 tag（已发布段不可能高于 tag）。

    为什么需要它：`--check` 用「按 tag 切段重生成」的结果与提交版逐字节比对，
    而重生成**只认已存在的 tag** ⇒ 预写段在重生成结果里不存在 ⇒ 门禁必红。
    且这个红是**必然**的（发版流程本身要求的），不是缺陷。
    """
    out = Path(repo_dir) / "CHANGELOG.md"
    if not out.exists():
        return None
    secs = [m.group(1) for m in
            SECTION_HEADING_RE.finditer(out.read_text(encoding="utf-8"))]
    if not secs:
        return None
    tags = tags_in_order(repo_dir)
    if not tags:
        return None
    top = max(secs, key=semver_key)
    if semver_key(top) > semver_key(tags[0]):
        return top
    return None

def resolve_next_version(repo_dir: Path, repo: str, requested: str | None = None) -> tuple[str | None, bool]:
    """决定重生成时用哪个版本号作为「待发版段」。→ (版本号, 是否自动识别到的)。

    抽成独立函数是为了让**主流程与自测走同一条路**——
    自测里直接调 main() 会牵扯 argparse，而这条规则本身很容易被改坏。

    规则：
    - 显式给了 `--next-version` → 用它（调用者明确要写哪一段）。
    - 没给 → **自动识别提交版里已有的待发版段**（预写了但还没打 tag 的那一段），
      保住它。无参重生成因此**不会吞掉别人的预写成果**。
    """
    if requested:
        return requested, False
    detected = pending_version(repo_dir, repo)
    return detected, bool(detected)


def _section_spans(text: str) -> list[tuple[str, int, int]]:
    """文本里的版本段 → [(版本号, 起始行号, 结束行号))（行区间**含**标题行）。

    结束行号 = 下一个版本段标题行号（末段到文末）。
    """
    lines = text.splitlines()
    idxs = [i for i, ln in enumerate(lines) if SECTION_HEADING_RE.match(ln)]
    out: list[tuple[str, int, int]] = []
    for n, i in enumerate(idxs):
        j = idxs[n + 1] if n + 1 < len(idxs) else len(lines)
        m = SECTION_HEADING_RE.match(lines[i])
        out.append((m.group(1), i, j))
    return out


def _merge_section_body(expected_body: list[str], committed_body: list[str]) -> list[str]:
    """把「生成器产出的段正文」与「提交版的段正文」合成一份。

    规则（为什么这么合）：

    - **生成器产出在前**：生成器产出的行**按原序**全保留 ⇒ 覆盖判据必然绿
      （提交版必须覆盖生成器产出，且相对顺序不能乱）；
    - **提交版多出来的行追加在段尾**：那些行是**手写补充**（生成器产不出来），
      追加而不是丢弃 ⇒ 手写发布说明不会被自动重刷抹掉。

    ⚠️ 为什么不用「按行 difflib 合并」：本仓版本段里，地板 bump 这类提交的正文
    **模板高度相似**（同一张表、同一段「为什么」），行级 diff 会把它们互相错配
    ⇒ 合出来的段里生成器的行**不再按原序** ⇒ 覆盖判据反而判红。
    「生成器产出在前 + 手写行追加在尾」是唯一能同时满足
    「顺序不乱」「手写不丢」的合成方式。
    """
    exp_norm = {_norm_line(l) for l in expected_body if l.strip()}
    extras = [l for l in committed_body
              if l.strip() and _norm_line(l) not in exp_norm]
    return list(expected_body) + extras


def refresh_pending_section(repo_dir: Path, repo: str) -> tuple[str, str]:
    """把该仓的**待发版段**重刷到「含当前 HEAD」的状态。→ (状态, 说明)。

    状态 ∈ {"refreshed", "noop", "error"}。

    ## 为什么需要（issue matrix-tools#350）

    「待发版段」是**预写**出来的（发版流程第一步），而预写之后落地的任何提交
    ——尤其是依赖地板 bump（只改 go.mod/go.sum、正文很长）——都落在该段的区间内
    ⇒ 生成器判据（各仓 CHANGELOG 未过期）当场多一处缺失 ⇒ 跨仓审计红。
    实测**已复发两次**（obs#139 / obs#158），每次都让 oagentkit/.github 的
    matrix-docs job 红、连带停摆整个矩阵的跨仓审计约 10 小时。

    根因不是「地板 bump 写了不该写的 CHANGELOG 条目」——那条纪律是对的；
    缺的是配套的「刷新待发版段」动作。本函数就是那个动作。

    ## 两条边界

    - **没有待发版段就不生成**：待发版段由发版的 `prewrite` 开段，
      本函数不越权开段（凭空补出来的段会让发版流程的段范围算错）；
    - **只改 CHANGELOG.md**：生成器按「实际改了哪些文件」剔除零信息量提交，
      混进别的文件会让该判据失效。
    """
    out = Path(repo_dir) / "CHANGELOG.md"
    if not out.exists():
        return "noop", "无 CHANGELOG.md（本仓不产 CHANGELOG，不生成）"
    pending = pending_version(repo_dir, repo)
    if not pending:
        return "noop", ("无待发版段（待发版段由发版的 prewrite 生成，"
                        "不越权开段）")
    committed = out.read_text(encoding="utf-8")
    expected = render(repo_dir, repo, pending)
    c_spans = {v: (s, e) for v, s, e in _section_spans(committed)}
    e_spans = {v: (s, e) for v, s, e in _section_spans(expected)}
    if pending not in c_spans or pending not in e_spans:
        return "error", (f"待发版段定位失败（提交版段={sorted(c_spans)} / "
                         f"生成器段={sorted(e_spans)} / 目标={pending}）⇒ 不动")
    c_start, c_end = c_spans[pending]
    e_start, e_end = e_spans[pending]
    c_lines = committed.splitlines()
    e_lines = expected.splitlines()
    c_body = c_lines[c_start + 1:c_end]
    e_body = e_lines[e_start + 1:e_end]
    if c_body == e_body:
        return "noop", f"待发版段 {pending} 已是最新（无缺失）"
    merged = _merge_section_body(e_body, c_body)
    new_lines = c_lines[:c_start + 1] + merged + c_lines[c_end:]
    new_text = "\n".join(new_lines) + ("\n" if committed.endswith("\n") else "")
    if new_text == committed:
        return "noop", f"待发版段 {pending} 已是最新（无缺失）"
    out.write_text(new_text, encoding="utf-8")
    added = len(merged) - len(c_body)
    kept = len(merged) - len(e_body)
    return "refreshed", (f"已重刷待发版段 {pending}"
                         f"（补 {added} 行；保留手写补充 {kept} 行）")


def render(repo_dir: Path, repo: str, next_version: str | None = None) -> str:
    # 区间必须**升序**计算：tag 区间的定义是「上一个更旧的 tag .. 这个 tag」。
    # 若从最新 tag 倒着算，prev=None 会退化成「该 tag 的全部可达历史」，
    # 于是最新版本段里塞进整个仓的初始提交，而次新版本段反而是空的。
    asc = sorted(tags_in_order(repo_dir), key=semver_key)
    segments: list[tuple[str, str | None, list[dict]]] = []
    prev = None
    for tag in asc:
        # 区间划分用**未过滤**的提交列表（tag 边界是发版事实，不能被过滤改写），
        # 只在**渲染段内容**时剔除「只改 CHANGELOG.md」的提交。
        segments.append((tag, prev, commits_between(repo_dir, prev, tag)))
        prev = tag
    # 输出按版本倒序（CHANGELOG 惯例：最新在上）
    segments.reverse()

    # 待发版段：把「上一个 tag 之后的提交」预写成下一个版本的版本段。
    # 没有它，「先提交 CHANGELOG 再打 tag」的打法下 tag 快照里永远没有自己那段
    # （生成器只认已存在的 tag → 鸡生蛋）。带上它，发版顺序就能改成
    #   gen_changelogs.py --next-version vX.Y.Z → 提交 → 打 tag vX.Y.Z
    # tag 快照里就有自己那段了（issue matrix-tools#17 的根治点）。
    if next_version:
        newest = asc[-1] if asc else None
        if newest is None or semver_key(next_version) > semver_key(newest):
            segments.insert(0, (next_version, newest,
                                commits_between(repo_dir, newest, "HEAD")))

    lines = [f"# {repo} CHANGELOG", "",
             "> 本文件由 `matrix-tools/scripts/gen_changelogs.py` 从 git 历史生成，"
             "按 tag 切段、取每段内的 conventional commit 渲染。", ""]
    for tag, prev, commits in segments:
        date = (head_date(repo_dir) if tag == next_version
                else tag_date(repo_dir, tag))
        lines.append(f"## [{tag}] — {date}")
        lines.append("")
        # 剔除「只改 CHANGELOG.md」的提交——它们对读者零信息量，
        # 且会让「预写 → 提交 → 打 tag」流程自相矛盾（见 is_changelog_only 注释）。
        commits = filter_changelog_only(repo_dir, commits)
        if not commits:
            lines.append(f"- 与 {prev} 相比无代码差异（版本号/打包变更）")
            lines.append("")
            continue
        groups: dict[str, list[dict]] = {}
        for c in commits:
            ctype, _, _ = render_entry(c)
            groups.setdefault(ctype, []).append(c)
        for ctype in sorted(groups, key=lambda t: (t not in HEADING_TYPES, t)):
            if ctype in HEADING_TYPES:
                for c in groups[ctype]:
                    _, head, body = render_entry(c)
                    lines.append(f"### {head}")
                    lines.append("")
                    if body:
                        lines.extend(body)
                    else:
                        lines.append(f"- {c['sha'][:7]}")
                    lines.append("")
            else:
                for c in groups[ctype]:
                    _, head, body = render_entry(c)
                    lines.append(f"- {head}")
                    # 非 heading 类型（docs/chore/ci 等）也要落 body——
                    # 迁移步骤、代码块、判据锚点都在 body 里，
                    # 丢了正文等于发布说明残缺，而**没有任何门禁能发现**
                    # （门禁比的正是丢 body 后的结果）。
                    if body:
                        lines.append("")
                        lines.extend(body)
                        lines.append("")
                lines.append("")
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines) + "\n"


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *args],
                       capture_output=True, text=True)
    return r.stdout


def selftest() -> int:
    """自测：证明「预写 → 提交 → 打 tag」流程产出**自洽**的 CHANGELOG。

    为什么必须自测：这个脚本的失败形态是「**看起来**生成了正确的文件，
    但与事后重生成的结果不一致」——不跑完整流程就发现不了，
    而后果是 `.github` 的「各仓 CHANGELOG 未过期」门禁永远红（且越修越红）。

    判据是**端到端**：在临时仓里跑完整流程，然后用同一个 render() 重新生成，
    要求与提交版**逐字节一致**。两个场景都要过：
      场景1：预写 → 提交 → 直接在那个提交上打 tag
      场景2：预写 → 走 PR（产生 merge commit）→ 在合并后打 tag
    """
    import shutil
    import tempfile

    fails: list[str] = []

    def check(name: str, got, want) -> None:
        if got != want:
            fails.append(f"{name}: got={got!r} want={want!r}")

    tmp = Path(tempfile.mkdtemp(prefix="gen-changelogs-selftest-"))
    try:
        repo = tmp / "demo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "user.email", "t@example.com")
        _git(repo, "config", "user.name", "T")

        # v0.1.0：一条真实功能提交
        (repo / "a.go").write_text("package a\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "feat(x): 第一个功能")
        _git(repo, "tag", "-a", "v0.1.0", "-m", "v0.1.0")

        for scenario, use_pr in (("场景1 直推打 tag", False), ("场景2 走 PR 打 tag", True)):
            base = _git(repo, "rev-parse", "main").strip()
            # v0.2.0 的真实改动
            (repo / "b.go").write_text("package b\n")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", "feat(y): 第二个功能")

            # 预写待发版段
            pre = render(repo, "demo", "v0.2.0")
            (repo / "CHANGELOG.md").write_text(pre)
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", "docs(changelog): 预写 v0.2.0 段")

            if use_pr:
                _git(repo, "checkout", "-q", "-b", "chore/pre")
                _git(repo, "checkout", "-q", "main")
                _git(repo, "merge", "-q", "--no-ff", "chore/pre",
                     "-m", "Merge pull request #1 from demo/chore/pre")
            # 在当前 tip 上打 tag
            _git(repo, "tag", "-a", "v0.2.0", "-m", "v0.2.0")

            committed = (repo / "CHANGELOG.md").read_text()
            regen = render(repo, "demo")  # 事后重生成（tag 已存在）
            check(f"{scenario}: 事后重生成与提交版逐字节一致", regen, committed)

            # tag 快照里必须含自己那段
            snap = _git(repo, "show", "v0.2.0:CHANGELOG.md")
            check(f"{scenario}: tag 快照含自己的版本段",
                  "## [v0.2.0]" in snap, True)

            # 预写段里不能出现「补 CHANGELOG」这个零信息量条目
            check(f"{scenario}: 段内剔除「补 CHANGELOG」条目",
                  "补 CHANGELOG.md（从 git 历史生成）" in pre, False)

            # ⚠️ 反证：[round-N] 前缀必须被剥离，且 body 必须保留。
            #
            # 实测 2026-10-20（本仓的派单流程强制要求 PR 标题带这个前缀）：
            #   旧实现 → CC_RE 匹配失败 → type=other、body_lines=[] ⇒
            #           **整个 commit body 静默丢失**（正文、代码块、迁移步骤全没）。
            #           而没有任何门禁能发现——门禁比的正是「丢 body 之后的结果」。
            (repo / "e.go").write_text("package e\n")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m",
                  "[round-9] feat(round): 圆前缀下的功能\n\n"
                  "* feat(round): 圆前缀下的功能\n\n"
                  "正文第一行\n正文第二行")
            pre_round = render(repo, "demo", "v0.8.0")
            check(f"{scenario}: [round-N] 前缀被剥离（type 正确）",
                  "### 新增(round)：圆前缀下的功能" in pre_round, True)
            check(f"{scenario}: [round-N] 前缀的 body 保留",
                  "正文第一行" in pre_round and "正文第二行" in pre_round, True)
            check(f"{scenario}: body 首行的 subject 回声被去掉",
                  "* feat(round): 圆前缀下的功能" in pre_round, False)

            # ⚠️ 反证：body 开头**连续多行**都重复 subject 时要**全部**去掉。
            # 只去首行会留下一行冗余（实测 2026-10-20：10 个仓各 1 处，
            # 第一行带 `* `、第二行不带）。
            (repo / "g.go").write_text("package g\n")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m",
                  "chore(deps): 地板升到最新\n\n"
                  "* chore(deps): 地板升到最新\n"
                  "chore(deps): 地板升到最新\n\n"
                  "本轮做了版本线重置：xxx")
            pre_echo = render(repo, "demo", "v0.6.0")
            echo_lines = [ln for ln in pre_echo.splitlines()
                          if "地板升到最新" in ln]
            check(f"{scenario}: 连续多行 subject 回声全部去掉",
                  len(echo_lines), 1)  # 只剩标题那一行
            _git(repo, "reset", "-q", "--hard", "HEAD~1")
            (repo / "g.go").unlink(missing_ok=True)

            # ⚠️ 反证：**解析不出 conventional commit 时 body 也必须保留**。
            # 旧实现在这里 `return "other", subject, []` —— body 被丢弃 ⇒
            # 发布说明的正文（迁移步骤/代码块/判据锚点）整段消失，
            # 而**没有任何门禁能发现**（门禁比的正是丢 body 后的结果）。
            (repo / "f.go").write_text("package f\n")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", "没有类型的提交\n\n非 conventional 的正文")
            pre_other = render(repo, "demo", "v0.7.0")
            check(f"{scenario}: 非 conventional 提交也保留 body",
                  "非 conventional 的正文" in pre_other, True)
            _git(repo, "reset", "-q", "--hard", "HEAD~1")
            (repo / "f.go").unlink(missing_ok=True)
            _git(repo, "reset", "-q", "--hard", "HEAD~1")
            (repo / "e.go").unlink(missing_ok=True)

            # ⚠️ 反证：squash merge 的 subject 后缀「(#N)」必须被去掉。
            # 实测 2026-10-20：预写时看到 PR head 的 subject（无后缀），
            # 事后重生成看到 squash 后的 subject（带「(#25)」）——
            # 两者不一致 ⇒ tag 快照与 main 逐字节不同 ⇒ 门禁每次发版必红。
            #
            # 样本必须**真的带**「(#N)」，否则断言是假通过（实测踩过：
            # 原本样本的 subject 不带后缀，移除 strip 后自测仍绿）。
            (repo / "d.go").write_text("package d\n")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", "feat(w): 带 PR 号的提交 (#99)")
            pre_pr = render(repo, "demo", "v0.9.0")
            check(f"{scenario}: 去掉 subject 的 PR 号后缀",
                  "(#99)" in pre_pr, False)
            check(f"{scenario}: 去掉后缀后标题仍完整",
                  "带 PR 号的提交" in pre_pr, True)
            _git(repo, "reset", "-q", "--hard", "HEAD~1")
            (repo / "d.go").unlink(missing_ok=True)

            # 场景2 额外验证：merge commit 也不能进段
            if use_pr:
                check("场景2: 段内剔除 merge commit",
                      "Merge pull request #1" in pre, False)

            # ⚠️ 反证：merge 规则必须**被单独检验**，不能被「只改 CHANGELOG.md」
            # 规则顺带覆盖。上一条断言在 merge commit 的 diff 只含 CHANGELOG.md
            # 时是**假通过**——它已被第一条规则剔掉，merge 规则压根没生效。
            # 这里构造一个「merge commit 且改了非 CHANGELOG 文件」的样本：
            # 分支上同时提交了代码与预写的 CHANGELOG，合并后 merge commit
            # 相对第一父**改了不止 CHANGELOG.md** → 只有 merge 规则能剔掉它。
            if use_pr:
                (repo / "c.go").write_text("package c\n")
                _git(repo, "checkout", "-q", "chore/pre")
                _git(repo, "add", "-A")
                _git(repo, "commit", "-q", "-m", "feat(z): 第三个功能")
                _git(repo, "checkout", "-q", "main")
                _git(repo, "merge", "-q", "--no-ff", "chore/pre",
                     "-m", "Merge pull request #2 from demo/chore/pre")
                # 判定 merge commit「改了非 CHANGELOG 文件」：用 -m（逐父对比）
                # 取并集——`git show --name-only` 对 merge commit **返回空**
                # （Git 默认不展示 merge 的 diff），直接用会误判。
                merged_files = [
                    ln.strip() for ln in
                    _git(repo, "diff-tree", "--no-commit-id", "--name-only",
                         "-r", "-m", "HEAD").splitlines()
                    if ln.strip()
                ]
                check("反证样本: merge commit 确实改了非 CHANGELOG 文件",
                      any(f != "CHANGELOG.md" for f in merged_files), True)
                pre2 = render(repo, "demo", "v0.3.0")
                check("反证: 段内剔除「改了非 CHANGELOG 的 merge commit」",
                      "Merge pull request #2" in pre2, False)
                # 复位
                _git(repo, "reset", "-q", "--hard", "HEAD~1")
                _git(repo, "branch", "-D", "chore/pre")

            # ── F3 反证：待发版段（预写了但没打 tag）必须被识别 ──
            # 发版流程是「预写 → 提交 → 打 tag」⇒ 从预写到打 tag 之间，
            # CHANGELOG 首段版本号 **高于** 最高 tag。--check 若不识别它，
            # 重生成结果里就没有那一段 ⇒ 门禁**必然红**（实测七仓同时红）。
            #
            # ⚠️ 必须在「还没打 v0.2.0 tag」的**那一刻**测：
            # tag 一旦存在，它就是已发布段（不再算待发版段）。
            _git(repo, "reset", "-q", "--hard", "HEAD")
            pre_only = render(repo, "demo", "v0.2.0")
            (repo / "CHANGELOG.md").write_text(pre_only)
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", "docs(changelog): 预写 v0.2.0 段")
            # 此时 v0.2.0 tag 尚未创建（下面才打）⇒ 预写段就是「待发版段」
            _git(repo, "tag", "-d", "v0.2.0")
            pv = pending_version(repo, "demo")
            check("待发版段: pending_version 识别出未打 tag 的预写段", pv, "v0.2.0")
            with_pending = render(repo, "demo", pv)
            check("待发版段: 带 pending 重生成后含该段",
                  "## [v0.2.0]" in with_pending, True)
            without_pending = render(repo, "demo")
            check("待发版段: 不带 pending 重生成后不含该段（证明判据有效）",
                  "## [v0.2.0]" in without_pending, False)
            # ⚠️ 端到端：--check **必须真的用上** pending_version，
            # 否则「预写段必然红」这个缺陷还在（只测函数不算数）。
            # 判据：--check 在有预写段时必须**通过**（exit 0）。
            import io as _io
            import contextlib as _ctx
            saved = sys.argv
            sys.argv = ["gen_changelogs.py", "--repo", "demo", "--root", str(repo.parent),
                        "--check"]
            buf = _io.StringIO()
            try:
                with _ctx.redirect_stdout(buf):
                    rc = main()
            finally:
                sys.argv = saved
            check("待发版段: --check 在有预写段时通过（不因预写段而红）", rc, 0)

            # ── F4 反证：无参重生成**不得吞掉**待发版段 ──
            # 实测踩过的真实事故：agent 的 v0.10.1 预写段被一次「按新生成器规则
            # 重生成」的提交删掉（距上一个重生成提交只隔 17 分钟），
            # 后果是「Go 地板降到 1.24」这个改动**既没有 tag 也没有 CHANGELOG 段**，
            # 而 4 道门禁同时全绿——因为它们从提交版里找待发版段，段没了就无对象可比。
            #
            # 判据：无参重生成后，CHANGELOG 里**仍然有**那一段。
            saved_argv = sys.argv
            sys.argv = ["gen_changelogs.py", "--repo", "demo", "--root", str(repo.parent)]
            buf3 = _io.StringIO()
            try:
                with _ctx.redirect_stdout(buf3):
                    rc3 = main()
            finally:
                sys.argv = saved_argv
            written = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
            check("重生成护栏: 无参重生成后待发版段仍在", "## [v0.2.0]" in written, True)
            check("重生成护栏: 无参重生成 exit 0", rc3, 0)
            check("重生成护栏: 提示了「保留待发版段」", "保留待发版段" in buf3.getvalue(), True)
            # 显式指定别的版本号时，以显式为准（调用者明确要写哪一段）
            nv, detected = resolve_next_version(repo, "demo", "v0.9.9")
            check("重生成护栏: 显式 --next-version 优先", (nv, detected), ("v0.9.9", False))
            # 自动识别路径
            nv2, detected2 = resolve_next_version(repo, "demo")
            check("重生成护栏: 自动识别待发版段", (nv2, detected2), ("v0.2.0", True))

            # ⚠️ 反证②：--check 失败时**必须指出差在哪**——
            # 只说「已过期」会把排查带偏（不知道是哪个版本段、差哪几行）。
            #
            # 场景：把 CHANGELOG.md 改坏（删掉一段），--check 必然失败，
            # 此时报错必须指到「哪个版本段」+「unified diff」。
            saved_cl = (repo / "CHANGELOG.md").read_text()
            (repo / "CHANGELOG.md").write_text(
                saved_cl.replace("## [v0.1.0]", "## [v0.0.9]", 1))
            import io as _io2
            import contextlib as _ctx2
            saved2 = sys.argv
            sys.argv = ["gen_changelogs.py", "--repo", "demo", "--root", str(repo.parent),
                        "--check"]
            buf2 = _io2.StringIO()
            try:
                with _ctx2.redirect_stdout(buf2):
                    rc2 = main()
            finally:
                sys.argv = saved2
            out2 = buf2.getvalue()
            (repo / "CHANGELOG.md").write_text(saved_cl)
            check("报错带差异: --check 失败时 exit 非 0", rc2 != 0, True)
            check("报错带差异: 输出含「版本段差异」", "版本段差异" in out2, True)
            check("报错带差异: 输出含 unified diff", "unified diff" in out2, True)
            # ⚠️ 反证3b：首段**已发布**（有 tag）时，pending 必须是 None——
            # 否则会把已发布段误当待发版段，掩盖真问题。
            # 这一条能区分「判据正确」与「判据恒真」两种实现。
            _git(repo, "tag", "-a", "v0.2.0", "-m", "v0.2.0", "HEAD")
            pv2 = pending_version(repo, "demo")
            check("待发版段: 首段已发布时 pending 为 None", pv2, None)
            _git(repo, "tag", "-d", "v0.2.0")
            # 恢复：把 v0.2.0 tag 打回去（后续流程依赖它）
            _git(repo, "tag", "-a", "v0.2.0", "-m", "v0.2.0", "HEAD")

            # 复位到 v0.1.0，重跑下一个场景
            _git(repo, "tag", "-d", "v0.2.0")
            _git(repo, "reset", "-q", "--hard", base)
            (repo / "CHANGELOG.md").unlink(missing_ok=True)

        # ── F4：两级覆盖判据（issue matrix-tools#41） ──
        #
        # 逐字节相等会**逼人删掉手写发布说明**（手写内容在重生成结果里没有对应行，
        # 于是「不一致」⇒ 人只能把手写内容删掉，或者干脆不写）。放宽到「覆盖」之后，
        # 三件事必须同时成立：
        #   ① 提交版**多出**手写内容 → 绿（不逼人删）；
        #   ② 提交版**少了**生成结果里的内容 → 红（缺内容仍然是红的）；
        #   ③ --strict（逐字节）仍然可用 → 守住格式一致性。
        #
        # 用独立的小仓做：上面的场景仓已被 reset 成 v0.1.0 的状态，段里没有正文行，
        # 测不出「正文级」覆盖。
        repo2 = tmp / "cover"
        repo2.mkdir()
        _git(repo2, "init", "-q", "-b", "main")
        _git(repo2, "config", "user.email", "t@example.com")
        _git(repo2, "config", "user.name", "T")
        (repo2 / "a.go").write_text("package a\n")
        _git(repo2, "add", "-A")
        _git(repo2, "commit", "-q", "-m", "feat(x): 第一个功能\n\n正文甲\n正文乙")
        _git(repo2, "tag", "-a", "v0.1.0", "-m", "v0.1.0")
        _git(repo2, "commit", "-q", "--allow-empty", "-m",
             "chore(y): 第二个提交\n\n正文丙")
        saved_cl3 = render(repo2, "cover", "v0.2.0")
        (repo2 / "CHANGELOG.md").write_text(saved_cl3)

        def run_check2(extra: list[str]) -> tuple[int, str]:
            import io as _io3
            import contextlib as _ctx3
            sv = sys.argv
            sys.argv = ["gen_changelogs.py", "--repo", "cover",
                        "--root", str(tmp), "--check"] + extra
            b = _io3.StringIO()
            try:
                with _ctx3.redirect_stdout(b):
                    r = main()
            finally:
                sys.argv = sv
            return r, b.getvalue()

        rc3, _ = run_check2([])
        check("两级覆盖: 基线 --check 通过", rc3, 0)

        # ① 提交版多出手写内容 → 必须绿（不逼人删手写发布说明）
        (repo2 / "CHANGELOG.md").write_text(
            saved_cl3 + "\n手写补充：这版还有一段迁移说明。\n")
        rc4, _ = run_check2([])
        check("两级覆盖: 提交版多出手写内容时 --check 通过", rc4, 0)
        # ③ 同一份文件用 --strict → 必须红（逐字节相等守格式）
        rc4s, _ = run_check2(["--strict"])
        check("两级覆盖: --strict 对同一份文件判红（逐字节相等）", rc4s != 0, True)

        # ② 少了正文 → 必须红，且报错要指出缺的是哪一行
        (repo2 / "CHANGELOG.md").write_text(saved_cl3.replace("正文甲\n", "", 1))
        rc5, out5 = run_check2([])
        check("两级覆盖: 提交版少了正文时 --check 判红", rc5 != 0, True)
        check("两级覆盖: 报错指出缺的是哪一行", "正文甲" in out5, True)

        # ② 少了条目 → 必须红
        (repo2 / "CHANGELOG.md").write_text(
            saved_cl3.replace("### 新增(x)：第一个功能\n", "", 1))
        rc6, out6 = run_check2([])
        check("两级覆盖: 提交版少了条目时 --check 判红", rc6 != 0, True)
        check("两级覆盖: 报错指出缺的是哪条条目", "第一个功能" in out6, True)

        # 恢复后必须绿
        (repo2 / "CHANGELOG.md").write_text(saved_cl3)
        rc7, _ = run_check2([])
        check("两级覆盖: 恢复后 --check 通过", rc7, 0)

        # ── #350：待发版段重刷（两种形态 + 手写补充不丢） ──────────────
        #
        # 背景：待发版段是**预写**出来的；预写之后落地的提交都落在该段区间内
        # ⇒ 生成器判据（各仓 CHANGELOG 未过期）当场多一处缺失 ⇒ 跨仓审计红。
        # 实测已复发两次（obs#139 / obs#158）。
        #
        # 判据是**端到端**：用真实的 `--check` 入口（不是直接调判定函数），
        # 断言「bump 落地后 --check 由红转绿」——即这条自测对被测行为有牙齿：
        # 把重刷退化成 no-op ⇒ 「由红转绿」这条断言立刻转红。
        repo3 = tmp / "demo3"
        repo3.mkdir()
        _git(repo3, "init", "-q", "-b", "main")
        _git(repo3, "config", "user.email", "t@example.com")
        _git(repo3, "config", "user.name", "T")
        (repo3 / "a.go").write_text("package a\n")
        _git(repo3, "add", "-A")
        _git(repo3, "commit", "-q", "-m", "feat(x): 第一个功能")
        _git(repo3, "tag", "-a", "v0.1.0", "-m", "v0.1.0")

        def run_check3() -> tuple[int, str]:
            import io as _io4
            import contextlib as _ctx4
            sv = sys.argv
            sys.argv = ["gen_changelogs.py", "--repo", "demo3",
                        "--root", str(tmp), "--check"]
            b = _io4.StringIO()
            try:
                with _ctx4.redirect_stdout(b):
                    r = main()
            finally:
                sys.argv = sv
            return r, b.getvalue()

        # 形态①：bump 落在预写段**之前** ⇒ 无预写段 ⇒ 不越权开段（no-op）
        (repo3 / "go.mod").write_text("module x\n\ngo 1.22\n")
        _git(repo3, "add", "-A")
        _git(repo3, "commit", "-q", "-m",
             "chore(deps): 依赖地板追到最新——github.com/oekit/pkg v0.79.0")
        st1, note1 = refresh_pending_section(repo3, "demo3")
        check("重刷: 形态①（bump 在预写段之前）不动手", st1, "noop")
        check("重刷: 形态① 不越权生成 CHANGELOG.md",
              (repo3 / "CHANGELOG.md").exists(), False)

        # 预写 v0.2.0 待发版段（发版流程第一步）
        (repo3 / "CHANGELOG.md").write_text(render(repo3, "demo3", "v0.2.0"))
        _git(repo3, "add", "-A")
        _git(repo3, "commit", "-q", "-m", "docs(changelog): 预写 v0.2.0 段")

        # 形态②：bump 落在预写段**之后** ⇒ --check 当场红（这就是复发形态）
        (repo3 / "go.mod").write_text("module x\n\ngo 1.23\n")
        _git(repo3, "add", "-A")
        _git(repo3, "commit", "-q", "-m",
             "chore(deps): 依赖地板追到最新——github.com/oekit/concurrency v0.49.0\n\n"
             "正文甲：地板是跑步机。")
        rc8, out8 = run_check3()
        check("重刷: 形态②（bump 在预写段之后）--check 先红", rc8 != 0, True)
        check("重刷: 形态② 红因指到缺的那条条目",
              "依赖地板追到最新" in out8, True)

        st2, note2 = refresh_pending_section(repo3, "demo3")
        check("重刷: 形态② 有改动", st2, "refreshed")
        cl3 = (repo3 / "CHANGELOG.md").read_text(encoding="utf-8")
        check("重刷: 形态② 段内含 bump 条目",
              "依赖地板追到最新" in cl3, True)
        check("重刷: 形态② 段内含 bump 正文",
              "正文甲：地板是跑步机。" in cl3, True)
        rc9, _ = run_check3()
        check("重刷: 形态② --check 由红转绿", rc9, 0)
        # 重刷只能改 CHANGELOG.md（生成器按「实际改了哪些文件」剔除零信息量提交）
        changed = _git(repo3, "status", "--porcelain").strip()
        check("重刷: 只改 CHANGELOG.md",
              changed in ("M CHANGELOG.md", "M  CHANGELOG.md"), True)

        # 手写补充不能被重刷抹掉（提交版可以比生成器更丰富）
        (repo3 / "CHANGELOG.md").write_text(
            cl3 + "\n手写补充：这一版还有一段迁移说明。\n")
        (repo3 / "go.mod").write_text("module x\n\ngo 1.24\n")
        _git(repo3, "add", "-A")
        _git(repo3, "commit", "-q", "-m",
             "chore(deps): 依赖地板追到最新——github.com/oekit/logx v0.15.1")
        st3, _ = refresh_pending_section(repo3, "demo3")
        check("重刷: 有新提交时有改动", st3, "refreshed")
        cl4 = (repo3 / "CHANGELOG.md").read_text(encoding="utf-8")
        check("重刷: 手写补充被保留",
              "手写补充：这一版还有一段迁移说明。" in cl4, True)
        rc10, _ = run_check3()
        check("重刷: 保留手写补充后 --check 仍绿", rc10, 0)

        # ── 预发布版本（vX.Y.Z-rc.N）的待发版段不能被无参重生成吞掉 ──
        # 发布层允许预发布版本（release.py 的 semver_key / _MAIN_TAG_RE、
        # repo_meta.MAIN_TAG_RE 都明确支持）；但 pending_version / _section_spans
        # 原先只认严格 vX.Y.Z ⇒ v0.2.0-rc.1 的预写段识别不到 ⇒ 无参重生成
        # 丢段（F4 护栏失效）、--check 必红、refresh_pending_section 报「无待发版段」。
        repo_rc = tmp / "demorc"
        repo_rc.mkdir()
        _git(repo_rc, "init", "-q", "-b", "main")
        _git(repo_rc, "config", "user.email", "t@example.com")
        _git(repo_rc, "config", "user.name", "T")
        (repo_rc / "a.go").write_text("package demorc\n")
        _git(repo_rc, "add", "-A")
        _git(repo_rc, "commit", "-q", "-m", "feat(x): 第一个功能")
        _git(repo_rc, "tag", "-a", "v0.1.0", "-m", "v0.1.0")
        (repo_rc / "b.go").write_text("package demorc\n")
        _git(repo_rc, "add", "-A")
        _git(repo_rc, "commit", "-q", "-m", "feat(y): 第二个功能")
        (repo_rc / "CHANGELOG.md").write_text(render(repo_rc, "demorc", "v0.2.0-rc.1"))
        _git(repo_rc, "add", "-A")
        _git(repo_rc, "commit", "-q", "-m", "docs(changelog): 预写 v0.2.0-rc.1 段")
        check("预发布待发版段: pending_version 识别 rc 段",
              pending_version(repo_rc, "demorc"), "v0.2.0-rc.1")
        nv_rc, auto_rc = resolve_next_version(repo_rc, "demorc")
        check("预发布待发版段: resolve_next_version 自动识别",
              (nv_rc, auto_rc), ("v0.2.0-rc.1", True))
        regen_rc = render(repo_rc, "demorc", nv_rc)
        check("预发布待发版段: 带 pending 重生成仍含 rc 段",
              "## [v0.2.0-rc.1]" in regen_rc, True)
        import io as _io5
        import contextlib as _ctx5
        sv5 = sys.argv
        sys.argv = ["gen_changelogs.py", "--repo", "demorc",
                    "--root", str(tmp), "--check"]
        b5 = _io5.StringIO()
        try:
            with _ctx5.redirect_stdout(b5):
                rc_rc = main()
        finally:
            sys.argv = sv5
        check("预发布待发版段: --check 在有 rc 预写段时通过", rc_rc, 0)
        sv6 = sys.argv
        sys.argv = ["gen_changelogs.py", "--repo", "demorc", "--root", str(tmp)]
        b6 = _io5.StringIO()
        try:
            with _ctx5.redirect_stdout(b6):
                rc_rc2 = main()
        finally:
            sys.argv = sv6
        written_rc = (repo_rc / "CHANGELOG.md").read_text(encoding="utf-8")
        check("预发布待发版段: 无参重生成后 rc 段仍在",
              "## [v0.2.0-rc.1]" in written_rc, True)
        check("预发布待发版段: 无参重生成 exit 0", rc_rc2, 0)
        st_rc, note_rc = refresh_pending_section(repo_rc, "demorc")
        check("预发布待发版段: refresh_pending_section 定位到 rc 段",
              (st_rc, "v0.2.0-rc.1" in note_rc, "无待发版段" in note_rc),
              ("noop", True, False))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # ── #308 选型 C：U+FFFD 位置级通配（历史提交正文含替换字符）──
    exp_fffd = ("## [v1.0.0]\n\n### 新增(x)：主题\n\n"
                "同一\ufffd\ufffd\ufffd上下文窗口在两处算出两个结果\n")
    com_ok = ("## [v1.0.0]\n\n### 新增(x)：主题\n\n"
              "同一个上下文窗口在两处算出两个结果\n")
    g_ok, r_ok = _coverage_gaps(exp_fffd, com_ok)
    check("U+FFFD 位置级放宽: 覆盖通过", g_ok, [])
    check("U+FFFD 放宽可见计数", len(r_ok), 1)
    # 反证①：非损坏位置的真实差异仍判红（不能整段吞）
    com_bad = ("## [v1.0.0]\n\n### 新增(x)：主题\n\n"
               "同一个上下文窗口在两处算出三处结果\n")
    g_bad, _ = _coverage_gaps(exp_fffd, com_bad)
    check("非 U+FFFD 位置的差异仍判红", len(g_bad) >= 1, True)
    # 反证②：整段乱码 vs 完全不同的正文 ⇒ 不被通配吞掉
    exp_corrupt = "## [v1.0.0]\n\n### 新增(x)：主题\n\n" + "\ufffd" * 8 + "\n"
    com_diff = "## [v1.0.0]\n\n### 新增(x)：主题\n\n完全不相干的另一段内容\n"
    g_corrupt, _ = _coverage_gaps(exp_corrupt, com_diff)
    check("整段乱码不被通配吞掉", len(g_corrupt) >= 1, True)

    if fails:
        print("❌ gen_changelogs 自测失败：")
        for f in fails:
            print(f"   - {f}")
        return 1
    print("✅ gen_changelogs 自测通过（预写→提交→打 tag 端到端自洽，"
          "两种发版打法产出一致；U+FFFD 位置级通配含双向反证）")
    return 0


def _sections(text: str) -> dict[str, list[str]]:
    """CHANGELOG 文本 → {版本段: 段内行}。

    **段标题行不入段**：标题里的日期会随「预写那天」变，拿它做比对会造出
    与内容无关的假红（预写与事后重生成可能隔天）。
    """
    out: dict[str, list[str]] = {}
    cur: str | None = None
    for ln in (text or "").splitlines():
        m = re.match(r"^## \[(v[0-9.]+)\]", ln)
        if m:
            cur = m.group(1)
            out[cur] = []
        elif cur is not None:
            out[cur].append(ln)
    return out


def _norm_line(s: str) -> str:
    """行归一化：折叠内部空白 + 去首尾空白（容忍手改时的缩进差异）。"""
    return " ".join((s or "").split())


FFFD = "\ufffd"


def _fffd_pattern(line: str) -> "re.Pattern[str]":
    """把一行里**连续的 U+FFFD** 换成有界通配，其余字符原样转义。

    为什么是「位置级」而不是「整段 normalize」：整段去掉 U+FFFD 再比，会把
    「整段内容乱码」也吞掉（两边都变短/变空 ⇒ 相等）⇒ 门禁对真损坏失明。
    保留所有非 U+FFFD 字符逐字匹配 + 只在损坏位置开洞，非损坏位置的任何
    差异仍会判红（#308 选型 C 的硬约束）。

    界宽：一个 U+FFFD 最多吞 4 个字符（坏字节可能被替换成多个替换符或反之；
    给足 4 倍余量，同时不让通配吞掉整行）。
    """
    parts: list[str] = []
    i = 0
    while i < len(line):
        if line[i] == FFFD:
            j = i
            while j < len(line) and line[j] == FFFD:
                j += 1
            parts.append(".{1,%d}" % (4 * (j - i)))
            i = j
        else:
            parts.append(re.escape(line[i]))
            i += 1
    return re.compile("^" + "".join(parts) + "$")


def _line_match(committed_line: str, expected_line: str) -> tuple[bool, bool]:
    """→ (是否匹配, 是否靠 U+FFFD 位置级放宽)。

    精确相等 ⇒ (True, False)。任一侧含 U+FFFD 时，用含损坏字符的一侧作模式
    （两侧都有则用 expected 侧作模式）去全匹配另一侧；匹配成功即「放宽」。
    """
    if committed_line == expected_line:
        return True, False
    if FFFD not in committed_line and FFFD not in expected_line:
        return False, False
    pattern_src = expected_line if FFFD in expected_line else committed_line
    text = committed_line if pattern_src is expected_line else expected_line
    # 整行都是 U+FFFD（没有任何字面锚点）⇒ 无法做位置级校验：
    # 一条纯通配 `.{1,N}` 会匹配任意文本（「整段乱码被吞掉」）。
    # 判不了 ≠ 通过 ⇒ 不匹配（fail closed），除非两侧逐字相等（上面已判）。
    if not pattern_src.replace(FFFD, ""):
        return False, False
    if _fffd_pattern(pattern_src).fullmatch(text):
        return True, True
    return False, False


def _coverage_gaps(expected: str, committed: str) -> tuple[list[str], list[str]]:
    """提交版是否覆盖了重生成结果里的**全部内容** → (缺失清单, 放宽清单)。

    缺失清单空 = 覆盖完整；放宽清单记录「靠 U+FFFD 位置级通配才算匹配」的行
    （历史提交正文含替换字符；#308 选型 C），必须**可见**地打出来。

    ## 判据：两级覆盖（issue matrix-tools#41）

    ① **条目级**：重生成结果里的每个版本段，提交版必须有；段内每条**条目行**
       （`### ` / `- ` 开头）必须都在。
    ② **正文级**：段内每一行**正文**（commit body 的行）必须都在。

    ## 为什么不再逐字节相等

    逐字节相等会**逼人删掉手写发布说明**——手写的迁移步骤、补充说明在重生成结果里
    没有对应行，于是「不一致」⇒ 人只能把手写内容删掉，或者干脆不写。
    发布说明的价值恰恰常常在这些**生成器写不出来**的内容上。

    放宽到「覆盖」之后：
    - **提交版可以更丰富**（多出来的手写内容不算问题）；
    - **但缺内容仍然是红的**（漏条目 / 漏正文 / 缺版本段都红）。

    ## 顺序也守

    提交版必须保持重生成结果的**相对顺序**（按顺序做子序列匹配），
    所以「段落张冠李戴」「条目顺序错乱」仍然会被发现
    （issue #41 评论里的裁决 3 关心的正是这两点）。

    ⚠️ 这道门禁只保证「内容在」；**生成器自己算错**它看不见——那正是
    `verify_changelog_coverage.py`（独立 oracle，直接扫原始 git 历史）存在的理由。
    """
    exp = _sections(expected)
    com = _sections(committed)
    gaps: list[str] = []
    relaxed: list[str] = []
    for v, exp_lines in exp.items():
        if v not in com:
            gaps.append(f"[{v}] 整个版本段缺失")
            continue
        com_lines = com[v]
        pos = 0
        for ln in exp_lines:
            if not ln.strip():
                continue          # 空行是排版，不参与覆盖判定
            want = _norm_line(ln)
            hit = -1
            relaxed_here = False
            for i in range(pos, len(com_lines)):
                ok, was_relaxed = _line_match(_norm_line(com_lines[i]), want)
                if ok:
                    hit = i
                    relaxed_here = was_relaxed
                    break
            if hit < 0:
                gaps.append(f"[{v}] {ln.strip()}")
            else:
                pos = hit + 1
                if relaxed_here:
                    relaxed.append(f"[{v}] {ln.strip()}")
    # 版本段的顺序也守（提交版应按版本倒序）
    exp_order = list(exp)
    com_order = [v for v in com if v in exp]
    if com_order != [v for v in exp_order if v in com]:
        gaps.append(f"版本段顺序不一致：提交版 {com_order}，重生成 {exp_order}")
    return gaps, relaxed


def _print_diff(cur: str, content: str, limit: int = 20) -> None:
    """把差异打出来——「已过期」四个字会把排查带偏。

    为什么要附差异：门禁只说「已过期」时，排查者得自己 diff 才知道是哪一段、
    差哪几行。实测 2026-10-20：agent 仓的差异横跨 4 个版本段（其中 3 段是
    「补回了此前被丢弃的 commit body」），只报「已过期」根本看不出方向。

    输出两块：
      ① **版本段集合差异**——哪一段缺了 / 多了 / 内容不一致（先看这个定位到段）
      ② **unified diff 前 N 行**——具体差在哪
    """
    import difflib

    def secs(text: str) -> dict[str, list[str]]:
        return _sections(text)

    a, b = secs(cur), secs(content)
    only_cur = sorted(set(a) - set(b), key=semver_key)
    only_new = sorted(set(b) - set(a), key=semver_key)
    changed = sorted((v for v in set(a) & set(b)
                      if "\n".join(a[v]).strip() != "\n".join(b[v]).strip()),
                     key=semver_key)
    print()
    print("   版本段差异：")
    for v in only_cur:
        print(f"     - {v}: 提交版有、重生成没有（多半是「待发版段」或已删段）")
    for v in only_new:
        print(f"     + {v}: 重生成有、提交版没有（多半是待发版段没预写）")
    for v in changed:
        print(f"     ~ {v}: 两边都有但内容不同（多半是 commit body 缺失/新增）")
    if not (only_cur or only_new or changed):
        print("     （版本段集合一致，差异在段内细节）")
    print()
    print("   unified diff（前 %d 行）：" % limit)
    d = list(difflib.unified_diff(cur.splitlines(), content.splitlines(),
                                  "提交版", "重生成", lineterm="", n=1))
    for ln in d[:limit]:
        print("     " + ln)
    if len(d) > limit:
        print(f"     …（共 {len(d)} 行，完整差异用 diff 提交版 重生成）")


def main() -> int:
    ap = argparse.ArgumentParser(description="从 git 历史生成 CHANGELOG.md")
    ap.add_argument("--repo", help="仓名（相对 --root）")
    ap.add_argument("--root", default="/Users/zhangyi/oagentkit")
    ap.add_argument("--out", help="输出路径；默认写 <root>/<repo>/CHANGELOG.md")
    ap.add_argument("--check", action="store_true", help="只比对不写；不一致则 exit 1")
    ap.add_argument("--strict", action="store_true",
                    help="配合 --check：改用**逐字节相等**判据（守住格式一致性）。"
                         "默认是两级覆盖判据——提交版可以更丰富（手写发布说明留着），"
                         "但缺条目/缺正文仍然是红的（issue matrix-tools#41）")
    ap.add_argument("--selftest", action="store_true",
                    help="自测：验证「预写→提交→打 tag」流程端到端自洽")
    ap.add_argument("--next-version", metavar="vX.Y.Z",
                    help="把「上一个 tag 之后的提交」预写成该版本的待发版段（打 tag 前用）")
    ap.add_argument("--refresh-pending", action="store_true",
                    help="重刷该仓的**待发版段**——把已落地的提交纳入该段"
                         "（有预写段才刷；无预写段不动；手写补充保留）")
    args = ap.parse_args()

    if args.selftest:
        return selftest()

    if not args.repo:
        ap.error("--repo 是必需的（--selftest 模式除外）")

    repo_dir = Path(args.root) / args.repo
    if not (repo_dir / ".git").exists():
        print(f"❌ 不是 git 仓: {repo_dir}")
        return 1

    # ── 重刷待发版段（issue matrix-tools#350）─────────────────────────
    # 「有预写段就刷、无预写段就不开段」——待发版段的**开段权**属于发版的 prewrite。
    if args.refresh_pending:
        state, note = refresh_pending_section(repo_dir, args.repo)
        mark = {"refreshed": "✅", "noop": "ℹ️ ", "error": "❌"}.get(state, "ℹ️ ")
        print(f"{mark} {args.repo}: {note}")
        return 0 if state != "error" else 1

    # ⚠️ 没有 tag 就要**报错**，不能静默生成空文件。
    # 实测：`git clone --depth 1` 出来的浅克隆有 0 个 tag，生成器会输出一个
    # 「0 个版本段」的空 CHANGELOG——用它去 --check 就会拿空内容跟真文件比，
    # 报出「已过期」的假红；用它去生成就会把真 CHANGELOG 覆盖成空文件。
    # 退化输入必须显式失败，不能静默产出看似成功的空结果。
    if not tags_in_order(repo_dir):
        print(f"❌ {args.repo}: 找不到任何版本 tag。"
              "若是浅克隆（--depth 1）请改用完整克隆；若是全新仓则应先发版。")
        return 1

    out = Path(args.out) if args.out else repo_dir / "CHANGELOG.md"
    next_version, auto_detected = resolve_next_version(repo_dir, args.repo, args.next_version)
    if auto_detected and not args.check:
        print(f"ℹ️  {args.repo}: 保留待发版段 {next_version}"
              "（无参重生成不会吞掉预写段；要放弃它请显式传 --next-version）")
    content = render(repo_dir, args.repo, next_version)

    if args.check:
        if not out.exists():
            print(f"❌ {args.repo} 缺 CHANGELOG.md")
            return 1
        cur = out.read_text(encoding="utf-8")
        if args.strict:
            # --strict：逐字节相等（守住**格式**一致性）。
            # ⚠️ 逐字节相等会逼人删掉手写发布说明（手写内容在重生成结果里没有对应行），
            # 所以默认**不**用它；保留这个模式给「格式必须与生成器完全一致」的场合。
            if cur != content:
                print(f"❌ {args.repo} 的 CHANGELOG.md 与 git 历史不一致（已过期）")
                _print_diff(cur, content)
                return 1
            print(f"✅ {args.repo} 的 CHANGELOG.md 是最新的（逐字节一致）")
            return 0
        # 默认：两级覆盖（issue matrix-tools#41）。
        # 提交版可以更丰富（手写发布说明留着），但**缺内容仍然是红的**。
        gaps, relaxed = _coverage_gaps(content, cur)
        if relaxed:
            print(f"ℹ️  {args.repo}: U+FFFD 位置级放宽 {len(relaxed)} 处"
                  "（历史提交正文含替换字符；仅损坏位置开洞，非 U+FFFD 差异仍判红）")
            for r in relaxed[:5]:
                print(f"     · {r}")
            if len(relaxed) > 5:
                print(f"     …（共 {len(relaxed)} 处）")
        if gaps:
            print(f"❌ {args.repo} 的 CHANGELOG.md 未覆盖 git 历史里的全部内容"
                  f"（缺 {len(gaps)} 处）")
            print()
            print("   缺失清单：")
            for g in gaps[:30]:
                print(f"     - {g}")
            if len(gaps) > 30:
                print(f"     …（共 {len(gaps)} 处）")
            _print_diff(cur, content)
            return 1
        print(f"✅ {args.repo} 的 CHANGELOG.md 覆盖完整（内容不缺，允许有手写补充）")
        return 0

    out.write_text(content, encoding="utf-8")
    n = content.count("\n## [")
    print(f"✅ {args.repo}: 生成 {n} 个版本段 → {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
