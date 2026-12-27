#!/usr/bin/env python3
"""发版动作脚本：把「预写 → 提交 → 打 tag → 刷新矩阵源 → 同步站点」固化成命令。

## 为什么要有这个脚本

发版顺序是**顺序敏感**的，而顺序过去只写在文档里：

    预写待发版段 → 提交 CHANGELOG.md → 在那个提交上打 annotated tag
                 → 刷新 matrix-tools/versions.json → 拷到站点副本 → 两个仓一起提交

实测踩过的两类后果：

1. **「重生成会吞待发版段」**：`gen_changelogs.py` 无参重生成只按已存在的 tag 切段，
   于是预写段被一次重生成删掉（实测 agent 的 v0.10.1，距上一个重生成提交只隔 17 分钟），
   改动变成「既没有 tag 也没有 CHANGELOG 段」，而 4 道门禁同时全绿。
2. **「矩阵源没刷新」**：源 `versions.json` 的 facade latest 停在 v1.8.20，
   而真实 tag 已是 v1.8.21，站点副本反而是新的——没有任何门禁会红。

两者都不是「人不够仔细」，是**流程没有机器约束**。本脚本把每一步的前置条件写成代码：
条件不满足就**拒绝执行**，而不是执行到一半留下半成品。

## 设计：高内聚低耦合

- **高内聚**：发版这一族动作（预写 / 打 tag / 同步矩阵源）都在本脚本里，
  共享同一套前置检查与错误提示。
- **低耦合**：判定逻辑不重写——
  CHANGELOG 的生成交给 `gen_changelogs.py`（它是生成器，不是裁判），
  矩阵源的生成交给 `gen_versions.py`，版本地板的判定交给 `verify_dep_floors.py`。
  本脚本只负责**顺序、前置条件与提交/推送动作**。

## 通用性

不绑定 oagentkit：组织名从 `--org` 来，矩阵根从 `--root` 来，
站点路径从 `--site` 来。姊妹矩阵（oekit）换参数即可复用。

## 安全约束（每个子命令都有）

- 工作区不干净 ⇒ 拒绝（不碰别人的成果）。
- 每一步都支持 `--dry-run`，先看会发生什么再执行。
- 提交信息里的中文用 Python 写文件再 `git commit -F`——
  未加引号的 shell heredoc 会把中文里相邻的 ASCII 数字重编码成乱码
  （实测 `1.24` 变成 `¼`）。

用法:
    release.py prewrite --repo agent --version v0.10.1
    release.py tag      --repo agent --version v0.10.1
    release.py sync-matrix --version v0.10.1
    release.py doctor   --repo agent --version v0.10.1
"""

from __future__ import annotations

# CI 共享 workflow（oagentkit/.github go-ci.yml）的 golangci-lint-version
# default——doctor 用它比对本机版本（oagentkit/matrix-tools#212）。
# 改门禁版本时两处同步：go-ci.yml default 与本常量。
CI_GOLANGCI_VERSION = "v2.14.0"

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import gen_changelogs  # noqa: E402
from judge_report import Report, emit  # noqa: E402

DEFAULT_ORG = os.environ.get("MATRIX_ORG", "oagentkit")


# ---------------------------------------------------------------- 工具


def run(cmd: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    p = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"命令失败：{' '.join(cmd)}\n{p.stdout}\n{p.stderr}")
    return p


def git_out(repo: Path, *args: str) -> str:
    return run(["git", "-C", str(repo), *args]).stdout.strip()


def git_out_opt(repo: Path, *args: str) -> str | None:
    """跑一条 git 命令，**失败不抛**——返回 None。

    用在「这条命令非零退出是正常情况」的探查上，
    例如 `git rev-parse --verify <branch>`：分支不存在时它就该返回非零，
    若按普通命令处理会把「分支不存在」抛成异常。
    """
    p = run(["git", "-C", str(repo), *args], check=False)
    if p.returncode != 0:
        return None
    return p.stdout.strip()


def commit_message_file(text: str) -> Path:
    """把提交信息写成 UTF-8 文件。

    为什么不用 shell heredoc：未加引号的 heredoc 会做变量展开，
    且中文与相邻 ASCII 数字相邻处可能被重编码（实测 `1.24` → `¼`）。
    Python 显式 utf-8 写入 + `git commit -F` 是可靠路径。
    """
    p = Path(os.environ.get("TMPDIR", "/tmp")) / f"release-msg-{os.getpid()}.txt"
    p.write_text(text, encoding="utf-8")
    raw = p.read_bytes()
    raw.decode("utf-8")          # 显式校验：写坏了要在这里炸
    bad = [c for c in raw.decode("utf-8") if 0x80 <= ord(c) <= 0x9F]
    if bad:
        raise RuntimeError(f"提交信息含控制区字符（U+0080–U+009F）：{bad!r}")
    return p


def repo_state(repo: Path) -> tuple[bool, str]:
    """→ (工作区是否干净, 当前分支)"""
    dirty = git_out(repo, "status", "--porcelain")
    branch = git_out(repo, "rev-parse", "--abbrev-ref", "HEAD")
    return (not dirty), branch


_MAIN_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+(?:-[0-9A-Za-z.\-]+)?$")


def ensure_local_tags_fresh(repo_dir: Path, rep: Report) -> bool:
    """prewrite / tag 入口的**本地 tag 新鲜度**校验（matrix-tools#193）。

    实例：发 tools v0.14.1 时本地缺 v0.14.0（上游刚发、本地未 fetch），
    `gen_changelogs.render` 的段范围推导以**本地** tag 为唯一事实源，
    推导退化成 v0.13.4..HEAD ⇒ 把 v0.14.0 的条目折叠进 v0.14.1 段
    渲染合入（tools PR #97），main CHANGELOG 与 v0.14.0 tag 快照分叉。

    修法固化为前置条件：
      1. `git fetch --tags --force origin`（只刷 refs，不动工作区）；
      2. 断言「本地最高 tag ≥ 远端最高 tag」（ls-remote 对照）；
         远端读不到 ⇒ 判不了 ⇒ 一律红（硬规则 3：判不了 ≠ 没问题）。
    不满足即拒绝执行并给出修法命令。
    """
    fetch = run(["git", "-C", str(repo_dir), "fetch", "--tags", "--force", "origin"],
                check=False)
    if fetch.returncode != 0:
        rep.red(repo_dir.name, f"git fetch --tags 失败：{fetch.stderr.strip()[:200]}",
                "网络问题先解决；本地 tag 集未经远端对照，段范围推导不可信")
        return False

    remote = run(["git", "-C", str(repo_dir), "ls-remote", "--tags", "--refs", "origin"],
                 check=False)
    remote_tags = []
    for line in remote.stdout.splitlines():
        ref = line.split("refs/tags/")[-1].strip()
        if ref.startswith("refs/tags/") or "^{}" in ref:
            continue
        if _MAIN_TAG_RE.match(ref):
            remote_tags.append(ref)
    if remote.returncode != 0 or not remote_tags:
        rep.red(repo_dir.name, "取不到远端 tag 清单（判不了）",
                "ls-remote 失败或远端无 tag——判不了 ≠ 没问题，先修取数再发版")
        return False

    local_tags = gen_changelogs.tags_in_order(repo_dir)   # 降序、主模块形态
    remote_max = max(remote_tags, key=gen_changelogs.semver_key)
    if not local_tags:
        rep.red(repo_dir.name, "本地没有任何版本 tag（浅克隆？）",
                "浅克隆请完整克隆；或 git fetch --tags --force origin 后重跑")
        return False
    if gen_changelogs.semver_key(local_tags[0]) < gen_changelogs.semver_key(remote_max):
        rep.red(repo_dir.name,
                f"本地最高 tag {local_tags[0]} 落后于远端最高 tag {remote_max}——"
                "本地缺已发版 tag 时，段范围推导会把上一版条目折叠进新段"
                "（tools v0.14.0 段折叠实例）",
                f"git -C {repo_dir} fetch --tags --force origin 后重跑；"
                "本命令刚执行过 fetch 仍落后 ⇒ 上游 tag 在本仓 fetch 之后才出现，"
                "请重跑本命令确认")
        return False
    rep.info(repo_dir.name, f"本地 tag 集与远端一致（最高 {local_tags[0]}）")
    return True


# ---------------------------------------------------------------- prewrite


def cmd_prewrite(args) -> int:
    """预写待发版段：只改 CHANGELOG.md，单独成一个提交。"""
    root = Path(args.root).resolve()
    repo_dir = root / args.repo
    rep = Report(title=f"预写待发版段 {args.repo} {args.version}")

    if not (repo_dir / ".git").exists():
        rep.red(args.repo, f"不是 git 仓：{repo_dir}")
        return emit(rep)

    clean, branch = repo_state(repo_dir)
    if not clean:
        rep.red(args.repo, "工作区不干净，拒绝执行",
                "先提交或 stash 掉现有改动——发版动作不该混入别人的成果")
        return emit(rep)

    # 本地 tag 新鲜度（matrix-tools#193）：段范围推导以本地 tag 为事实源，
    # 缺已发版 tag 会把上一版条目折叠进新段。
    if not ensure_local_tags_fresh(repo_dir, rep):
        return emit(rep)

    # 目标版本必须高于当前最高 tag
    tags = gen_changelogs.tags_in_order(repo_dir)
    if not tags:
        rep.red(args.repo, "仓里没有任何版本 tag（浅克隆？全新仓？）",
                "浅克隆请用完整克隆；全新仓应先发一个版本")
        return emit(rep)
    if gen_changelogs.semver_key(args.version) <= gen_changelogs.semver_key(tags[0]):
        rep.red(args.repo,
                f"版本 {args.version} 不高于当前最高 tag {tags[0]}",
                f"换一个高于 {tags[0]} 的版本号")
        return emit(rep)

    # 生成
    content = gen_changelogs.render(repo_dir, args.repo, args.version)
    changelog = repo_dir / "CHANGELOG.md"
    if not changelog.exists():
        rep.red(args.repo, "仓里没有 CHANGELOG.md",
                "先跑一次 gen_changelogs.py 生成初始 CHANGELOG")
        return emit(rep)

    # 自洽：写进去的内容必须与生成器再次生成的一致
    regenerated = gen_changelogs.render(repo_dir, args.repo, args.version)
    if regenerated != content:
        rep.red(args.repo, "生成结果自相矛盾（两次生成不一致）")
        return emit(rep)

    old = changelog.read_text(encoding="utf-8")
    if old == content:
        rep.info(args.repo, f"CHANGELOG 已是目标状态（{args.version} 段已在）",
                 "不需要预写")
        return emit(rep)

    branch_name = args.branch or f"chore/changelog-prewrite-{args.version}"
    if git_out_opt(repo_dir, "rev-parse", "--verify", branch_name):
        rep.red(args.repo, f"分支 {branch_name} 已存在",
                "换个分支名，或先把它删掉")
        return emit(rep)

    if args.dry_run:
        rep.info(args.repo, f"[dry-run] 将把 CHANGELOG.md 更新为含 {args.version} 段",
                 f"当前分支 {branch}")
        return emit(rep)

    changelog.write_text(content, encoding="utf-8")

    # **只**提交 CHANGELOG.md —— 混入别的文件会被 squash 合成一个提交，
    # 那就不再是「只改 CHANGELOG.md」，生成器的剔除判据（按实际改了什么文件）
    # 就会失效，预写段内容也会与事后重生成不一致。
    run(["git", "-C", str(repo_dir), "add", "CHANGELOG.md"])
    staged = git_out(repo_dir, "diff", "--cached", "--name-only")
    if staged.strip() != "CHANGELOG.md":
        run(["git", "-C", str(repo_dir), "reset", "--quiet"])
        rep.red(args.repo, f"暂存区不只 CHANGELOG.md（{staged}），已撤销暂存",
                "预写段必须单独成一个提交")
        return emit(rep)

    run(["git", "-C", str(repo_dir), "checkout", "-b", branch_name])
    msg = commit_message_file(
        f"docs(changelog): 预写 {args.version} 待发版段\n\n"
        f"由 release.py prewrite 生成。\n"
        f"本提交**只**改 CHANGELOG.md——混入别的文件会被 squash 合成一个提交，\n"
        f"生成器按「实际改了哪些文件」剔除零信息量提交的判据就会失效。\n"
    )
    run(["git", "-C", str(repo_dir), "commit", "-F", str(msg)])
    run(["git", "-C", str(repo_dir), "push", "-u", "origin", branch_name])

    rep.info(args.repo, f"已提交并推送分支 {branch_name}",
             f"合并后再执行：release.py tag --repo {args.repo} --version {args.version}")
    return emit(rep)


# ---------------------------------------------------------------- tag


def floor_gate_problems(root: Path, repo: str, ref: str = "HEAD",
                         tags_of=None) -> list[dict]:
    """打 tag **那一刻**的依赖地板时效：ref 处 go.mod 的第一方依赖地板，
    相对「现在」的依赖最新版本，是否已落后。

    ## 为什么用「现在」而不是 ref 的提交时刻

    这一道检查要回答的问题是：**这个快照现在发出去，地板新不新**。
    若改用 ref 的提交时刻（`verify_tag_floor --ref HEAD` 的口径），
    一个「HEAD 很久没动、依赖后来更新了」的仓会被判绿 ——
    而它今天发版就会把落后地板发出去。

    ⇒ 两个口径问的是两个问题，缺一不可：
      · `--ref HEAD`（when = ref 时刻）：这个提交落下时地板新不新；
      · 本函数（when = 现在）：**现在**拿这个快照去发，地板新不新。

    ## 为什么要在这里（而不是只靠 CI）

    实测 2026-10-26：发 tag 前跑 `verify_tag_floor --latest-only` 是绿的，
    但它只判**已存在**的 tag —— 即将新建的那个 tag 它压根看不见 ⇒
    于是一路绿灯打出了两个「发版时刻地板就已落后」的 tag
    （textx v0.7.0 钉 oekit/pkg v0.20.0 而最新已 v0.28.0；
    queue v0.6.4 钉 oekit/concurrency v0.19.0 而最新已 v0.22.0），
    被 CI 的 `Release floor` job 当场照出来。tag 受 ruleset 保护**不能重打**
    ⇒ 只能补发 v0.7.1 / v0.6.5 还债。

    ⇒ 打 tag 这个动作本身必须自己会拒绝，不能指望人记得先跑对口径的门禁。

    ## 判定复用

    取数与判定都复用 `verify_tag_floor`（那是同一件事的判据本体）：
      · 版本清单一律以**远端**为准，本地克隆只贡献「发布日期精度」
        （`deps_tags` 的 docstring 写明了为什么不能反过来）；
      · 判不了一律算问题（硬规则 3：判不了 ≠ 没问题）。
    """
    import verify_tag_floor as vtf

    gomod = vtf.local_go_mod(str(root), repo, ref)
    if gomod is None:
        return [{"dep": "*", "floor": "", "should_be": None, "released_at": None,
                 "note": f"取不到 {repo}@{ref} 的 go.mod（判不了）"}]
    floors = vtf.floors_from_go_mod(gomod)
    if not floors:
        return []          # 没有第一方依赖 ⇒ 没有地板可判

    when = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if tags_of is None:
        def tags_of(owner: str, drepo: str, min_version: str | None = None):
            return vtf.deps_tags(owner, drepo, min_version, local_bases=(str(root),))
    return vtf.check_ref(repo, ref, when, floors, tags_of)


def report_floor_gate(rep: Report, repo: str, problems: list[dict]) -> None:
    """把 floor_gate_problems 的结果写进报告。**有 problems 就返回 False**。"""
    if not problems:
        rep.info(repo, "打 tag 那一刻的依赖地板时效：通过")
        return True
    for pr in problems:
        note = pr.get("note") or ""
        if note:
            rep.red(repo, f"依赖地板判不了：{note}",
                    "判不了 ≠ 没问题——重试（可能是网络/限流）或修好取数；"
                    "确实要跳过就显式加 --skip-floor-check \"<理由>\"")
        else:
            released = pr.get("released_at")
            rep.red(repo,
                    f"依赖地板已落后：{pr['dep']} 地板 {pr['floor']}，"
                    f"打 tag 这一刻最新已是 {pr['should_be']}"
                    + (f"（发布于 {released}）" if released else ""),
                    "抬 go.mod 地板 → go mod tidy → 重新发版；"
                    "tag 打完不能重打（ruleset 保护）")
    return False


def cmd_tag(args) -> int:
    """打 annotated tag：前置条件全满足才打。"""
    root = Path(args.root).resolve()
    repo_dir = root / args.repo
    rep = Report(title=f"打 tag {args.repo} {args.version}")

    if not (repo_dir / ".git").exists():
        rep.red(args.repo, f"不是 git 仓：{repo_dir}")
        return emit(rep)

    clean, branch = repo_state(repo_dir)
    if not clean:
        rep.red(args.repo, "工作区不干净，拒绝打 tag",
                "tag 会指向当前 HEAD——工作区有未提交改动时，tag 快照与提交版不一致")
        return emit(rep)
    if branch != "main":
        rep.red(args.repo, f"当前分支是 {branch}，不是 main",
                "tag 必须打在合并后的 main 上（预写段提交被 squash 后会改写 subject）")
        return emit(rep)

    # 本地 tag 新鲜度（matrix-tools#193）：tag 时刻的「快照自洽」重生成
    # 同样以本地 tag 为事实源，盲区与 prewrite 相同。
    if not ensure_local_tags_fresh(repo_dir, rep):
        return emit(rep)

    # tag 不能已存在
    if git_out_opt(repo_dir, "tag", "--list", args.version):
        rep.red(args.repo, f"本地已有 tag {args.version}")
        return emit(rep)
    remote_tags = run(["git", "-C", str(repo_dir), "ls-remote", "--tags", "origin",
                       args.version], check=False).stdout.strip()
    if remote_tags:
        rep.red(args.repo, f"远端已有 tag {args.version}",
                "tag 受 ruleset 保护时不能重打——那会破坏下游 go.sum 的 h1")
        return emit(rep)

    # CHANGELOG 必须含该版本段
    changelog = repo_dir / "CHANGELOG.md"
    if not changelog.exists():
        rep.red(args.repo, "仓里没有 CHANGELOG.md")
        return emit(rep)
    if f"## [{args.version}]" not in changelog.read_text(encoding="utf-8"):
        rep.red(args.repo, f"CHANGELOG.md 里没有 {args.version} 版本段",
                f"先执行 release.py prewrite --repo {args.repo} --version {args.version}")
        return emit(rep)

    # **快照自洽**：tag 快照里的 CHANGELOG 必须与「事后重生成」一致。
    # 这条是「预写 → 提交 → 打 tag」三步里最容易错的一环：
    # 预写时看到的 subject 与合并后（squash 追加 (#N)）不同。
    regenerated = gen_changelogs.render(repo_dir, args.repo, args.version)
    if regenerated != changelog.read_text(encoding="utf-8"):
        rep.red(args.repo, "CHANGELOG.md 与「事后重生成」不一致，打 tag 会留下不一致的快照",
                "先跑：python3 scripts/gen_changelogs.py --repo "
                f"{args.repo} --next-version {args.version} 并提交差异")
        return emit(rep)

    # 打 tag 那一刻的依赖地板时效（2026-10-27 加）
    #
    # 为什么放在打 tag 的**动作里**而不是只靠 CI：
    # 上一轮亲手踩过 —— 发 tag 前跑 `verify_tag_floor --latest-only` 是绿的，
    # 但它只判**已存在**的 tag，即将新建的那个它压根看不见 ⇒ 一路绿灯打出了
    # 两个「发版时刻地板就已落后」的 tag，被 CI 当场照出来，而 tag 不能重打。
    if args.skip_floor_check:
        rep.yellow(args.repo,
                   f"已显式跳过打 tag 前的依赖地板时效检查（理由：{args.skip_floor_check}）",
                   "跳过意味着这个 tag 可能带着落后地板发出去——"
                   "tag 受 ruleset 保护、打完不能重打，只能靠后续版本补齐")
    elif not report_floor_gate(rep, args.repo,
                                floor_gate_problems(root, args.repo, "HEAD")):
        return emit(rep)

    if args.dry_run:
        rep.info(args.repo, f"[dry-run] 将在 {git_out(repo_dir, 'rev-parse', 'HEAD')[:8]} 上打 tag {args.version}")
        return emit(rep)

    msg = commit_message_file(f"{args.version}\n")
    run(["git", "-C", str(repo_dir), "tag", "-a", args.version, "-F", str(msg)])
    run(["git", "-C", str(repo_dir), "push", "origin", args.version])
    rep.info(args.repo, f"已打并推送 annotated tag {args.version}",
             "下一步：release.py sync-matrix 刷新矩阵源并同步站点副本")
    return emit(rep)


# ---------------------------------------------------------------- sync-matrix


def _floor_bumps(doc: dict) -> dict:
    """versions.json 里的 floorBumps 登记 → {仓名: 条目列表}。"""
    out: dict[str, list] = {}
    for section in ("modules", "facades"):
        for entry in doc.get(section, []):
            repo = entry.get("repo")
            if repo:
                out[repo] = entry.get("floorBumps") or []
    return out


# 站点侧的 modules.json 副本清单（真相源 = 矩阵源 modules.json）。
# ⚠️ **两份都要同步**：只同步 data/ 那份 ⇒ 对外发布的 docs/public/modules.json
# 与矩阵源漂移 ⇒ 本仓主干的 site-modules-copy 门禁判红（issue matrix-tools#338）。
# 2026-12-11 实测就是这个形态：手工同步漏了 docs/public 那份，
# 而站点仓自己的 CI 不暴露（它只验「生成物 vs 站点自己的副本」）。
SITE_MODULES_COPIES = ("data/modules.json", "docs/public/modules.json")


def sync_site_modules(mt: Path, site: Path, rep: Report) -> str:
    """把矩阵源 modules.json 拷到站点的**每一份**副本。

    为什么必须由工具做（以前是**纯手工动作**）：
    站点 AGENTS.md 写明「本仓 data/modules.json 是该文件的副本……内容必须逐字段一致」，
    CONTRIBUTING 发版第 4 步也写着「同步站点 data/modules.json」——
    但三处承诺一处机器校验都没有（2026-10-21 漏过一次：站点副本缺 llm/port，
    当时没有任何反馈会报出来）。⇒ 这一步交给发布工具，才不会「忘了也没人报」。

    **为什么是「每一份」而不是一份**（issue matrix-tools#338）：
    站点持有矩阵源 modules.json 的**两份**副本——
    `data/modules.json`（生成器吃它）与 `docs/public/modules.json`
    （对外发布的静态副本，https://oagentkit.github.io/modules.json）。
    2026-12-11 实测：手工同步只改了 data/ 那份 ⇒ 另一份漏 ⇒
    本仓主干 run #674 的 site-modules-copy job 判红，matrix-tools main 持续红。
    ⇒ 工具层把两份一起拷，漏拷不再可能静默过闸。

    纪律不变：**源先、副本后**——本函数只做本地拷贝，
    源仓的 PR 先合、副本仓的 PR 后合（由操作者分两次提交）。

    返回：copied / same / missing
      （任一副本被拷 ⇒ copied；全都一致 ⇒ same；源或任一副本缺失 ⇒ missing）
    """
    src = mt / "modules.json"
    if not src.is_file():
        rep.yellow("站点", f"找不到矩阵源 {src}")
        return "missing"
    src_bytes = src.read_bytes()
    statuses: list[str] = []
    for rel in SITE_MODULES_COPIES:
        dst = site / rel
        if not dst.is_file():
            rep.yellow("站点", f"找不到站点副本 {dst}",
                       "站点仓还没建，或该副本所在目录被删了")
            statuses.append("missing")
            continue
        if dst.read_bytes() == src_bytes:
            rep.info("站点", f"站点 {rel} 已与矩阵源一致")
            statuses.append("same")
            continue
        dst.write_bytes(src_bytes)
        rep.info("站点", f"已把矩阵源 modules.json 拷到站点 {rel}",
                 "两个仓一起提交（源先、副本后）")
        statuses.append("copied")
    if "missing" in statuses:
        return "missing"
    if "copied" in statuses:
        return "copied"
    return "same"


# 站点侧的**生成物副本**清单（真相源 = 矩阵源 + 生成器，不是手抄，也不是拷贝）。
# llms.txt 与 scenarios.md 是 gen_llms_txt.py 的**逐字节副本**
# ⇒ 只能由生成器重新生成：拷一个「上次生成的旧版」仍然是漂的。
# ⚠️ issue matrix-tools#338：2026-12-11 实测，同一轮手工同步漏了
#    docs/public/modules.json 与 docs/public/llms.txt 两份 ⇒ 矩阵主干门禁红。
SITE_GENERATED_DOCS = (
    ("docs/public/llms.txt", "--out"),
    ("docs/reference/scenarios.md", "--out-page"),
)

SITE_BASE_URL = "https://oagentkit.github.io"


def sync_site_llms_docs(mt: Path, site: Path, rep: Report) -> str:
    """用 gen_llms_txt.py 重新生成站点的 llms.txt 与 scenarios.md 两份副本。

    为什么必须由工具做（以前是**纯手工动作**）：
    这两份是生成器的**逐字节副本** ⇒ 手改会在下次生成时消失；
    而「跑一下生成器、把产物拷到站点」这一步**没有任何机器约束** ⇒ 漏了没人报。
    实测 2026-12-11：同一轮同步漏了 llms.txt（仍写 85 包，源已 87 包）
    ⇒ 本仓主干 site-modules-copy 门禁判红。

    纪律不变：**源先、副本后**——本函数只做本地写入，
    源仓的 PR 先合、副本仓的 PR 后合（由操作者分两次提交）。

    返回：regenerated / same / missing
    """
    gen = mt / "scripts" / "gen_llms_txt.py"
    matrix_src = mt / "modules.json"
    versions = mt / "versions.json"
    if not gen.is_file() or not matrix_src.is_file():
        rep.yellow("站点", f"找不到生成器 {gen} 或矩阵源 {matrix_src}")
        return "missing"

    targets: list[tuple[str, Path]] = []
    for rel, _flag in SITE_GENERATED_DOCS:
        dst = site / rel
        if not dst.parent.is_dir():
            rep.yellow("站点", f"找不到站点副本所在目录 {dst.parent}",
                       "站点仓还没建，或目录结构变了")
            return "missing"
        targets.append((rel, dst))

    import tempfile

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        out_llms = tmp / "llms.txt"
        out_page = tmp / "scenarios.md"
        p = run([sys.executable, str(gen),
                 "--matrix", str(matrix_src),
                 "--out", str(out_llms),
                 "--out-page", str(out_page),
                 "--site", SITE_BASE_URL,
                 "--versions", str(versions)],
                check=False)
        if p.returncode != 0:
            rep.yellow("站点", f"gen_llms_txt.py 失败：\n{p.stdout}\n{p.stderr}",
                       "生成器没跑成功 ⇒ 判不了；站点副本保持原样（别手抄）")
            return "missing"
        produced = [out_llms, out_page]
        changed = False
        for (rel, dst), src_file in zip(targets, produced):
            new_bytes = src_file.read_bytes()
            if not dst.is_file() or dst.read_bytes() != new_bytes:
                dst.write_bytes(new_bytes)
                changed = True
                rep.info("站点", f"已用生成器重新生成站点 {rel}",
                         "两个仓一起提交（源先、副本后）")
            else:
                rep.info("站点", f"站点 {rel} 已与源生成一致")
    return "regenerated" if changed else "same"


def sync_site_module_pages(site: Path, rep: Report) -> str:
    """用站点仓**自己的**生成器重新生成 modules.json 派生的模块页。

    为什么必须由工具做（issue matrix-tools#351，2026-12-12 实测）：
    站点持有矩阵源 modules.json 的两份副本（`data/` 与 `docs/public/`），
    而 `docs/reference/packages.md` 等 21 个文件是**站点仓自己的生成器**
    （`scripts/gen_module_pages.py` = `npm run gen:modules`）**从 data/modules.json 生成的**。
    ⇒ 「拷副本」这一步做完之后，还有**一层「从拷过去的数据再生成」**，
    而这一层以前**没有人负责** ⇒ 每次矩阵 latest 变动后，站点 main 的 packages.md 就陈旧
    ⇒ **下一个站点 PR 的构建门禁**（`gen_module_pages.py --check`）当场判红。

    实测：2026-12-12 obs.latest v0.11.2 → v0.12.0 后，站点 PR #144 的
    「Build VitePress (no deploy)」红在
    「以下文件与 modules.json 不同步，请跑 npm run gen:modules：- docs/reference/packages.md」，
    而 `data/modules.json` 在 main 上**早已**是 v0.12.0（上一轮只同步了副本，没重生成模块页）。

    做法：先 `--check`（判当前是否陈旧，**不写文件**），陈旧才重跑生成器 ⇒ 幂等、
    且「没陈旧」时一个字都不动。生成器跑完再 `--check` 一次：仍不绿 ⇒ **判不了**
    （黄色，不静默放过）。

    返回：regenerated / same / missing
    """
    gen = site / "scripts" / "gen_module_pages.py"
    if not gen.is_file():
        rep.yellow("站点", f"找不到站点生成器 {gen}",
                   "站点仓还没建，或生成器改名/移位了；站点生成物保持原样")
        return "missing"

    chk = run([sys.executable, str(gen), "--check"], cwd=str(site), check=False)
    if chk.returncode == 0:
        rep.info("站点", "站点生成物（packages.md 等）已与 modules.json 同步")
        return "same"

    rep.info("站点", "站点生成物与 modules.json 不同步，重跑站点生成器",
             "生成器输出见下方；改动要随副本一起提交")
    gen_run = run([sys.executable, str(gen)], cwd=str(site), check=False)
    if gen_run.returncode != 0:
        rep.yellow("站点", f"gen_module_pages.py 失败：\n{gen_run.stdout}\n{gen_run.stderr}",
                   "生成器没跑成功 ⇒ 判不了；站点生成物保持原样（别手抄）")
        return "missing"

    re_chk = run([sys.executable, str(gen), "--check"], cwd=str(site), check=False)
    if re_chk.returncode != 0:
        rep.yellow("站点", f"重跑生成器后仍不同步：\n{re_chk.stdout}\n{re_chk.stderr}",
                   "判不了 ⇒ 别提交；先查站点生成器")
        return "missing"

    rep.info("站点", "已用站点生成器重新生成模块页（packages.md 等）",
             "改动随副本一起提交（源先、副本后）")
    return "regenerated"


def cmd_sync_matrix(args) -> int:
    """刷新矩阵源 versions.json → 拷到站点副本 → 给出提交指引。

    这一步过去**不在任何 runbook 里**，而它缺失的后果是：
    源的 latest 陈旧没人查、站点副本与源漂移、跨仓门禁在时间窗里红。

    两个曾经漏掉的义务（issue matrix-tools#133）：
    ① floorBumps 必须**现算**（它要读各仓相邻两个 tag 处的 go.mod 差异），
       以前这里不传本地根 ⇒ 生成器只能「搬运既有值」⇒ 门面每次抬地板，
       矩阵源都会少一条「下游必须跑 go mod tidy」的登记。
    ② 站点的**每一份** modules.json 副本必须跟着拷
       （data/modules.json 与 docs/public/modules.json；以前是纯手工动作，漏了没人报，
       2026-12-11 实测漏了一份 ⇒ 本仓主干门禁判红，见 issue matrix-tools#338）。
    """
    root = Path(args.root).resolve()
    mt = root / "matrix-tools"
    site = root / args.site
    rep = Report(title="同步矩阵源与站点副本")

    src = mt / "versions.json"
    if not src.is_file():
        rep.red("matrix-tools", f"找不到 {src}")
        return emit(rep)

    regen = mt / "versions.json.regen"
    p = run([sys.executable, str(mt / "scripts" / "gen_versions.py"),
             "--org", args.org, "--floor-root", str(root), "--out", str(regen)],
            check=False)
    if p.returncode != 0:
        regen.unlink(missing_ok=True)
        rep.red("matrix-tools", f"gen_versions.py 失败：\n{p.stdout}\n{p.stderr}")
        return emit(rep)

    before = json.loads(src.read_text(encoding="utf-8"))
    after = json.loads(regen.read_text(encoding="utf-8"))

    def latest_map(d):
        out = {}
        for m in d.get("modules", []):
            out[m["repo"]] = m.get("latest")
        for f in d.get("facades", []):
            out[f["repo"]] = f.get("latest")
        return out

    lb, la = latest_map(before), latest_map(after)
    changed = {k: (lb.get(k), la.get(k)) for k in set(lb) | set(la) if lb.get(k) != la.get(k)}

    # floorBumps 的来源：生成器把「现算 / 搬运」打在 stdout。
    # 「搬运」= 这次没算出来、沿用了旧值 ⇒ 旧值可能少条目（那正是 #133 的病根），
    # 所以它要报成**黄灯**而不是普通信息，让操作者看得见。
    fb_note = ""
    for line in (p.stdout or "").splitlines():
        if "floorBumps" in line and "来源" in line:
            fb_note = line.strip().lstrip("# ").strip()
    if not fb_note:
        rep.yellow("matrix-tools", "生成器没打印 floorBumps 来源说明",
                   "无法确认这次是现算还是搬运，先查 gen_versions.py")
    elif "搬运" in fb_note:
        rep.yellow("matrix-tools", fb_note,
                   "各仓克隆的 tag 历史不全 ⇒ 抬地板条目可能被少算；"
                   "把各仓 fetch --unshallow --tags 后重跑")
    else:
        rep.info("matrix-tools", fb_note)

    fb_before, fb_after = _floor_bumps(before), _floor_bumps(after)
    fb_changed = {k: (len(fb_before.get(k, [])), len(fb_after.get(k, [])))
                  for k in set(fb_before) | set(fb_after)
                  if fb_before.get(k, []) != fb_after.get(k, [])}

    site_copy = site / "docs" / "public" / "versions.json"
    site_latest = None
    if site_copy.is_file():
        site_latest = latest_map(json.loads(site_copy.read_text(encoding="utf-8")))

    src_text = src.read_text(encoding="utf-8")
    regen_text = regen.read_text(encoding="utf-8")
    content_changed = regen_text != src_text
    other_changed = content_changed and not (changed or fb_changed)

    if args.dry_run:
        rep.info("matrix-tools", f"[dry-run] latest 变化：{changed or '（无）'}")
        rep.info("matrix-tools", f"[dry-run] floorBumps 变化：{fb_changed or '（无）'}")
        rep.info("matrix-tools",
                 f"[dry-run] 其它字段变化：{'有（重生成结果与源不同）' if other_changed else '（无）'}")
        rep.info("站点", f"[dry-run] 站点副本 latest：{site_latest}")
        regen.unlink(missing_ok=True)
        return emit(rep)

    # 写回条件：**整份生成物与源不同**就写回，不是只看 latest / floorBumps。
    # 只看 latest 是不够的 —— 那正是「工具算对了却被丢掉」的老形态：
    # 抬地板的登记差一条时 latest 可能没变（没发新版本），
    # packages / breakingIndex / depFloor 等字段的变化同样会在 latest 与
    # floorBumps 都没变时被静默丢弃（回填 CHANGELOG 段、modules.json 增包、
    # 依赖漂移都可能只动这些字段）。生成器已重新产出整份文件 ⇒ 内容不同即刷新。
    if content_changed:
        src.write_text(regen_text, encoding="utf-8")
        extra = ("；其它字段（packages / breakingIndex / depFloor 等）有变化"
                 if other_changed else "")
        rep.info("matrix-tools", f"已刷新 versions.json：latest {changed or '（无）'}；"
                                 f"floorBumps {fb_changed or '（无）'}{extra}",
                 "提交它，并把刷新后的文件拷到站点 docs/public/versions.json")
    else:
        rep.info("matrix-tools",
                 "versions.json 与重生成结果一致（latest / floorBumps 及其它字段均无变化）")
    regen.unlink(missing_ok=True)

    if site_copy.is_file():
        shutil_copy = src.read_text(encoding="utf-8")
        if site_copy.read_text(encoding="utf-8") != shutil_copy:
            site_copy.write_text(shutil_copy, encoding="utf-8")
            rep.info("站点", "已把刷新后的 versions.json 拷到站点副本",
                     "两个仓一起提交（源先、副本后）")
        else:
            rep.info("站点", "站点副本已与源一致")
    else:
        rep.yellow("站点", f"找不到站点副本 {site_copy}",
                   "站点路径不对，或站点仓还没建")

    sync_site_modules(mt, site, rep)
    sync_site_llms_docs(mt, site, rep)
    sync_site_module_pages(site, rep)

    return emit(rep)


# ---------------------------------------------------------------- doctor


def cmd_doctor(args) -> int:
    """只检查，不改任何东西：发版前的体检。"""
    root = Path(args.root).resolve()
    repo_dir = root / args.repo
    rep = Report(title=f"发版体检 {args.repo} {args.version}")

    if not (repo_dir / ".git").exists():
        rep.red(args.repo, f"不是 git 仓：{repo_dir}")
        return emit(rep)

    clean, branch = repo_state(repo_dir)
    rep.info(args.repo, f"分支 {branch}，工作区{'干净' if clean else '不干净'}")

    # 本机 golangci-lint 版本 vs CI default（oagentkit/matrix-tools#212）：
    # CI（oagentkit/.github go-ci.yml）固定 golangci-lint-version default——
    # 本机版本不一致时同一份代码两版结论可能相反（v2.15 起 errcheck 检查
    # error 型 channel 接收、与 staticcheck S1005 对 `_ =` 形态互斥，v2.14
    # 不报 ⇒ 假红卡发版）。装了但版本不符 ⇒ 红（用错版本判红绿都不可信）；
    # 没装 ⇒ 放行（CI 兜底）。
    _gcl = shutil.which("golangci-lint")
    if _gcl:
        # ⚠️ 不用 --format：v2.x CLI 无该 flag（oekit 侧 fba39c8 同款踩坑，
        # returncode!=0 ⇒ _local="" ⇒ 检查静默失效）——裸 version 输出正则提版。
        _lv = run(["golangci-lint", "version"], check=False)
        _m = re.search(r"v?\d+\.\d+\.\d+", (_lv.stdout or "") + (_lv.stderr or ""))
        _local = _m.group(0) if (_lv.returncode == 0 and _m) else ""
        if _local and not _local.lstrip("vV").startswith(
                CI_GOLANGCI_VERSION.lstrip("vV")):
            rep.red(args.repo, f"本机 golangci-lint {_local} ≠ CI "
                    f"{CI_GOLANGCI_VERSION}（go-ci.yml default）——两版判据有差，"
                    "先装 CI 版本再本地判红绿",
                    f"装法示例：go install github.com/golangci/golangci-lint/v2/"
                    f"cmd/golangci-lint@v{CI_GOLANGCI_VERSION.lstrip('v')}")
        elif _local:
            rep.info(args.repo, f"本机 golangci-lint {_local}（= CI default，判定口径一致）")

    # 本地 tag 新鲜度 + main 侧 CHANGELOG 连续性（matrix-tools#193）
    ensure_local_tags_fresh(repo_dir, rep)

    # main 侧连续性：每个已发版 tag 在 main CHANGELOG 里必须有本版段。
    # #234 的 tag_reachability 守「tag 快照缺本版段」（tag 侧盲区），
    # 这里补镜像面。判定交给既有独立 oracle（verify_changelog_coverage，
    # 子进程调用，判定不共享），--repo 裁到本仓。
    cov = HERE / "verify_changelog_coverage.py"
    if cov.is_file():
        p = run([sys.executable, str(cov), "--root", str(root), "--repo", args.repo],
                check=False)
        if p.returncode != 0:
            errs = [ln.strip() for ln in p.stdout.splitlines()
                    if "❌" in ln or "   ❌" in ln]
            hint = ("详单：\n" + "\n".join(errs[:10])) if errs else \
                f"先跑：python3 scripts/verify_changelog_coverage.py --root {root}"
            rep.red(args.repo, "main CHANGELOG 连续性检查未过（已发版 tag 缺版本段/条目）",
                    hint)
        else:
            rep.info(args.repo, "main CHANGELOG 连续性：已发版 tag 全部有版本段")

    tags = gen_changelogs.tags_in_order(repo_dir)
    if tags:
        rep.info(args.repo, f"最高 tag {tags[0]}")
        if gen_changelogs.semver_key(args.version) <= gen_changelogs.semver_key(tags[0]):
            rep.red(args.repo, f"版本 {args.version} 不高于最高 tag {tags[0]}")
    else:
        rep.red(args.repo, "没有任何版本 tag")

    changelog = repo_dir / "CHANGELOG.md"
    if changelog.exists():
        text = changelog.read_text(encoding="utf-8")
        if f"## [{args.version}]" in text:
            rep.info(args.repo, f"CHANGELOG 已含 {args.version} 段")
            regenerated = gen_changelogs.render(repo_dir, args.repo, args.version)
            if regenerated == text:
                rep.info(args.repo, "CHANGELOG 与事后重生成一致（tag 快照会自洽）")
            else:
                rep.red(args.repo, "CHANGELOG 与事后重生成不一致",
                        f"先跑 gen_changelogs.py --repo {args.repo} "
                        f"--next-version {args.version} 并提交差异")
        else:
            rep.yellow(args.repo, f"CHANGELOG 还没有 {args.version} 段",
                       f"先跑 release.py prewrite --repo {args.repo} --version {args.version}")
    else:
        rep.red(args.repo, "没有 CHANGELOG.md")

    # 依赖地板时效（发版时刻的地板必须是当时的最新）。
    #
    # ⚠️ 只看**本仓**的依赖：地板报告器是全矩阵口径，
    # 而别的仓欠账不是本仓的阻塞项（否则每发一版都要先修完全矩阵的欠账，
    # 那正是「发版跑步机」）。
    # 用 --json 取机器可读结果再按仓过滤，而不是解析人类可读输出。
    dep = HERE / "verify_dep_floors.py"
    if dep.is_file():
        p = run([sys.executable, str(dep), "--org", args.org, "--json"], check=False)
        try:
            payload = json.loads(p.stdout)
        except ValueError:
            payload = None
        if payload is None:
            rep.yellow(args.repo, "依赖地板取数失败（判不了），未做地板校验",
                       "网络或脚本问题——判不了不能当成「地板没问题」")
        else:
            rows = [r for r in payload.get("rows", []) if r.get("repo") == args.repo]
            bad = [r for r in rows if r.get("state") != "ok"]
            for r in bad:
                rep.red(args.repo,
                        f"依赖 {r.get('dep')} 钉在 {r.get('pinned')}，远端最新是 {r.get('latest')}",
                        f"先发一版把地板抬到 {r.get('latest')}，再发本仓——"
                        "打 tag 时刻的地板必须是当时的最新")
            if not bad and rows:
                rep.info(args.repo, f"依赖地板满足发版条件（{len(rows)} 条第一方依赖）")
            elif not rows:
                rep.yellow(args.repo, "没有取到本仓的依赖地板记录（判不了）")

    return emit(rep)


# ---------------------------------------------------------------- 入口


def main() -> int:
    ap = argparse.ArgumentParser(description="发版动作脚本（预写 / 打 tag / 同步矩阵源）")
    ap.add_argument("--root", default=".", help="矩阵根目录")
    ap.add_argument("--org", default=DEFAULT_ORG, help="组织名")
    ap.add_argument("--dry-run", action="store_true", help="只演练，不改动")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("prewrite", help="预写待发版段（只改 CHANGELOG.md）")
    p.add_argument("--repo", required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--branch", help="分支名（默认 chore/changelog-prewrite-<version>）")
    p.set_defaults(func=cmd_prewrite)

    t = sub.add_parser("tag", help="打 annotated tag")
    t.add_argument("--repo", required=True)
    t.add_argument("--version", required=True)
    t.add_argument("--skip-floor-check", default="", metavar="理由",
                   help="显式跳过「打 tag 那一刻的依赖地板时效」检查。"
                        "必须写理由（会原样记进输出）——"
                        "跳过意味着这个 tag 可能带着落后地板发出去，"
                        "而 tag 受 ruleset 保护、打完不能重打")
    t.set_defaults(func=cmd_tag)

    s = sub.add_parser("sync-matrix", help="刷新矩阵源并同步站点副本")
    s.add_argument("--site", default="oagentkit.github.io")
    s.set_defaults(func=cmd_sync_matrix)

    d = sub.add_parser("doctor", help="发版前体检（只读）")
    d.add_argument("--repo", required=True)
    d.add_argument("--version", required=True)
    d.set_defaults(func=cmd_doctor)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
