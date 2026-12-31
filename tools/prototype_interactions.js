async (page) => {
  const checks = [];
  const render = async id => {
    const size = await page.evaluate(id => window.DW_PROTOTYPE.screens.find(s => s.id === id).viewport, id);
    await page.setViewportSize(size);
    await page.evaluate(id => window.DW_PROTOTYPE.renderScreen(id), id);
    try{await page.waitForFunction(id => window.DW_READY === id, id);}catch(error){throw new Error("原型目标 "+id+" 未完成；当前 "+await page.evaluate(()=>window.DW_READY)+"；上一检查 "+(checks.at(-1)?.name||"开始")+"；"+error.message);}
  };
  const expect = async (id, name) => {
    try{await page.waitForFunction(id => window.DW_READY === id, id);}catch(error){throw new Error("原型目标 "+id+" 未完成；当前 "+await page.evaluate(()=>window.DW_READY)+"；上一检查 "+(checks.at(-1)?.name||"开始")+"；"+error.message);}
    checks.push({name, result:"pass"});
  };
  const readiness=await page.evaluate(()=>{
    const original=window.requestAnimationFrame,queued=[];
    window.requestAnimationFrame=callback=>{queued.push(callback);return queued.length;};
    try{window.DW_PROTOTYPE.renderScreen('editor-graph');window.DW_PROTOTYPE.renderScreen('editor-steps');}
    finally{window.requestAnimationFrame=original;}
    queued.reverse().forEach(callback=>callback(performance.now()));
    return {visible:document.querySelector('.app-window').dataset.screen,ready:window.DW_READY};
  });
  if(readiness.visible!=='editor-steps'||readiness.ready!==readiness.visible)throw Error('迟到渲染回调覆盖当前就绪状态');
  checks.push({name:'连续切换页面时就绪状态绑定当前视图',result:'pass'});
  {
    const dialog=page.getByRole("dialog",{name:"快捷键帮助",exact:true});
    const close=dialog.getByRole("button",{name:"关闭对话框",exact:true});
    const launcher=(id,region)=>page.locator(".app-window[data-screen='"+id+"'] "+region+" button[data-go='shortcuts-help']");
    const focused=control=>control.evaluate(e=>e===document.activeElement);
    for(const [id,region,exit,label] of [
      ["help-docs",".page-header","escape","使用指南页头"],
      ["settings-shortcuts",".page-header","cancel","快捷键设置页头"],
      ["settings-shortcuts",".statusbar","close","快捷键设置状态栏"],
      ["editor-focus",".statusbar","escape","键盘画板状态栏"],
    ]){
      await render(id);
      const trigger=launcher(id,region);
      if(id==="help-docs")await trigger.press("Enter");else await trigger.click();
      await expect("shortcuts-help",label+"打开快捷键帮助");
      if(!await focused(close))throw Error(label+"打开后未聚焦关闭按钮");
      if(id==="help-docs"){
        await launcher("shortcuts-help",".statusbar").click();
        if(!await focused(close))throw Error("再次点帮助问号未返回对话框中的关闭按钮");
        await launcher("shortcuts-help",".page-header").press("Enter");
        if(!await focused(close))throw Error("已打开帮助时再次激活页头入口未保留关闭按钮焦点");
      }
      if(exit==="escape")await page.keyboard.press("Escape");
      else if(exit==="cancel")await dialog.getByRole("button",{name:"取消",exact:true}).click();
      else await close.click();
      await expect(id,label+"关闭帮助返回原画板");
      if(!await focused(trigger))throw Error(label+"关闭后未恢复本次触发按钮焦点");
    }
    await render("flow-parameters");
    const drawerHelp=launcher("flow-parameters",".statusbar");
    await drawerHelp.click();
    await expect("shortcuts-help","参数抽屉状态栏仍能打开快捷键帮助");
    if(await focused(close))throw Error("参数抽屉来源误聚焦帮助关闭按钮");
    await page.keyboard.press("Escape");
    await expect("flow-parameters","关闭帮助沿原导航返回参数抽屉");
    if(await focused(drawerHelp))throw Error("关闭帮助误聚焦参数抽屉后景");
    const settingsHeader=launcher("settings-shortcuts",".page-header");
    const settingsStatus=launcher("settings-shortcuts",".statusbar");
    await render("settings-shortcuts");
    await settingsStatus.click();
    await expect("shortcuts-help","从设置状态栏打开帮助后选择编辑");
    await dialog.getByRole("button",{name:"编辑快捷键",exact:true}).click();
    await expect("settings-shortcuts","帮助中的编辑操作进入快捷键设置");
    if(await focused(settingsHeader)||await focused(settingsStatus))throw Error("编辑操作误按关闭恢复了触发焦点");
    await settingsStatus.click();
    await expect("shortcuts-help","从设置重新打开帮助以核对独立重绘");
    await page.evaluate(()=>window.DW_PROTOTYPE.refresh(window.DW_PROTOTYPE.getRoute()));
    await expect("shortcuts-help","直接重绘保留帮助界面");
    if(await focused(close))throw Error("直接重绘误用了上次点击焦点");
    await page.keyboard.press("Escape");
    await expect("settings-shortcuts","直接重绘后仍返回原父画板");
    if(await focused(settingsHeader)||await focused(settingsStatus))throw Error("直接重绘后误恢复了上次点击焦点");
    await render("shortcuts-help");
    if(await focused(close))throw Error("直接绘制帮助画板不应移动焦点");
    checks.push({name:"直接帮助画板保留原绘制焦点边界",result:"pass"});
  }
  await render("editor-graph");
  try {
    await page.locator(".editor-mode [data-go='editor-steps']").click();
  } catch (error) {
    const legendNode = '<div class="canvas-legend">…</div>';
    const canvasNode = '<div class="canvas premium-canvas">…</div>';
    const hitLine = "- " + legendNode + " from " + canvasNode + " subtree intercepts pointer events";
    if (error?.name === "TimeoutError" && typeof error.message === "string" &&
        error.message.includes(hitLine)) {
      let evidence, diagnosticTimer;
      try {
        const cutoff = new Promise(resolve => {
          diagnosticTimer = setTimeout(resolve, 250);
        });
        const observation = page.evaluate(() => {
          const state = {};
          const one = (root, selector) => {
            const matches = root.querySelectorAll(selector);
            return matches.length === 1 ? matches[0] : null;
          };
          const link = one(document, 'link[rel~="stylesheet"][href="src/styles.css"]');
          if (link) {
            const sheet = link.sheet;
            const media = sheet?.media.mediaText;
            const active = sheet && Array.from(document.styleSheets).includes(sheet) &&
              !link.disabled && !sheet.disabled && (!media || matchMedia(media).matches);
            state.baseSheet = active ? "active" : "inactive";
            if (sheet) {
              try {
                const hasRule = Array.from(sheet.cssRules).some(rule =>
                  rule.selectorText === ".canvas-legend" &&
                  rule.style.getPropertyValue("pointer-events") === "none");
                state.baseRule = hasRule ? "present" : "absent";
              } catch { /* A CSSOM read failure leaves the rule unknown. */ }
            }
          }

          const graph = one(document, '#stage .app-window[data-screen="editor-graph"]');
          if (!graph) return state;
          const canvas = one(graph, ".canvas.premium-canvas");
          const legend = canvas && one(canvas, ":scope > .canvas-legend");
          const button = one(graph, ".editor-mode [data-go='editor-steps']");
          if (!legend) return state;
          const pointer = getComputedStyle(legend).pointerEvents;
          if (pointer) {
            state.legendPointer = pointer === "none" || pointer === "auto" ? pointer : "other";
          }
          if (!button) return state;
          const buttonBox = button.getBoundingClientRect();
          const legendBox = legend.getBoundingClientRect();
          state.rectanglesOverlap =
            Math.min(buttonBox.right, legendBox.right) > Math.max(buttonBox.left, legendBox.left) &&
            Math.min(buttonBox.bottom, legendBox.bottom) > Math.max(buttonBox.top, legendBox.top);
          const x = buttonBox.left + buttonBox.width / 2, y = buttonBox.top + buttonBox.height / 2;
          state.centerInViewport = buttonBox.width > 0 && buttonBox.height > 0 &&
            x >= 0 && y >= 0 && x < document.documentElement.clientWidth &&
            y < document.documentElement.clientHeight;
          if (state.centerInViewport) {
            const hit = document.elementFromPoint(x, y);
            if (!hit) state.centerHit = "none";
            else if (button.contains(hit)) state.centerHit = "button";
            else if (hit === legend) state.centerHit = "legend";
            else if (legend.contains(hit)) state.centerHit = "legend-child";
            else state.centerHit = canvas.contains(hit) ? "canvas" : "other";
          }
          return state;
        });
        evidence = await Promise.race([observation, cutoff]);
      } catch {
        // An unavailable sample leaves all fields unknown.
      } finally {
        clearTimeout(diagnosticTimer);
      }
      const fields = {
        baseSheet: ["active", "inactive"],
        baseRule: ["present", "absent"],
        legendPointer: ["none", "auto", "other"],
        rectanglesOverlap: [true, false],
        centerInViewport: [true, false],
        centerHit: ["none", "button", "legend", "legend-child", "canvas", "other"]
      };
      try {
        const note = Object.entries(fields).map(([name, allowed]) => {
          const value = evidence?.[name];
          return name + "=" + (allowed.includes(value) ? value : "unknown");
        }).join(" ");
        error.message += "\nEditor steps legend (after timeout, button center): " + note;
      } catch { /* Preserve the original error if its message is not writable. */ }
    }
    throw error;
  }
  await expect("editor-steps","画布切换步骤");
  await page.locator(".editor-mode [data-go='editor-source']").click();
  await expect("editor-source","步骤切换源码");
  await page.keyboard.press("Control+k");
  await expect("command-palette","键盘打开命令菜单");
  await page.keyboard.press("Escape");
  await expect("editor-source","关闭命令菜单返回源码上下文");
  await page.locator(".workbar [data-go='run-config']").click();
  await expect("run-config","从源码打开运行准备");
  await page.locator(".modal-footer [data-go='run-running']").click();
  await expect("run-running","确认运行跳转到监控");
  await page.locator(".page-header [data-go='run-pausing']").click();
  await expect("run-pausing","暂停先进入处理中状态");
  await render("emergency");
  if (!await page.locator("[data-confirm-button]").isDisabled()) throw new Error("接管确认缺少勾选门槛");
  await page.locator("[data-confirm-guard]").check();
  await page.locator("[data-confirm-button]").click();
  await expect("workspace","急停本地确认后返回工作空间");
  if (await page.locator(".workbar").innerText().then(x=>x.includes("输入已锁定"))) throw new Error("锁定未解除");
  await render("cleanup-failed");
  await page.locator(".workbar [data-go='emergency']").click();
  await expect("emergency","清理失败进入接管确认");
  if (!await page.locator(".modal").innerText().then(x=>x.includes("输入释放尚未确认"))) throw new Error("未确认状态被覆盖");
  checks.push({name:"接管确认保留原有未确认状态",result:"pass"});
  await render("target-select");
  await page.locator(".modal-body [data-go='target-display']").click();
  await expect("target-display","窗口选择切换屏幕区域");
  await page.locator(".modal-footer [data-go='capture-overlay']").click();
  await expect("capture-overlay","区域选择进入截图覆盖层");
  await page.keyboard.press("Escape");
  await expect("target-display","取消截图返回显示范围选择");
  await render("format-incompatible");
  await page.locator(".state-card [data-go='workspace-readonly']").click();
  await expect("workspace-readonly","不兼容格式进入只读目录");
  if (await page.locator(".page-header").innerText().then(x=>x.includes("新建流程"))) throw new Error("只读模式出现写入口");
  checks.push({name:"只读模式关闭新建入口",result:"pass"});
  await render("editor-dark");
  await page.locator(".editor-toolbar [data-go='flow-parameters']").click();
  await expect("flow-parameters","暗色工作台打开参数抽屉");
  if (!await page.locator(".app-window").evaluate(e=>e.classList.contains("dark"))) throw new Error("弹窗丢失暗色主题");
  await page.keyboard.press("Escape");
  await expect("editor-dark","抽屉关闭返回暗色工作台");
  await render("editor-narrow");
  await page.locator(".editor-toolbar [data-go='flow-parameters']").click();
  await expect("flow-parameters","窄窗口打开参数抽屉");
  const width = await page.locator(".app-window").evaluate(e=>e.getBoundingClientRect().width);
  if (width !== 800) throw new Error("窄窗口尺寸丢失");
  checks.push({name:"抽屉保留800像素视口",result:"pass"});
  await render("create-workspace");
  await page.locator(".modal-body [data-go='native-folder']").click();
  await expect("native-folder","新建工作空间选择目录");
  await page.locator(".native-bottom .primary[data-go='create-workspace']").click();
  await expect("create-workspace","选择目录返回原表单");
  await page.keyboard.press("Escape");
  await expect("recent","取消新建返回最近工作空间");
  await render("assets");
  await page.locator(".page-header [data-go='templates-source']").click();
  await expect("templates-source","资产进入批量模板制作");
  const weights=page.getByRole("spinbutton",{name:"轮廓权重",exact:true});
  await weights.fill("0");
  await page.getByRole("spinbutton",{name:"颜色权重",exact:true}).fill("0");
  await page.getByRole("spinbutton",{name:"角点权重",exact:true}).fill("0");
  await page.locator(".page-header [data-ve-validate]").click();
  if(!await page.locator("[data-ve-error]").innerText().then(x=>x.includes("至少启用")))throw new Error("未拒绝全零算法");
  checks.push({name:"模板检测拒绝全零算法",result:"pass"});
  await weights.fill("0.5");
  await page.locator(".page-header [data-ve-validate]").click();
  await expect("templates-progress","合法参数开始模板提取");
  await page.getByRole("button",{name:"取消提取",exact:true}).click();
  await expect("templates-cancelled","模板提取取消保留设置");
  {
    await render("templates-candidates");
    const area=page.locator("#stage > .app-window[data-screen='templates-candidates'] .ve-template-candidates");
    const score=area.locator("[data-ve-score]");
    const verify=async(name,threshold,visible,selected,outside)=>{
      const text=threshold==="0"?"已选 "+selected.length+" 项":"已选 "+selected.length+" 项（其中筛选外 "+outside+" 项）";
      const visibleIds=await area.locator("[data-ve-card]:visible").evaluateAll(cards=>cards.map(card=>Number(card.dataset.candidate)).join(","));
      const checkedIds=await area.locator("[data-ve-candidate]:checked").evaluateAll(items=>items.map(item=>item.value).join(","));
      const stored=await page.evaluate(()=>window.DW_DESIGN_STATE.templates.selected.join(","));
      const submitState=await area.locator("[data-ve-require-selection]").evaluateAll((buttons,empty)=>buttons.length===2&&buttons.every(button=>button.disabled===empty),selected.length===0);
      if(await score.inputValue()!==threshold||visibleIds!==visible.join(",")||checkedIds!==selected.join(",")||stored!==selected.join(",")||
        await area.locator("[data-ve-visible-count]").textContent()!=="显示 "+visible.length+" / 6 项 · 按评分与位置排序"||
        await area.locator("[data-ve-selection]").textContent()!==text||!submitState||
        await area.locator("[data-ve-visible-count]").getAttribute("role")!=="status"||
        await area.locator("[data-ve-selection]").getAttribute("role")!=="status"||
        !await area.locator(".ve-candidate-toolbar").evaluate(toolbar=>toolbar.scrollWidth<=toolbar.clientWidth)){
        throw Error(name);
      }
      checks.push({name,result:"pass"});
    };
    const all=[0,1,2,3,4,5],initial=[0,1,2,3];
    const naming=await page.evaluate(()=>{const t=window.DW_DESIGN_STATE.templates;return {version:t.version,expiresAt:t.expiresAt};});
    await verify("候选默认显示与全量选集计数","0",all,initial,0);
    await score.focus();
    await score.selectOption("0.95");
    await verify("评分0.95保留筛选外两项已选候选","0.95",[0,1],initial,2);
    await score.selectOption("0.9");
    await verify("评分0.90显示四项且筛选外已选为零","0.9",[0,1,2,3],initial,0);
    await score.selectOption("0");
    await verify("恢复全部评分显示原六项且保留选集","0",all,initial,0);
    if(!await score.evaluate(el=>el===document.activeElement)||!await page.evaluate(original=>{
      const t=window.DW_DESIGN_STATE.templates;
      return !t.namingDirty&&t.proposal===null&&t.version===original.version&&t.expiresAt===original.expiresAt;
    },naming))throw Error("评分筛选改变了原选择焦点、命名状态或候选有效期");
    await score.selectOption("0.95");
    await area.locator("[data-ve-select='all']").click();
    await verify("筛选中全选仍覆盖全部六项并报告四项筛选外已选","0.95",[0,1],all,4);
    await area.locator("[data-ve-candidate][value='1']").uncheck();
    await verify("筛选中逐项取消更新全量选集和筛选外计数","0.95",[0,1],[0,2,3,4,5],4);
    await score.selectOption("0.9");
    await verify("更换评分只更新当前可见数和筛选外已选数","0.9",[0,1,2,3],[0,2,3,4,5],2);
    await area.locator("[data-ve-select='invert']").click();
    await verify("筛选中反选仍作用于全部六项","0.9",[0,1,2,3],[1],0);
    await area.locator("[data-ve-select='none']").click();
    await verify("筛选中取消所选清空全部选集并禁用命名入口","0.9",[0,1,2,3],[],0);
    await score.selectOption("0");
    await verify("清空筛选显示全部候选且不恢复已取消选择","0",all,[],0);
  }
  await render("templates-candidates");
  await page.locator("[data-ve-select='none']").click();
  if(!await page.locator(".page-header [data-ve-require-selection]").isDisabled())throw new Error("空选集仍可命名");
  checks.push({name:"模板空选集禁止命名",result:"pass"});
  await page.locator("[data-ve-select='all']").click();
  if(!await page.locator("[data-ve-selection]").innerText().then(x=>x.includes("6")))throw new Error("全选计数错误");
  await page.locator("[data-ve-score]").selectOption("0.95");
  if(await page.locator("[data-ve-card]:visible").count()!==2)throw new Error("候选评分筛选错误");
  checks.push({name:"模板候选全选与评分筛选",result:"pass"});
  await page.locator(".page-header [data-ve-require-selection]").click();
  await expect("templates-naming","候选选集进入命名预览");
  await render("templates-conflict");
  if(!await page.getByRole("button",{name:"确认名称",exact:true}).isDisabled())throw new Error("冲突名称仍可提交");
  checks.push({name:"名称冲突禁止提交",result:"pass"});
  await render("observations-config");
  await page.locator("[data-go='capture-overlay']").click();
  await expect("capture-overlay","观察配置选择截图区域");
  await page.getByRole("button",{name:"完成选区",exact:true}).click();
  await expect("observations-config","选区完成返回观察配置");
  await render("observations-history");
  await page.locator("[data-ve-from]").fill("2026-10-30T00:00");
  await page.locator("[data-ve-until]").fill("2026-10-29T00:00");
  await page.locator("[data-ve-query]").click();
  if(!await page.locator("[data-ve-query-error]").innerText().then(x=>x.includes("早于")))throw new Error("无效时间范围未被拒绝");
  checks.push({name:"观察查询拒绝反向时间范围",result:"pass"});
  await page.locator("[data-ve-from]").fill("2026-10-29T00:00");
  await page.locator("[data-ve-until]").fill("2026-10-30T00:00");
  await page.locator("[data-ve-state]").selectOption({label:"失败"});
  await page.locator("[data-ve-query]").click();
  if(await page.locator("[data-ve-record]:visible").count()!==1)throw new Error("观察状态筛选失败");
  if(await page.locator("[data-ve-record]:visible").getAttribute("data-record")!=="failed")throw new Error("筛选记录身份错误");
  checks.push({name:"观察历史按状态筛选",result:"pass"});
  await page.getByRole("button",{name:"导出当前结果",exact:true}).click();
  await expect("observations-export","查询结果进入固定导出预览");
  const filteredExport=await page.locator(".ve-observations").innerText();
  if(!filteredExport.includes("1 条已保存记录")||!filteredExport.includes("失败"))throw new Error("查询导出未保留已筛选记录");
  checks.push({name:"查询导出保留筛选范围",result:"pass"});
  await render("observations-save-error");
  const download=page.waitForEvent("download");
  await page.locator("[data-ve-recovery]").click();
  const recoveryDownload=await download;
  if(recoveryDownload.suggestedFilename()!=="observation-recovery.json")throw new Error("恢复文件错误");
  const recoveryStream=await recoveryDownload.createReadStream();
  if(!recoveryStream)throw new Error("恢复文件内容不可读取");
  let recoveryText="";
  for await(const chunk of recoveryStream)recoveryText+=chunk.toString("utf8");
  const recovery=JSON.parse(recoveryText);
  if(recovery.state!=="persistenceFailed"||recovery.output?.count!==3||recovery.targetName!=="报表中心")throw new Error("恢复文件与未保存记录不一致");
  if(recovery.capturedAt!=="2026-10-29T01:41:30Z"||recovery.completedAt!=="2026-10-29T01:41:34Z")throw new Error("恢复文件时间或时区错误");
  if(recovery.usage?.inputTokens!==380||recovery.usage?.outputTokens!==64||recovery.connectionVersion!==2)throw new Error("恢复文件遗漏连接版本或模型用量");
  checks.push({name:"观察保存失败可导出关联一致的独立恢复文件",result:"pass"});
  await render("connection-template-error");
  await page.getByRole("button",{name:"校验并预览",exact:true}).click();
  if(!await page.locator("[data-extra-feedback]").innerText().then(x=>x.includes("占位符")))throw new Error("未知占位符未被拒绝");
  checks.push({name:"图像模板拒绝未知占位符",result:"pass"});
  await page.locator("[data-extra-field='template']").fill('{"type":"image_url","image_url":{"url":"{{imageDataUrl}}","detail":"{{detail}}"}}');
  await page.getByRole("button",{name:"校验并预览",exact:true}).click();
  await expect("connection-message-preview","图像模板校验后预览消息");
  await render("mcp-transport-error");
  await page.locator("[data-extra='transport-enable']").click();
  if(!await page.locator("[data-extra-feedback]").innerText().then(x=>x.includes("TLS")))throw new Error("非回环监听缺少TLS未拒绝");
  checks.push({name:"网络监听拒绝缺少TLS的非回环地址",result:"pass"});
  await page.locator("[data-extra-field='host']").fill("127.0.0.1");
  await page.locator("[data-extra-field='port']").fill("80");
  await page.locator("[data-extra='transport-enable']").click();
  if(!await page.locator("[data-extra-feedback]").innerText().then(x=>x.includes("1024")))throw new Error("错误端口未拒绝");
  checks.push({name:"网络监听校验端口范围",result:"pass"});
  await page.locator("[data-extra-field='port']").fill("8765");
  await page.locator("[data-extra='transport-enable']").click();
  await expect("mcp-listener","有效监听配置进入状态页");
  await render("mcp-transport");
  if(await page.locator("[data-extra-field='transport']").inputValue()!=="Streamable HTTP")throw Error("默认接入方式不是 Streamable HTTP");
  const protocols=await page.locator("[data-mcp-protocols]").innerText();
  if(!protocols.includes("2026-07-28")||!protocols.includes("2025-11-25"))throw Error("主协议或兼容版本未显示");
  checks.push({name:"默认接入展示主协议与兼容版本",result:"pass"});
  await page.locator("[data-extra-field='transport']").selectOption("HTTP+SSE（旧客户端）");
  const legacy=await page.locator("[data-mcp-protocols]").innerText();
  if(legacy.includes("2026-07-28")||!legacy.includes("2025-11-25"))throw Error("旧传输暴露了新版协议");
  await page.locator("[data-extra='transport-enable']").click();
  await expect("mcp-listener","旧客户端传输按选择启用");
  if(!await page.locator(".extra-page").innerText().then(x=>x.includes("/sse")))throw Error("旧传输启用后入口未同步");
  checks.push({name:"旧传输仅使用兼容协议与对应入口",result:"pass"});
  await render("mcp-transport");
  await page.locator("[data-extra-field='transport']").selectOption("stdio");
  await page.locator("[data-extra-field='port']").fill("80");
  await page.locator("[data-extra='transport-enable']").click();
  await expect("mcp-listener","stdio 不依赖网络端口配置");
  if(!await page.locator(".extra-page").innerText().then(x=>x.includes("进程接入已配置")))throw Error("stdio 被显示成网络监听");
  await render("mcp-transport");
  await page.locator("[data-extra-field='transport']").selectOption("Streamable HTTP");
  await page.locator("[data-extra='transport-enable']").click();
  await expect("mcp-listener","恢复默认双代 HTTP 接入");
  await render("mcp-token-revoke");
  await page.getByRole("combobox",{name:"运行处置",exact:true}).selectOption({label:"保留关联运行"});
  await page.locator(".extra-page [data-extra='token-revoke']").click();
  await expect("mcp-tokens","撤销令牌前选择关联运行处置");
  await render("mcp-prompts");
  await page.locator("[data-extra-field='description']").fill("检查指定流程中的目标绑定。");
  await page.locator("[data-extra='prompt-preview']").click();
  if(!await page.locator("[data-prompt-preview]").innerText().then(x=>x.includes("目标绑定")))throw new Error("预设任务未预览填写参数");
  checks.push({name:"预设任务预览使用已填写参数",result:"pass"});
  await page.locator("[data-mcp-prompt-select]").selectOption("deskweave_debug_workflow");
  if(!await page.locator("[data-extra-field='issue']").isVisible())throw new Error("诊断任务缺少问题字段");
  await page.locator("[data-extra-field='issue']").fill("检查目标失效后的停止状态。");
  await page.locator("[data-extra='prompt-preview']").click();
  if(!await page.locator("[data-prompt-preview]").innerText().then(x=>x.includes("停止状态")))throw new Error("诊断任务参数未进入预览");
  checks.push({name:"预设任务按目录切换参数与消息模板",result:"pass"});
  await render("mcp-tools");
  if(await page.locator("[data-mcp-tool-select] option").count()!==await page.evaluate(()=>window.DW_CATALOG.mcpModels.tools.length))throw new Error("工具目录不完整");
  await page.locator("[data-mcp-tool-select]").selectOption("deskweave_template_commit");
  if(!await page.locator("[data-mcp-tool-info]").innerText().then(x=>x.includes("template.commit")))throw new Error("工具详情未切换");
  checks.push({name:"完整工具目录与参数详情切换",result:"pass"});
  await render("mcp-resources");
  if(await page.locator("[data-mcp-resource-select] option").count()!==12)throw new Error("资源目录不完整");
  checks.push({name:"完整资源模板目录",result:"pass"});

  await render("observations-detail");
  await page.getByRole("button",{name:"导出本条记录",exact:true}).click();
  await expect("observations-export","单条记录进入独立导出预览");
  if(!await page.locator(".ve-observations").innerText().then(x=>x.includes("1 条已保存记录")))throw new Error("单条导出范围错误");
  checks.push({name:"单条观察导出固定一条记录",result:"pass"});
  await render("run-start-values");
  await page.locator("[data-extra-field='start-x']").fill("");
  await page.locator("[data-extra='start-prepare']").click();
  if(!await page.locator("[data-extra-feedback]").innerText().then(x=>x.includes("坐标")))throw new Error("节点启动缺值未拒绝");
  checks.push({name:"指定入口缺少初始值时禁止准备",result:"pass"});
  await page.locator("[data-extra-field='start-x']").fill("1280");
  await page.locator("[data-extra='start-prepare']").click();
  await expect("run-start-ready","指定入口补值后通过启动准备");
  await render("run-variable-conflict");
  await page.getByRole("button",{name:"重新读取变量",exact:true}).click();
  await expect("run-shared-variables","共享写入冲突重新读取快照");
  const base = new URL(page.url());base.search="";base.hash="editor-graph";
  await page.goto(base.href);
  await page.waitForFunction(()=>window.DW_READY==="editor-graph");
  await page.locator('.review-link[data-screen="connection-test-stale"]').click();
  await expect('connection-test-stale','原型目录入口初始化所选状态');
  await page.evaluate(()=>{window.DW_DESIGN_STATE.authoring.test.draft.model='edited-model';});
  await page.locator('.review-link[data-screen="connection-test-stale"]').click();
  if(await page.evaluate(()=>window.DW_DESIGN_STATE.authoring.test.draft.model)!=='vision-local-v2')throw Error('重新选择画板未初始化对应状态');
  checks.push({name:'明确重选原型画板重新初始化',result:'pass'});
  await render("templates-source");
  await page.locator(".page-header [data-ve-validate]").click();
  await expect("templates-candidates","模板提取完成后进入候选结果");
  await render("templates-export");
  await page.locator(".page-header [data-go='templates-exporting']").click();
  await expect("templates-export-succeeded","模板导出完成后显示文件结果");
  await render("observations-export");
  await page.locator(".page-header [data-go='observations-exporting']").click();
  await expect("observations-export-succeeded","观察导出完成后显示文件结果");
  await render("observations-history");
  await page.locator("[data-go='observations-busy']").click();
  await expect("observations-busy","忙碌跳过打开对应记录详情");
  if(!await page.locator(".ve-observations").innerText().then(x=>x.includes("09:42:30")))throw new Error("忙碌记录时间不匹配");
  checks.push({name:"历史与忙碌详情的记录关联一致",result:"pass"});
  await render("observations-detail");
  await page.getByRole("button",{name:"导出本条记录",exact:true}).click();
  await expect("observations-export","单条导出返回选项");
  await page.locator("[data-ve-export-format]").selectOption("CSV");
  await page.locator("[data-ve-export-images]").uncheck();
  await page.locator(".page-header [data-go='observations-exporting']").click();
  await expect("observations-export-succeeded","单条 CSV 导出完成");
  const summary=await page.locator(".ve-success").innerText();
  if(!summary.includes("1 条已保存记录")||!summary.includes("CSV")||!summary.includes("0 张截图"))throw new Error("导出格式或截图选择未生效");
  checks.push({name:"导出完成摘要保持记录格式与截图选择",result:"pass"});
  await render("observations-history");
  await page.locator("[data-ve-state]").selectOption({label:"跳过"});
  await page.locator("[data-ve-query]").click();
  if(await page.locator("[data-ve-record]:visible").count()!==2)throw new Error("两种跳过记录未正确筛选");
  await page.getByRole("button",{name:"导出当前结果",exact:true}).click();
  await expect("observations-export","跳过记录进入查询导出");
  if(!await page.locator(".ve-observations").innerText().then(x=>x.includes("2 条已保存记录")))throw new Error("跳过记录导出范围错误");
  await page.locator(".page-header [data-go='observations-exporting']").click();
  await expect("observations-export-succeeded","跳过记录导出完成");
  const skippedSummary=await page.locator(".ve-success").innerText();
  if(!skippedSummary.includes("JSONL")||!skippedSummary.includes("1 张截图"))throw new Error("未采集图像的忙碌记录生成了截图");
  checks.push({name:"查询导出区分有截图与未采集图像的跳过记录",result:"pass"});
  await render("observations-history");
  await page.locator("[data-ve-state]").selectOption({label:"未保存"});
  await page.locator("[data-ve-query]").click();
  if(await page.locator("[data-ve-record]:visible").count()!==1)throw new Error("未保存记录筛选错误");
  await page.getByRole("button",{name:"导出当前结果",exact:true}).click();
  await expect("observations-export","未保存查询进入导出检查");
  if(!await page.getByRole("button",{name:"没有可导出记录",exact:true}).isDisabled())throw new Error("未保存结果被当作正式记录导出");
  checks.push({name:"未保存查询不混入正式记录导出",result:"pass"});
  await render("observations-history");
  await page.locator("[data-ve-from]").fill("2026-10-30T00:00");
  await page.locator("[data-ve-until]").fill("2026-10-31T00:00");
  await page.locator("[data-ve-query]").click();
  if(await page.locator("[data-ve-record]:visible").count()!==0)throw new Error("时间筛选未应用");
  checks.push({name:"观察查询按实际时间区间过滤",result:"pass"});
  await render("observations-history");
  await page.locator("[data-ve-from]").fill("2026-10-29T09:42");
  await page.locator("[data-ve-until]").fill("2026-10-29T09:43");
  await page.locator("[data-ve-query]").click();
  const boundaryRecords=await page.locator("[data-ve-record]:visible").evaluateAll(rows=>rows.map(row=>row.dataset.record));
  if(boundaryRecords.join(",")!=="busy,failed")throw new Error("时间边界未保持开始包含、结束不含");
  checks.push({name:"观察时间区间开始包含、结束不含",result:"pass"});
  await render("editor-graph");
  await page.locator("#screen-search").fill("急停");
  const filtered = await page.locator(".review-link").count();
  if(filtered<1||filtered>3)throw new Error("画册搜索未过滤");
  checks.push({name:"画册目录搜索",result:"pass"});
  await page.locator("#screen-search").fill("");
  await page.locator(".review-link[data-screen='settings-mcp']").click();
  await expect("settings-mcp","画册目录跳转到MCP设置");
  const overflow = await page.evaluate(()=>document.documentElement.scrollWidth>window.innerWidth+2);
  if(overflow)throw new Error("画册存在水平溢出");
  checks.push({name:"画册浏览布局",result:"pass"});
  const assertState = async (name, predicate) => {
    if (!await page.evaluate(predicate)) throw new Error(name);
    checks.push({name,result:"pass"});
  };
  const preserve = async id => {
    await page.evaluate(id=>window.DW_PROTOTYPE.go(id),id);
    try{await page.waitForFunction(id=>window.DW_READY===id,id);}catch(error){throw new Error("保持上下文打开 "+id+" 失败；当前 "+await page.evaluate(()=>window.DW_READY)+"；上一检查 "+(checks.at(-1)?.name||"开始")+"；"+error.message);}
  };
  await render("templates-candidates");
  await page.locator("[data-ve-select='none']").click();
  await page.locator("[data-ve-candidate][value='1']").check();
  await page.locator("[data-ve-candidate][value='4']").check();
  await page.locator(".page-header [data-ve-require-selection]").click();
  await expect("templates-naming","自选候选进入命名");
  await assertState("命名只包含实际选择的两项",()=>window.DW_DESIGN_STATE.templates.proposal.items.map(x=>x.index).join(',')==='1,4');
  if(await page.locator("[data-ve-name]").count()!==2)throw new Error("命名预览未按选集显示");
  await page.locator("[data-ve-field='naming-mode']").selectOption({label:"仅规则命名"});
  await page.locator("[data-ve-field='naming-prefix']").fill("月度");
  await page.locator("[data-ve-field='naming-index']").fill("5");
  if(!await page.locator("[data-ve-template-confirm]").isDisabled())throw new Error("改策略后仍能确认旧预览");
  checks.push({name:"修改命名策略立即失效旧预览",result:"pass"});
  await page.locator("[data-ve-names-preview]").click();
  await assertState("规则模式使用指定前缀与序号命名",()=>{
    const t=window.DW_DESIGN_STATE.templates;
    return t.proposal.items.every(x=>x.source==='rule'&&x.name.startsWith('月度_'))&&t.proposal.items[0].name.endsWith('_005')&&t.proposal.items[1].name.endsWith('_006');
  });
  await page.locator("[data-ve-template-confirm]").click();
  await expect("templates-review","确认实际选集与名称");
  await page.locator("[data-ve-template-commit]").click();
  await expect("templates-saving","模板保存先进入作业状态");
  await assertState("保存回执未伪装最终批次",()=>{const t=window.DW_DESIGN_STATE.templates;return t.operation.state==='running'&&t.batches===0&&!t.assets;});
  await expect("templates-batch","模板作业完成后进入资产批次");
  await assertState("批次保留实际两项与命名结果",()=>{const t=window.DW_DESIGN_STATE.templates;return t.operation.state==='succeeded'&&t.batches===1&&t.assets.map(x=>x.index).join(',')==='1,4'&&t.assets.every(x=>x.name.startsWith('月度_'));});
  await preserve("templates-export");
  if(!await page.locator(".ve-templates").innerText().then(x=>x.includes("月度_")&&x.includes("2 个")))throw new Error("模板导出没有使用保存选集");
  checks.push({name:"模板导出沿用正式批次选集",result:"pass"});
  await render("templates-receipt-unknown");
  const originalOperation=await page.evaluate(()=>window.DW_DESIGN_STATE.templates.operation.id);
  await page.locator("[data-ve-template-query]").click();
  await expect("templates-batch","丢失回执查询原作业");
  if(!await page.evaluate(id=>{const t=window.DW_DESIGN_STATE.templates;return t.operation.id===id&&t.batches===1;},originalOperation))throw new Error("查询回执重复创建批次");
  checks.push({name:"查询原回执只产生一个批次",result:"pass"});
  await render("templates-naming");
  await page.evaluate(()=>window.DW_DESIGN_STATE.templates.expiresAt=Date.now()-1);
  await page.locator("[data-ve-template-confirm]").click();
  await expect("templates-expired","到期候选禁止确认保存");
  await assertState("到期没有创建保存作业",()=>window.DW_DESIGN_STATE.templates.operation===null);
  await page.locator("[data-ve-template-reset]").click();
  await expect("templates-source","候选到期后返回来源设置");
  await render("templates-naming");
  await page.locator(".page-header [data-go='templates-candidates']").click();
  await page.locator("[data-ve-candidate][value='0']").uncheck();
  await assertState("修改候选选集清除旧名称预览",()=>window.DW_DESIGN_STATE.templates.proposal===null&&!window.DW_DESIGN_STATE.templates.selected.includes(0));
  await render("observations-config");
  await page.getByRole("spinbutton",{name:"检查周期（秒）",exact:true}).fill("45");
  await page.getByRole("spinbutton",{name:"请求超时（秒）",exact:true}).fill("20");
  await page.locator("[data-ve-session-detached]").check();
  await page.locator("[data-ve-session-start]").click();
  await expect("observations-running","启动后台持续观察");
  await assertState("后台选择同步到启动参数与会话状态",()=>{const o=window.DW_DESIGN_STATE.observations;return o.detached&&o.lastStartRequest.detached&&o.sessionState==='running';});
  if(!await page.locator(".ve-observations").innerText().then(x=>x.includes("45 秒")&&x.includes("20 秒")))throw new Error("观察会话未显示实际配置");
  checks.push({name:"观察会话显示本次周期与超时配置",result:"pass"});
  await page.evaluate(()=>window.DW_DESIGN_STATE.beforeCloseStudio());
  await assertState("关闭工作台保留明确后台观察",()=>window.DW_DESIGN_STATE.observations.sessionState==='running');
  await page.locator("[data-ve-session-stop]").click();
  await expect("observations-stopping","观察停止先进入取消收尾");
  await assertState("停止收尾状态写入共享会话",()=>window.DW_DESIGN_STATE.observations.sessionState==='stopping');
  await expect("observations-stopped","停止收尾完成进入终态");
  await preserve("observations-center");
  await assertState("概览沿用已结束会话",()=>window.DW_DESIGN_STATE.observations.sessionState==='stopped');
  if(await page.locator("[data-ve-session-stop]").count())throw new Error("结束后中心仍显示停止动作");
  checks.push({name:"结束会话的概览同步移除停止动作",result:"pass"});
  await render("observations-config");
  await page.locator("[data-ve-session-start]").click();
  await page.evaluate(()=>window.DW_DESIGN_STATE.beforeCloseStudio());
  await assertState("前台观察随所属工作台关闭结束",()=>{const o=window.DW_DESIGN_STATE.observations;return !o.detached&&o.sessionState==='stopped';});
  await render("observations-busy");
  await assertState("忙碌跳过保留检查时间且无实际采集",()=>{const r=window.DW_DESIGN_STATE.observations.records.find(x=>x.key==='busy');return !!r.checkedAt&&r.capturedAt===null&&r.frameId===null&&r.screenshotResource===null&&r.skipReason==='busy'&&r.difference===null&&r.usage.inputTokens===0&&r.usage.outputTokens===0;});
  await render("observation");
  await page.locator("[data-ve-field='single-prompt']").fill("读取本次报表状态");
  await page.locator("[data-ve-single-start]").click();
  await expect("observation-running","单次观察进入独立作业");
  await page.locator("[data-ve-single-cancel]").click();
  await expect("observation-cancelled","单次取消使用独立结果页");
  await assertState("取消单次不改变持续会话",()=>{const o=window.DW_DESIGN_STATE.observations;return o.single.state==='cancelled'&&o.sessionState==='running'&&o.single.record.sessionKey===null&&o.single.record.runId===null;});
  await page.getByRole("button",{name:"返回配置",exact:true}).click();
  await page.locator("[data-ve-single-start]").click();
  await expect("observation-succeeded","新单次观察成功保存独立记录");
  await assertState("单次成功保存唯一记录与用量",()=>{const o=window.DW_DESIGN_STATE.observations,r=o.single.record;return o.single.state==='succeeded'&&r.sessionKey===null&&r.usage.inputTokens>0&&o.records.filter(x=>x.key===r.key).length===1;});
  await preserve("observations-history");
  await page.locator("[data-ve-field='query-session']").selectOption({label:"单次观察"});
  await page.locator("[data-ve-query]").click();
  await assertState("会话筛选固定本次单次观察成员",()=>{const o=window.DW_DESIGN_STATE.observations;return o.query.session==='single'&&o.querySnapshot.keys.length===2&&o.querySnapshot.keys.every(key=>o.records.find(x=>x.key===key).sessionKey===null);});
  await page.locator("[data-ve-field='query-sort']").selectOption({label:"最早优先"});
  await assertState("排序控件改变快照成员次序",()=>{const o=window.DW_DESIGN_STATE.observations,t=o.querySnapshot.keys.map(key=>o.records.find(x=>x.key===key).checkedAt);return o.query.sort==='oldest'&&t.every((x,i)=>i===0||x>=t[i-1]);});
  const priorQuery=await page.evaluate(()=>window.DW_DESIGN_STATE.observations.querySnapshot.id);
  await page.evaluate(()=>window.DW_DESIGN_STATE.observations.querySnapshot.expiresAt=Date.now()-1);
  await page.locator("[data-ve-export-query]").click();
  await expect("observations-query-expired","过期快照拒绝继续导出");
  await page.locator("[data-ve-query-refresh]").click();
  await expect("observations-history","过期查询重新取得快照");
  if(!await page.evaluate(id=>{const o=window.DW_DESIGN_STATE.observations;return o.querySnapshot.id!==id&&o.query.session==='single'&&o.query.sort==='oldest'&&o.querySnapshot.expiresAt>Date.now();},priorQuery))throw new Error("重新查询丢失条件或仍用旧快照");
  checks.push({name:"重新查询保留会话与排序条件",result:"pass"});
  await render("observation");
  await page.locator("[data-ve-single-start]").click();
  if(await page.locator("[data-ve-single-timeout]").count())throw new Error("观察页面混入故障注入操作");
  await page.evaluate(()=>{window.DW_DESIGN_STATE.completeSingleObservation("failed");window.DW_PROTOTYPE.go("observation-error");});
  await expect("observation-error","单次超时使用独立失败页");
  await assertState("单次超时不会停止持续会话",()=>{const o=window.DW_DESIGN_STATE.observations;return o.single.state==='failed'&&o.sessionState==='running';});
  await render("mcp-token-revoke");
  await page.locator("[data-extra-field='token-stop-owned-runs']").selectOption({label:"保留关联运行"});
  await page.locator("[data-extra='token-revoke']").click();
  await assertState("保留运行选择仍撤销令牌会话与订阅",()=>{const d=window.DW_DESIGN_STATE,k=d.tokens;return k.items.find(x=>x.id==='report-assistant').state==='revoked'&&k.activeSessions===0&&k.resourceSubscriptions===0&&!k.lastRevocation.stopOwnedRuns&&d.runStateOverrides['monthly-report'].state==='paused';});
  await render("mcp-token-revoke");
  await page.locator("[data-extra='token-revoke']").click();
  await assertState("停止关联运行进入清理状态",()=>{const d=window.DW_DESIGN_STATE;return d.tokens.lastRevocation.stopOwnedRuns&&d.runStateOverrides['monthly-report'].state==='stopping';});
  await render("mcp-token-create");
  await page.locator("[data-extra-field='token-name']").fill("视觉核验");
  for(const item of await page.locator("[data-extra-permission]").all())await item.uncheck();
  await page.locator("[data-extra-permission='capture.read']").check();
  await page.locator("[data-extra-field='token-expiry']").selectOption({label:"1 小时"});
  await page.locator("[data-extra='token-issue']").click();
  await expect("mcp-token-created","所选能力创建客户端令牌");
  await assertState("创建令牌使用名称期限与实际能力",()=>{const k=window.DW_DESIGN_STATE.tokens;return k.lastIssue.name==='视觉核验'&&k.lastIssue.expiresInSeconds===3600&&k.lastIssue.permissions.join(',')==='capture.read'&&k.lastIssued.displayOnce;});
  await page.locator(".page-header [data-go='mcp-tokens']").click();
  await preserve("mcp-token-created");
  await assertState("令牌明文离开后不再次显示",()=>!window.DW_DESIGN_STATE.tokens.lastIssued.displayOnce);
  if(await page.locator(".extra-page").innerText().then(x=>x.includes("dws_example_")))throw new Error("返回页面再次泄露令牌明文");
  await render("connection-advanced");
  if(!await page.locator("[data-extra-revoke-credential]").isDisabled())throw new Error("保留凭据仍允许同时撤销");
  checks.push({name:"保留凭据禁用撤销选择",result:"pass"});
  await page.locator("[data-extra-field='key-mode']").selectOption({label:"替换凭据"});
  await page.locator("[data-extra-field='credential']").fill("synthetic-design-key");
  await page.locator("[data-extra-revoke-credential]").check();
  await page.locator("[data-extra='connection-save']").click();
  await expect("settings-connections","替换凭据后保存新连接版本");
  await assertState("显式撤销影响原凭据观察并保留新版本",()=>{const d=window.DW_DESIGN_STATE,c=d.connections;return c.lastSave.keyMode==='replace'&&c.lastSave.revokePreviousCredential&&c.revokedCredentialGenerations.includes(1)&&c.credentialGeneration===2&&c.version===4&&d.observations.sessionState==='failed';});
  await preserve("observations-center");
  if(!await page.locator(".ve-observations").innerText().then(x=>x.includes("撤销")||x.includes("失败")||x.includes("已停止")))throw new Error("观察概览未同步凭据撤销");
  checks.push({name:"凭据撤销后的观察概览同步状态",result:"pass"});
  await render("match-config-error");
  if(!await page.locator("[data-extra='match-apply']").isDisabled())throw new Error("重复尺度仍允许应用");
  await page.locator("[data-extra-field='match-scales']").fill("0.8, 1, 1.2");
  await page.locator("[data-extra-field='match-threshold']").fill("0.93");
  await page.locator("[data-extra='match-apply']").click();
  await expect("node-properties","修正匹配配置后应用节点");
  await assertState("匹配配置写入节点参数",()=>{const p=window.DW_CATALOG.fixture.workflow.nodes.find(x=>x.id==='locate').params;return p.scales.join(',')==='0.8,1,1.2'&&p.threshold===.93;});
  return {checks};
}
