#!/usr/bin/env python3
"""sync-matrix 的自测：接线、降级路径、站点副本同步。

为什么要有这个自测（issue matrix-tools#133）：
`release.py sync-matrix` 的两个义务曾经**没有任何机器约束**——

  ① 不传本地根 ⇒ 生成器算不出 floorBumps，只能「搬运既有值」
     ⇒ 门面每次抬地板，矩阵源都少一条「下游必须跑 go mod tidy」的登记；
  ② 不拷 `site/data/modules.json` ⇒ 站点副本同步是**纯手工动作**，漏了没人报。
     ⚠️ 站点有**两份** modules.json 副本（data/ 与 docs/public/）⇒ 只拷一份
     就是漏（issue matrix-tools#338：2026-12-11 实测漏了 docs/public 那份，
     本仓主干 site-modules-copy 门禁判红）。

这两条都不会让任何门禁变红（门禁要么自己重算事实、要么压根不查这个字段），
所以「谁把它改回去」不会被发现 ⇒ 必须有一个自测把接线钉住。

自测覆盖：
  T1 floorBumps 的来源选择：给了本地根 ⇒ **现算**；没给 ⇒ **搬运**（退化路径仍在）
  T2 站点**每一份**副本的同步：内容不同 ⇒ 拷贝；已一致 ⇒ 不动；缺文件 ⇒ 报可疑；
     且「只有 docs/public 那份陈旧」时它也必须被同步（#338 的病根形状）
  T4 站点 llms.txt / scenarios.md 两份**生成物副本**：由生成器重新生成（不是拷贝）；
     已一致 ⇒ 不动；站点目录不在 ⇒ 报可疑
  T3 接线（AST 判定，不靠人读）：cmd_sync_matrix 调生成器时必须带 --floor-root，
     且必须调用站点副本同步
  T5 写回条件是「整份生成物与源不同」：latest/floorBumps 都没变、但 packages /
     breakingIndex 变了时必须写回并同步站点副本（不许静默丢弃 + 误报均无变化）；
     生成物一致时幂等不改写；dry-run 只报告不写
"""

from __future__ import annotations

import ast
import contextlib
import io
import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import gen_versions  # noqa: E402  生成器（取数层）
import release  # noqa: E402  发版工具
from judge_report import Report  # noqa: E402  报告层


# 入口冒烟声明（通用守卫 scripts/verify_cli_smoke.py 会真跑一次）
# ⚠️ 这组参数必须**无副作用**、且能让脚本**真正走完入口**（不能只让 argparse 早退）。
SMOKE_ARGS = []

def _git(d: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(d), *args], check=True,
                   capture_output=True, text=True)


def _make_repo(root: Path, name: str = "demo") -> None:
    """造一个有两个 tag、且第二个 tag 抬了依赖地板的本地 git 仓。"""
    d = root / name
    d.mkdir(parents=True)
    _git(d, "init", "-q")
    _git(d, "config", "user.email", "t@example.com")
    _git(d, "config", "user.name", "t")
    (d / "go.mod").write_text(
        "module example.com/demo\n\nrequire github.com/oekit/pkg v0.1.0\n", encoding="utf-8")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "v0.1.0")
    _git(d, "tag", "-a", "v0.1.0", "-m", "v0.1.0")
    (d / "go.mod").write_text(
        "module example.com/demo\n\nrequire github.com/oekit/pkg v0.2.0\n", encoding="utf-8")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "v0.2.0")
    _git(d, "tag", "-a", "v0.2.0", "-m", "v0.2.0")


class _Args:
    """floor_bumps_map 只需要这几个字段；显式写出来免得签名变了悄悄失效。

    2026-10-31 补 org：floor_bumps_map 拿 org 去做「本地 tag 完整性」的远端对账
    （远端 tag 集合是基准），少这个字段就会 AttributeError —— CI 的 Scripts job
    就是这样红过一次（本地自测清单漏了 scripts/test_*.py，没提前发现）。
    """

    def __init__(self, root=None, floor_root=None, preserve_from=None,
                 no_preserve=False, org=None):
        self.root = root
        self.floor_root = floor_root
        self.preserve_from = preserve_from
        self.no_preserve = no_preserve
        self.org = org


def t1_source_selection() -> list[str]:
    """T1：floorBumps 的来源必须是「现算」，且退化路径（搬运）仍在。"""
    fails: list[str] = []
    data = {"modules": [{"repo": "demo"}], "infraRepos": []}
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _make_repo(root)

        bumps, note = gen_versions.floor_bumps_map(
            _Args(floor_root=str(root), no_preserve=True), data)
        if "现算" not in note:
            fails.append(f"T1① 给了本地根却没现算：{note}")
        got = bumps.get("demo") or []
        if len(got) != 1 or got[0].get("version") != "v0.2.0":
            fails.append(f"T1① 现算结果不对：{got}")
        if not got or not got[0].get("bumps"):
            fails.append("T1① 没认出 v0.1.0→v0.2.0 抬了地板")

        # T1③ 没给 org ⇒ **无法核对**本地 tag 完整性 ⇒ 来源说明必须写出来。
        # 「判不了 ≠ 没问题」：不写出来，操作者会以为核对过了，
        # 而现算结果其实可能漏算（tag 残缺 ⇒ 相邻对错 ⇒ 条目变少且不报错）。
        if "无法核对本地 tag 完整性" not in note:
            fails.append(f"T1③ 没给 org 时来源说明没声明「无法核对完整性」：{note}")

        bumps2, note2 = gen_versions.floor_bumps_map(
            _Args(no_preserve=True), data)
        if "搬运" not in note2:
            fails.append(f"T1② 没给本地根时应退化到搬运：{note2}")
        if bumps2:
            fails.append(f"T1② 搬运且不保留时不该有内容：{bumps2}")

        # 搬运路径仍会把既有值搬过去（不许被顺手删掉）
        with tempfile.TemporaryDirectory() as td2:
            keep = Path(td2) / "versions.json"
            keep.write_text('{"modules": [{"repo": "demo", "floorBumps": [{"version": "v0.1.9"}]}]}',
                            encoding="utf-8")
            bumps3, note3 = gen_versions.floor_bumps_map(
                _Args(preserve_from=str(keep)), data)
            if "搬运" not in note3 or not bumps3.get("demo"):
                fails.append(f"T1③ 搬运路径没搬既有值：{note3} {bumps3}")
    return fails


def t2_site_copy() -> list[str]:
    """T2：站点**每一份** modules.json 副本的同步：不同 ⇒ 拷；一致 ⇒ 不动；缺 ⇒ 可疑。

    关键断言是 **docs/public/modules.json 那份也要拷**——
    2026-12-11 实测的复发形态就是「只同步了 data/ 那份」
    （issue matrix-tools#338 ⇒ 本仓主干 site-modules-copy 门禁判红）。
    """
    fails: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        mt = root / "matrix-tools"
        site = root / "site"
        (mt / "scripts").mkdir(parents=True)
        (site / "data").mkdir(parents=True)
        (site / "docs" / "public").mkdir(parents=True)
        (mt / "modules.json").write_text('{"a": 1}', encoding="utf-8")
        dst = site / "data" / "modules.json"
        dst.write_text('{"a": 0}', encoding="utf-8")
        dst2 = site / "docs" / "public" / "modules.json"
        dst2.write_text('{"a": 0}', encoding="utf-8")

        rep = Report(title="T2")
        r = release.sync_site_modules(mt, site, rep)
        if r != "copied" or dst.read_text(encoding="utf-8") != '{"a": 1}':
            fails.append(f"T2① 内容不同却没拷 data/：{r} {dst.read_text(encoding='utf-8')!r}")
        if r != "copied" or dst2.read_text(encoding="utf-8") != '{"a": 1}':
            fails.append(f"T2① 内容不同却没拷 docs/public/：{r} {dst2.read_text(encoding='utf-8')!r}")

        r = release.sync_site_modules(mt, site, rep)
        if r != "same":
            fails.append(f"T2② 已一致却动了：{r}")

        dst.unlink()
        rep2 = Report(title="T2")
        r = release.sync_site_modules(mt, site, rep2)
        if r != "missing":
            fails.append(f"T2③ 缺副本却报成功：{r}")
        if not rep2.yellows:
            fails.append("T2③ 缺副本没有报可疑（黄灯）")

        # T2④ 复发形态：只有 docs/public 那份陈旧（data/ 已一致）⇒ **它也必须被同步**。
        # 这一格是 #338 的病根形状——「只同步了一份」的手工同步习惯长什么样，
        # 就是这个断言在盯。反过来若工具退回到「只拷 data/ 那份」，本格必红。
        dst.write_text('{"a": 1}', encoding="utf-8")
        dst2.write_text('{"a": 0}', encoding="utf-8")
        rep3 = Report(title="T2")
        r = release.sync_site_modules(mt, site, rep3)
        if r != "copied" or dst2.read_text(encoding="utf-8") != '{"a": 1}':
            fails.append(f"T2④ 只陈旧的那份没被同步：{r} {dst2.read_text(encoding='utf-8')!r}")
    return fails


def t4_site_llms_docs() -> list[str]:
    """T4：站点的 llms.txt / scenarios.md 两份**生成物副本**必须由生成器重新生成。

    为什么单列一组（issue matrix-tools#338）：这两份与 modules.json 的副本**不同源**——
    它们是 `gen_llms_txt.py` 的逐字节副本 ⇒ 只能**重新生成**，拷贝旧产物仍然是漂的。
    2026-12-11 实测：同一轮手工同步漏了 llms.txt（仍写 85 包，源已 87 包）
    ⇒ 矩阵主干 site-modules-copy 门禁判红。
    """
    fails: list[str] = []
    real_mt = HERE.parent  # 真的 matrix-tools 仓（有生成器 + modules.json + versions.json）
    with tempfile.TemporaryDirectory() as td:
        site = Path(td) / "site"
        (site / "docs" / "public").mkdir(parents=True)
        (site / "docs" / "reference").mkdir(parents=True)
        # 先放一份**陈旧**的副本（内容不对）
        (site / "docs" / "public" / "llms.txt").write_text("stale\n", encoding="utf-8")
        (site / "docs" / "reference" / "scenarios.md").write_text("stale\n", encoding="utf-8")

        rep = Report(title="T4")
        r = release.sync_site_llms_docs(real_mt, site, rep)
        if r != "regenerated":
            fails.append(f"T4① 陈旧副本没被重新生成：{r}")
        llms = (site / "docs" / "public" / "llms.txt").read_text(encoding="utf-8")
        if "stale" in llms or not llms.strip():
            fails.append(f"T4① llms.txt 还是陈旧的：{llms[:80]!r}")
        if "矩阵数据源" not in llms:
            fails.append("T4① 生成的 llms.txt 不像 llms.txt（缺『矩阵数据源』行）")
        page = (site / "docs" / "reference" / "scenarios.md").read_text(encoding="utf-8")
        if "stale" in page or not page.strip():
            fails.append(f"T4① scenarios.md 还是陈旧的：{page[:80]!r}")

        rep2 = Report(title="T4")
        r2 = release.sync_site_llms_docs(real_mt, site, rep2)
        if r2 != "same":
            fails.append(f"T4② 已一致却动了：{r2}")

        # 站点目录不在 ⇒ 判不了（missing + 黄灯），不是「删掉副本」
        rep3 = Report(title="T4")
        r3 = release.sync_site_llms_docs(real_mt, Path(td) / "no-such-site", rep3)
        if r3 != "missing":
            fails.append(f"T4③ 站点目录不在却报成功：{r3}")
        if not rep3.yellows:
            fails.append("T4③ 站点目录不在没有报可疑（黄灯）")
    return fails


_SYNC_GEN_STUB = '''#!/usr/bin/env python3
import argparse, shutil
from pathlib import Path
ap = argparse.ArgumentParser()
ap.add_argument("--org")
ap.add_argument("--floor-root")
ap.add_argument("--out", required=True)
args = ap.parse_args()
here = Path(__file__).resolve().parent.parent
shutil.copyfile(here / "expected_versions.json", args.out)
print("# floorBumps 0 个版本有抬地板（来源：现算（--floor-root stub））")
'''


def _sync_once(root: Path, dry_run: bool = False) -> tuple[int, str]:
    """在夹具根上跑 cmd_sync_matrix（stub 生成器，零网络）。"""
    class _Args:
        def __init__(self) -> None:
            self.root = str(root)
            self.site = "site"
            self.org = "oagentkit"
            self.dry_run = dry_run

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = release.cmd_sync_matrix(_Args())
    return rc, buf.getvalue()


def t5_content_writeback() -> list[str]:
    """T5：写回条件必须是「整份生成物与源不同」，不是只看 latest / floorBumps。

    病根：生成器重生成整份 versions.json，但写回条件只比 latest 与 floorBumps
    ⇒ 这两项没变时 packages / breakingIndex / depFloor 的变化被静默丢弃，还
    打印「均无变化」（回填 CHANGELOG 段、modules.json 增包都会踩中）。
    """
    fails: list[str] = []
    src_doc = {
        "modules": [{
            "repo": "demo", "latest": "v1.0.0",
            "packages": [{"pkg": "a", "importPath": "x/a"}],
            "breakingIndex": [], "floorBumps": [],
        }],
        "facades": [],
    }
    regen_doc = {
        "modules": [{
            "repo": "demo", "latest": "v1.0.0",
            "packages": [{"pkg": "a", "importPath": "x/a"},
                         {"pkg": "newpkg", "importPath": "x/newpkg"}],
            "breakingIndex": [{"version": "v1.0.0", "title": "backfilled"}],
            "floorBumps": [],
        }],
        "facades": [],
    }
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        mt = root / "matrix-tools"
        (mt / "scripts").mkdir(parents=True)
        (mt / "scripts" / "gen_versions.py").write_text(_SYNC_GEN_STUB, encoding="utf-8")
        src = mt / "versions.json"
        src_doc_text = json.dumps(src_doc, ensure_ascii=False, indent=2) + "\n"
        regen_doc_text = json.dumps(regen_doc, ensure_ascii=False, indent=2) + "\n"
        src.write_text(src_doc_text, encoding="utf-8")
        expected = mt / "expected_versions.json"
        expected.write_text(regen_doc_text, encoding="utf-8")
        site_copy = root / "site" / "docs" / "public" / "versions.json"
        site_copy.parent.mkdir(parents=True)
        site_copy.write_text(src_doc_text, encoding="utf-8")

        # T5① latest / floorBumps 都没变，但 packages / breakingIndex 变了 ⇒ 必须写回
        rc, out = _sync_once(root)
        if rc != 0:
            fails.append(f"T5① 退出码应为 0：{rc}")
        got = json.loads(src.read_text(encoding="utf-8"))
        pkgs = [p["pkg"] for p in got["modules"][0]["packages"]]
        if "newpkg" not in pkgs:
            fails.append(f"T5① latest/floorBumps 未变时 packages 变化被丢弃：{pkgs}")
        if not got["modules"][0]["breakingIndex"]:
            fails.append("T5① latest/floorBumps 未变时 breakingIndex 变化被丢弃")
        if "均无变化" in out:
            fails.append(f"T5① 输出仍误报「均无变化」：{out!r}")
        if json.loads(site_copy.read_text(encoding="utf-8")) != got:
            fails.append("T5① 站点副本没随刷新后的源更新")

        # T5② 幂等对照：生成物与源逐字节一致 ⇒ 不改写、不误报
        expected.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
        rc2, out2 = _sync_once(root)
        if rc2 != 0:
            fails.append(f"T5② 退出码应为 0：{rc2}")
        if src.read_text(encoding="utf-8") != regen_doc_text:
            fails.append("T5② 一致时改写了源文件")
        if "一致" not in out2:
            fails.append(f"T5② 一致时没有给出「一致」提示：{out2!r}")

        # T5③ dry-run：只报告其它字段变化，不写源
        src.write_text(src_doc_text, encoding="utf-8")
        expected.write_text(regen_doc_text, encoding="utf-8")
        rc3, out3 = _sync_once(root, dry_run=True)
        if rc3 != 0:
            fails.append(f"T5③ 退出码应为 0：{rc3}")
        if src.read_text(encoding="utf-8") != src_doc_text:
            fails.append("T5③ dry-run 改写了源文件")
        if "其它字段变化" not in out3:
            fails.append(f"T5③ dry-run 没报其它字段变化：{out3!r}")
    return fails


def _calls_in_func(func_name: str) -> list[ast.Call]:
    tree = ast.parse((HERE / "release.py").read_text(encoding="utf-8"))
    out: list[ast.Call] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            out = [c for c in ast.walk(node) if isinstance(c, ast.Call)]
            break
    return out


def t3_wiring() -> list[str]:
    """T3：接线必须钉住——生成器调用要带 --floor-root，且要调站点副本同步。"""
    fails: list[str] = []
    calls = _calls_in_func("cmd_sync_matrix")

    gen_call = None
    for c in calls:
        for arg in c.args:
            if not isinstance(arg, ast.List):
                continue
            # 脚本路径是 `str(mt / "scripts" / "gen_versions.py")` 这样的表达式，
            # 不是纯字符串常量 ⇒ 递归取元素里的全部字符串常量。
            consts: list[str] = []
            for e in arg.elts:
                for sub in ast.walk(e):
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                        consts.append(sub.value)
            if any(n.endswith("gen_versions.py") for n in consts):
                gen_call = consts
    if gen_call is None:
        fails.append("T3① cmd_sync_matrix 里找不到调 gen_versions.py 的地方")
    elif "--floor-root" not in gen_call:
        fails.append(f"T3① 生成器调用没带 --floor-root：{gen_call}")

    if not any(isinstance(c.func, ast.Name) and c.func.id == "sync_site_modules"
               for c in calls):
        fails.append("T3② cmd_sync_matrix 没调 sync_site_modules（站点副本同步会漏）")
    return fails


def main() -> int:
    fails: list[str] = []
    for name, fn in (("T1", t1_source_selection), ("T2", t2_site_copy),
                     ("T3", t3_wiring), ("T4", t4_site_llms_docs),
                     ("T5", t5_content_writeback)):
        got = fn()
        if got:
            fails.extend(got)
            print(f"❌ {name} 失败：")
            for f in got:
                print(f"   - {f}")
        else:
            print(f"✅ {name} 通过")
    if fails:
        return 1
    print("✅ sync-matrix 自测通过"
          "（floorBumps 现算/搬运两条路都对；站点 modules.json 两份副本三种情形都对；"
          "站点 llms.txt / scenarios.md 由生成器重生成；接线钉住）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
