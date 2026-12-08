/* U1：全量聚合可视化，分页只更新明细；桥接请求串行并仅保留最后一个待办。 */
import {api, apiPost} from '../api.js';
import {$, esc} from '../utils.js';
import {enhanceSelects} from '../components/select.js';
import {sandboxConfirm, showToast} from '../components/feedback.js';
import {closeScrim, openScrim} from '../components/modal.js';
import {
  BILLING_COVERAGE_LABELS, USAGE_PURPOSE_LABELS, USAGE_SOURCE_LABELS, USAGE_STATUS_LABELS, labelOf,
} from '../labels.js';
import {SOURCE, DIMENSIONS, fmt, compact, percent, costBuckets, costLabel, bucketAmount, ranking, dailySeries} from './usage_viewmodel.js';
import {mountTrend} from './usage_charts.js';
let offset=0,total=0,snapshot=null,flight=null,pending=null,activeParams='',wanted='',disposeChart=()=>{};
let metric='io',dimension='model',rankMetric='calls',bucketIndex=0,showAll=false;
const expanded=new Set(), LIMIT=50;
const FILTERS={scope_id:'#usage-scope',source_umo:'#usage-origin',purpose:'#usage-purpose',model:'#usage-model',provider_id:'#usage-provider',persona_id:'#usage-persona'};
const labels={scope_id:'会话 / 组',source_umo:'会话入口',purpose:'用途',model:'模型',provider_id:'供应商',persona_id:'角色卡'};
const table=(title,headers,rows)=>`<div class="table-wrap"><table class="data" aria-label="${esc(title)}"><thead><tr>${headers.map(h=>`<th scope="col">${esc(h)}</th>`).join('')}</tr></thead><tbody>${rows.length?rows.map(row=>`<tr>${row.map(v=>`<td>${esc(String(v))}</td>`).join('')}</tr>`).join(''):`<tr><td colspan="${headers.length}" class="t3 tc">当前筛选无记录</td></tr>`}</tbody></table></div>`;
const card=(title,body)=>`<section class="card"><div class="card-head"><h3>${title}</h3></div><div class="card-body"><div class="card-body-inner">${body}</div></div></section>`;
const options=(values,selected)=>Object.entries(values).map(([key,name])=>`<option value="${esc(key)}" ${key===selected?'selected':''}>${esc(name)}</option>`).join('');
const amount=(value)=>value==null?'未报告':esc(String(value));

/* 同名消歧：仅当两条以上记录展示名相同时才附短 ID 后缀，既防重名混淆又去哈希噪声。 */
function _dupLabels(rows, getLabel){
  const counts=new Map();
  for(const row of rows||[]){const l=String(getLabel(row)||'');counts.set(l,(counts.get(l)||0)+1);}
  return new Set([...counts.entries()].filter(([,n])=>n>1).map(([l])=>l));
}
function _fmtLocalTime(sec){
  const d=new Date(Number(sec)*1000);
  const pad=n=>String(n).padStart(2,'0');
  return `${pad(d.getMonth()+1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}
function _chipValue(key,value){
  if(key==='purpose')return labelOf(value,USAGE_PURPOSE_LABELS);
  const sel=$(FILTERS[key]);
  if(sel&&sel.tagName==='SELECT'){
    const opt=Array.from(sel.options).find(o=>o.value===value);
    if(opt&&opt.textContent)return opt.textContent.replace(/\s*\(\d+\)\s*$/,'');
  }
  return value;
}
function _statusBadge(status){
  const text=labelOf(status,USAGE_STATUS_LABELS);
  const tone=(status==='completed'||status==='ok')?'badge--green':(status==='failed'||status==='error')?'badge--red':(status==='timeout')?'badge--orange':'badge--off';
  return `<span class="badge ${tone}">${esc(text)}</span>`;
}
function _rankLabel(row,dups){
  if(row.other)return row.key;
  if(dimension==='purpose')return labelOf(row.key,USAGE_PURPOSE_LABELS);
  const base=row.label||row.key;
  return (dups.has(base)&&row.key&&base!==row.key)?`${base} · ${row.key.slice(0,8)}`:base;
}
function bucket(){return costBuckets(snapshot?.data.summary||{})[bucketIndex];}
function pager(busy=false){
  $('[data-action="usage-prev"]').disabled=busy||offset<=0;
  $('[data-action="usage-next"]').disabled=busy||offset+LIMIT>=total;
  $('#usage-pagination').textContent=`${total?offset+1:0}–${Math.min(offset+LIMIT,total)} / ${total}`;
}
function filters(){const f={days:$('#usage-days').value};for(const [key,sel] of Object.entries(FILTERS)){const value=$(sel).value.trim();if(value)f[key]=value;}return f;}
function chips(f){$('#usage-chips').innerHTML=Object.entries(f).filter(([key])=>key!=='days').map(([key,value])=>`<button class="btn btn--sm btn--gray" type="button" data-usage-remove="${key}" title="${esc(value)}">${labels[key]}：${esc(_chipValue(key,value))} ×</button>`).join('');}
function renderOverview(){
  const d=snapshot.data,s=d.summary;
  const kpi=(name,value,note)=>`<div class="usage-kpi"><div class="usage-kpi-name">${name}</div><strong>${value}</strong><div class="usage-caption">${note}</div></div>`;
  const coverage=(n,m)=>m?`${n}/${m} 次（${(n/m*100).toFixed(1)}%）`:'0 次';
  const money=Object.entries(s.display_costs_by_source??s.costs_by_source??{}).flatMap(([currency,sources])=>Object.entries(sources).map(([source,value])=>`<div><b>${esc(currency)} ${amount(value)}</b><span class="usage-caption">${esc(SOURCE[source]||source)}</span></div>`)).join('');
  $('#usage-overview').innerHTML=`<div class="usage-kpis">${kpi('调用次数',fmt(s.calls),`${fmt(s.turns)} 轮对话 · ${fmt(s.non_user_calls)} 次后台调用 · 覆盖 ${percent(s.usage_coverage)}`)}${kpi('输入 Token',compact(s.input_total),`已报告 ${coverage(s.field_coverage.input_total,s.calls)} · 合计 ${fmt(s.input_total)}`)}${kpi('输出 Token',compact(s.output),`已报告 ${coverage(s.field_coverage.output,s.calls)} · 合计 ${fmt(s.output)}`)}${kpi('费用',money||'—',`${fmt(s.unpriced_calls)} 次未计价${s.unconverted_currencies?.length?' · 未换算 '+esc(s.unconverted_currencies.join('、')):''}`)}</div>`;
  const recBadge=d.enabled
    ?'<span class="badge badge--green"><span class="dot dot--green" aria-hidden="true"></span>正在记录</span>'
    :'<span class="badge badge--off"><span class="dot" aria-hidden="true"></span>记录已关闭</span>';
  const fxBadge=d.currency_view?.currency!=='original'
    ?`<span class="badge badge--accent" title="仅换算展示，原始金额保留">换算：${esc(d.currency_view.currency)}（1 USD = ${esc(d.currency_view.usd_cny_rate)} CNY）</span>`
    :'';
  $('#usage-snapshot').innerHTML=`<div class="ux-status-strip">${recBadge}${fxBadge}<span class="fs-12 t3">更新于 ${esc(new Date(snapshot.at).toLocaleTimeString())}</span></div>`;
  const compression=d.context_compression;
  const contextStatus=$('#usage-context-status');
  if(compression&&contextStatus){
    const recent=Array.isArray(compression.recent)?compression.recent:[];
    const relevant=recent.filter(r=>!snapshot.filters.scope_id||r.scope_hash===snapshot.filters.scope_id).sort((a,b)=>b.updated_at-a.updated_at)[0];
    const limit=Number(compression.limit)||0;
    const est=relevant?Number(relevant.estimated_tokens||0):0;
    const pct=limit>0?Math.min(100,Math.round((est/limit)*100)):0;
    const tone=pct>=85?'is-warn':'';
    const checkpoint={none:'未压缩',prepared:'摘要待应用',projected:'已应用摘要',native_persisted:'摘要已写入历史',source_mismatch:'历史已变更，未复用旧摘要'};
    const cpLabel=relevant&&checkpoint[relevant.checkpoint_state]?`<span class="badge badge--off">${esc(checkpoint[relevant.checkpoint_state])}</span>`:'';
    const cpWarn=relevant?.checkpoint_warning==='checkpoint_unreadable'
      ?'<span class="badge badge--orange" title="旧检查点不可读已隔离，原文保留，可重新压缩">检查点已隔离</span>'
      :'';
    const bar=relevant&&limit>0
      ?`<div class="ux-ctx-meter" title="最近观测：${fmt(est)} / ${fmt(limit)} Token（会话 ${esc(relevant.scope_hash)}），85% 触发自动压缩"><span class="ux-ctx-track"><i class="${tone}" style="width:${pct}%"></i><b class="ux-ctx-mark" style="left:85%" aria-hidden="true"></b></span><span class="fs-12 t2 nowrap">${compact(est)} / ${compact(limit)}（${pct}%）</span></div>`
      :`<span class="fs-12 t3">上限 ${compact(limit)} Token（85% 触发）· 暂无观测</span>`;
    contextStatus.innerHTML=`<div class="ux-status-strip"><span class="badge ${compression.enabled?'badge--accent':'badge--off'}">自动压缩：${compression.enabled?'开':'关'}</span>${bar}${cpLabel}${cpWarn}</div>`;
  }
  const meter=(name,rate)=>`<div><h3>${name} <span>${percent(rate)}</span></h3><div class="usage-meter" role="img" aria-label="${name} ${percent(rate)}">${rate==null?'<span>—</span>':`<i style="width:${Math.max(0,Math.min(100,rate*100))}%"></i>`}</div></div>`;
  const hasGap=(Number(d.dropped_records)||0)>0||(Number(d.quarantined_records)||0)>0;
  const gapBanner=hasGap
    ?`<div class="note note--warn mt-3"><svg class="icon" aria-hidden="true"><use href="#i-warn"/></svg><span>台账累计异常：未写入 ${fmt(d.dropped_records)} 条 · 损坏隔离 ${fmt(d.quarantined_records)} 条（全局累计，不随筛选变化）。</span></div>`
    :'';
  $('#usage-cache').innerHTML=card('缓存与报告质量',`<div class="usage-cache-grid">${meter('缓存命中率',s.cache_hit_rate)}${meter('缓存报告覆盖率',s.cache_coverage)}</div>${gapBanner}<details class="advanced-field mt-3"><summary>统计口径与完整性说明</summary><div class="ux-method-notes"><p class="usage-note">适用调用 ${fmt(s.cache_applicable_calls)} 次（已报告 ${fmt(s.cache_reported_calls)} · 未报告 ${fmt(s.cache_unknown_calls)}），命中率分母 ${fmt(s.cache_eligible_input)} Token。缓存读取已包含在输入 Token 内，不重复计算。</p><p class="usage-note">${esc(d.coverage_note||'')} 至少部分用量已知 ${s.known_usage_calls}/${s.calls} 次；仅插件边界记录 ${fmt(s.partial_calls)} 次。</p><p class="usage-note">全局累计未写入 ${fmt(d.dropped_records)} 条，损坏隔离 ${fmt(d.quarantined_records)} 条。</p></div></details>`);
}
function renderVisuals(){
  if(!snapshot||!$('#pane-usage').classList.contains('is-active'))return;
  disposeChart();$('#usage-visuals').querySelectorAll('select').forEach(s=>s._selApi?.dispose());
  const rows=dailySeries(snapshot.data.daily),b=bucket(),buckets=costBuckets(snapshot.data.summary);
  const bucketControl=metric==='cost'
    ?(buckets.length>1
      ?`<label class="usage-filter"><span>费用口径</span><select class="field" id="usage-cost-bucket">${buckets.map((x,i)=>`<option value="${i}" ${i===bucketIndex?'selected':''}>${esc(costLabel(x))}</option>`).join('')}</select></label>`
      :`<div class="usage-filter"><span>费用口径</span><span class="badge badge--off" style="align-self:flex-start">${esc(buckets.length?costLabel(buckets[0]):'无金额记录')}</span></div>`)
    :'';
  $('#usage-trend-table').innerHTML=table('趋势数据',['日期（UTC）','调用','输入 Token','输入覆盖','输出 Token','输出覆盖',costLabel(b)],rows.map(r=>[r.day,r.calls,fmt(r.input_total),`${r.field_coverage?.input_total||0}/${r.calls}`,fmt(r.output),`${r.field_coverage?.output||0}/${r.calls}`,bucketAmount(r,b)??'未报告']));
  $('#usage-visuals').innerHTML=`<section class="card usage-trend-card"><div class="card-head"><h3>日级趋势</h3><span class="card-head-sub">按 UTC 日期分组</span><div class="usage-trend-actions"><button type="button" class="btn btn--sm btn--gray" data-action="usage-trend-open">查看数据表</button></div></div><div class="card-body"><div class="card-body-inner"><div class="usage-trend-layout"><div class="usage-trend-main"><div class="usage-chart-tools"><label class="usage-filter"><span>指标</span><select class="field" id="usage-trend-metric">${options({io:'输入 / 输出 Token',calls:'调用次数',cost:'费用'},metric)}</select></label>${bucketControl}</div><div class="usage-legend">${metric==='io'?'<span><i class="usage-input"></i>输入</span><span><i class="usage-output"></i>输出</span>':esc(metric==='calls'?'调用次数':costLabel(b))} · 空心点 = 未报告</div><div id="usage-trend"></div></div><div class="usage-trend-side"><div class="usage-rank-heading">主要来源</div><div class="usage-chart-tools"><label class="usage-filter"><span>分组</span><select class="field" id="usage-dimension">${options(DIMENSIONS,dimension)}</select></label><label class="usage-filter"><span>指标</span><select class="field" id="usage-rank-metric">${options({calls:'调用次数',input_total:'输入 Token',output:'输出 Token',cost:'费用'},rankMetric)}</select></label></div><div id="usage-ranking"></div></div></div></div></div></section>`;
  const rawGroups=snapshot.data.groups[dimension]||[];
  const dups=_dupLabels(rawGroups,x=>x.label||x.key);
  const r=ranking(rawGroups,rankMetric,b),list=showAll?r.rows:[...r.top,...(r.other?[r.other]:[]),...r.unknown];
  const filterable=!!FILTERS[dimension]||dimension==='group';
  const rankAttr=x=>x.key==='unknown'||x.key==='独立会话'?'disabled title="该汇总项不支持直接筛选"':x.other?'data-usage-all="1"':filterable?`data-usage-rank="${esc(x.key)}" title="点击按此项筛选"`:'disabled';
  $('#usage-ranking').innerHTML=list.map(x=>`<button type="button" class="usage-rank-row" ${rankAttr(x)}><span class="usage-rank-head"><span>${esc(_rankLabel(x,dups))}</span><b>${rankMetric==='cost'?amount(x.value):fmt(x.value)}</b></span><span class="usage-rank-track"><i style="width:${x.value==null||!r.leader?0:Math.max(0,Math.min(100,Number(x.value)/r.leader*100))}%"></i></span><span class="usage-caption">${fmt(x.calls)} 次 · ${x.value==null?'未报告':Number(r.total)>0?`${(Number(x.value)/Number(r.total)*100).toFixed(1)}%`:'0'}${x.other?' · 点击展开':''}</span></button>`).join('')||'<p class="usage-note">当前筛选无记录</p>';
  if(r.rows.length>7)$('#usage-ranking').insertAdjacentHTML('beforeend',`<button type="button" class="btn btn--sm btn--gray" data-usage-all="1">${showAll?'收起为前 7 项':'展开全部'}</button>`);
  disposeChart=mountTrend($('#usage-trend'),rows,metric,b);
  enhanceSelects($('#usage-visuals'));
}

function renderDetails(){
  const rows=snapshot.data.items;
  $('#usage-details').innerHTML=`<section class="card"><div class="card-head"><h3>调用明细</h3><span class="card-head-sub">共 ${fmt(total)} 条</span></div><div class="card-body"><div class="card-body-inner"><div class="table-wrap"><table class="data" aria-label="调用明细"><thead><tr><th scope="col" title="本地时间，悬停查看 UTC">时间</th><th scope="col">用途 / 模型</th><th scope="col">输入 / 输出</th><th scope="col">缓存读</th><th scope="col">费用 / 来源</th><th scope="col">状态</th><th scope="col">详情</th></tr></thead><tbody>${rows.map((r,i)=>{
    const u=r.usage||{},open=expanded.has(r.call_id),id='usage-detail-'+i;
    const purposeText=labelOf(r.purpose,USAGE_PURPOSE_LABELS);
    const covText=labelOf(r.billing_coverage,BILLING_COVERAGE_LABELS);
    const utcStr=new Date(r.created_at*1000).toISOString().replace('T',' ').slice(0,19)+' UTC';
    const localStr=_fmtLocalTime(r.created_at);
    const coreFields={
      '用途':purposeText,
      '模型':r.model||'未报告',
      '供应商':r.provider_id,
      '记录范围':covText,
      '输入 Token':fmt(u.input_total),
      '输出 Token':fmt(u.output),
      '缓存读取':fmt(u.input_cached),
      '缓存写入':fmt(u.cache_write),
      '用量来源':labelOf(u.usage_source,USAGE_SOURCE_LABELS),
      '缓存读取依据':u.cache_report_source==='host_normalized'?'由宿主统一字段转换':u.cache_reported?'供应商原始字段':'未报告',
      '费用':r.cost_amount==null?'未报告':`${r.currency} ${r.cost_amount}`,
      '计价来源':SOURCE[r.cost_source]||r.cost_source,
      '换算金额':Object.entries(r.display_costs_by_source||{}).flatMap(([c,b])=>Object.entries(b).map(([source,v])=>`${c} ${v}（${SOURCE[source]||source}）`)).join('；')||'—',
      '费用说明':r.cost_note,
      '失败原因':r.error_detail,
    };
    const techFields={
      'UTC 时间':utcStr,
      '调用 ID':r.call_id,
      '会话 ID':r.scope_id,
      '入口 UMO':r.source_umo,
      '角色 ID':r.persona_id,
      '价格版本':r.price_snapshot?.version,
      '缓存写来源':u.cache_write_source,
      '错误类型':r.error_class,
    };
    const dlHtml=obj=>`<dl class="usage-detail">${Object.entries(obj).filter(([,v])=>v!=null&&v!=='').map(([k,v])=>`<div class="usage-detail-item"><dt>${esc(k)}</dt><dd>${esc(String(v))}</dd></div>`).join('')}</dl>`;
    const purposeCol=`${purposeText} · ${r.model||'未报告'}`;
    const costCol=r.cost_amount==null?'未报告':`${r.currency} ${r.cost_amount} · ${SOURCE[r.cost_source]||r.cost_source||''}`;
    return `<tr><td class="nowrap" title="${esc(utcStr)}">${esc(localStr)}</td><td class="usage-model"><span class="cell-truncate" title="${esc(purposeCol)}">${esc(purposeCol)}</span></td><td class="nowrap">${fmt(u.input_total)} / ${fmt(u.output)}</td><td>${fmt(u.input_cached)}</td><td><span class="cell-truncate" title="${esc(costCol)}">${esc(costCol)}</span></td><td class="nowrap" title="记录范围：${esc(covText)}">${_statusBadge(r.status)}</td><td><button type="button" class="btn btn--sm btn--gray" data-usage-detail="${i}" aria-expanded="${open}" aria-controls="${id}">${open?'收起':'展开'}</button></td></tr><tr id="${id}" ${open?'':'hidden'}><td colspan="7">${dlHtml(coreFields)}<details class="advanced-field mt-2"><summary>技术标识与原始字段</summary>${dlHtml(techFields)}</details></td></tr>`;
  }).join('')||'<tr><td colspan="7" class="t3 tc">当前筛选无记录</td></tr>'}</tbody></table></div></div></div></section>`;
}
function render(data,f,key){
  const previousBucket=costLabel(bucket());
  snapshot={data,filters:f,key,offset,at:Date.now()};total=data.total;
  const found=costBuckets(data.summary).findIndex(b=>costLabel(b)===previousBucket);bucketIndex=found<0?0:found;
  $('#usage-results').hidden=false;
  if(bucketIndex>=costBuckets(data.summary).length)bucketIndex=0;
  const selected=$('#usage-scope').value;
  const sessions=(data.sessions||[]).filter(r=>r.scope_id);
  const dupSessions=_dupLabels(sessions,r=>r.label||r.scope_id);
  $('#usage-scope').innerHTML='<option value="">全部会话</option>'+sessions.map(r=>{
    const base=r.label||r.scope_id;
    const text=dupSessions.has(base)&&base!==r.scope_id?`${base} · ${r.scope_id.slice(0,8)}`:base;
    return `<option value="${esc(r.scope_id)}">${esc(text)} (${r.calls})</option>`;
  }).join('');
  if(selected&&!Array.from($('#usage-scope').options).some(o=>o.value===selected)){const o=document.createElement('option');o.value=o.textContent=selected;$('#usage-scope').append(o);}
  $('#usage-scope').value=selected;enhanceSelects($('#usage-filters'));
  const originSelected=$('#usage-origin').value;
  const origins=data.origins||[];
  const dupOrigins=_dupLabels(origins,r=>r.label||r.source_umo);
  $('#usage-origin').innerHTML='<option value="">全部入口</option>'+origins.map(r=>{
    const base=r.label||r.source_umo;
    const text=dupOrigins.has(base)&&base!==r.source_umo?`${base} · ${r.source_umo.slice(0,8)}`:base;
    return `<option value="${esc(r.source_umo)}">${esc(text)} (${r.calls})</option>`;
  }).join('');
  $('#usage-origin').value=originSelected;enhanceSelects($('#usage-filters'));
  chips(f);
  renderOverview();renderDetails();pager();
}
export function closeUsageTrend(){closeScrim($('#usageTrendScrim'));}
export function loadUsage(reset=true){
  if(reset)offset=0;
  const f=filters(),key=new URLSearchParams(f).toString(),params=key+`&limit=${LIMIT}&offset=${offset}`;
  wanted=params;chips(f);
  if(flight && activeParams===params && !pending)return flight;
  pending={f,key,params,reset};
  $('#usage-message').textContent='正在加载…';
  $('#usage-results').setAttribute('aria-busy','true');pager(true);
  if(flight)return flight;
  flight=(async()=>{
    while(pending){
      const job=pending;pending=null;activeParams=job.params;
      try{
        const data=await api('usage/stats?'+job.params);
        if(job.params!==wanted)continue;
        if(offset&&offset>=data.total){offset=data.total?Math.floor((data.total-1)/LIMIT)*LIMIT:0;pending={...job,params:job.key+`&limit=${LIMIT}&offset=${offset}`};wanted=pending.params;continue;}
        // 同筛选刷新仍更新图形数据；分页则保留现有图形与焦点。
        const refresh=job.reset||snapshot?.key!==job.key||JSON.stringify([snapshot?.data.daily,snapshot?.data.groups])!==JSON.stringify([data.daily,data.groups]);
        render(data,job.f,job.key);if(refresh)renderVisuals();
        $('#usage-message').textContent=data.total?'':'当前筛选无记录。';
      }catch(e){if(job.params===wanted){if(snapshot)offset=snapshot.offset;$('#usage-message').textContent='加载失败，可点刷新重试。';showToast('用量查询失败：'+e.message);}}
    }
  })().finally(()=>{flight=null;activeParams='';$('#usage-results').setAttribute('aria-busy','false');pager();});
  return flight;
}
export function disposeUsage(){disposeChart();disposeChart=()=>{};closeUsageTrend();}
export function usagePage(direction){const n=offset+direction*LIMIT;if(n<0||n>=total)return;offset=n;return loadUsage(false);}
export function clearUsage(){sandboxConfirm('将永久删除全部会话的模型用量与费用记录，无法通过剧情读档恢复。',async()=>{try{await apiPost('usage/clear',{confirm:'CLEAR_USAGE'});expanded.clear();await loadUsage();showToast('用量台账已清空','success');}catch(e){showToast(e.message);}},true,'清空',{title:'清空用量台账',okText:'清空台账'});}
// 本页委托一次；局部渲染和返回页面不会累积监听器。
$('#pane-usage').addEventListener('change',e=>{
  const id=e.target.id;
  if(id==='usage-trend-metric')metric=e.target.value;
  else if(id==='usage-dimension'){dimension=e.target.value;showAll=false;}
  else if(id==='usage-rank-metric')rankMetric=e.target.value;
  else if(id==='usage-cost-bucket')bucketIndex=Number(e.target.value);
  else if(['usage-days','usage-scope','usage-origin','usage-purpose','usage-model','usage-provider','usage-persona'].includes(id)){loadUsage();return;}
  else return;
  renderVisuals();
  queueMicrotask(()=>document.getElementById(id)?._selApi?.btn.focus({preventScroll:true}));
});
$('#pane-usage').addEventListener('click',e=>{
  const button=e.target.closest('button');if(!button)return;
  const action=button.dataset.action;
  if(action==='usage-trend-open'){openScrim($('#usageTrendScrim'));return;}
  if(button.dataset.usageRank!==undefined){const sel=dimension==='group'?FILTERS.scope_id:FILTERS[dimension];$(sel).value=button.dataset.usageRank;showAll=false;loadUsage();}
  else if(button.dataset.usageRemove){$(FILTERS[button.dataset.usageRemove]).value='';loadUsage();}
  else if(button.dataset.usageAll){showAll=!showAll;renderVisuals();}
  else if(button.dataset.usageDetail!==undefined){const r=snapshot.data.items[Number(button.dataset.usageDetail)],open=expanded.has(r.call_id);if(open)expanded.delete(r.call_id);else expanded.add(r.call_id);button.setAttribute('aria-expanded',String(!open));button.textContent=open?'展开':'收起';document.getElementById(button.getAttribute('aria-controls')).hidden=open;}
});
