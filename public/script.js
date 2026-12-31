const LIMITS={yearlyplus:Infinity};
const PLAN_NAMES={yearlyplus:'ADMIN — YEARLY+'};
let state={plan:'yearlyplus',projects:[],files:[],servers:[],domains:[],logs:[],deploys:0,requests:0};
let chartValues=Array.from({length:28},()=>0), monitorTimer=null;

const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
const fmtSize=n=>n<1024?`${n} B`:n<1048576?`${(n/1024).toFixed(1)} KB`:`${(n/1048576).toFixed(2)} MB`;
const limit=()=>state.admin_unlimited?Infinity:(LIMITS[state.plan]??Infinity);
const projectLimitLabel=()=>limit()===Infinity?'Unlimited':String(limit());
const api=async(path,opts={})=>{const o={...opts};o.headers={...(opts.body instanceof FormData?{}:{'Content-Type':'application/json'}),...(opts.headers||{})};const r=await fetch(path,o);let data={};try{data=await r.json()}catch{}if(!r.ok)throw new Error(data.error||data.message||`HTTP ${r.status}`);return data};
function toast(msg){alert(msg)}

async function refresh(){try{state=await api('/api/state');selectedPlan=state.plan;
 const bg=$('globalBgVideo'), img=$('globalBgImage');
 if(img){img.style.backgroundImage=state.background_image?`url("${state.background_image.replace(/"/g,'\\"')}")`:'';}
 if(bg){if(state.background_video&&bg.src!==state.background_video){bg.src=state.background_video;bg.load();} if(state.background_video)bg.play().catch(()=>{});}
 renderAll()}catch(e){console.error(e);$('apiPill').textContent='● API OFFLINE';$('apiPill').classList.remove('green')}}
function renderAll(){
 $('projectCount').textContent=state.projects.length;
 $('runningCount').textContent=state.projects.filter(p=>p.running).length;
 $('storageStat').textContent=fmtSize(state.files.reduce((a,f)=>a+(f.size||0),0));
 $('serverCount').textContent=state.servers.length;
 $('deployCountTop').textContent=state.deploys||0;
 $('settingsLimit').textContent='Unlimited';
 $('currentPlanText').textContent='ADMIN — YEARLY+ — Unlimited projects and hosting';
 if($('backgroundVideoUrl'))$('backgroundVideoUrl').value=state.background_video||'';if($('backgroundImageUrl'))$('backgroundImageUrl').value=state.background_image||'';renderProjects();renderFiles();renderServers();renderDomains();renderLogs();renderRecent();renderDashboardActivity();renderUploadProjects();
}
function renderDashboardActivity(){const e=$('dashboardActivity');if(!e)return;e.innerHTML=(state.logs||[]).slice(0,5).map(l=>`<div class="activity-item">${esc(l.message)}<small>${esc(l.time)}</small></div>`).join('')||'<p class="muted">No recent activity.</p>'}
function renderUploadProjects(){const s=$('uploadProject');if(!s)return;const v=s.value;s.innerHTML='<option value="">Unassigned / global files</option>'+state.projects.map(p=>`<option value="${p.id}">${esc(p.name)}</option>`).join('');s.value=[...s.options].some(o=>o.value===v)?v:''}

async function sendProjectCommand(projectId,inputId,outputId){
 const inp=$(inputId),out=$(outputId),command=(inp?.value||'').trim(); if(!command)return;
 out.style.display='block';out.textContent='Running...';
 try{const d=await api(`/api/projects/${projectId}/commands`,{method:'POST',body:JSON.stringify({command})});out.textContent=d.output||'Done';}
 catch(e){out.textContent=e.message;toast(e.message)}
}



let editorTarget=null;
function showEditor(title,content,target){
 editorTarget=target;$('editorTitle').textContent=title;$('editorText').value=content;$('editorStatus').textContent='';
 $('editorModal').hidden=false;
}
async function openDirectEditor(fileId){
 try{const d=await api(`/api/files/${fileId}/content`);showEditor(d.name,d.content,{kind:'direct',id:fileId});}
 catch(e){toast(e.message)}
}
async function openZipEditor(zipId,path){
 try{const d=await api(`/api/zips/${zipId}/content?path=${encodeURIComponent(path)}`);showEditor(d.name,d.content,{kind:'zip',id:zipId,path});}
 catch(e){toast(e.message)}
}
async function openProjectEditor(p){
 if(p.source_type==='zip'){
   if(!p.source_zip_id||!p.startup_file){toast('Choose ZIP startup file first.');return}
   return openZipEditor(p.source_zip_id,p.startup_file);
 }
 if(!p.entry_file_id){toast('Choose an entry file first.');return}
 return openDirectEditor(p.entry_file_id);
}
async function saveEditor(){
 if(!editorTarget)return;
 const content=$('editorText').value,status=$('editorStatus');status.textContent='Saving...';
 try{
  if(editorTarget.kind==='direct') await api(`/api/files/${editorTarget.id}/content`,{method:'PUT',body:JSON.stringify({content})});
  else await api(`/api/zips/${editorTarget.id}/content`,{method:'PUT',body:JSON.stringify({path:editorTarget.path,content})});
  status.textContent='Saved ✓'; await refresh();
 }catch(e){status.textContent=e.message;toast(e.message)}
}
function renderProjects(){
 const list=$('projectList'),q=($('projectSearch').value||'').toLowerCase();list.innerHTML='';
 const ps=state.projects.filter(p=>p.name.toLowerCase().includes(q));
 if(!ps.length){list.innerHTML='<div class="glass project-card muted">No projects found. Create your first project.</div>';return}
 ps.forEach(p=>{
  const t=$('projectTemplate').content.cloneNode(true);
  t.querySelector('.runtime').textContent=p.runtime||'Python';
  t.querySelector('.name').textContent=p.name;
  t.querySelector('.meta').textContent='Created '+p.created;
  const entry=p.source_type==='zip' ? (p.startup_file||'No startup file selected') : (state.files.find(f=>f.id===p.entry_file_id)?.name||'No Python entry file selected');
  t.querySelector('.entry').textContent=entry;
  const st=t.querySelector('.project-status');st.textContent=p.running?'● RUNNING':'● STOPPED';st.classList.toggle('green',!!p.running);
  t.querySelector('.entry-btn').onclick=()=>chooseEntry(p);
  t.querySelector('.editor-btn').onclick=()=>openProjectEditor(p);
  t.querySelector('.logs-btn').onclick=()=>showProjectLogs(p);
  t.querySelector('.deploy').onclick=()=>deployProject(p.id);
  t.querySelector('.start').onclick=()=>projectAction(p.id,'start');
  t.querySelector('.stop').onclick=()=>projectAction(p.id,'stop');
  t.querySelector('.delete').onclick=()=>deleteProject(p.id);
  const cmd=document.createElement('div');
  cmd.innerHTML=`<div class="project-command"><input id="pcmd-${p.id}" placeholder="pip install package-name"><button class="ghost-btn">SEND</button></div><pre id="pcmdout-${p.id}" class="command-output"></pre>`;
  cmd.querySelector('button').onclick=()=>sendProjectCommand(p.id,`pcmd-${p.id}`,`pcmdout-${p.id}`);
  t.querySelector('.project-actions').after(cmd);
  list.append(t);
 });
}
function renderRecent(){const e=$('recentProjects');e.innerHTML=state.projects.slice(-5).reverse().map(p=>`<div class="list-row"><span><b>${esc(p.name)}</b><small class="muted">${esc(p.runtime||'Python')}</small></span><span class="${p.running?'green':'muted'}">${p.running?'● RUNNING':'● STOPPED'}</span></div>`).join('')||'<p class="muted">No projects yet. Create your first project.</p>'}

async function renderFiles(){
 const direct=$('directFileList'), zip=$('zipFileList'); if(!direct||!zip)return;
 const directFiles=state.files.filter(f=>f.kind!=='zip'), zipFiles=state.files.filter(f=>f.kind==='zip');
 direct.innerHTML=directFiles.length?directFiles.map(f=>`<article class="project-card glass"><div class="project-main"><div><h3>📄 ${esc(f.name)}</h3><small class="meta">${fmtSize(f.size)} • ${esc(f.type||'unknown')} • ${esc(f.added)}</small></div><div class="file-actions"><button class="ghost-btn" data-edit-file="${f.id}">✎ Edit</button><a class="ghost-btn" href="/api/files/${f.id}/download">⬇ Download</a><button class="ghost-btn danger" data-file="${f.id}">🗑️ Remove</button></div></div></article>`).join(''):'<div class="glass project-card muted">No direct files uploaded yet.</div>';
 zip.innerHTML=zipFiles.length?zipFiles.map(f=>{
   const tree=(f.extracted_files||[]).map(x=>`<div class="zip-file-row"><span>📄 ${esc(x)}</span><button class="ghost-btn" data-edit-zip="${f.id}" data-zip-path="${esc(x)}">✎ Edit</button></div>`).join('')||'<div class="muted">Not unzipped yet.</div>';
   return `<article class="project-card glass zip-group"><div class="project-main"><div><h3>📦 ${esc(f.name)}</h3><small class="meta">${fmtSize(f.size)} • ZIP source • ${esc(f.added)}</small></div><div class="file-actions"><button class="ghost-btn" data-extract="${f.id}">📦 Unzip</button><a class="ghost-btn" href="/api/files/${f.id}/download">⬇ Download</a><button class="ghost-btn danger" data-file="${f.id}">🗑️ Remove</button></div></div>${f.extracted?`<div class="zip-tree"><b>Inside ${esc(f.name)}</b>${tree}</div>`:''}</article>`;
 }).join(''):'<div class="glass project-card muted">No ZIP projects uploaded yet.</div>';
 const outputList=$('programOutputList');
 if(outputList){
  try{
   const data=await api('/api/project-outputs');
   const outputs=data.outputs||[];
   outputList.innerHTML=outputs.length?outputs.map(o=>`<article class="project-card glass"><div class="project-main"><div><h3>📄 ${esc(o.name)}</h3><small class="meta">${esc(o.project_name)} • ${fmtSize(o.size)} • ${esc(o.modified)}</small><small class="meta">${esc(o.path)}</small></div><div class="file-actions"><a class="ghost-btn" href="/api/project-outputs/${o.project_id}/download?path=${encodeURIComponent(o.path)}">⬇ Download</a><button class="ghost-btn danger" data-delete-output="${o.project_id}" data-output-path="${encodeURIComponent(o.path)}">🗑️ Delete</button></div></div></article>`).join(''):'<div class="glass project-card muted">No generated outputs found yet. Run a project that creates a file, then refresh this page.</div>';
   outputList.querySelectorAll('[data-delete-output]').forEach(b=>b.onclick=async()=>{
    if(!confirm('Delete this generated output file?'))return;
    try{await api('/api/project-outputs/'+b.dataset.deleteOutput,{method:'DELETE',body:JSON.stringify({path:decodeURIComponent(b.dataset.outputPath)})});await refresh();toast('Output deleted.')}catch(e){toast(e.message)}
   });
  }catch(e){outputList.innerHTML=`<div class="glass project-card muted">${esc(e.message||'Could not load program outputs.')}</div>`}
 }
 document.querySelectorAll('[data-file]').forEach(b=>b.onclick=async()=>{if(!confirm('Delete this file?'))return;try{await api('/api/files/'+b.dataset.file,{method:'DELETE'});await refresh()}catch(x){toast(x.message)}});
 document.querySelectorAll('[data-extract]').forEach(b=>b.onclick=async()=>{try{const d=await api('/api/files/'+b.dataset.extract+'/extract',{method:'POST'});toast(`Unzipped ${d.files.length} file(s)`);await refresh()}catch(e){toast(e.message)}});
 document.querySelectorAll('[data-edit-file]').forEach(b=>b.onclick=()=>openDirectEditor(b.dataset.editFile));
 document.querySelectorAll('[data-edit-zip]').forEach(b=>b.onclick=()=>openZipEditor(b.dataset.editZip,b.dataset.zipPath));
}
function renderServers(){const e=$('serverList');e.innerHTML='';if(!state.servers.length){e.innerHTML='<div class="glass project-card muted">No servers added.</div>';return}state.servers.forEach(s=>{const t=$('serverTemplate').content.cloneNode(true);t.querySelector('.name').textContent=s.name;t.querySelector('.meta').textContent=`${s.region} • ${s.created}`;const st=t.querySelector('.server-status');st.textContent=s.running?'● ONLINE':'● STOPPED';st.classList.toggle('green',!!s.running);t.querySelector('.start').onclick=()=>serverAction(s.id,'start');t.querySelector('.stop').onclick=()=>serverAction(s.id,'stop');t.querySelector('.delete').onclick=()=>deleteServer(s.id);e.append(t)})}
function renderDomains(){const e=$('domainList');e.innerHTML=state.domains.length?state.domains.map(d=>`<article class="project-card glass"><div class="project-main"><div><h3>🌐 ${esc(d.name)}</h3><small class="meta">Status: ${esc(d.status)}</small></div><button class="ghost-btn danger" data-domain="${d.id}">🗑️ Remove</button></div></article>`).join(''):'<div class="glass project-card muted">No custom domains added.</div>';e.querySelectorAll('[data-domain]').forEach(b=>b.onclick=async()=>{try{await api('/api/domains/'+b.dataset.domain,{method:'DELETE'});await refresh()}catch(x){toast(x.message)}})}
function renderLogs(){const e=$('activityLog');e.innerHTML=state.logs.map(l=>`<div class="log-row"><time>${esc(l.time)}</time>${esc(l.message)}</div>`).join('')||'<p class="muted">No activity yet.</p>'}

async function createProject(){
  const name=prompt('Project name:');
  if(!name?.trim())return;
  const sourceChoice=prompt('Project source:\n1 = Direct uploaded file\n2 = ZIP project\n\nEnter 1 or 2:','2');
  if(sourceChoice==='2'){
    const zips=state.files.filter(f=>f.kind==='zip');
    if(!zips.length){toast('Upload a ZIP first.');switchView('files');return;}
    const list=zips.map((z,i)=>`${i+1}. ${z.name}${z.extracted?'':' (not unzipped)'}`).join('\n');
    const n=Number(prompt('Choose ZIP number:\n\n'+list));
    const z=zips[n-1]; if(!z)return;
    if(!z.extracted){
      try{await api(`/api/files/${z.id}/extract`,{method:'POST'});await refresh();}catch(e){toast(e.message);return;}
      z=state.files.find(x=>x.id===z.id)||z;
    }
    const files=z.extracted_files||[];
    if(!files.length){toast('ZIP has no files after extraction.');return;}
    const py=files.filter(x=>/\.(py|js)$/i.test(x));
    const options=(py.length?py:files).map((f,i)=>`${i+1}. ${f}`).join('\n');
    const k=Number(prompt(`Select startup file for ${z.name}:\n\n${options}`));
    const startup=(py.length?py:files)[k-1]; if(!startup)return;
    try{
      await api('/api/projects',{method:'POST',body:JSON.stringify({name:name.trim(),runtime:'Python',source_type:'zip',source_zip_id:z.id,startup_file:startup})});
      await refresh();
    }catch(e){toast(e.message)}
  }else{
    const files=state.files.filter(f=>f.kind!=='zip');
    const options=files.filter(f=>/\.(py|js)$/i.test(f.name));
    let entry_file_id=null;
    if(options.length){
      const n=Number(prompt('Optional startup file:\n\n0 = choose later\n'+options.map((f,i)=>`${i+1}. ${f.name}`).join('\n'),'0'));
      if(n>0&&options[n-1])entry_file_id=options[n-1].id;
    }
    try{await api('/api/projects',{method:'POST',body:JSON.stringify({name:name.trim(),runtime:'Python',source_type:'direct',entry_file_id})});await refresh()}catch(e){toast(e.message)}
  }
}
async function projectAction(id,action){
 try{
   const d=await api(`/api/projects/${id}/${action}`,{method:'POST'});
   toast(d.message||'Done');
   await refresh();
   if(action==='start'){
     const p=state.projects.find(x=>x.id===id);
     if(p) await openProjectConsole(p);
   }
 }catch(e){
   // Do not blindly replace the current UI with a failed response.
   // The backend now preserves the project and file on startup errors.
   toast(e.message);
 }
}
async function deployProject(id){try{const d=await api(`/api/projects/${id}/deploy`,{method:'POST'});toast(d.message);await refresh()}catch(e){toast(e.message)}}
async function deleteProject(id){const p=state.projects.find(x=>x.id===id);if(!p||!confirm(`Delete ${p.name}?`))return;try{await api('/api/projects/'+id,{method:'DELETE'});await refresh()}catch(e){toast(e.message)}}
async function chooseEntry(p){
  if(p.source_type==='zip'){
    const z=state.files.find(f=>f.id===p.source_zip_id);
    if(!z){toast('ZIP source not found');return;}
    const files=z.extracted_files||[];
    if(!files.length){toast('Unzip the ZIP first.');switchView('files');return;}
    const opts=(files.filter(x=>/\.(py|js)$/i.test(x)).length?files.filter(x=>/\.(py|js)$/i.test(x)):files);
    const n=Number(prompt(`Choose startup file inside ${z.name}:\n\n`+opts.map((f,i)=>`${i+1}. ${f}`).join('\n')));
    const startup_file=opts[n-1]; if(!startup_file)return;
    try{await api(`/api/projects/${p.id}/entry`,{method:'POST',body:JSON.stringify({startup_file})});await refresh()}catch(e){toast(e.message)}
    return;
  }
  const files=state.files.filter(f=>f.kind!=='zip'&&/\.(py|js)$/i.test(f.name));
  if(!files.length){toast('Upload a startup file first.');switchView('files');return;}
  const n=Number(prompt(`Choose startup file for ${p.name}:\n\n`+files.map((f,i)=>`${i+1}. ${f.name}`).join('\n')));
  const f=files[n-1];if(!f)return;
  try{await api(`/api/projects/${p.id}/entry`,{method:'POST',body:JSON.stringify({file_id:f.id})});await refresh()}catch(e){toast(e.message)}
}
async function showProjectLogs(p){await openProjectConsole(p)}
let liveLogProject=null, liveLogTimer=null;
async function tailProjectLogs(projectId){
  try{
    const d=await api(`/api/projects/${projectId}/logs`);
    const text=d.logs.map(x=>`[${x.time}] ${x.text}`).join('\n')||'Waiting for process output…';
    const embedded=$('projectConsoleOutput'); if(embedded){embedded.textContent=text;embedded.scrollTop=embedded.scrollHeight;}
    const legacy=$('consoleOutput'); if(legacy && document.querySelector('#console.active')){legacy.textContent=text;legacy.scrollTop=legacy.scrollHeight;}
    const p=state.projects.find(x=>x.id===projectId); const title=$('projectConsoleTitle'), status=$('projectConsoleStatus');
    if(title) title.textContent=p?`${p.name} — live stdout / stderr`:'Live stdout / stderr';
    const inputTarget=$('programInputTarget');
    if(inputTarget) inputTarget.textContent=p?`Target: ${p.name}`:'Select a running project from Logs';
    if(status){status.textContent=p&&p.running?'● RUNNING':'● STOPPED';status.classList.toggle('green',!!(p&&p.running));}
  }catch(e){const embedded=$('projectConsoleOutput');if(embedded)embedded.textContent='LOG ERROR: '+e.message;}
}
async function openProjectConsole(p){
  liveLogProject=p.id; await tailProjectLogs(p.id);
  const panel=$('projectConsolePanel'); if(panel) panel.scrollIntoView({behavior:'smooth',block:'start'});
  if(liveLogTimer) clearInterval(liveLogTimer);
  liveLogTimer=setInterval(()=>{if(liveLogProject)tailProjectLogs(liveLogProject)},750);
}
async function sendProgramInput(sendBlankLine=false){
 const value=$('programInputValue').value;
 if(!liveLogProject){toast('Open Logs for a running project first.');return}
 if(!sendBlankLine&&!value.trim()){toast('Enter a response first.');return}
 try{
  const d=await api(`/api/projects/${liveLogProject}/input`,{method:'POST',body:JSON.stringify({input:sendBlankLine?'':value})});
  if(!sendBlankLine)$('programInputValue').value='';
  toast(sendBlankLine?'ENTER sent.':(d.message||'Input sent.'));
  await tailProjectLogs(liveLogProject);
 }catch(e){toast(e.message)}
}
async function uploadFiles(files){if(!files?.length)return;const fd=new FormData();[...files].forEach(f=>fd.append('files',f));const pid=$('uploadProject').value;if(pid)fd.append('project_id',pid);try{await api('/api/files',{method:'POST',body:fd});await refresh();toast(`${files.length} file(s) uploaded to server.`)}catch(e){toast(e.message)}}
async function addServer(){const name=prompt('Server name:');if(!name?.trim())return;const region=prompt('Server region:','Asia / India')||'Unknown';try{await api('/api/servers',{method:'POST',body:JSON.stringify({name:name.trim(),region})});await refresh()}catch(e){toast(e.message)}}
async function serverAction(id,action){try{await api(`/api/servers/${id}/${action}`,{method:'POST'});await refresh()}catch(e){toast(e.message)}}
async function deleteServer(id){if(!confirm('Delete this server?'))return;try{await api('/api/servers/'+id,{method:'DELETE'});await refresh()}catch(e){toast(e.message)}}
async function addDomain(){const name=prompt('Custom domain (example.com):');if(!name?.trim())return;try{await api('/api/domains',{method:'POST',body:JSON.stringify({name:name.trim()})});await refresh()}catch(e){toast(e.message)}}
function consoleWrite(s){const o=$('consoleOutput');o.textContent+=(o.textContent?'\n':'')+s;o.scrollTop=o.scrollHeight}
async function runCommand(cmd){cmd=cmd.trim();if(!cmd)return;consoleWrite('> '+cmd);try{const d=await api('/api/console',{method:'POST',body:JSON.stringify({command:cmd})});if(d.output==='__CLEAR__')$('consoleOutput').textContent='';else consoleWrite(d.output);await refresh()}catch(e){consoleWrite('ERROR: '+e.message)}}
async function checkHealth(){const el=$('apiPill');try{const r=await api('/api/health');el.textContent='● API ONLINE';el.classList.add('green')}catch{el.textContent='● API CHECK FAILED';el.classList.remove('green')}}
async function updateMonitoring(){try{const d=await api('/api/monitor');const mins=Math.floor(d.uptime_seconds/60);$('uptime').textContent=mins+'m';$('requestCount').textContent=d.requests;$('deployCount').textContent=d.deploys;$('cpuStat').textContent=Math.round(d.cpu)+'%';$('cpuBar').style.width=Math.min(100,d.cpu)+'%';const sb=$('storageBar');if(sb){const bytes=state.files.reduce((a,f)=>a+(f.size||0),0);sb.style.width=Math.min(100,Math.max(3,bytes/(100*1024*1024)*100))+'%';}chartValues.push(d.cpu);chartValues.shift();drawChart()}catch(e){console.warn(e)}}
function drawChart(){const c=$('monitorChart');if(!c)return;const rect=c.getBoundingClientRect(),dpr=devicePixelRatio||1,w=Math.max(300,rect.width),h=170;c.width=w*dpr;c.height=h*dpr;const x=c.getContext('2d');x.setTransform(dpr,0,0,dpr,0,0);x.clearRect(0,0,w,h);x.strokeStyle='rgba(255,255,255,.12)';for(let i=1;i<4;i++){const y=h*i/4;x.beginPath();x.moveTo(0,y);x.lineTo(w,y);x.stroke()}x.strokeStyle='#5dffb2';x.lineWidth=2;x.beginPath();chartValues.forEach((v,i)=>{const px=i*w/(chartValues.length-1),py=h-(Math.max(0,Math.min(100,v))/100)*(h-12)-6;i?x.lineTo(px,py):x.moveTo(px,py)});x.stroke()}
function switchView(id){document.querySelectorAll('.view').forEach(v=>v.classList.toggle('active',v.id===id));document.querySelectorAll('.nav-item').forEach(n=>n.classList.toggle('active',n.dataset.view===id));const vt=$('viewTitle'); if(vt) vt.textContent=id[0].toUpperCase()+id.slice(1);document.querySelector('.sidebar').classList.remove('open');window.scrollTo({top:0,behavior:'smooth'});if(id==='monitoring')drawChart()}

document.querySelectorAll('.nav-item').forEach(b=>b.onclick=()=>switchView(b.dataset.view));document.querySelectorAll('[data-view-jump]').forEach(b=>b.onclick=()=>switchView(b.dataset.viewJump));document.querySelectorAll('[data-action="createProject"]').forEach(b=>b.onclick=createProject);document.querySelectorAll('[data-action="addServer"]').forEach(b=>b.onclick=addServer);$('projectSearch').oninput=renderProjects;$('browseFiles').onclick=()=>$('fileInput').click();$('fileInput').onchange=e=>uploadFiles(e.target.files);const dz=$('dropzone');['dragenter','dragover'].forEach(ev=>dz.addEventListener(ev,e=>{e.preventDefault();dz.classList.add('drag')}));['dragleave','drop'].forEach(ev=>dz.addEventListener(ev,e=>{e.preventDefault();dz.classList.remove('drag')}));dz.addEventListener('drop',e=>uploadFiles(e.dataTransfer.files));$('addDomainBtn').onclick=addDomain;$('clearLogs').onclick=async()=>{if(confirm('Clear all logs?')){await api('/api/logs/clear',{method:'POST'});await refresh()}};$('resetDataBtn').onclick=async()=>{if(confirm('Reset all panel data and uploaded files?')){await api('/api/reset',{method:'POST'});await refresh();location.reload()}};$('consoleForm').onsubmit=e=>{e.preventDefault();const i=$('consoleCommand');runCommand(i.value);i.value=''};const pif=$('programInputForm');if(pif)pif.onsubmit=e=>{e.preventDefault();sendProgramInput(false)};const pie=$('programInputEnter');if(pie)pie.onclick=()=>sendProgramInput(true);document.querySelectorAll('.command-chips button').forEach(b=>b.onclick=()=>runCommand(b.textContent));$('menuBtn').onclick=()=>document.querySelector('.sidebar').classList.toggle('open');
consoleWrite('A4X CLOUD server console ready. Type help for commands.');refresh().then(checkHealth).then(updateMonitoring);monitorTimer=setInterval(updateMonitoring,5000);window.addEventListener('resize',drawChart);


document.addEventListener('DOMContentLoaded',()=>{
 const b=$('mainCommandSend'),inp=$('mainCommandInput'),out=$('mainCommandOutput');
 if(b)b.onclick=async()=>{
  const command=(inp.value||'').trim();if(!command)return;
  out.style.display='block';out.textContent='Running...';
  try{const d=await api('/api/commands',{method:'POST',body:JSON.stringify({command})});out.textContent=d.output||'Done';}
  catch(e){out.textContent=e.message;toast(e.message)}
 };
 if(inp)inp.addEventListener('keydown',e=>{if(e.key==='Enter')b?.click()});
});

document.addEventListener('DOMContentLoaded',()=>{
 const close=$('editorClose'),save=$('editorSave'),modal=$('editorModal');
 if(close)close.onclick=()=>modal.hidden=true;
 if(save)save.onclick=saveEditor;
 const mediaSave=$('saveMediaBtn');
 if(mediaSave) mediaSave.onclick=async()=>{
   try{
    const d=await api('/api/settings/media',{method:'POST',body:JSON.stringify({background_video:$('backgroundVideoUrl').value.trim(),background_image:$('backgroundImageUrl').value.trim()})});
    state.background_video=d.background_video;state.background_image=d.background_image;toast('Global background saved');await refresh();
   }catch(e){toast(e.message)}
 };
});
