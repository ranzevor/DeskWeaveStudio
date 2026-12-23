async page=>{
 const checks=[],contractOutputs=[];
 const url=new URL(page.url());
 if(url.searchParams.has('capture')){url.searchParams.delete('capture');await page.goto(url.href);}
 const state=()=>window.DW_DESIGN_STATE.completion;
 const render=async id=>{const size=await page.evaluate(id=>window.DW_CATALOG.screens.find(s=>s.id===id).viewport,id);await page.setViewportSize(size);await page.evaluate(id=>window.DW_PROTOTYPE.renderScreen(id),id);await page.waitForFunction(id=>window.DW_READY===id,id);};
 const click=async action=>{await page.locator('[data-cp-action="'+action+'"]').click();};
 const field=name=>page.locator('[data-cp-field="'+name+'"]');
 const assert=async(name,fn,arg)=>{if(!await page.evaluate(fn,arg))throw Error(name+'；当前 '+await page.evaluate(()=>window.DW_READY)+'；状态 '+await page.evaluate(()=>JSON.stringify(window.DW_READY?.startsWith('capture-')?window.DW_DESIGN_STATE.completion.roi:{})));checks.push({name,result:'pass'});};
 const collect=async(name,schema,fn)=>{const value=await page.evaluate(fn);if(value===undefined||value===null)throw Error('缺少契约输出：'+name);contractOutputs.push({name,schema,value});};
 await render('topology-edit');
 const original=await page.evaluate(()=>JSON.stringify(window.DW_DESIGN_STATE.completion.topology.workflow));
 await field('topo-target').selectOption({label:'校验下载结果'});await click('topo-apply');
 await assert('替换既有出口前保留原连接',()=>{const t=window.DW_DESIGN_STATE.completion.topology;return t.error.includes('确认')&&t.workflow.nodes.find(n=>n.id==='locate').on.next==='click';});
 await field('topo-confirm').check();await click('topo-apply');
 await assert('确认后应用连接并标记不可达草稿',()=>{const t=window.DW_DESIGN_STATE.completion.topology;return t.workflow.nodes.find(n=>n.id==='locate').on.next==='verify'&&window.DW_COMPLETION.api.topologyCheck(t.workflow).unreachable.includes('click');});
 await collect('控制关系草稿','workflow.schema.json',()=>window.DW_DESIGN_STATE.completion.topology.workflow);
 await field('topo-source').selectOption({label:'校验下载结果'});await field('topo-target').selectOption({label:'等待报表加载'});await field('topo-confirm').check();await click('topo-apply');
 await assert('图环连接拒绝且不覆盖已应用关系',()=>{const t=window.DW_DESIGN_STATE.completion.topology;return t.error.includes('图环')&&t.workflow.nodes.find(n=>n.id==='verify').on.next==='assert';});
 await click('topo-undo');
 if(!await page.evaluate(original=>JSON.stringify(window.DW_DESIGN_STATE.completion.topology.workflow)===original,original))throw Error('拓扑撤销未恢复原流程');checks.push({name:'拓扑撤销恢复原文档',result:'pass'});
 const beforeOrder=await page.evaluate(()=>JSON.stringify(window.DW_DESIGN_STATE.completion.topology.workflow));
 await page.locator('[data-cp-action="topo-up"][data-cp-node="click"]').click();
 if(!await page.evaluate(before=>JSON.stringify(window.DW_DESIGN_STATE.completion.topology.workflow)===before,beforeOrder))throw Error('步骤显示重排改变执行关系');checks.push({name:'步骤显示重排保持执行关系',result:'pass'});
 await assert('合法空终止出口不被当成缺失节点',()=>{const w=JSON.parse(JSON.stringify(window.DW_DESIGN_STATE.completion.topology.workflow));w.nodes.find(n=>n.id==='wait').on.next=null;return window.DW_COMPLETION.api.topologyCheck(w).valid;});
 await assert('拓扑卡片使用中文动作名称',()=>[...document.querySelectorAll('.cp-flow-node>small')].every(e=>!e.textContent.includes('.')));
 await render('expression-builder');
 await field('expr-raw').fill('{"$expr":');await click('expr-apply');
 await assert('不完整表达式保留原文和最后有效值',()=>{const e=window.DW_DESIGN_STATE.completion.expression;return e.raw==='{"$expr":'&&e.lastValid.$expr.op==='and'&&e.applied===null;});
 await click('expr-restore');
 const ast={$expr:{op:'and',args:[{$expr:{op:'equal',args:[{$expr:{op:'coalesce',args:[null,0,7]}},0]}},{$expr:{op:'greater',args:[{$expr:{op:'length',args:[[1,2,3]]}},2]}}]}};
 await field('expr-raw').fill(JSON.stringify(ast));await click('expr-validate');await click('expr-apply');
 await assert('复合条件生成统一AST并正确处理零值',()=>{const e=window.DW_DESIGN_STATE.completion.expression;return !!e.applied&&window.DW_COMPLETION.api.evaluate(e.applied)===true;});
 await collect('复合条件AST','values.schema.json#/$defs/value',()=>window.DW_DESIGN_STATE.completion.expression.applied);
 await assert('布尔短路不读取缺失路径',()=>window.DW_COMPLETION.api.evaluate({$expr:{op:'and',args:[false,{$expr:{op:'path',path:['vars','missing']}}]}})===false);
 await field('expr-raw').fill('{"$expr":{"op":"and","args":[7,true]}}');await click('expr-apply');
 await assert('类型错误不覆盖已应用条件',()=>{const e=window.DW_DESIGN_STATE.completion.expression;return e.error.includes('布尔')&&window.DW_COMPLETION.api.evaluate(e.applied)===true;});
 await render('expression-builder');
 const editedAst=await page.evaluate(()=>JSON.parse(window.DW_DESIGN_STATE.completion.expression.raw));editedAst.$expr.args[0].$expr.args[1]=10;
 await field('expr-raw').fill(JSON.stringify(editedAst));await page.locator('[data-cp-select-expr="1"]').click();await field('expr-mode').selectOption({label:'字面量'});await field('expr-literal').fill('false');await click('expr-replace');
 await assert('结构树编辑保留未校验JSON中的其他操作数',()=>{const e=window.DW_DESIGN_STATE.completion.expression,ast=JSON.parse(e.raw);return ast.$expr.args[0].$expr.args[1]===10&&ast.$expr.args[1]===false;});
 await field('expr-raw').fill('{"$expr":{"op":"and","args":[7,true]}}');await page.locator('[data-cp-select-expr=""]').click();
 await assert('无效JSON值切换结构树时保留原文',()=>{const e=window.DW_DESIGN_STATE.completion.expression;return e.raw==='{"$expr":{"op":"and","args":[7,true]}}'&&!!e.error;});
 await render('trajectory-repair-many');await click('trim-preview');
 await assert('未选配对策略时不生成裁剪结果',()=>{const t=window.DW_DESIGN_STATE.completion.trim;return !!t.error&&t.output===null;});
 await click('trim-repair-all');await click('trim-preview');
 await assert('裁剪预览显示每次相对移动的时间与带符号位移',()=>{
  const rows=[...document.querySelectorAll('tr')].filter(row=>row.cells[1]?.textContent==='相对移动').map(row=>[...row.cells].map(cell=>cell.textContent));
  return JSON.stringify(rows)===JSON.stringify([['150 ms','相对移动','水平 +18 · 垂直 -6（来源单位）'],['800 ms','相对移动','水平 +7 · 垂直 +4（来源单位）']]);
 });
 await click('trim-apply');
 await assert('精确裁剪输出左闭右开且时间归零',()=>{const t=window.DW_DESIGN_STATE.completion.trim;return t.outputDurationUs===1000000&&t.output.events[0].atUs===0&&t.output.events.every(e=>e.atUs>=0&&e.atUs<1000000);});
 await assert('裁剪保留全部累计相对位移',()=>{const a=window.DW_DESIGN_STATE.completion.trim.output.events.filter(e=>e.kind==='pointer.delta');return a.reduce((s,e)=>s+e.dx,0)===25&&a.reduce((s,e)=>s+e.dy,0)===-2;});
 await collect('配对修复后轨迹','trajectory.schema.json',()=>window.DW_DESIGN_STATE.completion.trim.output);
 await click('trim-undo');await assert('裁剪撤销保留完整源轨迹',()=>{const t=window.DW_DESIGN_STATE.completion.trim;return t.output===null&&t.source.events.length===8;});
 await assert('轨迹事件使用可读动作名称',()=>![...document.querySelectorAll('td')].some(e=>/key\.down|key\.up|pointer\.button|pointer\.delta/.test(e.textContent)));
 await page.evaluate(()=>{
  const t=window.DW_DESIGN_STATE.completion.trim;
  t.source.formatVersion='1.1';
  t.source.source=JSON.parse(JSON.stringify(window.DW_CATALOG.platformFixtures['macos-cross-display'].source));
  t.source.events=t.source.events.map(e=>e.kind==='pointer.delta'?{...e,dx:-0.5,dy:0}:e);
  t.source.events.push({kind:'pointer.scroll',dx:0,dy:-2,atUs:1100000});
  t.source.events.sort((a,b)=>a.atUs-b.atUs);
 });
 await click('trim-preview');
 await assert('轨迹预览保留小数、零值、滚动分量及来源单位',()=>{
  const rows=[...document.querySelectorAll('tr')],movement=rows.filter(row=>row.cells[1]?.textContent==='相对移动');
  return movement.length===2&&movement.every(row=>row.cells[2].textContent==='水平 -0.5 · 垂直 0（系统点）')&&rows.some(row=>row.cells[1]?.textContent==='滚动'&&row.cells[2].textContent==='水平 0 · 垂直 -2');
 });
 await render('capture-keyboard');await page.locator('[data-cp-roi-focus]').focus();await page.keyboard.press('Shift+ArrowRight');await page.keyboard.press('Alt+ArrowDown');await click('roi-apply');
 await assert('键盘移动与缩放输出实际目标像素选区',()=>{const r=window.DW_DESIGN_STATE.completion.roi.output;return r.space==='targetPixels'&&r.x===1010&&r.y===310&&r.height===57&&r.width===142;});
 await collect('键盘选区','vision.schema.json#/$defs/roi',()=>window.DW_DESIGN_STATE.completion.roi.output);
 await assert('选区保留可聚焦入口与读屏区域',()=>{const e=document.querySelector('[data-cp-roi-focus]'),a=document.querySelector('[data-cp-roi-announcement]');return e.tabIndex===0&&!!a;});
 await render('capture-boundary');await click('roi-apply');await assert('越界选区拒绝并保留待修正数值',()=>{const r=window.DW_DESIGN_STATE.completion.roi;return !!r.error&&!r.output;});
 await field('roi-x').fill('1300');await field('roi-width').fill('100');await click('roi-update');await click('roi-apply');
 await assert('修正选区后输出合法范围',()=>{const r=window.DW_DESIGN_STATE.completion.roi.output;return r.x===1300&&r.width===100;});
 await render('resume-review');await click('resume-confirm');await assert('恢复持有输入需要单独勾选确认',()=>{const r=window.DW_DESIGN_STATE.completion.resume;return r.state==='review'&&!r.consumed&&!!r.error;});
 await click('resume-prepare');await field('resume-confirm').check();await click('resume-confirm');
 await assert('本地确认消费本次恢复计划',()=>{const r=window.DW_DESIGN_STATE.completion.resume;return r.state==='running'&&r.consumed&&r.receipt.request.resumePlanId===r.planId&&!!r.receipt.request.confirmationGrant;});
 await assert('重复读取恢复回执不再次注入输入',()=>{const a=window.DW_COMPLETION.api,r=window.DW_DESIGN_STATE.completion.resume,first=JSON.stringify(r.receipt);return JSON.stringify(a.confirmResume())===first;});
 await assert('运行已继续后不能为旧暂停重新准备计划',()=>{const a=window.DW_COMPLETION.api,r=window.DW_DESIGN_STATE.completion.resume,plan=r.planId;let rejected=false;try{a.prepareResume();}catch{rejected=true;}return rejected&&r.state==='running'&&r.consumed&&r.planId===plan&&document.querySelector('[data-cp-action="resume-prepare"]').disabled;});
 await render('resume-stale');await assert('过期恢复计划禁止确认',()=>document.querySelector('[data-cp-action="resume-confirm"]').disabled);
 await click('resume-prepare');await collect('恢复计划','execution-control.schema.json#/$defs/resumePlan',()=>window.DW_COMPLETION.api.prepareResume());
 await assert('恢复计划绑定明确的输入目标',()=>{const r=window.DW_DESIGN_STATE.completion.resume;return r.restoreTargetToken==='target-token-demo';});
 await field('resume-confirm').check();await page.evaluate(()=>window.DW_DESIGN_STATE.completion.resume.controlVersion++);await click('resume-confirm');
 await assert('控制版本改变使本地恢复确认失效',()=>{const r=window.DW_DESIGN_STATE.completion.resume;return !r.consumed&&!!r.error;});
 await render('resume-review');await click('resume-prepare');await field('resume-confirm').check();await page.evaluate(()=>window.DW_DESIGN_STATE.completion.resume.restoreTargetToken='target-token-changed');await click('resume-confirm');await assert('恢复目标改变使确认失效',()=>{const r=window.DW_DESIGN_STATE.completion.resume;return !r.consumed&&!!r.error;});
 await render('resume-review');await click('resume-discard');await assert('取消恢复计划保持运行暂停',()=>{const r=window.DW_DESIGN_STATE.completion.resume;return r.state==='cancelled'&&!r.consumed&&r.receipt===null;});
 await render('breakpoints-edit');await assert('默认断点绑定固定流程节点',()=>{const b=window.DW_DESIGN_STATE.completion.breakpoints,fixtures=window.DW_CATALOG.fixture;return b.entries.every(p=>[fixtures.workflow,fixtures.child].find(w=>w.id===p.workflowId)?.nodes.some(n=>n.id===p.nodeId));});
 await render('breakpoints-edit');await field('breakpoint-node').selectOption({label:'检查是否完成'});await click('breakpoint-add');await page.locator('[data-cp-breakpoint="0"]').uncheck();await click('breakpoint-save');
 await assert('断点整组保存且不改变已有运行副本',()=>{const b=window.DW_DESIGN_STATE.completion.breakpoints;return b.result.breakpoints.length===3&&!b.result.breakpoints[0].enabled&&b.runSnapshotVersion===2&&b.result.version===4;});
 await collect('断点配置','execution-control.schema.json#/$defs/breakpointProfile',()=>window.DW_DESIGN_STATE.completion.breakpoints.result);
 await render('breakpoints-edit');await page.evaluate(()=>window.DW_DESIGN_STATE.completion.breakpoints.entries.push({workflowId:'check-download',revision:'2',nodeId:'missing-node',enabled:true}));await click('breakpoint-save');await assert('不存在的断点节点拒绝整组保存',()=>{const b=window.DW_DESIGN_STATE.completion.breakpoints;return !b.result&&b.entries.some(p=>p.nodeId==='missing-node')&&!!b.error;});
 await render('breakpoints-conflict');await click('breakpoint-add');await click('breakpoint-save');await assert('断点版本冲突保留本次编辑',()=>{const b=window.DW_DESIGN_STATE.completion.breakpoints;return b.result===null&&b.entries.length===3&&!!b.error;});
 await click('breakpoint-refresh');await click('breakpoint-save');await assert('重新读取版本后保存原断点编辑',()=>window.DW_DESIGN_STATE.completion.breakpoints.result.breakpoints.length===3);
 await render('package-target-invalid');await click('import-commit');await assert('失效导入计划不产生正式对象',()=>{const i=window.DW_DESIGN_STATE.completion.import;return i.output===null&&!!i.error;});
 await click('import-refresh');await click('import-commit');await assert('导入保留正式身份映射与资产复用',()=>{const i=window.DW_DESIGN_STATE.completion.import;return i.output.committed&&i.output.mappings.some(m=>m.sourceKind==='image'&&m.disposition==='reused')&&i.output.mappings.filter(m=>m.sourceKind==='workflow').every(m=>m.targetId!==m.sourceId&&m.targetSha256!==m.sourceSha256);});
 for(let index=0;index<3;index++)contractOutputs.push({name:'导入对象映射 '+index,schema:'package.schema.json#/$defs/importMapping',value:await page.evaluate(index=>window.DW_DESIGN_STATE.completion.import.output.mappings[index],index)});
 await render('package-target-map');await page.evaluate(()=>window.DW_DESIGN_STATE.completion.import.expiresAt=Date.now()-1);await click('import-commit');await assert('过期导入计划须重新预览',()=>window.DW_DESIGN_STATE.completion.import.output===null);
 await render('asset-delete-review');await assert('未查询资产引用时不显示零引用结论',()=>document.querySelector('.cp-result strong').textContent==='尚未检查');await click('delete-confirm');await assert('资产删除前必须检查引用',()=>{const d=window.DW_DESIGN_STATE.completion.deletion;return !d.output&&!!d.error;});
 await click('delete-check');await click('delete-confirm');await assert('删除确认返回元数据结果与延迟清理状态',()=>{const d=window.DW_DESIGN_STATE.completion.deletion;return d.output.deleted&&d.output.removedVersionCount===d.versionCount&&d.output.contentCleanup==='deferred';});
 await collect('资产删除结果','asset-management.schema.json#/$defs/deleteResult',()=>window.DW_DESIGN_STATE.completion.deletion.output);
 await render('asset-delete-review');await field('delete-asset').selectOption({label:'下载按钮'});await click('delete-check');await collect('资产全版本引用页','asset-management.schema.json#/$defs/referencesResult',()=>window.DW_COMPLETION.api.assetReferencePage());await assert('资产引用查询覆盖所有版本且保留隐藏引用数量',()=>{const p=window.DW_COMPLETION.api.assetReferencePage();return p.scope==='asset'&&p.assetVersion===null&&p.versionCount===2&&p.totalReferences===3&&p.hiddenReferences===2&&p.references.length===1;});await click('delete-confirm');await assert('任何引用含不可见引用均阻止删除',()=>{const d=window.DW_DESIGN_STATE.completion.deletion;return d.totalReferences===3&&d.hiddenReferences===2&&!d.output&&!!d.error;});
 await render('asset-delete-review');await click('delete-check');await page.evaluate(()=>window.DW_DESIGN_STATE.completion.deletion.currentVersion='newer');await click('delete-confirm');await assert('引用检查后头版本变化使删除失效',()=>!window.DW_DESIGN_STATE.completion.deletion.output);
 await render('settings-overrides');await click('settings-save');await assert('设置批次返回混合生效且清理仍关闭',()=>{const x=window.DW_DESIGN_STATE.completion.settings;return x.result.activation==='mixed'&&Object.keys(x.result.snapshot.values).length===23&&x.values['storage.runRetentionEnabled']===false&&x.pending.every(p=>p.activation==='restartAgent');});
 await collect('混合设置结果','settings.schema.json#/$defs/updateResult',()=>window.DW_DESIGN_STATE.completion.settings.result);
 await render('settings-overrides');for(const key of ['ui.theme','runtime.interruptPolicy','agent.previewHz'])await field('setting-mode:'+key).selectOption({label:'恢复继承'});await click('settings-save');
 await assert('单类重置恢复继承且生效类别准确',()=>{const x=window.DW_DESIGN_STATE.completion.settings;return x.result.activation==='immediate'&&x.values['ui.theme']==='system'&&!Object.hasOwn(x.overrides,'ui.theme');});
 const savedVersion=await page.evaluate(()=>window.DW_DESIGN_STATE.completion.settings.version);await click('settings-save');
 if(!await page.evaluate(version=>window.DW_DESIGN_STATE.completion.settings.version===version,savedVersion))throw Error('无变化设置写入新版本');checks.push({name:'无变化设置保留已保存版本',result:'pass'});
 await render('settings-overrides');await field('setting-value:agent.previewHz').fill('25');await click('settings-refresh');await assert('重新读取设置保留尚未提交的表单输入',()=>{const x=window.DW_DESIGN_STATE.completion.settings;return x.draft['agent.previewHz'].value===25&&document.querySelector('[data-cp-field="setting-value:agent.previewHz"]').value==='25';});
 await render('settings-conflict');await click('settings-save');await assert('设置冲突不发布部分批次',()=>{const x=window.DW_DESIGN_STATE.completion.settings;return x.result===null&&x.values['ui.theme']==='light'&&!!x.error;});await click('settings-refresh');await click('settings-save');await assert('设置重新读取后保留并保存本次编辑',()=>window.DW_DESIGN_STATE.completion.settings.result.snapshot.values['ui.theme']==='dark');
 await render('settings-overrides');await field('setting-mode:storage.runRetentionEnabled').selectOption({label:'设置覆盖'});await field('setting-value:storage.runRetentionEnabled').selectOption({label:'开启自动清理'});await click('settings-save');await assert('自动清理首次启用需要范围确认',()=>{const x=window.DW_DESIGN_STATE.completion.settings;return !x.result&&!x.values['storage.runRetentionEnabled'];});await assert('清理确认错误保留所选范围和全部待编辑值',()=>{const x=window.DW_DESIGN_STATE.completion.settings;return x.draft['storage.runRetentionEnabled'].value===true&&document.querySelector('[data-cp-field="setting-value:storage.runRetentionEnabled"]').value==='开启自动清理';});await click('settings-refresh');await assert('重新读取设置不要求提前确认清理',()=>{const x=window.DW_DESIGN_STATE.completion.settings;return !x.error&&x.draft['storage.runRetentionEnabled'].value===true&&!x.values['storage.runRetentionEnabled'];});await field('settings-clear-confirm').check();await click('settings-save');await assert('明确确认后仅启用所选清理范围',()=>{const x=window.DW_DESIGN_STATE.completion.settings;return x.values['storage.runRetentionEnabled']&&!x.values['storage.observationRetentionEnabled'];});
 await render('settings-overrides');await field('settings-scope').selectOption({label:'当前工作空间'});await assert('工作空间范围过滤用户专属设置',()=>!document.querySelector('[data-cp-field="setting-value:ui.theme"]')&&!document.querySelector('[data-cp-field="setting-value:agent.previewHz"]'));
 await render('mcp-config-read');const active=await page.evaluate(()=>JSON.stringify(window.DW_DESIGN_STATE.completion.bridge.activeConfig));await click('bridge-read');if(!await page.evaluate(before=>JSON.stringify(window.DW_DESIGN_STATE.completion.bridge.activeConfig)===before,active))throw Error('读取监听配置改变活动配置');checks.push({name:'读取区分保存版本与活动版本且无副作用',result:'pass'});
 await collect('脱敏监听快照','bridge-management.schema.json#/$defs/bridgeSnapshot',()=>window.DW_COMPLETION.api.bridgeSnapshot());
 await render('mcp-token-revoke');await collect('所选令牌撤销影响页','bridge-management.schema.json#/$defs/tokenImpactPage',()=>window.DW_COMPLETION.api.tokenImpactPage());
 await assert('撤销影响按令牌分别读取',()=>{const a=window.DW_COMPLETION.api,active=a.tokenImpactPage({tokenId:'report-assistant'}),expired=a.tokenImpactPage({tokenId:'research-client'});return active.tokenId!==expired.tokenId&&active.counts.activeSessions===1&&expired.counts.activeSessions===0&&expired.relatedRuns.length===0;});
 await page.evaluate(()=>window.DW_DESIGN_STATE.completion.tokenImpacts['report-assistant'].expiresAt='2000-01-01T00:00:00Z');await page.locator('[data-extra="token-revoke"]').click();
 await assert('影响预览过期仍按当前状态立即撤销',()=>{const k=window.DW_DESIGN_STATE.tokens;return k.items.find(t=>t.id==='report-assistant').state==='revoked'&&k.lastRevocation.previewState==='expired'&&k.lastRevocation.affectedSessions===1;});
 await render('mcp-token-query');await click('token-next');await assert('令牌分页读取后续成员',()=>window.DW_DESIGN_STATE.completion.tokenQuery.page===1);await field('token-filter').selectOption({label:'已到期'});await assert('令牌按状态筛选重置分页',()=>{const q=window.DW_DESIGN_STATE.completion.tokenQuery;return q.page===0&&q.filter==='已到期';});
 await assert('令牌能力使用中文名称且保留读写区别',()=>[...document.querySelectorAll('.cp-page td')].every(e=>!e.textContent.includes('workflow.read')&&!e.textContent.includes('asset.read')));
 await collect('令牌元数据页','bridge-management.schema.json#/$defs/tokenPage',()=>{const q=window.DW_DESIGN_STATE.completion.tokenQuery;return {items:q.items.filter(t=>t.state==='expired'),nextCursor:null,snapshotAt:q.snapshotAt};});
 await render('update-trust');await assert('本次更新校验未执行时不显示通过结论',()=>{const rows=[...document.querySelectorAll('.cp-panel')[1].querySelectorAll('tbody tr td:last-child')];return rows.length===3&&rows.every(e=>e.textContent==='本次校验未执行');});await click('update-verify');await assert('成功校验后才显示各检查通过',()=>{const rows=[...document.querySelectorAll('.cp-panel')[1].querySelectorAll('tbody tr td:last-child')];return rows.length===3&&rows.every(e=>e.textContent==='通过');});
 await render('update-verification-failed');await click('update-verify');await assert('无效更新包禁止安装准备',()=>{const u=window.DW_DESIGN_STATE.completion.update;return !u.result&&!!u.error;});await click('update-pick');await click('update-verify');await click('update-prepare');await assert('有效更新校验后才能进入安装准备',()=>window.DW_DESIGN_STATE.completion.update.result.prepared);
 for(const [key,value,name]of [['revoked',true,'吊销'],['metadataExpiresAt',0,'过期'],['targetSha256','0'.repeat(64),'目标改变'],['rootVersion',99,'信任根改变']]){await render('update-trust');await click('update-verify');await click('update-prepare');await page.evaluate(([key,value])=>window.DW_DESIGN_STATE.completion.update[key]=value,[key,value]);await click('update-prepare');await assert('已准备更新在'+name+'后失效',()=>{const u=window.DW_DESIGN_STATE.completion.update;return !u.result&&!!u.error;});}
 await render('update-trust');await click('update-verify');await click('update-prepare');
 const selectedUpdate=await page.evaluate(()=>{const u=window.DW_DESIGN_STATE.completion.update;return [u.installedVersion,u.highestSequence,u.candidateVersion];});
 await field('update-channel').selectOption({label:'预览版'});
 await assert('切换通道使原验证和安装准备失效',old=>{
  const u=window.DW_DESIGN_STATE.completion.update;
  const panels=document.querySelectorAll('.cp-panel');
  const statusRows=[...panels[1].querySelectorAll('tbody tr td:last-child')];
  const checks=[...panels[0].querySelectorAll('tbody tr')].filter(row=>['发布者验证','安装包完整性'].includes(row.firstElementChild.textContent));
  return u.state==='ready'&&u.result===null&&u.verifiedStamp===null&&u.downgradePlan===null&&u.channel==='preview'&&
   u.installedVersion===old[0]&&u.highestSequence===old[1]&&
   u.candidateChannel==='preview'&&u.packageChannel==='preview'&&u.candidateVersion!==old[2]&&
   statusRows.length===3&&statusRows.every(e=>e.textContent==='本次校验未执行')&&
   checks.length===2&&checks.every(row=>row.lastElementChild.textContent==='本次校验未执行')&&
   !document.querySelector('[data-go="update-preparing"]');
 },selectedUpdate);
 await click('update-prepare');await assert('新通道拒绝沿用原校验进入安装准备',()=>!window.DW_DESIGN_STATE.completion.update.result);
 for(const [key,message] of [['candidateChannel','更新信息所属通道'],['packageChannel','安装包所属通道']]){
  await page.evaluate(key=>{window.DW_DESIGN_STATE.completion.update[key]='stable';},key);
  await click('update-verify');
  await assert('预览通道拒绝稳定版来源材料：'+message,message=>{
   const u=window.DW_DESIGN_STATE.completion.update;
   return u.state==='failed'&&u.verifiedStamp===null&&u.result===null&&u.error.includes(message);
  },message);
  await page.evaluate(key=>{window.DW_DESIGN_STATE.completion.update[key]='preview';},key);
 }
 await click('update-verify');await assert('新通道本次校验通过才显示通过结论',()=>{const rows=[...document.querySelectorAll('.cp-panel')[1].querySelectorAll('tbody tr td:last-child')];return rows.length===3&&rows.every(e=>e.textContent==='通过');});
 await field('update-channel').selectOption({label:'稳定版'});
 await assert('切回稳定通道恢复稳定候选并要求本次校验',old=>{
  const u=window.DW_DESIGN_STATE.completion.update;
  const rows=[...document.querySelectorAll('.cp-panel')[1].querySelectorAll('tbody tr td:last-child')];
  return u.channel==='stable'&&u.candidateChannel==='stable'&&u.packageChannel==='stable'&&u.candidateVersion===old[2]&&
   u.highestSequence===old[1]&&u.verifiedStamp===null&&u.result===null&&rows.length===3&&rows.every(e=>e.textContent==='本次校验未执行');
 },selectedUpdate);
 await click('update-verify');await click('update-prepare');
 for(const [key,message] of [
  ['missing','所选通道的测试候选未登记'],
  ['candidateChannel','所选候选的更新信息通道不符'],
  ['packageChannel','所选候选的安装包通道不符']
 ]){
  const previous=await page.evaluate(key=>{
   const u=window.DW_DESIGN_STATE.completion.update,previous=JSON.parse(JSON.stringify(u.channelCandidates.preview));
   if(key==='missing')u.channelCandidates.preview=null;
   else u.channelCandidates.preview[key]='stable';
   return previous;
  },key);
  await field('update-channel').selectOption({label:'预览版'});
  await assert('保留原稳定通道：'+message,message=>{
   const u=window.DW_DESIGN_STATE.completion.update,select=document.querySelector('[data-cp-field="update-channel"]');
   return u.channel==='stable'&&u.candidateChannel==='stable'&&u.packageChannel==='stable'&&
    u.state==='preparing'&&!!u.result?.prepared&&!!u.verifiedStamp&&u.error.includes(message)&&
    select.value==='稳定版'&&document.activeElement===select;
  },message);
  await page.evaluate(previous=>{window.DW_DESIGN_STATE.completion.update.channelCandidates.preview=previous;},previous);
 }
 for(const [key,message] of [['keyTrusted','签名密钥不在当前受信集合'],['rotationVerified','轮换校验未通过']]){
  await render('update-trust');
  await page.evaluate(key=>{window.DW_DESIGN_STATE.completion.update[key]=false;},key);
  await click('update-verify');
  await assert('发布者校验拒绝：'+message,message=>{
   const u=window.DW_DESIGN_STATE.completion.update;
   return !u.result&&!u.verifiedStamp&&u.error.includes(message);
  },message);
 }
 await render('update-downgrade');await field('update-downgrade').check();await field('update-local').check();await click('update-verify');
 await assert('同一候选首次校验保留本机选择',()=>document.querySelector('[data-cp-field="update-downgrade"]').checked&&document.querySelector('[data-cp-field="update-local"]').checked);
 await render('update-downgrade');await click('update-verify');await click('update-prepare');await assert('人工降级需要独立本地确认',()=>!window.DW_DESIGN_STATE.completion.update.result);await field('update-downgrade').check();await field('update-local').check();await click('update-prepare');await assert('降级计划绑定制品和信任版本并保留最高序号',()=>{const u=window.DW_DESIGN_STATE.completion.update,p=u.result?.plan;return !!p&&p.targetSha256===u.targetSha256&&p.rootVersion===u.rootVersion&&p.revocationsVersion===u.revocationsVersion&&u.highestSequence>=202;});
 const originalDowngrade=await page.evaluate(()=>{const u=window.DW_DESIGN_STATE.completion.update;return [u.installedVersion,u.highestSequence];});
 await click('update-pick');
 await assert('重新选择安装包清除原校验、计划和本机确认',old=>{
  const u=window.DW_DESIGN_STATE.completion.update;
  return u.state==='ready'&&u.verifiedStamp===null&&u.downgradePlan===null&&u.result===null&&!u.allowDowngrade&&!u.localConfirmed&&
   u.installedVersion===old[0]&&u.highestSequence===old[1]&&
   !document.querySelector('[data-cp-field="update-downgrade"]').checked&&!document.querySelector('[data-cp-field="update-local"]').checked&&
   !document.querySelector('[data-go="update-preparing"]');
 },originalDowngrade);
 await click('update-prepare');await assert('重新选择的包须独立校验才可准备',()=>!window.DW_DESIGN_STATE.completion.update.result);
 await click('update-verify');await click('update-prepare');await assert('新包校验不替代降级本机确认',()=>!window.DW_DESIGN_STATE.completion.update.result);
 await field('update-downgrade').check();await field('update-local').check();await click('update-prepare');
 await assert('当前新包在独立确认后形成新的降级计划',()=>{
  const u=window.DW_DESIGN_STATE.completion.update;
  return !!u.result?.plan&&u.result.plan.targetVersion===u.candidateVersion&&u.result.plan.channel===u.channel;
 });
 for(const [key,value,message] of [
  ['installedVersion','0.2.2','安装包或所选版本已改变'],
  ['revoked',true,'此更新包已撤回'],
  ['metadataExpiresAt',0,'更新信息已过期'],
  ['packageValid',false,'更新包校验失败'],
  ['downgradePlanExpiresAt',0,'降级确认已过期']
 ]){
  await render('update-downgrade');await click('update-verify');
  await field('update-downgrade').check();await field('update-local').check();await click('update-prepare');
  const prepared=await page.evaluate(()=>{
   const u=window.DW_DESIGN_STATE.completion.update;
   return !!(u.result?.plan&&u.downgradePlan&&u.verifiedStamp&&u.allowDowngrade&&u.localConfirmed);
  });
  if(!prepared)throw Error('原降级准备未完成');
  await page.evaluate(([key,value])=>{
   const u=window.DW_DESIGN_STATE.completion.update;
   if(key==='downgradePlanExpiresAt')u.downgradePlan.expiresAt=value;
   else u[key]=value;
   window.DW_PROTOTYPE.go('update-downgrade');
  },[key,value]);
  await assert('直接刷新清除失效的降级准备：'+message,message=>{
   const u=window.DW_DESIGN_STATE.completion.update;
   return u.state==='failed'&&u.result===null&&u.downgradePlan===null&&u.verifiedStamp===null&&
    !u.allowDowngrade&&!u.localConfirmed&&u.error.includes(message)&&
    !document.querySelector('[data-cp-field="update-downgrade"]').checked&&
    !document.querySelector('[data-cp-field="update-local"]').checked&&
    !document.querySelector('[data-go="update-preparing"]');
  },message);
 }
 await page.locator('.review-link[data-screen="expression-builder"]').click();await page.waitForFunction(()=>window.DW_READY==='expression-builder');
 await page.evaluate(()=>{location.hash='capture-keyboard';});await page.waitForFunction(()=>window.DW_READY==='capture-keyboard');
 await page.goBack();await page.waitForFunction(()=>window.DW_READY==='expression-builder');
 await assert('目录导航与浏览器返回恢复对应画板',()=>location.hash==='#expression-builder'&&document.querySelector('#stage .app-window').dataset.screen==='expression-builder');
 await field('expr-raw').fill('{"$expr":{"op":"equal","args":[1,1]}}');await click('expr-validate');
 await page.waitForFunction(()=>window.DW_READY==='expression-builder');
 await assert('浏览器返回后的局部刷新不被旧导航覆盖',()=>window.DW_READY==='expression-builder'&&location.hash==='#expression-builder'&&window.DW_DESIGN_STATE.completion.expression.message.includes('预览结果')&&document.querySelector('#stage .app-window').dataset.screen==='expression-builder');
 return {checks,contractOutputs};
}