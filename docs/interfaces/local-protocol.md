# 本机协议与命令

## 连接与握手

协议基线为 1.0，扩展通过共同能力协商。Windows 使用有显式 DACL 的命名管道；macOS/Linux 使用私有运行目录中的 Unix domain socket 和本机对端身份检查；均限制登录会话并验证客户端和服务端的实际身份。端点名称和消息中的 session 字段都不能单独授权。

握手交换 protocolVersion、componentVersion、instanceEpoch、schemaDigest、capabilities 和 limits。主版本不同拒绝执行，次版本取共同能力；新的必需字段或改变既有含义需要主版本变化。

Engine、Agent 与 Tauri Host 分别验证自己的调用边界。Engine 授予的工作空间权限不能自动换取 Agent 的桌面租约。

连接层使用相同的长度前缀，先完成挑战、认证与就绪确认，再接收业务消息信封。认证前拒绝所有服务方法；连接层包不混入 message.schema.json 的 request/response/event 分发。

| 连接层资料 | 验证规则 |
|---|---|
| protocolVersion、componentVersion | 协商协议与组件版本，不凭客户端自述代替二进制核验 |
| instanceEpoch | 来自实际对端进程，变化后废止旧连接状态 |
| schemaDigest | 固定公共契约集合的 SHA-256；Engine 控制连接要求摘要相同 |
| capabilities、limits | 功能和容量上限；不能解释为已授予对象权限 |
| 双方随机挑战 | 本次连接生成并绑定完整应答，拒绝旧应答重放 |
| 连接票据与身份恢复凭据 | 来自受保护启动/审批通道，绑定接收进程、用户、工作空间、用途、期限及稳定客户端身份 |
| 就绪确认 | 由服务端分配本次 session；认证和必要对象检查完成前不公布业务就绪 |

连接层字段白名单、长度和深度沿用控制帧上限；未知认证内容、无效挑战或超期票据直接关闭连接。挑战和票据不进入普通日志。票据必须已在接收方登记并核对本次对端；仅原样回显随机挑战不能通过认证。服务端把经核验的身份与权限保存在连接上下文，不接受 request 中的角色覆盖。

稳定客户端身份与一次性连接票据分开：重新连接要取得新的会话并重新检查权限，原请求归属只有在身份恢复凭据有效时才延续。具体签发、能力消费、撤销与退出规则见[组件生命周期](../architecture/lifecycle.md)。

Engine 控制连接的包结构、HMAC 应答、授权登记与恢复规则见[连接认证](connection.md)。

## 字节帧

控制帧为 4 字节小端无符号长度，再跟随该长度的 UTF-8 JSON，最大 1MiB。接收端在解析前限制长度，JSON 解析深度最多 64 层，拒绝重复键、非有限数和不合法 UTF-8，支持分片和多帧连续读取；中途 EOF 作为传输失败，不解析半份对象。

请求参数、响应结果、错误详情、事件载荷及结果查询使用通用 JSON 定义；对象字段数、数组成员数和文本字符数由对应字段的 Schema 校验，字节预算按完整消息和方法参数、结果分别执行。流程 resources 最多 10,000 项；帧预算内的资源数量超限由 workflow.validate 返回 /resources 字段诊断。Value 数据的对象和数组限额适用于表达式、变量等值字段，其他结构使用各自契约。

控制、事件和资源连接独立。二进制资源经受控句柄、范围和摘要读取，单块上限 4MiB；不把任意路径交给 WebView。单个内容对象最多 32MiB，控制信封单独受 1MiB 限制；较大模型按[内容传输](content-transfer.md)分块，命令字段不占用模型额度。

Engine 消息结构见 [message.schema.json](../../contracts/message.schema.json)，请求的方法与参数同时受 [service.schema.json](../../contracts/service.schema.json) 约束。成功响应按原请求方法的 result 校验；响应本身不携带可重新选择方法的字段。动作负载再按对应参数 Schema 校验。

## 请求和返回

```json
{
  "protocolVersion": "1.0",
  "kind": "request",
  "id": "request-demo-1",
  "session": "session-demo",
  "method": "workflow.validate",
  "workspace": "workspace-demo",
  "deadlineMs": 5000,
  "params": {"workflowId": "workflow-demo", "revision": "revision-demo"}
}
```

请求 deadlineMs 是接收端从准入开始计算的相对预算，不依赖客户端墙钟一致；覆盖处理、结果校验和完整响应编码，超时返回 DEADLINE_EXCEEDED。完整响应超过 1MiB 时返回 LIMIT_EXCEEDED 错误信封。返回响应分为 ok=true 的 result 和 ok=false 的 error；长作业先返回 operationId，运行先返回 runId 和 accepted 状态。

## 应用命令

| 方法 | 参数要点 | 结果 |
|---|---|---|
| workspace.open | 原生选择器授予的目录能力 | 工作空间身份、格式和权限 |
| workspace.catalog | kind、nameContains、states、order、cursor、pageSize | 固定查询中的授权对象与下一游标 |
| query.read / query.close | 集合、类型、筛选、排序、游标、每页数量 / snapshotId 或 collectionId | 类型化分页结果 / 快照或诊断集合释放 |
| workspace.backup | 已打开工作空间中一次有效的 outputGrant | 可取消备份作业的受理回执 |
| workspace.restore | 启动器的 `sourceGrant` 和 `destinationGrant` | 可取消恢复作业的受理回执 |
| workflow.read | workflowId、revision | 定义、依赖映射和摘要 |
| workflow.validate | 定义对象或固定版本；格式非法的定义进入诊断流程 | 字段/图/资源诊断 |
| workflow.save | draftVersion、baseRevision、定义 | 已提交版本和确认代次 |
| workflow.export | workflowId、revision、outputGrant | 导出作业和包清单 |
| run.start | revision、参数、目标绑定、预算 | runId、接收状态 |
| run.pause/resume/stop | runId、expectedControlVersion。可信本地继续可带 resumePlanId 和 confirmationGrant | 目标状态请求及控制回执 |
| run.resume.prepare/discard | runId、expectedControlVersion。取消时带 planId | 本地会话的[继续计划与取消结果](../development/execution-core.md#原租约暂停与继续) |
| run.snapshot | runId | 状态、继续条件、调用树、游标和事件序号 |
| debug.step | runId、frameId、控制版本 | 一步完成或具体失败 |
| record.start/pause/resume/finish | 目标、配置、录制身份 | 录制状态或轨迹资产 |
| desktop.topology | 可信本地会话传入空对象 `{}` | [显示拓扑](#本地显示拓扑) |
| target.select | 可信本地会话提供 `selectionGrant` | [目标令牌、类型、显示名称、有效期及适用的显示拓扑](#本地目标选择) |
| capture.create | 目标令牌、区域 | 帧资源 |
| vision.match/observe | 资产/连接、帧/目标、参数 | 可取消作业 |
| asset.read/import | 对象身份、范围或导入能力 | 资源或作业 |
| asset.references / asset.delete | 查询范围及游标 / 资产标识及预期头版本 | [引用分页或删除回执](#资产删除设置与接入管理) |
| settings.read/update | 类型化作用域、预期版本、set/reset 批次 | 配置快照与逐键生效范围 |
| operation.get/cancel | operationId | 已知状态、取消结果 |
| request.status | 原请求 ID | 原准入和操作结果 |
| connection.configure/test | 连接、端点、模型、密钥模式或连接身份 | 配置状态或可达性 |
| input.submit | intentId、targetToken、operation、可选轨迹版本映射 | [窗口输入](../development/engine.md#单次窗口输入)或[合成桌面和单屏定点点击](../development/engine.md#合成桌面和单屏定点点击)的作业接收回执 |
| event.subscribe/read/unsubscribe | 运行、游标、epoch 或订阅身份 | 一致快照、补拉事件或关闭结果 |
| emergency.stop | 空参数 | 急停锁定状态、代次和当前清理结果 |
| emergency.status | 空参数 | 当前急停状态、代次、清理结果与人工接管标志 |
| emergency.rearm / emergency.takeover.complete | 预期代次、本地确认能力及宿主签名 | 就绪状态和代次 |

`workflow.read` 通过会话、工作空间及所选流程的读取授权后，按流程与版本标识的组合查找版本记录；组合查无匹配时，在同一事务内核对所选流程的登记记录。所选流程标识查无对应记录时，返回 `RESOURCE_NOT_FOUND`、`retry=never`，消息为“指定流程标识不对应当前工作空间的流程记录。”；流程记录存在但所选版本标识在该流程的版本记录中查无匹配时，错误码和重试条件相同，消息为“指定版本标识不对应此流程的版本记录。”。成功读取固定版本的定义和依赖保持原义。

`workspace=bootstrap` 用于两类本地启动器连接。打开连接只接受 `workspace.open`。恢复连接只接受 `workspace.restore` 以及本客户端恢复作业的 `operation.get`、`operation.cancel` 和 `request.status`。工作空间内的命令仍须匹配已认证的工作空间。目录游标绑定工作空间、筛选与目录快照，过期时重新查询，不把重复条目当作新对象。

`workspace.open` 要求可信本地宿主和 `workspace.manage`。启动器把选择器签发的单次目录能力绑定到当前连接，成功后返回工作空间身份、描述文件格式和当前业务权限。相同请求的重试读取原回执。目录授权不会随响应或工作空间连接转交。调用与关闭规则见[本地目录授权与工作空间打开](../development/workspace-coordination.md#本地目录授权与工作空间打开)。

`workspace.open` 需要启动 Engine 并实际打开数据库时，Engine 在完成目录和工作空间身份核对并取得写锁后检查数据库版本。已有格式 1～14 或高于 15 的库返回 `SCHEMA_UNSUPPORTED`（`retry=never`）；空格式 0 原子初始化为 15，已有数据库结构但标记为 0 则返回 `STORAGE_CORRUPT`（`retry=never`）。已发现运行中的 Engine 时，宿主经现有接入授权完成实例认证并申请工作空间打开回执。成功响应中的 `formatVersion` 仍为工作空间描述文件格式 1.0。

`workspace.restore` 需要具有 `workspace.manage` 的受信本地启动器。通过[两个独立的本地选择](../development/workspace-coordination.md#恢复作业与目录授权)提交备份来源和新目录，不能互换用途或用路径代替授权。受理时返回 `operationId`、`accepted=true` 和 `state=queued`。用 `operation.get` 查询状态。成功时 `result` 包含 `restoreId`、`backupId`、`workspaceId`、`formatVersion`、`manifestResource`、`manifestSha256`、`completedAt`、`integrity=verified` 和 `opened=false`。恢复仅写入新目录，不会覆盖或自动打开工作空间。

恢复作业只恢复清单的 `storageVersion` 与实际数据库版本均为 15 的完整备份。因[格式不符](../design/storage.md#完整备份格式)结束时，`operation.get` 返回 `state=failed`，`error.retry=never`，`error.code` 为 `SCHEMA_UNSUPPORTED` 或 `STORAGE_CORRUPT`。格式核对失败不发布工作空间描述文件。作业的初次受理回执保持原样；已生效的取消或连接关闭仍按原规则处理。

connection.configure 的 keyMode 为 keep、replace 或 none。replace 才接收 writeOnly 的 apiKey，keep 复用已有凭据，none 适用于无密钥的本地服务。服务端不得把密钥回写到结果、配置查询或诊断。connection.test 只返回连接及模型可用性。

`input.submit` 仅供已打开工作空间中具有 `desktop.input` 权限的本地客户端使用。`operation` 为一个输入节点，`on` 为空对象，不带 `store`，`operation.params.target` 固定为 `main`。用本次请求的 `targetToken` 绑定[已选择的目标](#本地目标选择)。窗口轨迹操作另需 `asset.read`，`trajectoryVersions` 只能有一项，键为 `operation.params.trajectory`，值为固定资产版本。其他动作不能绑定轨迹版本。

合成桌面和单屏只接受另行授权的 `pointer.click`。本地会话须协商 `display-coordinates-v1`。`position` 求值后必须为 `kind=point`、`space=displayPixels`，包含所选范围内的 `displayId` 和该屏的像素坐标 `x`、`y`。以屏幕左上角为原点，坐标非负且分别小于 `pixelSize.width` 和 `pixelSize.height`。不提供点位时不会使用当前指针位置。

Engine 以 `waitMs=0` 申请桌面租约，忙时返回 `DESKTOP_BUSY`。取得租约后返回 `accepted=true`、`operationId` 和 `state=running`。用 `operation.get` 查询最终结果，成功时包含 `intentId`、临时 `runId` 和段回执 `receipt`。作业收尾时释放按住的键和按钮。需要跨节点保持按住状态时，使用同一窗口的[输入流程](../development/engine.md#窗口输入流程)。

Agent 方法由 [Agent 契约](../../contracts/agent.schema.json)完整定义，覆盖平台能力、显示拓扑、租约、输入段、目标、截图、录制状态、资源与急停。公开客户端不直接调用 segment.submit；紧急停止入口只能撤销，不能扩大输入能力。Agent 参数与资源交接见[原生协议](desktop-agent.md)。

## 读取设置

可信本地会话在已打开的工作空间中调用 `settings.read`，须具备同名读取权限。缺少权限或会话不是本地会话时返回 `ACCESS_DENIED`。参数只接受 `scope`，平台由 Engine 确定。

| `scope` | `values` 合并顺序 | `version` | `baseVersion` |
|---|---|---|---|
| `user` | 平台默认值、用户覆盖 | 用户版本 | `null` |
| `workspace` | 平台默认值、用户覆盖、工作空间覆盖 | 工作空间版本 | 所依据的用户版本 |

`overrides` 仅列出本层显式设置。`sources` 给出每个有效值的来源，即 `default`、`user` 或 `workspace`。`pending` 中的 `agent.previewHz` 等待 Agent 重启，`savedVersion` 对应用户层版本。

协商 `platform-settings-v1` 后，快照的 `platform` 为 `windows`、`macos` 或 `linux`。未协商时，Windows 快照兼容省略 `platform` 的旧格式，macOS 和 Linux 快照返回 `SCHEMA_UNSUPPORTED`。写入结果和原请求查询也按当前连接的协商能力返回快照。未能协商出可用快照的新写入不会提交。见[读取示例](../development/engine.md#读取设置)。

## 写入工作空间运行设置

`settings.update` 只接受可信本地会话，要求 `settings.write` 权限。此权限与 `settings.read` 分开授予。读取当前配置需要读取权限，提交修改和核对原写入回执需要写入权限。

将 `scope` 设为 `workspace`，用所读快照的 `version` 和 `baseVersion` 分别填写 `expectedVersion` 和 `expectedBaseVersion`。重启后临时修改失效时，工作空间版本可能向前跳。客户端应重新读取快照，不能根据旧回执推算当前版本。`updates` 至少包含一个操作，每个键只能出现一次。`set` 带 `value`，`reset` 删除覆盖并恢复继承。

- `runtime.maxQueuedRuns` 取 0～128 的整数。默认允许 16 个运行排队，下调不取消已接收的运行。
- `runtime.interruptPolicy` 取 `pause` 或 `ignore`，默认为 `pause`。已准备的计划和已接收的运行保留原策略。

批次整体提交或整体拒绝。参数无效返回 `INVALID_ARGUMENT`。契约允许但服务尚未接入的用户层修改或其他设置键返回 `METHOD_UNAVAILABLE`。请求的任一版本与当前快照不匹配时返回 `SETTINGS_CONFLICT`，可用错误详情中的 `currentVersion` 和 `currentBaseVersion` 核对。若 Engine 检测到数据库中的设置已由其他实例修改，需重新打开工作空间后再核对。

成功结果包含 `snapshot`、按请求顺序排列的 `changes` 和汇总 `activation`。每个键的 `set` 或 `reset` 同时核对内存覆盖和已保存的覆盖，任一侧有变化即为 `changed=true`。只要有一项变化，整批工作空间版本增加 1，汇总为 `nextRun`。全部未变时版本保持不变，汇总为 `immediate`。见[批量写入示例](../development/engine.md#保存工作空间运行设置)和[配置规则](../operations/configuration.md#读取重置与整批提交)。

应答丢失时，原客户端可在相同工作空间通过 `request.status` 核对原请求。已提交的请求返回 `state=finished`、`operationId=null` 和原结果。重连或重启后仍核对本地身份、写权限和授权代次。[同键同参重试](#幂等与外部效果)返回原回执，不再次修改设置。改用其他参数返回 `REQUEST_CONFLICT`。回执中的完整快照保留提交时继承的用户值，随[工作空间备份](../design/storage.md#完整备份格式)保存，仅供核对。

## 本地显示拓扑

`desktop.topology` 只接受空对象 `{}`。非本地会话调用返回 `ACCESS_DENIED`，MCP 不公开该方法。成功时 `result` 直接包含拓扑版本 `version`、坐标空间 `coordinateSpace` 和显示区域列表 `displays`。按坐标空间读取其余字段。

- `desktopPhysicalPixels` 使用全局物理像素。桌面范围见 `virtualBounds`，各显示区域的范围见 `bounds`，原点可以为负。旧客户端仍可读取这种格式。
- `displayLocalPixels` 使用屏内像素。`nativeSpace` 标明后端原生坐标空间，`coverage` 区分全部区域（`all`）与已选区域（`selected`）。每个区域提供 `pixelSize`，缺少布局或变换时对应的 `layoutBounds` 或 `pixelToNative` 为 `null`。若客户端未协商 `display-coordinates-v1`，Engine 返回 `SCHEMA_UNSUPPORTED`。

Agent 未连接时返回 `SESSION_UNAVAILABLE`。Agent 报告没有活动显示区域（`NO_ACTIVE_DISPLAYS`）或后端尚未实现枚举（`CAPABILITY_NOT_IMPLEMENTED`）时，Engine 保留原错误码。参见[查询示例](../development/engine.md#读取显示拓扑)。

## 本地目标选择

在已打开的工作空间中，可信本地会话用一次性 `selectionGrant` 调用 `target.select`。Engine 在请求的剩余期限内调用 Agent 的 `target.bind`。Agent 连接不可用时返回 `SESSION_UNAVAILABLE`。兑换成功后，Engine 返回 `targetToken`、`displayName`、`kind` 和 UTC 时间 `expiresAt`。非本地会话调用返回 `ACCESS_DENIED`。窗口标题、显示区域标识和原生句柄不能替代选择授权。

| `kind` | 选择范围和当前用途 |
|---|---|
| `window` | 窗口。可在[窗口输入流程](../development/engine.md#窗口输入流程)或单次输入中提供令牌，执行时另查 `desktop.input` 权限。 |
| `desktop` | 全部显示屏。结果中的 `topology` 包含整个桌面，屏内像素格式的 `coverage` 为 `all`。 |
| `display` | 单个显示区域。结果中的 `topology` 只包含所选区域，屏内像素格式的 `coverage` 为 `selected`。 |

选择无需 `desktop.input`。[合成桌面和单屏](../development/engine.md#选择桌面或单屏)的只读选择令牌不能用于输入。定点点击需要 Agent 另行登记的授权，不能借此启动窗口流程、回放轨迹、截图或录制。登记后显示拓扑变化会使原选择授权失效，收到 `DISPLAY_TOPOLOGY_CHANGED` 后应重新选择。单屏绑定未提供拓扑或选择 `region` 时返回 `METHOD_UNAVAILABLE`。

结果中的 `topology` 固定为选择时的范围和版本。获取当前布局请另调 `desktop.topology`。首次选择、同键重读和 `request.status` 返回屏内像素前，均要求当前连接已协商 `display-coordinates-v1`。缺少该能力时返回 `SCHEMA_UNSUPPORTED`。首次选择因此被拒后，需要重新取得选择授权。重读被拒不改变已经成功的选择。

Engine 将目标绑定到工作空间、稳定客户端身份、授权代次和本地权限范围，并记录 Agent 实例与认证连接。同一客户端重新建立本地业务连接后可继续使用尚有效的绑定。调用方在 `run.prepare` 和 `run.start` 的 `targets` 中按槽名提供窗口令牌。令牌未知、归属或类型不符返回 `RESOURCE_DENIED`。已登记的绑定失效返回 `TARGET_LOST`，应重新选择。准备计划和租约续期都不会延长[目标授权的有效期](../architecture/lifecycle.md#本地能力的签发与消费)。

## 幂等与外部效果

去重键为工作空间、经认证的稳定客户端身份和请求 ID。消息 session 只绑定本次连接。客户端重连可查询原请求；同键异参返回 REQUEST_CONFLICT。

请求摘要覆盖 method 与经过确定性契约默认值及归一化处理的 params，采用 RFC 8785 JSON Canonicalization Scheme 的 UTF-8 结果计算 SHA-256；相同请求 ID 改变方法或规范参数均为 REQUEST_CONFLICT。环境配置在首次准入时固定，查询原请求不按当前配置重算；跨语言共用编码与摘要样例。修改命令保存请求摘要与接收结果，保留至少 24 小时；活动运行的记录保留到运行和未决效果结束。容量不足时拒绝新修改，不提前删除未决去重记录。

读取可有限重试。写入响应丢失时使用 request.status。workflow.save 查询返回 notReceived 时，客户端可沿用原请求 ID 与完全相同的参数恢复一次提交，按同键幂等结果处理；恢复失败保留具体原因，响应继续丢失时保持原身份。notReceived 本身不证明原提交已取消，不得创建新 ID 自动重做输入。Agent 收据记录原生输入提交状态，目标应用的结果由配置的后置检查确定。

`input.submit` 用 `intentId` 标识一次输入意图。原请求已登记时，同键同参读取原接收结果或拒绝错误。登记新请求时，若同一客户端在当前工作空间已用过该 `intentId`，则返回 `REQUEST_CONFLICT`。嵌入式宿主在工作空间事务和请求预算外调用。查询原请求、读取和取消作业都要求原客户端身份、原授权版本及相应的本地输入与轨迹权限。

`request.status` 的 `state` 反映当前进展，`result` 保留原请求回执。已登记但准入未核实时返回 `state=uncertain` 和 `result=null`，同键重试返回 `EFFECT_UNCERTAIN`。已登记的明确拒绝可查到 `accepted=false`、`code` 和 `retry`。接收后即使作业已经结束或效果未核实，原接收回执仍保持不变。`request.status` 可返回 `accepted`、`finished` 或 `uncertain`，实际输入结果以 `operation.get` 为准。用独立的请求 ID 调用 `operation.cancel`，只能请求停止后续输入。取消、断线或到期后按 `operationId` [核对原段与释放结果](../design/persistence-transactions.md#单次输入作业)，不重新派发。

`emergency.stop` 要求 `desktop.stop` 权限。Engine 独立提交请求登记后才向原 Agent 派发，嵌入式宿主须在工作空间事务和请求预算外调用。原客户端在原版本授权仍有效时可通过 `request.status` 查询。已完成时返回原急停回执，明确拒绝时返回 `accepted=false`、`code` 和 `retry`。结果未核实或回执丢失时，查询返回 `state=uncertain` 和 `result=null`，同键重试返回 `EFFECT_UNCERTAIN`。同键重试不会再次派发。当前桌面是否仍锁定、是否需要人工接管，另用 `emergency.status` 查询。

`target.select` 在兑换前独立提交请求登记。嵌入式宿主须在工作空间事务和请求预算外调用，避免外层回滚后仍保留已兑换的绑定。原授权的本地客户端可用 `request.status` 查询。结果未核实时（包括目标绑定回包丢失、截断或未通过校验），`state=uncertain`，`result=null`，同键重试返回 `EFFECT_UNCERTAIN`。Agent 明确拒绝，或 Engine 已确定无法发放目标并登记结果后，查询可读到 `accepted=false`、`code` 和 `retry`。同键重读原拒绝。

写入选择结果遇到数据库占用时，Engine 沿用原请求期限，等待期间复核原 Agent、连接和目标有效期。结果已经提交而应答超时时，可通过原请求查询。成功绑定只在内存中保留目标令牌和所选拓扑，回执记录接受状态。同键重读和 `request.status` 在交付前再次核对原连接和有效期。绑定失效或 Engine 重启后查询已成功的选择返回 `TARGET_LOST`。重试不会再次兑换。

已接收的 `run.start` 在原授权与流程权限仍有效时，同键同参重试返回原 `runId` 和接收状态，即使原目标或 `planId` 已失效，或运行队列已满。省略 `interruptPolicy` 的重试沿用原运行快照中的[接管策略](../development/engine.md#运行接管策略)，显式改变策略返回 `REQUEST_CONFLICT`。

新请求重新检查目标、计划和[运行排队上限](../development/engine.md#运行排队上限)。因容量已满而被拒绝时返回 `LIMIT_EXCEEDED`。原接收回执不表示输入已送达，当前运行及其效果通过 `run.snapshot` 和 `runEffects` 查询。中断后重新接入原 Agent 时，Engine 会在后台[核对原输入段](../development/execution-core.md#输入段与回执)。客户端可取新快照查看核定结果。旧集合、控制版本、运行终态和事件序号保持不变。

向原租约派发 `run.pause` 或 `run.resume` 之前，Engine 先占用该客户端的请求 ID。登记后尚未核准结果时，`request.status` 返回 `uncertain`，`result` 为 `null`。同键重试只能读取结果，不能再次派发。原生明确拒绝时，已完成回执包含 `accepted=false`、错误码 `code` 和重试条件 `retry`。即使调用方在核实拒绝后超时，同键重试仍返回原拒绝。成功时返回已经提交的运行状态和控制版本。在途继续被再次暂停时，两个成功回执可同时指向同一新版本的 `paused`。两条原生命令均已发出后，任一调用方仍可能等候超时。另一份回包能单独核实同一尝试的新暂停点且没有矛盾信息时，超时的调用方可通过 `request.status` 读取最终结果。详见[原租约暂停与继续](../development/execution-core.md#原租约暂停与继续)。

`run.resume.prepare` 和 `run.resume.discard` 也按请求去重。只有原本地会话能复用这些回执。计划有效时，查询准备回执返回原计划。计划已取消、已消耗或过期时，查询仅返回 `planId` 和当前 `state`。取消请求重试返回第一次取消的结果。

## 事件与恢复

事件信封 kind 固定为 event，事件类型字段为 event；其余字段包含 streamId、instanceEpoch、seq、occurredAt、payload。occurredAt 使用 YYYY-MM-DDTHH:mm:ssZ，校验真实日历日期。seq 为十进制字符串，每个流严格递增，运行、录制等流各有独立序号空间。

event.subscribe 返回订阅身份、epoch 和序号 S 的一致运行快照，并在事件连接缓冲 S 后事件；event.read 按运行和 afterSeq 补拉，resyncRequired=true 时重新订阅。event.unsubscribe 关闭对应连接资源。订阅返回后，客户端先应用快照再处理增量。重复序号丢弃，缺口补拉；超出保留窗口或 epoch 改变时重新取快照。过滤不同运行不共用一个连续序号空间。

当前持久运行事件从序号 1 连续登记。公共 `event.read` 沿用原授权和查询事务，在本次取页中识别非正整数序号、超过已登记末序号、与预期下一序号不连续，以及实际读取数量少于 `limit` 且查询自然耗尽时的末序号前缺项，分别返回 `STORAGE_CORRUPT`（`retry=never`）和对应诊断。达到条数上限或帧字节预算的页面沿用原续读方式。实例代次不符和游标超前沿用原重新同步判据；已登记末序号处的正常空增量保持有效。检查范围为本页实际读取的记录与自然尾部。

关键状态与事件在同一数据库事务内提交。预览帧和普通进度可合并；客户端缓冲上限 8MiB 或 5,000 条，落后时转快照，不阻塞 Agent 急停。

关闭页面注销订阅。请求和回复同时检查文档、窗口和连接代次，迟到回复不能更新另一个任务。

## 错误与兼容

错误包含 code、message、retry、details；retry 为 never、sameRequest 或 afterQuery。字段位置 fieldPath 使用完整 RFC 6901 JSON Pointer，空字符串表示文档根，/ 表示名称为空的属性；对象键中的 ~ 和 / 分别编码为 ~0 和 ~1。消费端保留原路径并按 ~1、~0 的顺序解码，定位时根据实际容器区分对象键和数组下标。可可靠归属节点时附 nodeId；用户界面显示对应名称与处理入口，堆栈只进入诊断。

核心错误码：INVALID_ARGUMENT、SCHEMA_UNSUPPORTED、REVISION_CONFLICT、REQUEST_CONFLICT、RESOURCE_DENIED、TARGET_LOST、DESKTOP_BUSY、LEASE_EXPIRED、INPUT_RELEASE_FAILED、INPUT_TIMING_OVERRUN、EFFECT_UNCERTAIN、LIMIT_EXCEEDED、STORAGE_UNAVAILABLE、NAME_CONFLICT、CURSOR_EXPIRED、PROCESS_INTERRUPTED、CREDENTIAL_UNAVAILABLE、CANCELLED。

`workflow.save` 返回 `STORAGE_UNAVAILABLE`、`retry=afterQuery` 时，若能确认是存储空间不足、访问受限或数据库锁竞争，`message` 会说明相应原因。无法归因的存储故障沿用通用提示，期限或授权检查给出的拒绝保持原样。沿用原请求身份查询保存结果。

NAME_CONFLICT 指明当前名称占用；CURSOR_EXPIRED 要求以原筛选重新建立查询；PROCESS_INTERRUPTED 保留原作业与效果记录，不提示直接重放；CREDENTIAL_UNAVAILABLE 区分凭据已撤销或无法读取，不能以重输业务参数代替连接处理。

普通分页查询快照默认有效 5 分钟，每个 Engine 最多保留 32 个快照，实际登记的游标位置合计最多 100 万条，关闭或过期后释放；运行明细等更短期限及客户端限额见[分页查询](pagination.md)。游标绑定认证工作空间、查询条件与快照；到期或容量回收后返回 CURSOR_EXPIRED，不从游标猜测新分页位置。新查询取得新快照，结果更新时间不能被当成原快照的继续。

未知执行字段拒绝；extensions 中的命名空间内容可保留。新增非必需事件字段可忽略，未知事件类型触发能力协商或快照，不伪造成功状态。

## 模板、观察和接入方法

模板方法为 template.extract/candidates/names/commit/export/discard；观察方法为 observation.start/stop/session/query/read/export，参数与结果引用视觉对象 Schema。connection.read 返回无凭据的配置版本，可带 version 读取已保存历史。connection.configure 使用 expectedVersion 和 options；revokePreviousCredential 默认 false，keep 模式只允许 false。replace/none 显式撤销旧凭据时停止引用它的会话，历史记录继续关联原版本。

[从指定节点准备](../../examples/messages/run-prepare-node.json)时，`run.prepare` 检查可达步骤的前置值和目标。缺值时用 `query.read` 查看 `requirementsQuery` 与 `diagnosticsQuery`，补值后重新准备。`run.start` 的 `startNode`、`initialVariables`、`runVariables`、`planId` 和 `interruptPolicy` 按[流程设计](../design/workflow.md#指定节点启动)共同校验。旧运行身份不能作为初始调用上下文。[启动请求](../../examples/messages/run-start-node.json)须在原会话提交。即使没有要补的局部变量也要显式提供空的 `initialVariables`，详见[指定节点启动](../development/run-plans.md#指定节点启动)。

observation.start 的 detached 默认 false，是否脱离客户端与记录状态分开；会话快照保留该选择。记录的 checkedAt 标识本次周期，capturedAt 可空；busy 跳过没有采集帧，unchanged 跳过记录实际差异值，不复用模型文本。

非运行对象使用 stream.subscribe/read/unsubscribe，以 scope 与 objectId 取得快照；streamId 绑定实际对象和授权。运行事件继续使用 event.*。两者均遵循相同的 epoch、序号、缺口补拉和资源释放规则。

operation.get/cancel 的结果包含原作业 method。作业成功时 result 按[作业结果目录](../../contracts/operation-catalog.json)引用的结构验证；接收回执不能替代最终结果。模板保存或观察导出结果的资源仍需独立授权读取。

`workspace.backup` 仅供已打开工作空间中具有 `workspace.manage` 权限的本地会话使用。由[宿主选择目录](../development/workspace-coordination.md#备份目录授权与结果核定)，普通请求仅携带 `outputGrant`。接收结果包含 `operationId`、`accepted=true` 和 `state=queued`。通过 `operation.get` 查询当前快照，`operation.cancel` 请求取消。成功时 `result.manifestResource` 是相对备份目录的 `manifest.json`。失败、取消或未核定时读取 `error`。未完成目录不可当作备份使用。

备份和恢复的提交与取消分别使用独立的请求 ID。相同客户端、请求 ID、方法和参数返回原应答。同一客户端重连后仍须具备原版本授权。`request.status` 未找到原请求时返回 `notReceived`，已登记时返回原应答和作业编号，状态为 `accepted`、`finished` 或 `uncertain`。重连后查询作业快照可取得最新结果。已知进入发布阶段但未核实的作业只在[原目录核对](../development/engine.md#工作空间备份与恢复)通过后确认成功。

resource.read 接受授权资源身份、偏移与块长度，返回完整资源摘要和 Base64 块；读取完成或取消时通过 content.discard({resourceId}) 释放临时结果。content.discard 的 resourceId 与原 uploadId 分支互斥，旧上传释放请求保持有效。内容结构错误使用 INVALID_CONTENT 和 details.contentPath 定位上传 JSON，路径编码与 fieldPath 相同。bridge.* 为可信本地管理命令，不经 MCP 公开。system.capabilities 提供版本、平台、允许动作、有界容量和已协商的 desktop 平台能力摘要；各项状态、显示覆盖和原生坐标契约见[跨平台架构](../architecture/platforms.md)。

## 编辑草稿的持久化

可信本地宿主通过[文档会话](../development/engine.md#本地编辑草稿)调用 `draft.read`、`draft.write` 和 `draft.discard`。通用请求入口、MCP 和 CLI 不提供这些方法。正式 workflow.save 仍要求有效定义并创建不可变版本，不能替代非法源码的草稿保存。[草稿 Schema](../../contracts/draft.schema.json)约束独立数据格式。

| 方法 | 参数和结果 |
|---|---|
| draft.read | workflowId、editorId、cursor、pageSize；editorId=null 分页列出可恢复分支，指定 editorId 读取该分支；返回 items 和 nextCursor |
| draft.write | workflowId、editorId、expectedEditVersion、editVersion、baseRevision、source、lastValidModel、modelEditVersion；返回 Engine 确认的草稿快照 |
| draft.discard | workflowId、editorId、expectedEditVersion；返回是否已丢弃及实际代次，成功后保留墓碑并撤销该编辑会话的写能力 |

首次写入以 expectedEditVersion=null 创建分支，之后按已持久化代次执行 CAS；迟到写入不能覆盖较新版本。窗口与 editorId 的写权限单独核对，另一个窗口不能仅传入编辑身份取得写权限。丢弃后的迟到写入也不能重新创建旧分支。

source 保存本次源码原文；lastValidModel 保存其对应 source、definition 和 dependencies，首次尚无有效模型时可为 null，modelEditVersion 同时为 null。Engine 重新解析历史模型原文并核对定义与依赖闭包，不接受客户端自行声明 valid。modelEditVersion 不得大于 editVersion；当前原文有效时，模型代次与定义必须对应当前编辑代次；原文无效时仍原样保存，并保留最后有效模型。

小内容使用 inline 的 text 或 value。大内容通过 Host 原生受限内容通道先暂存，使用 resourceId、实际 UTF-8 字节长度和 SHA-256 的 contentRef 引用，绑定窗口、工作空间、用途、接收实例和期限。控制帧预算不因草稿较大而放宽；同次草稿写入的内容合计不超过 32MiB，控制字段单独计入控制帧；Engine 比较实际字节数和声明长度，禁止任意路径或外域 URL。

源码和模型引用在一个 CAS 事务中提交。快照返回 sourceResource、lastValidModelResource、editVersion、baseRevision、modelEditVersion、由 Engine 计算的 validationState、前 100 条 diagnostics、总数 diagnosticCount、必要的 diagnosticsResource 与 savedAt；diagnosticCount 超过 100 时必须提供完整诊断的私有 diagnosticsResource；未超过时可为 null。draft.read 按实际控制帧字节预算分页，items 不超过 pageSize，尚未输出的分支通过 nextCursor 继续读取。这些资源只供已授权本地草稿恢复，不因 asset.read、资源 URI 或 CLI resource read 获得读取权。

`draft.read` 构造本页分支快照时，已存诊断解析为非数组 JSON 值会返回 `STORAGE_CORRUPT`（`retry=never`），本次不交付快照、游标或资源句柄。空数组仍返回 `diagnosticCount=0` 和空的 `diagnostics`。

已准入的 draft.write 存储及收尾错误使用 `error.details.draftWrite`，结构见[草稿 Schema](../../contracts/draft.schema.json)。phase 是实际故障阶段，writeEvidence 区分未进入写事务、未到达提交步骤、到达提交步骤与提交正常返回；receiptCheck 记录实际原键读取结果，或请求准备、原写预算结束、读取期限等明确的停止边界；读取错误与原键不存在分别记录。failureNative、completionNative 和 receiptNative 分别记录实际取得的 errno 或 SQLite 完整数值，或实际无数值的原生异常类别，failurePhase、completionPhase 指明数值所属的写入和收尾阶段。原写入授权复核调用出现原生异常时单列 authorizationReviewStopped 及 reviewNative；独立读取交付前授权复核调用出现原生异常时，单列 authorizationReviewStopped 和本轮 nativeError，结束快照交付。独立读取的 message 说明其实际结果、停止原因和本轮原生错误；原回执读取由其他服务错误码终止时，分别记录 receiptServiceCode 或 serviceErrorCode 及该码。stopCause 单独记录实际期限、关闭、存储记录无效或结果预算终止。核对停止按实际文档关闭、会话关闭、Engine 关闭、主动撤权、授权回验拒绝、登记变化、调用者外层事务或预算阻止独立执行、期限等原因分别记录；后续读取的 nativeError 专属于该次读取。授权检查拒绝时不透露原写证据、回执或摘要。retry=never 不自动重复保存；verifyOriginal 仅表示已接受一个同原文档、独立预算的原键只读核对。普通低层调用在原合法预算内自己核对，不登记这种后续任务。[受信嵌入宿主的保存入口](../development/engine.md#本地编辑草稿)自动消费后续读取，回执是原快照，并非当前窗口新获得的资源句柄。

关闭窗口等待当前 draft.write 的确认代次。确认期间的新编辑按其独立编辑代次保留；失败保留原文和有效模型的导出入口。恢复时通过 draft.read 选定分支并读取私有资源，原文与模型分别恢复，不能把最后有效模型反写成用户尚未修正的源码。

## 组件和命令入口

业务方法在完成连接层认证后按 service Schema 派发。启动锁、选择审批和本地确认属于受信本地控制路径，不增设可供外部客户端任意调用的授权方法。参数能力由登记方验证，字符串格式通过不能替代授权。

图形工作台、Bridge 和[命令客户端](command-line.md)共用本机方法及请求去重。进程排空时保留停止、急停、必要收尾和原请求查询，停止接收新运行、新作业和设置写入。完整关闭与恢复顺序见[组件生命周期](../architecture/lifecycle.md)。

## 资产删除、设置与接入管理

| 方法 | 参数 | 成功结果与授权 |
|---|---|---|
| asset.references | `assetId` 与 `assetVersion` 二选一，可选 `cursor` 和 `pageSize`，缺省为 `null` 和 50 | 需要 `asset.read`。返回固定头版本、查询范围、快照与分页引用。查看使用者详情还需对应读取权限 |
| asset.delete | assetId、expectedCurrentVersion | deleted、removedVersionCount、contentCleanup=deferred；asset.read+asset.write，全部版本与强使用引用重查 |
| settings.read | scope | 类型化 snapshot；settings.read，可信本地 |
| settings.update | scope、expectedVersion、expectedBaseVersion 和 [set/reset 批次](#写入工作空间运行设置) | snapshot、逐键 changes 和 activation，需 settings.write 和可信本地会话 |
| bridge.read | 空对象 | 已保存/活动公开配置与版本、requiresRestart、state；workspace.manage，可信本地 |
| bridge.token.list | cursor、pageSize、states | 元数据 items、nextCursor、snapshotAt；workspace.manage，可信本地 |
| bridge.token.impact | tokenId、cursor、pageSize | 逐令牌计数、受限运行详情与分页快照；workspace.manage，可信本地 |

asset.references 的 assetId 分支查询全部版本；assetVersion 分支保持单版本含义，不得把当前版本的零引用解释为整个资产可删除。结果包含 assetId、currentVersion、versionCount、scope（asset/version）、assetVersion（asset范围为null）、snapshotId、snapshotAt、expiresAt、references、totalReferences、hiddenReferences、nextCursor。引用按 (ownerKind, ownerId, assetVersion) 去重计数并稳定排序；不可读取引用仅计入hiddenReferences。首请求在一致事务固定成员与头版本，后续cursor必须匹配同一分支/身份；五分钟到期返回CURSOR_EXPIRED，新查不续用旧计数。删除使用本页currentVersion作为expectedCurrentVersion，并在提交时重查，不把分页快照当作删除许可。

asset.delete 以逻辑 assetId 为整个删除单位，删除全部资产版本，不接收单个 assetVersion 作为目标。expectedCurrentVersion 必须等于提交时当前版本；任一版本被使用则整笔返回 ASSET_REFERENCED，不级联删除引用者。当前 Engine 覆盖流程版本、草稿、运行、调用帧、资产目录快照、有效读取资源、在途及未核定的单次轨迹输入、备份作业和在途备份。[资产接口示例](../development/assets.md#引用查询与删除)说明如何查看并释放占用。模板暂存与提交、活动观察基线、导出和恢复等引用由后续对应服务登记。判断基于逻辑版本关系，不以另一资产复用相同 blob 判定本资产仍被使用。可读取引用者分页返回名称和版本；不可读取引用只返回合计 hiddenReferences，不泄露其身份或内容。totalReferences 统计全部使用引用，空可见页不表示可删除。

头版本不匹配返回 `REVISION_CONFLICT`。删除事务复查引用和访问权，移除索引、版本关系与名称占用，并保存删除墓碑与请求回执。提交前新增的引用会使删除失败。提交成功后原标识不能重新登记，已删版本不能再被绑定。名称可供新资产使用。下次打开工作空间时按[全局引用](../design/storage.md)延迟回收无引用内容，回收不改变原删除回执。原客户端持有原授权版本和删除所需权限时，可以通过 `request.status` 查询原回执，或用相同请求 ID 和参数取得原结果。对已删对象发起新的引用查询或删除请求返回 `ASSET_NOT_FOUND`。

settings 使用[设置契约](../../contracts/settings.schema.json)及[配置规则](../operations/configuration.md)。整批 CAS 在外部资源准备后重新比较本层和合并基础版本；SETTINGS_CONFLICT 返回本层与基础实际版本，不返回秘密或静默改写客户端编辑。作用域不允许、重复键和跨键条件错误为 INVALID_ARGUMENT。所有字段错误指向具体键与对应业务名称。

本地接入管理读取及 TLS 脱敏见[MCP 管理设计](mcp.md)。bridge.configure 消费输入文件能力后返回公开配置快照，不把 certificateGrant/privateKeyGrant 回写。新增 ASSET_REFERENCED、ASSET_NOT_FOUND、SETTINGS_CONFLICT、UPDATE_SIGNATURE_INVALID、UPDATE_METADATA_EXPIRED、UPDATE_REPLAYED、UPDATE_REVOKED、UPDATE_TRUST_UNAVAILABLE 错误只表达各自具体失败；后四项由更新器使用，不通过 Engine 扩充可调用更新权限。

## 制作与检查扩展

workflow.revisions、connection.list、debug.variables.read 分别提供版本、连接和变量的固定分页，见[运行检查](../design/runtime-inspection.md)。connection.testDraft 创建本地临时测试作业，asset.edit.prepare/commit/discard 固定编辑来源并提交新资产版本，见[制作事务](../design/authoring-transactions.md)。content.begin/write/seal/discard 及workflow.save/modelRef、workflow.read/modelResource、快照数组资源见[内容传输](content-transfer.md)。完整控制信封仍受1MiB约束，不能通过内嵌大对象绕过。

## 全显示屏录制

`record.start` 要求预期的[显示拓扑](#本地显示拓扑)版本，`record.snapshot` 返回固定来源及当前录制状态。全部显示屏录制须由目标授权、显示覆盖及后端被动录制能力共同确认，不能由 `target.kind=desktop` 单独推定。`source` 随轨迹内容保存。接口结构见[录制 Schema](../../contracts/recording.schema.json)，状态和坐标规则见[全显示屏录制](../design/recording.md)。

## 集合查询

诊断、运行要求、调用帧、输入效果、命名项、匹配候选、批次资产和导入结果使用类型化集合入口。query.read 默认读取 50 项，最多 100 项；来源权限、条件、快照与页大小绑定游标。run.snapshot 的 frameCount/effectCount、framesQuery/effectsQuery 对应同一 dataVersion；调用输出通过变量查询读取。具体协议与错误见[分页查询](pagination.md)。

## 表达式编辑预览

expression.preview 属于可信本地编辑方法，沿用当前编辑会话的 workflow.read 权限。参数 value 使用公共 Value AST；context 只接收 inputs、vars、run、prev、calls、runtime 六个可选 JSON 根；expectedType 为 any、null、boolean、number、string、array 或 object，缺省 any。context 缺省空对象，缺少根或路径按同一求值器的缺失值规则处理，不补入真实运行变量。

Engine 使用流程运行的领域求值器，单次仅计算所传合成数据，不创建运行、持有租约、读工作空间对象或调用外部连接。成功返回 value；缺失路径、除零或类型不匹配返回 INVALID_ARGUMENT。details.expressionPath 是相对 value 的字段路径段数组，字符串表示对象键、整数表示数组下标，空数组表示 value 根；details.reason 分别为 PATH_MISSING、DIVISION_BY_ZERO 或 TYPE_MISMATCH。数值范围、AST 深度及运算节点超限返回 LIMIT_EXCEEDED，reason 分别为 NUMERIC_RANGE、AST_DEPTH、AST_NODES，并携带同样的位置字段。请求时间耗尽返回 DEADLINE_EXCEEDED。布尔字段使用 expectedType=boolean，不将数字、字符串或 null 转换为布尔值。

完整参数与成功结果各不超过 256KiB UTF-8，Schema 中以 x-maxUtf8Bytes 声明，由分发器统一执行。参数按补默认值前的 params、结果按包含 value 字段的完整 result 计数，均使用 RFC 8785 规范编码后的实际字节；超限返回 LIMIT_EXCEEDED。完整消息仍受 1MiB 控制信封限制；AST 使用共同的 256 运算节点、32 层嵌套上限，执行预算取 deadlineMs 与 1 秒的较小值。每客户端最多一个在途预览；新编辑取消旧等待，服务收拢原计算，前端按编辑代次丢弃迟到回复。超限直接返回具体错误，不裁剪值、抽样数组或返回部分运算结果。

计算错误详情见 [expressionErrorDetails](../../contracts/values.schema.json)；请求结构错误使用 INVALID_ARGUMENT 和 details.fieldPath 定位参数。客户端按 reason 处理计算错误，按 expressionPath 定位字段，message 用于显示具体原因。coalesce 只处理内部的缺失路径，不吞掉除零、类型或预算错误。

该方法与草稿共用本地编辑入口；MCP 的 workflow.validate、run.prepare 和 run.start 调用同一领域校验与执行逻辑。入口分工及处理器约束见[共享应用服务](../architecture/shared-services.md)。
