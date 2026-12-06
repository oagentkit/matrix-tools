#!/usr/bin/env python3
"""matrix_facts 的 `go list` 取数：go.work 模块边界回归（#290）。

背景（issue #290 实测）：
    宿主工作区的 go.work 只 use 了别的仓时，仓目录里的 `go list` 会报
    `directory prefix . does not contain modules listed in go.work`；
    带 `-e` 时该错误被吞成 **exit 0 + 空输出** ⇒ 取数层把「取数失败」
    误诊成「仓内可能没有包」⇒ 依赖方向门禁把整个仓降级为源码扫描。

本测试构造一个**隔离的临时工作区**（不触碰真实仓库）：
    tmp/
      go.work          use ./other
      other/           go.mod（无关模块）
      subject/         go.mod + subject.go（import fmt）
修复后：`_scan_imports_via_go_list(subject)` 返回真实 import 且无错误。
修复前：在 go.work 边界下返回空集 + 误导文案（本测试转红）。

用法: python3 scripts/test_matrix_facts_gowork.py
退出码: 0 = 通过；1 = 失败。
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from matrix_facts import _scan_imports_via_go_list  # noqa: E402


# 入口冒烟声明（通用守卫 scripts/verify_cli_smoke.py 会真跑一次）
# ⚠️ 这组参数必须**无副作用**、且能让脚本**真正走完入口**（不能只让 argparse 早退）。
SMOKE_ARGS = []


def _write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def main() -> int:
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="matrix-facts-gowork-") as td:
        root = Path(td)
        _write(root / "go.work", "go 1.22\n\nuse ./other\n")
        _write(root / "other" / "go.mod", "module example.com/other\n\ngo 1.22\n")
        _write(root / "other" / "other.go", "package other\n")
        _write(root / "subject" / "go.mod", "module example.com/subject\n\ngo 1.22\n")
        _write(root / "subject" / "subject.go", "package subject\n\nimport \"fmt\"\n\nvar _ = fmt.Sprint\n")

        imports, err = _scan_imports_via_go_list(root / "subject")
        if err is not None:
            failures.append(f"subject: 取数报错（应成功）：{err}")
        if "fmt" not in imports:
            failures.append(f"subject: 取数不含 fmt（实际 {sorted(imports)[:5]}）")
        if err and "可能没有包" in err:
            failures.append(f"subject: 错误文案仍在猜测「可能没有包」：{err}")

        # 反向：没有 go.mod 的目录 ∈ 取数失败，错误必须带真实原因而不是「没有包」。
        _write(root / "nomod" / "x.go", "package nomod\n")
        imports2, err2 = _scan_imports_via_go_list(root / "nomod")
        if imports2:
            failures.append(f"nomod: 无 go.mod 却取到 import：{sorted(imports2)[:5]}")
        if not err2:
            failures.append("nomod: 取数失败却没有错误原因")
        elif "可能没有包" in err2:
            failures.append(f"nomod: 错误文案仍是猜测：{err2}")

    if failures:
        print("❌ matrix_facts go.work 边界回归失败：")
        for f in failures:
            print("  -", f)
        return 1
    print("✓ matrix_facts go.work 边界回归通过（GOWORK=off 取数 + 失败原因不猜「没有包」）")
    return 0


if __name__ == "__main__":
    sys.exit(main())