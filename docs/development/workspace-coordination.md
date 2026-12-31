# 工作空间发现与启动协调

`deskweave.coordination` 为本地宿主提供工作空间实例发现、并发启动、宿主委托、空闲退出和恢复到新目录的入口。每个工作空间由一个 Engine 持有写锁；宿主控制连接和业务连接分别登记，共用现有应用服务与原生身份核验。

## 目录与发现

`WorkspaceIdentity` 持有实际目录对象，记录文件系统身份和工作空间身份。空目录绑定实际目录对象，启动计划预分配工作空间身份；Engine 在持有写锁时创建并核对相同身份，失败重试沿用该身份。规范路径用于定位；大小写、符号链接及目录别名按实际对象归并。目录在打开过程中被替换时终止本次操作。

新建前先检查目录内容。原有启动锁或写锁可保留，其他普通文件会阻止新建。前一启动器正在初始化时，等待方在取得启动锁后重新核对工作空间。首次发布 `workspace.json` 只允许目标尚不存在，遇到并发发布时保留原文件。协调启动通过选定目录的句柄逐级建立子目录并打开数据库文件，SQLite 以 [`mode=rw`](https://www.sqlite.org/uri.html) 打开已绑定的文件。工作空间改名或数据库对象被替换时，本次打开失败。

启动锁位于工作空间的 `.engine-start.lock`，与 Engine 的 `.engine.lock` 分别管理启动竞争和数据库写入。锁文件持续保留；锁的占用由操作系统释放。不同工作空间分别竞争自己的启动锁。

发现记录按用户、系统会话及实际目录身份直接定位。记录包含协议版本、工作空间身份、Engine 进程身份、实例 epoch 和端点地址，使用有界编码和原子替换。宿主授权、恢复密钥及业务票据经受保护的继承通道或已认证控制连接交付。

读取记录后核对实际目录、进程创建标识、安装内容及双方认证结果。存活但尚未就绪的实例继续等待；进程已退出的记录在持有启动锁时回收。清理固定原记录的目录与实例身份。

## 可信启动与宿主授权

`StartupAuthority` 由可信本地启动器持有。它明确登记宿主进程、安装策略、权限上限、到期时间及委托能力，生成 `StartupPlan` 和对应的 `HostGrant`。完整启动计划属于工作空间启动管理权限，仅通过受保护的启动通道交付同级管理宿主。受限宿主取得自己的接入授权与非秘密定位信息。计划固定签发权威、授权身份、权限版本及验证材料；双方挑战覆盖这些绑定。

启动器在封存计划前通过 `StartupAuthority.register_host` 为实际窗口进程授予解除急停的角色，并要求 `policy.local=True`。Windows 进程使用 `windows_emergency_window=True`，macOS 进程使用 `macos_emergency_window=True`，Linux 的 KDE Wayland 进程使用 `kde_emergency_window=True`，X11 进程使用 `x11_emergency_window=True`。各角色默认关闭。同一启动计划不能混用 KDE Wayland 与 X11 窗口角色。授权绑定至该进程及安装身份，进入宿主认证摘要。已有授权和普通管理宿主沿用原有权限，运行期委托不能授予窗口角色。

macOS 窗口角色启用时，授权绑定包含 `macosEmergencyWindow=true`。未启用时省略该字段，已有授权摘要不变。宿主在 AppKit 主线程绑定前台主窗口，窗口检查前后两次读取的 Agent 实例及连接、稳定客户端和授权版本须一致。独立 Engine 通过原控制连接向同一进程发送带随机数、原窗口标识和急停代次的核验请求。窗口进程在本机处理系统认证并仅应答核验结果。

KDE 宿主通过已认证的控制连接调用 `host.emergency.kde.context`。独立 Engine 返回当前 Agent 连接、稳定客户端、授权版本及 Agent 核验的显示端点和合成器信息。宿主取得原窗口绑定后再次核对这些信息。确认时，Engine 检查窗口标识与当前合成器和快捷键版本一致，并在同一控制连接上向宿主发送带随机数、窗口标识及急停代次的核验请求。宿主使用自己的 KWin 连接应答，签名操作留在独立 Engine。

X11 宿主只在本地选择鼠标设备。在绑定原窗口前后，宿主通过 `host.emergency.xorg.context` 核对 Agent 连接、稳定客户端、授权版本和 [Xorg 显示上下文](../interfaces/desktop-agent.md)。发起 `host.emergency.rearm` 时，独立 Engine 核对 `xorgContext` 与完整的当前显示上下文一致，并检查 `windowId` 中的设备号、inode、就绪版本、XID 和随机值格式。

在 X11 的 `confirm` 交互中，窗口宿主沿当前控制连接复核急停代次和清理状态。`windowPoll` 和 `windowStatus` 使用本次确认的随机数和从 1 递增的序号，共用确认总期限。复核未通过时终止确认。收到肯定答复后，Engine 再次核对显示上下文。登记与兑换签名由独立 Engine 完成，窗口宿主在原线程复核前台状态和确认画面。

已经接入的受信宿主可通过 `HostSession.register_host` 登记另一个实际进程，并将授权交付该进程。接收端先核对内核报告的对端及已登记进程，再执行宿主授权的双向挑战。挑战绑定目录对象、工作空间、Engine epoch、双方进程身份和随机数。通用解释器与磁盘上的安装文件不作为未知进程自行登记的权限来源。

权限、流程范围、本地编辑属性和委托能力均受签发方上限约束。`manager=True` 增加对其他受控进程的登记和宿主管理操作，业务权限仍受自身策略上限约束。管理宿主可撤销自己及其委托树，其他委托树分别管理。宿主授权与普通业务客户端登记分别识别；接入授权不能改变其他宿主的权限或请求归属。授权到期和撤销在关闭连接前批量使对应宿主及其派生宿主的业务权限与票据失效。宿主进程退出回收其直接能力，其他仍有效的派生宿主继续运行，并保持原始到期时间。

## 本地目录授权与工作空间打开

受信启动器把原生选择器确认的实际目录交给 `WorkspaceIdentity`，为发起窗口或本次命令创建独立的 `WorkspaceBootstrap(coordinator, selected, grant, lifetime=..., plan=None, create=False)`。启动器保管此对象及宿主材料。窗口关闭或命令结束时调用 `close()`，取消在途打开并使未使用的选择失效。宿主对选中对象的引用要保留到兑换结束。

- `grant` 绑定已登记的当前进程、实例 epoch、安装、目录和工作空间。其策略要求 `local=True` 和 `workspace.manage`。启动管理角色 `manager=True` 单独决定能否使用启动计划。
- `lifetime` 是选择有效秒数，受宿主授权期限限制。已有实例可用自身接入授权连接。首次启动需要同一工作空间的封存计划。已批准在空目录新建时，启动器还须传入 `create=True`，由计划预分配工作空间身份。
- `open(request_id=..., deadline_ms=30000, cancel=None)` 装配 `workspace=bootstrap` 的 `workspace.open` 请求。使用完整信封的宿主可以调用 `dispatch(request, cancel=...)`。连接的 `session` 和 `directory_grant` 只在本次启动器连接内使用，后者绑定到 `params.directoryGrant`。业务参数不能指定路径、创建选项或权限。
- 成功响应的 `workspaceId` 是实际工作空间身份，`formatVersion` 取自 `workspace.json`，`permissions` 取自 Engine 核验的当前稳定业务客户端。成功后通过 `take_host(timeout=30, cancel=None)` 取走一次 `HostSession`，用 `connect()` 打开独立业务连接。未移交的宿主随启动器连接关闭。

需要启动 Engine 并实际打开数据库时，Engine 在实际目录、数据库文件和工作空间身份核对并取得写锁后判定数据库格式。已有格式 1～14 或高于 15 的库返回 `SCHEMA_UNSUPPORTED`；标记为 0 且已有数据库结构时返回 `STORAGE_CORRUPT`。空格式 0 在单一事务初始化为 15；如描述文件已发布而数据库初始化回滚，重新选择该目录时仍使用原工作空间身份。格式 15 按已提交记录打开并恢复。发现已有运行实例时，宿主认证该实例并沿已认证控制连接办理打开回执，由该实例继续持有数据库写锁。

启动器在开始协调前把目录授权绑定到请求 ID。等待启动锁时关闭原选择会取消等待。Engine 在已认证的宿主控制连接上核对工作空间和业务授权。宿主控制连接用 30 秒空闲期限接收完整帧。收到打开请求后，回执事务和成功回包共用本次请求、宿主和业务授权中最早的截止时间。已超时的请求只能收到拒绝结果。

回执事务在宿主登记锁之外等待工作空间。等待时检查原控制连接，事务准入、提交前及结果交付时复核连接和目录对象。在提交前发现断线会停止等待或回滚尚未提交的回执。

同一选择上的并发重试串行处理，同一请求只读取原回执，其他请求不能再次消费该授权。移交时，启动器沿原控制连接以只读方式核对原请求回执、稳定业务客户端和授权版本。授权已撤销、确认超时或连接失效时，启动器释放未交付的宿主。调用 `close()` 可以中止正在进行的移交确认。移交后，启动器重试通过临时控制连接重新认证原 Engine 实例和业务授权。取消这次重试只关闭临时连接。

取消可能发生在目录初始化或回执提交之后。打开失败或响应丢失时，先在已有授权下用原稳定客户端查询 `request.status`。需要重新打开时重新选择目录，已初始化的工作空间沿用原身份。

工作空间打开回执与原请求共用期限。SQLite 开始写事务或提交时若遇到锁竞争，Engine 在剩余期限内短暂等待并重新核对连接与授权。只重试未取得锁的事务控制语句，回执写入只执行一次。若提交已成功但响应未送达，可用原业务客户端查询结果。

[合成示例](../../examples/engine/coordination.py)用临时目录代表原生选择结果，演示从启动器打开到业务查询及空闲退出的完整流程。

## 备份目录授权与结果核定

工作空间打开后，受信宿主通过 `client = host.connect()` 建立当前 `HostSession` 的默认业务连接。宿主和业务客户端都须具备 `local=True` 和 `workspace.manage` 权限。独立 Engine 通过宿主控制连接核对进程、工作空间和业务会话。另行委托的客户端不能代办目录选择或结果核定。

宿主调用 `host.grant_backup_output(client, destination, *, lifetime=300, timeout=30, cancel=None)` 取得一次性授权字符串 `outputGrant`。`destination` 是用户选定的绝对路径，父目录须已存在，目标目录须尚未创建。授权绑定实际父目录对象、末级目录名、原控制连接、业务会话及授权版本。准入前关闭任一连接都会使选择失效。

`lifetime` 是从发起选择授权时起计算的正数秒，最迟到宿主或业务授权中较早的截止时间。作业获准后仍受原选择期限和撤权约束。两个宿主方法的 `timeout`（秒）和 `cancel` 只控制本次调用。

目录路径只经宿主控制连接传递。普通业务连接用授权引用提交备份，再用回执中的 `operationId` 查询作业。

```python
grant = host.grant_backup_output(client, destination)
reply = client.call("workspace.backup", {"outputGrant": grant}, request_id=backup_request_id)
if reply["ok"]:
    operation_id = reply["result"]["operationId"]
    snapshot = client.call("operation.get", {"operationId": operation_id}, request_id=query_id)
```

提交响应丢失时，先用 `request.status` 和原 `requestId` 查询回执。回执中的 `operationId` 用于查询实际进度或通过 `operation.cancel` 请求取消。在同一 Engine 实例内，原宿主登记和授权仍有效时可用 `host.connect()` 重连，沿用稳定客户端身份。Engine 重启后，当前宿主接口会取得新的默认业务身份，不能凭重新打开同一工作空间查询、取消或核定旧身份的作业。

仅当作业状态为 `uncertain` 时，原稳定客户端所属宿主可请用户重新选择原备份目录，调用 `host.verify_backup_output(client, operation_id, destination, *, timeout=30, cancel=None)`。Engine 核对原父目录对象和末级目录名，按作业检查点只读校验已发布的清单和备份内容。匹配后在工作空间内将作业记为 `succeeded`，直接返回与 `operation.get` 的 `result` 同构的字典。核定不会重做备份或改写目标目录。详见[工作空间备份与恢复](engine.md#工作空间备份与恢复)。

## 恢复作业与目录授权

受信本地启动器使用 `deskweave.coordination.RestoreBootstrap`，为已确认身份的客户端建立恢复连接。完整调用见[恢复示例](../../examples/engine/restore.py)。

`RestoreBootstrap(coordinator, state_directory, *, client_id, policy, authorization_version=1, revalidate=None, timeout=30, cancel=None)` 使用当前进程的 `WorkspaceCoordinator`。启动器提供稳定的 `client_id`、授权版本和具有 `local=True`、`workspace.manage` 的 `ConnectionPolicy`。可提供无参回调 `revalidate`，在授权失效时抛出异常。身份、权限和路径均由启动器提供，不能从业务请求中取得。

`state_directory` 是启动器保管的私有作业状态目录，使用稳定的绝对路径，与备份和恢复目标分开。Windows 新建状态目录时向当前用户授予访问权，重新登录后仍可核对原作业。临时协调目录继续按登录会话创建。同一状态目录、同一客户端同时只持有一条恢复连接。重连时沿用状态目录、客户端身份和有效的原授权版本，才能读取原作业与回执。

### 选择和提交

启动器分别确认两个绝对路径。返回的授权仅在当前连接使用，成功受理时一起消费。

| 受信接口 | 业务参数 | 选择内容 |
|---|---|---|
| `select_source(backup_directory, lifetime=300)` | `sourceGrant` | 选择完整备份，固定目录对象和 `manifest.json` 摘要。[命令行契约](../../contracts/cli-catalog.json)的 `file.import` 在此指选定的 `manifest.json` 及其引用的备份内容，不能用于任意单个文件 |
| `select_destination(new_path, lifetime=300)` | `destinationGrant` | 选择独立的新目录，固定已存在的父目录对象和末级名称。目标必须尚未创建，且不能置于备份内 |

两项选择各自计时，`lifetime` 以秒为单位。准入、复制和最终发布时都要有有效授权。目标在选择后被其他操作占用时，恢复不会覆盖该目录。

用 `call(method, params, request_id=..., deadline_ms=30000, cancel=None)` 发起请求，或向 `dispatch(request, cancel=...)` 提交完整信封。使用连接的 `session` 和 `workspace=bootstrap`。恢复连接只接受 `workspace.restore`、`operation.get`、`operation.cancel` 和 `request.status`，查询与取消限本客户端的恢复作业。受理回执包含 `operationId`，作业结果和错误通过[本机协议](../interfaces/local-protocol.md#应用命令)查询。

选取来源时固定备份目录与清单摘要。受理后的作业只恢复清单声明与实际数据库版本同为 15 的完整备份。因格式不符结束作业时，清单声明其他数据库格式返回 `SCHEMA_UNSUPPORTED`；有效清单声明 15、数据库实际为已退役的 8～14 返回 `STORAGE_CORRUPT`；实际版本在 8～15 之外返回 `SCHEMA_UNSUPPORTED`。这些格式错误均不发布恢复副本。已生效的取消或连接关闭仍按原规则终止作业。

### 取消和重连

调用超时或响应丢失时，先用原请求 ID 查询 `request.status`。同一请求 ID、方法和参数的重试返回首次应答，不重复复制。取消作业用新的请求 ID 调用 `operation.cancel`。已接受取消时会进入 `cancelling`，释放资源后转为 `cancelled`。已经确认发布的作业保持成功。

退出上下文或调用 `close()` 时，连接使未使用的选择失效，通知尚未发布的作业停止，并等待工作线程收尾。关闭协调器也会关闭恢复连接。已受理的作业和回执保留在状态目录中。在当前恢复连接处理请求或执行作业的授权回调中重入该连接、同步关闭自身会返回 `RESOURCE_DENIED`。

若原作业为 `uncertain`，请用户重新选择原备份和原恢复目录，在受信连接上调用 `verify(operation_id, source, destination, timeout=30, cancel=None)`。此处的目标应为上次创建的目录。核对期间只读两侧文件。核对成功后更新原作业，直接返回与 `operation.get` 的 `result` 同构的作业快照。位置或内容不符时保留未核定状态。核定不会重做恢复，也不会打开副本。详见[工作空间恢复作业](../design/persistence-transactions.md#工作空间恢复作业)。

## 启动与共享发布

`WorkspaceCoordinator.open` 首先尝试已登记实例。需要创建实例时取得启动锁，重新发现，再启动缺失实例。目录核对、锁等待、启动交换、认证和就绪共用一次操作预算。

候选完成工作空间打开和原生控制握手后，启动方原子发布候选的定位记录，再提交共享发布请求。定位记录开始对外可见后，启动方取消或断开只释放自身引用；其他已授权宿主可接管就绪流程。共享发布由 Engine 原子确认，重复提交返回同一实例。未发布候选按启动期限回收。

等待方在锁外等待存活候选和关闭中的实例，避免阻塞实例收尾。取消一个等待方不影响启动胜者；候选退出后重新执行发现和竞争。

## 控制连接与资源

每条控制连接独立持有请求序号、登记分块、操作期限和取消状态。登记、授权变更和配额预留由 Engine 串行处理；文件校验与等待受当前预算约束。

控制宿主、业务连接、接入中的已认证进程和未消费的有效宿主授权共同参与活动计数。未消费授权有明确期限；使用后的断开连接可以在授权期限内重新认证。每项进程引用、安装状态、清单元数据和控制连接均受容量约束，关闭失败的资源持续计费并重试释放。协调器关闭时取消在途打开操作，等待其退出并完成资源交接后关闭运行目录。 原子写入失败的临时文件由目录对象继续管理，删除成功后释放占用；后续写入先重试遗留删除。调用 `os.close` 前解除文件描述符数字的本地所有权，关闭错误仍向调用方返回，后续关闭不再次操作该数字。Windows 原生句柄按 `CloseHandle` 的返回结果确认释放。

最后一个活动引用结束后，协调器仍会检查 `engine.has_work`（包括活动、排队或已暂停但未超保留期的运行），全部空闲后才进入空闲宽限；宿主正常退出（`depart_host`）仅触发 `client_exited` 并保留已分离或已暂停运行及其所属授权直至工作清空，宿主撤销则立即停止其名下运行。宽限期间的新接入恢复活动状态；关闭提交与新准入使用同一同步边界。进入关闭后停止新准入，等待既有工作结束，再关闭数据库、进程引用和端点。运行实例结束时清理属于自身 epoch 的发现记录。

## 接入与验证

本地窗口、命令客户端及 Bridge 通过同一协调接口取得 `HostSession`，随后按已授予策略建立业务连接。恢复业务请求继续使用既有稳定客户端身份及 `request.status`。

跨平台场景覆盖独立宿主并发首启、目录别名、启动方退出、发布回执丢失、等待取消、失效记录、PID 复用、假端点、错误进程授权、权限收缩、交错登记、容量恢复，以及空闲退出和新接入竞争。

## Python 接口与容量

`StartupAuthority(identity, installation)` 由可信本地启动器创建；`register_host(peer, policy, lifetime=..., manager=...)` 固定实际进程及授权，`seal()` 返回不可变启动计划。完整计划包含 Engine 侧认证密钥，按管理权限交付。宿主密钥为 32 字节，握手使用其 SHA-256 作为 HMAC 密钥；该验证材料同样属于秘密。

`WorkspaceCoordinator(launch, local, directory=None, idle_grace=2.0, max_sessions=64)` 由当前宿主持有。`open(identity, grant, plan=None, create=False, timeout=30, cancel=None)` 返回 `HostSession`；传入启动计划的管理宿主可在实例缺失时启动 Engine。`HostSession.connect()` 为当前宿主取得稳定业务身份并创建连接，保存与恢复继续使用同一业务方法。

| 接口 | 用途 |
|---|---|
| `register_host(peer, policy, lifetime=..., manager=False)` | 登记实际宿主并返回只属于该进程的授权 |
| `authorize`、`issue`、`revise`、`revoke` | 管理当前宿主所属的业务客户端 |
| `revoke_host(grant_id)` | 管理宿主撤销自身或委托树中的授权 |
| `status()` | 读取连接、授权、宿主及容量计数 |
| `bind_windows_emergency_window(hwnd)` | 具有窗口角色的宿主在 UI 线程绑定自己的前台窗口，按所见代次确认解除急停 |
| `bind_kde_emergency_window()` | 获 KDE 窗口授权的宿主在原线程绑定其当前前台 Wayland 窗口 |
| `bind_macos_emergency_window()` | 获 macOS 窗口授权的宿主在 AppKit 主线程绑定前台主窗口 |
| `bind_x11_emergency_window(xid, pointer_device=...)` | 获 X11 窗口授权的宿主绑定其原前台窗口和指定鼠标，单次确认后重新绑定 |
| `emergency_status(agent_epoch=...)` | 具有窗口角色的宿主查询指定 Agent 实例的实际急停状态 |
| `diagnostics()` | 管理宿主读取进程诊断尾部 |
| `close()` | 释放当前宿主会话；已打开的业务连接单独关闭 |

默认运行目录按用户与系统会话隔离。Windows 使用 Local AppData 下的私有目录；macOS 使用系统用户临时目录；Linux 依次使用 `XDG_RUNTIME_DIR`、现有 `/run/user/<uid>`，或临时目录下以用户 ID 命名的私有目录。每次访问复核目录对象、所有者和私有权限。

| 对象 | 上限 |
|---|---|
| 宿主登记、同时接入的控制连接 | 各 32 |
| 宿主授权及待提交控制元数据 | 合计 1MiB |
| 发现记录 | 16KiB |
| 单协调器的会话与在途打开 | 默认 64，可设 1～256 |
| 空闲宽限 | 默认 2 秒，可设 0.05～300 秒 |
| 未消费宿主授权的保活 | 最多 30 秒，且不超过授权期限 |
| 安装清单、进程文件状态与业务连接 | 共用[进程容量](engine-process.md#容量与回收) |

目录身份、进程和授权查找使用字典；授权到期使用有界最小堆。登记事务按连接保存，清单存储按安装摘要复用，字节和状态额度统一预留。宿主存活检查只读取原生进程状态，成本与最多 32 个宿主成正比；安装文件在接入与消息核验时按实际字节检查。业务数据继续通过 Engine 的索引分页与内容分块接口访问。

```bash
uv run --frozen python examples/engine/coordination.py
uv run --frozen python tools/test_engine.py tests.engine.test_coordination tests.engine.test_coordination_state tests.engine.test_workspace_open -v
```

## 并发读取与发现记录替换

Windows 使用 FileRenameInformationEx 的 REPLACE_IF_EXISTS 与 POSIX_SEMANTICS 原子替换发现记录；已有读取句柄继续指向原文件，新打开操作读取新记录，与 Unix 的替换行为一致。目录身份、相对目录句柄和实例匹配清理继续约束操作对象。标志语义见微软的 [FILE_RENAME_INFORMATION](https://learn.microsoft.com/en-us/windows-hardware/drivers/ddi/ntifs/ns-ntifs-_file_rename_information)。
