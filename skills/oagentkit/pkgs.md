# oagentkit 子包速查（14 模块全包面）

> 由 gen_skill.py 从 modules.json 的 packages/pkgDesc 渲染；API 以 `go doc github.com/oagentkit/<repo>/<pkg>` 为准。

### guardx（tier0）

| 子包 | 用途 |
|---|---|
| `fence` | 中和不可信文本（LLM 产出、用户输入）中的 markdown 结构，防提示词注入 |
| `logredact` | 日志/审计载荷凭据脱敏：连接串/URL/头中的凭据落盘前打码 |
| `egress` | 出口围栏：LLM 可控 URL 的字面量层 SSRF 防护 |
| `egressproxy` | 进程级出口强制：只监听回环的本地 HTTP 代理（含 CONNECT 隧道），「声明了受限出口」的兑现件——子进程出站流量经目标准入（白/黑名单 + IP 围栏 + 解析钉住）后才能出网 |
| `permgate` | 工具调用许可判定链：谁在什么模式下对什么输入得到什么许可 |
| `injectband` | 系统带外注入的防伪包裹通道：给系统提示打来源标记，并转义 body 内伪造的同形标签（含大小写/空白变体），防身份伪造。与 fence 互补——fence 封数据侧越权，injectband 封系统侧伪造 |
| `invoke` | 工具调用统一契约 + 不可绕过的调用链（构造即保证）；框架无关，不携带 eino / policy 类型 |
| `toolfail` | 工具调用失败的分类与处置契约：类别 → 可重试性/退避/需人工/重发安全/面向模型的处置指引。不可分类即不可重试；重发安全与重试价值是两个正交维度 |
| `sandbox` | 执行沙箱的档位语义与后端协议：Level（none/process/os/machine，序即强弱）+ Provider + Registry。要求档位是下限，选不到满足者即拒绝、绝不降级 |
| `wire` | 跨进程调用协议：帧格式（4B 大端长度 + JSON 负载，不用行分隔——工具输出可能含换行）+ 两条通道（启动通道 Starter/Runner 一次执行、调用通道 Server/Client N 次工具调用）；失败分类跨进程同源（取 toolfail 的分类）、预算权威在父侧、在途调用有硬上限、取消传播靠管道关闭 |
| `netguard` | 出站 URL 守卫（SSRF 防护）：凡服务端代发 HTTP 的出口统一判定；IP 策略依据单源 egress，不私补网段表 |
| `rbac` | 角色能力矩阵机制：角色→能力集查表、只读档由矩阵推导、授权面指纹；词表是宿主数据，本包只收机制 |
| `ticket` | 一次性短时授权票据：签发/消费/过期/用途绑定，消费即作废（用过即焚）；机制与策略分离 |
| `backend` | 任务式执行后端契约面：Isolation 轴（none/process/container/VM，与 sandbox.Level 对应关系只写注释）+ 能力自报（沉默按最弱）+ Registry 选择判据（无满足者拒/满足者取最弱）+ ExecPolicy 容器硬约束 + Inline 兜底；自 goagent-kernel 收编（guardx#254 / kernel#658） |

### runtime（tier0）

| 子包 | 用途 |
|---|---|
| `pacer` | 流式增量节流器：LLM token 分片攒够窗口再发，避免逐条发布洪泛事件通道 |
| `progress` | 泛型事件总线 `Bus[T]`（发布订阅 + 慢消费者丢弃计数） |
| `procx` | 子进程最小环境构造 `ChildEnv` + 执行封装，供 spawn 外部进程的包共用 |
| `hotplug` | 运行时插拔与原子热替换：`Plugboard` 启停视图 + `Holder[T]` 快照持有点 |
| `hookx` | 外部 hook 拦截协议：在关键拦截点派生子进程，stdin 喂 JSON |
| `notifyx` | 生命周期事件通知出口（notify sink）：归一化事件契约可靠外发（webhook/HTTP），Emit 永不阻塞主流程，丢弃计数 + OnDrop 可观测 |
| `notifyx/hook` | 挂点侧官方 shim：平台 shell 协议载荷归一化为 notifyx.Payload，映射表/ack 轮询/跨进程节流单源，cmd/notifyx-hook 供 hooks 一行接入 |
| `delta` | (kind, iteration) 键控增量节流（惰性建流/权威快照优先/确定性收口扫序）+ 跨分片 `<think>` 标签分流（安全发射窗口）；pacer 同族键控层，自 goagent-kernel#660 收编（runtime#170） |

### textx（tier0）

| 子包 | 用途 |
|---|---|
| `textutil` | 按行边界把文本切成 ≤target(rune) 的增量片，凑片不跨行 |
| `diffx` | unified diff 解析纯函数 |
| `codeintel` | 轻量代码符号索引 |
| `compact` | 会话压缩策略面：auto-compact 判定（阈值/熔断/token 双轨）+ 压缩/恢复 |
| `conversation` | 多轮会话历史原语：滚动窗口切分、历史渲染 |
| `reportutil` | 评审/评测报告后处理：severity 归并、sampling、stats、Fingerprint 精确指纹 |
| `gotyped` | go/types 精确调用边抽取——嵌套模块隔离 go/packages 重依赖（x/tools 等），根模块 tier 0 地板零抬升；产出 caller→callee 结构化边，替换词法面同名假边 |
| `budget` | 上下文窗口输入侧预算：分段计量 + `MaxInput` 窗口钳位 + 压实计划骨架（摘要生成与原文落盘留宿主接口） |
| `spill` | 溢出存档平面单源：截断落盘 / 分页取回 / 控制台取回面共用同一套文件名净化、会话隔离与分页语义（写侧落盘由 `Save` 承担，页边界不切坏多字节字符） |
| `offload` | 内联大对象外置：内容寻址落盘 + 历史里只留占位文本（`ExtForMimeType` 显式覆盖表防扩展名静默改键） |

### toolname（tier0）

| 子包 | 用途 |
|---|---|
| `toolname` | 工具名 → 程序内标识符：IsJSIdent 判定原样可用、Normalize 给出规整名（数字开头补 _、前导非法字符跳过、已开始后记 _） |

### promptx（tier1）

| 子包 | 用途 |
|---|---|
| `sysprompt` | system prompt 分段组装：Section 化收集 → stable/dynamic 分离 |
| `steering` | 运行中转向队列：turn 执行中用户插入的新输入按投递语义生效 |
| `filestate` | 读后写一致性状态：编辑/覆写文件前必须读过，且读后文件未被改动 |
| `pending` | 反问/消歧挂起态的结构化载体：列内容恒为 State 的 JSON（写入端 `Encode` 单源），读路径只认 JSON，非法值降级为「无挂起」 |
| `sessionref` | 跨会话引用快照注入：把另一个会话的结论以**有界、带来源、带失效点**的片段注入当前上下文 |
| `memorypipe` | 记忆的**注入-引用-打标**三段判据（读写时机归宿主） |

### llm（tier2）

| 子包 | 用途 |
|---|---|
| `llm` | 模型客户端：多模型降级链、任务级预算、成本记账、分阶段路由、主备切换 |
| `llm/port` | 窄接口层（不引 eino）：Complete(ctx,req) 形态的降级链/预算/成本记账；无 eino 的内核（预算/成本/价表/熔断）由根包下沉而来，两条路径共用同一份实现 |
| `llm/wrap` | 调用包装与限流适配 |
| `llm/llmtest` | 模型层契约测试套件 |
| `obsx` | eino callbacks 体系的 LLM 调用追踪 + token 用量采集 + 分阶段打标（自 obs/obsx 迁入）＋ Langfuse Public API 只读客户端（自 obs/langfuse 迁入，读写同域） |
| `llm/decision` | System One 协议判定面客户端（非自回归判定模型）：choice/score/noul 三原语 + 校准置信口径（本地算，两端同义） |
| `conformance` | Completer 契约套件：换 Completer 实现的合规验证——降级原因可分类/预算前置判定/Classifier 分类行为/ErrEmptyChain·ErrCircuitOpen 哨兵语义（正/负对照，面向第三方实现者） |

### mcpkit（tier2）

| 子包 | 用途 |
|---|---|
| `mcp` | MCP 客户端/工具池：工具目录、建连单飞、自愈与租约管理 |
| `iface` | MCP 工具调用面的协议中立声明：失败分类学（ErrorKind）、结果分类载体（ClassifiedError）与工具能力接口（RawNamer/OutputSchemer）——只依赖标准库，供不要 mcp-go 的消费方使用 |
| `conformance` | MCP 工具面契约套件：ErrorKind 五类语义钉住 + 信封契约消费方视角 + RawNamer/OutputSchemer 零值口径（toolfail 分类轴对照，只对照不互改判据） |

### obs（tier2）

| 子包 | 用途 |
|---|---|
| `audit` | 敏感操作的结构化审计留痕（自 guardx/audit 迁入）：字段值统一经 logredact 打码 |
| `traceproj` | agent 事件流层级投影读模型：Session→Run→Turn→ToolCall 归拢 + tool_call→tool_result 按 call_id 配对计时 + usage「真零 vs 未上报」双计数；事件类型词表与载荷键全注入（不建第三份词表，宿主冻结面），纯读模型不落库不解释判据（Experimental） |

### queue（tier2）

| 子包 | 用途 |
|---|---|
| `worker` | 任务表驱动的工作池（DB 即队列）+ `LeaseStore`/`TaskQueue` 存储接口与参考实现 re-export |
| `worker/pglease` | `worker.LeaseStore` 的 PostgreSQL 实现（条件 UPSERT 一行即成） |
| `sqllease` | `worker.LeaseStore` 的 database/sql 参考实现（PG/MySQL/SQLite 三方言） |
| `sqlqueue` | `worker.TaskQueue` 的 database/sql 参考实现（三方言） |
| `outbox` | 统一副作用 outbox 队列：宿主按 kind 注册退避规格与处理器，机制面只认规格不认业务（与 sqlqueue 的任务认领划清边界） |

### rag（tier2）

| 子包 | 用途 |
|---|---|
| `knowledge/rag` | 知识检索：Embedding 接口、向量后端可插拔、混合召回与重排 |
| `wiki` | 持久 wiki 的写入面：页面 upsert/删除/乐观版本 + 增量摄取与结构检查；不做检索（读侧索引由宿主交给 Indexer 接缝） |
| `wiki/fsstore` | wiki.Store 的文件系统参考实现：一页一个 markdown（元数据 YAML front-matter），同目录临时文件 + Rename 原子替换 |
| `milvus` | 向量后端（Milvus）实现：rag/milvus 子包——**只有它链向量 sdk**，根包零向量依赖（本地索引/混合召回调用方不必拖进 milvus 传递链） |
| `ontology` | 实体/关系本体层：Schema/Type/Field 与 Triple 契约 + Validate 判据面 + Store 接口（内存参考实现）——不做抽取、不建图库，契约与领域无关 |
| `embedtest` | Embedder 契约套件：确定性/排序一致性分级声明 + 批量单条一致 + 维度契约 + 边界 + 错误不静默（正/负对照，面向第三方实现者） |

### skillkit（tier2）

| 子包 | 用途 |
|---|---|
| `skill` | SKILL.md 渐进披露：元数据常驻、正文按需加载；多根技能库与版本判定 |
| `pack` | 领域包（expert/pack 目录布局）的契约面 |
| `lineage` | 装配血缘：expert → skill → MCP server 三类资产节点的依赖图 |
| `disclose` | 技能披露：确定性挑出该给模型看的那几个技能——点名 > 描述相关 > 资源路径 三判据 + 预算裁剪显式标记（裁掉即标 Truncated，不静默截断） |

### toolgate（tier2）

| 子包 | 用途 |
|---|---|
| `toolprior` | 工具优先级三层约束（收紧语义，下层已设的限制不得放宽） |
| `toolsched` | 注解驱动的工具并发调度（依赖分层 + 并行切组；并行许可按 `Hints` 三态判定——破坏性一票否决、幂等显式优先、只读次之、**未声明注解保守不并行**；**不做语义去重**——调度层无去重键可算，语义重复调用由宿主在装配前合并） |
| `policy` | 操作审计门：敏感工具调用的策略判定 |
| `gatecheck` | 审批层与沙箱层的联合判据——「两层是否都同意」的单点（policy 审批裁决 × guardx/sandbox 档位与预算） |
| `preset` | 具名权限预设：把「隔离档位 × 审批模式 × 出口策略」三件散参数收成一份不可变、可自检的整份配置 |
| `tooldisclose` | 渐进式工具披露 + 执行门禁：模型可见面从 schema 派生（toolname 净化单源）、披露完整性门两类失败二分（在目录未取回=可恢复 / 不在目录=不可恢复）、检索/占位符、guardx/invoke Stage 适配；自 goagent-kernel#660 收编（toolgate#189） |

### tools（tier2）

| 子包 | 用途 |
|---|---|
| `acpx` | CLI 编码 agent 统一调用（claude / codex / gemini / kimi / mcode 等） |
| `acpx/codexparse` | codex exec --json JSONL 协议解析内核：会话多键名 / 消息多形态 / 失败分类（error·turn.failed·stream_error）/ 用量别名归一（只有费用不冒充用量）；全量 Scan 与流式 ScanLine 两形态共用一个内核，判据以 runtime externalharness 全量版为准合并（Experimental） |
| `websearch` | 公开资料检索抽象，接口可插拔（缺省 SearXNG 自建实例） |
| `workcopy` | Git 工作副本沙箱：隔离环境 + merge-base 校验 |
| `sast` | 确定性 SAST 前置扫描（不执行被扫代码） |
| `bashguard` | Shell 命令静态风险裁决（自 guardx/bashguard 迁入）：经真 shell AST 判定只读性，不执行命令 |
| `bgjob` | 远程后台作业 marker 协议原语：经宿主既有 SSH 会话起「脱离会话的长任务」，退出码走 marker 文件做终态探测与收尾（tools#106） |
| `cmdpolicy` | 命令级放行裁决与事实面：前缀 token 规则 + 三态裁决（allow 放行 / prompt 需人审 / forbidden 禁止），规则自带样例、加载期自检；裁决与事实同仓，只收机制，业务词表由宿主注入 |
| `harness` | 外部 CLI agent 执行的进程事实强判据收尾骨架：三条不可协商（超时不是完成/取消不是完成/截断不是完整成功）+ ApplyProcessFacts 打回 partial + Synthesize 按进程事实合成最小结果 + StartupFailed 基础设施故障上抛；判据以 runtime externalharness 强口径为准合并（Experimental） |
| `ptc` | 程序式执行后端：进程内 goja VM（保守 JS 子集+三重预算）+ 子进程后端（guardx/wire 零泄漏取消、procx 内存兜底单源）；自 goagent-kernel 收编（tools#250 / kernel#658 目的地修正案） |

### agent（tier3）

| 子包 | 用途 |
|---|---|
| `iface` | Agent 执行面的协议中立声明：「一个 Agent 是什么、一次执行怎么读」（`Run(ctx, Input) (Result, error)` 窄接口，纯声明零依赖） |
| `agentrun` | ReAct 运行样板与计划先行（PlanAndExecute）编排 |
| `reflection` | 反思循环 |
| `router` | 显式意图路由 |
| `blackboard` | 无中心多专家协作黑板 |
| `dispatch` | 通用派发守卫：allow 矩阵 + 深度上限 + 自派发拒绝 |
| `clarify` | 澄清与标准化词表内核 |
| `roundguard` | 回合守卫：模型侧循环的结局分类 / 次数预算 / 无进展检测与组合结论（跨宿主共享判据） |
| `msg` | Agent↔模型中立消息数据面：Message/ToolCall/ToolSpec/Delta/Response + Role/DeltaKind 传输词表；Usage canonical 五字段止住四份 Usage 分叉；DeltaAggregator 按 Index 归组累加；零依赖（stdlib only） |
