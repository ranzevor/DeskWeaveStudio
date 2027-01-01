(() => {
'use strict';
const U=window.DW_UI,V=window.DW_VIEWS,DS=window.DW_DESIGN_STATE,A=DS.authoring,API=window.DW_AUTHORING.api,clone=v=>JSON.parse(JSON.stringify(v)),now=()=>Date.now();
const {esc,icon,pill,notice,table,btn,shell}=U;
const button=(text,action,kind='',disabled=false,attrs='')=>'<button type="button" class="btn '+kind+'" data-au-action="'+action+'" '+(disabled?'disabled':'')+' '+attrs+'>'+esc(text)+'</button>';
const field=(text,value,name,options,disabled=false)=>'<label class="field"><span class="field-label">'+text+'</span>'+(options?'<select data-au-field="'+name+'" '+(disabled?'disabled':'')+'> '+options.map(x=>'<option '+(x===value?'selected':'')+'>'+esc(x)+'</option>').join('')+'</select>':'<input data-au-field="'+name+'" value="'+esc(value)+'" '+(disabled?'disabled':'')+'> ')+'</label>';
const panel=(title,body,extra='')=>'<section class="panel au-panel"><div class="panel-head"><span>'+title+'</span>'+extra+'</div><div class="panel-body stack">'+body+'</div></section>';
const feedback=x=>x.error?notice(x.error,'','red'):x.message?notice(x.message,'',x.result?'green':'blue'):'';
const scopes={inputs:'流程输入',local:'当前调用',shared:'运行共享',previous:'上一步结果',outputs:'调用输出'};
function page(s,body,actions='',active='workspace',subtitle='个人自动化'){return shell(s,'<main class="page au-page"><header class="au-heading"><div><div class="au-eyebrow">'+subtitle+'</div><h2>'+s.title+'</h2></div><div class="row">'+actions+'</div></header>'+body+'</main>',{active});}
const metric=(label,value,sub='')=>'<div class="au-metric"><span>'+label+'</span><strong>'+value+'</strong><small>'+sub+'</small></div>';
function variablesView(s){const v=A.variables,p=v.page,expired=v.snapshot&&now()>=Date.parse(v.snapshot.expiresAt),labels={month:'月份',downloadCount:'下载数量',ready:'已就绪',accessToken:'访问凭据',summary:'摘要',selectedBranch:'所选分支',rows:'报表明细',previousCapture:'上次截图',completed:'已完成',matchCount:'匹配数量'},types={string:'文本',number:'数字',boolean:'布尔值',array:'数组',object:'对象',null:'空值'};const value=x=>x.visibility==='redacted'?'<span class="au-redacted">'+icon('lock',13)+'敏感内容已隐藏</span>':x.visibility==='unavailable'?'<span class="muted">未捕获此值</span>':x.valueResource?pill((x.valueResource.length/1024).toFixed(1)+' KiB','blue')+button('查看','var-resource','small'):esc(typeof x.value==='object'?JSON.stringify(x.value):String(x.value));return page(s,'<div class="au-metrics">'+metric('运行状态',v.runState==='paused'?'已暂停':'运行中','月度报表下载 · 版本 12')+metric('查看范围',scopes[v.scope],v.frameId==='frame-main'?'主流程':'校验下载结果')+metric('读取时点',p?p.snapshotAt.slice(11,19):'尚未读取',expired?'快照已过期':'固定快照 · 有效 60 秒')+'</div><div class="au-columns"><div class="stack">'+panel('变量与值','<div class="au-tabs">'+Object.entries(scopes).map(([k,t])=>button(t,'var-scope',v.scope===k?'active':'',false,'data-au-scope="'+k+'"')).join('')+'</div>'+(v.changed?notice('运行数据已有更新','当前页保持原快照；重新读取后查看新值。','amber'):'')+(p?table(['变量','类型','值'],p.items.map(x=>[esc(labels[x.name]||x.name),types[x.valueType],value(x)])):'<div class="au-empty">'+icon('list',30)+'<strong>选择调用与范围后读取变量</strong><span>运行保持当前状态。</span></div>')+(v.resourceValue?'<div class="au-resource-preview">'+table(['月份','金额'],v.resourceValue.slice(0,5).map(x=>[esc(x.month),String(x.amount)]))+'<small>显示前 5 项，共 '+v.resourceValue.length+' 项</small></div>':'')+'<div class="between"><span class="muted">'+(p?'本页 '+p.items.length+' 项 · 共 '+p.total+' 项':'尚未查询')+'</span>'+button('下一页','var-next','',expired||!p?.nextCursor)+'</div>'+feedback(v),pill(expired?'已过期':p?'已读取':'未读取',expired?'amber':'blue'))+'</div>'+panel('检查上下文',field('调用',v.frameId==='frame-main'?'主流程':'校验下载结果','var-frame',['主流程','校验下载结果'])+table(['项目','当前选择'],[['流程','月度报表下载'],['固定版本','12'],['变量范围',scopes[v.scope]],['数据更新',!p?'尚未读取':v.changed?'有新值':'与读取时点一致']])+button(expired?'重新读取':'读取快照','var-read','primary')+notice('敏感值保持遮蔽','输入凭据及其派生结果不会显示原值。'))+'</div>',btn('返回运行','run-paused'),'runs','运行 / 调试');}
function revisionsView(s){const r=A.revisions,expired=now()>=Date.parse(r.snapshot.expiresAt);return page(s,'<div class="au-columns"><div class="stack">'+panel('已保存版本',r.page.items.map(x=>'<button type="button" class="au-revision '+(r.selected===x.revision?'selected':'')+'" data-au-action="revision-select" data-au-revision="'+x.revision+'"><span class="au-revision-mark">'+icon('history',18)+'</span><span><strong>版本 '+x.revision+'</strong><small>'+x.createdAt.replace('T',' ').slice(0,16)+' · '+x.name+'</small></span>'+ (x.revision==='12'?pill('当前','blue'):'')+'</button>').join('')+'<div class="between"><span class="muted">按保存时间从新到旧</span>'+button('下一页','revision-next','',expired||!r.page.nextCursor)+'</div>'+feedback(r),pill(expired?'查询已过期':'固定查询','blue'))+'</div>'+panel('版本详情',table(['项目','所选版本'],[['流程','月度报表下载'],['版本',r.selected],['当前版本','12'],['打开方式','保留当前草稿，另行查看固定版本']])+button('查看所选版本','revision-open','primary',expired)+button('重新查询','revision-read')+(r.opened?notice('正在查看版本 '+r.opened,'当前草稿保留在制作工作台。','green'):'')+btn('比较参数变化','version-diff'))+'</div>',btn('返回制作工作台','editor-graph'),'workspace','流程 / 历史版本');}
function connectionsView(s){const c=A.connections;return page(s,panel('已保存连接',c.page.items.map(x=>'<div class="au-connection">'+U.square('connect')+'<div><strong>'+esc(x.name)+'</strong><p>'+esc(x.endpoint)+'</p><small>'+esc(x.model)+' · 版本 '+x.version+' · '+(x.credentialPresent?'已保存凭据':'无凭据')+'</small></div>'+button('编辑并测试','connection-open','',false,'data-au-connection="'+x.connectionId+'"')+'</div>').join('')+'<div class="between"><span class="muted">选择连接可修改配置或测试连接。</span><div class="row">'+button('重新查询','connection-read')+button('下一页','connection-next','',!c.page.nextCursor)+'</div></div>'+feedback(c)),btn('返回连接设置','settings-connections'),'settings','设置 / 模型连接');}
function testView(s){const t=A.test,done=t.result,stages=[['配置检查',done?done.configurationValid:null],['连接服务',done?done.reachable:null],['模型响应',done?done.modelAvailable:null]];return page(s,'<div class="au-columns"><div class="stack">'+panel('当前编辑内容',field('服务地址',t.draft.endpoint,'test-endpoint')+field('模型',t.draft.model,'test-model')+table(['参数','值'],[['图像编码','图像地址'],['输出上限','1,024 tokens'],['凭据',t.draft.credential.mode==='saved'?'使用已保存凭据':'本次测试无需凭据']])+'<div class="row">'+button('测试连接','test-start','primary',t.status==='testing')+button('取消测试','test-cancel','',t.status!=='testing')+'</div>'+feedback(t),pill(JSON.stringify(t.draft)===JSON.stringify(t.saved)?'与已保存配置一致':'未保存草稿','amber'))+panel('已保存配置',table(['项目','已保存内容'],[['服务地址',esc(t.saved.endpoint)],['模型',esc(t.saved.model)],['版本',String(t.savedVersion)]]))+'</div>'+panel('测试结果',stages.map(([label,passed],i)=>'<div class="au-check"><span class="au-step '+(passed===true?'done':'')+'">'+(passed===true?'✓':String(i+1))+'</span><div><strong>'+label+'</strong><small>'+(passed===null?(t.status==='testing'?'正在检查':'等待测试'):passed?'通过':'未通过')+'</small></div>'+pill(passed===null?'未完成':passed?'通过':'失败',passed===null?'':passed?'green':'amber')+'</div>').join('')+button('保存当前配置','test-save','primary',t.status==='testing'))+'</div>',btn('连接清单','connection-browser'),'settings','设置 / 未保存连接测试');}
function assetEventDetail(event){
 const key=event.key||event.button;
 if(key)return esc(({ctrl_l:'Ctrl 左',shift_l:'Shift 左',left:'鼠标左键'}[key]||key));
 if(event.dx!==undefined)return '水平 '+(event.dx>0?'+':'')+event.dx+' · 垂直 '+(event.dy>0?'+':'')+event.dy;
 if(event.x!==undefined)return event.x+'，'+event.y;
 return esc(event.text??'—');
}
function editView(s){
 const e=A.edit,isImage=e.kind==='image',locked=e.pending||e.saving||e.status==='uncertain',conflict=e.status==='conflict';
 const state={idle:'尚未保存',prepared:'正在准备',saving:'正在保存',cancelling:'正在取消',cancelled:'已取消',succeeded:'已保存',uncertain:'结果待查询',conflict:'版本冲突',failed:'保存失败'}[e.status];
 const versionCard=(title,record)=>'<article class="au-version-card"><strong>'+title+' · 版本 '+esc(record.version)+'</strong>'+(record.image?'<div class="au-version-image"><img src="'+record.image+'" alt="'+title+'的图像内容"></div><small>'+record.width+' × '+record.height+' px</small>':'<div class="au-version-events" tabindex="0" aria-label="'+title+'轨迹事件">'+table(['时间','动作','内容'],record.trajectory.events.map(x=>[x.atUs/1000+' ms',{'key.down':'按下按键','key.up':'释放按键','pointer.move':'移动指针','pointer.delta':'相对移动','pointer.button':x.state==='down'?'按下按钮':'释放按钮','pointer.scroll':'滚动','text':'输入文本'}[x.kind],assetEventDetail(x)]))+'</div>'+'<small>'+record.durationUs/1000+' ms · '+record.trajectory.events.length+' 个事件</small>')+'</article>';
 const preview=e.review?'<div class="au-version-compare">'+versionCard('草稿来源',e.source)+versionCard('当前资产',e.review)+'</div>':isImage?'<div class="au-pixel-canvas"><div class="au-pixel-source"><img src="fixtures/edit-source.png" alt="下载按钮来源图像"><div class="au-pixel-roi"></div></div><span>700% · 原始像素 64 × 32</span></div>':'<div class="au-timeline"><div class="between"><span>0 ms</span><span>2 ms</span><span>4 ms</span></div><div class="au-track"><span>Ctrl 左</span><i style="left:18%;width:39%"></i></div><div class="au-track"><span>S 键</span><i style="left:30%;width:47%"></i></div><div class="au-track"><span>鼠标移动</span><i style="left:40%;width:27%"></i></div></div>';
 const editor=panel(e.review?'版本内容对比':'编辑内容预览','<div class="au-tabs">'+button('图像模板','edit-kind',isImage?'active':'',locked||conflict,'data-au-kind="image"')+button('输入轨迹','edit-kind',!isImage?'active':'',locked||conflict,'data-au-kind="trajectory"')+'</div>'+preview+table(['当前编辑','输出'],isImage?[['裁剪范围','从 (8, 8) 到 (40, 24)'],['输出尺寸','32 × 16 px'],['格式','PNG']]:[['保留时长','4 ms'],['输入配对','已修复并保留完整配对'],['坐标模式','事件坐标']]))+feedback(e);
 const controls=conflict?button(e.review?'重新读取当前版本':'查看当前版本','edit-review','primary')+(e.review?field('独立资产名称',e.name,'edit-name')+'<div class="row">'+button('追加到版本 '+e.review.version,'edit-append','primary')+button('另存为独立资产','edit-copy')+'</div>':''):'<div class="row">'+(e.pending?button('查询保存结果','edit-query','primary'):button(e.status==='failed'?'重新保存':'保存资产','edit-submit','primary',locked||!!e.result)) +button('取消保存','edit-cancel','',!e.pending||e.status==='cancelling')+'</div>';
 const destination=conflict?table(['版本','内容'],[['草稿来源',e.source.version],['当前资产',e.currentVersion],['保存方式','查看当前内容后选择']]):field('保存方式',e.destination==='create'?'创建独立资产':'追加新版本','edit-destination',['追加新版本','创建独立资产'],locked||!!e.result)+(e.destination==='create'?field('资产名称',e.name,'edit-name',null,locked||!!e.result):table(['目标','当前状态'],[['资产',isImage?'下载按钮':'归档快捷操作'],['当前版本',e.currentVersion],['保存后','保留原版本与现有引用']]));
 return page(s,'<div class="au-columns"><div class="stack">'+editor+'</div>'+panel('保存目标',destination+table(['保存内容','状态'],[['内容',isImage?'裁剪后的图像':'编辑后的输入轨迹'],['保存状态',state]])+controls+(e.result?notice('版本 '+e.result.assetVersion+' 已保存',e.result.previousVersion?'原版本与现有流程绑定继续保留。':'已创建独立资产。','green'):''))+'</div>',btn('返回资产库','assets'),'assets','资产 / 手工编辑');
}
function contentView(s){
 const c=API.contentSession(),copy=A.content.copy?.active,percent=Math.round(c.offset/c.raw.length*100),done=c.stage==='saved'&&!!c.result,conflict=c.stage==='conflict',pending=API.contentPending(c);
 const stage=done?'已保存':c.stage==='cancelled'?'已取消':conflict?'版本冲突':c.stage==='failed'?'保存失败':c.stage==='recovering'?'正在恢复保存':c.stage==='uncertain'?'保存结果待查询':c.stage==='saving'?'正在保存版本':c.stage==='sealed'?(c.saving?'正在保存版本':'等待保存版本'):c.stage==='uploading'?(c.offset===c.raw.length?'正在检查内容':'正在传输'):'尚未保存';
 const pendingActions=(c.recoverable?button('恢复本次保存','content-recover','primary',c.recovering):'')+button('查询保存结果','content-query',c.recoverable?'':'primary',c.recovering)+button('停止等待','content-cancel','',!c.saving||c.recovering);
 const actions=copy?'<div class="row">'+(pending?pendingActions:done?button('打开新流程','content-open-copy','primary'):button('重新保存副本','content-submit','primary',c.saving||conflict)+button('取消保存','content-cancel','',!c.saving))+button('返回原草稿','content-return','',c.saving||pending)+'</div>':conflict
  ?field('新流程名称',c.copyName??c.model.definition.name+' 副本','content-copy-name')+'<div class="row">'+button('另存为新流程','content-copy','primary')+btn('返回制作工作台','editor-graph')+'</div>'
  :'<div class="row">'+(pending?pendingActions:button(c.stage==='failed'?'重新保存':'保存流程','content-submit','primary',c.saving||done)+button('取消保存','content-cancel','',!c.saving&&!['uploading','sealed'].includes(c.stage)))+'</div>'+btn('返回制作工作台','editor-graph');
 return page(s,'<div class="au-metrics">'+metric('流程内容',(c.raw.length/1048576).toFixed(2)+' MiB',esc(c.model.definition.name))+metric('传输进度',percent+'%',c.offset===c.raw.length?'内容已传输':'当前流程内容')+metric('保存状态',stage,done?'版本 '+c.result.revision:'当前草稿保留')+'</div><div class="au-columns"><div class="stack">'+panel('保存流程','<div class="au-save-stages">'+['准备','传输','检查','保存'].map((t,i)=>'<div class="'+((i===0&&c.stage!=='draft'||i===1&&c.offset===c.raw.length||i===2&&c.ref||i===3&&done)?'complete':'')+'"><span>'+String(i+1)+'</span><strong>'+t+'</strong></div>').join('')+'</div><div class="au-progress"><i style="width:'+percent+'%"></i></div><div class="between"><span>已传输 '+(c.offset/1024).toFixed(0)+' KiB</span><span>共 '+(c.raw.length/1024).toFixed(0)+' KiB</span></div>'+feedback(c))+'</div>'+panel('流程与版本',table(['项目','本次保存'],[['流程',esc(c.model.definition.name)],['当前版本',c.currentRevision??'新流程'],...(conflict?[['草稿基于',c.baseRevision??'新流程']]:[]),['保存内容','当前编辑的流程'],['保存结果',done?'版本 '+c.result.revision:stage]])+actions)+'</div>',btn('返回流程','editor-graph'),'workspace','流程 / 版本保存');
}
let connectionFocus=null,connectionReturn=null;
function changeConnectionPage(el,refresh){
 const c=A.connections,focused=document.activeElement===el&&window.DW_PROTOTYPE.getRoute().id==='connection-browser'&&
  el.closest('#stage > .app-window')?.dataset.screen==='connection-browser';
 connectionFocus=null;
 try{
  if(!refresh)c.offset+=3;
  return refresh?API.readConnections():API.readConnections(false);
 }finally{
  if(focused&&document.activeElement===el&&el.isConnected&&A.connections===c&&window.DW_PROTOTYPE.getRoute().id==='connection-browser'){
   connectionFocus={connections:c,page:c.page,trigger:el,action:el.dataset.auAction};
  }
 }
}
function renderConnectionList(app,s){
 const focus=connectionFocus,origin=connectionReturn;
 connectionFocus=null;
 const returning=origin&&origin.connections===A.connections&&origin.test===A.test;
 if(s.id==='connection-draft-test'&&returning)return;
 connectionReturn=null;
 if(s.id!=='connection-browser')return;
 const c=A.connections,rows=[...app.querySelectorAll('button[data-au-action="connection-open"]')],read=app.querySelector('button[data-au-action="connection-read"]');
 for(const button of rows){
  const item=c.page.items.find(x=>x.connectionId===button.dataset.auConnection);
  button.setAttribute('aria-label','编辑并测试：'+item.name);
  if(c.selected?.connectionId===item.connectionId){
   button.setAttribute('aria-current','true');
   button.closest('.au-connection').querySelector('strong').insertAdjacentHTML('afterend',' '+pill('当前选择','blue'));
  }
 }
 if(c.selected){
  const onPage=c.page.items.some(x=>x.connectionId===c.selected.connectionId);
  read.closest('.between').querySelector('.muted').textContent='当前选择：'+c.selected.name+(onPage?'':'（不在本页，名称来自已读记录）');
 }
 const usable=control=>control&&!control.disabled&&control.getClientRects().length&&getComputedStyle(control).visibility==='visible';
 let target=null;
 if(focus&&focus.connections===c&&focus.page===c.page&&!focus.trigger.isConnected){
  const replacement=app.querySelector('button[data-au-action="'+focus.action+'"]');
  target=usable(replacement)?replacement:rows.find(usable)||read;
 }else if(returning){
  target=rows.find(row=>row.dataset.auConnection===origin.connectionId&&usable(row))||read;
 }
 const active=document.activeElement;
 if(usable(target)&&(!active||active===document.body||active===document.documentElement))target.focus({preventScroll:true});
}
function currentStateKey(){return A.current.startsWith('variables')?'variables':A.current.startsWith('revision')?'revisions':A.current==='connection-browser'?'connections':A.current.startsWith('connection')?'test':A.current.startsWith('asset')?'edit':'content';}
const handlers={
 'var-resource':()=>API.readVariableResource(),'var-read':()=>API.readVariables(),'var-next':()=>API.variablesNext(),'var-scope':el=>{A.variables.scope=el.dataset.auScope;API.readVariables();},
 'revision-read':()=>API.readRevisions(),'revision-next':()=>{A.revisions.offset+=3;return API.readRevisions(false);},'revision-select':el=>{A.revisions.selected=el.dataset.auRevision;},'revision-open':()=>{if(now()>=Date.parse(A.revisions.snapshot.expiresAt))throw Error('历史查询已过期，请重新查询。');A.revisions.opened=A.revisions.selected;},
 'connection-read':el=>changeConnectionPage(el,true),
 'connection-next':el=>changeConnectionPage(el,false),
 'connection-open':el=>{
  const c=A.connections,row=c.page.items.find(x=>x.connectionId===el.dataset.auConnection);
  A.test.draft.endpoint=row.endpoint;A.test.draft.model=row.model;
  A.test.draft.credential=row.credentialPresent?{mode:'saved',connectionId:row.connectionId,version:row.version}:{mode:'none'};
  A.test.saved=clone(A.test.draft);A.test.savedVersion=row.version;
  c.selected={connectionId:row.connectionId,name:row.name};
  connectionReturn={connections:c,test:A.test,connectionId:row.connectionId};
  window.DW_PROTOTYPE.go('connection-draft-test');
 },
 'test-start':(_el,update)=>API.testConnection(update),'test-cancel':()=>{A.test.sequence++;A.test.pending=null;A.test.status='cancelled';A.test.result=null;A.test.message='测试已取消。';},'test-save':()=>{A.test.saved=clone(A.test.draft);A.test.savedVersion++;A.test.message='当前连接配置已保存为版本 '+A.test.savedVersion+'。';},
 'edit-submit':(_el,update)=>API.submitEdit(update),'edit-cancel':(_el,update)=>API.cancelEdit(update),'edit-query':()=>API.queryEdit(),'edit-review':()=>API.reviewEdit(),'edit-append':(_el,update)=>API.resolveEdit('newVersion',update),'edit-copy':(_el,update)=>API.resolveEdit('create',update),'edit-kind':el=>{API.changeEditKind(el.dataset.auKind);refresh();},
 'content-submit':(_el,update)=>API.submitContent(update),'content-cancel':(_el,update)=>API.cancelContent(update),'content-query':()=>API.queryContent(),'content-recover':(_el,update)=>API.recoverContent(update),'content-return':()=>{API.returnOriginalContent();refresh();},'content-open-copy':()=>{API.openContentCopy();refresh();},'content-copy':(_el,update)=>API.saveContentCopy(document.querySelector('[data-au-field="content-copy-name"]').value,update)
};
const refresh=()=>window.DW_PROTOTYPE.refresh(window.DW_PROTOTYPE.getRoute());
V.authoring=s=>{A.current=s.id;return s.id.startsWith('variables')?variablesView(s):s.id.startsWith('revision')?revisionsView(s):s.id==='connection-browser'?connectionsView(s):s.id.startsWith('connection')?testView(s):s.id.startsWith('asset')?editView(s):contentView(s);};
const previousEditor=V.editor;V.editor=s=>previousEditor(s).replace('<span class="editor-version">',btn('历史版本','revision-browser','small')+btn('保存进度','content-save','small')+'<span class="editor-version">');
const previousRun=V.run;V.run=s=>previousRun(s).replace('<div class="row">','<div class="row">'+btn('检查变量','variables-inspect'));
const previousSettings=V.settings;V.settings=s=>previousSettings(s).replace('<div class="row">','<div class="row">'+btn('连接清单与草稿测试','connection-browser'));
for(const name of ['trajectory','template']){const old=V[name];if(old)V[name]=s=>old(s).replace('<div class="row">','<div class="row">'+btn('保存资产','asset-edit-save'));}
const previousCompletion=V.completion;V.completion=s=>previousCompletion(s).replace('<div class="row">','<div class="row">'+(s.id.startsWith('trajectory')||s.id.startsWith('capture')?btn('保存资产','asset-edit-save'):''));
const previousAssets=V.assets;V.assets=s=>previousAssets(s).replace('<div class="row">','<div class="row">'+btn('手工编辑保存','asset-edit-save'));
document.addEventListener('click',async ev=>{
 const el=ev.target.closest('[data-au-action]');if(!el||el.disabled)return;
 ev.preventDefault();ev.stopImmediatePropagation();
 const route=window.DW_PROTOTYPE.getRoute(),key=currentStateKey(),st=A[key];let sequence=st.sequence;
 const currentOperation=()=>A[key]===st&&st.sequence===sequence;
 const update=()=>{if(currentOperation())window.DW_PROTOTYPE.refresh(route);};
 window.DW_AUTHORING_BUSY=(window.DW_AUTHORING_BUSY||0)+1;st.error='';
 try{const task=handlers[el.dataset.auAction]?.(el,update);sequence=st.sequence;await task;}
 catch(e){if(currentOperation()){st.error=e.message;st.message='';}}
 finally{try{update();}finally{window.DW_AUTHORING_BUSY--;}}
},true);
document.addEventListener('change',ev=>{const el=ev.target,k=el.dataset.auField;if(!k)return;if(k==='content-copy-name'){A.content.copyName=el.value;return;}if(k==='var-frame'){A.variables.frameId=el.value==='主流程'?'frame-main':'frame-child';API.readVariables();}else if(k==='test-endpoint'||k==='test-model')API.changeTest(k==='test-endpoint'?'endpoint':'model',el.value);else if(k==='edit-destination'){A.edit.destination=el.value==='创建独立资产'?'create':'newVersion';A.edit.plan=null;A.edit.result=null;}else if(k==='edit-name'){A.edit.name=el.value;return;}refresh();});
window.DW_AUTHORING.afterRender=(app,s)=>{if(s.view==='authoring')A.current=s.id;renderConnectionList(app,s);};
})();
