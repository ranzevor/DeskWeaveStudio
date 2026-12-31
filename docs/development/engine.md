# Engine 服务库

Python 包位于 `python/deskweave`。`Engine` 统一分发方法、权限校验和结果校验；工作空间存储、表达式求值和流程检查由独立模块提供。

## 安装与运行

使用 Python 3.12 和 uv 0.8.2，在仓库根目录运行：

```bash
uv sync --frozen
uv run --frozen python examples/engine/workspace.py
uv run --frozen python examples/engine/start_node.py
uv run --frozen python examples/engine/content_transfer.py
uv run --frozen python examples/engine/connection.py
uv run --frozen python examples/engine/native_connection.py
uv run --frozen python examples/engine/process.py
uv run --frozen python examples/engine/coordination.py
uv run --frozen python examples/engine/restore.py
```

示例均使用临时工作空间。`workspace.py` 完成流程保存、读取、校验和表达式预览；[指定节点示例](../../examples/engine/start_node.py)跳过赋值和等待，查询缺失的变量并补齐后重新准备运行。`content_transfer.py` 上传超过 1MiB 的合成模型，通过引用保存，再分块读取并校验完整模型。`connection.py` 使用合成对端身份，完成字节帧握手、流程保存和重连后的原请求查询。`native_connection.py` 使用实际本机端点，完成认证、保存和重连查询。`process.py` 在独立 Engine 进程中完成相同业务链路，接口见[独立进程](engine-process.md)。`coordination.py` 通过启动器兑换临时目录授权，打开同一工作空间的两个宿主会话，关闭发起会话后继续查询，并在空闲后回收共享进程，接口见[工作空间启动协调](workspace-coordination.md)。[恢复示例](../../examples/engine/restore.py)将含问候流程的备份恢复到临时新目录，查询作业结果并核对副本身份。原生接口、安装策略及登录会话要求见[原生本机通道](../interfaces/native-transport.md)。示例退出时关闭资源并删除临时数据。

```bash
uv run --frozen ruff check python tests examples/engine
uv run --frozen ruff format --check python tests examples/engine
uv run --frozen python -m unittest discover -s tests -q
uv build
```

构建输出位于 `dist/`，wheel 包含运行模块和公共契约；源码包包含测试与契约源文件。

## Desktop Agent 连接基础

受信的 Engine 宿主使用 `Engine.start_desktop_agent(local, installation, authority, *, timeout=10, cancel=None, idle_grace=2.0)` 接入或启动 Rust Agent。`local` 是调用进程现有的 `ProcessBinding`，`installation` 是受信安装清单，`AgentAuthority` 由启动控制面持有已登记的 Engine 和签名入口。签名入口提交可轮询的请求；请求的 `poll()` 不阻塞，`close()` 结束等待并回收请求资源。安装清单在启动前核验，生产控制面从受信且不由工作空间用户进程改写的安装位置选取运行映像和组件；启动不继承工作空间的目录或用户提供的加载器环境。Windows 在创建进程时保留禁止写入和删除的映像句柄，Linux 从已核验的文件描述符执行。受信安装器若要原地更新映像，须在 `AgentAuthority.installation_update(local)` 内进行；此入口与启动的核验、派生共用同一把锁。

首次启动时，候选 Agent 通过启动 Engine 创建的临时 Windows 命名管道或 Unix socket 反向连接，核对实际端点与进程；Rust 对随机挑战、双端进程、实例 `epoch`、`workspaceId` 和实际文件身份核验 Ed25519 启动登记后，建立自有原生监听端点（Windows 登录 SID DACL 命名管道，Linux/macOS `0700`/`0600` 私有 Unix socket，macOS 同步核验 audit session），并在 `agent.ready` 认证证明中返回监听地址。启动方持 `.agent-start.lock` 原子发布仅含非秘密定位信息的 `agent.json` 发现记录。签名私钥留在受信签名入口，不进入 Agent。发行构建由控制面的 `DESKWEAVE_AGENT_AUTHORITY_KEY` 编译配置提供对应的 32 字节小写十六进制公钥，未配置时不进入就绪；合成测试构建只接受测试签名。Agent 的标准输出句柄只继承所有权文件，不写数据。`probe()` 核对当前实例，不是公开 Engine 或 Agent 方法。

Rust 工作空间位于 `rust/`，包含端口与格式模型 `platform-api`、四类桌面后端边界（`platform-windows`、`platform-macos`、`platform-linux-x11`、`platform-linux-wayland`）以及原生进程 `desktop-agent`。共享核心不暴露 `HWND`、`CGEventRef`、`XID`、`PipeWire` 或 `EIS` 句柄。

启动竞争与共享发现按原生用户和登录会话分组，不用工作空间、显示后端或安装版本分组。Windows 运行目录使用与 ACL 一致的登录 SID；Windows（命名 Mutex）、Linux（抽象域套接字）和 macOS（登录会话 Mach bootstrap 端口）均持有生命周期内不随文件或目录替换而分裂的非文件会话级所有权对象。Linux 准入要求 Engine 与 Agent 使用受信控制面的挂载和网络命名空间，且会话后端按真实登录会话与原生套接字选择，不单凭 `DISPLAY` 环境变量判定。受信控制面在同一桌面授权周期内固定所有权文件身份，不为被替换的文件签发启动或接入登记。后续 Engine 优先读取 `agent.json` 并通过 `ProcessBinding`、原生端点核验以及 Ed25519 `deskweave/agent-attach/v1` + 每次连接随机密钥 HMAC 双向认证共享接入同一 Agent（最多 32 个并发连接，未认证握手限时 10 秒）；就绪帧由服务端签发并认证绑定每次连接的 `session`，认证完成后控制帧预算提升为 1MiB 并接收标准 `requestEnvelope`（现已接入 `desktop.capabilities`、`desktop.topology`、`target.bind`、`lease.acquire`、`lease.renew`、`lease.release`、`lease.pause`、`lease.status`、`lease.resume`、`segment.submit`、`segment.status`、`resource.prepare`、`resource.seal`、`emergency.stop`、`emergency.xorg.context`、`emergency.kde.context`、`emergency.status`、`emergency.rearm` 与 `emergency.takeover.complete`，其余未实现方法返回 `METHOD_UNAVAILABLE`）。非法或未共享的第二个候选仍由会话级所有权对象以 `DESKTOP_BUSY` 阻断。父 Engine 在发布就绪后关闭继承的锁句柄，单个 Engine 退出不终止仍在为其他工作空间服务的共享 Agent；拥有活动租约的会话断开或心跳过期（2 秒单调时钟 TTL）时自动撤销该租约、释放其已登记按住输入并唤醒 FIFO 等待队列中的下一请求；最后一个已认证连接断开且经过空闲宽限（`idle_grace` 默认 2 秒，范围 0.05～300 秒）后，Agent 原子转入排空并正常退出，宽限期内的新接入取消退出。重启分配新 `epoch`，旧连接在失联、旧代次请求或所有权对象变化时关闭。

受信 Engine 可用 `AgentProcess.upload_trajectory(data)` 把完整的轨迹 JSON 字节串交给当前 Agent。方法在同一个请求期限内计算摘要、申请暂存、分块写入并核对封存结果。也可以依次调用 `resource_prepare(length, sha256)`、`resource_write(upload_id, offset, data)`、`resource_seal(upload_id)`。偏移取上一次写入返回的字节数位置。分块只走[独立资源连接](../interfaces/desktop-agent.md#资源连接)。[签名联测](../../tests/engine/test_agent.py)覆盖首个 Engine 和后续接入的 Engine。窗口流程可用 `input.trajectory` [回放固定版本](execution-core.md#合成窗口轨迹回放)。`resource.open` 读取尚未接入。

M1 的四类后端提供只读会话和权限探测及能力查询。Windows 和 Linux X11 `Ctrl+Alt+Pause`、macOS `Ctrl+Alt+F12` 从独立的控制路径触发急停、租约撤销和输入清理。Wayland Portal 后端使用系统确认的实际快捷键，KDE 首选 `Ctrl+Shift+F9`，其他 Wayland 桌面首选 `Ctrl+Alt+Pause`。原生快捷键与可信本地确认交互就绪后方可开放原生输入。原生输入、采集和录制驱动属于 M3。Engine 运行服务通过已连接的 Agent 同步急停状态。

具有 `desktop.stop` 权限的会话可用空参数调用 `emergency.stop`，锁定共享同一桌面 Agent 的所有工作空间的输入，撤销租约并开始释放按键和按钮。回执中的 `generation` 和 `cleanup` 是 Agent 受理时的锁定代次和清理结果。重复同一请求只读取原回执。另发新请求会推进代次并使旧的解除确认失效。连接中断时请先用 [`request.status` 核对原请求](../interfaces/local-protocol.md#幂等与外部效果)。

用空参数调用 `emergency.status` 可查看当前的 `state`、`generation`、`cleanup` 和 `requiresManualTakeover`。未接入 Agent 时返回 `SESSION_UNAVAILABLE`。此查询不改变急停状态。解除锁定仍须通过下方各平台的可信本地窗口。

运行服务会跟踪输入计划和通过本 Engine 申请的运行租约。受信调用方使用 `Engine.start_desktop_agent` 返回的连接，以已接收的 `runId` 调用 `lease_acquire`。在等待授予期间也会观察急停。其他工作空间的停止请求和本机快捷键走同一条同步路径，客户端不必持续调用 `emergency.status`。每个运行的清理结果见 `run.snapshot.cleanup`，详细规则见[执行内核](execution-core.md#桌面急停)。

在 macOS 上，受信窗口宿主安装 `deskweave[macos-rearm]`，从源码开发时使用 `uv sync --frozen --extra macos-rearm`。嵌入 Engine 的宿主启动桌面 Agent 时配置 `AgentAuthority.submit_local_emergency_signature`。在 AppKit 主线程使用已登记的本地会话，当前主窗口须已取得键盘焦点。Agent 通信和签名请求由本次调用的串行工作线程执行，签名入口须支持在该线程提交、轮询和关闭请求。窗口检查、宿主会话复核和系统认证均在主线程执行。确认期间主线程继续派发 AppKit 事件，切窗或关闭原窗口会使绑定失效，重复调用会被拒绝。传入用户正在查看的急停代次。

```python
with engine.bind_macos_emergency_window(session) as window:
    result = window.confirm_rearm(expected_generation, timeout=30)
```

使用独立 Engine 时，启动器为实际窗口进程[授予 macOS 窗口角色](workspace-coordination.md#可信启动与宿主授权)，在 [Engine 安装清单](engine-process.md#启动配置)登记桌面 Agent 权限组件。窗口进程在 AppKit 主线程绑定当前前台主窗口，并显示要确认的急停代次。

```python
with host_session.bind_macos_emergency_window(timeout=10) as window:
    status = window.status()
    if (
        status["state"] == "locked"
        and status["cleanup"] in {"succeeded", "notRequired"}
        and not status["requiresManualTakeover"]
    ):
        result = window.confirm_rearm(status["generation"], timeout=30)
```

控制通信在工作线程执行，主线程继续派发 AppKit 事件。绑定和确认各自的时限包括等待控制连接和主线程的时间，并受宿主授权有效期限制。派发事件时同步重入同一控制连接会收到 `RESOURCE_DENIED`，可在窗口操作返回后再查询。若兑换结果不确定，使用原 `window.agent_epoch` 在已重新认证的宿主上调用 `host_session.emergency_status(agent_epoch=...)`。

核对系统提示中的代次后，按提示使用 Touch ID 或可用的配对伴随设备确认。当前 Mac 缺少可用认证方式、用户取消、切换窗口或登录会话时，急停保持锁定。窗口失效后需重新绑定。若兑换已经提交但回执丢失，先查询 `emergency.status` 核对实际状态与代次。该入口仅处理清理已确认且无需人工接管的急停。

Linux X11 上，受信嵌入宿主把拥有键盘焦点的原生窗口编号、已登记的本地会话和用户选择的鼠标事件设备交给 Engine。在绑定线程显示用户正在查看的急停代次，使用一次后重新绑定。宿主须在 `AgentAuthority` 配置 `submit_local_emergency_signature`。

```python
with engine.bind_x11_emergency_window(session, xid, pointer_device=mouse_event_path) as window:
    result = window.confirm_rearm(expected_generation, timeout=30)
```

使用独立 Engine 时，启动器为实际窗口进程[授予 X11 窗口角色](workspace-coordination.md#可信启动与宿主授权)，并在 [Engine 安装清单](engine-process.md#启动配置)中登记桌面 Agent 权限组件。宿主在原线程绑定前台窗口，核对用户正在确认的代次。鼠标路径保留在窗口进程。

```python
with host_session.bind_x11_emergency_window(xid, pointer_device=mouse_event_path) as window:
    original_epoch = window.agent_epoch
    status = window.status()
    if (
        status["state"] == "locked"
        and status["cleanup"] in {"succeeded", "notRequired"}
        and not status["requiresManualTakeover"]
    ):
        result = window.confirm_rearm(status["generation"], timeout=30)
```

每个绑定只确认一次。确认总时限包括等待控制连接、原窗口交互和 Agent 回执。收到 `EFFECT_UNCERTAIN` 时，通过 `window.status()` 查询原 Agent。控制连接断开后，使用重新认证的宿主调用 `host_session.emergency_status(agent_epoch=original_epoch)` 核对状态和代次。

这两个入口均面向同一活动 logind 座席和虚拟终端的本地 Xorg 会话。X 服务器须提供 X-Resource 1.2、RandR 1.3 和 24 位真彩色显示。当前屏幕须由单个活动输出无旋转、无缩放地完整显示，且不能有活动的合成管理器。原窗口需完整容纳 408 × 182 像素的确认框。中文显示使用 Ubuntu 的 `fonts-noto-cjk`。宿主须已有指定 `/dev/input/eventN` 物理 USB 鼠标的只读权限，设备可写、无权读取、兼作键盘或无法核实来源时均不能确认。绑定不会更改设备权限。

请先松开键和鼠标按钮。确认框显示时，移动指定鼠标控制框内的蓝色光标，左键在同一按钮内按下并松开。光标最初位于取消按钮，按键也可取消。确认层在原窗口内取得键盘焦点，签名和兑换期间继续抓取指针。按键会立即否决确认。只要焦点和连接仍在，确认层在请求时限内等按键与鼠标按钮松开再关闭。失焦、连接中断、撤销或超时会结束等待，之后的输入由桌面按当前焦点投递。窗口失焦、遮挡、授权变化或确认中断后，重新查询急停状态。需要人工接管的原租约继续锁定。

在 KDE Wayland 上，拥有当前前台原生 Wayland 顶层窗口的嵌入宿主可绑定本地确认。宿主在原线程调用以下入口，传入自己的本地会话和用户正在查看的急停代次。

```python
with engine.bind_kde_emergency_window(session) as window:
    result = window.confirm_rearm(expected_generation, timeout=30)
```

该入口面向 KWin 6.6.7，要求在目标会话启用 [KWin 可选组件](../../native/kwin-rearm/CMakeLists.txt)，并为受信宿主配置 Agent 本地急停签名。组件依赖同版本 KWin SDK、Qt 6 Widgets 和 libudev。可确认的设备为 logind 裸机座席上、普通桌面账户没有原始设备写权限的物理 USB 鼠标。KWin 在原窗口所属显示器的可见区域呈现待解除的代次。只有提示已呈现后发生的按下和释放才参与确认，两者须来自当前座席同一只可核实的物理 USB 鼠标，并完整落在按钮内。原窗口失焦、关闭、会话变化，或取消、超时，均需重新绑定。需要人工接管时须先完成相应的接管流程。

使用独立 Engine 时，启动器在启动计划中为实际窗口进程[授予 KDE 窗口角色](workspace-coordination.md#可信启动与宿主授权)，并在 [Engine 安装清单](engine-process.md#启动配置)登记桌面 Agent 权限组件。窗口进程在其原线程绑定自己的前台窗口，让用户在 KWin 提示中核对本次代次。

```python
with host_session.bind_kde_emergency_window(timeout=10) as window:
    status = window.status()
    if (
        status["state"] == "locked"
        and status["cleanup"] in {"succeeded", "notRequired"}
        and not status["requiresManualTakeover"]
    ):
        result = window.confirm_rearm(status["generation"], timeout=30)
```

独立 Engine 在核对窗口、授权和 Agent 连接后申请登记和兑换。因连接中断丢失最终回执时，使用原 `window.agent_epoch` 在重新认证的宿主上调用 `host_session.emergency_status(agent_epoch=...)`，核实状态后再决定后续操作。

在 Windows 上，嵌入 Engine 并拥有前台顶层窗口的受信宿主在该窗口的 UI 线程调用 `Engine.bind_windows_emergency_window(session, hwnd)`。`session` 是此 Engine 已登记的本地客户端会话，`hwnd` 是宿主自己创建的窗口。启动 Agent 时在 `AgentAuthority` 配置 `submit_local_emergency_signature`，由同一受信控制面签发登记与兑换声明。宿主把用户正在查看的急停代次传给窗口绑定。

```python
with engine.bind_windows_emergency_window(session, hwnd) as window:
    result = window.confirm_rearm(expected_generation, timeout=30)
```

Windows 窗口宿主连接独立 Engine 时，启动器先为实际窗口进程授予 [Windows 窗口确认角色](workspace-coordination.md#可信启动与宿主授权)。独立 Engine 按[启动配置](engine-process.md#启动配置)接入同一登录会话的 Agent。窗口宿主在自己的 UI 线程绑定已创建的前台窗口，读取并展示当前状态，随后提交用户正在确认的代次。

```python
with host_session.bind_windows_emergency_window(hwnd) as window:
    locked = window.status()
    if locked["state"] == "locked":
        result = window.confirm_rearm(locked["generation"], timeout=30)
```

窗口绑定固定稳定客户端、授权版本及独立 Engine 到 Agent 的认证连接。`confirm_rearm(timeout=...)` 的总时限包括等待宿主控制连接、原生交互与回执；Engine 按同一单调时钟截止点和宿主授权有效期处理请求。Engine 在宿主控制通道上请求核对前台或显示确认框，窗口进程在原 UI 线程应答。登记及兑换的签名和首次写入继续核对窗口与授权。宿主应答兑换帧首次写入的最终核验后，连接中断可能丢失已生效的回执。若收到 `EFFECT_UNCERTAIN`，可用 `window.status()` 查询原 Agent 的实际状态。控制连接中断后，通过重新认证的 `host_session.emergency_status(agent_epoch=original_epoch)` 查询绑定时的 `window.agent_epoch`。

原生对话框显示待解除的代次，默认选择取消。确认仅在此代次已完成清理、无需人工接管时生效。解除成功后 Agent 返回新的就绪代次，新输入须重新申请租约。

肯定操作要求 Windows 将输入标记为 `IMO_HARDWARE`。该类别涵盖硬件输入和 Windows 授予 `UIAccess` 的应用输入。普通软件注入、系统注入和无法识别来源的输入均不能确认。兑换帧提交后若返回 `EFFECT_UNCERTAIN`，宿主通过 `emergency.status` 核对状态和代次，再决定下一步。[Windows 输入来源](https://learn.microsoft.com/en-us/windows/win32/api/winuser/ne-winuser-input_message_origin_id)

在仓库根目录构建并验证：

```bash
cargo test --locked --workspace
cargo build --locked --workspace --features test-authority --bins --examples --target-dir target/agent-fixture
uv run --frozen python tools/test_engine.py tests.engine.test_agent -q
```

macOS 测试构建后先用 `codesign --force --sign - target/agent-fixture/debug/deskweave-agent` 签名测试二进制。Linux 测试需要原生登录会话，CI 通过 PAM 建立该会话。合成测试使用临时工作空间和私有运行目录，核对端点身份、双方认证、登记、启动竞争、退出和重启，不发送输入。

在 Windows 11 的交互桌面可以额外验证原生快捷键。完成上方的测试构建后，从 PowerShell 启动用例并将弹出的 `DeskWeave 急停测试` 窗口置于前台。用例在该窗口处于前台时通过 Windows 发送组合键，检查独立 Agent 进程的急停、合成租约清理以及旧租约提交拒绝。运行时须可注册 `Ctrl+Alt+Pause`。

```powershell
$env:DESKWEAVE_WINDOWS_HOTKEY_TEST = '1'
$env:DESKWEAVE_AGENT_TEST_REQUIRED = '1'
uv run --frozen python -m unittest tests.engine.test_lease.DesktopLeaseAgentIntegrationTests.test_windows_native_hotkey_stops_lease_from_another_window -v
```

Windows CI 在独立前台窗口验证两种解除请求。合成租约的清理已确认时，签名的 `emergency.rearm` 恢复就绪。需要人工接管的不确定租约在 F8 或任一物理鼠标按钮按住时返回 `RESOURCE_DENIED`。全部松开后，Windows 后端缺少一致输入证明，`emergency.takeover.complete` 返回 `CAPABILITY_NOT_IMPLEMENTED`，状态、原租约和输入段回执均可继续查询。构建测试 Agent 后，在专用 Windows 测试桌面运行以下命令。

```powershell
$env:DESKWEAVE_WINDOWS_TAKEOVER_TEST = 'ci'
uv run --frozen python -m unittest tests.engine.test_lease.DesktopLeaseAgentIntegrationTests.test_windows_native_takeover_rejects_held_and_unverified_input -v
```

Windows CI 分别通过嵌入 Engine 和独立 Engine 的窗口宿主打开原生确认框。独立进程用例另用一个已认证观察端直接读取同一个 Rust Agent 的实际状态。专项在专用前台窗口用普通软件点击原生确认框，验证系统报告的注入来源被拒绝，以及取消、超时和窗口切换后保持锁定。成功用例仅在测试进程中替代 Windows 的输入来源读数，保留原生对话框、按钮消息、两次签名和 Agent 的真实回复，核对解除后可申请新租约。不确定租约仍需人工接管。原生窗口专项设置 `DESKWEAVE_WINDOWS_REARM_TEST=ci`。

macOS CI 检查真实的快捷键注册冲突，并向 AppKit 的本进程事件队列投递已注册的热键事件，验证系统事件循环将其交给急停监听器。跨窗口用例通过 System Events 在专用测试窗口位于前台时发送 Control、Option 和 F12，检查后台 Agent 锁定、清理合成租约并拒绝旧输入段。

Linux CI 在 PAM 登录会话内启动使用临时 X11 授权的独立 Xvfb。另一个 X11 客户端的窗口处于前台或已主动抓取键盘时，测试通过 XTEST 发送按键并核对急停、租约撤销、清理与旧输入段拒绝。用例覆盖监听前已按住修饰键、注册冲突、授权失败、X11 服务器关闭及同一显示号重新建立后保留锁定。运行这些用例需要 `Xvfb`、`libX11`、`libXtst` 和上方的测试构建，设置 `DESKWEAVE_X11_HOTKEY_TEST=1` 后用 `tools/test_engine.py` 运行 `tests.engine.test_lease` 中的 `test_x11_native_hotkey_*` 用例。

X11 本地解除专项使用独立 Xvfb、临时 X 授权和测试 Agent。安装 `xvfb`、`libxtst6`、`libxcomposite1` 和 `fonts-noto-cjk`，按上方命令构建测试 Agent，再运行以下用例。嵌套显示无法提供物理座席，拒绝用例检查 XTEST 点击、失焦、遮挡、离屏、手动重定向、键盘取消及再次急停。长按用例核对按住取消键、再次急停和签名期间按住鼠标后再松开均不会解除急停或把事件传给原窗口。正向用例仅替换鼠标事件来源，保留真实窗口绘制、两次签名、Agent 解除、旧回执与新租约检查。独立宿主专项由独立 Engine 启动 Agent，另一个连接核对其实际状态，覆盖授权版本变化和解除回执丢失。实机验证使用具备前述条件的专用 Xorg 桌面和实体鼠标。

```sh
DESKWEAVE_X11_HOTKEY_TEST=1 DESKWEAVE_AGENT_TEST_REQUIRED=1 \
  uv run --frozen python tools/test_engine.py \
  tests.engine.test_lease.DesktopLeaseAgentIntegrationTests.test_x11_rearm_rejects_virtual_and_interrupted_prompts \
  tests.engine.test_lease.DesktopLeaseAgentIntegrationTests.test_x11_rearm_keeps_held_input_out_of_the_host \
  tests.engine.test_lease.DesktopLeaseAgentIntegrationTests.test_x11_rearm_with_synthetic_mouse_preserves_receipts \
  tests.engine.test_lease.DesktopLeaseAgentIntegrationTests.test_independent_x11_host_rejects_invalid_confirmation \
  tests.engine.test_lease.DesktopLeaseAgentIntegrationTests.test_independent_x11_host_rearms_and_preserves_receipts \
  tests.engine.test_lease.DesktopLeaseAgentIntegrationTests.test_independent_x11_host_queries_original_agent_after_lost_receipt -v
```

同一 Xvfb 环境中的 `test_x11_native_takeover_rejects_held_and_unverified_input` 先解除清理成功的租约，再用另一个租约验证不确定输入。前台客户端按住普通键，在松键前按下鼠标侧键，最后松开侧键。每次由已认证的 Agent 核验，并查询锁定代次、原租约和输入段回执。

Wayland Portal 根据 XDG 应用条目识别 DeskWeave Studio。在开发会话中，用 `desktop-file-utils` 登记上方构建的 Agent，并将 `Exec` 指向该映像的绝对路径。按安装清单启动正式 Agent 时，应用条目对应清单中的实际安装位置。

```sh
agent_image="$(realpath target/agent-fixture/debug/deskweave-agent)"
desktop-file-install --dir="${XDG_DATA_HOME:-$HOME/.local/share}/applications" \
  --set-key=Exec --set-value="\"$agent_image\"" \
  rust/desktop-agent/data/io.github.ranzevor.DeskWeaveStudio.desktop
```

若用户已在系统设置中重新分配快捷键，Agent 会重新核对绑定。管理员仅恢复权限、按键配置仍未改变时，可以在本机对正在运行的 Linux Agent 发出一次 `SIGUSR1`，明确重试此前被取消或拒绝的 Portal 登记。获得系统授权后仍须按原急停代次解除锁定。持有已认证 `AgentProcess` 的 Python 宿主可通过该进程句柄发出信号。

```python
import os
import signal

pidfd = os.pidfd_open(agent_process.pid)
try:
    agent_process.probe()
    signal.pidfd_send_signal(pidfd, signal.SIGUSR1)
finally:
    os.close(pidfd)
```

Wayland 专项在 Ubuntu 26.04 的隔离 KDE 桌面通过发行版的 `kwin_wayland_wrapper` 启动 KWin，并使用真实 KDE Portal。用例通过系统授权界面注册 `Ctrl+Shift+F9`，在另一个原生 Wayland 窗口获得焦点后触发急停，并核对租约清理和旧输入段拒绝。用例还分别通过直接启动的 KWin 和发行版 wrapper，把急停改绑为 `Ctrl+Shift+F10`，重启 Agent 后验证新组合能触发急停。私有 D-Bus 服务分别模拟取消、明确拒绝、空绑定、撤销、服务失效和同一服务下重新建会话，并验证用户明确重试时原急停锁仍然有效。接管用例在同一隔离桌面按住 Shift，再单独按住鼠标按钮，分别核对 KWin 的修饰键拒绝和缺少全局证明时的锁定，并检查原租约与回执。普通清理后的解除使用测试宿主签名。在已安装专项依赖的登录会话中运行以下命令。

```sh
DESKWEAVE_AGENT_TEST_REQUIRED=1 DESKWEAVE_WAYLAND_HOTKEY_TEST=1 \
  uv run --frozen python tools/test_engine.py -k test_wayland_ tests.engine.test_lease -v
```

KDE 本地解除专项将组件安装到临时目录，只对隔离 KWin 设置插件路径。在 Ubuntu 26.04 安装[工作流所列开发包和桌面依赖](../../.github/workflows/engine.yml)后，在仓库根目录运行以下命令。前两项验证嵌入式宿主，后两项由独立 Engine 启动 Agent，窗口进程绑定前台窗口，另一个连接核对 Agent 的真实状态。各项分别启动隔离桌面。拒绝用例覆盖失焦、取消和虚拟点击。成功用例仅合成当次肯定应答，核对真实原窗口、登记及兑换签名、旧回执和新租约准入。

```sh
cmake -S native/kwin-rearm -B target/kwin-rearm-build -G Ninja -DCMAKE_INSTALL_PREFIX=/usr
cmake --build target/kwin-rearm-build
ctest --test-dir target/kwin-rearm-build --output-on-failure
DESTDIR="$PWD/target/kwin-rearm-stage" cmake --install target/kwin-rearm-build
export DESKWEAVE_AGENT_TEST_REQUIRED=1 DESKWEAVE_WAYLAND_HOTKEY_TEST=1
suite=tests.engine.test_lease.DesktopLeaseAgentIntegrationTests
uv run --frozen python tools/test_engine.py "$suite.test_kde_native_rearm_rejects_virtual_input_and_preserves_locked_agent" -v
uv run --frozen python tools/test_engine.py "$suite.test_kde_native_rearm_with_synthetic_confirmation_rearms_and_admits_new_lease" -v
uv run --frozen python tools/test_engine.py "$suite.test_independent_kde_host_rejects_untrusted_confirmation" -v
uv run --frozen python tools/test_engine.py "$suite.test_independent_kde_host_rearms_with_synthetic_confirmation" -v
```

macOS 本地确认专项分别在嵌入式和独立窗口宿主上验证过时代次、切换窗口再切回、点击切换窗口和禁止交互时的拒绝。独立窗口用例另用一条观察连接核对同一 Agent 的实际状态和原租约回执。合成点击只进入测试进程的 AppKit 事件队列，由测试窗口接收并激活另一测试窗口。CI 的肯定路径仅替代系统认证答复，继续检查原窗口、两次签名、Agent 解除、新租约准入和旧回执。要验证系统提示与真实用户批准，请在已启用 Touch ID 或配对伴随设备认证的专用 Mac 会话中构建并按上方说明签名测试 Agent，保持 `Ctrl+Alt+F12` 可注册，执行下列命令，在系统提示中核对测试窗口显示的代次并确认。

```bash
DESKWEAVE_MACOS_REARM_TEST=manual DESKWEAVE_AGENT_TEST_REQUIRED=1 \
  uv run --frozen --extra macos-rearm python -m unittest \
  tests.engine.test_lease.DesktopLeaseAgentIntegrationTests.test_macos_native_rearm_requires_active_window_and_current_authentication -v
```

验证独立窗口宿主时，将上方用例名改为 `test_independent_macos_host_requires_active_window_and_current_authentication`。

macOS 人工接管专项使用测试宿主签名和合成租约，核对正常清理后的解除，以及接管被拒绝时的锁定、原租约和输入段回执。CI 在专用前台窗口按测试 Agent 的实际输入监控授权运行。缺少授权时核对权限拒绝，跳过按住输入子用例。已有输入监控授权时，专项先验证全部键鼠松开仍保留急停锁。Python 测试进程拥有 Quartz 事件发送权限时，再向前台窗口合成空格和鼠标左键的按住、松开，核对窗口收到的按下事件和后台 Agent 的回复。缺少发送权限时仅跳过这两个合成输入子用例。在专用交互式 Mac 上，按上方说明签名测试 Agent、授予其输入监控权限并运行下列命令，按窗口提示用实体键鼠操作。

```bash
DESKWEAVE_MACOS_TAKEOVER_TEST=manual DESKWEAVE_AGENT_TEST_REQUIRED=1 \
  uv run --frozen python -m unittest \
  tests.engine.test_lease.DesktopLeaseAgentIntegrationTests.test_macos_native_takeover_preserves_uncertain_lease -v
```

在交互式 macOS 桌面构建并按上方说明签名测试 Agent 后，也可以手动运行跨窗口用例。确认 `Ctrl+Alt+F12` 可注册。测试窗口显示按键提示后，将窗口保持在前台并按 Control、Option 和 F12。将顶排用作媒体键的键盘需同时按 Fn 以发送 F12。

```bash
DESKWEAVE_MACOS_HOTKEY_TEST=manual DESKWEAVE_AGENT_TEST_REQUIRED=1 \
  uv run --frozen python -m unittest \
  tests.engine.test_lease.DesktopLeaseAgentIntegrationTests.test_macos_native_hotkey_stops_lease_from_another_window -v
```

## 工作空间备份与恢复

### 启动和查询备份作业

对已打开的工作空间，本地宿主先选择一个不存在的目标目录。父目录必须存在，目标不能位于源工作空间内。嵌入宿主在具有 `workspace.manage` 权限的本地会话上调用 `engine.grant_backup_output(session, destination, lifetime=300)`，`destination` 为绝对路径。独立进程使用[备份目录授权与结果核定](workspace-coordination.md#备份目录授权与结果核定)。目录授权只在原会话可用，期限以秒计，作业复制期间仍须有效。登记前会再次确认原会话没有结束。关闭会话会逐个释放未使用的位置，某个目录关闭失败不会阻止其他目录收尾。关闭失败的目录不再接受兑换，宿主可再次关闭会话或 Engine 来重试释放。

作业准入、取消和结果核定都需要独立提交。嵌入宿主应在工作空间事务外调用这些接口。备份准入事务和备份工作线程中的授权回调不能同步关闭自身依赖的 Engine。此时 `Engine.close()` 返回 `RESOURCE_DENIED`，宿主可在回调结束后从外部关闭。

嵌入宿主通过 `engine.revoke_client(client_id)` 通知 Engine 撤权。`Engine.open_session` 的 `revalidate` 回调在复制期间、等待发布锁时和进入最终提交前检查授权。持锁核对文件期间不会回调宿主，此时仅改变回调的内部条件无法通知 Engine。发布清单前仍检查目录授权期限、显式撤权和关闭信号。

业务连接以 `{"outputGrant": grant}` 调用 `workspace.backup`，得到 `operationId` 后，用 `operation.get` 查询或 `operation.cancel` 请求取消。两个方法的参数都是 `{"operationId": operation_id}`。同一工作空间的备份逐项执行，最多保留 16 个待处理或正在收尾的作业。每个 Engine 最多同时保留 128 个未使用的目录选择。超过上限返回 `LIMIT_EXCEEDED`。准入失败时没有派发复制，已受理的作业和请求回执不会因业务连接断开而删除。

重连后先以原身份查询 `request.status`。已受理的备份和取消各自保留第一次应答。作业成功后在 `operation.get` 的 `result` 中取得清单摘要、备份编号、对象数和总字节数。收到 `cancelling` 后继续查询至收尾完成。发布已经完成时，取消返回原成功结果。

异常退出时，尚未进入清单发布阶段的作业按 `PROCESS_INTERRUPTED` 结束。已接受的取消完成收尾。无法判断清单是否发布时，作业保持 `uncertain`。原授权仍有效时，嵌入宿主可通过 `engine.verify_backup_output(session, operation_id, destination)` 在原位置只读核对备份。核对成功返回更新后的作业快照，位置或内容不符时保留未核定状态。若已受理的作业因目录句柄关闭失败而未能结算，工作空间关闭后重试清理只释放原句柄，作业记录由下次打开工作空间时的恢复流程处理。授权、还原和回执的关系见[工作空间备份作业](../design/persistence-transactions.md#工作空间备份作业)。

进入最终备份发布保护段后，同一次暂存清单读回发生 `EIO` 时，若此次完成标记替换调用次数为 0、原暂存对象清理成功且最终 `STORAGE_ERROR` 仍来自此次读回失败，处于 `state=running`、`effect_stage=publishing` 的作业按该错误结算失败。后续输出关闭或清理故障取代原读回错误时沿用原作业核定分支；取消、已结算状态和原受理回执按既有规则处理。

### 从启动器恢复工作空间

恢复前无需打开工作空间。受信本地启动器通过 [`RestoreBootstrap`](workspace-coordination.md#恢复作业与目录授权) 取得原备份与新目录的两项授权，向该连接提交 `workspace.restore`。用 `operation.get` 跟进到终态。中断后用原身份查询，遇到 `uncertain` 先核定原位置。

成功快照中的 `result` 包含恢复编号、原备份及工作空间身份和清单摘要。`integrity=verified` 表示副本已核验，`opened=false` 表示副本尚未打开。需要使用副本时，再为它[单独申请打开授权](workspace-coordination.md#本地目录授权与工作空间打开)。

### 使用存储接口恢复到新目录

存储层内部入口位于 `deskweave.adapters.backup`。调用方传入已选定的本地目录。直接调用这两个函数不创建服务作业。

```python
from deskweave.adapters.backup import backup_workspace, restore_workspace

backup = backup_workspace(workspace, backup_path)
restored = restore_workspace(
    backup_path, new_workspace_path, expected_manifest_sha256=backup["manifestSha256"]
)
```

`backup_workspace` 接收已打开的 `Workspace`。从其事务或请求预算内部调用会被拒绝。备份先固定一个已提交的 SQLite 读快照，数据库复制结束即释放读事务。在途备份最后退出前保留工作空间写锁文件的所有权。关闭工作空间会中止尚未提交的备份。

备份需要 Python 的 [SQLite 序列化接口](https://docs.python.org/3.12/library/sqlite3.html#sqlite3.Connection.serialize)。页数乘以页大小超过 [SQLite 单次分配上限](https://www.sqlite.org/compile.html#max_allocation_size) 2,147,483,391 字节时返回 `LIMIT_EXCEEDED`。峰值内存随数据库快照大小线性增长，序列化时 SQLite 的连续缓冲区和 Python 字节串可能同时占用内存。临时库也可能使用磁盘空间。运行库不支持序列化或分配内存失败时返回 `STORAGE_ERROR`。独立存放的资产和文档按摘要分块复制，不计入数据库序列化上限。

`restore_workspace` 支持格式 8～15 的完整备份。恢复到新目录时保留原数据库版本，成功时 `opened` 为 `false`，注册位置和现有连接不变。首次显式打开格式 8～14 的恢复副本时，Engine 将它升级到格式 15。两个结果中的 `manifestResource` 都相对于所选备份目录，指向同一份 `manifest.json`。提供 `expected_manifest_sha256` 可将恢复绑定到指定清单。省略时仍逐项核对[完整备份格式](../design/storage.md#完整备份格式)及内容一致性。

两个入口都可传入无参 `checkpoint`，在等待工作空间、复制、校验和目录同步期间检查取消或期限。SQLite 单次序列化在调用前后检查取消。回调抛出 `DeskWeaveError("CANCELLED", ...)` 时中止。完成标记暂存并刷新后再检查一次取消，随后重新核对目录和已校验文件，独占发布备份清单或恢复目录的 `workspace.json`。

提交前失败或取消时保留未完成目录，重试另选新目录。标记重命名后若目录同步、身份核验或收尾失败，可能已经存在完整结果。收到 `STORAGE_ERROR` 且 `retry=afterQuery` 时先核对原目标目录、完成标记和内容完整性，再决定是否需要重新执行。

在临时合成工作空间运行 `uv run --frozen python -m unittest tests.engine.test_workspace_backup tests.engine.test_workspace_backup_failures tests.engine.test_pause_backup tests.engine.test_operation_migration tests.engine.test_backup_jobs tests.engine.test_backup_job_recovery tests.engine.test_backup_host tests.engine.test_workspace_restore tests.engine.test_restore_ledger tests.engine.test_restore_restart tests.engine.test_restore_storage -q`，覆盖并发保存、历史版本、恢复后编辑、引用缺失、格式升级、目录替换、取消、回执丢失和进程中断。

## 分层设置

[设置示例](../../examples/engine/settings.py)演示用户修改排队上限、工作空间覆盖和恢复继承。可以在仓库根目录运行 `uv run --frozen python examples/engine/settings.py`。

```python
from deskweave.domain.settings import Settings

settings = Settings("windows")
current = settings.read("workspace")
result = settings.update({
    "scope": "workspace",
    "expectedVersion": current["version"],
    "expectedBaseVersion": current["baseVersion"],
    "updates": [{"op": "set", "key": "runtime.maxQueuedRuns", "value": 4}],
})
print(result["snapshot"]["sources"]["runtime.maxQueuedRuns"])
```

每个 `Settings` 实例在内存中管理一个用户和一个工作空间。平台可选 `windows`、`macos` 或 `linux`。读取 `user` 得到平台默认值和用户覆盖，读取 `workspace` 再叠加工作空间覆盖。上例中新建的两个作用域版本均为 0。

提交前核对本层版本和继承来源的版本。用户层的 `expectedBaseVersion` 为 `None`。工作空间层填写所读快照的 `baseVersion`，即使本层未变，用户层被修改也会返回 `SETTINGS_CONFLICT`。此时重新读取并核对修改。批次中有任一项不合法，整批保留原值。

`{"op": "reset", "key": "runtime.maxQueuedRuns"}` 删除覆盖，恢复继承。设置为与继承值相同的值仍会建立覆盖。上例的独立内存实例重复写入同一覆盖或重置不存在的覆盖时，版本不变。结果按请求顺序列出每一项是否改变和生效方式。修改预览刷新率后，`pending` 指向对应的用户设置版本。

快照列出[设置目录](../../contracts/settings-catalog.json)中的 23 项。内存接口按[批量更新契约](../../contracts/settings.schema.json)可设置或重置其中的 21 项，`storage.runRetentionEnabled` 和 `storage.observationRetentionEnabled` 保持关闭。快捷键按平台检查保留组合与冲突。嵌入式宿主调用 `engine.settings.update(...)` 临时修改设置时，Engine 只在需要时为下次打开[预留版本号](../design/storage.md#提交顺序)，不把临时值写入当前设置表。要跨重启保留排队上限和接管策略，使用[工作空间写入服务](#保存工作空间运行设置)。

## 读取设置

在已打开的工作空间中，用具备 `settings.read` 权限并协商 `platform-settings-v1` 的可信本地连接 `client`（`NativeClient`）查看当前排队上限和来源。

```python
from uuid import uuid4

reply = client.call("settings.read", {"scope": "workspace"}, request_id=uuid4().hex)
if reply["ok"]:
    snapshot = reply["result"]
    key = "runtime.maxQueuedRuns"
    print(snapshot["platform"], snapshot["values"][key], snapshot["sources"][key])
else:
    print(reply["error"]["code"])
```

将 `scope` 换成 `user` 可查看应用工作空间覆盖前的值。两种快照的版本含义和旧客户端兼容方式见[读取设置协议](../interfaces/local-protocol.md#读取设置)。

读取反映当前 Engine 中已经生效的覆盖，包括嵌入式宿主所做的临时修改。重新打开时，Engine 按当前平台默认值、用户层和工作空间中已保存的覆盖计算有效值。若重启会丢失临时修改，工作空间版本可能向前跳。提交新修改前请重新读取两个版本。

## 保存工作空间运行设置

以下示例使用已打开临时工作空间的可信本地 `NativeClient` 连接 `client`。连接已协商 `platform-settings-v1`，并分别具备 `settings.read` 和 `settings.write` 权限。示例先读取两个版本，再用一个批次把排队上限设为 8，并让接管策略恢复继承。

```python
from uuid import uuid4

before = client.call("settings.read", {"scope": "workspace"}, request_id=uuid4().hex)
if not before["ok"]:
    raise RuntimeError(before["error"]["code"])

snapshot = before["result"]
params = {
    "scope": "workspace",
    "expectedVersion": snapshot["version"],
    "expectedBaseVersion": snapshot["baseVersion"],
    "updates": [
        {"op": "set", "key": "runtime.maxQueuedRuns", "value": 8},
        {"op": "reset", "key": "runtime.interruptPolicy"},
    ],
}
update_id = uuid4().hex
reply = client.call("settings.update", params, request_id=update_id)
if reply["ok"]:
    result = reply["result"]
    print(result["snapshot"]["version"], result["activation"])
else:
    print(reply["error"]["code"])
```

服务只接受上述两个键的 `set` 和 `reset`，可以单独修改任一键。每项同时比较内存和已保存的覆盖。例如，宿主已临时将排队上限设为 8，若库中尚未保存该值，上例仍会将它保存并返回 `changed=true`。未指定的临时覆盖不会一并保存。版本冲突时，重新读取并核对差异，再用新请求提交。排队上限在接收新运行时检查，接管策略在准备或无计划直接启动时确定。

应答丢失时，原客户端重连后用 `client.call("request.status", {"requestId": update_id}, request_id=uuid4().hex)` [核对写入回执](../interfaces/local-protocol.md#写入工作空间运行设置)。回执包含提交当时的完整快照和逐键变化，可能与当前设置不同。查看最新值请重新读取。

## 运行排队上限

Engine 同时执行一个根运行，默认允许另外 16 个根运行排队。嵌入式宿主可以在当前 `engine` 实例中把排队上限设为 0。此时已有未完成的运行就不能再接收新运行。

```python
settings = engine.settings
before = settings.read("workspace")
result = settings.update({
    "scope": "workspace",
    "expectedVersion": before["version"],
    "expectedBaseVersion": before["baseVersion"],
    "updates": [{"op": "set", "key": "runtime.maxQueuedRuns", "value": 0}],
})
print(result["snapshot"]["values"]["runtime.maxQueuedRuns"])
```

可用范围是 0～128。重置工作空间覆盖后，新请求继承用户设置。下调上限时保留正在执行和已经排队的运行，直到未完成数低于新容量才接收下一项。容量已满时，`run.start` 返回 `LIMIT_EXCEEDED`。详见[运行准入与重放](run-plans.md#原子接收与重放)。

## 运行接管策略

未指定 `interruptPolicy` 时，`run.prepare` 和不带计划的 `run.start` 使用当前工作空间的 `runtime.interruptPolicy`。工作空间未覆盖时继承用户值，两层都未设置时为 `pause`。可通过[工作空间运行设置](#保存工作空间运行设置)保存此项，也可以由嵌入式宿主临时修改。

Engine 将策略写入运行快照并随 `lease.acquire` 传给 Agent。当前[测试后端](../../rust/platform-api/src/fake.rs)提供合成的普通操作信号。原生后端尚未接入普通物理输入监听。

| 策略 | Agent 收到合成的普通操作信号时 |
|---|---|
| `pause` | 在输入事件边界暂停，段间也会检查并释放已登记的按住输入 |
| `ignore` | 不因该操作暂停 |

两种策略都保留[失焦、按住冲突、锁屏、权限变化、停止和急停](../design/execution.md)处理。单次 `input.submit` 始终使用 `pause`。

要让某次运行始终采用 `pause`，在准备时明确指定。以下 `params` 为已保存的逻辑流程启动参数，`client` 为具备该流程运行权限的 `NativeClient`。

```python
from uuid import uuid4

request = {**params, "interruptPolicy": "pause"}
prepared = client.call("run.prepare", request, request_id=uuid4().hex)
if prepared["ok"] and prepared["result"]["valid"]:
    start = {**request, "planId": prepared["result"]["planId"]}
    start_id = uuid4().hex
    accepted = client.call("run.start", start, request_id=start_id)
```

准备计划固定接管策略。用 `planId` 启动时可以省略策略，显式指定时必须与计划相同。若想改用另一策略，须重新准备。排队上限仍在实际接收时核对。断线后用 `start_id` [核对原请求](../interfaces/local-protocol.md#幂等与外部效果)。

## 测试时钟

服务功能测试通过 `EngineCase.make_engine()` 注入可控的墙上时间与单调时钟，重开工作空间沿用同一时钟来源。容量、分页、内容和持久化用例按数据与状态断言；超时用例显式推进单调时钟，检查截止前、截止点、回滚和恢复。并发用例通过锁竞争事件确认第二个请求已经等待，再推进第一个请求的预算。查询响应阶段的回归覆盖首屏与续页、结果校验与完整响应编码，并核对快照及游标回滚、配额恢复与原游标重试。

运行耗时按[性能预算](../quality/verification.md#性能预算)使用真实单调时钟单独测量，记录平台、数据量及耗时分布。

## 方法范围

| 方法 | 当前行为 |
|---|---|
| expression.preview | 复合值、全部已定义运算、短路、路径、类型和容量校验；限可信本地编辑会话 |
| workflow.save | 从内嵌模型或 modelRef 保存流程；版本比较、不可变内容和重复请求去重 |
| workflow.read | 读取指定版本；支持 auto、inline 和 resource，协商后大于 256KiB 的模型默认资源化 |
| workflow.validate | 校验格式、节点、出口、入口、可达性、图环、目标槽、资源类型和参数默认值 |
| workflow.revisions | 固定快照中的历史版本分页 |
| draft.read / draft.write / draft.discard | 在[本地文档会话](#本地编辑草稿)中分页读取、按编辑代次保存或丢弃草稿 |
| workspace.open | [启动器连接](workspace-coordination.md#本地目录授权与工作空间打开)兑换一次性目录授权，返回工作空间身份、描述文件格式与业务权限 |
| workspace.catalog | 流程、资产与运行目录的名称、状态筛选，以及排序和分页 |
| query.read / query.close | 诊断、运行准备需求、运行帧与副作用集合筛选、稳定序号、总数、快照和释放 |
| workspace.backup | 用原会话的一次性目录授权登记备份作业，返回作业编号 |
| workspace.restore | [启动器恢复连接](workspace-coordination.md#恢复作业与目录授权)消费两项独立选择，登记恢复到新目录的作业 |
| operation.get / operation.cancel | 以原客户端及授权版本在工作空间中查询或取消备份和单次输入，在启动器恢复连接中查询或取消恢复 |
| request.status | 按原请求 ID 查询[所属会话可访问的原回执](#原请求回执的查询入口) |
| content.begin / content.write / content.seal | 预留容量、顺序分块上传、校验编码与摘要、按用途封存 JSON |
| content.discard | 按 uploadId 或 resourceId 释放当前会话的临时内容；参数互斥、重复释放幂等 |
| asset.read | 固定资产版本的范围读取，返回带摘要和期限的私有资源 |
| asset.references | 按资产或版本分页[查询引用](assets.md#引用查询与删除)，返回头版本、全部使用关系数与不可见关系数 |
| asset.delete | 核对当前版本和全部使用关系，删除整个资产、释放名称并返回已删除的版本数 |
| resource.read | 按偏移读取最多 192KiB；返回整段资源摘要与实际块长度 |
| target.select | Engine 为可信本地会话兑换[目标选择能力](../interfaces/local-protocol.md#本地目标选择)，返回目标令牌、名称、类型和期限，桌面与单屏选择还返回拓扑 |
| input.submit | 向合成窗口提交[单次键鼠动作或固定版本轨迹](#单次窗口输入)，或在另获授权的[合成桌面和单屏定点点击](#合成桌面和单屏定点点击)，取得租约后返回作业编号 |
| run.prepare | 校验流程与依赖，可从[指定节点](run-plans.md#指定节点启动)检查初值、目标和可达动作，返回限时计划、需求与诊断查询集合 |
| run.start | 核验计划时效、版本漂移与未完成运行配额后排队或启动运行并记录请求回执 |
| run.pause / run.resume / run.stop | 使用控制版本和请求回执暂停、继续或停止运行，有桌面租约时核对原 Agent |
| run.resume.prepare / run.resume.discard | 本地控制会话准备或取消[继续计划](execution-core.md#原租约暂停与继续) |
| run.snapshot | 读取运行状态、继续条件、输入清理结果、控制与数据版本、末事件序号及调用帧和[输入效果查询集合](execution-core.md#输入段与回执) |
| emergency.stop | 按 `desktop.stop` 权限请求当前桌面的全局急停，返回锁定代次和清理结果 |
| emergency.status | 按 `desktop.stop` 权限读取当前桌面 Agent 的急停状态、代次、清理结果和人工接管标志 |
| debug.variables.read | 读取运行或帧作用域的脱敏变量快照，超限明文按协商导出为私有资源 |
| event.subscribe / event.read / event.unsubscribe | 建立事件订阅、按实例 epoch 与序号分页读取增量事件及退订关闭 |
| system.capabilities | 返回平台标识、组件版本、已实现动作、有界容量；会话协商 `platform-capabilities-v1` 且已连接 Agent 时透传并复验 `desktop` 能力摘要 |
| settings.read | 具备读取权限的可信本地会话[查看用户或工作空间设置](#读取设置)，取得有效值、来源、覆盖项、版本和待生效项 |
| settings.update | 具备写入权限的可信本地会话[保存或重置工作空间的排队上限和接管策略](#保存工作空间运行设置)，取得提交时的快照、逐键变化和生效方式 |
| desktop.topology | 可信本地会话[读取显示拓扑](#读取显示拓扑)，取得当前版本、坐标空间和显示区域 |

`workflow.save` 固定图像、轨迹和子流程的正式版本，核对依赖内容与完整授权范围；存储接口、复制规则和容量见[资产版本与流程依赖](assets.md)。`trajectoryEdit` 封存完整轨迹 JSON，由资产编辑应用服务进行时长与正式版本提交。方法与参数见[本机协议](../interfaces/local-protocol.md)。

### 原请求回执的查询入口

`request.status` 以 `params.requestId` 指向原请求，按当前入口核对该回执的访问条件。

- **工作空间业务连接**：在已认证的工作空间按原客户端查询 `workspace.open`、`workflow.save`、`asset.delete`、`target.select`、`workspace.backup`、`input.submit` 和后两类作业的 `operation.cancel`，以及 `run.start`、`run.pause`、`run.resume`、`run.stop`、`run.resume.prepare`、`run.resume.discard`。两种继续计划回执还要求原本地会话。
  - **[设置写入](#保存工作空间运行设置)**：查询 `settings.update` 要求原客户端、原授权版本及具备 `settings.write` 的可信本地会话。回执保存提交时的设置快照和逐键变化；读取当前配置使用 `settings.read`，读取权限独立授予。
  - **[全局急停](../interfaces/local-protocol.md#幂等与外部效果)**：查询 `emergency.stop` 要求原客户端仍持原授权版本和 `desktop.stop` 权限。读取当前桌面的急停状态使用 `emergency.status`。
- **[启动器恢复连接](workspace-coordination.md#恢复作业与目录授权)**：原客户端持有效的原授权版本，查询 `workspace.restore` 和该类作业的 `operation.cancel` 回执。
- **[本地文档会话](#本地编辑草稿)**：原客户端在原授权版本下，通过绑定原流程与原编辑分支的文档会话查询 `draft.write` 或 `draft.discard` 回执。分支成功丢弃后，同一客户端和授权版本的同流程新文档会话也可查询该次 `draft.discard` 回执。

[工作空间打开连接](workspace-coordination.md#本地目录授权与工作空间打开)只接受 `workspace.open`；查询打开回执使用原稳定客户端的工作空间业务连接。

## 本地编辑草稿

M1 的嵌入式宿主通过 `engine.open_document(session, workflow_id, *, editor_id=None, read_only=False, revalidate=None)` 取得文档会话。宿主先核验窗口身份，传入具有 `workflow.write` 且覆盖该流程的本地会话。可用无参回调 `revalidate` 在窗口授权失效时抛出异常。草稿方法只通过文档会话调用，通用 `Engine.dispatch` 不提供 `draft.*`。

新窗口省略 `editor_id`，从 `document.editor_id` 取得新分支标识。下例把尚未输入完整的源码保存为第一份草稿，此时还没有有效模型。

```python
from uuid import uuid4

with engine.open_document(session, workflow_id) as document:
    request_id = uuid4().hex
    params = {
        "workflowId": workflow_id,
        "editorId": document.editor_id,
        "expectedEditVersion": None,
        "editVersion": 1,
        "baseRevision": None,
        "source": {"kind": "inline", "text": '{"name":'},
        "lastValidModel": None,
        "modelEditVersion": None,
    }
    confirmed = None
    for event in document.save_draft(params, request_id=request_id):
        if event["kind"] == "write":
            reply = event["reply"]
            if reply["ok"]:
                confirmed = reply["result"]
        else:
            observation = event["observation"]
            if observation["receiptCheck"] == "matched":
                confirmed = observation["snapshot"]
    if confirmed is not None:
        print("已确认编辑代次", confirmed["editVersion"])
```

后续写入用已确认代次作为 `expectedEditVersion`，提交更大的 `editVersion`。源码有效时，`lastValidModel` 的内嵌值采用 `{"kind":"inline","value":model}`，`model` 包含 `source`、`definition` 和 `dependencies`，`modelEditVersion` 等于本次代次。源码无效时保留最后有效模型及其原代次。旧代次写入返回 `REVISION_CONFLICT`。放弃分支用 `draft.discard` 核对已确认代次，迟到的写入不能重建该分支。字段和诊断见[草稿协议](../interfaces/local-protocol.md#编辑草稿的持久化)。

宿主在执行原文档授权检查的同一线程消费 `document.save_draft(params, request_id=..., deadline_ms=30000, receipt_deadline_ms=2000)`。首个 write 事件是正常原写回复；若错误的 receiptAction 为 verifyOriginal，下一次迭代由文档入口自动用独立读预算核对同一请求键并交付 receipt 事件，不再次调用写入处理器。关闭文档、关闭会话、关闭 Engine、撤权、授权回验拒绝、登记变化、调用者仍处于外层事务或预算、期限或在其它线程继续消费时，分别按实际原因结束该次核对；提前结束迭代时关闭它，未消费的读取在其期限后失效。宿主呈现各回复的 message；独立读取的说明使用该次实际结果及可取得的原生错误类别和数值。只有真实提交结果才更新确认的编辑代次，发生在确认期间的其它编辑保持未保存。完整示例见[草稿保存](../../examples/engine/draft.py)。

恢复时沿用真实认证的原客户端身份和仍有效的原授权版本。通过 draft.read 传 editorId=null 分页列出分支，选定后以原 editor_id 重新打开。同一分支只能有一个写入窗口，其他窗口可用 read_only=True 查看。低层 document.call 与 draft.write 的原预算不因后续读取延长。真正丢失通信回复时，仍合法的原文档由宿主以原 requestId 调用已有 request.status；不可凭新默认客户端、旧编辑身份或授权版本取得旧回执。相同请求 ID 和参数在已有回执时获得原应答。通过原回执确认保存后，用 draft.read 取得当前分支和当前窗口的资源，不把旧资源描述重新当成句柄。

大内容按[私有分块规则](../design/persistence-transactions.md#内容通道与字节校验)上传。用 `document.begin(role, length, sha256)` 为 `source` 或 `model` 取得上传编号，再用 `document.write(upload_id, offset, data)` 依次写入 UTF-8 字节。单块最多 4 MiB，原文和模型合计最多 32 MiB。把 `document.seal(upload_id)` 返回的引用放入对应字段。闲置上传 60 秒后过期，主动释放用 `document.discard_upload(upload_id)`。读取快照用 `document.read(resource_id, offset=0, length=4194304)`，返回指定区间的字节。快照资源只在原文档会话内读取，不能通过通用 `resource.read` 获取。

[草稿用例](../../tests/engine/test_drafts.py)演示原文和模型恢复、分支冲突、资源读取与[资产删除保护](assets.md#引用查询与删除)。

## 读取显示拓扑

在已打开的工作空间中，用可信本地连接 `client`（`NativeClient`）查询 Agent 当前可见的显示区域。嵌入式宿主须在工作空间事务和请求预算外调用。查询只读，不授予输入、采集或录制权限。

```python
from uuid import uuid4

reply = client.call("desktop.topology", {}, request_id=uuid4().hex)
if reply["ok"]:
    topology = reply["result"]
    print(topology["version"], topology["coordinateSpace"])
    for display in topology["displays"]:
        size = display.get("pixelSize") or display["bounds"]
        print(display["displayId"], size["width"], size["height"])
else:
    print(reply["error"]["code"])
```

Windows、macOS 和 Linux X11 后端可只读枚举活动显示拓扑。布局或会话变化后拓扑版本更新。Wayland 枚举和原生显示选择尚未接入。带 `test-authority` 的 Agent 在 `--test-topology-desktop` 和 `--test-display-click` 两种测试模式下使用[合成双屏拓扑](../../examples/platform/macos-topology.json)。该示例使用屏内像素，会话需协商 `display-coordinates-v1`。两种坐标格式及查询错误见[本地显示拓扑](../interfaces/local-protocol.md#本地显示拓扑)。

## 选择桌面或单屏

使用 `--test-topology-desktop` 和已协商 `display-coordinates-v1` 的本地连接。每项选择授权只能兑换一次。

| 测试授权 | 目标 | 返回的显示区域 |
|---|---|---|
| `topology-grant-desktop` | `desktop` | `main` 和 `left` |
| `topology-grant-display-main` | `display` | `main`，3024 × 1964 像素 |
| `topology-grant-display-left` | `display` | `left`，1920 × 1080 像素 |

```python
from uuid import uuid4

selection_id = uuid4().hex
reply = client.call(
    "target.select", {"selectionGrant": "topology-grant-display-left"}, request_id=selection_id
)
if reply["ok"]:
    target = reply["result"]
    screen = target["topology"]["displays"][0]
    print(target["kind"], screen["displayId"], screen["layoutBounds"]["x"])
else:
    print(reply["error"]["code"])
```

示例输出 `display left -1920`。单屏保留原有布局坐标和像素变换。若选择后断线，原客户端用同一授权重连并重新协商坐标能力，按原请求 ID [查询选择结果](../interfaces/local-protocol.md#幂等与外部效果)。

```python
status = client.call("request.status", {"requestId": selection_id}, request_id=uuid4().hex)
if status["ok"]:
    receipt = status["result"]
    print(receipt["state"])
    if receipt["state"] == "finished" and "targetToken" in receipt["result"]:
        target = receipt["result"]
else:
    print(status["error"]["code"])
```

这些授权只提供选择和拓扑查询。即使会话具有 `desktop.input`，也不能凭上述选择令牌点击。

## 合成桌面和单屏定点点击

另用 `--test-display-click` 启动测试 Agent。可信本地客户端需要 `desktop.input` 权限并协商 `display-coordinates-v1`。选择全部显示屏使用 `click-grant-desktop`。只授权左屏或主屏时，分别使用 `click-grant-display-left` 或 `click-grant-display-main`。这些一次性授权只允许向所选区域提交 `pointer.click`。

下例点击左屏中心。左屏在桌面布局中的横坐标为 −1920，但 `displayPixels` 从该屏左上角计数，无需加减布局偏移。输入槽固定为 `main`，屏幕由 `position.displayId` 指定。

```python
from uuid import uuid4

selection = client.call(
    "target.select", {"selectionGrant": "click-grant-display-left"}, request_id=uuid4().hex
)
if selection["ok"]:
    selected = selection["result"]
    request_id = uuid4().hex
    params = {
        "intentId": uuid4().hex,
        "targetToken": selected["targetToken"],
        "operation": {
            "id": "center",
            "title": "点击左屏中心",
            "action": "pointer.click",
            "params": {
                "target": "main",
                "position": {
                    "kind": "point", "space": "displayPixels", "displayId": "left",
                    "x": 960, "y": 540,
                },
                "button": "left", "clicks": 1, "intervalMs": 0,
            },
            "on": {},
        },
    }
    reply = client.call("input.submit", params, request_id=request_id)
    if reply["ok"]:
        job = {"operationId": reply["result"]["operationId"]}
        snapshot = client.call("operation.get", job, request_id=uuid4().hex)
```

左屏像素范围为 `0 ≤ x < 1920`、`0 ≤ y < 1080`。越界返回 `INVALID_ARGUMENT`，使用左屏令牌点击主屏返回 `RESOURCE_DENIED`。收到 `DISPLAY_TOPOLOGY_CHANGED` 后须重新选择。查询、取消与断线核对沿用[单次输入作业](#单次窗口输入)的规则。普通流程和轨迹回放仍使用窗口目标。

## 窗口输入流程

当前实现通过带 `test-authority` 的测试 Agent 和 `--test-emergency-desktop` 合成桌面运行窗口输入流程。[端到端测试](../../tests/engine/test_run_text_agent.py)使用预登记的合成窗口。生产桌面的原生窗口选择器和键鼠输入后端尚未接入这条路径。

1. 受信宿主连接 Agent，以已认证的本地会话调用 `target.select`。用返回的 `targetToken` 填入 `targets` 中与流程定义同名的窗口槽，例如 `editor`。
2. 调用 `run.prepare` 查看前置要求和诊断，确认 `valid=true` 后，向 `run.start` 传入原参数和 `planId`。也可省略准备，直接从流程入口启动。两种方式都检查流程范围、`workflow.read`、`run.execute`、`desktop.input` 及依赖所需权限。
3. 按接收结果中的 `runId` 查询 `run.snapshot`。使用 `effectsQuery.collectionId` 调用 `query.read`，查询种类为 `runEffects`。段状态 `sent` 表示 Agent 已完成发送，目标应用的结果需另行核实。

若普通运行因连接中断而进入 `interrupted`，Engine 在重新接入原 Agent 后会[自动核对未确认的输入段](execution-core.md#输入段与回执)。核对在后台进行。再次调用 `run.snapshot`，用新快照的 `effectsQuery.collectionId` 查看最新结果。旧查询集合保留原来的内容，运行仍显示为已中断。

具备 `desktop.input` 的本地会话持有有效窗口绑定且 Agent 连接可用时，`system.capabilities.actions` 才列出键盘动作 `keyboard.text`、`keyboard.chord`、`keyboard.down`、`keyboard.up` 和指针动作 `pointer.click`、`pointer.move`、`pointer.drag`、`pointer.delta`、`pointer.scroll`、`pointer.button`。同时具有 `asset.read` 权限的会话还会看到 `input.trajectory`。实际启动还要通过[桌面急停检查](execution-core.md#桌面急停)。

关闭 Engine 时，调度器和单次输入服务停止接收输入，备份作业收到取消通知。Engine 先用原 Agent 连接处理单次输入的租约释放，再关闭连接、结束运行并等待备份线程退出。即使文件复制仍在等待，已排队的窗口动作也不会开始。各项收尾期间工作空间保持打开。

[合成窗口示例](../../tests/engine/test_window_actions.py)按顺序执行四个节点。组合键按下 Shift 和 A 后逆序松开，指针移至 (120, 75)，在该点双击，再用 32 毫秒向右拖拽 48 个物理像素。四个节点共用一个窗口槽和一份桌面租约，分别产生可查询的输入段回执。流程共有 19 个输入事件。若上限为 18，前三个节点仍会完成，拖拽在按下按钮之前被拒绝。

如果需要按住修饰键拖动，可在同一窗口依次执行 `keyboard.down`（ShiftLeft）、`pointer.button`（left、down）、`pointer.delta`（dx 为 -12、dy 为 8、durationMs 为 0）、`pointer.button`（left、up）和 `keyboard.up`（ShiftLeft）。随后可用 `pointer.scroll` 发送水平和垂直滚动量。按住期间暂停会释放实际按键和按钮，继续前需在本地确认[恢复计划](execution-core.md#原租约暂停与继续)。

双击间隔中暂停时，首次点击已经完成。继续计划列出需要恢复的指针位置。用户在本地确认后，Agent 恢复原窗口和坐标，只执行余下的一次点击。

## 单次窗口输入

可直接向合成窗口发送一次输入，无需保存或启动流程。使用上方的测试 Agent，在已打开的工作空间中以具有 `desktop.input` 的可信本地客户端调用 [`target.select`](../interfaces/local-protocol.md#本地目标选择)。下面的 `client` 是该业务连接，`selected` 是选择成功后返回的 `result`。为这次操作保留请求 ID 和 `intentId`。

```python
from uuid import uuid4

request_id = uuid4().hex
params = {
    "intentId": uuid4().hex,
    "targetToken": selected["targetToken"],
    "operation": {
        "id": "greet",
        "title": "输入问候",
        "action": "keyboard.text",
        "params": {"target": "main", "text": "你好", "intervalMs": 0},
        "on": {},
    },
}
reply = client.call("input.submit", params, request_id=request_id)
if reply["ok"]:
    job = {"operationId": reply["result"]["operationId"]}
    query = client.call("operation.get", job, request_id=uuid4().hex)
    if query["ok"]:
        snapshot = query["result"]
```

- 选择[窗口输入流程](#窗口输入流程)支持的一个动作。表达式在空上下文求值，输入事件数按流程动作的规则计算，上限为 100,000。作业受原请求的 `deadlineMs` 和窗口授权期限约束，续租不会延长这两个期限。`NativeClient.call` 发出的请求最长为 30,000 毫秒。桌面忙时直接返回 `DESKTOP_BUSY`，不排队。
- 回放 `input.trajectory` 另需 `asset.read`。例如 `operation.params.trajectory` 为 `line` 时，设置 `params["trajectoryVersions"] = {"line": asset_version}`，其中 `asset_version` 是已授权的固定版本。只接受不带 `source` 的轨迹，省略 `displayMapping` 或使用 `{"mode":"original"}`。详见[合成窗口轨迹回放](execution-core.md#合成窗口轨迹回放)。
- 首次查询的 `snapshot["state"]` 可能仍为 `running`，可用新的查询 ID 继续查询同一作业。状态为 `succeeded` 时，从 `snapshot["result"]` 取得 `intentId`、临时 `runId` 和输入段 `receipt`。`failed`、`cancelled` 和 `uncertain` 的原因见 `snapshot["error"]`。临时运行不进入运行目录，不使用 `run.snapshot`。回执中的 `sent` 表示 Agent 已完成发送，目标应用是否接受输入仍需单独核对。
- 需要取消时，用新的请求 ID 调用 `operation.cancel`，参数与 `operation.get` 相同。收到 `cancelling` 后继续查询。已发送的输入不能撤回，发送完成且清理已确认时作业仍可成功。若中途只发出部分事件，即使租约已释放，作业也可能保持 `uncertain`。
- 断线后用原客户端身份、授权版本和权限重连，以 `{"requestId": request_id}` 调用 `request.status`，再按 `operationId` 核对原作业。不要换请求 ID 重发动作。原窗口授权过期不影响已登记作业的查询。[原请求回执](../interfaces/local-protocol.md#幂等与外部效果)与[中断核定](../design/persistence-transactions.md#单次输入作业)分别说明准入和最终效果。

单次输入收尾时释放按住的键和按钮。组合键可用 `keyboard.chord`，需要跨节点保持按住状态时使用同一窗口的流程或完整轨迹。[合成窗口用例](../../tests/engine/test_input_agent.py)演示释放、忙碌拒绝、固定版本与回包丢失后的核对。

## 服务调用

`Workspace(path, create=True)` 只在空目录创建工作空间；已有工作空间使用 `Workspace(path)`。实例持有操作系统文件锁，关闭且在途备份退出后释放；同一目录的别名解析到相同位置。数据库事务与内容发布分开，文件写入失败或提交前超时不会更新流程头版本。

`Engine.open_session` 由受信启动器或适配器调用，传入已认证的稳定客户端身份、权限、流程范围和已协商的 `capabilities`。使用内容传输时传入 `capabilities={"contentRefsV1"}`；能力选择独立于用途权限。`ConnectionAuthority` 与 `ClientConnection` 实现[连接认证](../interfaces/connection.md)，验证票据和双向应答后调用此入口，并传入 `authorization_version`；原生适配器提供已核验对端身份。网络消息不能创建会话或覆盖这些字段。`dispatch` 使用会话身份和公共消息信封；连接的 `authorize` 回调覆盖解析、处理、提交检查和响应编码。返回值符合公共响应契约。

`local=True` 仅用于已经完成本地窗口身份核验的调用方。表达式预览、显示拓扑查询、目标选择、单次输入、继续计划准备与取消均限本地会话调用。其他入口对相同业务参数调用相同方法处理器。`revoke_client` 关闭该客户端全部会话、查询与临时内容并撤销目标绑定，`close` 释放 Engine 与工作空间。单个临时文件关闭失败时仍清理其余资源及会话，随后向调用方报告存储异常。

内容上传与读取结果分别使用每工作空间 16 项、64MiB 的容量池，单项原始字节和规范编码各不超过 32MiB；流程保存按完整模型计数，命令字段单独计入 1MiB 控制帧。暂存与封存各有最多 60 秒的期限。同一会话重复读取相同流程内容复用原资源和期限，读取完成或取消后调用 `content.discard({resourceId})`。会话关闭与撤权释放全部临时内容；过期内容不可访问，在后续资源准入或访问时回收。完整的权限、重传、期限和摘要规则见[内容传输](../interfaces/content-transfer.md)。

引用保存使用原始 `modelRef` 参数识别重复请求，已成功的保存可在引用释放、到期或 Engine 重启后重放；同一请求键换引用返回 `REQUEST_CONFLICT`。引用内容仍执行流程身份、静态校验、版本比较与原子保存，失败不会发布流程版本。

集合游标绑定会话、权限代次、筛选、排序和每页数量。目录与版本查询固定 SQLite 版本序号，使用索引和最后排序键读取 pageSize+1 条匹配记录；诊断页共享来源集合。快照保存查询条件、版本上界和期限，游标保存最后实际返回的位置。查询默认五分钟到期，诊断页不超过来源集合期限；每个会话最多八个快照，工作空间最多三十二个。

`workflow.validate` 的内嵌定义接受 JSON 对象；缺少必填字段、字段类型错误及未知字段通过 `WORKFLOW_SCHEMA` 诊断返回，`fieldPath` 定位字段；已知 action 使用对应动作分支，嵌套参数、缺失必填项和未知字段各自定位，未知动作定位 action。结构与语义诊断共用节点归属规则：节点身份符合公共 nodeId 定义且在当前流程中唯一时填写 nodeId；流程级诊断、节点集合类型错误以及缺失、无效或重复的节点身份均不填写 nodeId。fieldPath 始终定位实际出错位置。请求参数、JSON 类型、大小和深度仍在入口校验。合法流程身份继续检查流程访问范围；缺少或非法身份的草稿只检查客户端提交的内容，诊断归提交会话所有。

动作的 Value 根由公共 Schema 解析，使用与 expression.preview 相同的 AST 校验；参数对象和输入、返回值映射作为字段容器。深度或运算节点超限分别返回 AST_DEPTH、AST_NODES 诊断，fieldPath 由 Value 根位置和相对表达式路径共同组成。所有字段路径使用完整 RFC 6901 JSON Pointer，空字符串定位文档根；查询页放不下单条诊断时返回 QUERY_ITEM_TOO_LARGE。

诊断来源集合独立限额为每会话八个、工作空间三十二个，包含空诊断结果。容量满时按创建次序淘汰没有活动查询快照的旧集合；会话达到限额时只淘汰本会话的旧集合。仍被查询占用的集合保持到期时间与成员，全部占用时返回 `LIMIT_EXCEEDED`。`query.close({collectionId})` 释放诊断集合及其全部分页；`query.close({snapshotId})` 只释放指定快照。两种关闭方式互斥且幂等。编辑器替换校验结果时按集合关闭旧结果，断开和撤权释放会话全部结果。

通用 JSON 编解码检查数据类型、Unicode、数值、嵌套深度与字节预算，容器成员通过逐层迭代检查。字段容量使用对应 Schema：流程资源最多 10,000 项、变量映射最多 1,000 项；内嵌定义的容量错误通过 workflow.validate 返回字段诊断。表达式单个文本的 256KiB UTF-8 预算由求值入口和结果检查显式执行。

请求预算覆盖处理器、结果校验和完整响应编码。表达式预览取 `deadlineMs` 与一秒的较小值；JSON 文本处理、数组成员与对象字段解析、规范编码、Schema 关键字及跨资源引用验证均在处理过程中检查剩余预算；保存引用解析、工作空间对象读取及结果校验使用同一请求预算。表达式求值和流程遍历继续检查剩余预算，截止时间错误由入口直接返回。超时返回 `DEADLINE_EXCEEDED`；保存已提交而响应超时时，通过原请求身份查询保存结果。完整响应超过 1MiB 返回 `LIMIT_EXCEEDED`，错误响应不携带原成功结果。

表达式预览的完整参数和结果各限 256KiB，目录、版本和诊断查询的完整结果也限 256KiB。预算从方法 Schema 的 `x-maxUtf8Bytes` 读取，保留 `$ref` 同层注解。分页在达到字节上限前结束本页，游标从最后返回项之后继续；单项放不入页面时返回 `QUERY_ITEM_TOO_LARGE`。实际游标位置合计最多一百万条。

工作空间数据库使用格式 15。首次打开格式 1～14 时，Engine 独占工作空间，在同一事务中升级表和索引，保留已有流程、运行、作业及回执。新增的工作空间设置初始版本为 0，没有显式覆盖。升级失败会回滚，排除故障后可以重新打开。升级成功后，最高支持格式 14 的 Engine 会以 `SCHEMA_UNSUPPORTED` 拒绝打开该库。详见[存储设计](../design/storage.md#提交顺序)。

Engine 启动时把未完成的运行标为 `interrupted`，取消未完成帧，保留已提交的结果和原请求回执。目标绑定、临时计划、查询、变量快照与事件订阅失效。旧租约的释放结果尚未确认时，新输入受到限制，纯逻辑流程仍可启动。重连条件见[运行服务的桌面急停处理](execution-core.md#桌面急停)。

表达式计算错误统一为 `INVALID_ARGUMENT`，具体原因与相对 Value AST 的路径段分别位于 `details.reason`、`details.expressionPath`；容量错误为 `LIMIT_EXCEEDED`，时间耗尽为 `DEADLINE_EXCEEDED`。位置字段保留含斜线、波浪线和 Unicode 的对象键；客户端不按错误消息文本识别类型。

表达式相等按 JSON 类型和值比较，对象键顺序不影响结果；数值 `1` 与 `1.0` 相等，布尔值与数值分别比较。表达式按 UTF-16 代码单元计算文本长度，按成员数计算数组长度。`keyboard.text` 的输入事件预算单独按 Unicode 标量计算。路径读取与 `$literal` 返回的数据不会再次作为表达式执行。

运行计划准备、原子接收和内部持久化接口见[运行计划与持久化基础](run-plans.md)。

纯逻辑动作、[窗口输入动作](execution-core.md#窗口输入动作)、协作调度、变量版本和错误恢复见[执行内核](execution-core.md)。
