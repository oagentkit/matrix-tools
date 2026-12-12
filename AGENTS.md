# matrix-tools —— 矩阵的机器可读单一数据源与门禁工具链

> 本仓是 oagentkit 矩阵的**单一数据源**（`modules.json`）+ **生成器** + **守卫**。
> 改错一个包名，下游是「静默失效」而不是「报错」——所以本仓的纪律比别仓更严。

## 本仓包含

```
modules.json         单一数据源：16 个模块 + 包清单 + 分层 + 依赖声明
                      + 八机制归属（mechanisms 字段，ADR-001）+ 元信息
versions.json        生成物：机器可读版本矩阵（由 gen_versions.py 生成，勿手改）
scripts/             工具链（见下）
skills/oagentkit/    AI 入口 skill 渲染产物（源=scripts/gen_skill.py，勿手改）
.github/workflows/   本仓自己的 CI
docs/adr/            架构决策记录（ADR-001 三层边界与八机制归属 / ADR-002 api-lifecycle 判据同源）
```

## 三层架构（2026-10-21 起）

守卫脚本按职责分三层，**这是本仓最重要的结构约定**：

| 层 | 文件 | 职责 | 能不能共享 |
|---|---|---|---|
| **事实层** | `matrix_facts.py`、`repo_meta.py`、`matrix_paths.py` | 只取事实：go.mod 说什么、真实 import 是谁、有哪些 tag | **可以**共享——事实没有判定 |
| **判定层** | `verify_*.py`、`check_*.py`、`scan_*.py` | 各自独立判定不变量 | **不能**共享判定逻辑 |
| **渲染层** | `judge_report.py` | 红/黄/绿三档的统一输出 | 可以共享——渲染没有判定 |

### 为什么这么切

矩阵已经踩过两次「共享判断逻辑 ⇒ 共同盲区」：

1. `verify_breaking_index.py` 复用了**生成器** `breaking_index.py` 的解析函数——
   生成器漏收的形态它跟着一起漏，于是「矩阵继续说无破坏性变更」。
2. CHANGELOG 逐字节门禁比的是「生成器丢 body 之后的结果」——
   门禁全绿而发布说明已经残缺（实测 7 仓 773 处正文缺失）。

所以：**事实可以共享，判定不能共享。**
守卫之间互相 import 判定函数，是审查时第一条要拦的东西。

### 耦合必须披露

守卫 import **生成器**（`gen_*` / `breaking_index` / `rewrite_imports`）时，
必须在 `scripts/invariants.json` 的对应不变量的 `sharedWith` 里登记并写明理由。
`verify_inventory.py` 会把未披露的耦合判红。

（`gen_floor_bumps` 也在这个名单里——floorBumps 的判据是「相邻两 tag 的 go.mod 差异」，
独立 oracle 必须自己判，一 import 就共享了判定。）

披露是最低限度的防线——自动判定「这次 import 是否影响了判定」要读代码语义，
不可靠。所以由人 review 理由。

## 硬规则

### 1. 每条不变量都要登记

新增守卫的流程，顺序**不能反**：

1. 在 `scripts/invariants.json` 登记：claim + judges + ci（文件/ job / 触发条件）
2. 写判据脚本
3. 接进 CI
4. 跑 `python3 scripts/verify_inventory.py --root <矩阵根>` 通过

先接线再登记，登记就变成了事后追认——那正是我们要消灭的形态。

**登记的三件事现在都受机器校验**（`verify_inventory.py`）：

| 登记项 | 校验内容 | 判红条件 |
|---|---|---|
| `judges` | 判据脚本存在、已被登记的 CI 文件引用 | 脚本不存在 / 没被引用 |
| `ci[].job` | job 名在 workflow 里存在 | 改名后没同步 ⇒ **判黄** |
| `ci[].triggers` | trigger 存在于 workflow 级 `on:`，且不被该 job 的 `if:` 排除 | 登记了但不会跑 ⇒ **判红** |

⚠️ 触发条件这一腿此前**从未被校验过**（`triggers` 在表里出现 31 次却一次没被读过）——
实测抽掉 workflow 的 `schedule` 触发后门禁仍报「红 0 / 黄 0」，
而 `schedule` 恰恰是跨仓审计唯一的自愈入口（matrix-tools#76）。

⚠️ `if:` 表达式只静态认 `github.event_name` 的 `==` / `!=` 形式（含 `||` / `&&` 组合）；
认不出来的（`always()` 等）⇒ **判黄不判红**——判不了 ≠ 没问题，但也不是确认违规
（硬规则 3）。

### 2. 守卫必须自证还活着

每条守卫都要有 `--selftest`，而且自测必须**带反证样本**：
拿一个**故意造坏**的被检对象跑一遍，要求它报出来。

「跑通即绿」的自测是摆设——它证明不了门禁能抓住它要防的东西。

> **这一条现在是机器可执行的不变量**（`verify_inventory.py` 判红，2026-10-22 起）：
> 每个**已登记**的判据脚本必须 ① 支持 `--selftest` ② 该自测在 CI 里被真的调用过
> （`matrix-tools-ci.yml` 的 `selftest` job —— 自动发现式接线，见下节）。
> 缺任一条 ⇒ 登记表门禁当场判红。
> 此外还有第 8 条：该判据必须在**自测自动发现集合**里
> （否则「自动发现式接线」永远跑不到它 ⇒ 接线是假的）。
> 此前这条规则**只是文档**——实测 27 个登记判据里有 4 个根本没有 `--selftest`
> （`verify_ghost_packages` / `scan_stale_refs` / `verify_docs` / `verify_repo_docs`），
> 它们处于「一直绿、从没生效过」的高危形态且无人知晓。
> 新增守卫时**先写 `--selftest`**，否则会被这条门禁挡下。

#### 本地改本仓 scripts 后，自测清单是**一条命令**

```bash
python3 scripts/selftest_all.py
```

#### CLI 入口路径也要被自测覆盖（2026-11-01 加）

**只测 `--selftest` 不等于脚本活着。** 实测形态（`bump_dep_floors.py`）：
`main()` 里写了 `if args.selftest:`，而 argparse **从没注册** `--selftest`
⇒ 每次**正常调用**都抛 `AttributeError`
⇒ schedule 的「Dep floor watch」巡检**每小时红**（从 PR #167 合入起），
而 **CI 全绿** —— 因为 CI 只跑 `--selftest` 那条早期分支
（`if "--selftest" in sys.argv`），**从不走 `main()`** ⇒ CI 对 CLI 入口**零覆盖**。

⇒ **纪律**：带 CLI 的脚本，`--selftest` 里必须有一条断言，
**真跑一次「正常调用」**（subprocess）并断言**输出里没有 Traceback / AttributeError**。
⚠️ 判定**不能只看退出码**（业务失败也是 1）⇒ 看输出内容。
⚠️ 用 `--help` 代替是**不够**的：argparse 打完帮助就退出 ⇒ 走不到 `main()` 里出问题的那些行。
（`bump_dep_floors.py` 现在就有这条断言，变异「把 `if args.selftest:` 加回去」会转红。）

#### 「CLI 入口」有两道网，别指望一道覆盖全部

| 网 | 守卫 | 覆盖 | 代价 |
|---|---|---|---|
| **静态** | `verify_cli_args.py` | 任何脚本的 `args.<属性>` 引用了没注册的 dest ⇒ 判红 | 零副作用、零网络；**只看这一类形态** |
| **动态** | `verify_cli_smoke.py` | 「注册了却用错」的其它崩溃形态 ⇒ 真跑一次 | 需要脚本**显式声明**无副作用参数 |

⚠️ **动态那半的覆盖面天然有限**：它要求脚本能**离线、无副作用地完整走完 `main()`**。
而多数校验脚本的「完整执行」**本质就需要联网**（读远端 tag / go.mod）⇒ 跑不快、还会拖 CI。
⇒ 所以**静态那半才是主力**，动态那半只覆盖「能离线跑通」的那批。

⚠️ 动态那半的三个容易自欺的地方（守卫已把它们机器化）：
① **声明必须真的走到入口** ⇒ 只让 argparse 早退（缺必填参数）**不算覆盖**
   ⇒ 守卫判「没让脚本走到入口」；
② **业务失败 ≠ 入口崩溃** ⇒ `FileNotFoundError` 之类是脚本已进业务逻辑、只是输入不对
   ⇒ 判**黄**不判红（只有 `AttributeError` 判红 —— 入口崩多半就是「用了不存在的名字」）；
③ **缺依赖 / 超时 ⇒ 判黄**（判不了 ≠ 没问题）。

⇒ 写法：在脚本里声明一组**无副作用**、且能**走完入口**的参数：
```python
SMOKE_ARGS = ["--root", "@repo"]     # @repo = **矩阵根**；@tmpdir = 临时目录
```
⇒ **兜底机制**：确实跑不了的脚本进 **显式豁免清单**
`scripts/cli_smoke_exemptions.json`，每条写清 **类别 + 理由 + 脚本内容的 sha256 + reviewedAt**：

```json
{"script": "create_repos.py", "category": "outward-side-effect",
 "reason": "默认行为就是真的建 GitHub 仓 ⇒ 永不声明",
 "contentSha256": "…", "reviewedAt": "2026-11-01"}
```

⚠️ **豁免必须显式且逐条有理由**（不许笼统豁免；缺 reason/category/reviewedAt ⇒ 判「不完整」）。
⚠️ **豁免必须会过期**：脚本一改 ⇒ 哈希不匹配 ⇒ 门禁要求**重新审**并留下重审痕迹
⇒ 否则「当初豁免的理由」会随代码变化悄悄失真。
⚠️ **既没声明、又无有效豁免 ⇒ 欠账 ⇒ 判红**（这类脚本的 CLI 入口在 CI 里零覆盖 ⇒ 与 #170 同类）。

⚠️ 别用「反正是绝对路径写不到」的写法蒙混：`gen_docs.py` 的 `--out-root` 默认值
硬编码了个人绝对路径 ⇒ 它在别人机器上会**真的写到那个路径** ⇒ 这种脚本不声明。

它跑 `scripts/test_*.py` + 所有支持 `--selftest` 的守卫，任一失败则退出码非 0。

> **CI 侧现在也用同一套机制**（2026-10-31 改）：CI 的 `selftest` job 先跑
> `scripts/selftest_all.py --plan-shards` 算出片数，再按 matrix **分片并行**跑
> `scripts/selftest_all.py --shard i/N`。
> ⇒ 「跑哪些自测」这份清单**不再写死在 CI 里** ⇒ 新增自测脚本**自动**被纳入
> ⇒ 根治「写了两周没人接线」（实测：`bump_dep_floors.py --selftest` 从没进过 CI）。
>
> ⚠️ **分片数也不能写死** ⇒ 由 `--plan-shards` 算出来（`selftest-plan` job 的 outputs
> 喂给 `selftest` job 的 matrix）⇒ 脚本数变了，片数自动跟着变。
>
> ⚠️ 接线判据随之从「grep 文本」升级为**集合包含**：`verify_inventory.py` 现在认
> 「CI 里有自动发现式接线 **且** 该判据在自动发现集合里」⇒ 集合外的脚本永远
> 不会被跑到 ⇒ 判红（登记表的第 8 条）。
> ⇒ **新增守卫时**：给它注册 `--selftest` 入口即可 —— 不必再手动往 CI 里加一行。

⚠️ **`test_*.py` 与 `--selftest` 是两拨，只跑一拨＝漏掉另一拨。**
前者是「接线自测」（某个功能有没有接上），后者是「判据自测」（判据本身准不准）。

> **为什么清单要机器可执行**（2026-10-31 实测事故）：
> 改了 `gen_versions.floor_bumps_map` 的取值（加 `org` 字段），本地清单只覆盖
> `verify_*.py` / `check_*.py` / `scan_*.py`，**漏了 `scripts/test_*.py`**
> ⇒ `test_sync_matrix.py` 构造的假 args 没有 `org` 字段 ⇒ `AttributeError`
> ⇒ CI 的 `Scripts` job 红了一轮，**本地却全绿**。
> 根因不是「漏跑了一个脚本」，而是**清单靠人记** ⇒ 清单必然漂移 ⇒ 清单本身要机器可执行。
>
> 附带一条同源的纪律：**改了被测函数的取值/签名，要一并把调用方的假 args 对齐**
> （`test_sync_matrix.py` 的 `_Args` 就是这个用途），否则自测会在 CI 上才炸。

#### 「哪些脚本算自测」由**结构**判，不由**文本**判

发现层在 `scripts/selftest_discovery.py`：一个脚本算有 `--selftest` 入口，当且仅当
它 **① 用 argparse 注册了 `--selftest`** 或 **② 模块级定义了 `def selftest` / `def _selftest`**。
判据是 **AST**，不是「源码里出现过 selftest 这个词」。

> 旧判据（子串匹配）两个方向都错：**假阳性**——只是**提到** selftest 的文件
> （比如公共模块的注释里写了）会被拉去跑 `--selftest` ⇒ 报 unrecognized arguments ⇒ 误判红；
> **假阴性**——用了别的参数名或手工判 `sys.argv` 的脚本被漏掉。
> ⚠️ 注意第 5 条硬规则里那条**文本**判据（`--selftest` 在不在源码里）仍在，
> 两条并存：文本判据管「有没有自测开关」，AST 判据管「聚合器能不能发现它」。

### 3. 判不了 ≠ 没问题

取数失败（网络挂了、仓不存在、解析失败）必须与「事实确实如此」**分开**：

- 事实层返回 `None` / 状态标记，不返回空值；
- 判定层把「判不了」判成**黄灯**（可疑），不是绿灯。

历史上 `verify_dep_floors.py` 出现过 owner/repo 拼错，
于是每个依赖都查不到 tag、报告里全是「判不了」却照样 exit 0——
**一直绿、从没生效过**。现在这类情况一律黄灯或红灯。

### 4. 报告分三档

| 档 | 含义 | 默认行为 |
|---|---|---|
| 红 | 确认违规 | 退出码非 0 |
| 黄 | 可疑 / 判不了 / 待确认 | 不失败，但必须出现在报告与产物里 |
| 绿 | 确认通过 | — |

「查得太松」（没人查 latest）与「查得太紧」（CI 假红）此消彼长，
两档模型只能二选一。黄档让「可疑」本身变成可观测的量。

### 5. 取数一律走事实层

「取某仓的最新 tag」「取某文件的内容」「列仓里的路径」——
这些在多个脚本里各写一份时，同一类 bug 要修多次，
而且已经修漏过一次（嵌套模块 tag `audit/v0.1.0` 混进主模块 latest）。

所以：取数走 `repo_meta` / `matrix_facts`，不要自己拼 `gh api` 或 `git` 命令。

### 6. 门禁自测要能区分新旧产物

oracle 类门禁的自测，拿**有盲区的旧产物**跑一遍必须报出缺失；
否则 oracle 也在同一处盲区里，两边一起绿而内容在丢。

### 7. 生成物不手改

`versions.json`、`llms.txt`、各仓 `CHANGELOG.md`、站点 `docs/modules/*.md`
都是生成物。改了生成器就要**重生成全矩阵**，不是重生成报红的那几个——
改动必然影响所有用该生成器的仓，不存在「只影响一部分」。

### 8. 预写段不手改，且重生成不许吞它

各仓 `CHANGELOG.md` 的待发版段由 `gen_changelogs.py --next-version` 生成。

⚠️ **无参重生成会吞掉待发版段**——生成器只按**已存在的 tag** 切段。
（2026-10-21 起已在生成器里加保护：无参重生成会自动保留已有的待发版段。）

预写段必须**单独成一个提交**，且那个提交**只改 CHANGELOG.md**：
混入别的文件会被 squash 合成一个提交，生成器按「实际改了哪些文件」
剔除零信息量提交的判据就失效了。

⚠️ **预写段落地之后的每个提交，都会让门禁欠一笔账**——待发版段是一个
**区间**（上一个 tag → HEAD），预写之后落地的提交都落在该区间内
⇒ 生成器判据（各仓 CHANGELOG 未过期）当场多一处缺失 ⇒ 跨仓审计红。
实测**已复发两次**（obs#139 / obs#158）：每次都让 oagentkit/.github 的
matrix-docs job 红、连带停摆整个矩阵的跨仓审计约 10 小时。

⇒ **依赖地板 bump 必须同 PR 重刷待发版段**（issue matrix-tools#350）：
`bump_dep_floors.py` 在落地 bump 提交之后自动调生成器的
`--refresh-pending`（**用生成器自己的口径，不另写一份**），重刷结果
**单独**成一个只改 CHANGELOG.md 的提交，并当场跑一遍生成器判据自检
（仍红 ⇒ **不推这个 PR**：不推一个注定让跨仓审计红的 PR）。
两条边界：**没有待发版段就不刷**（开段权属于发版的 `prewrite`，工具不越权
开段）；**手写补充不丢**（生成器产不出的行保留在段尾，不被重刷抹掉）。

### 9. floorBumps：「地板追平」是下游的隐式破坏性变更

`versions.json` 的 `floorBumps` 登记每一版**抬了依赖地板**的事实。
判据是**结构性**的：相邻两个 root tag 处的 go.mod `require` 差异
（版本抬高或依赖新增）——**与提交说明的措辞无关**。

它对下游的意义是「这一版会让你的构建红，除非你跑 `go mod tidy`」。
实测报错是 `go: updates to go.mod needed`——**不提真正原因**。

**为什么不并进 `breakingIndex`**：那里存的是**迁移说明**（「import 路径从 X 改为 Y」），
而地板抬高的修法是「跑个 tidy」——那是构建卫生，不是迁移。混进去之后，
下游读它就分不出「改哪行 import」与「跑个 tidy」。
（issue matrix-tools#68：此前「地板追平」既不进索引、又被 oracle 的标记行判据误伤，
索引内容取决于作者怎么措辞——不是事实。）

**谁刷新它**：`gen_floor_bumps.py`，需要各仓的**完整 tag 历史**
（浅克隆会算出假的「没抬地板」——门禁把它判红，不当绿灯）。
`gen_versions.py` 在没有 `--root` 时只**搬运**既有值：它算不出 tag 历史，
若直接不写这个字段，`release.py sync-matrix` 重生成 versions.json 时
就会**把它抹掉**（抹掉即等于删登记）。对账由 `verify_floor_bumps.py`
独立重算事实完成——它与生成器判据完全解耦。

### 10. 欠账台账：「条目不可退休」≠「危害仍在」

`scripts/changelog_tag_debt.json` 记的是「已发布 tag 的 CHANGELOG **快照**里缺该 tag
自己的版本段」。两件事必须分开：

- **条目**（永远不可退休）：org 有 `protect-tags` ruleset ⇒ tag 不可改不可删
  ⇒ 该 tag 处的 CHANGELOG.md 内容不可变 ⇒ 那条快照永远缺自己那一段
  ⇒ 基线里的每一条都永远判 stale、**永远不能移出基线**。
- **危害**（可以消除）：下游读到的**最新 CHANGELOG** 里缺那个版本的段。
  后续任何一次重生成 CHANGELOG 的发版都会把它补上。

⇒ 所以「补发补丁 tag」**消除的是危害、不是条目**。把它写成「根治办法」会让人
以为这批欠账可还——实际它永远清不掉。报告里也**不要**把它写成「待修」。

危害是否已消由 `scripts/verify_debt_mitigation.py` **独立重算**：
判据 = 该仓 main 的 CHANGELOG 是否含该版本段（结构信号，与措辞无关）。

⚠️ **判定不采信基线文件里写的状态**（`mitigation.entries` 只是给人读的账本）：
文件声称「已缓解」而重算为「未缓解」⇒ **判红**（那是企图豁免）——
共享判定 = 共同盲区，那个字段自己就会变成新的可写豁免。

基线内 stale 只警告不挡 ⇒ 谁往基线里加一条新欠账，它就变成「已知」而只留一行警告
⇒ **新增欠账被基线吸收、无人可见**。这条洞由上面那条门禁兜住：
新增的、未缓解的欠账一律判红。

### 11. 仓级文档的依赖红线必须与 go.mod 相容

各仓 `AGENTS.md` / `README.md` 里写的依赖零性红线（「零第三方依赖」/
「`require` 段必须为空」/「零外部依赖」…），**必须与该仓 `go.mod` 的实际
require 段相容**。由 `scripts/verify_repo_dep_claims.py` 判定。

实测 2026-10-24：`guardx/AGENTS.md` 写着「本仓不得有外部依赖
（`require` 段必须为空）」，而它的 go.mod 实测是
`require github.com/oekit/pkg v0.22.1` ⇒ **那句话是假的**；同一文件第 44 行
又把 `oekit/pkg` 当「外部依赖」⇒ **两条指令互斥**，无论怎么解读都自相矛盾。

三个本该抓住它的机制逐个失效：`verify_repo_docs.py` 是报告器（恒不失败）、
`gen_docs.py` 因这 13 个仓的 README/AGENTS.md **没有生成区标记**而一律跳过、
`verify_repo_tiers.py` 只判层位数字不判依赖红线 ⇒ 仓级依赖红线**完全裸奔**。

三条纪律：

1. **写依赖红线要把语义钉死**。矩阵里「外部依赖」有两个读法：「一条 require
   都没有」与「没有第三方依赖」——第一方基座 `github.com/oekit/*`（姊妹矩阵）
   算哪一种？`modules.json` 的 tier 0 定义与 `verify_dep_floor.py` 的基座白名单
   都把它算作**允许**的依赖 ⇒ 该写「**零第三方依赖**」，并列出允许的依赖
   （样板：`obs/README.md` 的「外部依赖地板」一节）。
   ⇒ 没钉死语义 ⇒ 门禁**判黄**（「核对不了」），CI 用 `--fail-on-yellow` 升级为失败。
2. **只判本仓自述，不判跨仓提及与否定句**（与 `verify_repo_tiers.py` 同款边界）。
3. **require 段口径含 indirect**：文档自己的理由就是「import 某个包会把
   **整个模块的 require** 拉进消费方的模块图」——间接依赖同样进模块图。

## 发版

发版动作已脚本化（`scripts/release.py`），顺序依赖由代码保证：

```bash
# 1. 预写待发版段（只改 CHANGELOG.md，单独提交，推分支开 PR）
python3 scripts/release.py --root <矩阵根> prewrite --repo agent --version v0.10.1

# 2. PR 合并后，在 main 上打 tag（前置条件不满足会拒绝执行）
#    ⚠️ 这里会先查一道**打 tag 那一刻的依赖地板时效**（2026-10-27 加）：
#    该 tag 快照的 go.mod 地板，必须不落后于「此刻」的依赖最新版本。
#    落后 ⇒ 直接拒绝打 tag（tag 受 ruleset 保护，打完不能重打，只能补发版本还债）。
#    这道检查是必须的：`verify_tag_floor --latest-only` 只判**已存在**的 tag，
#    看不见「即将新建的那个」⇒ 2026-10-26 实测：它一路绿灯，打出了两个
#    发版时刻地板就已落后的 tag（textx v0.7.0 / queue v0.6.4），被 CI 当场照出来。
#    确实要跳过（且能写清理由）时：--skip-floor-check "<理由>"（黄灯留痕）。
python3 scripts/release.py --root <矩阵根> tag --repo agent --version v0.10.1

# 3. 刷新矩阵源并同步站点副本（过去这一步不在任何 runbook 里）
#    ⚠️ **tag 之后必须立刻跑，不可延后（#314）**：`Latest field` / `Floor bumps`
#    读的是各仓**远端当前状态** ⇒ 任何一次发版不跟这一步，矩阵源立刻过期。
#    这两个 job 已于 2026-12-07 改成 **schedule-only 审计器**（不再把并发发版的
#    动作变成主干 push 硬门禁），所以欠账不会当场红——只会累积到下一次整点审计。
#    发版方义务不变：tag 完成即跑 sync-matrix。
#    floorBumps 也在这里**现算**（它读各仓相邻两个 tag 处的 go.mod 差异），
#    所以各仓克隆必须是**完整**的（不是浅克隆、tag 要齐）；
#    取不到时工具会退化成「搬运既有值」，报告里会报**黄灯**——那意味着
#    抬地板的登记可能少了几条，先把各仓 fetch --unshallow --tags 再重跑。
#    它把站点的**每一份矩阵源副本**都拷好：
#      docs/public/versions.json、docs/public/modules.json、data/modules.json。
#    ⚠️ modules.json 在站点有**两份副本**（data/ 与 docs/public/）——
#    只拷一份 ⇒ 本仓主干 site-modules-copy 门禁判红（issue matrix-tools#338）。
#    另外两份是**生成物副本**（docs/public/llms.txt、docs/reference/scenarios.md）——
#    它们不是拷来的，是用 gen_llms_txt.py **重新生成**的（拷旧产物仍然是漂的），
#    同样由 sync-matrix 一并做掉（issue matrix-tools#338）。
python3 scripts/release.py --root <矩阵根> sync-matrix

# 4. 刷新 floorBumps（**每个仓发版后都要做**）
#    它登记「这一版抬了依赖地板」——下游据此知道要跑 go mod tidy。
#    需要各仓的完整克隆（<各仓克隆父目录> 下应有 14 个 Go 仓）。
cd <矩阵根>/matrix-tools
python3 scripts/gen_floor_bumps.py --root <各仓克隆父目录> \
        --versions versions.json --write
```

发版前体检（只读）：

```bash
python3 scripts/release.py --root <矩阵根> doctor --repo agent --version v0.10.1
```

**破坏式发布必须写 `BREAKING CHANGE:` trailer**（写在**提交正文**里；多提交的 PR
还要在 PR 正文里写）——矩阵对下游公开的破坏性变更清单（`versions.json` 的
`breakingIndex`，站点与 llms.txt 直接引用）是从 CHANGELOG **自动抽取**的，
而 CHANGELOG 正文来自提交正文 ⇒ 不写 trailer = 矩阵漏登记 = **对下游说谎**
（实测 2026-10-28 mcpkit v0.9.0：两处破坏都没进索引，下游照矩阵升版 ⇒
`allow: []` 的那个 server 静默变成零工具）。要求与兜底规则的原文见 org 规则仓
[CONTRIBUTING §发版](https://github.com/oagentkit/.github/blob/main/CONTRIBUTING.md#发版)。

### 依赖地板是跑步机 ⇒ 有施作器

`oekit` 基座（pkg / concurrency / logx）与矩阵模块**都在高频发版**（实测 2026-10-28
一天内 pkg 发了 4 版、concurrency 发了 3 版）⇒ 每发一版，依赖它的仓的地板就落后
一格 ⇒ 门禁 `verify_tag_floor --ref HEAD`（宽口径：判「各仓 HEAD 相对该时刻的依赖
最新版本」）**立刻判红**。

手工追平一轮要 20+ 个仓、30+ 个 PR（实测 2026-10-29 约 2 小时），而且**基座发版
节奏快过人工节奏** ⇒ 下一轮又落后。所以有施作器：

```bash
# ① 只报告（默认，不写任何东西）
python3 scripts/bump_dep_floors.py --root <矩阵根>

# ② 落地：改 go.mod → 验证 → 提交 → 推分支 → 开 PR（**不合并**）
python3 scripts/bump_dep_floors.py --root <矩阵根> --apply
```

**口径**：事实（go.mod 的 require 解析、依赖的最新 tag）走共享层
（`matrix_facts` / `repo_meta`）；**判定独立实现**（版本比较、第一方筛选），
**不 import `verify_tag_floor.py`** —— 守卫之间互相 import 判定函数会变成
「一处漏收、处处漏收」的共同盲区。

**安全边界**：默认只报告；`--apply` 才写文件 / 提交 / 推分支 / 开 PR，**任何情况下
都不合并**；动手前要求**工作树干净**（不覆盖别人的东西）；改完必须 build / vet /
test 全绿，**红 ⇒ 跳过那个仓**；推到**新分支**，不动 main；取不到最新版本 ⇒ 判
「判不了」并跳过（不拿本地清单冒充事实）。

> ⚠️ 本工具是**工具层**，不是守卫 ⇒ 登记在 `scripts/invariants.json` 的
> `notInvariants.tools` 里（不是不变量）。它的自测接在 CI 的
> `Guards self-test` job（与 `gen_*` 的自测同处）。

### 自动开地板 PR ⇒ 要 PAT，且**手动触发**

「让 bot 自动把地板抬了、把 PR 开好」这件事，**技术上能做，但有两个硬前提**，
缺一个就会破掉本矩阵的约定：

1. **必须用 PAT，不能用 `GITHUB_TOKEN`**。GitHub 的既定行为：用 `GITHUB_TOKEN`
   推的提交**不触发**那个仓的 CI，用它开的 PR 也**不触发** `pull_request`
   检查 ⇒ 自动 PR 会变成「**没有 CI 的 PR**」⇒ 直接破坏「PR 必须 CI 全绿才能合」
   这条硬约定。所以：定时巡检只做到「开跟踪 issue」为止，**不做**自动 PR。
2. **只能手动触发，不能进每小时 cron**。落地一轮要克隆 14 个仓 + 每个仓跑
   build / vet / test（实测人工一轮约 2 小时）⇒ 不是每小时能承受的量。

于是有两条工作流，分工写死：

| 工作流 | 触发 | 做什么 | 会不会开 PR |
|---|---|---|---|
| `dep-floor-watch.yml` | 每小时 cron（`41 * * * *`） | API 报告模式（不克隆、很便宜）⇒ 开/更新跟踪 issue | **不会** |
| `dep-floor-fix.yml` | **手动**（workflow_dispatch） | 克隆 14 仓 ⇒ 施作器 `--apply` ⇒ 改 go.mod / 验证 / 提交 / 推分支 / 开 PR | 会，**但永不合并** |

`dep-floor-fix.yml` 的契约：

- secret **`DEP_FLOOR_PAT`** 存在 ⇒ 开出的 PR **带 CI**（PAT 推的提交会触发目标仓 CI）；
- 不存在 ⇒ 工作流**明确失败**并说明怎么配（**不静默跳过** —— 静默跳过会让人
  以为跑过了，而「以为跑过了」比「没跑」更贵）；
- 仓清单**直接问施作器**（`matrix_repos()`）⇒ 克隆清单与待处理清单同一个来源，
  不会漂移。

配法：仓库 Settings → Secrets and variables → Actions → New repository secret，
名字 `DEP_FLOOR_PAT`，值是对该 org 有 `contents:write` + `pull_requests:write` 的
个人访问令牌。**不配也不影响现有行为**（巡检照常开跟踪 issue）。

## 本仓自己的 CI

`.github/workflows/matrix-tools-ci.yml`：

| job | 守什么 |
|---|---|
| `Scripts` | 语法 + `--help` 冒烟 + 路径规则自洽 + **sync-matrix 接线自测** |
| `Guards self-test` | 每条守卫的自测（带反证样本） |
| `changelog-coverage` | CHANGELOG 覆盖（独立 oracle，PR 只查本 PR 触及的仓） |
| `matrix-truth` | breakingIndex / import 路径 / dep 地板 / Go 地板 / 欠账基线缓解状态（联网对账） |
| `floor-bumps` | floorBumps 登记 ↔ 各仓 tag 历史的 go.mod 差异（需完整克隆） |
| `release-floor` | 打 tag 时刻的地板时效 |
| `facade-symbols` | 门面符号级转发完整性 |
| `facade-frozen` | 门面包集合冻结 |
| `dep-floors` | 依赖地板**报告器**（恒不失败，不挂 PR） |
| `drift` | versions.json 与 modules.json 一致 + llms.txt 可确定性重生成 |
| `matrix-local-guards` | 层级方向 / 门面规则 / 仓文档 / **各仓 AGENTS.md 层位声明** / **各仓依赖零性声明**（需要各仓源码） |
| `pending-release` | 预写段可观测性（需完整历史，只在 push/定时跑） |
| `latest-field` | latest 字段 ↔ 远端最新 tag |
| `inventory` | 不变量登记表（承诺 ↔ 判据 ↔ 接线 ↔ 触发条件） |
| `receipts` | issue 回执落地（被机器自动关闭的 issue 必须留下带锚点的回执） |

⚠️ 跨仓一致性门禁有「顺序窗口」：本仓推了生成物而站点副本未跟上时，
`.github` 仓的门禁会红，且红因与那个 PR 无关。按「谁造成漂移谁负责」处理。

### 回执门禁的范围与归属地（issue matrix-tools#90）

「**跨仓硬失败必须有唯一归属地**」——一个仓的欠账不该把别的仓的 CI 弄红。

| 事件 | 范围（`verify_receipts.py --ci --scope-mode repo`） | 谁负责 |
|---|---|---|
| PR 事件 | **PR 的 base 仓**（＝issue 所在仓） | 该仓自己 |
| push / 手动 | **调用方本仓** | 该仓自己 |
| schedule（每日 06:17） | **全矩阵** | matrix-tools（跨仓硬失败的唯一归属地） |

- 各模块仓的回执检查由 `.github` 的**可复用工作流**下发（`receipts-enabled` 开关 +
  `receipts-scope` 口径）⇒ **每个仓自己 issue 的回执由它自己负责**，
  别的仓的缺口不再把无关仓的 PR 弄红；
- 本仓（matrix-tools）的 `receipts` job 是**硬失败**（不再 `continue-on-error`）：
  判据准了、范围有了归属地，结论就该落到 CI 上；
- ⚠️ `schedule` 事件**永远是全矩阵**，哪怕在 `repo` 模式下——
  那是周期性全量审计的唯一入口，收窄它＝跨仓欠账再也没人抓（静默失效）；
- **容忍窗**：回执是**合并之后**才补的（要等 CI、要打 tag）⇒ 刚关单的缺口在巡检口径下
  判**黄**（「可能还在路上」）而不是红；**PR 事件严格**（容忍窗 0）——
  那时看到的缺口一定是上一轮合并留下的。假红会让人习惯性忽略红标。

## 不属于本仓

- 各模块仓的代码与测试
- 门禁规则本体（那是 `oagentkit/.github` 的 `.github/workflows/go-ci.yml`）
- 文档站内容（`oagentkit/oagentkit.github.io`）
