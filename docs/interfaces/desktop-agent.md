# Desktop Agent 协议

## 端点与身份

Agent 使用与 Engine 相同的字节帧、UTF-8、时限和错误信封。请求结构为 [agent.schema.json](../../contracts/agent.schema.json)；Engine 方法使用独立的 service Schema。共享 requestEnvelope 定义消息字段，接收端按自己的方法集合校验，不能只验证信封后直接派发。

Engine 按单调时钟的剩余时间填写 `deadlineMs`。整毫秒保持原值，不足一毫秒的余量向上取整。等待发送锁后只能缩短该字段，输入写入前仍按原截止时间复核。

连接验证登录会话、交互桌面、实际对端与随机 epoch。Agent 只接收已认证 Engine 和受限本地控制入口；MCP、WebView 和视觉工作单元不能直接提交输入段。普通与提升实例共用桌面互斥身份，握手不兼容时保留已有拥有者并拒绝新输入。

workspace 与 run 标识用于所有权核对，不替代连接授权。能力、租约和资源均绑定当前 Agent epoch；Agent 重启后旧代次失效。目标选择能力来自可信原生选择与受保护登记路径，target.bind 只兑换已登记记录。租约续期不延长目标权限，expiresAt 到期后停止新的输入和采集。

## 方法

公开原生分发共 24 个方法。Schema 的 resolvedValue 是已求值数据的辅助定义，不作为命令派发。

| 方法 | 参数 | 结果与处理 |
|---|---|---|
| lease.acquire | runId、目标令牌集合、waitMs、可选 interruptPolicy | leaseId、generation、agentEpoch、expiresInMs；waitMs=0 表示遇忙立即拒绝 |
| lease.renew | leaseId、generation | 本运行的新到期预算，暂停期间受原目标授权约束 |
| lease.release | leaseId、generation、reason | 撤销输入许可、清理状态与新代次 |
| lease.pause | leaseId、generation | pausing/paused/uncertain 租约快照；完成释放后提供实时检查点 |
| lease.status | leaseId | 当前拥有者的实时状态、检查点或失效原因 |
| lease.resume | leaseId、generation、pauseId、resumeAttemptId、resumePlanHash、可选 confirmationGrant | 校验同一存活 Agent 的检查点，受控恢复后返回租约快照 |
| target.bind | 已登记的一次性目标选择能力 | targetToken、显示信息、有效期及所选桌面或显示区域的拓扑 |
| capture.create | targetToken、可选 roi | 帧、物理原点、尺寸、拓扑与资源 |
| desktop.capabilities | 空参数 | 当前系统、架构、后端、能力代次、逐项状态、覆盖范围及轨迹版本 |
| desktop.topology | 空参数 | 已协商的全局物理或屏内像素拓扑，包含实际显示集合与坐标映射 |
| record.start | 目标、预期拓扑版本、坐标模式、运动事件选项 | recordingId、状态、控制版本及 source |
| record.snapshot | 录制身份 | 来源、状态、事件数、时长、当前拓扑版本和中断原因 |
| record.pause/resume | 录制身份、预期控制版本 | 实际状态与新控制版本 |
| record.finish | 录制身份、预期控制版本 | 轨迹资源和 partial 标志 |
| segment.submit | 租约、代次、段身份、摘要、目标、已求值操作 | accepted/running/paused/sent/rejected/uncertain 与清理结果 |
| segment.status | 段身份、原参数摘要，可同时指定原租约标识及代次 | 本工作空间中符合请求条件的既有收据 |
| resource.prepare | 类型、长度、摘要、purpose | uploadId 和允许块大小 |
| resource.seal | uploadId | 已验证、不可变的资源句柄 |
| resource.open | resourceId、offset、length | 限定范围的只读资源连接 |
| emergency.stop | 空参数 | 全桌面锁定代次与清理状态 |
| emergency.xorg.context | [空参数](../../examples/control/agent-x11-window-context.json) | 本地 X11 的显示编号、屏幕、套接字身份及快捷键就绪版本 |
| emergency.kde.context | [空参数](../../examples/control/agent-kde-window-context.json) | 当前 KDE Wayland 显示套接字设备号和 inode、实际合成器 PID 及快捷键就绪版本 |
| emergency.status | 空参数 | 当前急停状态、代次、清理结果与人工接管标志 |
| emergency.rearm | 预期代次、本地确认能力、宿主签名 | 清理已确认后的就绪代次 |
| emergency.takeover.complete | 预期代次、人工接管确认能力、宿主签名 | 核验输入状态并终结不确定租约后的就绪代次 |

结果字段以 Schema 对应方法的 result 为准；接收后状态与最终输入效果分开。record.finish 的 partial=true 表示中断或不完整分段，Engine 保存为可修复草稿，不能自动视为可回放轨迹。

## 显示目标绑定

`target.bind` 在选择授权的范围内返回结果。选择全部显示屏时，`kind=desktop` 的 `topology` 包含全部活动区域。选择单屏时，后端随绑定提供所选显示区域的身份。Agent 按该身份保留原有的像素尺寸、布局和坐标变换，屏内像素拓扑使用 `coverage=selected`。显示名称不用于匹配。

[只读双屏测试装置](../development/engine.md#选择桌面或单屏)拒绝未登记和重复使用的授权。其桌面和单屏令牌不允许申请输入租约。

[定点点击测试装置](../development/engine.md#合成桌面和单屏定点点击)另行登记允许点击的桌面和单屏授权。每份点击租约只绑定一个桌面或单屏目标，不能同时绑定窗口。Agent 按原登记和所选拓扑核验输入范围，只有显式指定 `displayPixels` 点位的 `pointer.click` 可以使用这类目标。

桌面授权覆盖选择时的全部显示区域，单屏授权只覆盖选中的区域。授权过期或原拓扑变化后需要重新选择。目标名称、令牌文本及桌面的绝对定位能力均不能替代原授权。

## 输入负载

kind=desktop 的目标覆盖授权显示区域并集；全显示屏录制不因跨屏焦点变化而切分会话。录制与回放分别获取用途授权，拓扑变化结束原录制分段。来源与映射见[全显示屏录制](../design/recording.md)。

Engine 完成表达式求值、类型与预算校验后，提交单个输入操作。节点 target 固定 main、on 为空且没有 store。Agent 参数中禁止残留 $expr 或 $literal，也不接受工作流、模型连接、脚本和任意文件路径。

轨迹通过 trajectoryRef 指向 Agent 已封存资源，逻辑键仍与原运行快照关联。Agent 在封存和播放前验证轨迹结构、时间、配对、事件数量与内容摘要，不读取 Engine 任意路径。

每个新的轨迹输入段使用独立封存的资源。Agent 先核对当前控制会话、工作空间、摘要、目标和原租约。接纳输入段时，封存项转交该段，后续暂停和继续沿用已固定的事件。相同段号和载荷摘要的重放返回原回执。其他新段不能复用已消费的资源标识。未接纳的请求不消耗有效资源。

payloadHash 覆盖含 targetToken、operation 以及可选 trajectorySha256 的对象，采用 RFC 8785 的 UTF-8 确定编码后计算 SHA-256。资源句柄只用于传输，同一轨迹换用新句柄不改变内容身份；摘要与实际资源不符则拒绝。收据另外绑定经认证拥有者、运行、租约和代次。

提交相同段标识时，租约标识、代次和参数摘要都相同才返回已知收据。查询 `segment.status` 时，原有调用可只提供 `segmentId` 和 `payloadHash`。也可[同时传入原 `leaseId` 和 `generation`](../../examples/messages/agent-segment-status.json)。二者必须成对出现。指定的原租约、代次或摘要与已有收据不符时返回 `REQUEST_CONFLICT`。

当 Agent 能确认本次 `segment.submit` 在接纳输入段前被拒绝时，错误可携带 [`details.segmentAdmitted=false`](../../examples/messages/agent-segment-refused.json)。它只描述本次提交。接纳后才出现的错误不会带上该标记。原有错误码与重试指示仍然有效。未提供此字段时，租约失效、急停或超时都不能单独证明输入未发生。

Engine 为已登记的运行核对收据时始终指定原租约和代次。更换连接后仍须为同一工作空间和原 Agent 实例。旧 Agent 拒绝新增参数或原收据已不可查时，不能据此推定原段未派发。

Agent 对整段登记准入与结果；轨迹逐事件台账只服务实时调度和释放，不能用持久日志推测崩溃发生时的精确播放位置。

正时长的 `pointer.move` 以本次准入探测到的实时指针位置为起点。探测失败时，Agent 在派发本段输入前返回原始探测错误。同一租约的另一输入段先通过准入时，尚在探测的请求返回 `DESKTOP_BUSY`，可重新查询后重试。

轨迹中的 pointer.move 和 pointer.delta 固定为已有事件，不按当前光标状态切换语义。Agent 保留所有中间点和原始增量，按事件期限通过同一原生输入流发送；按钮按下、持续移动与释放顺序不可拆散。Windows 使用 MOVE_NOCOALESCE 防止系统合并移动消息，绝对输入同时使用 ABSOLUTE 和 VIRTUALDESK。时序超限后的段状态为 paused 并返回 pauseId，lease.status.reason=INPUT_TIMING_OVERRUN，pauseSnapshot 仍使用同一实时游标；累计顺延作为 Agent 内部段调度状态随暂停冻结，不能通过持久摘要重建。具体调度与时序超限见[连续指针与笔画](../design/pointer-motion.md)。

record.start 的 includePointerMotion=false 只省略未按住时的普通运动，按钮按住期间仍保存完整运动。INPUT_QUEUE_OVERFLOW 和 INPUT_CAPTURE_LOST 对应 partial=true 的中断分段；客户端分别呈现输入积压或接收中断，并提供保存分段及新建录制操作。 原因枚举与接口契约随组件协议版本一同分发；客户端不能校验新状态时按协议不兼容处理并禁止继续，不将未知原因转换为完整录制。

## 资源连接

1. Engine 在已认证控制连接上调用 `resource.prepare`。指定 `purpose=trajectory`、`mediaType=application/json`、完整 UTF-8 字节数和这些字节的 SHA-256 小写十六进制摘要。单个对象为 1 字节至 32 MiB。Agent 返回 `uploadId` 与 `maxChunkBytes=4194304`。
2. 每块通过独立的本机连接传输。沿用共享接入挑战、对端核验和就绪证明，在签名的 `deskweave/agent-attach/v1` 登记中增加 `resourceChunk` 对象。字段为原控制会话 `session`、`uploadId`、从零开始的字节偏移 `offset` 和块字节数 `length`。该连接只写一块，不接收控制请求。就绪后写入指定数量的原始字节，无 JSON 包装或额外长度前缀。每块至少 1 字节，最多 4 MiB。
3. Agent 收齐整块后按原会话、工作空间、Engine 进程和上传标识核对。按序追加成功时返回小帧 `agent.resource.written`，带 `uploadId` 和下一字节偏移 `offset`。错误帧 `agent.resource.error` 带 `code`、`message` 和 `retry`。偏移不连续或超出声明长度返回 `CONTENT_OFFSET_CONFLICT`，该块不计入进度。短连接随后关闭。
4. 在原控制连接调用 `resource.seal`，只传 `uploadId`。内容不足返回 `CONTENT_INCOMPLETE`，可继续上传。Agent 核对摘要、严格 JSON、轨迹结构、时间、事件数量与按下释放配对。不支持的轨迹版本或该版本不具备的坐标能力返回 `SCHEMA_UNSUPPORTED`，事件结构或配对错误返回 `INVALID_CONTENT`。校验失败销毁暂存。成功返回不可变资源的 `resourceId`、`mediaType`、`length`、`sha256` 和 `expiresAt`。有效期内再次封存返回相同描述，不延长期限。

上传只使用 Agent 内存，不接受文件路径。每个控制会话最多 8 项，整个 Agent 最多 32 项，按声明长度合计最多 128 MiB，包含校验中和已封存的资源。最多同时校验两项，校验和收块独立于心跳与急停。上传闲置 60 秒过期，未使用的资源封存后保留 60 秒。期限按单调时钟判定。原控制连接断开或授权撤销后，停止其分块接收并释放对应资源。更换控制会话或 Agent 实例后须重新上传。

资源只供原调用者按用途使用。运行使用期间应固定引用，上传和封存本身不授予采集或输入权限。资源读取使用受限范围连接，退出时关闭句柄。

采集和录制产生的资源由 Engine 验证并转存工作空间对象。原始录制片段、规范化轨迹和编辑调整分别保留必要关联；未配对事件不伪造为原始捕获结果。

## 调度与撤销

心跳、到期和回放使用 Agent 单调时钟。每段前验证租约、目标、焦点和显示代次；开始后的失焦、锁屏、会话切换、用户接管和急停均能撤销后续输入。记录/回放互斥，原生控制路径不等待资源上传或图像计算。

Agent 从认证连接直接处理 `emergency.stop`，输入段工作线程达到并发上限时仍可受理。急停先锁定并增加代次，再清空等待队列、取消准备探测并撤销租约。已开始派发的段保留原收据和实际清理结果。原生释放在独立清理工作线程执行。同一次持续锁定期间再次停止会撤销旧解除确认，并保留受影响租约的清理结果。

Windows 和 Linux X11 的全局 `Ctrl+Alt+Pause` 与 macOS 的全局 `Ctrl+Alt+F12` 触发同一急停流程。`desktop.capabilities` 中的 `control.globalShortcut` 在注册成功且监听就绪时为 `available`。快捷键注册冲突时能力返回 `denied` / `BACKEND_UNAVAILABLE`，X11 授权失败时返回 `denied` / `PERMISSION_DENIED`。`lease.acquire` 在验证目标绑定前检查快捷键，冲突或 X11 授权失败时返回 `RESOURCE_DENIED` 并说明具体原因。会话或输入桌面失效时能力返回 `sessionUnavailable` / `SESSION_INACTIVE`，租约准入返回 `SESSION_UNAVAILABLE`。已就绪的快捷键失效会锁定急停、撤销租约并启动清理，状态通过 `emergency.status` 查询。X11 会话恢复后重新注册快捷键，解除锁定仍须使用急停解除流程。

Wayland Portal 后端在 KDE 上请求 `Ctrl+Shift+F9`，在其他桌面请求 `Ctrl+Alt+Pause`。用户可在系统授权界面选择或更改组合。`control.globalShortcut` 仅在桌面返回实际急停绑定后报告 `available`。等待或取消授权时为 `permissionRequired`，明确拒绝或未分配快捷键时为 `denied`，缺少全局快捷键协议时为 `unsupported`。移除已生效的绑定或关闭 Portal 会话会撤销就绪并触发急停。重新取得有效绑定后，原租约仍已撤销，解除锁定沿用同一套本地确认协议。

嵌入式 Engine 和接入受信 X11 窗口宿主的独立 Engine 通过 Agent 认证连接调用 `emergency.xorg.context`。Agent 复核原生快捷键监听和本地显示端点，返回 `displayNumber`、`screen` 两个整数，以及无前导零的 64 位无符号整数十进制字符串 `displayDevice`、`displayInode`、`displayCtimeNs`（状态更改时间，纳秒）和 `revision`。独立 Engine 在原窗口进程绑定前后提供这六个字段，在确认前后复核完整上下文和宿主授权。窗口进程核对同一套接字和本进程的前台 XID。签名中的窗口标识绑定显示设备号、inode、就绪版本、XID 与本次绑定的随机值。登记、复核和解除时 Agent 再次检查端点和就绪版本。旧 Agent 的 `METHOD_UNAVAILABLE` 由宿主映射为 `CAPABILITY_NOT_IMPLEMENTED`，不签发确认。

嵌入式 Engine 和接入受信 KDE 窗口宿主的独立 Engine 通过 Agent 的认证连接读取 `emergency.kde.context`。`displayDevice`、`displayInode` 和 `revision` 是无前导零的无符号十进制字符串，`compositorPid` 是正整数。Agent 复核显示端点与已就绪的 Portal 快捷键会话。独立 Engine 将上下文交给启动计划中获 KDE 窗口授权的进程。窗口宿主以该 PID 核对可选 KWin 组件的连接及每条回复。窗口标识绑定显示端点、合成器、就绪版本及原窗口 UUID。独立 Engine 在确认前核对标识，只接受当前上下文中的 KDE 窗口。签名登记和兑换时 Agent 复核这组标识，原会话失效后须重新绑定。旧 Agent 返回 `METHOD_UNAVAILABLE`，宿主向调用者报告 `CAPABILITY_NOT_IMPLEMENTED`。

认证连接通过 `emergency.status` 查询同一桌面会话内的当前 `state`、`generation`、`cleanup` 和 `requiresManualTakeover`。任何工作空间均可查询，结果仅包含这四个字段。查询不发起停止或解除请求，不刷新快捷键就绪证据或延长本地解除确认。原代次和确认仍有效时，查询保留两者。macOS、Linux X11 和 Wayland Portal 后端读取快照时检查已有证据；若原先已就绪的快捷键证据到期，Agent 按既有保护锁定并返回当前状态和代次，原代次的解除确认失效。清理正在执行时返回 `pending`。释放失败，或 Agent 的释放任务已退出但清理结果或原输入效果仍无法确认时，`requiresManualTakeover` 为 `true`。`pending` 和 `succeeded` 均可与[人工接管](../../examples/control/emergency-status-takeover.json)同时出现。解锁后返回 `armed`、`notRequired` 和 `false`。旧 Agent 对此方法返回 `METHOD_UNAVAILABLE`。

Engine 将租约申请与当前工作空间中已登记的运行关联。申请成功后，按原连接、Agent 实例、运行和租约标识核对回执。急停代次与租约代次彼此独立，撤销可推进租约代次。桌面的汇总清理结果可能来自另一个工作空间，Engine 通过 `lease.status` 读取原租约的实际结果。确认正常释放后，临时关联结束。仍需输入的计划继续受原急停代次约束。

运行进入收尾或原客户端授权撤销后，Engine 不再交付新租约。等待期间的授予晚于普通收尾时，Engine 拒绝交付并释放该租约，保留原业务结果。若授权核对和通信耗时已超过从申请发出时计算的有效期，但授予可能刚从队列返回，Engine 会在原请求期限内核对原租约，并按同一租约及代次续期一次。续期请求发出后再次耗尽有效期时不交付。

请求写入前失效或 Agent 明确拒绝申请时，本次申请未授予租约。写入后丢失回包时，不能凭通信错误推定未授予。在核对旧租约时，`lease.status` 返回 `released` 与查询本身返回 `LEASE_EXPIRED` 的含义不同。前者可按原租约的 `cleanup` 核实清理结果，后者表示已无法取得该租约的状态。

到期或崩溃不自动重放。新 Agent 对旧段只能返回可核实收据或 uncertain；需要人工接管时保留原效果状态。具体运行规则见[执行设计](../design/execution.md)。

## 验证入口

[租约请求](../../examples/messages/agent-lease.json)、[输入段](../../examples/messages/agent-segment.json)为合法结构样例，[残留表达式](../../examples/invalid/agent-expression.json)应被结构校验拒绝。执行输入样例前，为测试目标获取有效令牌。

原生验收覆盖同段重发、异参冲突、伪拥有者、旧 epoch、资源替换、逐块中断、租约到期、正在拖拽时急停和 Agent 中途退出。原生验收由目标应用检查收到的事件、输入释放与窗口状态。

## 启动、排空与本地确认

Agent 发现与启动以用户、系统会话和交互桌面为互斥边界。验证实际进程后先握手，已有实例尚未就绪或协议不兼容时不启动另一个发射端。原生急停注册和输入清理核对完成前不开放输入能力。

排空时拒绝新租约和新录制，保留 lease.release、segment.status、record.finish、资源收尾和紧急停止。只有租约、录制、受信连接、上传、资源交接及清理全部结束后才退出。其他工作空间仍连接时，单个 Engine 退出不结束共享 Agent。

受限提升先停止派发、释放并确认旧输入，再交接桌面互斥拥有者。新实例取得新的 epoch，旧目标和确认能力重新登记；UAC 拒绝或交接失败保持输入关闭，不能通过启用两个实例恢复。

`emergency.rearm` 在原生急停快捷键就绪、旧租约已撤销且清理结果为 `succeeded` 或 `notRequired` 后受理。`emergency.takeover.complete` 用于 Agent 的释放任务已退出、旧租约仍为 `uncertain` 的情况。当前急停代次对应的原租约、持有台账与输入段回执绑定到本地接管确认。平台核验当前桌面的实际键盘和按钮状态，并确认先前的原生释放已结束。Agent 再检查确认、代次和原对象是否仍匹配，然后一次性消耗确认、将旧租约以 `MANUAL_TAKEOVER_CONFIRMED` 终结至历史并解除锁定。历史租约记录经接管核对的清理结果，输入段回执保留原效果和自动清理结果。当前后端无法核验时返回对应错误，保持锁定。

人工接管同时核对当前桌面上较早租约的释放任务。任务排队或正在执行时，`emergency.status` 的 `cleanup` 为 `pending`，接管保持锁定。签发确认后又有原生释放任务执行并返回时，需要重新取得接管确认。

KDE Wayland 的 Portal 会话通过已认证的 KWin 查询第 5 版修饰键状态接口。KWin 明确报告 `pressed` 时，`emergency.takeover.complete` 返回 `RESOURCE_DENIED`。修饰键的锁定或粘滞状态另行识别。缺少该接口，或无法证明同一时刻所有键鼠都已松开且在途释放已结束时，返回 `CAPABILITY_NOT_IMPLEMENTED`。确认、急停代次或快捷键已失效时，请求可能在读取键鼠状态前返回 `RESOURCE_DENIED`。进入原生核验后，原会话或桌面连接失效时返回 `SESSION_UNAVAILABLE`。锁定、不确定租约和输入段回执保留。

Linux X11 上，`emergency.takeover.complete` 读取当前显示的逻辑键盘和鼠标按钮状态。发现按键或按钮按下时返回 `RESOURCE_DENIED`。键盘与按钮分别取样，两次读数都为空也无法证明它们曾同时松开，或先前提交的释放均已生效。此时返回 `CAPABILITY_NOT_IMPLEMENTED`，保留锁定、原租约和输入段回执。已确认清理成功的普通租约仍按 `emergency.rearm` 解除。

macOS 上，`emergency.takeover.complete` 在活动控制台会话中查询 Quartz 键鼠状态。缺少输入监控授权或观察到按住输入时，返回 `RESOURCE_DENIED` 并说明原因。原生核验期间会话失效时，返回 `SESSION_UNAVAILABLE`。全部查询都读到松开时，仍无法证明所有键鼠曾同时松开且较早的释放已结束，返回 `CAPABILITY_NOT_IMPLEMENTED`。急停代次、原租约和输入段回执继续保留。

Windows 共享桌面上，Agent 观察到键或鼠标按钮仍按住时返回 `RESOURCE_DENIED`。逐键均读到松开时，由于没有同一时刻的全桌面键鼠状态证明，`emergency.takeover.complete` 返回 `CAPABILITY_NOT_IMPLEMENTED`。不确定租约、锁定代次和原输入段回执继续保留。

可信本地宿主在核对窗口、稳定客户端和用户确认后签发登记声明。它通过认证的 Agent 连接取得一次性挑战，在 30 秒内用 `agent.confirmation.register` 提交签名声明。Agent 将确认能力绑定到当前连接、工作空间、Agent epoch、窗口、稳定客户端、急停代次及指定用途。`confirmationGrant` 有效期为 30 秒。兑换时可信本地宿主重新核对发起窗口和客户端，并签发包含同一确认能力及本次请求标识的 `localProof`。Agent 同时检查认证连接、签名和已登记绑定。参见 [Agent Schema](../../contracts/agent.schema.json)、[登记声明](../../examples/control/agent-emergency-confirmation.json)和[接管完成请求](../../examples/control/agent-emergency-takeover-complete.json)。

Agent 在解除生效前判定请求已超时时返回 `DEADLINE_EXCEEDED`，保留锁定状态及尚有效的确认。再次锁定或 Agent 重启后需要取得新确认。解除后可申请新租约，原有输入段和运行的恢复规则见[执行设计](../design/execution.md)。

在 macOS 上，嵌入式宿主和获启动授权的独立窗口宿主将原 AppKit 前台主窗口与当前认证连接绑定。独立 Engine 核对启动授权、客户端版本和窗口标识，向原宿主请求本地确认。宿主在系统认证提示中指明待解除的急停代次。只有本次本地认证成功，且原窗口、登录会话、稳定客户端、Agent 连接、代次和清理条件仍有效时，才可登记和兑换 `emergency.rearm`。取消、超时或窗口失效后，迟到的认证答复不能用于下一次确认。认证数据由系统处理，Agent 收到原有登录连接上的两次签名声明。兑换提交时若失去回执，宿主收到 `EFFECT_UNCERTAIN`，须先向原 Agent 查询急停状态和代次。仍须人工接管的租约继续锁定。

在 Windows 上，嵌入 Engine 的受信宿主和通过工作空间控制连接接入独立 Engine 的指定窗口宿主，都在自己的原生窗口显示待解除的急停代次。跨进程时，Engine 核对启动授权和稳定客户端版本，向同一宿主发起窗口核验。用户确认后，Engine 在原 Agent 认证连接上登记并兑换 `emergency.rearm` 确认。兑换提交前，窗口、稳定客户端、连接或代次失效，或用户取消，急停保持锁定。提交后若失去回执，宿主返回 `EFFECT_UNCERTAIN`，应先读取 `emergency.status` 核对实际状态和代次。需要人工接管的租约继续保持锁定。宿主接入方式见[Engine 开发](../development/engine.md#desktop-agent-连接基础)。

## 暂停与继续协议

Agent 从 `lease.acquire` 读取本次租约的[接管策略](../development/engine.md#运行接管策略)。测试后端用独立的计数器表示普通操作，不记录键值或指针位置。租约开始时记录当前计数。`pause` 在输入事件边界和段间检查新的操作，沿用原暂停、检查点和清理流程。`ignore` 仅忽略普通操作，不改变显式暂停、目标核验、停止或急停。原生后端尚未提供普通操作信号。

继续时以本次恢复开始前的计数为准，暂停期间的操作不会再次触发暂停。继续执行原段的最后一个事件时，若普通操作触发暂停且该事件已确认发送，检查点保留原段游标，`nextEventIndex` 等于 `eventCount`。再次继续只完成该段的回执，不重复执行末尾事件。

检查点、租约快照与继续计划结构见 [execution-control.schema.json](../../contracts/execution-control.schema.json)。`lease.pause` 是正常控制路径，不能通过 lease.release 再申请租约代替；释放会使实时游标失效。Agent 在可确认的原生事件边界冻结源游标和剩余主动等待，再释放实际登记输入。单个 Unicode 标量的原生批次不拆分；系统调用部分接受、精确位置不明时进入 uncertain，不创建推测检查点。

原生释放进行中，lease.status 返回 pausing 和 pending。清理成功或无须清理时进入 paused 并提供有效的 pauseSnapshot，清理失败时进入 uncertain。检查点的 leaseId、generation、agentEpoch 与租约一致，nextEventIndex 不超过 eventCount；heldInputs 是暂停清理前集合，实际释放结果另计。inputTargetToken 由 Agent 独立保存最后实际输入目标，不依赖 cursor 是否存在；显式 down 节点成功后保留租约持有集合，不能因段完成而误清理，停止或运行退出仍释放。segment.status 的 paused 及 pauseId 只表达当前仍存活的暂停，不把整段标为 sent。段结束且完成清理后才按原有收据规则报告完成。

Engine 把实时检查点与运行控制版本绑定。无恢复输入和指针需求时可在同一 Agent 内直接继续；需要恢复时只接受可信 Host 签发、当前计划绑定的一次性 confirmationGrant。resumePlanHash 必须等于 Engine 审阅计划摘要，Agent 核对 pauseId、epoch、generation、目标与拓扑、持有集合、restoreTargetToken 及恢复指针目的地。确认交互期间允许 Studio 处于前台，确认后的目标激活只针对 restoreTargetToken，且必须等于检查点 inputTargetToken 并属于已固定目标集合；cursor=null 的跨节点持有使用同一规则，实际前台核对成功后才恢复；物理输入冲突不能通过激活目标绕过。确认后发送的指针与按住事件独立记账，不推进源事件游标。

暂停租约续期时，Agent 将返回的 `expiresInMs` 限制在全部原目标中最早到期的授权内。该目标授权剩余不足一毫秒时返回 `TARGET_LOST`。登记本地确认时再次核对原租约、暂停期限和所有目标的剩余时间。后续续租不能延长原确认的有效期。

原租约拥有者会话可用相同的 `resumeAttemptId` 和参数查询原结果。同标识异参拒绝。部分恢复失败时释放本次已登记输入，实际效果无法确认时进入 uncertain。新尝试不得重发源事件。

租约仍有效时，恢复中确认授权到期返回 `RESOURCE_DENIED`，本次探测取消返回 `SESSION_UNAVAILABLE`，超出请求时限返回 `DEADLINE_EXCEEDED`。若已重新按下输入，回滚释放成功后恢复原暂停检查点，释放失败则进入 uncertain。首次确认提交恢复指针或按下事件时消耗确认授权。即使后续回滚成功，新尝试也须取得新的确认授权。状态轮询不延长暂停或计划时限，Engine 失联、停止、急停和会话撤销可以打断恢复事务，提交前再次检查代次。

同一个 Agent 仍存活、检查点未到期且授权事实未变才可正常继续。重启、失去精确游标或旧 epoch 的检查点不接受恢复，持久日志只供核对。拖拽暂停的释放已真实发生，后续重新按下构成新的输入，目标应用是否延续同一业务手势需要流程后置检查。

## 跨平台协议能力

platform-capabilities-v1 增加 desktop.capabilities，结果由 [platform.schema.json](../../contracts/platform.schema.json) 定义。display-coordinates-v1 增加屏内像素拓扑、display 模式与带显示身份的位置；Trajectory 1.1 使用同一结构。Engine 的 system.capabilities.desktop 转发该有界能力摘要，实际目标授权仍在 Agent 核对。

双方握手取得共同能力后才使用新联合分支；不支持的格式返回 SCHEMA_UNSUPPORTED。源输入单位、坐标变换、平台权限与中断规则见[跨平台架构](../architecture/platforms.md)。desktop.capabilities 是 Agent 本机方法，MCP 只通过现有系统能力资源读取摘要。
