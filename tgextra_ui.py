"""tgextra_ui.py — front-end for tgextra.py (injected as a third <script> in tgui.UI_PAGE).

  "/" command popup + Menu button · @mention popup · inline bots (@gif_bot cats) · richer chat-list menu
  (mute durations, mark unread, folders, clear history, block, report) · "Join" bar for chats you are not in.
Light by design: one popup element, results are text rows (no thumbnails), caches hold <= 20 chats / 90 s.
"""

EXTRA_JS = r'''
(function(){
const st=document.createElement('style');st.textContent=`
#xpop{position:fixed;display:none;z-index:70;max-height:42vh;overflow:auto;background:var(--bg);border:1px solid var(--bd);border-radius:14px;box-shadow:0 8px 28px rgba(0,0,0,.28);padding:4px;-webkit-overflow-scrolling:touch}
.xi{display:flex;gap:10px;align-items:center;padding:7px 10px;border-radius:9px;cursor:pointer}.xi.on,.xi:hover{background:var(--hov)}
.xi .xm{min-width:0;flex:1}.xi b{font-weight:600;display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.xi small{color:var(--mut);display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.xi .xk{font-size:18px;width:26px;text-align:center;flex:none}.xh{padding:6px 10px;color:var(--mut);font-size:12.5px}
#xmenu{font-weight:700;font-size:13px;color:var(--acc);padding:0 10px;width:auto}
#xjoin{padding:10px;text-align:center;border-top:1px solid var(--bd)}#xjoin button{background:var(--acc);color:#fff;font-weight:700;border-radius:10px;padding:9px 28px}
`;document.head.append(st);

const gx=(p,q)=>api('/app/api/x/'+p+'?'+Q(Object.assign({acc:S.acc},q||{})));
const px=(p,b)=>api('/app/api/x/'+p,A(b));
const dur=s=>s>=60?Math.floor(s/60)+' min '+(s%60)+' s':s+' s';
const err=e=>{const r=e&&e.data&&e.data.retry_after;toast(r?'⏳ Telegram flood limit — wait '+dur(r):(e&&e.message)||'Error',5000)};
const txt=$('#txt'),pop=h('div',{id:'xpop'});document.body.append(pop);
const X={mode:null,rows:[],idx:0,cache:new Map(),t:0,seq:0};

/* ───────── popup core ───────── */
function place(){const r=$('#box').getBoundingClientRect();pop.style.left=Math.max(6,r.left)+'px';pop.style.width=Math.min(r.width,560)+'px';pop.style.bottom=(innerHeight-r.top+6)+'px'}
function hide(){pop.style.display='none';pop.replaceChildren();X.mode=null;X.rows=[];X.idx=0}
function paint(){[...pop.querySelectorAll('.xi')].forEach((el,i)=>el.classList.toggle('on',i===X.idx));const on=pop.querySelector('.xi.on');if(on&&on.scrollIntoView)on.scrollIntoView({block:'nearest'})}
function show(mode,rows,head,foot){
 if(!rows.length&&!head){hide();return}
 X.mode=mode;X.rows=rows;X.idx=Math.min(X.idx,Math.max(0,rows.length-1));pop.replaceChildren();
 if(head)pop.append(h('div',{class:'xh',text:head}));
 rows.slice(0,60).forEach((r,i)=>{const el=h('div',{class:'xi',on:{mousedown(e){e.preventDefault()},click(){pick(i)}}},
   r.av?r.av:(r.ic?h('span',{class:'xk',text:r.ic}):null),h('div',{class:'xm'},h('b',{text:r.a}),r.b?h('small',{text:r.b}):null));pop.append(el)});
 if(foot)pop.append(foot);
 place();pop.style.display='block';paint()}
function pick(i){const r=X.rows[i];if(!r)return;const m=X.mode;hide();r.fn(m)}

/* ───────── "/" bot commands + Menu button ───────── */
async function getCmds(){
 const id=S.chat,d=S.cd;if(!id||!d)return null;
 if(!(d.type==='group'||(d.type==='user'&&d.bot)))return null;
 const c=X.cache.get(id);if(c&&Date.now()-c.t<90000)return c.v;
 try{const v=await gx('commands',{chat:id});X.cache.set(id,{t:Date.now(),v});if(X.cache.size>20)X.cache.delete(X.cache.keys().next().value);return v}catch(e){return null}}
function cmdRows(c,q){
 const priv=S.cd&&S.cd.type==='user',ql=q.toLowerCase();
 return c.commands.filter(x=>x.c.toLowerCase().startsWith(ql)).map(x=>({ic:'⌘',a:'/'+x.c+(c.multi&&x.b?'@'+x.b:''),b:x.d+(c.multi&&x.n?'  ·  '+x.n:''),
  fn(){const t='/'+x.c+(c.multi&&x.b?'@'+x.b:'');txt.value=priv?t:t+' ';try{autosize()}catch(e){}txt.focus();if(priv){try{send()}catch(e){}}}}))}
async function openMenu(){
 const c=await getCmds();if(!c||(!c.commands.length&&!(c.menu&&c.menu.t==='webapp')))return toast('This chat has no bot commands');
 const rows=cmdRows(c,'');
 if(c.menu&&c.menu.t==='webapp')rows.unshift({ic:'🌐',a:c.menu.text||'Open app',b:'Opens the bot’s web app in a new tab',fn(){window.open(c.menu.url,'_blank','noopener')}});
 show('menu',rows,'Bot commands')}
const mb=h('button',{class:'ib',id:'xmenu',title:'Bot commands',style:'display:none',on:{click(e){e.preventDefault();pop.style.display==='block'&&X.mode==='menu'?hide():openMenu()}}});
$('#pillbox').prepend(mb);
async function updMenuBtn(){const id=S.chat;mb.style.display='none';const c=await getCmds();if(S.chat!==id||!c)return;
 if((c.commands||[]).length||(c.menu&&c.menu.t==='webapp')){mb.textContent=S.cd.type==='user'?'☰ Menu':'/';mb.style.display=''}}

/* ───────── @mention ───────── */
let mT=0;
async function mentionSearch(q,tokLen){
 const my=++X.seq;let r;try{r=(await gx('mentions',{chat:S.chat,q})).items}catch(e){return}
 if(my!==X.seq)return;
 show('mention',r.map(u=>({av:avatar(u.id,u.name,30),a:u.name,b:'@'+u.username,fn(){const v=txt.value,pos=txt.selectionStart,b=v.slice(0,pos).replace(/@[A-Za-z0-9_]*$/,'@'+u.username+' ');txt.value=b+v.slice(pos);txt.selectionStart=txt.selectionEnd=b.length;try{autosize()}catch(e){}txt.focus()}})))}

/* ───────── inline bots (@gif_bot cats) ───────── */
let iT=0;const KI={gif:'🎞',photo:'🖼',video:'🎬',audio:'🎵',voice:'🎤',sticker:'🙂',article:'📰',file:'📄',venue:'📍',contact:'👤',game:'🎮'};
async function inlineSearch(bot,q,offset,append){
 const my=++X.seq;let r;
 try{r=await gx('inline',{chat:S.chat,bot,q,offset:offset||''})}catch(e){if(my===X.seq){const m=(e&&e.message)||'';show('inline',[],m.includes('inline')?'This bot has no inline mode':m||'Inline error')}return}
 if(my!==X.seq)return;
 const rows=r.items.map((it,i)=>({ic:KI[it.k]||'•',a:it.t||it.d||(it.k.toUpperCase()+' #'+(i+1)),b:it.t?it.d:'',
  async fn(){try{await px('inline/send',{chat:S.chat,query_id:r.qid,result_id:it.id});txt.value='';try{autosize()}catch(e){}try{reloadChatMsgs()}catch(e){}}catch(e){err(e)}}}));
 const foot=r.next?h('div',{class:'xi',style:'justify-content:center',on:{mousedown(e){e.preventDefault()},click(){inlineSearch(bot,q,r.next)}}},h('b',{text:'Load more…'})):null;
 show('inline',rows,rows.length?'@'+bot+' · '+q:'No results',foot)}

/* ───────── typing detection ───────── */
async function onInput(){
 const v=txt.value,pos=txt.selectionStart,before=v.slice(0,pos);let m;
 clearTimeout(mT);clearTimeout(iT);
 if((m=/^\/([A-Za-z0-9_]*)(?:@\w*)?$/.exec(before))){
  const c=await getCmds();if(!c||txt.value.slice(0,txt.selectionStart)!==before){return hide()}
  const rows=cmdRows(c,m[1]);rows.length?show('cmd',rows):hide();return}
 if(S.cd&&S.cd.type==='group'&&(m=/(?:^|\s)@([A-Za-z0-9_]{0,32})$/.exec(before))){mT=setTimeout(()=>mentionSearch(m[1]),220);return}
 if((m=/^@([A-Za-z][A-Za-z0-9_]{2,30}[Bb][Oo][Tt])\s([\s\S]{0,256})$/.exec(v))){const bot=m[1],q=m[2];iT=setTimeout(()=>inlineSearch(bot,q),450);return}
 if(X.mode&&X.mode!=='menu')hide()}
txt.addEventListener('input',onInput);
txt.addEventListener('keydown',e=>{
 if(pop.style.display!=='block'||!X.rows.length)return;
 const k=e.key;
 if(k==='ArrowDown'||k==='ArrowUp'){e.preventDefault();e.stopImmediatePropagation();X.idx=(X.idx+(k==='ArrowDown'?1:-1)+X.rows.length)%X.rows.length;paint()}
 else if(k==='Tab'||(k==='Enter'&&!e.shiftKey)){
  if(k==='Enter'&&X.mode==='cmd'&&txt.value.trim().toLowerCase()===X.rows[X.idx].a.toLowerCase()){hide();return}   // command already typed in full -> Enter sends it
  e.preventDefault();e.stopImmediatePropagation();pick(X.idx)}
 else if(k==='Escape'){e.preventDefault();e.stopImmediatePropagation();hide()}
},true);
txt.addEventListener('blur',()=>setTimeout(()=>{if(document.activeElement!==txt&&X.mode!=='menu')hide()},180));
document.addEventListener('mousedown',e=>{if(X.mode==='menu'&&!pop.contains(e.target)&&e.target!==mb)hide()},true);
addEventListener('resize',()=>{if(pop.style.display==='block')place()});

/* ───────── Join bar (public chats opened from links / search that you have not joined) ───────── */
function joinBar(d){
 const old=$('#xjoin');if(old)old.remove();
 const comp=$('#comp');if(!(d&&d.left&&d.username&&S.chat===d.id))return;
 const b=h('button',{text:d.type==='channel'?'Join channel':'Join group',on:{async click(){b.disabled=true;
   try{await api('/app/api/join',A({q:'@'+d.username}));d.left=false;bar.remove();comp.style.display='';toast('✅ Joined');loadDialogs()}catch(e){b.disabled=false;err(e)}}}});
 const bar=h('div',{id:'xjoin'},b);comp.style.display='none';comp.after(bar)}
const _oc=window.openChat;
window.openChat=async function(d,j){
 const o=$('#xjoin');if(o)o.remove();hide();mb.style.display='none';
 const r=await _oc.apply(this,arguments);
 try{joinBar(d);updMenuBtn()}catch(e){}
 return r};

/* ───────── chat-list menu (right-click / long-press on a chat) ───────── */
const MUTES=[[3600,'1 hour'],[28800,'8 hours'],[172800,'2 days'],[604800,'1 week'],[-1,'Forever']];
async function setMute(d,sec){try{await px('mute',{chat:d.id,seconds:sec});d.muted=sec!==0;toast(sec?'🔇 Muted':'🔔 Unmuted');loadDialogs()}catch(e){err(e)}}
function muteDlg(d){let v=MUTES[0][0];
 const sel=h('select',{style:'width:100%;padding:9px;border-radius:9px;border:1px solid var(--bd);background:var(--bg)',on:{change(){v=+sel.value}}},MUTES.map(([s,l])=>h('option',{value:s,text:l})));
 modal('Mute notifications',[h('div',{class:'mut',text:'Mute “'+d.name+'” for:'}),sel],[{t:'Cancel'},{t:'Mute',c:'p',fn(c){c();setMute(d,v)}}])}
async function markUnread(d){try{await px('unread',{chat:d.id,unread:true});d.unread=d.unread||1;toast('Marked as unread');loadDialogs()}catch(e){err(e)}}
function clearDlg(d){const cb=h('input',{type:'checkbox'}),canAll=d.type==='user'||d.owner;
 modal('Clear history',[h('div',{text:'Delete all messages in “'+d.name+'”?'}),
  canAll?h('label',{style:'display:flex;gap:8px;align-items:center;margin-top:8px'},cb,h('span',{text:d.type==='user'?'Also delete for '+d.name:'Delete for everyone'})):null],
  [{t:'Cancel'},{t:'Clear',c:'d',async fn(c){try{await px('clear',{chat:d.id,revoke:cb.checked});c();toast('🧹 History cleared');if(S.chat===d.id)try{reloadChatMsgs()}catch(e){}loadDialogs()}catch(e){err(e)}}}])}
function reportDlg(d){let reason='spam';const ta=h('textarea',{rows:2,placeholder:'Details (optional)',style:'width:100%;padding:8px;border-radius:9px;border:1px solid var(--bd);background:var(--bg)'});
 const sel=h('select',{style:'width:100%;padding:9px;border-radius:9px;border:1px solid var(--bd);background:var(--bg)',on:{change(){reason=sel.value}}},[['spam','Spam'],['violence','Violence'],['porn','Pornography'],['child','Child abuse'],['other','Other']].map(([v,l])=>h('option',{value:v,text:l})));
 modal('Report “'+d.name+'”',[sel,ta],[{t:'Cancel'},{t:'Report',c:'d',async fn(c){try{await px('report',{chat:d.id,reason,text:ta.value});c();toast('🚩 Reported — thank you')}catch(e){err(e)}}}])}
async function folderDlg(d){
 let r;try{r=(await gx('folders',{chat:d.id})).folders}catch(e){return err(e)}
 if(!r.length)return toast('You have no folders yet — create one in Telegram (Settings → Folders)',5000);
 const rows=r.map(f=>{const i=h('input',{type:'checkbox'});i.checked=f.has;i.style.cssText='width:18px;height:18px;accent-color:var(--acc)';
  i.onchange=async()=>{i.disabled=true;try{await px('folder',{chat:d.id,folder:f.id,add:i.checked});f.has=i.checked;loadDialogs()}catch(e){i.checked=!i.checked;err(e)}i.disabled=false};
  return h('label',{style:'display:flex;justify-content:space-between;align-items:center;padding:8px 2px'},h('span',{text:'📁 '+f.title}),i)});
 modal('Add “'+d.name+'” to folders',rows,[{t:'Done',c:'p',fn(c){c()}}])}
window.chatMenu=function(x,y,d){
 const isArch=!!d.archived||S.archived,isUser=d.type==='user',me=d.self;
 showMenu(x,y,[
  {ic:d.pinned?'📍':'📌',t:d.pinned?'Unpin':'Pin',fn:()=>chatAct('pin',d,{pin:!d.pinned})},
  d.muted?{ic:'🔔',t:'Unmute',fn:()=>setMute(d,0)}:{ic:'🔇',t:'Mute…',fn:()=>muteDlg(d)},
  (d.unread||d.mentions)?{ic:'✓',t:'Mark as read',fn:()=>api('/app/api/read',A({chat:d.id,max_id:0})).then(()=>{d.unread=0;d.mentions=0;drawList()})}:{ic:'●',t:'Mark as unread',fn:()=>markUnread(d)},
  {ic:'📁',t:'Add to folder…',fn:()=>folderDlg(d)},
  {ic:isArch?'📤':'🗄',t:isArch?'Unarchive Chat':'Archive Chat',fn:()=>chatAct('archive',d,{archive:!isArch})},
  (isUser&&!me&&!d.bot)?{ic:'⛔',t:'Block user',fn:()=>confirmBox('Block '+d.name+'?','Block',async()=>{try{await api('/app/api/user/block',A({user:d.id,block:true}));toast('⛔ Blocked')}catch(e){toast(e.message)}},true)}:null,
  (!me&&!(d.type==='channel'&&!d.owner))?{ic:'🧹',t:'Clear history…',fn:()=>clearDlg(d)}:null,
  !me?{ic:'🚩',t:'Report…',fn:()=>reportDlg(d)}:null,
  {ic:'🗑',t:isUser?'Delete chat':'Leave',red:true,fn:()=>confirmBox((isUser?'Delete this chat?':'Leave this chat?'),'Confirm',()=>chatAct('delete',d,{}),true)}
 ].filter(Boolean))};
})();
'''
