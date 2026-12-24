# DeskWeaveStudio 原型画册

共 254 个界面，按 14 个任务域组织。

- [交互入口](index.html)：用浏览器直接打开，无需安装依赖或启动服务。
- [完整图文目录](../design/prototypes.md)：按任务查看总览与每张原图。
- [全部画板总览](overview/all-screens.png)：定位所有画板。
- [界面数据](catalog.json)：画板、状态、需求与跳转关系。

## 浏览

需要在浏览器中预览时，在项目根目录运行 `python tools/serve_prototypes.py`，打开返回的本机地址。服务使用实时文件并禁用浏览器缓存。

- **查找画板**：左侧搜索匹配画板编号、标题和用途，并显示匹配数与总数。直接在目录中选中画板，从该画板的示例状态进入；使用画板内的跳转按钮则沿用当前演示的交互上下文。
- **前后浏览**：顶部的“上一个界面”和“下一个界面”按完整目录顺序循环选取相邻画板。除下述选区专用按键外，`Alt+←` 和 `Alt+→` 按同一顺序选取相邻画板，到首尾时不循环。
- **返回与快捷入口**：普通画册浏览时，有父画板则按 `Esc` 返回父画板；从目录直接打开“截图区域覆盖层”（R06）时按 `Esc` 返回流程画布。焦点位于输入框、文本域和下拉选择框之外，且按键不属于输入法组合输入时，`Ctrl+K` 打开命令菜单，`F1` 打开“帮助与使用指南”。
- **键盘选区按键**：键盘与数值选区的预览控件获得焦点时，方向键移动选区，`Alt+方向键` 调整宽高；在目标图像像素坐标中，按键步长为 1px，按住 `Shift` 时为 10px。`Esc` 清除待应用的选区草稿并返回“模板制作”画板。此时上述按键由选区优先处理。
- **专注预览**：点击“专注预览”隐藏左侧目录和右侧说明，画板按预览区宽度重新适配；再次点击恢复画册布局。

在急停原型画板中，勾选本地接管确认后，“确认接管并解除锁定”才可点击。

默认主画板 1440×900，V02 为 800×600。点击“查看设计图”可读取实际分辨率的 PNG。

## 维护

catalog/ 为界面清单源，src/ 为界面渲染与交互源，fixtures/ 为可校验的流程数据。catalog.json、src/data.js 和图文目录由构建工具生成。

在项目根目录执行：

```bash
python tools/build_prototypes.py
python tools/build_prototypes.py --check
python tools/check_prototypes.py
python tools/check_docs.py --contracts
```

重新生成设计图需要 Node.js/npm、Chrome，以及 requirements-prototypes.txt 中的 Pillow。安装工具后运行 python tools/render_prototypes.py，随后运行 python tools/compose_prototypes.py。渲染器使用固定版本 Playwright CLI，创建独立本机预览与浏览器会话，结束时关闭；合成工具生成图册总览。

运行 python tools/render_prototypes.py --check-only 检查全部页面与交互，或使用 --interactions-only 仅检查交互。--interaction-suite baseline、completion、authoring、content、content-recovery、content-rejections、recording、query 或 platform 可选择单组；交互结果在运行时校验。
