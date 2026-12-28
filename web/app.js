const $ = id => document.getElementById(id);
let dashboard = null;
let currentSlot = 1;
let currentScreen = "system";
let nodes = [];
let toastTimer = null;
let nodeUpdateEpoch = 0;
let maintenancePolls = 0;
let dashboardEpoch = 0, dashboardRequests = 0;
let nodeEpoch = 0, nodeValidator = null;
let trafficEpoch = 0;
let trafficPending = false, trafficSerial = 0, lastTrafficApplied = 0;
let singleNodeTestEpoch = 0;
let settingsDirty = false;
let settingsEdit = 0, settingsRequest = 0;
let proxyFormDirty = false;
let settingsSavedUsername = "";
let settingsSavedSecretPath = "";

function esc(value) { return String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c])); }
function showToast(message, error=false) { const el=$("toast"); el.textContent=message; el.className="toast show"+(error?" error":""); clearTimeout(toastTimer); toastTimer=setTimeout(()=>el.className="toast",3200); }
async function api(path, options={}, validator=null) {
  const headers={"Content-Type":"application/json",...options.headers};
  if(validator?.etag)headers["If-None-Match"]=validator.etag;
  const response = await fetch(`./api/${path}`, {...options,headers});
  if(response.status===304 && validator?.etag)return null;
  let body={}; try { body=await response.json(); } catch (_) {}
  if (response.status===401) { location.reload(); throw new Error("登录已失效"); }
  if (!response.ok || body.ok===false) throw new Error(body.error || `请求失败 (${response.status})`);
  if(validator)validator.etag=response.headers.get("ETag")||"";
  return body;
}
function duration(seconds) {
  const n=Math.floor(Number(seconds)||0);
  if(n<60)return n+" 秒";
  if(n<3600)return Math.floor(n/60)+" 分钟";
  if(n<86400)return `${Math.floor(n/3600)} 小时 ${Math.floor(n%3600/60)} 分钟`;
  return `${Math.floor(n/86400)} 天 ${Math.floor(n%86400/3600)} 小时`;
}
function formatBytes(bytes) {
  const value=Math.max(0,Number(bytes)||0), units=["B","KB","MB","GB","TB"];
  if(value<1024)return `${Math.round(value)} B`;
  const unit=Math.min(Math.floor(Math.log(value)/Math.log(1024)),units.length-1), scaled=value/(1024**unit);
  return `${scaled.toFixed(scaled>=100?0:scaled>=10?1:2)} ${units[unit]}`;
}
function formatRate(bytes) { return `${formatBytes(bytes)}/s`; }
const dateTime=new Intl.DateTimeFormat("zh-CN",{
  year:"numeric",month:"numeric",day:"numeric",hour:"numeric",minute:"numeric",second:"numeric",hour12:false
});
function fetchTime(timestamp) {
  const value=Number(timestamp)||0;
  return value && Math.abs(value)<=8.64e12 ? dateTime.format(value*1000) : "-";
}
function statusText(status) { return ({connected:"已连接",connecting:"连接中",degraded:"异常",disconnected:"未连接",disabled:"已停用"})[status]||status; }
function countryChoice(value) {
  if(!value)return null;
  return dashboard?.countries?.find(country=>country.value===value || (country.aliases||[]).includes(value)) || null;
}
function countryLabel(value) { if(!value)return "自动"; return countryChoice(value)?.label || value; }
function countryValue(value) { if(!value)return ""; return countryChoice(value)?.value || value; }
function nodeCountryValue(node) { return countryChoice(node?.country)?.value || node?.country_label || node?.country || ""; }
function nodeStatusValue(status) { return status==="not_checked" || !status ? "queued" : status; }
function probeText(status) { return ({available:"可用",unavailable:"不可用",testing:"检测中",queued:"排队中",not_checked:"排队中"})[status]||status||"排队中"; }
function ipTypeText(type) { return ({residential:"住宅",mobile:"移动",hosting:"数据中心"})[type]||type||"未知"; }
function sleep(ms) { return new Promise(resolve=>setTimeout(resolve,ms)); }
function latencyClass(ms) { ms=Number(ms)||0; return !ms?"":ms<50?"latency-good":ms<150?"latency-medium":"latency-poor"; }
function probeTime(node) { return Number(node?.probed_at)||0 ? fetchTime(node.probed_at) : "-"; }
function labelTableCells(body) {
  const headers=body.closest("table").tHead.rows[0].cells;
  for(const row of body.rows) {
    for(const cell of row.cells) {
      if(cell.colSpan===1)cell.dataset.label=headers[cell.cellIndex].textContent;
    }
  }
}
function resetTableColumns(table) {
  table.querySelectorAll("colgroup col").forEach(col=>col.style.width="");
  table.classList.remove("manual-column-widths");
  table.style.width="";
}
function initializeResizableTables() {
  document.querySelectorAll("table.resizable-table").forEach(table=>{
    if(table.dataset.resizersReady)return;
    table.dataset.resizersReady="true";
    const headers=[...table.querySelectorAll("thead tr:first-child > th")];
    let colgroup=table.querySelector("colgroup");
    if(!colgroup) {
      colgroup=document.createElement("colgroup");
      headers.forEach(()=>colgroup.appendChild(document.createElement("col")));
      table.insertBefore(colgroup,table.firstChild);
    }
    headers.slice(0,-1).forEach((header,index)=>{
      const handle=document.createElement("span");
      handle.className="column-resizer";
      handle.title="拖动调整列宽，双击恢复自动宽度";
      handle.setAttribute("aria-hidden","true");
      handle.addEventListener("dblclick",event=>{
        event.preventDefault();
        event.stopPropagation();
        resetTableColumns(table);
      });
      handle.addEventListener("pointerdown",event=>{
        if(event.button!==0)return;
        event.preventDefault();
        event.stopPropagation();
        const widths=headers.map(item=>item.getBoundingClientRect().width);
        const columns=[...colgroup.children];
        widths.forEach((width,columnIndex)=>columns[columnIndex].style.width=`${width}px`);
        table.classList.add("manual-column-widths");
        table.style.width=`${widths.reduce((sum,width)=>sum+width,0)}px`;
        const startX=event.clientX, startWidth=widths[index], startTableWidth=widths.reduce((sum,width)=>sum+width,0);
        const pointerId=event.pointerId;
        handle.setPointerCapture(pointerId);
        document.body.classList.add("resizing-columns");
        const move=moveEvent=>{
          const nextWidth=Math.max(64,startWidth+moveEvent.clientX-startX);
          columns[index].style.width=`${nextWidth}px`;
          table.style.width=`${startTableWidth+nextWidth-startWidth}px`;
        };
        const stop=()=>{
          handle.removeEventListener("pointermove",move);
          handle.removeEventListener("pointerup",stop);
          handle.removeEventListener("pointercancel",stop);
          if(handle.hasPointerCapture(pointerId))handle.releasePointerCapture(pointerId);
          document.body.classList.remove("resizing-columns");
        };
        handle.addEventListener("pointermove",move);
        handle.addEventListener("pointerup",stop);
        handle.addEventListener("pointercancel",stop);
      });
      header.appendChild(handle);
    });
  });
}
function activeElementId() { return document.activeElement?.dataset?.selectId || document.activeElement?.id || ""; }
function settingsInputIds() { return ["current-admin-password","admin-username","admin-password","admin-password-confirm","secret-path","proxy-username","proxy-password","pool-mode-region","pool-mode-global","region-node-limit","global-node-limit","node-test-workers","max-scan-rows","node-auto-retest-seconds"]; }
function isSettingsFormActive() { return settingsInputIds().includes(activeElementId()); }
function icon(name) {
  return `<svg class="icon" aria-hidden="true"><use href="#i-${name}"/></svg>`;
}

function renderWave() {
  // Use a single, static line pattern so the overview stays still while values update.
  const lines = Array.from({length: 28}, (_, i) =>
    `<path d="M 5 ${115+i*2} C 96 ${50+i*4}, 142 ${222-i*3}, 211 ${107-i} S 306 ${18+i*3}, 350 ${68+i*3}"/>`
  );
  $("wave").innerHTML = lines.join("");
}

function rateMarkup(bytes) {
  const [value, unit] = formatRate(bytes).split(" ");
  return `<strong>${value}</strong> ${unit}`;
}

function updateTrafficDisplay(data) {
  const slots=data?.slots||[];
  const sum=key=>slots.reduce((value,t)=>value+(Number(t[key])||0),0);
  $("sum-download-rate").innerHTML=rateMarkup(sum("download_bps"));
  $("sum-upload-rate").innerHTML=rateMarkup(sum("upload_bps"));
  $("sum-traffic-total").textContent=formatBytes(sum("total"));
  $("sum-today").textContent=formatBytes(sum("today_total"));
  slots.forEach(traffic=>{
    const id=traffic.id;
    if(!$("exit-"+id))return;
    $("down-"+id).textContent=formatRate(traffic.download_bps);
    $("up-"+id).textContent=formatRate(traffic.upload_bps);
    $("today-"+id).textContent=formatBytes(traffic.today_total);
    $("speed-"+id).textContent=formatRate((Number(traffic.download_bps)||0)+(Number(traffic.upload_bps)||0));
    $("split-"+id).textContent=`↓ ${formatBytes(traffic.today_download)}  ↑ ${formatBytes(traffic.today_upload)}`;
  });
}

function renderNavigation() {
  if(!dashboard)return;
  $("account-name").textContent=dashboard.username;
  $("nav-node-count").textContent=dashboard.node_count||0;
  for(const slot of dashboard.slots) {
    let button=$("nav-slot-"+slot.id);
    if(!button) {
      button=document.createElement("button");
      button.id="nav-slot-"+slot.id;
      button.className="nav-button";
      button.dataset.slot=slot.id;
      button.innerHTML=`<span class="dot"></span>代理 ${slot.id}<span class="slot-region"></span>`;
      button.onclick=()=>showScreen("proxy",slot.id);
      $("slot-nav").appendChild(button);
    }
    const location=slot.country && slot.country!=="未连接" ? slot.country : countryLabel(slot.preferred_country);
    button.querySelector(".dot").className="dot "+slot.status;
    button.querySelector(".slot-region").textContent=slot.status==="disabled" ? "已停用" : location;
    button.title=`代理 ${slot.id} · 端口 ${slot.port} · ${statusText(slot.status)} · ${location}`;
    button.setAttribute("aria-label",button.title);
  }
  document.querySelectorAll(".nav-button").forEach(button=>{
    const active=button.dataset.screen===currentScreen ||
      (currentScreen==="proxy" && Number(button.dataset.slot)===currentSlot);
    button.classList.toggle("active",active);
    if(active)button.setAttribute("aria-current","page");
    else button.removeAttribute("aria-current");
  });
}

function slotWarning(slot) {
  if(slot.status==="disabled")return "";
  if(slot.switch_mode==="fixed")return slot.error||"";
  const deg=slot.degradation||{};
  if(deg.tier==="abnormal"||slot.waiting_node_refresh)return "暂无匹配节点，等待节点池刷新后重连。";
  if(deg.tier===3)return "空闲节点不足，暂时与其他代理共用节点。";
  if(deg.tier||slot.using_fallback)return (deg.adjustment||"暂时放宽了节点匹配条件")+"，有匹配节点后会自动切回。";
  if(slot.status==="disconnected"||slot.status==="degraded")return slot.error||"请检查代理配置或检测出口。";
  return "";
}

function toggleDetails(id, expanded) {
  $("details-"+id).hidden=!expanded;
  $("toggle-"+id).setAttribute("aria-expanded",String(expanded));
  const all=dashboard.slots.every(slot=>!$("details-"+slot.id)?.hidden);
  $("expand-all").setAttribute("aria-expanded",String(all));
  $("expand-all").querySelector("span").textContent=all?"收起全部":"展开全部";
}

// Keep the rows and their controls mounted across heartbeats, including focus and expansion.
function createExitRow(slot) {
  const {id,port}=slot;
  $("proxy-grid").insertAdjacentHTML("beforeend",`
    <tr id="exit-${id}" class="exit-row">
      <td class="exit-name">
        <button id="toggle-${id}" aria-expanded="false" aria-controls="details-${id}" aria-label="代理 ${id} 详情">
          ${icon("chevron")}<span>代理 ${id}<small>端口 ${port}</small></span>
        </button>
      </td>
      <td class="exit-state"><span id="state-${id}"></span></td>
      <td class="exit-node" id="node-${id}"></td>
      <td class="exit-latency" id="latency-${id}"></td>
      <td class="exit-speed">
        <span class="download" title="下载速率">${icon("down")}<span class="sr-only">下载</span><span id="down-${id}"></span></span>
        <span class="upload" title="上传速率">${icon("up")}<span class="sr-only">上传</span><span id="up-${id}"></span></span>
      </td>
      <td class="exit-today"><span class="mobile-only">今日流量</span><span id="today-${id}"></span></td>
      <td class="exit-actions"><button class="btn btn-sm" data-manage="${id}" aria-label="管理代理 ${id}">管理</button></td>
    </tr>
    <tr class="exit-warning" id="warning-${id}" hidden><td colspan="7"></td></tr>
    <tr id="details-${id}" class="exit-details" hidden><td colspan="7">
      <dl>
        <div><dt>物理位置</dt><dd id="location-${id}"></dd></div>
        <div><dt>运营商</dt><dd id="owner-${id}"></dd></div>
        <div><dt>IP 类型</dt><dd id="type-${id}"></dd></div>
        <div><dt>连接时长</dt><dd id="duration-${id}"></dd></div>
        <div><dt>节点地址</dt><dd id="address-${id}"></dd></div>
        <div><dt>失效策略</dt><dd id="policy-${id}"></dd></div>
        <div><dt>总速率</dt><dd id="speed-${id}"></dd></div>
        <div><dt>今日下载 / 上传</dt><dd id="split-${id}"></dd></div>
      </dl>
    </td></tr>`);
  $("toggle-"+id).onclick=()=>toggleDetails(id,$("details-"+id).hidden);
  $("exit-"+id).querySelector("[data-manage]").onclick=()=>showScreen("proxy",id);
}

function renderExit(slot, sharedWarning) {
  const {id,status}=slot;
  const connected=status==="connected" || status==="degraded";
  if(!$("exit-"+id))createExitRow(slot);
  const state=$("state-"+id);
  state.className="badge "+status;
  state.textContent=statusText(status);
  const code=/^[A-Z]{2}$/.test(slot.country_code)?`<span class="country-code">${slot.country_code}</span>`:"";
  const node=$("node-"+id);
  if(connected) {
    node.innerHTML=`<strong>${code}${esc(slot.country)}</strong><small title="出口 IP">${esc(slot.ip||"–")}</small>`;
  } else {
    node.textContent=status==="connecting"?"正在连接…":"–";
  }
  const latency=connected && Number(slot.node_latency_ms);
  $("latency-"+id).innerHTML=latency
    ? `<span class="signal ${latencyClass(latency)}" aria-hidden="true"><i></i><i></i><i></i><i></i></span>${latency} ms` : "–";
  const warning=$("warning-"+id);
  const message=slotWarning(slot);
  warning.firstElementChild.textContent=message;
  warning.hidden=!message || message===sharedWarning;
  $("location-"+id).textContent=connected?(slot.location||slot.country||"–"):"–";
  $("owner-"+id).textContent=slot.owner||"–";
  $("type-"+id).textContent=connected?ipTypeText(slot.ip_type):"–";
  $("duration-"+id).textContent=connected?duration(slot.connected_seconds):"–";
  $("address-"+id).textContent=slot.node_ip?`${slot.node_ip}:${slot.node_port} ${slot.node_protocol}`:"–";
  $("policy-"+id).textContent=slot.switch_mode==="fixed"?"固定选中":"自动切换";
}

function renderSystem(includeTraffic=true) {
  const {slots,available_node_count:available,node_count:total}=dashboard;
  $("sum-online").textContent=slots.filter(slot=>slot.status==="connected").length;
  $("sum-slots").textContent=`/ ${slots.length}`;
  $("sum-nodes").textContent=available;
  $("sum-node-total").textContent=`/ ${total}`;
  $("sum-countries").textContent=`覆盖 ${dashboard.countries.length} 个地区`;
  $("sum-uptime").textContent=duration(dashboard.uptime_seconds);
  const percent=total?Math.round(available/total*100):0;
  $("node-ratio").setAttribute("stroke-dasharray",`${percent} 100`);
  $("node-percent").textContent=total?percent+"%":"–";
  $("proxy-grid").querySelector(".empty")?.closest("tr").remove();
  const active=slots.filter(slot=>slot.status!=="disabled");
  const messages=new Set(active.map(slotWarning));
  const shared=active.length>1 && messages.size===1 ? slotWarning(active[0]) : "";
  const notice=$("pool-notice");
  notice.hidden=!shared && (total>0 || !active.length);
  notice.querySelector("span").textContent=shared || (dashboard.maintenance_running
    ? "正在更新节点池，请稍候。"
    : "节点池为空，可在节点池中更新节点。");
  slots.forEach(slot=>renderExit(slot,shared));
  if(includeTraffic)updateTrafficDisplay({slots:slots.map(slot=>({id:slot.id,...slot.traffic}))});
}

function isProxyFormActive() {
  const active=document.activeElement;
  return !!active && (["preferred-country","routing-ip-type","slot-enabled"].includes(activeElementId()) || active.name==="switch-mode");
}
function updateProxyReadonly() {
  const current=dashboard?.slots?.[currentSlot-1];
  if(!current)return;
  $("proxy-heading").textContent=`端口 ${current.port} · ${statusText(current.status)}`;
  const fixed=document.querySelector('[name="switch-mode"]:checked')?.value==="fixed";
  $("slot-hint").textContent=fixed?"节点失效后保持断开，恢复时只重连该节点。":
    (slotWarning(current)||"节点失效时，自动切换到符合配置且实测延迟最低的节点。");
}
function setCountryOptions(select,baseValue,baseLabel,countries,requestedValue,preferNodeCounts=false) {
  const requested=requestedValue===baseValue?baseValue:countryValue(requestedValue);
  const choices=preferNodeCounts?[]:[...(countries||[])];
  if(preferNodeCounts) {
    (nodes||[]).forEach(node=>{
      const known=countryChoice(node?.country);
      const value=nodeCountryValue(node);
      if(value&&!choices.some(country=>country.value===value))choices.push({...(known||{}),value,label:known?.label||node.country_label||countryLabel(value)});
    });
    choices.sort((a,b)=>String(a.label).localeCompare(String(b.label),"zh-CN"));
  }
  if(requested!==baseValue && !choices.some(country=>country.value===requested))choices.unshift({value:requested,label:countryLabel(requested)});
  const counts=countryCountMap();
  select.innerHTML=`<option value="${esc(baseValue)}">${esc(baseLabel)}</option>`+choices.map(country=>countryOptionMarkup(country,counts,preferNodeCounts)).join("");
  select.value=Array.from(select.options).some(option=>option.value===requested)?requested:baseValue;
  refreshSelect(select);
}
function fillProxyForm() {
  const current=dashboard?.slots?.[currentSlot-1];
  if(!current)return;
  if(proxyFormDirty || isProxyFormActive())return updateProxyReadonly();
  const select=$("preferred-country");
  setCountryOptions(select,"","自动选择",dashboard.countries,current.preferred_country||"");
  $("routing-ip-type").value=current.routing_ip_type||"all"; $("slot-enabled").checked=!!current.enabled;
  refreshSelect($("routing-ip-type"));
  const mode=document.querySelector(`[name="switch-mode"][value="${current.switch_mode||"auto"}"]`); if(mode)mode.checked=true;
  updateProxyReadonly();
  proxyFormDirty=false;
}
function createPager(id, render) {
  const size=50, bar=$(id);
  let page=0, filterKey="";
  bar.innerHTML='<button type="button" class="btn btn-sm">上一页</button><span class="muted" aria-live="polite"></span><button type="button" class="btn btn-sm">下一页</button>';
  const [previous,summary,next]=bar.children;
  previous.onclick=()=>{page--; render();};
  next.onclick=()=>{page++; render();};
  return (items,filters)=>{
    const key=JSON.stringify(filters);
    if(filterKey!==key) { page=0; filterKey=key; }
    const pages=Math.max(1,Math.ceil(items.length/size));
    page=Math.max(0,Math.min(page,pages-1));
    bar.hidden=pages===1;
    previous.disabled=page===0;
    next.disabled=page===pages-1;
    summary.textContent=`第 ${page+1} / ${pages} 页`;
    return items.slice(page*size,(page+1)*size);
  };
}
const proxyPage=createPager("proxy-pages",renderNodes);
const poolPage=createPager("pool-pages",renderAllNodes);

function renderNodes() {
  const search=$("node-search").value.trim().toLowerCase(), country=countryValue($("preferred-country").value), type=$("routing-ip-type").value, status=$("node-status").value;
  const label=countryLabel(country);
  const filtered=nodes.filter(node=>{
    const text=`${node.country_label||""} ${node.ip||""} ${node.remote_host||""} ${node.owner||""}`.toLowerCase();
    const countryMatch=!country || node.country===country || (node.country_label||node.country)===label;
    const typeMatch=type==="all" || (type==="residential" ? ["residential","mobile"].includes(node.ip_type) : node.ip_type===type);
    return (!search||text.includes(search)) && countryMatch && typeMatch && (status==="all"||nodeStatusValue(node.probe_status)===status);
  }).sort((a,b)=>{
    return (a.probe_status==="available"?0:1)-(b.probe_status==="available"?0:1) || (Number(a.latency_ms)||999999)-(Number(b.latency_ms)||999999);
  });
  const typeLabel=type==="all"?"全部 IP 类型":type==="residential"?"住宅 / 移动":ipTypeText(type);
  $("node-filter-summary").textContent=`${country?countryLabel(country):"全部地区"} · ${typeLabel} · ${filtered.length} 个节点`;
  const rows=proxyPage(filtered,[currentSlot,search,country,type,status]);
  $("node-body").innerHTML=rows.length?rows.map(node=>`<tr>
    <td><strong>${esc(node.country_label||node.country||"–")}</strong><div class="muted">${esc(node.location||node.country_short||"")}</div></td>
    <td class="mono">${esc(node.ip||node.remote_host)}:${esc(node.remote_port||"")}</td>
    <td>${esc(ipTypeText(node.ip_type))}</td>
    <td>${node.latency_ms?esc(node.latency_ms)+" ms":"–"}</td>
    <td>${esc(probeTime(node))}</td>
    <td><span class="dot ${esc(nodeStatusValue(node.probe_status))}"></span>${esc(probeText(node.probe_status))}</td>
    <td>${node.active_proxy?`代理 ${node.active_proxy}`:"–"}</td>
    <td><div class="toolbar">
      <button class="btn btn-sm ${node.active_proxy===currentSlot?"":"btn-primary"}" data-connect="${esc(node.id)}" ${node.active_proxy&&node.active_proxy!==currentSlot?"disabled":""}>${node.active_proxy===currentSlot?"当前节点":"连接"}</button>
      <button class="btn btn-sm" data-test="${esc(node.id)}">检测</button>
    </div></td>
  </tr>`).join(""):'<tr><td colspan="8" class="empty">没有符合条件的节点</td></tr>';
  labelTableCells($("node-body"));
  document.querySelectorAll("[data-connect]").forEach(btn=>btn.onclick=()=>connectNode(btn));
  document.querySelectorAll("[data-test]").forEach(btn=>btn.onclick=()=>testNode(btn.dataset.test));
}
function renderNodeSource() {
  const policy=poolSettings(dashboard);
  const global=policy.node_pool_mode==="global";
  const capacity=dashboard.node_cache_size??dashboard.countries.length*policy.region_node_limit;
  const available=dashboard.available_node_count??nodes.filter(node=>node.probe_status==="available").length;
  $("all-node-mode").textContent=global?"缓存节点 · 按总数":"缓存节点 · 按地区";
  $("all-node-total").textContent=global?String(nodes.length):`${nodes.length} / ${capacity}`;
  $("all-node-total").title=global?"缓存总数，含受保护的不可用节点":`实际缓存 / 各地区总容量，每地区 ${policy.region_node_limit} 个`;
  $("all-node-available-label").textContent=global?"当前可用 / 目标":"当前可用";
  $("all-node-available").textContent=global?`${available} / ${policy.global_node_limit}`:available;
  $("all-node-active").textContent=`${dashboard.slots.filter(slot=>slot.active_node_id).length} / 5`;
  $("node-source-message").textContent=dashboard.maintenance_running
    ? "正在更新或检测节点，请稍候…"
    : `${dashboard.last_check_message||"等待下一次更新"} · 最近拉取 ${fetchTime(dashboard.last_fetch_at)}`;
}
function renderAllNodes() {
  const search=$("all-node-search").value.trim().toLowerCase();
  const country=$("all-node-country").value, type=$("all-node-type").value, status=$("all-node-status").value;
  const label=countryLabel(country);
  const filtered=nodes.filter(node=>{
    const text=`${node.id||""} ${node.country_label||node.country||""} ${node.ip||""} ${node.remote_host||""} ${node.owner||""} ${node.as_name||""}`.toLowerCase();
    const typeMatch=type==="all" || (type==="residential" ? ["residential","mobile"].includes(node.ip_type) : node.ip_type===type);
    const countryMatch=country==="all" || node.country===country || (node.country_label||node.country)===label;
    return (!search||text.includes(search)) && countryMatch && typeMatch && (status==="all"||nodeStatusValue(node.probe_status)===status);
  }).sort((a,b)=>(a.probe_status==="available"?0:1)-(b.probe_status==="available"?0:1)||(Number(a.latency_ms)||999999)-(Number(b.latency_ms)||999999)||(Number(b.score)||0)-(Number(a.score)||0));
  $("all-node-result-count").textContent=`筛选结果 ${filtered.length} / ${nodes.length} 个节点`;
  const rows=poolPage(filtered,[search,country,type,status]);
  $("all-node-body").innerHTML=rows.length?rows.map(node=>`<tr>
    <td><strong>${esc(node.country_label||node.country||"–")}</strong><div class="muted">${esc(node.location||node.country_short||"")}</div></td>
    <td class="mono">${esc(node.ip||node.remote_host)}:${esc(node.remote_port||"")}<div class="muted node-id">${esc(node.id)}</div></td>
    <td>${esc(ipTypeText(node.ip_type))}</td>
    <td>${node.latency_ms?esc(node.latency_ms)+" ms":"–"}</td>
    <td>${esc(probeTime(node))}</td>
    <td>${esc(node.owner||node.as_name||"–")}<div class="muted">${esc(node.quality||"")}</div></td>
    <td><span class="dot ${esc(nodeStatusValue(node.probe_status))}"></span>${esc(probeText(node.probe_status))}${node.active_proxy?`<div class="muted">代理 ${node.active_proxy}</div>`:""}</td>
    <td title="首次拉取 ${esc(fetchTime(node.first_fetched_at||node.fetched_at))}">${esc(fetchTime(node.last_fetched_at||node.fetched_at))}</td>
    <td>${esc(String(node.proto||"–").toUpperCase())}</td>
    <td>${node.ping?esc(node.ping)+" ms":"–"}</td>
    <td>${Number(node.sessions||0).toLocaleString()}</td>
    <td>${Number(node.score||0).toLocaleString()}</td>
  </tr>`).join(""):'<tr><td colspan="12" class="empty">没有符合筛选条件的节点</td></tr>';
  labelTableCells($("all-node-body"));
}
function renderRegionOverview() {
  const regions=new Map();
  nodes.forEach(node=>{
    const value=nodeCountryValue(node);
    if(!value)return;
    const status=nodeStatusValue(node.probe_status);
    const region=regions.get(value)||{
      value,
      label:node.country_label||countryLabel(value)||value,
      total:0,
      available:0,
      unavailable:0,
      pending:0,
    };
    region.total+=1;
    if(status==="available")region.available+=1;
    else if(status==="unavailable")region.unavailable+=1;
    else region.pending+=1;
    regions.set(value,region);
  });
  const items=[...regions.values()].sort((a,b)=>b.total-a.total||a.label.localeCompare(b.label,"zh-CN"));
  $("all-node-countries").textContent=items.length;
  $("region-overview-summary").textContent=`${items.length} 个地区 · ${nodes.length} 个节点`;
  $("region-overview-grid").innerHTML=items.length?items.map(region=>`<div class="region-card">
    <strong>${esc(region.label)} · ${region.total}</strong>
    <span>可用 ${region.available}　不可用 ${region.unavailable}${region.pending?`　待检测或检测中 ${region.pending}`:""}</span>
  </div>`).join(""):'<div class="muted">节点池中暂无地区数据</div>';
}
function loadAllNodes() { return loadNodeList("nodes",1); }
function loadNodes() { return loadNodeList("proxy",currentSlot); }
async function loadNodeList(screen,slot) {
  if(currentScreen!==screen)return;
  const epoch=++nodeEpoch;
  const validator={...nodeValidator};
  let data;
  try { data=await api(`nodes?slot=${slot}`,{},validator); }
  catch(error) {
    if(epoch===nodeEpoch)throw error;
    return;
  }
  if(epoch!==nodeEpoch || currentScreen!==screen || (screen==="proxy" && slot!==currentSlot))return;
  if(data) {
    nodes=data.nodes;
    nodeValidator=validator;
  }
  if(screen==="nodes") {
    renderNodeSource();
    if(!data)return;
    const select=$("all-node-country");
    setCountryOptions(select,"all","全部地区",dashboard.countries,select.value||"all",true);
    renderRegionOverview();
    renderAllNodes();
  } else {
    const preferred=$("preferred-country");
    setCountryOptions(preferred,"","自动选择",dashboard.countries,preferred.value,true);
    renderNodes();
  }
}
async function loadDashboard(quiet=false, options={}) {
  const status=$("sync-status");
  const epoch=trafficEpoch, request=++dashboardEpoch, serial=++trafficSerial;
  dashboardRequests++;
  try {
    const data=await api("dashboard");
    if(epoch!==trafficEpoch || request!==dashboardEpoch)return;
    const wasRunning=dashboard?.maintenance_running;
    dashboard=data;
    status.className="sync ready";
    status.textContent="更新于 "+new Date().toLocaleTimeString("zh-CN",{hour12:false});
    renderNavigation();
    if(currentScreen==="system") {
      renderSystem(serial>lastTrafficApplied);
      lastTrafficApplied=Math.max(lastTrafficApplied,serial);
    }
    if(currentScreen==="nodes" && options.heartbeat) {
      const reportedCount=data.node_cache_count??data.node_count;
      if(wasRunning || data.maintenance_running || options.maintenance || (reportedCount!=null && reportedCount!==nodes.length)) {
        await loadAllNodes();
      } else renderNodeSource();
    }
    if(currentScreen==="proxy")options.heartbeat?updateProxyReadonly():fillProxyForm();
    if(currentScreen==="settings")fillSettings();
    if(request===dashboardEpoch)return data;
  } catch(error) {
    if(request!==dashboardEpoch || epoch!==trafficEpoch)return;
    status.className="sync failed";
    status.textContent="更新失败";
    if(!dashboard)$("proxy-grid").querySelector(".empty").textContent="无法加载代理状态，请刷新重试";
    if(!quiet)showToast(error.message,true);
  } finally { dashboardRequests--; }
}

async function loadTraffic(quiet=true) {
  if(trafficPending || currentScreen!=="system" || $("reset-traffic").disabled)return;
  const epoch=trafficEpoch, serial=++trafficSerial;
  trafficPending=true;
  try {
    const data=await api("traffic");
    if(epoch===trafficEpoch && serial>lastTrafficApplied) {
      lastTrafficApplied=serial;
      updateTrafficDisplay(data);
    }
  } catch(error) { if(!quiet)showToast(error.message,true); }
  finally { trafficPending=false; }
}

async function resetTraffic() {
  if(!window.confirm("清零五个代理的全部流量统计？清零后将立即重新开始计量。"))return;
  const button=$("reset-traffic"), label=button.querySelector("span");
  trafficEpoch++;
  button.disabled=true;
  label.textContent="清零中…";
  try {
    const data=await api("traffic/reset",{method:"POST",body:"{}"});
    updateTrafficDisplay(data);
    showToast("全部流量统计已清零，已重新开始计量");
  } catch(error) { showToast(error.message,true); }
  finally {
    trafficEpoch++;
    button.disabled=false;
    label.textContent="清零";
  }
}

const mobileLayout=window.matchMedia("(max-width: 960px)");
function setMenu(open) {
  $("sidebar").classList.toggle("open",open);
  $("mobile-menu").setAttribute("aria-expanded",String(open));
  $("scrim").hidden=!open;
  document.querySelector("main").inert=open;
  document.body.classList.toggle("menu-open",open);
  if(open)$("close-menu").focus();
  else if(mobileLayout.matches)$("mobile-menu").focus();
}

function showScreen(screen, slot=currentSlot) {
  if(!dashboard)return;
  const changed=screen!==currentScreen || slot!==currentSlot;
  if(currentScreen==="proxy" && proxyFormDirty && changed) {
    if(!window.confirm("代理配置尚未保存，确定放弃修改并离开吗？"))return;
    proxyFormDirty=false;
  }
  if(currentScreen==="settings" && changed) {
    for(const id of ["proxy-username","proxy-password"]) {
      if($(id).type==="text")toggleSecretInput(id);
    }
  }
  if(changed) {
    nodeEpoch++;
    nodeValidator=null;
    logEpoch++;
    logLoading=false;
    clearTimeout(logSearchTimer);
  }
  currentScreen=screen;
  currentSlot=slot;
  const titles={system:"系统概览",nodes:"节点池",proxy:`代理 ${slot} 配置`,logs:"运行日志",settings:"系统设置"};
  document.querySelectorAll(".screen").forEach(el=>el.classList.toggle("active",el.id==="screen-"+screen));
  $("page-title").textContent=titles[screen];
  document.title=titles[screen]+" · DockerVPNGate";
  $("save-settings").hidden=screen!=="settings";
  $("sync-status").hidden=screen!=="system";
  if(!$("scrim").hidden)setMenu(false);
  renderNavigation();
  window.scrollTo(0,0);
  $("page-title").focus({preventScroll:true});
  const onError=e=>showToast(e.message,true);
  if(screen==="system") { renderSystem(); loadTraffic(); }
  if(screen==="logs")loadLogs().catch(onError);
  if(screen==="nodes")loadAllNodes().catch(onError);
  if(screen==="proxy") {
    if(changed) {
      $("node-body").innerHTML='<tr><td class="empty" colspan="8">正在加载节点…</td></tr>';
      $("proxy-pages").hidden=true;
      $("node-filter-summary").textContent="";
    }
    fillProxyForm();
    loadNodes().catch(error=>{
      if(slot===currentSlot && changed)$("node-body").innerHTML='<tr><td class="empty" colspan="8">节点加载失败，请刷新重试</td></tr>';
      onError(error);
    });
  }
  if(screen==="settings") {
    fillSettings();
    loadSettingsSecrets().catch(onError);
  }
}

async function saveSlot() {
  const button=$("save-slot");
  const slot=currentSlot;
  const payload={
    slot,
    preferred_country:$("preferred-country").value,
    routing_ip_type:$("routing-ip-type").value,
    switch_mode:document.querySelector('[name="switch-mode"]:checked')?.value||"auto",
    enabled:$("slot-enabled").checked
  };
  button.disabled=true;
  try {
    await api("slots/update",{method:"POST",body:JSON.stringify(payload)});
    if(slot===currentSlot)proxyFormDirty=false;
    showToast(`代理 ${slot} 配置已保存，调度器正在应用`);
    await loadDashboard();
    if(currentScreen==="proxy" && slot===currentSlot)await loadNodes();
  } catch(e) { showToast(e.message,true); }
  finally { button.disabled=false; }
}
async function connectNode(button) {
  const slot=currentSlot;
  const label=button.textContent;
  button.disabled=true;
  button.textContent="连接中…";
  try {
    await api("slots/connect",{method:"POST",body:JSON.stringify({slot,node_id:button.dataset.connect})});
    await loadDashboard();
    if(currentScreen==="proxy" && currentSlot===slot)await loadNodes();
    showToast(`代理 ${slot} 连接成功`);
  } catch(e) { showToast(e.message,true); }
  finally {
    button.disabled=false;
    button.textContent=label;
  }
}
async function testNode(nodeId) {
  const epoch=++singleNodeTestEpoch;
  try {
    showToast("正在检测节点，新的检测请求会自动取代旧请求...");
    await api("nodes/test",{method:"POST",body:JSON.stringify({node_id:nodeId})});
    if(epoch!==singleNodeTestEpoch)return;
    if(currentScreen==="nodes")await loadAllNodes(); else await loadNodes();
    showToast("节点检测完成");
  } catch(e) {
    if(epoch===singleNodeTestEpoch)showToast(e.message,true);
  }
}
async function runNodeMaintenance(button, path, successMessage, busyMessage) {
  const label=button.querySelector("span"), original=label.textContent;
  const epoch=nodeUpdateEpoch;
  maintenancePolls++;
  button.disabled=true;
  label.textContent=busyMessage;
  try {
    const result=await api(path,{method:"POST",body:"{}"}); showToast(result.message||"节点任务已启动");
    if(result.discarded)return;
    await sleep(2000);
    let finished=false;
    for(let attempt=0;attempt<1800;attempt++) {
      if(epoch!==nodeUpdateEpoch)return;
      const latest=await loadDashboard(true,{heartbeat:true,maintenance:true});
      if(epoch!==nodeUpdateEpoch)return;
      if(latest && !latest.maintenance_running) {
        if(latest.maintenance_error)throw new Error(latest.maintenance_error);
        finished=true;
        break;
      }
      await sleep(3000);
    }
    if(!finished) throw new Error("节点检测仍在后台运行，请稍后查看进度");
    if(currentScreen==="proxy")await loadNodes();
    showToast(successMessage);
  } catch(error) { showToast(error.message,true); }
  finally { maintenancePolls--; button.disabled=false; label.textContent=original; }
}
function updateNodeRepository(button) { nodeUpdateEpoch+=1; return runNodeMaintenance(button,"nodes/refresh","节点缓存池已更新并完成检测","正在更新…"); }
function testCachedNodes(button) { return runNodeMaintenance(button,"nodes/test-cache","缓存池连接测试完成","正在测试…"); }
function poolSettings(config) {
  return {
    node_pool_mode:config?.node_pool_mode==="global"?"global":"region",
    region_node_limit:Number(config?.region_node_limit)||10,
    global_node_limit:Number(config?.global_node_limit)||200
  };
}
function selectedPoolMode() { return $("pool-mode-global").checked?"global":"region"; }
function updatePoolFields() {
  for(const mode of ["region","global"]) {
    const input=$(mode+"-node-limit");
    input.disabled=selectedPoolMode()!==mode;
    input.closest(".field").hidden=input.disabled;
  }
}
function poolFormValues() {
  const values=poolSettings(dashboard);
  values.node_pool_mode=selectedPoolMode();
  for(const mode of ["region","global"]) {
    const input=$(mode+"-node-limit"), value=input.valueAsNumber;
    // A disabled field may still contain an unfinished draft. Keep its saved value.
    if(Number.isInteger(value) && value>=Number(input.min) && value<=Number(input.max)) {
      values[mode+"_node_limit"]=value;
    } else if(!input.disabled) {
      throw new Error(`请输入 ${input.min} 至 ${input.max} 之间的整数`);
    }
  }
  return values;
}
function renderPoolSettings(config,fill) {
  const saved=poolSettings(config);
  if(fill) {
    $("pool-mode-"+saved.node_pool_mode).checked=true;
    $("region-node-limit").value=saved.region_node_limit;
    $("global-node-limit").value=saved.global_node_limit;
    updatePoolFields();
  }
  $("pool-unsaved").hidden=selectedPoolMode()===saved.node_pool_mode &&
    $("region-node-limit").valueAsNumber===saved.region_node_limit &&
    $("global-node-limit").valueAsNumber===saved.global_node_limit;
  const count=config?.node_cache_count??config?.node_count??0;
  const global=saved.node_pool_mode==="global";
  const mode=global?"当前按总数保留":"当前按地区保留";
  const detail=global
    ? `可用 ${config?.available_node_count??"–"} 个，目标 ${saved.global_node_limit} 个`
    : `每地区 ${saved.region_node_limit} 个`;
  const status=`${mode} · 已缓存 ${count} 个`;
  if($("pool-saved-mode").textContent!==status)$("pool-saved-mode").textContent=status;
  if($("pool-saved-count").textContent!==detail)$("pool-saved-count").textContent=detail;
}
function fillSettings() {
  if(!dashboard)return;
  const fill=!settingsDirty && !isSettingsFormActive();
  renderPoolSettings(dashboard,fill);
  if(!fill)return;
  $("admin-username").value=dashboard.username||"";
  $("secret-path").value=dashboard.secret_path||"";
  $("proxy-username").value=dashboard.proxy_username||"";
  $("node-test-workers").value=dashboard.node_test_workers??8;
  $("max-scan-rows").value=dashboard.max_scan_rows??300;
  $("node-auto-retest-seconds").value=dashboard.node_auto_retest_seconds_per_node??10;
  settingsSavedUsername=dashboard.username||settingsSavedUsername;
  settingsSavedSecretPath=dashboard.secret_path||settingsSavedSecretPath;
}
async function loadSettingsSecrets(force=false) {
  const request=++settingsRequest, edit=settingsEdit;
  const data=await api("settings");
  if(request!==settingsRequest || currentScreen!=="settings")return;
  settingsSavedUsername=data.username||"";
  settingsSavedSecretPath=data.secret_path||"";
  if(dashboard) {
    dashboard.username=data.username||"";
    dashboard.secret_path=data.secret_path||"";
    dashboard.proxy_username=data.proxy_username||"";
    dashboard.node_cache_size=data.node_cache_size||0;
    Object.assign(dashboard,poolSettings(data));
    dashboard.node_cache_count=data.node_cache_count??dashboard.node_count??0;
    dashboard.available_node_count=data.available_node_count??dashboard.available_node_count;
    dashboard.node_test_workers=data.node_test_workers??8;
    dashboard.max_scan_rows=data.max_scan_rows??300;
    dashboard.node_auto_retest_seconds_per_node=data.node_auto_retest_seconds_per_node??10;
  }
  const fill=edit===settingsEdit && (force || (!settingsDirty && !isSettingsFormActive()));
  renderPoolSettings(dashboard,fill);
  if(!fill)return;
  $("current-admin-password").value="";
  $("admin-password").value="";
  $("admin-password-confirm").value="";
  $("admin-username").value=data.username||"";
  $("secret-path").value=data.secret_path||"";
  $("proxy-username").value=data.proxy_username||"";
  $("proxy-password").value=data.proxy_password||"";
  $("node-test-workers").value=data.node_test_workers??8;
  $("max-scan-rows").value=data.max_scan_rows??300;
  $("node-auto-retest-seconds").value=data.node_auto_retest_seconds_per_node??10;
  settingsDirty=false;
}
function toggleSecretInput(id) {
  const input=$(id);
  input.type=input.type==="password"?"text":"password";
  const button=document.querySelector('[data-toggle-secret="'+id+'"]');
  const visible=input.type==="text";
  button.title=(visible?"隐藏":"显示")+input.labels[0].textContent;
  button.setAttribute("aria-label",button.title);
  button.innerHTML=icon(visible?"hide":"eye");
}
async function copyInputValue(id) {
  const value=$(id).value;
  if(!value) { showToast("没有可复制的内容", true); return; }
  try {
    await navigator.clipboard.writeText(value);
    showToast("已复制到剪贴板");
  } catch (_) {
    $(id).focus();
    $(id).select();
    if(document.execCommand("copy"))showToast("已复制到剪贴板");
    else showToast("已选中内容，请手动复制",true);
  }
}
async function saveSettings() {
  try {
    const edit=settingsEdit, policy=poolFormValues(), previous=poolSettings(dashboard);
    const policyChanged=policy.node_pool_mode!==previous.node_pool_mode ||
      (policy.node_pool_mode==="global" ? policy.global_node_limit!==previous.global_node_limit :
        policy.region_node_limit!==previous.region_node_limit);
    const newPassword=$("admin-password").value;
    const newPasswordConfirm=$("admin-password-confirm").value;
    const savedUsername=settingsSavedUsername || dashboard?.username || $("admin-username").value.trim();
    const savedSecretPath=settingsSavedSecretPath || dashboard?.secret_path || $("secret-path").value.trim();
    if(newPassword || newPasswordConfirm) {
      if(!newPassword) throw new Error("请先填写新密码");
      if(newPassword!==newPasswordConfirm) throw new Error("两次输入的新密码不一致");
    }
    const adminChanged=($("admin-username").value.trim() !== savedUsername) || !!newPassword || ($("secret-path").value.trim() !== savedSecretPath);
    if(adminChanged && !$("current-admin-password").value) throw new Error("修改用户信息前，请输入原密码");
    settingsRequest++;
    const data=await api("settings",{
      method:"POST",
      body:JSON.stringify({
        current_username:savedUsername,
        current_password:$("current-admin-password").value,
        username:$("admin-username").value,
        password:newPassword,
        password_confirm:newPasswordConfirm,
        secret_path:$("secret-path").value,
        proxy_username:$("proxy-username").value,
        proxy_password:$("proxy-password").value,
        ...policy,
        node_test_workers:Number($("node-test-workers").value),
        max_scan_rows:Number($("max-scan-rows").value),
        node_auto_retest_seconds_per_node:Number($("node-auto-retest-seconds").value)
      })
    });
    if(data.reauth_required){
      location.href=`/${data.secret_path}/`;
    }else{
      settingsDirty=edit!==settingsEdit;
      showToast(settingsDirty?"已保存提交时的设置，后续修改尚未保存":policyChanged?
        "设置已保存，后台将调整现有缓存。如需补充节点，请点击“更新节点”。":
        "设置已保存，检测参数将在下一批任务或调度周期生效");
      await loadDashboard();
      if(currentScreen==="settings")await loadSettingsSecrets(!settingsDirty);
    }
  } catch(e){showToast(e.message,true);}
}

function logLevelText(level) { return ({INFO:"信息",WARNING:"警告",ERROR:"错误"})[level]||level||"信息"; }
let logEpoch=0, logLoading=false, logValidator=null;
async function loadLogs(quiet=false) {
  if(quiet && logLoading)return;
  const epoch=++logEpoch;
  logLoading=true;
  const params=new URLSearchParams({limit:"1000"});
  const level=$("log-level").value, search=$("log-search").value.trim();
  if(level)params.set("level",level); if(search)params.set("search",search);
  try {
    const path=`logs?${params}`;
    const validator={path,etag:logValidator?.path===path?logValidator.etag:""};
    const data=await api(path,{},validator);
    if(epoch!==logEpoch || !data)return;
    logValidator=validator;
    const entries=data.logs||[];
    const list=$("log-list");
    const follow=!quiet || list.scrollHeight-list.clientHeight-list.scrollTop<24;
    const previousTop=list.scrollTop;
    $("log-count").textContent=`${entries.length} 条日志`;
    $("log-list").innerHTML=entries.length?entries.map(entry=>`<article class="log-entry level-${esc(String(entry.level||"info").toLowerCase())}"><time>${esc(entry.timestamp||"-")}</time><span class="log-level">${esc(logLevelText(entry.level))}</span><strong>${esc(entry.module||"System")}</strong><span class="log-thread">${esc(entry.thread||"")}</span><p>${esc(entry.message||"")}</p></article>`).join(""):'<div class="empty">没有符合条件的日志</div>';
    list.scrollTop=follow?list.scrollHeight:previousTop;
  } catch(error) { if(!quiet)throw error; }
  finally { if(epoch===logEpoch)logLoading=false; }
}

// ===== Custom dropdown widget (keeps native select values/events) =====
let customSelectSerial = 0;
const CUSTOM_SELECT_LABELS = {
  "all-node-country":"节点地区筛选",
  "all-node-type":"节点 IP 类型筛选",
  "all-node-status":"节点状态筛选",
  "node-status":"代理节点状态筛选",
  "log-level":"日志级别筛选"
};
function countryCountMap() {
  const map = {};
  (nodes||[]).forEach(node=>{
    const country=nodeCountryValue(node);
    if(country)map[country]=(map[country]||0)+1;
  });
  return map;
}
function countryOptionMarkup(country,fallbackCounts={},preferFallback=false) {
  const fallback=fallbackCounts[country.value]??0;
  const count=Math.max(0,Math.trunc(Number(preferFallback?fallback:(country.count??fallback))||0));
  return `<option value="${esc(country.value)}" data-count="${count}">${esc(country.label)}</option>`;
}
function selectParts(select) {
  return {wrap:select.closest(".select"),trigger:select._customTrigger,menu:select._customMenu};
}
function enabledOptionIndexes(select) {
  return Array.from(select.options).map((option,index)=>option.disabled?-1:index).filter(index=>index>=0);
}
function buildSelectMenu(select) {
  const {menu}=selectParts(select);
  if(!menu)return;
  const fragment=document.createDocumentFragment();
  Array.from(select.options).forEach((option,index)=>{
    const item=document.createElement("button");
    item.type="button";
    item.tabIndex=-1;
    item.id=`${menu.id}-option-${index}`;
    item.className="select-option";
    item.dataset.index=String(index);
    item.dataset.value=option.value;
    item.setAttribute("role","option");
    item.setAttribute("aria-selected",index===select.selectedIndex?"true":"false");
    item.disabled=option.disabled;
    const label=document.createElement("span");
    label.className="opt-label";
    label.textContent=option.textContent;
    item.appendChild(label);
    if(option.hasAttribute("data-count")) {
      const count=document.createElement("span");
      count.className="opt-count";
      count.textContent=`(${Math.max(0,Math.trunc(Number(option.dataset.count)||0))})`;
      item.appendChild(count);
    }
    item.addEventListener("mousedown",event=>event.preventDefault());
    item.addEventListener("mouseenter",()=>setActiveOption(select,index,false));
    item.addEventListener("click",event=>{
      event.stopPropagation();
      chooseSelectOption(select,index);
    });
    fragment.appendChild(item);
  });
  menu.replaceChildren(fragment);
}
function syncTrigger(select) {
  const {trigger,menu}=selectParts(select);
  if(!trigger||!menu)return;
  const option=select.options[select.selectedIndex];
  const value=trigger.querySelector(".select-value");
  value.textContent=option?.textContent||"";
  value.classList.toggle("placeholder",!option);
  trigger.disabled=select.disabled;
  menu.querySelectorAll(".select-option").forEach((item,index)=>{
    const selected=index===select.selectedIndex;
    item.classList.toggle("selected",selected);
    item.setAttribute("aria-selected",selected?"true":"false");
  });
}
function setActiveOption(select,index,ensureVisible=true) {
  const {trigger,menu}=selectParts(select);
  if(!trigger||!menu||!select.options[index]||select.options[index].disabled)return;
  select._activeOptionIndex=index;
  const items=Array.from(menu.querySelectorAll(".select-option"));
  items.forEach((item,itemIndex)=>item.classList.toggle("active",itemIndex===index));
  const active=items[index];
  if(active) {
    trigger.setAttribute("aria-activedescendant",active.id);
    if(ensureVisible)active.scrollIntoView({block:"nearest"});
  }
}
function moveActiveOption(select,direction) {
  const indexes=enabledOptionIndexes(select);
  if(!indexes.length)return;
  const current=indexes.indexOf(select._activeOptionIndex);
  const next=current<0 ? (direction>0?0:indexes.length-1) : (current+direction+indexes.length)%indexes.length;
  setActiveOption(select,indexes[next]);
}
function typeaheadActiveOption(select,key) {
  clearTimeout(select._typeaheadTimer);
  let query=`${select._typeaheadQuery||""}${key}`.toLocaleLowerCase();
  const indexes=enabledOptionIndexes(select);
  const current=Math.max(-1,indexes.indexOf(select._activeOptionIndex));
  const ordered=indexes.slice(current+1).concat(indexes.slice(0,current+1));
  const findMatch=value=>ordered.find(index=>String(select.options[index].textContent||"").trim().toLocaleLowerCase().startsWith(value));
  let match=findMatch(query);
  if(match===undefined&&query.length>1) {
    query=key.toLocaleLowerCase();
    match=findMatch(query);
  }
  select._typeaheadQuery=query;
  select._typeaheadTimer=setTimeout(()=>{select._typeaheadQuery="";},650);
  if(match===undefined)return false;
  if(!select.closest(".select")?.classList.contains("open"))openSelect(select);
  setActiveOption(select,match);
  return true;
}
function chooseSelectOption(select,index) {
  const option=select.options[index];
  if(!option||option.disabled)return;
  const changed=select.selectedIndex!==index;
  select.selectedIndex=index;
  if(changed) {
    select.dispatchEvent(new Event("input",{bubbles:true}));
    select.dispatchEvent(new Event("change",{bubbles:true}));
  }
  syncTrigger(select);
  closeSelect(select);
}
function positionMenu(select) {
  const {wrap,trigger,menu}=selectParts(select);
  if(!wrap||!trigger||!menu)return;
  const rect=trigger.getBoundingClientRect();
  const gap=6, viewportPadding=8;
  const viewportWidth=document.documentElement.clientWidth||window.innerWidth;
  const viewportHeight=document.documentElement.clientHeight||window.innerHeight;
  const width=Math.min(rect.width,Math.max(0,viewportWidth-viewportPadding*2));
  const left=Math.min(Math.max(viewportPadding,rect.left),Math.max(viewportPadding,viewportWidth-viewportPadding-width));
  menu.style.width=`${Math.round(width)}px`;
  menu.style.maxHeight="280px";
  const naturalHeight=Math.min(menu.scrollHeight+2,280);
  const spaceBelow=Math.max(0,viewportHeight-rect.bottom-gap-viewportPadding);
  const spaceAbove=Math.max(0,rect.top-gap-viewportPadding);
  const openAbove=spaceBelow<naturalHeight && spaceAbove>spaceBelow;
  const available=openAbove?spaceAbove:spaceBelow;
  const maxHeight=Math.max(1,Math.min(280,available));
  const menuHeight=Math.min(naturalHeight,maxHeight);
  const top=openAbove ? Math.max(viewportPadding,rect.top-gap-menuHeight) : Math.min(rect.bottom+gap,viewportHeight-viewportPadding-menuHeight);
  menu.style.left=`${Math.round(left)}px`;
  menu.style.top=`${Math.round(Math.max(viewportPadding,top))}px`;
  menu.style.maxHeight=`${Math.round(maxHeight)}px`;
  wrap.classList.toggle("open-up",openAbove);
  menu.classList.toggle("open-up",openAbove);
}
function closeSelect(select) {
  const {wrap,trigger,menu}=selectParts(select);
  if(!wrap)return;
  wrap.classList.remove("open");
  menu?.classList.remove("open");
  trigger?.setAttribute("aria-expanded","false");
  trigger?.removeAttribute("aria-activedescendant");
  select._activeOptionIndex=-1;
  clearTimeout(select._typeaheadTimer);
  select._typeaheadQuery="";
}
function closeAllSelects(except=null) {
  document.querySelectorAll(".select.open select").forEach(select=>{
    if(select!==except)closeSelect(select);
  });
}
function openSelect(select) {
  const {wrap,trigger,menu}=selectParts(select);
  if(!wrap||!trigger||!menu||select.disabled)return;
  closeAllSelects(select);
  buildSelectMenu(select);
  syncTrigger(select);
  positionMenu(select);
  wrap.classList.add("open");
  menu.classList.add("open");
  trigger.setAttribute("aria-expanded","true");
  const indexes=enabledOptionIndexes(select);
  const active=select.options[select.selectedIndex]?.disabled ? indexes[0] : select.selectedIndex;
  if(active>=0)setActiveOption(select,active);
}
function enhanceSelect(select) {
  if(select.dataset.custom==="1")return;
  select.dataset.custom="1";
  select.classList.add("is-custom");
  select.tabIndex=-1;
  select.setAttribute("aria-hidden","true");
  const wrap=document.createElement("div");
  wrap.className="select";
  if(select.style.width)wrap.style.width=select.style.width;
  select.parentNode.insertBefore(wrap,select);
  wrap.appendChild(select);
  const serial=++customSelectSerial;
  const trigger=document.createElement("button");
  trigger.type="button";
  trigger.id=select.id?`${select.id}-trigger`:`custom-select-${serial}-trigger`;
  trigger.className="select-trigger";
  trigger.dataset.selectId=select.id||"";
  trigger.setAttribute("role","combobox");
  trigger.setAttribute("aria-label",select.getAttribute("aria-label")||select.closest(".field")?.querySelector("label")?.textContent.trim()||CUSTOM_SELECT_LABELS[select.id]||"选择选项");
  trigger.setAttribute("aria-haspopup","listbox");
  trigger.setAttribute("aria-expanded","false");
  const value=document.createElement("span");
  value.className="select-value";
  const arrow=document.createElement("span");
  arrow.className="select-arrow";
  arrow.setAttribute("aria-hidden","true");
  trigger.append(value,arrow);
  wrap.appendChild(trigger);
  const label=select.labels[0];
  if(label)label.htmlFor=trigger.id;
  const menu=document.createElement("div");
  menu.id=select.id?`${select.id}-menu`:`custom-select-${serial}-menu`;
  menu.className="select-menu";
  menu.setAttribute("role","listbox");
  menu.setAttribute("aria-labelledby",trigger.id);
  trigger.setAttribute("aria-controls",menu.id);
  document.body.appendChild(menu);
  select._customTrigger=trigger;
  select._customMenu=menu;
  select._activeOptionIndex=-1;
  buildSelectMenu(select);
  syncTrigger(select);
  trigger.addEventListener("click",event=>{
    event.stopPropagation();
    wrap.classList.contains("open")?closeSelect(select):openSelect(select);
  });
  trigger.addEventListener("keydown",event=>{
    if(event.key==="ArrowDown"||event.key==="ArrowUp") {
      event.preventDefault();
      if(!wrap.classList.contains("open"))openSelect(select);
      else moveActiveOption(select,event.key==="ArrowDown"?1:-1);
    } else if(event.key==="Home"||event.key==="End") {
      if(!wrap.classList.contains("open"))return;
      event.preventDefault();
      const indexes=enabledOptionIndexes(select);
      if(indexes.length)setActiveOption(select,event.key==="Home"?indexes[0]:indexes[indexes.length-1]);
    } else if(event.key==="Enter"||event.key===" ") {
      event.preventDefault();
      if(wrap.classList.contains("open"))chooseSelectOption(select,select._activeOptionIndex);
      else openSelect(select);
    } else if(event.key==="Escape") {
      if(wrap.classList.contains("open"))event.preventDefault();
      closeSelect(select);
    } else if(event.key==="Tab") {
      closeSelect(select);
    } else if(event.key.length===1&&!event.ctrlKey&&!event.metaKey&&!event.altKey) {
      if(typeaheadActiveOption(select,event.key))event.preventDefault();
    }
  });
  select.addEventListener("change",()=>syncTrigger(select));
}
function refreshSelect(select) {
  const {wrap,menu}=selectParts(select);
  if(!wrap){enhanceSelect(select);return;}
  const activeValue=menu?.querySelector(".select-option.active")?.dataset.value;
  buildSelectMenu(select);
  syncTrigger(select);
  if(wrap.classList.contains("open")) {
    positionMenu(select);
    const preserved=activeValue===undefined?-1:Array.from(select.options).findIndex(option=>option.value===activeValue&&!option.disabled);
    const active=preserved>=0?preserved:(select.options[select.selectedIndex]?.disabled?enabledOptionIndexes(select)[0]:select.selectedIndex);
    if(active>=0)setActiveOption(select,active);
  }
}
function enhanceAllSelects() {
  document.querySelectorAll("select.input").forEach(enhanceSelect);
}
document.addEventListener("click",event=>{
  if(!event.target.closest?.(".select-menu"))closeAllSelects();
});
document.addEventListener("focusin",event=>{
  document.querySelectorAll(".select.open select").forEach(select=>{
    const {trigger,menu}=selectParts(select);
    if(event.target!==trigger&&!menu?.contains(event.target))closeSelect(select);
  });
});
window.addEventListener("scroll",event=>{
  if(event.target?.closest?.(".select-menu"))return;
  closeAllSelects();
},true);
window.addEventListener("resize",()=>closeAllSelects());

document.querySelectorAll("[data-screen]").forEach(button=>button.onclick=()=>showScreen(button.dataset.screen));
$("reload").onclick=async()=>{
  const reloadSettings=currentScreen==="settings" && settingsDirty;
  const edit=settingsEdit;
  if(reloadSettings && !window.confirm("重新载入已保存的设置？未保存的修改会丢失。"))return;
  const button=$("reload");
  button.disabled=true;
  try {
    await loadDashboard();
    if(currentScreen==="nodes")await loadAllNodes();
    if(currentScreen==="proxy")await loadNodes();
    if(currentScreen==="logs")await loadLogs();
    if(currentScreen==="settings")await loadSettingsSecrets(reloadSettings && edit===settingsEdit);
  } catch(e) { showToast(e.message,true); }
  finally { button.disabled=false; }
};
$("expand-all").onclick=()=>{
  if(!dashboard)return;
  const expand=$("expand-all").getAttribute("aria-expanded")!=="true";
  dashboard.slots.forEach(slot=>toggleDetails(slot.id,expand));
};
$("all-columns").onchange=event=>{
  const table=$("pool-table");
  resetTableColumns(table);
  table.classList.toggle("compact",!event.target.checked);
};
$("save-slot").onclick=saveSlot; $("node-search").oninput=renderNodes; $("node-status").onchange=renderNodes;
$("all-node-search").oninput=renderAllNodes; $("all-node-country").onchange=renderAllNodes; $("all-node-type").onchange=renderAllNodes; $("all-node-status").onchange=renderAllNodes;
settingsInputIds().forEach(id=>{
  const input=$(id);
  input.addEventListener(input.type==="radio"?"change":"input",()=>{
    settingsDirty=true;
    settingsEdit++;
    if(input.name==="node-pool-mode")updatePoolFields();
    if(input.name==="node-pool-mode" || id==="region-node-limit" || id==="global-node-limit") {
      renderPoolSettings(dashboard,false);
    }
  });
});
document.querySelectorAll("[data-toggle-secret]").forEach(button=>button.onclick=()=>toggleSecretInput(button.dataset.toggleSecret));
document.querySelectorAll("[data-copy-secret]").forEach(button=>button.onclick=()=>copyInputValue(button.dataset.copySecret));
["preferred-country","routing-ip-type","slot-enabled"].forEach(id=>{
  $(id).addEventListener("input",()=>{proxyFormDirty=true;});
  $(id).addEventListener("change",()=>{proxyFormDirty=true;});
});
[$("preferred-country"),$("routing-ip-type")].forEach(input=>input.addEventListener("change",renderNodes));
document.querySelectorAll('[name="switch-mode"]').forEach(input=>input.addEventListener("change",()=>{
  proxyFormDirty=true;
  updateProxyReadonly();
}));
$("refresh-all-nodes").onclick=()=>updateNodeRepository($("refresh-all-nodes"));
$("test-cache-nodes").onclick=()=>testCachedNodes($("test-cache-nodes"));
$("refresh-nodes").onclick=()=>updateNodeRepository($("refresh-nodes"));
$("disconnect-proxy").onclick=async()=>{
  const slot=currentSlot;
  $("disconnect-proxy").disabled=true;
  try {
    await api("slots/disconnect",{method:"POST",body:JSON.stringify({slot})});
    if(slot===currentSlot)$("slot-enabled").checked=false;
    await loadDashboard();
    if(currentScreen==="proxy" && currentSlot===slot)await loadNodes();
    showToast(`代理 ${slot} 已断开并停用`);
  } catch(e) { showToast(e.message,true); }
  finally { $("disconnect-proxy").disabled=false; }
};
$("test-proxy").onclick=async()=>{
  const slot=currentSlot;
  $("test-proxy").disabled=true;
  try {
    const d=await api("slots/test",{method:"POST",body:JSON.stringify({slot})});
    showToast(`代理 ${slot} 出口 ${d.ip}，延迟 ${d.latency_ms} ms`);
    await loadDashboard(true,{heartbeat:true});
  } catch(e) { showToast(e.message,true); }
  finally { $("test-proxy").disabled=false; }
};
$("settings-form").onsubmit=async event=>{
  event.preventDefault();
  $("save-settings").disabled=true;
  try { await saveSettings(); }
  finally { $("save-settings").disabled=false; }
};
$("mobile-menu").onclick=()=>setMenu(true);
$("close-menu").onclick=$("scrim").onclick=()=>setMenu(false);
mobileLayout.addEventListener("change",()=>setMenu(false));
document.addEventListener("keydown",event=>{
  if(event.key==="Escape" && !$("scrim").hidden)setMenu(false);
});
$("reset-traffic").onclick=resetTraffic;
$("log-level").onchange=()=>loadLogs().catch(e=>showToast(e.message,true));
let logSearchTimer=null;
$("log-search").oninput=()=>{
  clearTimeout(logSearchTimer);
  logSearchTimer=setTimeout(()=>loadLogs().catch(e=>showToast(e.message,true)),300);
};
$("logout").onclick=async()=>{try{await api("logout",{method:"POST",body:"{}"});}finally{location.reload();}};
document.querySelectorAll("svg.icon").forEach(item=>item.setAttribute("aria-hidden","true"));
renderWave();
enhanceAllSelects();
initializeResizableTables();
loadDashboard();
setInterval(()=>{
  if(!maintenancePolls && !dashboardRequests)loadDashboard(true,{heartbeat:true});
},5000);
setInterval(()=>loadTraffic(),2000);
setInterval(()=>{
  if(currentScreen==="logs" && $("log-auto-refresh").checked)loadLogs(true);
},3000);
