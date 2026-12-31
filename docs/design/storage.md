# 数据与一致性设计

## 存储布局

程序目录只保存版本化二进制与资源。用户配置和 Agent 最小操作账位于用户应用数据目录。工作空间采用本地目录：

```text
workspace/
  workspace.json
  data/workspace.db
  objects/sha256/
  staging/
  recovery/
  exports/
```

workspace.json 保存格式版本、工作空间身份和创建信息，不保存凭据。活动 SQLite 数据库使用本地文件系统；网络盘和同步目录可作为导入导出位置，不作为首期活动库位置。

## 逻辑表

| 表 | 主要字段及约束 |
|---|---|
| workflow | id、name、head_revision、archived_at |
| revision | id、workflow_id、parent_id、definition_hash、dependency_manifest_hash、created_at、sequence、name_key、valid_until；目录版本有效区间与头版本同事务更新 |
| draft | editor_id、workflow_id、owner_principal、authorization_version、base_revision、edit_version、source_hash、model_hash、model_edit_version、validation_state、diagnostics_hash、saved_at；editor_id+workflow_id 唯一 |
| draft_tombstone | editor_id、workflow_id、owner_principal、authorization_version、discarded_version、request_key、discarded_at、retain_until；防止旧写入复活已放弃草稿 |
| draft_asset_ref | workflow_id、editor_id、asset_version，按分支和资产版本去重 |
| draft_workflow_ref | workflow_id、editor_id、target_revision，按分支和子流程版本去重 |
| editor_layout | editor_id、workflow_id、layout_version、layout_hash、updated_at；包含节点位置、视口和折叠状态 |
| asset | id、kind、name、current_version |
| asset_tombstone | asset_id、current_version、removed_version_count、deleted_at。每个已删除资产保留一行，阻止复用原标识 |
| asset_name_claim | namespace、name_nfc、asset_id；前两项唯一，登记与资产同事务 |
| asset_version | id、asset_id、content_hash、byte_length、media_type、metadata、name、name_key、sequence、valid_until；轨迹 source 随内容保存 |
| blob_chunk | content_hash、position、sha256；前两项唯一，用于范围读取的完整性校验 |
| revision_asset_ref | revision_id、asset_version；唯一直接引用，外键保护版本 |
| revision_workflow_ref | revision_id、target_revision；唯一直接引用，外键保护版本 |
| recording_session | id、owner_client_id、source_hash、topology_version、state、control_version、event_count、duration_us、partial、reason；控制录制与分段收尾 |
| object_ref | owner_kind、owner_id、content_hash；受引用对象不回收 |
| run | id、workflow_id、revision_id、snapshot_hash、owner_client_id、authorization_ref、authorization_version、state、control_version、data_version、last_seq、root_frame_id、detached、active_ms、wall_deadline、cleanup |
| run_input_lease | run_id、agent_epoch、lease_id、generation、cleanup。每个运行保留一项关联，未取得授予回执时租约标识与代次同时为空 |
| frame | id、run_id、parent_id、workflow_id、revision_id、state、node_id、state_hash、outputs_hash；根调用与父调用均限定在同一运行 |
| run_workflow_ref / run_asset_ref | run_id 与具体流程或资产版本；唯一强引用与反向索引 |
| run_event | run_id、seq、kind、occurred_at、payload_hash；run_id+seq 唯一 |
| workspace_settings | id 固定为 1。version 为最后一次公共写入的工作空间版本，restart_version 为下次初始化 Engine 时使用的版本。max_queued_runs 和 interrupt_policy 为空时继承对应设置 |
| command_receipt | client_id、request_id、method、subject_kind、subject_id、authorization_ref、authorization_version、payload_hash、result、created_at、retain_until。前两项唯一，subject_kind/subject_id 绑定工作空间、设置、流程、运行或作业 |
| operation | id、method、workspace_id、owner_client_id、authorization_ref、authorization_version、params_hash、state、state_version、effect_stage、checkpoint_hash、result_hash、error_hash、cancel_requested_at、created_at、finished_at。备份使用 backup_id 和 output_ref，单次输入使用 run_id、intent_id、segment_id 和可选的 asset_version |
| object_event | scope、object_id、seq、kind、payload_hash、occurred_at；scope+object_id+seq 唯一 |
| effect_intent | sequence、segment_id、run_id、agent_epoch、lease_id、generation、payload_hash、node_id、attempt、target_version、state、agent_receipt。segment_id 在工作空间内唯一，Agent 未给出目标版本时 target_version 为空 |
| run_effect_version | segment_id、version、state、valid_until。与调用帧共用运行数据版本，当前记录的 valid_until 为空 |
| model_connection | id、head_version、updated_at |
| model_connection_version | connection_id、version、endpoint、model、key_mode、options_hash、credential_ref、created_at；connection_id+version 唯一 |
| credential_binding | ref、workspace_id、generation、state、prepared_by_request、retired_at、revoked_at；仅存引用与状态 |
| connection_change | request_key、connection_id、expected_head、new_version、credential_ref、phase；记录配置准备与收尾 |
| observation_session | id、owner_client_id、owner_session_id、authorization_ref、detached、target_ref、target_generation、connection_id、connection_version、plan_hash、state、control_version、checked_count、active_operation_id、baseline_id、baseline_feature_hash、last_seq、started_at、deadline_at、stopped_at、reason |
| observation | id、session_id、operation_id、run_id、connection_id、connection_version、checked_at、captured_at（可空）、completed_at、frame_id、frame_hash、state、skip_reason、difference（可空）、result_hash、duration_ms、usage_hash、baseline_id、deleted_at |
| query_snapshot | id、owner_client_id、authorization_version、source_version、filter_hash、sort_order、created_at、expires_at；固定索引版本与查询范围 |
| query_cursor | token、snapshot_id、position；snapshot_id+position 唯一，position 为最后实际返回的排序键 |
| template_candidate_set | id、source_ref_hash、source_hash、roi_hash、options_hash、candidate_manifest_hash、version、total、truncated_count、state、expires_at |
| template_name_proposal | id、candidate_set_id、candidate_version、selection_hash、policy_hash、proposal_hash、items_hash、state、expires_at |
| template_batch | id、proposal_id、manifest_hash、committed_at；proposal_id 唯一 |
| execution_run | run_id、version、shared_version、steps、active_ms、clock_state、background、error |
| execution_frame | frame_id、run_id、metadata、error；保存执行位置及循环和控制上下文 |
| execution_value | run_id、frame_id、scope、name、version、value_hash、labels_hash、valid_until；按版本读取值与标签 |
| execution_unhandled | parent_id、child_id；未由显式错误路径处理的子调用 |
| start_plan | id、snapshot_inputs_hash、target_generations_hash、expires_at |
| pause_record | run_id、control_version、pause_id、agent_epoch、lease_id、generation、checkpoint_hash、input_target_hash、held_inputs_hash、target_state_hash、expires_at、ended_by。原生游标由存活 Agent 持有 |
| resume_plan | id、run_id、pause_id、control_version、owner_hash、restore_target_hash、plan_hash、expires_at、state、consumed_by_request、resume_attempt_id。状态为 prepared/consumed/cancelled/expired |
| breakpoint_profile | id、workflow_id、revision、version、entries_hash、updated_at；workflow_id+revision 唯一 |
| import_plan | id、source_manifest_hash、staged_input_hash、catalog_version、mapping_hash、expires_at、state |
| import_mapping | import_id、source_key、source_kind、source_id、source_version、source_hash、target_id、target_version、target_hash、disposition；import_id+source_key 唯一 |
| bridge_token | id、name、verifier_ref、workspace_id、permissions_hash、targets_hash、created_at、expires_at、last_used_at、revoked_at、impact_version |
| migration | version、input_version、state、checkpoint、completed_at |

历史版本和运行依赖不可变。head 指针和可变索引通过版本比较更新，修改失败不覆盖另一个编辑会话的结果。

## 提交顺序

1. 内容写到同盘 staging，检查结构、大小与 SHA-256，刷新文件。
2. 原子发布到对象存储，已存在摘要只复用相同字节。
3. 数据库短事务提交元数据、引用和关键事件。
4. 提交后发送回执与通知。UI 按已提交的编辑代次更新保存状态。

中断可能留下未引用对象，由延迟回收处理。缺失已引用对象时阻止相关加载/运行并保留故障，不创建空内容替代。文件替换结果不能确认时检查目标摘要再决定是否重试。

Engine 使用唯一写入队列和有限数据库等待，启用外键及唯一约束。WAL 仅在实际运行库完成版本核查后启用；构建矩阵固定含相关并发修复的 SQLite。重要版本和效果记录采用可靠持久化设置，普通进度可合批。

格式 7 在既有工作空间独占锁下为运行增加输入租约表，建表与版本号在同一事务中提交。申请、授予和释放分别记录已知结果。异常退出后仍需核对的租约会阻止新输入。恢复时不复用旧连接、租约或确认授权。运行状态与原租约结果的处理见[执行内核](../development/execution-core.md#桌面急停)。

格式 8 增加输入段及其状态历史。格式升级与版本更新使用同一事务。旧运行没有可追溯的输入段时保留空集合。段记录不保存输入正文、目标令牌、轨迹句柄或实时暂停凭据。输入段的状态变化与运行数据版本同时提交。运行结束时尚在途的段转为未确认，随后核对原回执只更新输入效果，不改变运行终态和控制回执。

格式 9 增加暂停记录和继续计划。检查点摘要、运行状态和控制回执在同一事务提交。继续计划只存原会话、目标和计划的摘要，以及有效期、使用状态和尝试关联。Engine 在向调用方报告已登记且尚未使用的计划过期前提交过期状态。关闭暂停时，Engine 同时核对原到期时间、续租后的较短时限和已经观察到的过期状态，其余待用计划转为已取消。重启或恢复副本时按已提交的状态和持久化到期时间核定，不再使用原进程的单调时钟。原生事件游标与确认能力不写入工作空间。旧库升级在同一事务中建表并更新版本号，旧运行保留原记录。

格式 10 增加 `operation` 和 `object_event`，用于保存备份作业与状态变化。升级在同一事务中建表、建立索引并更新版本号。旧请求、运行、输入段、暂停记录和继续计划保留原内容，不补造历史作业。检查点、结果、错误和事件正文按摘要引用不可变对象。作业提交和异常退出处理见[作业准入、取消与回执](persistence-transactions.md#作业准入取消与回执)。

格式 11 增加 `asset_tombstone`。首次打开旧工作空间时，在同一事务中建表、校验结构并更新版本号。升级保留现有资产版本、名称和所有引用，原库没有删除记录时新表为空。

格式 12 增加 `draft`、`draft_tombstone` 和两张草稿依赖表。首次打开旧库时，建表、索引、校验和版本更新在同一事务内完成，失败时回滚。

格式 13 沿用格式 12 的表结构，支持从指定节点启动的运行计划 1.1。升级时在事务内核对旧运行计划的内容摘要与版本，保留原计划 1.0 和历史回执。核对或提交失败时回滚。升级完成后，最高支持格式 12 的 Engine 以 `SCHEMA_UNSUPPORTED` 拒绝打开该库。

格式 14 将 `operation` 扩展到[单次输入作业](persistence-transactions.md#单次输入作业)。同一工作空间内，输入作业的 `run_id`、`segment_id` 各自唯一，`owner_client_id` 与 `intent_id` 的组合唯一。`asset_version` 通过外键和索引保护在途与未核定作业的轨迹版本。升级格式 10～13 的库时，Engine 检查原表结构，在同一事务内重建作业表和索引，保留备份作业、状态事件与回执，核对外键后更新版本。失败时回滚，升级成功后最高支持格式 13 的 Engine 将以 `SCHEMA_UNSUPPORTED` 拒绝打开。

格式 15 增加 `workspace_settings`。新建或升级工作空间时，在同一事务内建表、写入唯一的初始记录并更新数据库版本。`version` 和 `restart_version` 初始均为 0，两项覆盖均为 `NULL`。升级失败时回滚，升级成功后最高支持格式 14 的 Engine 会以 `SCHEMA_UNSUPPORTED` 拒绝打开。

公共写入完成时，若没有临时设置，`restart_version` 与 `version` 相同。嵌入式宿主临时修改设置后，若重启会丢失这些修改，Engine 会按需预留一个高于当前工作空间版本的 `restart_version`，避免重新打开后复用旧快照的版本。预留只写入版本号，临时值不写入当前设置表。

[`settings.update`](../interfaces/local-protocol.md#写入工作空间运行设置) 核对工作空间版本和用户基础版本，在独立事务中保存版本、批次指定的覆盖和完整结果回执。`set` 写入排队上限或接管策略，`reset` 将对应列置为 `NULL`。未指定的覆盖列保留原值。`command_receipt` 用 `subject_kind=settings` 和工作空间标识关联原客户端及授权代次。

Engine 确认数据库提交后才发布本次修改。若提交确认和回读均失败，下次读取设置、接收新运行或写入设置前先核定原提交。核定后按当前设置表同步本批涉及的键，保留其他临时修改。历史回执快照仅供核对。

首次新建工作空间时，嵌入式和独立 Engine 都在写入新锁文件前检查目录内容。`workspace.json` 只在目标不存在时发布。并发出现的描述文件保留原件，调用方重新核对工作空间身份。已有工作空间的不可变内容发布与发现记录更新沿用各自的写入规则。

工作空间打开沿用已有的 `command_receipt`。主题为 `workspace` 和实际工作空间 ID，权限引用与版本来自稳定业务客户端。目录能力只参与原请求摘要计算，回执不保存所选路径或能力原文。重查时核对同一工作空间、客户端、本地管理权限及授权版本。

## 草稿与冲突

[本地文档会话](../development/engine.md#本地编辑草稿)保留源码原文、最后有效模型和编辑代次。源码与模型引用在同一事务提交。保存期间继续输入时，回执只确认已提交的代次。非法源码也能保存为草稿，不产生正式版本。编辑器的 500ms 防抖由宿主负责。

draft.read 按工作空间、流程及授权的 editorId 读取草稿；editorId=null 分页发现可恢复分支。每份快照提供原文和模型的私有资源、已确认 editVersion 及 Engine 计算的诊断，读取不自动运行流程。draft.discard 按 expectedEditVersion 删除当前草稿引用并登记墓碑；旧保存请求不能复活它。

自动保存、显式版本和布局独立。第二个窗口默认只读或创建分支草稿。外部修改和服务重启后重新比较版本，文件监听通知不能替代内容比较。

关闭时取消防抖并冲刷当前编辑，等待相同文档和窗口代次的持久化确认；写入失败保留内存草稿并允许导出。保存正式版本、保留非法源码草稿与放弃草稿分别等待其对应回执，不能互相替代。满盘、权限变化和占用只有限重试，原有数据保持可读。

## 便携包

包由 manifest、流程、子流程和资产组成，结构见 [package.schema.json](../../contracts/package.schema.json)。manifest 为每个对象提供逻辑键、相对路径、类型、长度和摘要，entry 指向主流程逻辑键。

导入先在隔离 staging 完整验证：条目不重复，无绝对路径、上级路径、链接逃逸和大小写冲突；原始路径逐段拒绝空段、点段、冒号、控制字符、Windows 设备名和尾随点/空格，不依赖路径库归一化后再检查；解压总量最多 1GiB、10,000 项，单项压缩比最多 100:1；长度、摘要、Schema 与引用闭包通过后才注册正式对象。

导入前固定原始字节，逐项验证 sourceSha256，再分配整个闭包的目标身份。流程默认创建独立 workflowId 与正式 revision；图像和轨迹只在类型、实际字节及元数据相符时复用现有不可变版本。同名不同内容生成明确的新对象名称，不覆盖已有版本。导出固定版本，不导出凭据、无关运行历史或临时采集帧。

包内清单 key 是全局身份；每份流程 resources 中的 key 是该流程本地逻辑键。流程条目可声明 bindings，将本地逻辑键映射到包的全局 key；存在 bindings 时必须准确覆盖全部声明依赖且类型一致，省略时沿用同名全局 key 解析。多个流程可把相同本地键绑定到不同全局资源。节点、表达式和字符串中的本地资源键保持不变；只改写流程顶层 id 和正式依赖绑定，禁止全文件字符串替换。

sourceId、sourceVersion 表达来源身份；声明的 workflow sourceId 必须与原始定义 id 相同。同一来源对象不同版本可在不同全局 key 下同时出现，映射以 sourceKey 区分。Engine 先为有限依赖闭包预分配目标 id/version，再写入带新身份的目标定义，重新计算 targetSha256；sourceSha256 始终保留原始字节摘要。目标版本依赖清单中的流程项使用 workflowId/revision，图像与轨迹项使用 assetVersion，均引用本次预分配或复用的目标身份与版本，不能意外指向同名现有流程。

本地 asset.import.prepare 冻结已验证源字节，返回限时计划、目录代次和完整映射资源；mappingResource 封存完整 importMapping 数组，mappingSha256 对应其实际字节；previewMappings 只提供最多 100 行，mappingCount 表示完整数量。正式导入使用同一计划与 staged 字节，不能重新读取可变路径替换已审阅内容。改选来源、目录代次变化、命名占用冲突或计划过期时重新预览，不静默调整映射。外部 asset.import 未指定计划时在同一作业内执行相同规则，并在完成清单返回实际映射。

所有目标定义、依赖、名称占用和 import_mapping 在一次短事务中提交；计划预分配不构成正式登记。失败只留下可回收 staging，不出现部分可见的已导入流程。结果 manifestResource 指向 package Schema 的 importManifest，包含完整来源到目标映射、源清单摘要、实际入口目标及完成时间；objects 按目标类型、身份和版本去重，entryWorkflow 是同一事务入口的投影；catalogVersion 记录本次准入核对的目录代次。

### 单文件导入

asset.import.prepare 与 asset.import 的 image、trajectory、workflow 模式接收一个原始文件。固定 sourceKey 为 input；sourceManifestHash 与唯一映射的 sourceSha256 都是原始文件字节 SHA-256，不能对重新序列化后的 JSON 计算。单文件图像与轨迹的 sourceId/sourceVersion 为 null；流程的 sourceId 取原始定义 id，sourceVersion 为 null。entryWorkflow 仅在 workflow 模式指向新目标流程，其余为 null。

独立流程文件只包含自身定义，resources 必须为空；声明外部依赖时返回 IMPORT_DEPENDENCIES_REQUIRED，并要求导入包含完整闭包的任务包。不能按本地同名对象猜测绑定。图像、轨迹仍执行实际内容与元数据核验及精确复用；流程修改顶层身份后重新计算目标字节摘要。两阶段计划、暂存源、目录版本比较与原子登记沿用相同规则。

## 备份与恢复

备份暂停回收，取得数据库一致快照，枚举其中引用的不可变对象，复制并校验后写入完成清单。不能单独复制活动数据库主文件充当完整备份。

恢复只写入新目录，核对数据库完整性、对象摘要和工作空间身份后发布描述文件。原件和未完成恢复目录保留到结果确认。恢复不切换注册位置，不自动打开副本，也不恢复 Agent 租约、已过期客户端令牌或活动输入。

### 完整备份格式

工作空间描述与备份清单的格式均为 1.0。备份使用数据库格式 15，恢复要求清单的 `storageVersion` 和数据库的 `PRAGMA user_version` 都是 15，并按格式 15 检查表结构和索引。原工作空间和备份保持不变。

完成清单声明其他数据库格式时，在创建目标目录前返回 `SCHEMA_UNSUPPORTED`。有效清单声明 15、实际数据库为 8～14 时，返回 `STORAGE_CORRUPT`，因为清单与数据库不一致；实际数据库低于 8 或高于 15 时，返回 `SCHEMA_UNSUPPORTED`。数据库版本检查在文件复制阶段，格式核对失败不发布恢复目录的 `workspace.json`。为非 15 格式的活动数据库创建备份时返回 `SCHEMA_UNSUPPORTED`。

备份用 SQLite 在线备份接口将一个已提交的读快照复制到[连接私有的临时数据库](https://www.sqlite.org/inmemorydb.html#temporary_databases)，随后释放源库读事务。临时库随连接关闭自动清理。存储层序列化该快照，通过独占创建时取得的目标文件句柄分块写出，并按写出内容的摘要回读校验。SQLite 对源库和目标目录内的文件只建立只读连接。

| 备份成员 | 内容与检查 |
|---|---|
| `descriptor.json` | 原 `workspace.json` 字节，核对格式、身份、长度和 SHA-256。备份目录自身不能作为工作空间打开 |
| `data/workspace.db` | SQLite 在线备份得到的独立快照。核对长度、SHA-256、格式、表结构、完整性、外键、头版本和工作空间引用 |
| `objects/sha256/<摘要>` | 全部流程版本的定义和依赖、当前草稿的原文、模型与诊断、资产各版本的内容、运行计划、调用帧状态、作业检查点、结果与错误、事件载荷及各历史变量值和标签。每个摘要只复制一次，校验实际字节与资产分块索引 |
| `manifest.json` | 最后独占发布的完成清单，包含备份身份、工作空间身份、版本、完成时间、数据库与描述文件的摘要及长度、对象集合摘要、对象数和总字节数 |

对象清单由快照内的引用列确定。按小写十六进制 SHA-256 升序，依次拼接每个对象的 32 字节二进制摘要和 8 字节大端无符号长度，计算整个序列的 SHA-256 得到 `objectsSha256`。空集合使用空字节串摘要。`objectCount` 统计去重后的不可变对象。`totalBytes` 合计数据库、描述文件和这些对象的实际字节数。单独的 `manifestSha256` 覆盖完成清单原始字节。

备份和恢复都核对数据库的列顺序、约束、必需索引和版本有效区间，保留旧回执表迁移后追加字段的合法列序。每个流程版本都核对定义、资源类型和直接依赖。运行计划的版本集合按根流程沿依赖关系重新计算，再与计划内容和运行索引比对。

备份和恢复按运行状态事件核对成功控制回执的运行、版本和状态。重复请求可对应同一状态事件。暂停记录须对应暂停事件，当前暂停记录须匹配运行控制版本和原租约。已结束的暂停不能保留待用计划。准备和丢弃回执须关联同一运行的计划；带 `pendingControl` 的继续回执须匹配已消耗计划的运行、请求和尝试标识。已结束的暂停保留原租约标识，不要求其租约仍有效。

备份和恢复按作业核对唯一准入、取消回执、连续的事件序号、状态变化、检查点与结果。进行中的备份也会进入它自己的数据库快照。恢复并打开这个副本时，副本内该作业仍在复制阶段，按中断处理。原备份是否完整以实际完成清单与内容核验为准。

备份和恢复逐项核对删除墓碑与 `asset.delete` 回执。删除前的头版本参与请求摘要校验，删除数量和时间必须与结果及回执一致。墓碑对应的资产标识和头版本不得仍在使用。只有分块校验记录、已无版本引用的内容不随备份复制。删除前创建的备份仍保留当时的版本，恢复副本时沿用该备份的记录。

备份和恢复核对草稿的当前编辑代次、原文与模型、诊断、直接依赖以及写入与丢弃回执。历史回执中的摘要不会单独保留已替换或已丢弃的草稿内容。

格式 15 的完整备份保留运行计划 1.0 和 1.1。备份和恢复核对计划 1.0 使用的流程默认入口；对计划 1.1 核对指定入口、初始状态及其依赖。使用计划 1.1 的运行必须保留版本零的排队根帧和完整初始变量。

备份和恢复核对输入作业的核定状态、接收或拒绝回执、状态事件、原租约与输入段的关联，以及在途和核定阶段作业持有的轨迹版本与内容摘要。终态检查点中的轨迹摘要不再占用资产版本。打开恢复副本只核定原作业，不会重新发送输入。

备份保留当前设置表和 `settings.update` 的历史回执。备份和恢复核对回执所属工作空间、授权关联、请求摘要、最后一次公共写入的版本和各键最后提交的覆盖。完整回执中的快照包含提交时从用户层继承的值和来源。打开副本时，Engine 从 `workspace_settings` 载入 `restart_version` 和已保存的覆盖。历史快照仅供核对，不用来恢复用户设置、临时修改或已重置的覆盖。

命令参数、输出位置、输入段载荷、暂停检查点、继续计划及分块校验值的摘要不构成文件引用。未引用对象、暂存与导出目录、锁文件和发现记录均不进入备份。数据库保留请求回执、输入段历史和未核实的租约记录。恢复完成后仍需显式打开工作空间，Engine 按既有[启动恢复规则](../development/execution-core.md#桌面急停)核对未完成状态。

## 演进与删除

跨版本维护先取得工作空间独占维护权，创建一致备份并登记输入版本，按可重入阶段执行，验证后提交新版本。当前 Engine 直接打开格式 1～14 的工作空间时，在单个事务内原地升级至格式 15。升级完成后可以为该工作空间创建格式 15 的备份。

程序回退与数据回退分别处理。当前 Engine 的数据恢复使用格式 15 的完整备份和独立新目录；升级后新增内容可以另行导出。禁止通过覆盖原数据库实现快速回滚。

用户流程和资产默认不按时间删除；运行附件默认建议保留 30 天且最多 5GiB，由用户确认。asset.delete 按 assetId 删除整个逻辑资产及全部版本，expectedCurrentVersion 拒绝过时确认。任一版本被不可变流程版本、草稿依赖、运行或调用帧、有效模板候选/命名计划/提交、观察基线/查询快照、导出、备份恢复、在途作业或有效读取句柄强引用时，返回 ASSET_REFERENCED，保留全部版本与名称；不能只删除无引用的部分版本。引用清单按 asset-management Schema 的 ownerKind 返回实际占用对象。

删除前使用 asset.references 的 assetId 分支，在一致事务中固定全部资产版本、当时 currentVersion 和引用成员；单版本分支仅供查看指定 assetVersion 的使用者。引用查询快照固定五分钟，游标绑定查询范围与当前管理客户端，头版本或引用后来改变时仍保留原快照供分页，但删除提交必须比较 currentVersion 并重查当前全部引用。元数据引用清单不为被查询资产创建新的内容使用 pin，不因查询自身造成永久不可删除。

逻辑资产引用和内容 blob 引用分别计数。删除在同一事务中移除资产索引、全部版本关系和名称占用，保存该资产的删除墓碑与请求回执。名称可由新标识重新登记。`asset.delete` 返回 `contentCleanup=deferred`，不在删除事务中移除对象文件。

工作空间打开时，旧实例和在途备份已经释放写锁，新实例完成身份核对和格式升级后，在接收业务请求前执行一轮回收。Engine 只从正式登记过的分块索引中选取没有资产版本的摘要，核对删除墓碑与回执，再按完整备份的对象引用集合排除流程、草稿、运行历史和作业等仍在使用的内容。未登记文件不参与回收。

回收先核对分块、完整摘要、原目录和文件身份，再移除对象，最后提交分块索引清理。若在移除文件后中断，后续打开时可继续处理仅剩的索引。恢复副本中未随备份复制的无引用对象按同一规则处理。删除墓碑和原请求回执继续保留。

资产目录快照按创建时的版本序号和筛选条件保护所有匹配版本，读取资源在其有效期内保护原资产版本。删除前可释放自己持有的目录快照和预览资源，其他会话的占用保持有效。备份作业从排队开始保护可能进入备份的版本，取得 SQLite 快照后以同一读事务内的资产版本序号上界确定保护范围。之后新增的版本不在该范围内。已完成的独立备份不再阻止源库删除。

## 模板与观察索引

候选集和命名预览是有期限的暂存对象，template_batch 与资产版本在同一事务登记。一个预览只能提交一次，重复请求读取原批次。资产名称在事务内按 NFC 归一化再次检查并占用唯一键；预览后的新增占用使原预览失效，不在提交时静默改名。过期或取消的暂存延迟回收，已登记资产不随候选集过期删除。

观察记录以 checked_at、id 建立稳定查询次序，按 session_id/state 与相同排序键建立组合索引。captured_at 只记录实际采集，不能作为无采集检查的排序替代。分页固定有期限的记录索引版本，通过 checked_at、id 排序键继续读取；记录内容与删除状态使用版本区间，不为每个查询物化成员，不跨请求持有 SQLite 读事务；截图与结果分别持有引用；持久化失败保留恢复对象并返回对应状态，不能创建没有实际内容的成功记录。

连接版本、运行共享状态及启动计划都使用内容摘要固定实际输入。新运行不读取另一运行的可变状态；令牌验证材料与模型凭据使用独立秘密存储，备份和导出按其实际权限处理。

草稿读写、冲突、关闭与恢复，以及作业状态与回执、模板占名、观察与基线、快照删除、连接凭据的事务边界和重启核定见[持久化事务](persistence-transactions.md)。

## 实时暂停与配置留存

pause_record 记录摘要和失效原因，原生事件游标只存在于存活 Agent。Engine 重启后将活动输入核定为 interrupted 或 uncertain，不能用持久化检查点恢复已发生的桌面事件。resume_plan 最长保留 60 秒的有效期，且受暂停期限、原租约和各目标授权约束。一次性确认能力不写入普通数据库、导出或日志。准备回执只保存计划标识，原会话在有效期内从内存读取完整计划。继续请求先在消耗计划的事务中占用请求键，再将登记结果与运行状态一起更新为最终回执。请求收据保留既有期限，计划被消耗后仍可供原请求读取结果，新请求不能重新使用。

断点配置按正式根版本独立保存，完整数组以 expectedVersion 比较更新；空初始配置版本为 0，首份持久更新为 1。运行准入复制精确配置档版本、有限子流程闭包和内容摘要并持有强引用；编辑配置只影响新运行。移除流程版本前检查配置与运行引用，历史运行的固定快照按运行保留周期释放。


## 引用查询与撤销影响台账

下表描述逻辑关系。当前 Engine 从流程版本、草稿、运行与调用帧索引读取持久引用，结合活动的资产目录、读取资源和备份取得[当前使用者](../development/assets.md#引用查询与删除)。模板、观察、导出和恢复等关系随对应服务接入。引用分页使用 `query_snapshot` 固定查询条件、计数、序号上界和可见的临时引用。进行中备份的版本清单只在当前数据库连接中暂存，备份结束后仍可读完旧页。

| 关系 | 字段与事务约束 |
|---|---|
| asset_usage | owner_kind、owner_id、asset_version、authorization_ref；前三项唯一，直接关联逻辑资产版本，创建/释放与所属对象同事务，不能仅以content_hash替代 |
| asset_reference_snapshot | id、owner_client_id、asset_id、scope、asset_version、head_version、version_count、total_refs、hidden_refs、created_at、expires_at；固定一次查询范围与五分钟期限 |
| asset_usage_version | owner_kind、owner_id、asset_version、display_name、valid_from、valid_until；共享引用元数据索引，各查询固定版本并按关系排序键续页，不新增资产内容使用 pin |
| bridge_token_object | token_id、object_kind、object_id、state；前三项唯一，关联会话、订阅、直接许可和根运行；对外开放前登记，确认收拢后移除活动计数 |
| bridge_token.impact_version | 对该令牌归属台账的注册、状态、删除及令牌状态变动递增；与对应变动同事务 |
| token_impact_snapshot | id、owner_client_id、token_id、impact_version、token_state、counts、hidden_run_count、created_at、expires_at；固定最多60秒 |
| token_impact_run_version | token_id、impact_version、run_id、display_name、state、control_version、valid_until；共享影响版本索引，按 run_id 续页，逐页检查读取权 |

资产引用页按 (owner_kind, owner_id, asset_version) 排序和去重，total_refs 包含所有可见与不可见关系；version_count 是该逻辑资产当时全部版本数，单版本查询也返回同一资产的当前头。相同所有者引用两个版本是两条关系。全对象删除事务检查 asset_usage 全集合与当前头，不能把分页查询截断或不可见成员当成不存在。

令牌影响页固定的counts与运行成员必须来自同一impact_version；资源许可计数表达登记的实际生命周期，不能从请求次数推算。撤销先使授权失效，后续网络收拢与输入清理分别确认；状态快照只用于展示，不持有控制权或延长任何令牌/租约。查询和其成员到期独立回收；快照缺失不能阻止对真实令牌发起撤销。具体权限、分页与失效语义见[MCP设计](../interfaces/mcp.md)。

## 制作与内容索引

content_upload 保存创建者、用途、声明长度/摘要、连续偏移、块摘要、期限和封存状态；实际暂存容量有界。asset_edit 固定来源字节和目标头，asset_version 保存源摘要、派生元数据、实际图像尺寸或轨迹时长。variable_inspection 固定dataVersion、脱敏投影根及权限；revision_query 与 connection_query 固定版本上界、条件及期限，复用已有版本索引。阶段、资源及事务见[内容传输](../interfaces/content-transfer.md)、[制作事务](authoring-transactions.md)及[运行检查](runtime-inspection.md)。

## 查询索引

result_collection 保存 collection_id、kind、来源对象、来源版本、版本根、所属客户端与期限；result_collection_row 使用 collection_id+ordinal 唯一，按类型记录状态、名称、对象类型、父调用或评分索引。query_snapshot 保存过滤条件、排序、读取者、授权版本和期限；query_cursor 绑定快照、页大小与最后返回的排序键；只有不可变结果来源保存一次稳定序号，各查询不复制来源行。查询仅固定索引版本和必要引用，容量和并发限制见[分页查询](../interfaces/pagination.md)。导入正式对象和 objectsQuery 的来源索引在同一事务登记，entryWorkflow 必须属于该集合。
