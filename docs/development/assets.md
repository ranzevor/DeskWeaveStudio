# 资产版本与流程依赖

## 核心接口

`Assets(workspace)` 提供正式资产存储，和流程服务共用工作空间写锁、请求预算及 SQLite 事务。可信的导入、编辑及录制应用服务使用 `put(asset_id, name, kind, source, expected_version=None, duration_us=None)` 写入资产；`source` 是二进制读取流，`kind` 是 image 或 trajectory。返回资产身份、不可变版本、原始内容摘要、长度、媒体类型和内容元数据。

首次登记的 expected_version 为 null；更新时必须给出当前版本。资产身份保持类型不变，新内容追加版本并移动头版本。资产身份最长 256 字符；名称按 NFC 归一化后检查 1～256 字符、保留大小写，同种资产的名称唯一。图像共享 image 名称空间。名称占用、版本、目录有效区间和内容分块索引在同一事务提交，冲突整笔回滚。

解码、内容摘要及块索引从同一私有暂存字节流生成，再发布该流的原始字节。二进制对象按 SHA-256 寻址，每项最多 1GiB，以 192KiB 块读写；对象文件刷新并原子发布后才登记元数据。相同摘要复用相同内容，已登记文件缺失或损坏返回 STORAGE_CORRUPT。正式登记过的资产内容按[全局引用](../design/storage.md)延迟回收。

图像支持 PNG、JPEG、WebP、BMP、GIF、TIFF 和 ICO，通过 Pillow 的指定格式解码器实际解码，检查完整文件结构及全部帧，累计解码像素最多 64,000,000；媒体类型、尺寸和帧数来自解码结果。轨迹校验公共格式、显示拓扑、坐标模式、来源单位、时间顺序和按下/释放配对，原始字节完整保存。相同时间戳按原数组顺序保留，每个事件满足 atUs < durationUs；未传 duration_us 时取最后事件时间加一微秒。

## 流程保存与复制

[依赖契约](../../contracts/dependencies.schema.json)中的逻辑键准确覆盖流程 resources，类型逐项一致。图像和轨迹绑定 kind、assetId、assetVersion、sha256；子流程绑定 kind=workflow、workflowId、revision。绑定必须指向当前工作空间中已存在的正式版本，不能按名称寻找替代对象。

保存从完整依赖图检查资产读取权、子流程读取权和每个子流程的授权范围，并校验内容完整性。缺失版本返回 RESOURCE_NOT_FOUND，身份、类型或摘要不匹配返回 DEPENDENCY_MISMATCH，依赖循环返回 DEPENDENCY_CYCLE。失败不登记新版本或保存回执。

内嵌子流程 definition/dependencies 成对接收，先与指定正式版本核对，再规范化为固定版本引用。workflow.read 返回这一规范形式。复制流程保留引用即可共享同一不可变依赖；跨工作空间交换使用包含完整内容的任务包。内嵌对象不能创建或覆盖指定的正式子流程版本。

图遍历按不可变版本去重，共享子图只读取一次；最多 10,000 个依赖版本、100,000 条受检查的绑定关系。遍历时间为 O(V+E+S)，S 为本次校验的内容字节数；图索引空间为 O(V+E)，文件摘要计算使用固定块缓冲。子流程只保存直接版本引用，不将共享依赖反复内嵌展开。

流程版本、直接资产/子流程强引用、头版本和幂等保存回执在同一事务提交。引用外键拒绝删除仍在使用的版本；资产头更新保持旧绑定。相同请求标识与参数重试返回原版本，参数变化返回 REQUEST_CONFLICT。

## 查询与资源读取

`workspace.catalog(kind=asset)` 使用与流程目录相同的名称筛选、排序和稳定分页。首请求固定版本有效区间，更新资产名称和头版本不会改变已有分页内容；pageSize 最大 100，完整结果最多 256KiB，游标绑定会话与授权版本。

`asset.read` 需要 asset.read 权限及 contentRefsV1 能力。offset/length 选择指定版本的原始字节区间，length 最大 4MiB，超过尾部时返回剩余字节，offset 等于总长时返回空区间，超过总长则拒绝。返回资源描述中的 length/sha256 对应该区间；媒体类型沿用资产原媒体类型。调用方通过 resource.read 从区间内部偏移 0 开始分块读取，拼接多个区间后使用资产绑定中的 sha256 核对完整文件。

范围读取只读取并校验覆盖该区间的内容块，I/O 为 O(length+块大小)。块摘要索引随资产登记提交；索引或块损坏即拒绝读取。资源属于创建会话，60 秒到期，受 16 项/64MiB 输出容量约束；释放资源、撤销会话和关闭 Engine 时回收临时内容。资源副本与原始资产版本分开持有，读取结果不会因资产头更新而变化。

## 引用查询与删除

`asset.references` 需要 `asset.read`。传 `assetId` 查询全部版本，传 `assetVersion` 查看单个版本，两者只选一个。两种查询都返回资产的当前头 `currentVersion` 和全部版本数 `versionCount`。例如头版本已无人使用，旧版仍被历史流程绑定时，按头版本查到零条，按资产查仍有引用。

首请求通过授权及参数检查后，所选 `assetId` 查无资产记录时返回 `ASSET_NOT_FOUND`，消息为“指定资产标识不对应当前工作空间的资产记录。”；所选 `assetVersion` 查无版本记录时返回同一错误码，消息为“指定资产版本不对应当前工作空间的资产版本记录。”。两种错误的 `retry` 均为 `never`，在建立引用快照之前返回。已登记的资产或版本即使零引用，也正常返回引用快照、零计数和空引用列表。

每个 `(ownerKind, ownerId, assetVersion)` 组合计一次，结果按这三个字段依次排序。`totalReferences` 包含不可见引用，`hiddenReferences` 给出其中的不可见数量。即使 `references` 为空，隐藏的使用者也会阻止删除。

| 当前使用者 | 查询与释放 |
|---|---|
| `revision` | 固定该资产版本的流程版本。查看详情需要 `workflow.read` 和对应流程的读取范围。修改流程头不会移除旧版本的绑定 |
| `draft` | [本地草稿](engine.md#本地编辑草稿)的最后有效模型直接绑定的资产版本。关闭窗口或保存无效源码仍保留引用。保存不再使用该版本的新模型或丢弃分支可解除占用 |
| `run`、`frame` | 运行计划固定的版本和调用帧直接使用的版本。查看详情需要 `run.read` 和覆盖运行依赖的流程范围。结束运行后仍保留历史引用 |
| `querySnapshot` | 资产目录快照固定所有匹配项，包括尚未翻到的页。用目录返回的 `snapshotId` 调用 `query.close` |
| `resourceHandle` | `asset.read` 的有效范围读取资源。用读取时取得的 `resourceId` 调用 `content.discard`。引用页中的 `ownerId` 不能用于读取或释放资源 |
| `operation` | [单次轨迹输入](engine.md#单次窗口输入)从登记起保护固定版本，取消收尾中和 `uncertain` 时仍占用。作业确认成功、失败或取消后释放 |
| `operation`、`backup` | 备份作业排队至取得数据库快照前保护所有可能用到的版本，随后只保护快照包含的版本。请求取消后等作业完成收尾。已完成的备份独立保留 |

目录和读取资源只向创建会话显示详情，关闭相应会话或等其到期也会解除占用。单次轨迹输入的引用详情只对持有原授权版本、`desktop.input` 和 `asset.read` 的本地原客户端可见。备份作业详情只对持有原授权版本和 `workspace.manage` 的本地原客户端可见。直接通过存储接口发起的备份只计入隐藏数量。

首请求固定引用、版本和计数，五分钟内可在同一会话及授权版本下用 `nextCursor` 作为下页的 `cursor`。保持原查询范围及 `pageSize`，默认每页 50 条，最多 100 条。收到 `CURSOR_EXPIRED` 后重新查询。引用页只保留元数据，自身不会阻止删除。占用释放后要发起新查询才能看到最新计数。

### 删除示例

以下示例使用已连接的 `client`。先释放自己持有的目录快照和预览资源。假设用户已选定并确认删除 `asset_id` 对应的整个资产，当时的头版本为 `selected_version`。客户端为本次删除保留唯一的 `delete_id`。

```python
from uuid import uuid4

reply = client.call("asset.references", {"assetId": asset_id}, request_id=uuid4().hex)
if reply["ok"]:
    page = reply["result"]
    client.call("query.close", {"snapshotId": page["snapshotId"]}, request_id=uuid4().hex)
    if page["currentVersion"] == selected_version and page["totalReferences"] == 0:
        params = {"assetId": asset_id, "expectedCurrentVersion": selected_version}
        reply = client.call("asset.delete", params, request_id=delete_id)
```

`asset.delete` 同时需要 `asset.read` 和 `asset.write`。Engine 在提交时重新检查头版本及所有版本的当前引用。头已改变返回 `REVISION_CONFLICT`，存在使用者返回 `ASSET_REFERENCED`，两种情况都保留资产、全部版本及名称。

成功响应包含 `deleted=true`、`removedVersionCount` 和 `contentCleanup=deferred`。相同类型的新资产可用新的 `assetId` 登记原名称。旧标识不能重新登记。对已删资产发起新的引用查询或删除请求返回 `ASSET_NOT_FOUND`。其他资产复用相同内容时仍可正常读取。工作空间下次由新 Engine 打开时，集中回收已经没有任何引用的资产内容。共享文件、已完成的备份和仅写入暂存区的文件不受影响。

回收以分块索引为依据，每轮最多释放 1 GiB。内容或分块摘要不符、文件无法移除或打开预算不足时，保留索引供下次核对。重新接入已经打开的工作空间不会触发回收。

删除回包丢失时，原客户端可以用 `request.status` 查询 `{"requestId": delete_id}`，或以原请求 ID 和原参数重试。两者都要保持原授权版本及两项资产权限。已提交的请求返回原删除结果，换用其他参数重放同一请求 ID 会返回 `REQUEST_CONFLICT`。

## 持久化格式

格式 3 引入正式资产、不可变版本、名称占用、分块索引、流程与资产引用。格式 11 增加 `asset_tombstone`，保存已删除资产的标识、删除前的头版本、删除版本数和删除时间。墓碑与删除回执随备份保留。格式 12 通过 `draft_asset_ref` 记录草稿的直接绑定。格式 14 通过 `operation.asset_version` 记录单次输入持有的轨迹版本。格式 8～14 的[完整备份](../design/storage.md#完整备份格式)仍可恢复到新目录，首次打开副本时升级到格式 15。升级失败回滚，旧版 Engine 无法打开升级后的库。

## 验证

`uv run --frozen python -m unittest discover -s tests -p "test_asset*.py" -q` 覆盖版本重开、名称冲突、图像和轨迹校验、依赖绑定、分页与读取范围、整项删除、在途备份、格式迁移和回执恢复。
