# 纯逻辑执行内核

## 内部接口

`deskweave.engine.scheduler.Runtime` 消费已登记的不可变运行计划。工作台、CLI 与 MCP 的共享应用服务通过以下接口接入执行核心：

| 接口 | 行为 |
|---|---|
| `Runtime(workspace, clock=..., threaded=True, max_runs=17, ports=LOGIC_PORTS)` | 创建单线程调度器；可注入单调时钟和动作端口 |
| `attach(run_id, access)` | 核对计划归属、授权及完整依赖能力，建立执行帧并持久化初始状态；同一活动运行重复挂接返回当前状态 |
| `control(run_id, command, expected_control_version, access=...)` | 排队处理 pause、resume 或 stop，返回 Future；按预期控制版本提交 |
| `read_state(run_id, access=...)` | 读取已提交的运行状态、清理结果、版本、步骤、主动时间和错误 |
| `read_value(run_id, scope, name, access=..., frame_id=None, version=None)` | 读取指定顶层值的脱敏投影；version 固定数据版本，省略时读取当前版本 |
| `result(run_id, access=...)` | 按同一数据版本读取状态与根调用输出 |
| `retry(run_id, access=...)` | 存储恢复后重新调度原来的未提交步骤 |
| `close()` | 结束活动调用、完成持久化收尾并关闭调度线程 |

按操作类别执行不同的权限、归属与流程范围校验：

- **挂接（`attach`）**：通过 `RunAccess.check_snapshot` 校验当前授权有效性、原运行计划记录的归属客户端与原授权引用及代次匹配、计划所需的全部权限（含 `run.execute`、`workflow.read` 及相关资产或动作端口权限）、流程访问范围覆盖全部依赖流程及目标授权校验；同一活动运行重复挂接亦按原计划校验上述条件。
- **重试（`retry`）**：通过 `ExecutionStore.check_access` 要求 `run.execute` 与当前授权有效性，并核对工作空间中该运行的创建者客户端、原授权引用与代次匹配，以及流程访问范围覆盖运行关联的全部依赖流程。
- **读取（`read_state`、`read_value`、`result` 及 `run.snapshot`、`debug.variables.read`、`event.subscribe`、`event.read`、`runFrames` / `runEffects` 查询）**：通过 `ExecutionStore.check_access` 要求 `run.read` 与当前授权有效性，并核对流程访问范围覆盖运行关联的全部依赖流程；满足上述条件时允许其他已授权客户端读取运行数据，不再要求与运行创建者身份、原授权引用或代次匹配。会话派生引用仍按会话隔离：`workspace.catalog(kind="run")` 的分页快照/游标、`debug.variables.read` 的 `snapshotId` / 游标及返回的 `resourceId`、`run.snapshot` 返回的 `runFrames` / `runEffects` 查询集合，以及 `event.subscribe` 的 `subscriptionId` 均归创建会话所有；其他客户端须通过自己的会话重新创建查询/检查快照、集合或订阅并取得相应资源引用，不能复用其他会话的标识。`event.read` 直接按运行 ID 校验 `run.read`，不依赖订阅标识。`workspace.catalog(kind="run")` 同样要求 `run.read` 并按 `workflowIds` 过滤；按 `requestId` 查询运行回执 `request.status` 时，还要求原请求客户端身份、对应原请求权限（`run.start` 对应 `run.execute`，控制请求对应 `run.control`）、当前授权有效、流程访问范围覆盖运行关联的全部依赖流程，并与回执中的授权引用及代次匹配。调用帧必须属于指定运行（`read_value` 经 `check_frame` 校验）；内部完整计划与结果存储由执行核心使用，面向调用方的值统一经过脱敏投影。
- **控制（`control` 及公共 `run.pause`、`run.resume`、`run.stop`）**：公共方法与调度控制路径通过 `ExecutionStore.check_access`（及事务检查点）要求 `run.control` 与当前授权有效性，并核对控制发起方的流程访问范围覆盖运行关联的全部依赖流程；满足上述条件时允许其他具备 `run.control` 的客户端发起暂停、继续或停止，不再要求控制发起方与运行创建者身份、原授权引用或代次匹配（携带 `requestId` 的控制回执写入与重放仍按控制发起方的客户端身份、`run.control` 及原授权引用与代次校验）。执行 `resume` 时，除校验控制发起方外，`Runtime` 与 `RunManager` 还会重新校验原运行拥有者的计划授权上下文（`check_snapshot`）仍然有效。

`threaded=False` 配合 `tick()` 或有步数上限的 `pump()` 用于可控时钟测试。`max_runs` 是内核容器容量；公共运行服务由 `RunManager`、`RunAPI`、`RunQueries`、`RunEvents` 与 `Inspection` 负责根运行名额、排队、查询投影、事件分发、变量脱敏资源化与客户端生命周期，接口范围见[Engine 开发](engine.md)与[实施路线图](../../ROADMAP.md)。

## 计划、节点与调用帧

每个固定流程版本加载、校验和编译一次，按 `(workflowId, revision)` 共享定义和节点字典。单次挂接的定义与依赖内容合计上限为 64MiB。节点定位为 O(1)；分支汇合点在编译阶段依据控制流的后支配关系建立，时间与空间为 O((V+E) log V)。

显式调用帧保存当前节点、父调用、局部变量、上一步结果、返回位置、循环上下文、控制标签和预算。Python 调用栈不承载流程调用深度。同步调用等待子调用；后台调用返回当前运行内的句柄。子流程应用自身声明的默认值与输入类型，初始化自身局部变量，同名且同类型的目标继承父调用的有效绑定。所有调用共享根运行的运行变量。

默认端口执行 time.wait、data.assign、logic.branch、logic.assert、flow.return、flow.call、flow.join、flow.repeat、flow.loop、flow.break 和 flow.continue。`ActionPorts` 将每个动作绑定到实际端口的 execute 方法，重复注册被拒绝。准备服务与 Runtime 使用同一端口集合检查完整计划。端口通过内核的完成、失败、等待及调用转换更新本步 Change；调度器和存储层统一提交。

## 调度与时间

调度器使用 FIFO 就绪队列，每次推进一个调用帧的一步。等待计时使用最小堆，更新为 O(log A)；完成通知通过反向等待索引唤醒相关帧。过期堆项按活动计时器数量压缩。空闲等待释放调度条件锁和工作空间存储锁。

主动时间取单调时钟减去暂停时间。暂停冻结整个调用树的等待、join 和循环计时，默认保留 30 分钟；到期结束运行。控制队列最多 64 项，停止优先于暂停和继续，提交时比较 controlVersion；已停止的运行不能被继续请求复活。

根预算约束整个调用树；每个子调用同时受祖先与自身的主动时间、步骤、调用深度和后台并发上限约束。表达式检查点及事务提交前检查取消、授权和时间预算。预算耗尽后结束业务推进并收拢子任务；等待完成和结果收拢不重复消耗节点步骤。

## 桌面急停

默认动作端口仍只执行纯逻辑。装配输入端口后，准备服务根据完整依赖的 `requiredPermissions` 识别需要 `desktop.input` 的计划。运行管理器把计划绑定到当前 Agent 实例、连接和急停代次。受信宿主为已接收的运行申请租约时，管理器也会登记这项关联。仅有桌面权限或目标槽的流程不因此停止。

运行服务在工作空间事务外查询 Agent。开始新输入运行前核对准备时的绑定，持久接收后再核对一次才允许调度。即使两次读取都返回 `armed`，同一连接的急停代次变化也会使旧计划失效。已提交的启动和控制请求按原客户端及请求 ID 重放，返回原回执。

急停先于普通暂停、继续和节点推进。排队、暂停和分离运行同样受影响。未取得租约且无需释放时，运行以 `cancelled/notRequired` 结束。需要核实原租约时，运行进入 `stopping/pending`，冻结调用树。原租约确认释放后，运行转为 `cancelled`，保留实际清理结果。清理失败时转为 `failed/failed`。失去原连接或关闭时仍无法确认释放的运行记为 `interrupted/pending`。输入段效果继续以原回执为准。

运行自然结束、收到普通停止请求或执行授权被撤销时，如仍关联输入，运行服务先提交 `stopping/pending`，保留已结束的调用和产出，再核对桌面代次与原租约。租约仍有效时按当前租约代次请求释放，已确认释放后才提交最终状态。若期间发现急停，以原租约的清理结果决定运行终态。重放停止请求返回最初的接收回执，最新状态通过 `run.snapshot` 读取。

确认释放后，即使临时租约关联已经结束，运行仍保留这次清理结果。下一次申请尚未写入时继续沿用该结果。申请已写入而回执丢失时，先前的释放不能证明新租约已清理。

清理状态与运行版本、历史视图和事件在同一事务提交。重复观察不会重复结束运行。解除急停只允许新输入重新申请，旧运行不自动继续。

若工作空间仍有无法确认的租约，Engine 在准备或启动输入运行、申请新租约时，先核对旧关联。原工作空间的新认证连接可向同一 Agent 实例查询旧租约。只有租约标识和实例一致、代次未回退、状态为 `released` 且清理为 `succeeded` 或 `notRequired` 时，才能解除对应限制。自动释放失败时，原运行保留失败结果。原持有者重试释放成功或完成人工接管后，Engine 按同一租约的最终释放状态核对新输入的准入条件。后续核对不会改写已经结束的运行及其原始回执。

若未取得租约标识、Agent 实例已更换或旧记录不可查，当前接口无法证明释放。桌面即使已重新解锁，新输入仍会收到 `EFFECT_UNCERTAIN`。启动新的 Agent 不会自动消除旧关联。

## 原租约暂停与继续

`run.pause`、`run.resume` 和 `run.stop` 使用当前 `controlVersion`。纯逻辑运行按原有调度规则冻结和继续。运行已取得桌面租约时，Engine 以 200ms 为初始间隔续租，暂停期间仍保留桌面预约。发起暂停后，调度器阻止新输入，等待 Agent 确认 `paused`、已完成的清理和原租约的检查点。等待原生回复时释放调度锁和工作空间事务，停止和急停仍可处理。交互客户端退出时走同一暂停流程。

读取 `run.snapshot.resume.availability` 判断下一步。

| 值 | 操作 |
|---|---|
| `notPaused` | 运行未暂停 |
| `ready` | 使用 `runId` 和 `expectedControlVersion` 请求继续。原租约存在时仍须实时核对 |
| `needsLocalConfirmation` | 在可信本地宿主核对输入或指针恢复，外部继续返回 `LOCAL_CONFIRMATION_REQUIRED` |
| `unavailable` | 检查原连接、租约或清理状态，不向其他 Agent 重送输入 |

本地宿主使用具有 `run.control` 的原会话调用 `run.resume.prepare`。计划列出恢复的持有输入、实际目标与指针位置。按住鼠标按钮、拖动或未完成的相对移动需要恢复指针。`pointer.click` 只在首个事件定位一次。定位后、按下前或多次点击的间隔中暂停时，继续前也要确认恢复原指针位置。目标来自检查点中的最后输入目标。仅重新激活目标也需要确认。计划有效期取 60 秒、暂停剩余时间、本次续租剩余时间和各目标授权剩余时间中的最小值。续租返回更短的期限时，正在核验和已准备的计划都受该期限约束。已确认过期的计划在时钟回拨或再次续租后仍然失效。即使继续请求因过期回滚，原计划的过期状态也会单独提交。若该提交无法核实，调用方可在存储恢复后查询原请求。

嵌入式宿主调用 `Engine.confirm_run_resume(session, plan, confirm)`。宿主提供的 `confirm` 在本地展示完整计划，明确同意时返回 `True`。Engine 复核原会话与检查点，向 Agent 登记本次计划并返回一次性确认能力。宿主用同一会话发送带 `resumePlanId` 和 `confirmationGrant` 的 `run.resume`。此回调只在嵌入宿主进程内提供，普通业务连接不能登记确认。取消时调用 `run.resume.discard`，保留运行暂停。

继续前将计划消耗、尝试标识和请求登记一起提交，随后向原租约发送一次 `lease.resume`。控制回包丢失时核对原尝试标识。只有运行回执才能确认状态转换，参见[请求去重与恢复](../interfaces/local-protocol.md#幂等与外部效果)。运行终止或 Engine 重启会使剩余计划失效。

Agent 从原游标继续时，剩余输入段的执行时间计入主动预算。若立即再次暂停，Engine 核对同一输入段、实际目标、事件总数和未回退的游标，关闭旧检查点并按新控制版本发布暂停事件。`run.snapshot.resume.reason` 保留 Agent 的暂停原因，例如 `INPUT_TIMING_OVERRUN`。此时应重新读取快照并按新检查点决定是否需要本地确认。

原输入段继续执行期间，调用方仍可按快照的当前控制版本请求暂停。Engine 在提交继续结果前，先核对已通过入口校验、正在入队或已排队的停止和暂停请求。过时或无权的请求不能抢先改变运行状态。Engine 先核对 Agent 已接纳同一继续尝试，再通知原租约暂停。两个请求指向同一新检查点时，运行只增加一个控制版本，两个回执与该检查点一起提交。主动时间从继续写入开始累计，到首次核实新暂停点为止。等待另一份回包的时间不重复计入。若停止或急停先行生效，迟到的继续或暂停响应不能恢复原运行。

恢复持有输入失败后，Agent 可能仍在异步释放已按下的部分。处于 `RESUME_CLEANUP_PENDING` 时，原计划已消耗，继续条件为 `unavailable`。只有原租约续期成功且原检查点再次核对一致，才可按该检查点重新准备。

## 输入段与回执

受信宿主通过 `Engine.start_desktop_agent` 返回的连接，为已接收并正在执行的运行申请租约。调用 `segment_submit` 或通用 `call("segment.submit", ...)` 时，Engine 固定参数，核对 RFC 8785 摘要及原租约，提交输入段登记后才进入发送队列。原生写入前再次核对授权、运行主动时间、控制请求、连接及急停代次。等待回包时不持有工作空间事务。独立的底层租约未关联运行，不产生运行效果记录。

用 `run.snapshot` 取得 `effectCount` 和 `effectsQuery`，再向 `query.read` 提交该集合的 `collectionId` 及 `kind=runEffects`。按接收顺序分页，支持正反序和 `filter.states`。每项只显示段标识和状态。旧集合和对应的调用帧保持快照时的版本。

| 状态 | 含义 |
|---|---|
| `not_sent` | 已证明尚未写入。原租约与运行仍有效时，调用方可再次明确提交同一段 |
| `in_flight` | 已登记待发送，或 Agent 确认已接收、执行中或暂停 |
| `sent` | Agent 确认已经发送。目标应用是否完成操作仍需后置检查 |
| `rejected` | 收到明确拒绝或拒绝回执 |
| `uncertain` | 无法确认原段的实际效果。清理成功也不会自行将该段标为已发送 |

收到 Agent 的明确准入前拒绝时，保留它给出的错误。若因 `DESKTOP_BUSY` 被拒绝且确认尚未准入，状态为 `not_sent`。调用方核对后可以再次明确提交。遇到旧版 Agent 未给出派发阶段的模糊错误，保留未确认状态。实时的执行中和暂停回包只能交给仍持有原租约的连接，租约释放后不再返回旧暂停凭据。

当回包丢失或无法核实时，调用方可用 `segment_status(segment_id, payload_hash)` 查询。重复提交已登记且可能写入的段只读取已有回执或核对原段。Engine 自动附加原租约标识及代次，不会为查询重新发送输入。无法核实时保留 `uncertain`。旧 Agent 不支持绑定查询、原 Agent 已退出或收据不在历史中时，需结合目标状态判断是否另行启动。已确认的结果可通过运行快照继续查看。

暂停和停止请求从排队到处理结束都会阻止尚未写出的输入。Engine 登记活动段后、写入 Agent 前再次核对客户端授权、运行状态和派发许可，等待期间因客户端退出或撤权而失效的段不会发出。请求被拒绝后，调用方可以在运行和原租约仍有效时重新提交未发出的段。租约进入释放流程后，Engine 停止派发，也不再交付迟到的暂停凭据。只有在释放请求结束后重新查到原代次仍处于活动或暂停状态，才会解除这项限制。

原租约确认释放后，调度器将该租约下尚无最终回执的在途段标为未确认。运行结束时，剩余在途段与运行终态一起写入。后续查得原输入段结果仍可更新效果视图。若段回执为 `uncertain` 且清理仍在进行或曾经失败，查询会向原 Agent 核对清理进度。并发查询按发起次序核对清理进度，已确认的清理完成结果优先。重试清理成功也不能确认输入效果。控制版本、运行终态、事件序号及已发控制回执保持不变。

## 变量、控制依赖与结果

共享表达式求值器接收已校验表达式与不可变值根。编辑预览入口另行执行完整输入校验。不可变值记录编码大小、文本大小、嵌套深度与结构上限，短路分支通过这些元数据判断路径结果的校验风险。变量更新仅复制修改路径上的容器并更新沿途元数据；本步固定读取根，运行共享赋值比较整个共享状态版本，不匹配返回 VARIABLE_CONFLICT 与当前版本。标签变化推进 dataVersion，共享业务值赋值推进 sharedVersion。

敏感标签独立于业务 JSON，使用带父索引的平面节点表编码，存储深度不随业务值嵌套增长。实际读取、短路路径、条件控制、表达式错误、子调用和返回值传播标签；未执行的短路分支不增加标签。编译时以 O(V+E) 生成本地与共享写入摘要。敏感控制区间跳过无写入子图，按节点索引处理可能写入的目标，对旧值和缺失路径保留选择标签，包含被跳过子调用的共享写入；仅处理对应目标，不扫描全部变量。单次首次区间分析为 O(Vr+Er+W)，Vr/Er 是该区间及其共享写入依赖的节点与边，W 是写入路径集合。已覆盖区域的局部标签复用；共享写入清除旧标签时推进标签代次，并重新处理相关共享目标。分支控制标签在汇合点退出，非敏感来源的完整覆盖重新计算标签；局部修改保留其余部分标签。顶层值包含任意敏感子值时整体遮蔽，错误投影保留错误代码，事件只携带节点状态和版本信息。

`runtime.loop.index` 与 `runtime.loop.lastOutput` 提供当前迭代序号和前一轮输出。repeat 的次数求值一次，每轮输入重新求值；while 在轮前判断，until 在轮后判断。break/continue 作用于最近的所属循环，可经同步调用传播；后台调用建立独立控制边界。`calls.<nodeId>` 按本步数据版本从索引读取该调用节点最近完成的结果；父帧不缓存完整历史返回值。读取整个 calls 集合时按名称分页取值，并逐项执行表达式的字段数与字节上限。显式 store 和 prev 依各自语义保留当前值。

同步调用或 join 的失败经过父流程 on.error 成功处理后，允许整体成功。未处理的后台失败使所属调用失败。父调用退出前等待全部子任务收拢；join 超时先取消并收拢对应调用，再进入错误路径。重复 join 读取同一持久化结果；跨运行句柄、自等待及循环等待被拒绝。

## 数据库格式与原子提交

格式 5 在单次事务中建立以下执行表，保持格式 4 的运行计划、依赖强引用与原请求回执，随后在格式 6 中补齐运行视图与启动恢复索引：

| 表 | 用途 |
|---|---|
| execution_run | 提交版本、共享版本、累计步骤、主动时间、计时状态、后台数量和运行错误 |
| execution_frame | 当前执行阶段、循环、控制依赖、目标绑定、预算、控制信号和调用错误 |
| execution_value | 按运行、帧、范围、变量名和数据版本保存值与独立标签对象，valid_until 表示版本有效区间 |
| execution_unhandled | 尚未被显式错误路径处理的子调用结果 |

`frame.state_hash` 保存调用创建时的输入与局部初值；后续状态由 execution_frame 和 execution_value 的增量记录表示。循环前一轮输出和继承的循环值使用内部 runtime 范围持久化。每步只发布变化值对象，在短事务中原子更新调用状态、相关值版本、运行状态和事件序号；提交成功后再发布内存状态。失败回滚数据库并保留原内存状态，重试继续同一未提交步骤。

完成调用从活动内存移除，历史结果按运行与帧索引读取；历史事件在存储中分页消费。格式 6 增加 `run_catalog_version`、`run_frame_version`、`run_metrics` 及 `execution_inspection_names`、`run_state_sequence`、`frame_unfinished` 索引，工作空间打开时把残留未完成运行统一标记为 `interrupted` 并取消未完成帧。调度线程遇到存储错误隔离受影响运行，其余运行继续调度。格式升级失败回滚全部结构和版本号，重新打开后可再次升级。

格式 7 增加 `run_input_lease`。申请租约前先提交运行与 Agent 实例的关联，拿到授予后补齐租约标识和代次，然后才能交付给调用方。等待 Agent 回包时不占用数据库事务。运行终态、事件、历史视图和已核实关联的移除在同一事务中提交。未确认的关联在重启后仍然有效。若运行只是在停止时等待最后一次代次核对，且从未发出过租约申请，重启后标为 `interrupted/notRequired`。

格式 9 增加 `pause_record` 和 `resume_plan`。从工作空间可以核对原暂停与计划的使用状态，确认能力和可继续的事件游标只在原会话有效。

格式 8 增加 `effect_intent` 和 `run_effect_version`。输入段标识在工作空间内唯一。公开效果变化与数据版本一起提交。运行进入终态时，清理结果、尚未确认的输入效果、帧和状态事件在同一事务中完成更新。

## 验证入口

`uv run --frozen python -m unittest tests.engine.test_runtime tests.engine.test_runs tests.engine.test_run_service tests.engine.test_emergency_status tests.engine.test_emergency_scheduler tests.engine.test_run_emergency tests.engine.test_run_emergency_monitor tests.engine.test_run_lease_recovery tests.engine.test_effect_migration tests.engine.test_run_effects tests.engine.test_effect_queries -q` 覆盖动作、显式错误恢复、调用收拢、控制竞争、敏感标签、预算、版本一致性、公共运行服务、急停、升级回滚与断线恢复。构建测试版 Agent 后，`tests.engine.test_run_emergency_agent` 和 `tests.engine.test_effect_agent` 另以合成桌面验证跨工作空间停止、重连、回执归属与租约释放。三平台 Engine 工作流对源码及安装后的 wheel 运行相同契约测试。
