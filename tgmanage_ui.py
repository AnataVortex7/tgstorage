"""tgmanage_ui.py — "Manage Center" front-end for groups & channels (injected into tgui.UI_PAGE as a second <script>).

Replaces the old tiny Manage tab (drawManage) and the New Group/Channel dialog (newGroupOrChannel).
Lazy by design: only the OPEN section is built, members/requests/log are loaded 50 rows at a time ("Load more"),
nothing is kept after a section is closed, and the job poller stops as soon as its box leaves the page.
"""

MANAGE_JS = r'''
(function(){
/* ───────── styles (scoped .mg-*) ───────── */
const st=document.createElement('style');st.textContent=`
.mg-sum{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;padding:8px 14px}
.mg-sum div{background:var(--hov);border-radius:10px;padding:7px 4px;text-align:center;cursor:pointer}.mg-sum b{display:block;font-size:16px}.mg-sum small{color:var(--mut);font-size:11px}
.mg-sec{border-top:1px solid var(--bd)}.mg-sh{display:flex;align-items:center;gap:10px;padding:12px 18px;cursor:pointer;font-weight:600}.mg-sh:hover{background:var(--hov)}.mg-sh span.c{margin-left:auto;color:var(--mut);transition:transform .15s}.mg-sec.on .mg-sh span.c{transform:rotate(90deg)}
.mg-sb{padding:4px 18px 14px;display:flex;flex-direction:column;gap:9px}.mg-sb input[type=text],.mg-sb input:not([type]),.mg-sb input[type=number],.mg-sb select,.mg-sb textarea{width:100%;border:1px solid var(--bd);border-radius:9px;padding:8px 10px;background:var(--bg);outline:none}
.mg-sb input:focus,.mg-sb select:focus,.mg-sb textarea:focus{border-color:var(--acc)}
.mg-sw{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:3px 0}.mg-sw .t{flex:1}.mg-sw small{display:block;color:var(--mut);font-size:12px;line-height:1.3}.mg-sw input{width:18px;height:18px;accent-color:var(--acc);flex:none}
.mg-btn{color:var(--acc);font-weight:600;padding:6px 12px;border-radius:8px;background:var(--hov);text-align:left}.mg-btn.red{color:#ef4444}.mg-btn.p{background:var(--acc);color:#fff}.mg-btn:disabled{opacity:.5}
.mg-chips{display:flex;gap:6px;flex-wrap:wrap}.mg-chips button{padding:4px 10px;border-radius:14px;background:var(--hov);font-size:12.5px;color:var(--mut);font-weight:600}.mg-chips button.on{background:var(--acc);color:#fff}
.mg-row{display:flex;gap:10px;align-items:center;padding:6px 2px;border-radius:10px}.mg-row .rm{flex:1;min-width:0}.mg-row .rm b{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.mg-row .rm small{color:var(--mut);display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mg-row input[type=checkbox]{width:18px;height:18px;accent-color:var(--acc)}
.mg-card{background:var(--hov);border-radius:10px;padding:9px 12px;display:flex;flex-direction:column;gap:5px}.mg-card .l{color:var(--acc);font-weight:600;font-size:12.5px;word-break:break-all;cursor:pointer}.mg-card small{color:var(--mut)}
.mg-bar{height:6px;background:var(--bd);border-radius:4px;overflow:hidden}.mg-bar i{display:block;height:100%;background:var(--acc);transition:width .4s}
.mg-hint{color:var(--mut);font-size:12.5px;line-height:1.4}.mg-ok{color:#10b981}.mg-bad{color:#ef4444}
.mg-perm{display:flex;flex-direction:column;gap:2px}.mg-perm .sub{padding-left:18px}
.mg-two{display:flex;gap:8px}.mg-two>*{flex:1}
`;document.head.append(st);

/* ───────── small helpers ───────── */
const mget=(p,q)=>api('/app/api/mg/'+p+'?'+Q(Object.assign({acc:S.acc},q||{})));
const mpost=(p,b)=>api('/app/api/mg/'+p,A(b));
const dur=s=>s>=3600?Math.floor(s/3600)+' h '+Math.floor(s%3600/60)+' min':s>=60?Math.floor(s/60)+' min '+(s%60)+' s':s+' s';
const dt=ts=>ts?new Date(ts*1e3).toLocaleString([],{day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit'}):'';
function fail(e){if(e&&e.message==='Cancelled')return;const r=e&&e.data&&e.data.retry_after;if(r)toast('⏳ Telegram flood limit — wait '+dur(r)+' then try again',6000);else toast((e&&e.message)||'Error',4500)}
const kids=(el,...c)=>{el.replaceChildren();for(const x of c.flat(9)){if(x==null||x===false)continue;el.append(x.nodeType?x:document.createTextNode(String(x)))}return el};
function sw(label,val,fn,hint,disabled){const i=h('input',{type:'checkbox'});i.checked=!!val;i.disabled=!!disabled;
 i.onchange=async()=>{const v=i.checked;i.disabled=true;try{await fn(v)}catch(e){i.checked=!v;fail(e)}i.disabled=!!disabled};
 return h('label',{class:'mg-sw'},h('span',{class:'t'},label,hint?h('small',{text:hint}):null),i)}
function sel(opts,val,fn,dis){const s=h('select',{},opts.map(([v,l])=>h('option',{value:v,text:l})));s.value=String(val);s.disabled=!!dis;
 s.onchange=async()=>{const old=String(val);s.disabled=true;try{await fn(s.value);val=s.value}catch(e){s.value=old;fail(e)}s.disabled=!!dis};return s}
function btn(text,fn,cls){const b=h('button',{class:'mg-btn '+(cls||''),text});b.onclick=async()=>{b.disabled=true;try{await fn(b)}catch(e){fail(e)}b.disabled=false};return b}

const ADMIN_LBL={change_info:'Change chat info',post_messages:'Post messages',edit_messages:'Edit messages of others',delete_messages:'Delete messages',ban_users:'Ban / restrict users',invite_users:'Add members & invite links',pin_messages:'Pin messages',manage_topics:'Manage topics',manage_call:'Manage voice chats',anonymous:'Remain anonymous',add_admins:'Add new admins'};
const PERM_LBL=[['send_messages','Send messages'],['send_media','Send media'],['send_photos','Photos',1],['send_videos','Videos',1],['send_audios','Music',1],['send_docs','Files',1],['send_voices','Voice messages',1],['send_roundvideos','Video messages',1],['send_stickers','Stickers',1],['send_gifs','GIFs',1],['embed_links','Embed links',1],['send_polls','Polls',1],['send_inline','Inline bots'],['invite_users','Add members'],['pin_messages','Pin messages'],['change_info','Change chat info'],['manage_topics','Create topics']];
function permsEditor(cur){const v=Object.assign({},cur),rows=[],subs=[];
 const upd=()=>{const on=v.send_media!==false;subs.forEach(s=>{s.style.opacity=on?1:.45})};
 const el=h('div',{class:'mg-perm'});
 for(const[k,l,sub]of PERM_LBL){const i=h('input',{type:'checkbox'});i.checked=v[k]!==false;i.onchange=()=>{v[k]=i.checked;upd()};
  const r=h('label',{class:'mg-sw'+(sub?' sub':'')},h('span',{class:'t',text:l}),i);if(sub)subs.push(r);el.append(r)}
 upd();return{el,get:()=>Object.fromEntries(PERM_LBL.map(([k])=>[k,v[k]!==false]))}}

/* ───────── state ───────── */
const MG={ov:null,open:null,pollT:0};
const can=k=>{const m=MG.ov&&MG.ov.my;return !!(m&&(m.creator||(m.rights&&m.rights[k])))};
const isCh=()=>MG.ov&&MG.ov.kind==='channel';

/* ───────── main entry (replaces old drawManage) ───────── */
window.drawManage=function(b){
 const chat=S.chat;MG.open=null;
 kids(b,h('div',{class:'empty',text:'Loading…'}));
 mget('overview',{chat}).then(r=>{if(S.chat!==chat||!b.isConnected)return;MG.ov=r.info;render(b)}).catch(e=>kids(b,h('div',{class:'empty',text:e.message})));
};
function render(b){
 const o=MG.ov,chat=S.chat,secs=[];
 const add=(k,ic,t,show,build)=>{if(show)secs.push({k,ic,t,build})};
 add('basic','✏️','Name, description & photo',can('change_info'),buildBasic);
 add('type','🔗','Chat type & invite link',true,buildType);
 add('priv','🔒','Privacy & protection',true,buildPriv);
 add('perms','🧩','Default permissions',o.kind!=='channel'&&(can('ban_users')||(MG.ov.my.creator)),buildPerms);
 add('members','👥','Members & admins',true,buildMembers);
 add('req','🙋','Join requests'+(o.requests?' ('+o.requests+')':''),can('invite_users')&&!o.basic,buildRequests);
 add('inv','📨','Invite links',can('invite_users'),buildInvites);
 add('log','📜','Recent actions',!o.basic&&(can('change_info')||o.my.creator||o.my.rights),buildLog);
 add('topics','💬','Topics',o.kind==='supergroup',buildTopics);
 add('more','🧰','More tools',!o.basic,buildMore);
 add('danger','⚠️','Danger zone',true,buildDanger);
 const sum=h('div',{class:'mg-sum'},
  h('div',{on:{click(){openSec('members')}}},h('b',{text:o.members}),h('small',{text:o.kind==='channel'?'Subscribers':'Members'})),
  h('div',{on:{click(){openSec('members','admins')}}},h('b',{text:o.admins||'—'}),h('small',{text:'Admins'})),
  h('div',{on:{click(){openSec('members','restricted')}}},h('b',{text:o.restricted||0}),h('small',{text:'Restricted'})),
  h('div',{on:{click(){openSec('members','banned')}}},h('b',{text:o.removed||0}),h('small',{text:'Banned'})),
  h('div',{on:{click(){openSec('req')}}},h('b',{text:o.requests||0}),h('small',{text:'Requests'})),
  h('div',{},h('b',{text:o.online||'—'}),h('small',{text:'Online'})));
 const jobs=h('div',{class:'mg-sb',style:'padding-top:0'});MG.jobBox=jobs;
 const wrap=h('div',{});
 const els={};
 for(const s of secs){const body=h('div',{class:'mg-sb',style:'display:none'});const head=h('div',{class:'mg-sh',on:{click(){toggle(s.k)}}},h('span',{text:s.ic}),h('span',{text:s.t}),h('span',{class:'c',text:'›'}));
  const box=h('div',{class:'mg-sec'},head,body);els[s.k]={box,body,s};wrap.append(box)}
 function closeAll(){for(const k in els){els[k].box.classList.remove('on');els[k].body.style.display='none';els[k].body.replaceChildren()}MG.open=null;MG.stop&&MG.stop()}
 function toggle(k,arg){const e=els[k];if(!e)return;const was=MG.open===k&&!arg;closeAll();if(was)return;e.box.classList.add('on');e.body.style.display='flex';MG.open=k;e.s.build(e.body,arg);e.box.scrollIntoView&&e.box.scrollIntoView({block:'nearest',behavior:'smooth'})}
 function openSec(k,arg){toggle(k,arg||'all')}
 MG.openSec=openSec;MG.refresh=async()=>{const r=await mget('overview',{chat:S.chat,fresh:1});MG.ov=r.info};
 kids(b,sum,jobs,wrap);
 pollJobs(true);
}

/* ───────── background jobs ───────── */
const JL={add:'Adding members',kick:'Removing members',ban:'Banning members',unban:'Unbanning',clean_deleted:'Removing deleted accounts',approve:'Approving requests',reject:'Rejecting requests'};
const RL={privacy:'privacy / not mutual contact',already:'already member',too_many_chats:'user is in too many chats',banned:'banned from chats',bot:'bots not allowed',other:'other errors',flood:'flood'};
function jobCard(j){
 const pct=j.total?Math.min(100,Math.round(j.done*100/j.total)):(j.status==='running'?5:100);
 const live=j.status==='running'||j.status==='waiting';
 const left=j.wait_until?Math.max(0,Math.round(j.wait_until-Date.now()/1e3)):0;
 const state={running:'⏳ Running',waiting:'⏸ Telegram flood wait — resumes in '+dur(left),done:'✅ Finished',cancelled:'⛔ Cancelled',stopped:'⚠️ Stopped',error:'❌ Error'}[j.status]||j.status;
 const rs=Object.entries(j.reasons||{}).map(([k,v])=>v+' × '+(RL[k]||k)).join(' · ');
 const errs=(j.errors||[]).slice(-5);
 return h('div',{class:'mg-card'},
  h('b',{text:(JL[j.kind]||j.kind)+' — '+j.done+' / '+(j.total||'?')}),
  h('div',{class:'mg-bar'},h('i',{style:'width:'+pct+'%'})),
  h('small',{text:state+' · ✔ '+j.ok+' · ✖ '+j.fail}),
  j.note?h('small',{text:j.note}):null,rs?h('small',{text:rs}):null,
  errs.length?h('details',{},h('summary',{class:'mg-hint',text:'Details'}),errs.map(e=>h('small',{style:'display:block',text:e[0]+' — '+e[1]}))):null,
  live?btn('Cancel',async()=>{await mpost('job/cancel',{job:j.id});pollJobs(true)},'red'):null)}
async function pollJobs(now){
 clearTimeout(MG.pollT);
 const box=MG.jobBox;if(!box||!box.isConnected)return;
 const tick=async()=>{
  if(!box.isConnected)return;
  let js=[];try{js=(await mget('jobs',{chat:S.chat})).jobs}catch(e){}
  const shown=js.filter(j=>j.status==='running'||j.status==='waiting'||Date.now()/1e3-j.ended<600);
  kids(box,shown.map(jobCard));
  const live=js.some(j=>j.status==='running'||j.status==='waiting');
  if(live){MG.pollT=setTimeout(tick,2000)}else if(MG.dirty){MG.dirty=false;MG.reload&&MG.reload()}
 };
 if(now)tick();else MG.pollT=setTimeout(tick,1500);
}
async function startJob(kind,items,opts){const r=await mpost('job/start',{chat:S.chat,kind,items,opts:opts||{}});MG.dirty=true;toast('▶ Started in background — you can keep using the app');pollJobs(true);return r}

/* ───────── 1. basic ───────── */
function buildBasic(el){const o=MG.ov,t=h('input',{value:o.title,maxlength:128,placeholder:'Title'}),a=h('textarea',{rows:3,maxlength:255,placeholder:'Description'});a.value=o.about||'';
 const ph=h('input',{type:'file',accept:'image/*',hidden:true});
 ph.onchange=async()=>{const f=ph.files[0];if(!f)return;try{const buf=await ab(f);await api('/app/api/chat/photo?'+Q({acc:S.acc,chat:S.chat}),undefined,{raw:buf});toast('✅ Photo updated');drawList()}catch(e){fail(e)}};
 kids(el,t,a,btn('💾 Save title & description',async()=>{if(!t.value.trim())return toast('Title is empty');await api('/app/api/chat/edit',A({chat:S.chat,title:t.value,about:a.value}));S.cd.name=t.value;MG.ov.title=t.value;MG.ov.about=a.value;toast('✅ Saved');drawList();const nm=document.querySelector('#info .big b');if(nm)nm.textContent=t.value;const ct=document.querySelector('#ctt b');if(ct)ct.textContent=t.value}),
  ph,h('div',{class:'mg-two'},btn('📷 Change photo',()=>ph.click()),btn('🗑 Remove photo',async()=>{await mpost('photo/delete',{chat:S.chat});toast('Photo removed');drawList()},'red')))}

/* ───────── 2. type (public/private) ───────── */
function buildType(el){const o=MG.ov;
 const un=h('input',{value:o.username||'',placeholder:'username (5–32 letters, digits, _)',maxlength:32}),msg=h('div',{class:'mg-hint'});
 let tm0=0;un.oninput=()=>{clearTimeout(tm0);const v=un.value.trim().replace(/^@/,'');msg.textContent='';if(v.length<5||v===o.username)return;
  tm0=setTimeout(async()=>{try{const r=await mget('username/check',{chat:S.chat,u:v});msg.className='mg-hint '+(r.ok?'mg-ok':'mg-bad');msg.textContent=(r.ok?'✔ ':'✖ ')+r.msg}catch(e){}},500)};
 const link=h('div',{class:'mg-card'},h('small',{text:o.public?'Public link':'Private invite link'}),h('span',{class:'l',text:o.public?'https://t.me/'+o.username:(o.link||'—'),on:{click(){copyText(o.public?'https://t.me/'+o.username:o.link)}}}));
 const mode=sel([['private','🔒 Private (only people with an invite link can join)'],['public','🌐 Public (anyone can find & join via @username)']],o.public?'public':'private',async v=>{wrap.style.display=v==='public'?'flex':'none';if(v==='private'&&o.public){await new Promise((res,rej)=>modal('Make this chat private?',h('div',{text:'The public link t.me/'+o.username+' stops working and the name becomes available to others.'}),[{t:'Cancel',fn(c){c();wrap.style.display='flex';rej(new Error('Cancelled'))}},{t:'Make private',c:'d',fn(c){c();res()}}]));await setPrivate()}});
 async function setPrivate(){await mpost('username',{chat:S.chat,username:''});o.public=false;o.username='';toast('🔒 Chat is now private');buildType(el)}
 const wrap=h('div',{style:'display:'+(o.public?'flex':'none')+';flex-direction:column;gap:8px'},un,msg,btn('Save username',async()=>{const v=un.value.trim().replace(/^@/,'');if(!v)return toast('Enter a username');const r=await mpost('username',{chat:S.chat,username:v});o.public=true;o.username=r.username;S.cd.username=r.username;toast('🌐 Now public: t.me/'+r.username);buildType(el)}));
 kids(el,o.basic?h('div',{class:'mg-hint',text:'Basic group: convert it to a supergroup (Danger zone) to get public links & all admin tools.'}):[h('b',{text:'Chat type'}),mode,wrap],link)}

/* ───────── 3. privacy & protection ───────── */
function buildPriv(el){const o=MG.ov,ed=can('change_info')||o.my.creator,ch=o.kind==='channel',F=(k)=>async v=>{await mpost('flag',{chat:S.chat,key:k,value:v});o[k]=v;if(k==='noforwards')toast(v?'🔒 Saving & forwarding disabled':'Saving & forwarding allowed')};
 const rows=[sw('🔒 Restrict saving content','noforwards' in o&&o.noforwards,F('noforwards'),'Members can’t forward, copy, save or screenshot-share media & messages (Protected Content).',!ed)];
 if(!o.basic){
  rows.push(sw('🙋 Approve new members','join_request'&&o.join_request,F('join_request'),'New joiners wait for an admin to approve them.',!can('invite_users')&&!o.my.creator));
  if(!ch)rows.push(sw('✍️ Join to send messages','join_to_send'&&o.join_to_send,F('join_to_send'),'Only members can write (for groups linked to a channel).',!ed));
  rows.push(sw('👁 Hide members list','hidden_members'&&o.hidden_members,F('hidden_members'),'Regular members can’t see who is in the chat (needs 100+ members).',!ed));
  if(!ch)rows.push(sw('📚 Hide history for new members','history_hidden'&&o.history_hidden,F('history_hidden'),'New members can’t read older messages (private groups only).',!ed));
  if(!ch)rows.push(sw('🛡 Aggressive anti-spam','antispam'&&o.antispam,F('antispam'),'Telegram auto-removes spam (needs 100+ members & admin rights).',!ed));
  if(ch){rows.push(sw('✒️ Sign messages','signatures'&&o.signatures,F('signatures'),'Show the admin’s name on posts.',!ed));
   rows.push(sw('👤 Show author profile','signature_profiles'&&o.signature_profiles,F('signature_profiles'),'Link the signature to the author’s profile.',!ed||!o.signatures))}
  if(!ch)rows.push(h('div',{class:'mg-sw'},h('span',{class:'t'},'🐢 Slow mode',h('small',{text:'Time between messages per member.'})),sel([[0,'Off'],[10,'10s'],[30,'30s'],[60,'1 min'],[300,'5 min'],[900,'15 min'],[3600,'1 h']],o.slowmode,async v=>{await api('/app/api/chat/slowmode',A({chat:S.chat,seconds:+v}));o.slowmode=+v;toast('🐢 Slow mode updated')},!ed)))}
 rows.push(h('div',{class:'mg-sw'},h('span',{class:'t'},'⏱ Auto-delete messages',h('small',{text:'Delete every new message after this time.'})),sel([[0,'Off'],[86400,'1 day'],[604800,'1 week'],[2678400,'1 month']],o.ttl,async v=>{await mpost('ttl',{chat:S.chat,period:+v});o.ttl=+v;toast('⏱ Timer updated')},!ed)));
 const rmode=o.reactions.mode,remo=['👍','❤️','🔥','🎉','😁','😮','😢','👎'];let chosen=new Set(o.reactions.emojis);
 const rbox=h('div',{style:'display:'+(rmode==='some'?'flex':'none')+';gap:6px;flex-wrap:wrap'},remo.map(e=>{const bb=h('button',{class:'mg-btn',style:'padding:4px 9px;'+(chosen.has(e)?'outline:2px solid var(--acc)':''),text:e});bb.onclick=()=>{chosen.has(e)?chosen.delete(e):chosen.add(e);bb.style.outline=chosen.has(e)?'2px solid var(--acc)':'';};return bb}),btn('Save',async()=>{await mpost('reactions',{chat:S.chat,mode:'some',emojis:[...chosen]});toast('✅ Reactions saved')}));
 rows.push(h('div',{class:'mg-sw'},h('span',{class:'t'},'😀 Reactions'),sel([['unset','Default'],['all','All reactions'],['some','Only selected'],['none','Disabled']],rmode,async v=>{rbox.style.display=v==='some'?'flex':'none';if(v==='some')return;if(v==='unset')return;await mpost('reactions',{chat:S.chat,mode:v});toast('✅ Reactions updated')},!ed)),rbox);
 if(!o.basic&&(ch||o.linked))rows.push(h('div',{class:'mg-card'},h('b',{text:ch?'💬 Comments (discussion group)':'📢 Linked channel'}),h('small',{text:o.linked?'Linked: '+o.linked.name:'Not linked'}),
   o.linked?btn('Unlink',async()=>{await mpost('discussion',{chat:S.chat,group:0});o.linked=null;toast('Unlinked');buildPriv(el)},'red'):(ch?btn('Link a group…',()=>linkDiscussion(el)):null)));
 kids(el,rows)}
async function linkDiscussion(el){const r=(await mget('discussion/candidates')).chats;if(!r.length)return toast('No eligible groups — create a supergroup first');
 const s=sel(r.map(c=>[c.id,c.name]),r[0].id,async()=>{});
 const close=modal('Link discussion group',[h('div',{class:'mg-hint',text:'Comments on channel posts will appear in this group.'}),s],[{t:'Cancel'},{t:'Link',c:'p',async fn(c){try{await mpost('discussion',{chat:S.chat,group:+s.value});c();MG.ov.linked={name:r.find(x=>x.id==s.value).name};toast('✅ Linked');buildPriv(el)}catch(e){fail(e)}}}])}

/* ───────── 4. default permissions ───────── */
function buildPerms(el){const o=MG.ov,pe=permsEditor(o.perms);
 kids(el,h('div',{class:'mg-hint',text:'What ALL members may do (admins are not affected). Use a member’s ⋮ menu for individual restrictions.'}),pe.el,
  btn('💾 Save permissions',async()=>{await mpost('perms',{chat:S.chat,perms:pe.get()});o.perms=pe.get();toast('✅ Permissions saved')},'p'))}

/* ───────── 5. members ───────── */
function buildMembers(el,flt){
 let f=flt||'all',off=0,q='',sel0=new Set(),selMode=false,more=true,busy=false;
 const o=MG.ov;
 const chips=h('div',{class:'mg-chips'}),list=h('div',{}),foot=h('div',{}),bulk=h('div',{style:'display:none;gap:6px;flex-wrap:wrap'});
 const qi=h('input',{placeholder:'Search members…',on:{input(){clearTimeout(qi.t);qi.t=setTimeout(()=>{q=qi.value.trim();reset()},450)}}});
 const FL=[['all','All'],['admins','Admins'],['recent','Recent'],['bots','Bots'],['restricted','Restricted'],['banned','Banned']];
 function drawChips(){kids(chips,FL.filter(([k])=>!(o.basic&&(k==='restricted'||k==='banned'||k==='recent'))).map(([k,l])=>{const b0=h('button',{class:k===f?'on':'',text:l});b0.onclick=()=>{f=k;reset()};return b0}))}
 const role=u=>u.role==='creator'?'👑 ':u.role==='admin'?'🛡 ':u.role==='restricted'?'🔇 ':u.role==='banned'?'🚫 ':'';
 function row(u){
  const cb=h('input',{type:'checkbox'});cb.checked=sel0.has(u.id);cb.onchange=()=>{cb.checked?sel0.add(u.id):sel0.delete(u.id);updBulk()};
  const sub=[u.username?'@'+u.username:'',u.rank?'«'+u.rank+'»':'',u.role==='restricted'&&u.until?'until '+dt(u.until):'',u.status].filter(Boolean).join(' · ');
  return h('div',{class:'mg-row'},selMode&&u.role!=='creator'?cb:null,avatar(u.id,u.name,38),
   h('div',{class:'rm',on:{click(){openByQuery(u.username?'@'+u.username:String(u.id))}}},h('b',{text:role(u)+(u.bot?'🤖 ':'')+(u.deleted?'❌ ':'')+u.name}),h('small',{text:sub})),
   (u.role!=='creator'&&!u.self)?h('button',{class:'ib',text:'⋮',on:{click(e){e.stopPropagation();menu(e,u)}}}):null)}
 function menu(e,u){const r=e.currentTarget.getBoundingClientRect(),it=[];
  if(!o.basic&&can('add_admins')&&u.role!=='banned')it.push({t:u.role==='admin'?'Edit admin rights…':'Promote to admin…',ic:'🛡',fn:()=>adminDlg(u)});
  if(o.basic&&o.my.creator)it.push({t:u.role==='admin'?'Remove admin':'Make admin',ic:'🛡',fn:async()=>{try{await mpost('member/admin',{chat:S.chat,uid:u.id,rights:u.role==='admin'?{}:{change_info:true}});toast('✅ Updated');reset()}catch(e2){fail(e2)}}});
  if(!o.basic&&can('ban_users')&&u.role!=='banned')it.push({t:u.role==='restricted'?'Edit restrictions…':'Restrict / mute…',ic:'🔇',fn:()=>restrictDlg(u)});
  if(!o.basic&&can('ban_users')&&(u.role==='restricted'||u.role==='banned'))it.push({t:'Unban / lift restrictions',ic:'✅',fn:async()=>{try{await mpost('member/unban',{chat:S.chat,uid:u.id});toast('✅ Done');reset();MG.refresh()}catch(e2){fail(e2)}}});
  if(can('ban_users')&&u.role!=='banned'){it.push({t:'Remove (can rejoin)',ic:'🚪',red:1,fn:()=>kickDlg(u,false)});if(!o.basic)it.push({t:'Ban permanently…',ic:'🚫',red:1,fn:()=>kickDlg(u,true)})}
  it.push({t:'Open chat',ic:'💬',fn:()=>openByQuery(u.username?'@'+u.username:String(u.id))});
  showMenu(r.left-170,r.bottom,it)}
 function kickDlg(u,ban){const dh=h('input',{type:'checkbox'});
  const close=modal(ban?'Ban '+u.name+'?':'Remove '+u.name+'?',[h('div',{class:'mg-hint',text:ban?'He can’t join again until you unban him.':'He is removed but can join again with a link.'}),
   !o.basic&&can('delete_messages')?h('label',{class:'mg-sw'},h('span',{class:'t',text:'Also delete all his messages'}),dh):null],
   [{t:'Cancel'},{t:ban?'Ban':'Remove',c:'d',async fn(c){try{await mpost('member/kick',{chat:S.chat,uid:u.id,ban,delete_history:dh.checked});c();toast('✅ Done');reset();MG.refresh()}catch(e2){fail(e2)}}}])}
 function adminDlg(u){const r=Object.assign({},u.rights||{}),keys=Object.keys(ADMIN_LBL).filter(k=>!(k==='post_messages'||k==='edit_messages')||isCh());
  const boxes=keys.map(k=>{const i=h('input',{type:'checkbox'});i.checked=!!r[k];i.disabled=!can(k);i.onchange=()=>{r[k]=i.checked};return h('label',{class:'mg-sw'},h('span',{class:'t',text:ADMIN_LBL[k]}),i)});
  const rk=h('input',{value:u.rank||'',maxlength:16,placeholder:'Custom title (e.g. Moderator)'});
  modal((u.role==='admin'?'Edit admin: ':'New admin: ')+u.name,[...boxes,rk],[{t:'Cancel'},u.role==='admin'?{t:'Remove admin',c:'d',async fn(c){try{await mpost('member/admin',{chat:S.chat,uid:u.id,rights:{}});c();toast('✅ Removed from admins');reset();MG.refresh()}catch(e2){fail(e2)}}}:null,
   {t:'Save',c:'p',async fn(c){if(!keys.some(k=>r[k]))return toast('Choose at least one right');try{await mpost('member/admin',{chat:S.chat,uid:u.id,rights:r,rank:rk.value});c();toast('✅ Saved');reset();MG.refresh()}catch(e2){fail(e2)}}}].filter(Boolean))}
 function restrictDlg(u){const pe=permsEditor(u.rights||o.perms),d=sel([[0,'Forever'],[3600,'1 hour'],[86400,'1 day'],[604800,'1 week'],[2592000,'30 days']],0,async()=>{});
  const mute=btn('🔇 Mute (cannot send anything)',async()=>{try{await mpost('member/restrict',{chat:S.chat,uid:u.id,perms:Object.assign(pe.get(),{send_messages:false}),seconds:+d.value});close();toast('🔇 Muted');reset();MG.refresh()}catch(e2){fail(e2)}});
  const close=modal('Restrict '+u.name,[h('b',{text:'Duration'}),d,mute,h('div',{class:'mg-hint',text:'…or choose exactly what he may do:'}),pe.el],[{t:'Cancel'},{t:'Save',c:'p',async fn(c){try{await mpost('member/restrict',{chat:S.chat,uid:u.id,perms:pe.get(),seconds:+d.value});c();toast('✅ Saved');reset();MG.refresh()}catch(e2){fail(e2)}}}])}
 function updBulk(){bulk.style.display=selMode?'flex':'none';kids(bulk,h('span',{class:'mg-hint',style:'align-self:center',text:sel0.size+' selected'}),
  sel0.size&&can('ban_users')?btn('Remove',()=>bulkAct('kick'),'red'):null,sel0.size&&can('ban_users')&&!o.basic?btn('Ban',()=>bulkAct('ban'),'red'):null,
  sel0.size&&can('ban_users')&&!o.basic&&(f==='banned'||f==='restricted')?btn('Unban',()=>bulkAct('unban')):null)}
 async function bulkAct(k){confirmBox((k==='unban'?'Unban ':k==='ban'?'Ban ':'Remove ')+sel0.size+' users?\nThis runs in the background with safe delays.','Yes',async()=>{try{await startJob(k,[...sel0],{});sel0.clear();selMode=false;reset()}catch(e){fail(e)}},k!=='unban')}
 async function load(){if(busy||!more)return;busy=true;kids(foot,h('div',{class:'mg-hint',text:'Loading…'}));
  try{const r=await mget('members',{chat:S.chat,flt:f,q,offset:off});off=r.next;more=r.more;list.append(...r.items.map(row));
   if(!r.items.length&&!off)kids(list,h('div',{class:'mg-hint',style:'padding:10px 0',text:o.can_view_members===false?'Members are hidden for you':'Nobody here'}));
   kids(foot,r.more?btn('Load more ('+off+' / '+r.total+')',()=>load()):h('div',{class:'mg-hint',text:r.total+' total'}))}catch(e){kids(foot,h('div',{class:'mg-bad',text:e.message}))}busy=false}
 function reset(){off=0;more=true;list.replaceChildren();drawChips();updBulk();load()}
 MG.reload=()=>{if(el.isConnected)reset()};
 const tools=h('div',{class:'mg-two'},can('invite_users')?btn('➕ Add members',()=>addDlg()):null,btn(selMode?'✖ Cancel select':'☑ Select',b0=>{selMode=!selMode;sel0.clear();b0.textContent=selMode?'✖ Cancel select':'☑ Select';reset()}));
 const more2=h('div',{class:'mg-two'},!o.basic&&can('ban_users')?btn('🧹 Remove deleted accounts',()=>confirmBox('Find and remove all “Deleted account” members? Runs in background.','Start',()=>startJob('clean_deleted',[],{ban:false}).catch(fail),false)):null);
 kids(el,tools,more2,qi,chips,bulk,list,foot);reset()}
function addDlg(prefill){
 const ta=h('textarea',{rows:6,placeholder:'One per line (or comma separated):\n@username\n123456789\nt.me/username'});if(prefill)ta.value=prefill;
 const cl=h('div',{style:'max-height:30vh;overflow:auto;display:none'});
 const pick=btn('📇 Pick from my contacts',async()=>{if(cl.style.display==='block'){cl.style.display='none';return}cl.style.display='block';kids(cl,h('div',{class:'mg-hint',text:'Loading…'}));
  try{const cs=(await api('/app/api/contacts?'+Q({acc:S.acc}))).contacts;kids(cl,cs.map(c=>{const i=h('input',{type:'checkbox'});i.onchange=()=>{const id=c.username?'@'+c.username:String(c.id),ls=ta.value.split(/[\n,]+/).map(x=>x.trim()).filter(Boolean);ta.value=(i.checked?ls.concat(id):ls.filter(x=>x!==id)).join('\n')};return h('label',{class:'mg-row'},i,avatar(c.id,c.name,32),h('div',{class:'rm'},h('b',{text:c.name}),h('small',{text:c.username?'@'+c.username:''})))}))}catch(e){kids(cl,h('div',{class:'mg-bad',text:e.message}))}});
 const close=modal('➕ Add members',[ta,pick,cl,h('div',{class:'mg-hint',text:'Up to 3 users are added at once. More than that runs as a background task with safe delays (~2-3 s each) and automatically waits when Telegram says “flood wait”. Users with strict privacy can’t be added — send them the invite link instead.'})],
  [{t:'Cancel'},{t:'Add',c:'p',async fn(c){const t=ta.value.split(/[\n,;]+/).map(x=>x.trim()).filter(Boolean);if(!t.length)return toast('Enter at least one user');
   try{const r=await mpost('add',{chat:S.chat,targets:t});c();if(r.job){MG.dirty=true;toast('▶ Adding '+t.length+' users in background');pollJobs(true)}else{toast('✅ Added '+r.added.length+(r.failed.length?' · ✖ '+r.failed.length+': '+r.failed[0][1]:''),6000);MG.reload&&MG.reload();MG.refresh()}}catch(e){fail(e)}}}])}

/* ───────── 6. join requests ───────── */
function buildRequests(el){const o=MG.ov;let nxt=null,first=true;const list=h('div',{}),foot=h('div',{});
 const act=async(u,ap,rowEl)=>{try{await mpost('request/act',{chat:S.chat,uid:u.id,approve:ap});rowEl.remove();toast(ap?'✅ Approved':'Rejected');MG.refresh()}catch(e){fail(e)}};
 const row=u=>{const r=h('div',{class:'mg-row'},avatar(u.id,u.name,38),h('div',{class:'rm'},h('b',{text:u.name}),h('small',{text:(u.username?'@'+u.username+' · ':'')+dt(u.date)+(u.about?' · '+u.about:'')})),
   h('button',{class:'ib',text:'✅',title:'Approve',on:{click(){act(u,true,r)}}}),h('button',{class:'ib',text:'❌',title:'Reject',on:{click(){act(u,false,r)}}}));return r};
 async function load(){kids(foot,h('div',{class:'mg-hint',text:'Loading…'}));try{const r=await mget('requests',nxt?{chat:S.chat,date:nxt.date,uid:nxt.uid,hash:nxt.hash}:{chat:S.chat});
   list.append(...r.items.map(row));nxt=r.next;if(first&&!r.items.length)kids(list,h('div',{class:'mg-hint',text:'No pending requests'}));first=false;
   kids(foot,nxt?btn('Load more',load):null)}catch(e){kids(foot,h('div',{class:'mg-bad',text:e.message}))}}
 kids(el,h('div',{class:'mg-two'},btn('✅ Approve all',()=>confirmBox('Approve ALL pending requests?','Approve',async()=>{try{await mpost('request/all',{chat:S.chat,approve:true});toast('✅ All approved');buildRequests(el);MG.refresh()}catch(e){fail(e)}},false)),
  btn('❌ Reject all',()=>confirmBox('Reject ALL pending requests?','Reject',async()=>{try{await mpost('request/all',{chat:S.chat,approve:false});toast('All rejected');buildRequests(el);MG.refresh()}catch(e){fail(e)}},true),'red')),
  o.join_request?null:h('div',{class:'mg-hint',text:'Tip: turn on “Approve new members” in Privacy, or create an invite link with request approval.'}),list,foot);load()}

/* ───────── 7. invite links ───────── */
function buildInvites(el){let rev=false,more=false,last=null;const list=h('div',{style:'display:flex;flex-direction:column;gap:6px'}),foot=h('div',{});
 const card=i=>h('div',{class:'mg-card'},h('span',{class:'l',text:i.link,on:{click(){copyText(i.link)}}}),
  h('b',{style:'font-size:13px',text:(i.title||'Invite link')+(i.permanent?' · primary':'')}),
  h('small',{text:'Joined: '+i.usage+(i.limit?' / '+i.limit:'')+(i.request_needed?' · needs approval'+(i.requested?' ('+i.requested+' pending)':''):'')+(i.expire?' · expires '+dt(i.expire):'')+(i.admin?' · by '+i.admin:'')}),
  h('div',{style:'display:flex;gap:6px;flex-wrap:wrap'},btn('Copy',()=>copyText(i.link)),
   !rev?btn('Edit',()=>inviteDlg(i)):null,
   !rev?btn('Revoke',()=>confirmBox('Revoke this link? It stops working immediately.','Revoke',async()=>{try{await mpost('invite/edit',{chat:S.chat,link:i.link,revoke:true});load(true)}catch(e){fail(e)}},true),'red'):btn('Delete',async()=>{await mpost('invite/delete',{chat:S.chat,link:i.link});load(true)},'red')));
 async function load(reset){if(reset){list.replaceChildren();last=null}kids(foot,h('div',{class:'mg-hint',text:'Loading…'}));
  try{const r=await mget('invites',last?{chat:S.chat,revoked:rev?1:0,offset_date:last.date,offset_link:last.link}:{chat:S.chat,revoked:rev?1:0});list.append(...r.items.map(card));
   if(r.items.length)last=r.items[r.items.length-1];if(!list.children.length)kids(list,h('div',{class:'mg-hint',text:rev?'No revoked links':'No links yet'}));
   kids(foot,r.more?btn('Load more',()=>load(false)):null,rev&&list.children.length?btn('🗑 Delete all revoked',async()=>{await mpost('invite/delete',{chat:S.chat,link:''});load(true)},'red'):null)}catch(e){kids(foot,h('div',{class:'mg-bad',text:e.message}))}}
 function inviteDlg(i){const t=h('input',{maxlength:32,placeholder:'Title (optional)',value:i?i.title:''}),lim=h('input',{type:'number',min:0,max:99999,placeholder:'Usage limit (0 = unlimited)',value:i&&i.limit?i.limit:''}),
   ex=sel([[0,i&&i.expire?'Keep current expiry':'Never expires'],[3600,'1 hour'],[86400,'1 day'],[604800,'1 week'],[2592000,'30 days']],0,async()=>{}),rq=h('input',{type:'checkbox'});rq.checked=!!(i&&i.request_needed);
   rq.onchange=()=>{lim.disabled=rq.checked;if(rq.checked)lim.value=''};lim.disabled=rq.checked;
   modal(i?'Edit link':'New invite link',[t,lim,h('div',{class:'mg-hint',text:'Expiry'}),ex,h('label',{class:'mg-sw'},h('span',{class:'t'},'Request admin approval',h('small',{text:'Can’t be combined with a usage limit.'})),rq)],
    [{t:'Cancel'},{t:i?'Save':'Create',c:'p',async fn(c){const exp=+ex.value?Math.floor(Date.now()/1e3)+ +ex.value:(i?undefined:0);
     try{if(i){await mpost('invite/edit',{chat:S.chat,link:i.link,title:t.value,limit:+lim.value||0,expire_ts:exp,request_needed:rq.checked})}
      else{const r=await mpost('invite/create',{chat:S.chat,title:t.value,limit:+lim.value||0,expire_ts:exp||0,request_needed:rq.checked});copyText(r.link)}
      c();load(true)}catch(e){fail(e)}}}])}
 const tabs=h('div',{class:'mg-chips'});const drawT=()=>kids(tabs,[[false,'Active'],[true,'Revoked']].map(([v,l])=>{const b0=h('button',{class:rev===v?'on':'',text:l});b0.onclick=()=>{rev=v;drawT();load(true)};return b0}));
 drawT();kids(el,btn('＋ Create invite link',()=>inviteDlg(null),'p'),tabs,list,foot);load(true)}

/* ───────── 8. recent actions ───────── */
function buildLog(el){let flt='all',q='',next=0;const list=h('div',{}),foot=h('div',{});
 const ic={join:'➕',leave:'🚪',invite:'📨',ban:'🚫',unban:'✅',admin:'🛡',info:'✏️',settings:'⚙️',delete:'🗑',edit:'✎',pin:'📌',topic:'💬',link:'🔗',call:'🎙',other:'•'};
 const f=sel([['all','All actions'],['members','Joins & leaves'],['invites','Invites'],['bans','Bans & restrictions'],['admins','Admin changes'],['info','Info changes'],['pins','Pins'],['edits','Edited messages'],['deletes','Deleted messages'],['topics','Topics'],['links','Invite links']],'all',async v=>{flt=v;reset()});
 const qi=h('input',{placeholder:'Search by admin / text…',on:{input(){clearTimeout(qi.t);qi.t=setTimeout(()=>{q=qi.value.trim();reset()},500)}}});
 async function load(){kids(foot,h('div',{class:'mg-hint',text:'Loading…'}));try{const r=await mget('log',{chat:S.chat,flt,q,max_id:next});
   list.append(...r.items.map(e=>h('div',{class:'mg-row',style:'align-items:flex-start'},h('span',{text:ic[e.cat]||'•'}),h('div',{class:'rm'},h('div',{style:'white-space:normal'},h('b',{style:'display:inline',text:e.who+' '}),e.text),h('small',{text:dt(e.ts)})))));
   next=r.next;if(!list.children.length)kids(list,h('div',{class:'mg-hint',text:'Nothing in the last 48 hours'}));kids(foot,r.more?btn('Load more',load):h('div',{class:'mg-hint',text:'Telegram keeps the log for 48 hours'}))}catch(e){kids(foot,h('div',{class:'mg-bad',text:e.message}))}}
 function reset(){list.replaceChildren();next=0;load()}
 kids(el,f,qi,list,foot);load()}

/* ───────── 9. topics ───────── */
function buildTopics(el){const o=MG.ov,box=h('div',{style:'display:flex;flex-direction:column;gap:8px'});
 async function load(){kids(box,h('div',{class:'mg-hint',text:'Loading…'}));
  if(!o.forum){kids(box,h('div',{class:'mg-hint',text:'Topics split the group into separate sub-chats.'}),btn('Enable topics',async()=>{await api('/app/api/chat/forum/toggle',A({chat:S.chat,enabled:true}));o.forum=true;toast('✅ Topics enabled');load()},'p'));return}
  try{const r=(await api('/app/api/chat/topics?'+Q({acc:S.acc,chat:S.chat}))).topics;S.topics=r;try{drawTopicBar()}catch(e){}
   const nt=h('input',{placeholder:'New topic title'});
   kids(box,h('div',{class:'mg-two'},nt,btn('+ Create',async()=>{if(!nt.value.trim())return;await api('/app/api/chat/topic/create',A({chat:S.chat,title:nt.value}));load()})),
    r.map(tp=>h('div',{class:'mg-row'},h('div',{class:'rm'},h('b',{text:(tp.pinned?'📌 ':'')+(tp.closed?'🔒 ':'# ')+tp.title})),
     h('button',{class:'ib',text:tp.pinned?'📍':'📌',title:'Pin / unpin',on:{async click(){try{await mpost('topic/pin',{chat:S.chat,topic_id:tp.id,pinned:!tp.pinned});load()}catch(e){fail(e)}}}}),
     h('button',{class:'ib',text:tp.closed?'🔓':'🔒',title:tp.closed?'Reopen':'Close',on:{async click(){try{await api('/app/api/chat/topic/edit',A({chat:S.chat,topic_id:tp.id,closed:!tp.closed}));load()}catch(e){fail(e)}}}}),
     h('button',{class:'ib',style:'color:#ef4444',text:'🗑',on:{click(){confirmBox('Delete topic “'+tp.title+'” with all its messages?','Delete',async()=>{try{await api('/app/api/chat/topic/delete',A({chat:S.chat,topic_id:tp.id}));load()}catch(e){fail(e)}},true)}}}))),
    btn('Disable topics',async()=>{await api('/app/api/chat/forum/toggle',A({chat:S.chat,enabled:false}));o.forum=false;S.topics=[];try{drawTopicBar()}catch(e){}load()},'red'))}catch(e){kids(box,h('div',{class:'mg-bad',text:e.message}))}}
 kids(el,box);load()}

/* ───────── 10. danger zone ───────── */
function gone(){S.chat=null;try{showEmpty()}catch(e){}if(S.info)toggleInfo();return loadDialogs()}
function buildMore(el){const o=MG.ov,ch=o.kind==='channel',own=o.my.creator,ed=own||can('change_info');
 const run=(action,value)=>mpost('extra',{chat:S.chat,action,value});
 const act=(label,action,value,done,cls)=>btn(label,async()=>{try{await run(action,value);toast(done)}catch(e){fail(e)}},cls);
 const ask=(label,question,ok,action,done)=>btn(label,()=>confirmBox(question,ok,async()=>{try{await run(action);toast(done)}catch(e){fail(e)}}),'red');
 const info=h('div',{class:'mg-hint'}),rows=[];
 rows.push(btn('🚀 Boost status',async()=>{try{const r=await run('boosts');
  kids(info,h('div',{text:'Level '+r.level+' · '+r.boosts+' boosts'+(r.next?' · next level at '+r.next:'')}),h('a',{href:r.url,target:'_blank',rel:'noopener',text:r.url}))}catch(e){fail(e)}}),info);
 if(ch&&ed)rows.push(h('div',{class:'mg-hint',text:'Auto-translate posts (Telegram asks for a minimum boost level)'}),
  h('div',{class:'mg-two'},act('🌐 Turn on','autotranslate',true,'✅ Auto-translate on'),act('Turn off','autotranslate',false,'✅ Auto-translate off')));
 if(!ch&&ed){const s=h('input',{placeholder:'Sticker set link or name (empty = remove)'});
  rows.push(s,btn('🎟 Save group sticker set',async()=>{try{await run('stickers',s.value);toast('✅ Sticker set saved')}catch(e){fail(e)}}))}
 if(!ch&&own)rows.push(ask('📢 Convert to broadcast group','Permanent: only admins will be able to send messages. Continue?','Convert','gigagroup','✅ Converted'));
 if(own)rows.push(ask('🧹 Clear history for everyone','Delete the chat history for ALL members? This cannot be undone.','Delete history','clear_history','✅ History cleared'));
 kids(el,rows)}

function buildDanger(el){const o=MG.ov,rows=[];
 if(o.basic&&(o.my.creator||can('add_admins')))rows.push(h('div',{class:'mg-card'},h('b',{text:'⬆️ Convert to supergroup'}),h('small',{text:'Unlocks public links, topics, join requests, per-user restrictions, recent actions, anti-spam. Can’t be undone.'}),
  btn('Convert',()=>confirmBox('Convert this group to a supergroup? This is permanent.','Convert',async()=>{try{const r=await mpost('migrate',{chat:S.chat});toast('✅ Converted');await gone();if(r.new_id)openById(r.new_id,0)}catch(e){fail(e)}},false))));
 if(can('pin_messages')||o.my.creator)rows.push(btn('📌 Unpin all messages',()=>confirmBox('Unpin every pinned message?','Unpin',async()=>{try{await mpost('unpin_all',{chat:S.chat});toast('✅ Done')}catch(e){fail(e)}},true)));
 rows.push(btn('🚪 Leave '+(isCh()?'channel':'group'),()=>confirmBox('Leave “'+o.title+'”?','Leave',async()=>{try{await mpost('leave',{chat:S.chat});toast('You left the chat');await gone()}catch(e){fail(e)}},true),'red'));
 if(o.my.creator){const t=h('input',{placeholder:'Type the chat name to confirm'});
  rows.push(h('div',{class:'mg-card'},h('b',{class:'mg-bad',text:'🗑 Delete '+(isCh()?'channel':'group')+' for everyone'}),h('small',{text:'All messages & members are removed permanently.'}),t,
   btn('Delete forever',async()=>{if(t.value.trim()!==o.title)return toast('Type the exact chat name first');await mpost('delete',{chat:S.chat});toast('🗑 Deleted');await gone()},'red')))}
 kids(el,rows)}

/* ───────── new group / channel (all options) ───────── */
window.newGroupOrChannel=function(kind){
 const isG=kind==='group',t=h('input',{placeholder:isG?'Group name':'Channel name',maxlength:128}),a=h('textarea',{rows:2,maxlength:255,placeholder:'Description (optional)'}),err=h('div',{class:'err'});
 let pub=false;const un=h('input',{placeholder:'username (e.g. my_group_2026)',maxlength:32,style:'display:none'});
 const typ=sel([['private','🔒 Private (invite link only)'],['public','🌐 Public (@username)']],'private',async v=>{pub=v==='public';un.style.display=pub?'block':'none'});
 const nf=h('input',{type:'checkbox'}),jr=h('input',{type:'checkbox'}),fo=h('input',{type:'checkbox'}),ttl=sel([[0,'Off'],[86400,'1 day'],[604800,'1 week'],[2678400,'1 month']],0,async()=>{});
 const mem=h('textarea',{rows:3,placeholder:'Add members (optional) — @username or id, one per line'});
 const R=(l,i,hint)=>h('label',{class:'mg-sw'},h('span',{class:'t'},l,hint?h('small',{text:hint}):null),i);
 modal(isG?'👥 New Group':'📢 New Channel',[t,a,typ,un,R('🔒 Restrict saving content',nf,'Members can’t forward/save'),R('🙋 Approve new members',jr),isG?R('💬 Enable topics',fo):null,h('div',{class:'mg-hint',text:'Auto-delete messages'}),ttl,mem,err],
  [{t:'Cancel'},{t:'Create',c:'p',async fn(c){const title=t.value.trim();if(!title){err.textContent='Enter a name';return}
   try{const r=await mpost('create',{kind,title,about:a.value,opts:{username:pub?un.value.trim():'',noforwards:nf.checked,join_request:jr.checked,forum:fo.checked,ttl:+ttl.value,members:mem.value.split(/[\n,;]+/).map(x=>x.trim()).filter(Boolean)}});
    c();await loadDialogs();openChat(r.dialog);
    if(r.warnings&&r.warnings.length)toast('⚠️ '+r.warnings.join(' · '),7000);else toast('✅ Created');
    if(r.job){MG.dirty=true;toast('▶ Adding members in background (open Manage to watch)',5000)}}catch(e){err.textContent=e.message;fail(e)}}}]);t.focus()};
})();

/* ───────── Telegram links open INSIDE this app (t.me/+invite, t.me/user, t.me/c/…/msg, tg://…) ───────── */
(function(){
 const TG=/^(?:tg:\/\/|(?:https?:\/\/)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog|telesco\.pe)\/)/i;
 const _wo=window.open.bind(window);
 const dur=s=>s>=60?Math.floor(s/60)+' min '+(s%60)+' s':s+' s';
 window.isTgLink=u=>typeof u==='string'&&TG.test(u.trim());
 window.open=function(u,...r){if(isTgLink(u)){openTgLink(u);return null}return _wo(u,...r)};   // preview cards, bot buttons …
 document.addEventListener('click',e=>{                                                           // every <a> in messages, bios, captions …
  if(e.defaultPrevented||e.button||e.ctrlKey||e.metaKey||e.shiftKey||e.altKey)return;
  const a=e.target.closest&&e.target.closest('a[href]');if(!a)return;
  const u=a.getAttribute('href');if(isTgLink(u)){e.preventDefault();e.stopPropagation();openTgLink(u)}
 },true);
 async function goPeer(r){
  const d=r.dialog;
  if(S.chat===d.id&&r.post){jumpTo(r.post);return}
  await openChat(d,r.post||undefined);
  if(r.topic&&!r.post)setTimeout(()=>{if(S.chat===d.id){S.topic=r.topic;try{drawTopicBar();reloadChatMsgs()}catch(e){}}},700);
  if(r.start&&r.bot){const t=$('#txt');if(t){t.value='/start '+r.start;t.focus();toast('Press send to start the bot',4000)}}
 }
 function inviteCard(r){
  const close=modal('',[h('div',{style:'display:flex;gap:12px;align-items:center'},avatar(r.hash,r.title,56),
    h('div',{style:'min-width:0'},h('b',{style:'font-size:17px',text:(r.verified?'✔ ':'')+r.title}),h('div',{class:'mut',text:(r.is_channel?'Channel':'Group')+' · '+(r.members?r.members.toLocaleString()+(r.is_channel?' subscribers':' members'):'')}))),
   r.about?h('div',{style:'white-space:pre-wrap;font-size:14px;max-height:30vh;overflow:auto',text:r.about}):null,
   r.request_needed?h('div',{class:'mut',style:'font-size:13px',text:'Admins must approve your request to join.'}):null],
   [{t:'Cancel'},{t:r.request_needed?'Request to join':(r.is_channel?'Join channel':'Join group'),c:'p',async fn(c){
     try{const x=await api('/app/api/join',A({q:r.join_q}));c();await loadDialogs();openChat(x.dialog)}
     catch(e){c();toast(e.message,5000)}}}])}
 window.openTgLink=async function(url){
  if(!S.acc){toast('No account selected');return}
  toast('🔗 Opening…',1500);
  try{
   const r=await api('/app/api/tglink',A({url}));
   if(r.type==='external'){if(r.url)_wo(r.url,'_blank','noopener');else toast('This Telegram link can’t be opened here');return}
   if(r.type==='invite')return inviteCard(r);
   await goPeer(r);
  }catch(e){const ra=e&&e.data&&e.data.retry_after;toast(ra?'⏳ Telegram flood limit — wait '+dur(ra):e.message,5000)}
 };
})();
'''
