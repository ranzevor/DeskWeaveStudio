# 原型检查

## 检查入口

安装项目依赖并准备 Node.js、npm 与 Chrome 后，在项目根目录执行：

```bash
python -m pip install -r requirements-docs.txt -r requirements-prototypes.txt
python tools/build_prototypes.py --check
python tools/check_prototypes.py
python tools/export_design_showcase.py --check
python tools/render_prototypes.py --check-only
```

静态检查覆盖目录、需求映射、动作参数、页面资源及图像文件。`--check-only` 逐页检查路由、边界、字段名称和按钮裁切，再执行全部七个交互脚本，不生成截图。各脚本的具名交互检查均须通过；除 `baseline` 外，还需校验合成操作结果的结构与关联约束。

`--interactions-only` 跳过逐页检查，保留浏览器中的交互检查。两种模式互斥，均先核对原型生成资料。`--interaction-suite` 默认为 `all`，执行七个完整脚本；下表的九个定向值仅适用于 `--interactions-only`，其中两个值选择已有脚本中的部分用例。

| 定向值 | 执行的脚本 | 检查范围 |
|---|---|---|
| `baseline` | [基础交互](../../tools/prototype_interactions.js) | 三视图切换、主题、窄窗口、模板与观察等基础路径 |
| `completion` | [操作与状态](../../tools/prototype_completion_interactions.js) | 控制关系、表达式、裁剪和选区、设置与更新等操作 |
| `authoring` | [制作与查询](../../tools/prototype_authoring_interactions.js) | 变量和历史版本读取、连接测试、资产编辑与大流程保存 |
| `content` | 同 `authoring` | 该脚本的大流程保存子范围，略过变量、历史版本、连接和资产编辑用例 |
| `content-recovery` | [保存回执与拒绝](../../tools/prototype_content_recovery_interactions.js) | 大流程或副本保存的原回执恢复及业务拒绝处置 |
| `content-rejections` | 同 `content-recovery` | 该脚本的业务拒绝与需查询原回执的错误用例，略过前段恢复用例 |
| `recording` | [录制与轨迹](../../tools/prototype_recording_interactions.js) | 录制范围、暂停、拓扑变化分段、裁剪和回放映射 |
| `query` | [集合查询](../../tools/prototype_query_interactions.js) | 条件、排序、分页、快照、关闭与撤权 |
| `platform` | [平台界面](../../tools/prototype_platform_interactions.js) | macOS 分用途授权、Wayland 选择范围及跨平台像素映射 |

生成设计图和定向预览的步骤见[原型画册](../prototypes/README.md)。

## 交互范围

- 流程三视图、导航、搜索、暗色主题与窄窗口。
- 运行准备、暂停、急停、断点与本地恢复；变量分页与敏感值遮蔽。
- 控制关系、表达式、轨迹裁剪、截图选区、资源编辑和大流程保存。
- 全显示屏、单屏和窗口录制，跨屏拖拽与暂停、拓扑变化分段、来源布局与回放映射。
- 模板提取、筛选、命名、批量提交、冲突、取消与导出。
- 持续和单次观察、停止与失败、记录筛选、分页、截图和导出。
- 模型连接测试、消息模板、监听配置、令牌签发与撤销。
- macOS 分用途授权、Wayland 部分显示屏选择、全局录制不可用及跨平台像素映射。
- 集合条件查询、排序、每页数量、连续翻页、空结果、总数计算、过期和权限变化。
- 导入映射、资产引用与删除、设置继承与冲突、更新校验和降级确认。

## 视觉检查

查看[全界面目录](../design/prototypes.md)与[高清效果图](../design/high-fidelity.md)，核对文字、图标、布局、状态区分、焦点和主要操作；在窄窗口检查滚动、浮层与长内容。应用的原生输入、模型服务、读屏、安装和更新场景见[验证与验收设计](verification.md)。

原型页面检查在操作系统深色偏好下遍历全部画板，核对外层画册、应用窗口、表单和滚动区域的实际 color-scheme 与滚动条颜色。浅色轨道保持明亮，深色轨道跟随深色窗口，滑块与轨道对比度至少 3:1。主题切换、横向溢出和嵌套滚动沿用相同变量。
