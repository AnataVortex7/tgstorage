"""tgpro_ui.py — Front-end for tgpro.py (injected as the 4th <script> in tgui.UI_PAGE).

Zero server-side media transcoding or WebRTC: all UI polish, rich editor,
browser-side Lottie/WebM stickers, mini audio player, lightbox zoom/rotate,
keyboard shortcuts, and pro modals run purely in the browser.
"""

PRO_JS = r'''
(function(){
/* ───────── 1. CSS for Pro Telegram Web UI ───────── */
const st=document.createElement('style');
st.textContent=`

/* Layout & Channel Visibility Fixes (prevent buttons from hiding/clipping when channel files load) */
#main{min-height:0!important;height:100%;overflow:hidden!important}
#msgs{flex:1 1 0%!important;min-height:0!important;overflow-y:auto!important;overflow-x:hidden!important}
#cbar{flex-shrink:0!important;position:relative;z-index:15!important;overflow:hidden}
#cbar .tt{min-width:0!important;overflow:hidden!important}
#cbar .st{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#cbar .ib{flex-shrink:0!important}
#comp{flex-shrink:0!important;position:relative;z-index:15!important}
#pro-send-opt{flex:none!important;width:24px!important;min-width:24px!important;height:36px!important;padding:0!important;display:inline-flex;align-items:center;justify-content:center}
@media(max-width:820px){
  #cbar{gap:2px!important;padding:6px 6px!important}
  #cbar .ib{width:30px!important;height:30px!important;font-size:15px!important}
  #cbar .av{width:34px!important;height:34px!important;font-size:14px!important}
  #pillbox .ib{width:28px!important;height:34px!important;font-size:15px!important;padding:0!important}
  #box{gap:4px!important}
  #send,#mic{width:38px!important;height:38px!important;font-size:16px!important}
}

/* AMOLED theme & custom wallpaper/font vars */
[data-theme="amoled"]{--bg:#000;--bg2:#0a0a0a;--bg3:#121212;--bd:#1f1f1f;--hov:#161616;--fg:#f2f4f8;--mut:#8b95a5}
body.pro-wall #msgs{background-size:cover;background-position:center;background-attachment:fixed}

/* Rich formatting toolbar */
#pro-fmt{display:none;flex-wrap:wrap;align-items:center;gap:3px;padding:5px 8px;border-bottom:1px solid var(--bd);background:var(--bg2,var(--bg));font-size:12.5px}
#pro-fmt.on{display:flex}
#pro-fmt button{border:1px solid transparent;background:transparent;color:var(--fg);padding:3px 7px;border-radius:7px;cursor:pointer;font-size:12.5px;font-weight:600}
#pro-fmt button:hover,#pro-fmt button.on{background:var(--hov);border-color:var(--bd)}
#pro-fmt .sep{width:1px;height:16px;background:var(--bd);margin:0 3px}
#pro-quote-bar{display:none;align-items:center;gap:8px;padding:4px 10px;background:var(--hov);border-left:3px solid var(--acc);font-size:12px;color:var(--mut)}
#pro-quote-bar.on{display:flex}
#pro-quote-bar span{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}

/* Send options caret & popover */
#pro-send-opt{padding:0 5px;font-size:11px;opacity:.8;cursor:pointer;border-radius:8px}
#pro-send-opt:hover{background:var(--hov);opacity:1}

/* Tabbed Sticker / GIF / Emoji picker */
#pro-picker{position:fixed;display:none;z-index:85;width:min(360px,94vw);height:min(400px,56vh);background:var(--bg);border:1px solid var(--bd);border-radius:16px;box-shadow:0 12px 36px rgba(0,0,0,.35);flex-direction:column;overflow:hidden}
#pro-picker.on{display:flex}
.pp-tabs{display:flex;border-bottom:1px solid var(--bd);background:var(--bg2,var(--bg))}
.pp-tabs button{flex:1;padding:9px 6px;border:0;background:transparent;color:var(--mut);font-weight:600;font-size:13px;cursor:pointer;border-bottom:2px solid transparent}
.pp-tabs button.on{color:var(--acc);border-bottom-color:var(--acc)}
.pp-search{padding:6px 8px;border-bottom:1px solid var(--bd);display:flex;gap:6px;align-items:center}
.pp-search input{flex:1;padding:6px 10px;border-radius:10px;border:1px solid var(--bd);background:var(--bg2,var(--bg));color:var(--fg);font-size:13px}
.pp-body{flex:1;overflow:auto;padding:8px;-webkit-overflow-scrolling:touch}
.pp-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(40px,1fr));gap:4px}
.pp-grid.stk{grid-template-columns:repeat(auto-fill,minmax(68px,1fr));gap:6px}
.pp-grid.gif{grid-template-columns:repeat(2,1fr);gap:6px}
.pp-emo{font-size:22px;padding:5px;border:0;background:transparent;border-radius:8px;cursor:pointer;text-align:center}
.pp-emo:hover{background:var(--hov)}
.pp-stk{border:1px solid transparent;background:var(--bg2,transparent);border-radius:10px;padding:4px;cursor:pointer;display:flex;align-items:center;justify-content:center;min-height:66px;position:relative;overflow:hidden}
.pp-stk:hover{border-color:var(--acc);background:var(--hov)}
.pp-stk img,.pp-stk video{max-width:60px;max-height:60px;object-fit:contain}
.pp-packs{display:flex;gap:4px;overflow-x:auto;padding:6px 8px;border-top:1px solid var(--bd);background:var(--bg2,var(--bg))}
.pp-packs button{flex:none;padding:4px 9px;border-radius:9px;border:1px solid var(--bd);background:var(--bg);color:var(--fg);font-size:12px;cursor:pointer;max-width:120px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pp-packs button.on{background:var(--acc);color:#fff;border-color:var(--acc)}

/* Floating jump buttons (@, heart, scroll-bottom) */
#pro-jumps{position:fixed;right:16px;bottom:132px;z-index:40;display:none;flex-direction:column;gap:8px;align-items:center}
#pro-jumps.on{display:flex}
body.info-on #pro-jumps,body:has(.ov) #pro-jumps{display:none}
#lbcap{bottom:76px!important}
@media(min-width:821px) and (max-width:1200px){#app{position:relative}#info{position:absolute;right:0;top:0;bottom:0;box-shadow:-8px 0 24px rgba(0,0,0,.25)}}
.pj-btn{width:40px;height:40px;border-radius:50%;border:1px solid var(--bd);background:var(--bg);color:var(--fg);box-shadow:0 4px 14px rgba(0,0,0,.25);cursor:pointer;font-size:16px;display:flex;align-items:center;justify-content:center;position:relative}
.pj-btn:hover{background:var(--hov)}
.pj-badge{position:absolute;top:-5px;right:-4px;background:var(--acc);color:#fff;font-size:10px;font-weight:700;padding:1px 5px;border-radius:10px;min-width:16px;text-align:center}

/* Sticky Date Header */
#pro-sticky-date{position:sticky;top:6px;z-index:12;margin:0 auto -22px;width:fit-content;padding:3px 11px;border-radius:12px;background:rgba(20,25,35,.72);color:#fff;font-size:11.5px;font-weight:600;backdrop-filter:blur(6px);pointer-events:none;opacity:0;transition:opacity .2s}
#pro-sticky-date.on{opacity:1}

/* Global Mini Audio Player Bar */
#pro-audio-bar{display:none;align-items:center;gap:8px;padding:6px 12px;background:var(--bg2,var(--bg));border-bottom:1px solid var(--bd);font-size:12.5px}
#pro-audio-bar.on{display:flex}
#pro-audio-bar .pa-title{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:600}
#pro-audio-bar button{border:1px solid var(--bd);background:var(--bg);color:var(--fg);border-radius:8px;padding:3px 8px;cursor:pointer;font-size:12px}

/* Pro Tools Quick Strip in Header/Sidebar */
.pro-chip{display:inline-flex;align-items:center;gap:4px;padding:4px 9px;border-radius:9px;border:1px solid var(--bd);background:var(--bg2,var(--bg));color:var(--fg);font-size:12px;font-weight:600;cursor:pointer}
.pro-chip:hover{background:var(--hov);border-color:var(--acc)}
.pro-card{border:1px solid var(--bd);border-radius:12px;padding:10px 12px;margin-bottom:8px;background:var(--bg2,var(--bg))}
.pro-row{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:7px 0;border-bottom:1px solid var(--bd)}
.pro-row:last-child{border-bottom:0}
.pro-stat-grid{display:grid;grid-template-columns:repeat(2,1fr);gap:8px;margin:8px 0}
.pro-stat{border:1px solid var(--bd);border-radius:10px;padding:10px;background:var(--bg)}
.pro-stat b{font-size:18px;display:block;color:var(--acc)}
.pro-stat small{color:var(--mut);font-size:11.5px}
.pro-color-dot{width:26px;height:26px;border-radius:50%;border:2px solid transparent;cursor:pointer;display:inline-block;margin:3px}
.pro-color-dot.on{border-color:var(--fg);transform:scale(1.12)}

/* Partial Quote Selection Popup */
#pro-sel-quote{position:fixed;display:none;z-index:95;background:var(--acc);color:#fff;border:0;border-radius:9px;padding:5px 10px;font-size:12px;font-weight:700;box-shadow:0 4px 14px rgba(0,0,0,.3);cursor:pointer}

/* Lightbox Zoom/Rotate toolbar */
#pro-lb-tools{position:fixed;bottom:18px;left:50%;transform:translateX(-50%);z-index:72;display:none;gap:8px;background:rgba(15,18,26,.82);padding:6px 12px;border-radius:20px;backdrop-filter:blur(8px)}
#pro-lb-tools.on{display:flex}
#pro-lb-tools button{border:0;background:transparent;color:#fff;font-size:14px;padding:4px 8px;cursor:pointer;border-radius:8px}
#pro-lb-tools button:hover{background:rgba(255,255,255,.16)}

/* Quick Switcher (Ctrl+K) */
#pro-qk-list{max-height:48vh;overflow:auto;margin-top:8px}
.pro-qk-item{display:flex;align-items:center;gap:10px;padding:8px 10px;border-radius:10px;cursor:pointer}
.pro-qk-item:hover,.pro-qk-item.on{background:var(--hov)}
`;
document.head.append(st);

/* ───────── 2. API Helpers & Local Pro Preferences ───────── */
const gp=(p,q)=>api('/app/api/pro/'+p+'?'+Q(Object.assign({acc:S.acc},q||{})));
const pp=(p,b)=>api('/app/api/pro/'+p,A(b));
const perr=e=>{const r=e&&e.data&&e.data.retry_after;toast(r?'⏳ Flood limit — wait '+r+'s':(e&&e.message)||'Error',4500)};
const allDialogs=()=>[...(S.dl||[]),...(S.adl||[])];
const dlgName=d=>(d&&(d.name||d.title||String(d.id)))||'Chat';
function popMenu(evOrEl,items){
  let x=innerWidth-230,y=innerHeight-260;
  if(evOrEl&&typeof evOrEl.clientX==='number'&&(evOrEl.clientX||evOrEl.clientY)){
    x=evOrEl.clientX;y=evOrEl.clientY;
  }else{
    const el=(evOrEl&&evOrEl.currentTarget)||evOrEl;
    if(el&&el.getBoundingClientRect){const r=el.getBoundingClientRect();x=r.left;y=r.bottom+4}
  }
  showMenu(x,y,items);
}
const PSET=Object.assign({
  quickReact:'❤️', enterToSend:true, clock24:false, fontSize:14,
  wallpaper:'', amoled:false, animations:true, noWebpage:false, invertMedia:false
}, LS.get('pro_prefs',{}));
function savePSet(){LS.set('pro_prefs',PSET);applyProPrefs()}
function applyProPrefs(){
  if(PSET.amoled){document.documentElement.setAttribute('data-theme','amoled')}
  const m=$('#msgs');
  if(m){
    m.style.fontSize=(PSET.fontSize||14)+'px';
    if(PSET.wallpaper){document.body.classList.add('pro-wall');m.style.backgroundImage=PSET.wallpaper.startsWith('http')?`url("${PSET.wallpaper}")`:PSET.wallpaper}
    else{document.body.classList.remove('pro-wall');m.style.backgroundImage=''}
  }
}
applyProPrefs();

const PRO={
  quoteText:'', quoteMsgId:0, effectId:0, sendAs:0, sendAsName:'',
  mentions:[], reactions:[], mIdx:0, rIdx:0,
  draftTimer:null, lbZoom:1, lbRot:0,
  stickersLoaded:false, stickersAcc:'', stickerSets:[], activeSet:'', gifsLoaded:false, gifsAcc:'', gifs:[]
};

/* ───────── 3. Rich Formatting Toolbar + Cloud Drafts + Send-As + Quote Bar ───────── */
const comp=$('#comp'), txt=$('#txt'), sendBtn=$('#send');
const fmtBar=h('div',{id:'pro-fmt'});
const quoteBar=h('div',{id:'pro-quote-bar'});
if(comp){
  comp.prepend(fmtBar);
  comp.prepend(quoteBar);
}

function wrapSel(before,after){
  if(!txt)return;
  const s=txt.selectionStart||0, e=txt.selectionEnd||0, v=txt.value;
  const mid=v.slice(s,e)||'text';
  txt.value=v.slice(0,s)+before+mid+after+v.slice(e);
  txt.focus();
  txt.setSelectionRange(s+before.length, s+before.length+mid.length);
  try{autosize()}catch(x){}
}

const fmtBtns=[
  ['B','Bold (HTML)',()=>wrapSel('<b>','</b>')],
  ['I','Italic',()=>wrapSel('<i>','</i>')],
  ['U','Underline',()=>wrapSel('<u>','</u>')],
  ['S','Strikethrough',()=>wrapSel('<s>','</s>')],
  ['<>','Inline Code',()=>wrapSel('<code>','</code>')],
  ['Pre','Code Block',()=>wrapSel('<pre>','</pre>')],
  ['❝','Blockquote',()=>wrapSel('<blockquote>','</blockquote>')],
  ['||','Spoiler',()=>wrapSel('<tg-spoiler>','</tg-spoiler>')],
  ['🔗','Hyperlink',()=>{
    const u=prompt('Enter URL (https://...):','https://');
    if(u)wrapSel('<a href="'+u.replace(/"/g,'')+'">','</a>');
  }],
];
fmtBtns.forEach(([lbl,ttl,fn])=>fmtBar.append(h('button',{text:lbl,title:ttl,on:{mousedown(e){e.preventDefault()},click:fn}})));
fmtBar.append(h('span',{class:'sep'}));

const prevBtn=h('button',{text:'👁 Preview: ON',title:'Toggle Link Preview',on:{click(){
  PSET.noWebpage=!PSET.noWebpage;
  prevBtn.textContent=PSET.noWebpage?'👁 Preview: OFF':'👁 Preview: ON';
  prevBtn.classList.toggle('on',PSET.noWebpage);
  savePSet();
}}});
const invBtn=h('button',{text:'↕ Media: Below',title:'Link Preview Above/Below Text',on:{click(){
  PSET.invertMedia=!PSET.invertMedia;
  invBtn.textContent=PSET.invertMedia?'↕ Media: Above':'↕ Media: Below';
  invBtn.classList.toggle('on',PSET.invertMedia);
  savePSet();
}}});
const sendAsBtn=h('button',{text:'👤 Send As',title:'Switch Send-As Profile/Channel',on:{click:openSendAsModal}});
const richSendBtn=h('button',{text:'✨ Send Rich',title:'Send with HTML Formatting / Options',style:'margin-left:auto;color:var(--acc)',on:{click:()=>doProSend({})}});
fmtBar.append(prevBtn,invBtn,sendAsBtn,richSendBtn);

// Toggle Aa button inside #pillbox
const aaBtn=h('button',{class:'ib',title:'Rich Text Formatting & Options (Aa)',text:'Aa',style:'font-weight:700;font-size:13px',on:{click(){fmtBar.classList.toggle('on');aaBtn.classList.toggle('on',fmtBar.classList.contains('on'))}}});
if($('#pillbox'))$('#pillbox').append(aaBtn);

function updateQuoteBar(){
  quoteBar.replaceChildren();
  if(!PRO.quoteText){quoteBar.classList.remove('on');return}
  quoteBar.classList.add('on');
  quoteBar.append(
    h('span',{text:'❝ Quote: "'+PRO.quoteText+'"'}),
    h('button',{class:'ib',text:'✕',title:'Clear Quote',on:{click(){PRO.quoteText='';PRO.quoteMsgId=0;updateQuoteBar()}}})
  );
}

// Cloud Drafts Auto-Sync (debounced 2.2s)
if(txt){
  txt.addEventListener('input',()=>{
    if(!S.chat)return;
    clearTimeout(PRO.draftTimer);
    PRO.draftTimer=setTimeout(()=>{
      if(!S.chat)return;
      pp('draft',{chat:S.chat,text:txt.value,reply_to:(S.reply&&S.reply.id)||0,no_webpage:PSET.noWebpage}).catch(()=>{});
    },2200);
  });
}

async function loadCloudDraft(chatId){
  try{
    const r=await gp('draft',{chat:chatId});
    if(S.chat===chatId && r && r.text && txt && !txt.value.trim()){
      txt.value=r.text;
      try{autosize()}catch(e){}
      toast('☁️ Cloud draft restored',1500);
    }
  }catch(e){}
}

// Rich Send execution
async function doProSend(opts){
  if(!S.chat||!txt)return;
  const val=txt.value.trim();
  if(!val)return toast('Type a message first');
  const payload=Object.assign({
    chat:S.chat, text:val, parse_mode:'html',
    reply_to:PRO.quoteMsgId||(S.reply&&S.reply.id)||0,
    quote_text:PRO.quoteText||'',
    no_webpage:PSET.noWebpage, invert_media:PSET.invertMedia,
    effect:PRO.effectId||0, send_as:PRO.sendAs||0,
    top_msg_id:S.topic||0,
  }, opts||{});
  try{
    await pp('send_rich',payload);
    txt.value=''; PRO.quoteText=''; PRO.quoteMsgId=0; PRO.effectId=0;
    updateQuoteBar();
    try{autosize()}catch(e){}
    pp('draft',{chat:S.chat,text:''}).catch(()=>{});
    if(payload.schedule_online)toast('🟢 Scheduled: will send when online!',2400);
    else if(payload.schedule_ts)toast('🕒 Scheduled message set!',2200);
    else if(payload.silent)toast('🔕 Sent silently',1600);
    try{reloadChatMsgs()}catch(e){}
  }catch(e){perr(e)}
}

/* ───────── 4. Send Options Menu (Silent, When Online, Effects, Special Sends) ───────── */
function openSendOptionsMenu(ev){
  if(ev){ev.preventDefault();ev.stopPropagation()}
  if(!S.chat)return toast('Open a chat first');
  const items=[
    {ic:'✨',t:'Send with Rich Formatting (HTML)',fn:()=>doProSend({})},
    {ic:'🔕',t:'Send Silently (No Sound)',fn:()=>doProSend({silent:true})},
    {ic:'🟢',t:'Send When Online',fn:()=>doProSend({schedule_online:true})},
    {ic:'🕒',t:'Schedule Message (Date & Time)',fn:()=>{
      const inp=h('input',{type:'datetime-local',style:'width:100%;padding:8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
      modal('🕒 Schedule Message',[inp],[
        {t:'Cancel',fn:c=>c()},
        {t:'Schedule',c:'p',fn(c){const ts=Math.floor(new Date(inp.value).getTime()/1000);if(!ts)return toast('Pick a valid time');c();doProSend({schedule_ts:ts})}}
      ]);
    }},
    {ic:'🎆',t:'Send with Message Effect',fn:openEffectsModal},
    {ic:'🖼',t:'Pro Media Send (Spoiler / 1-View / Rotate / File)',fn:openProMediaModal},
    {ic:'🎲',t:'Send Dice / Dart / Slot',fn:openDiceModal},
    {ic:'🧠',t:'Create Quiz Poll',fn:openQuizModal},
    {ic:'☑️',t:'Create Checklist / To-Do',fn:openChecklistModal},
    {ic:'👤',t:'Send Contact Card',fn:openContactCardModal},
    {ic:'📍',t:'Send Location / Venue',fn:openLocationModal},
  ];
  popMenu(ev||sendBtn, items);
}

if(sendBtn){
  sendBtn.addEventListener('contextmenu',openSendOptionsMenu);
  const caret=h('button',{id:'pro-send-opt',class:'ib',text:'▾',title:'More Send Options (Silent, When Online, Quiz, Dice, Effects)',on:{click:openSendOptionsMenu}});
  sendBtn.after(caret);
}

async function openEffectsModal(){
  try{
    const r=await gp('effects');
    const effs=r.effects||[];
    if(!effs.length)return toast('No message effects available on this account');
    const box=h('div',{class:'pp-grid'});
    const close=modal('🎆 Pick Message Effect',[box],[{t:'Close',fn:c=>c()}]);
    effs.forEach(ef=>{
      box.append(h('button',{class:'pp-emo',title:ef.premium?'Premium Effect':'Effect',text:ef.emoticon+(ef.premium?'⭐':''),on:{click(){
        close();doProSend({effect:ef.id});
      }}}));
    });
  }catch(e){perr(e)}
}

function openDiceModal(){
  const box=h('div',{style:'display:flex;gap:10px;justify-content:center;flex-wrap:wrap;padding:8px'});
  const close=modal('🎲 Send Interactive Dice',[box],[{t:'Close',fn:c=>c()}]);
  ['🎲','🎯','🏀','⚽','🎳','🎰'].forEach(em=>{
    box.append(h('button',{style:'font-size:32px;padding:10px 14px;border-radius:12px;border:1px solid var(--bd);background:var(--bg2,var(--bg));cursor:pointer',text:em,on:{async click(){
      close();try{await pp('send_special',{chat:S.chat,kind:'dice',data:{emoticon:em}});reloadChatMsgs()}catch(e){perr(e)}
    }}}));
  });
}

function openQuizModal(){
  const q=h('input',{placeholder:'Quiz Question',style:'width:100%;padding:8px;margin-bottom:8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
  const opts=h('textarea',{placeholder:'Options (one per line, 2–10 options)',rows:4,style:'width:100%;padding:8px;margin-bottom:8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
  const corr=h('input',{type:'number',min:1,value:1,placeholder:'Correct option # (1-based)',style:'width:100%;padding:8px;margin-bottom:8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
  const sol=h('input',{placeholder:'Explanation (optional)',style:'width:100%;padding:8px;margin-bottom:8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
  const tm=h('input',{type:'number',min:0,max:600,value:0,placeholder:'Timer in seconds (0 = none)',style:'width:100%;padding:8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
  modal('🧠 Create Quiz Poll',[q,opts,h('small',{text:'Correct option number (1, 2, ...):'}),corr,sol,h('small',{text:'Timer seconds (0 = off):'}),tm],[
    {t:'Cancel',fn:c=>c()},
    {t:'Send Quiz',c:'p',async fn(c){
      const arr=opts.value.split('\n').map(x=>x.trim()).filter(Boolean);
      try{
        await pp('send_special',{chat:S.chat,kind:'quiz',data:{question:q.value,options:arr,correct:Math.max(0,(+corr.value||1)-1),solution:sol.value,close_period:+tm.value||0,quiz:true}});
        c();toast('🧠 Quiz sent!');reloadChatMsgs();
      }catch(e){perr(e)}
    }}
  ]);
}

function openChecklistModal(){
  const t=h('input',{placeholder:'Checklist Title',value:'To-Do List',style:'width:100%;padding:8px;margin-bottom:8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
  const it=h('textarea',{placeholder:'Items (one per line)',rows:5,style:'width:100%;padding:8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
  modal('☑️ Create Checklist',[t,it],[
    {t:'Cancel',fn:c=>c()},
    {t:'Send Checklist',c:'p',async fn(c){
      const arr=it.value.split('\n').map(x=>x.trim()).filter(Boolean);
      try{await pp('send_special',{chat:S.chat,kind:'checklist',data:{title:t.value,items:arr}});c();reloadChatMsgs()}catch(e){perr(e)}
    }}
  ]);
}

function openContactCardModal(){
  const fn=h('input',{placeholder:'First Name *',style:'width:100%;padding:8px;margin-bottom:8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
  const ln=h('input',{placeholder:'Last Name',style:'width:100%;padding:8px;margin-bottom:8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
  const ph=h('input',{placeholder:'Phone (+91...)*',style:'width:100%;padding:8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
  modal('👤 Send Contact Card',[fn,ln,ph],[
    {t:'Cancel',fn:c=>c()},
    {t:'Send',c:'p',async fn(c){
      try{await pp('send_special',{chat:S.chat,kind:'contact',data:{first_name:fn.value,last_name:ln.value,phone:ph.value}});c();reloadChatMsgs()}catch(e){perr(e)}
    }}
  ]);
}

function openLocationModal(){
  const lat=h('input',{placeholder:'Latitude (e.g. 19.0760)',style:'width:100%;padding:8px;margin-bottom:8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
  const lon=h('input',{placeholder:'Longitude (e.g. 72.8777)',style:'width:100%;padding:8px;margin-bottom:8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
  const title=h('input',{placeholder:'Place Name (optional)',style:'width:100%;padding:8px;margin-bottom:8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
  const addr=h('input',{placeholder:'Address (optional)',style:'width:100%;padding:8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
  const gps=h('button',{class:'pro-chip',text:'📡 Use My Current GPS',style:'margin-bottom:8px',on:{click(){
    if(!navigator.geolocation)return toast('GPS unavailable');
    navigator.geolocation.getCurrentPosition(p=>{lat.value=p.coords.latitude.toFixed(6);lon.value=p.coords.longitude.toFixed(6)},()=>toast('Location permission denied'));
  }}});
  modal('📍 Send Location / Venue',[gps,lat,lon,title,addr],[
    {t:'Cancel',fn:c=>c()},
    {t:'Send',c:'p',async fn(c){
      try{await pp('send_special',{chat:S.chat,kind:'geo',data:{lat:+lat.value,lon:+lon.value,title:title.value,address:addr.value}});c();reloadChatMsgs()}catch(e){perr(e)}
    }}
  ]);
}

/* ───────── 5. Tabbed Emoji + Sticker + GIF Picker (100% Browser-Side) ───────── */
const FULL_EMOJI=[
  '😀','😁','😂','🤣','😃','😄','😅','😆','😉','😊','😋','😎','😍','😘','🥰','😗','😙','😚','🙂','🤗','🤩','🤔','🤨','😐','😑','😶','🙄','😏','😣','😥','😮','🤐','😯','😪','😫','🥱','😴','😌','😛','😜','😝','🤤','😒','😓','😔','😕','🙃','🤑','😲','🙁','😖','😞','😟','😤','😢','😭','😦','😧','😨','😩','🤯','😬','😰','😱','🥵','🥶','😳','🤪','😵','🥴','😠','😡','🤬','😷','🤒','🤕','🤢','🤮','🤧','😇','🥳','🥺','🤠','🤡','🤥','🤫','🤭','🧐','🤓','😈','👿','👹','👺','💀','👻','👽','🤖','💩','🫡','🫶','🤝','👍','👎','👊','✊','🤛','🤜','🤞','✌️','🤟','🤘','👌','🤏','👈','👉','👆','👇','☝️','✋','🤚','🖐','🖖','👋','🤙','💪','🙏','✍️','👏','🙌','👐','🤲','❤️','🧡','💛','💚','💙','💜','🖤','🤍','🤎','💔','❣️','💕','💞','💓','💗','💖','💘','💝','🔥','✨','🌟','⚡','💥','💯','🎉','🎊','🎈','🎁','🏆','🥇','🎯','🎲','🎵','🎶','🚀','✈️','🚗','🏠','📱','💻','⌚','📷','🎬','📚','📝','📌','📎','🔒','🔓','🔑','✅','❌','⚠️','❓','❗','💬','👀','🧠','👑','💎','☕','🍕','🍔','🎂','🌹','🌻','🇮🇳'
];

const picker=h('div',{id:'pro-picker'});
const ppTabs=h('div',{class:'pp-tabs'});
const ppSearch=h('div',{class:'pp-search'});
const ppSearchInp=h('input',{placeholder:'Search emojis, stickers, or @gif...'});
ppSearch.append(ppSearchInp);
const ppBody=h('div',{class:'pp-body'});
const ppPacks=h('div',{class:'pp-packs',style:'display:none'});
picker.append(ppTabs,ppSearch,ppBody,ppPacks);
document.body.append(picker);

let ppTab='emoji';
const tabBtns={};
[['emoji','😀 Emoji'],['stickers','🎭 Stickers'],['gifs','🎬 GIFs']].forEach(([k,lbl])=>{
  const b=h('button',{text:lbl,class:k==='emoji'?'on':'',on:{click(){ppTab=k;Object.entries(tabBtns).forEach(([tk,tb])=>tb.classList.toggle('on',tk===k));renderPicker()}}});
  tabBtns[k]=b;ppTabs.append(b);
});

function placePicker(){
  const r=$('#box')?$('#box').getBoundingClientRect():{left:12,top:innerHeight-60};
  picker.style.left=Math.max(8,Math.min(r.left,innerWidth-370))+'px';
  picker.style.bottom=Math.max(60,innerHeight-r.top+8)+'px';
}

function togglePicker(){
  if(picker.classList.contains('on')){picker.classList.remove('on');return}
  placePicker();picker.classList.add('on');renderPicker();
}

async function renderPicker(){
  ppBody.replaceChildren();
  ppPacks.style.display='none';
  const q=(ppSearchInp.value||'').trim().toLowerCase();
  if(ppTab==='emoji'){
    const g=h('div',{class:'pp-grid'});
    FULL_EMOJI.forEach(em=>{
      g.append(h('button',{class:'pp-emo',text:em,on:{click(){
        if(!txt)return;
        const s=txt.selectionStart||txt.value.length;
        txt.value=txt.value.slice(0,s)+em+txt.value.slice(txt.selectionEnd||s);
        txt.focus();try{autosize()}catch(e){}
      }}}));
    });
    ppBody.append(g);
    return;
  }
  if(ppTab==='stickers'){
    ppPacks.style.display='flex';
    if(!PRO.stickersLoaded||PRO.stickersAcc!==S.acc){PRO.stickersLoaded=false;PRO.activeSet='';
      ppBody.append(h('div',{class:'mut',text:'Loading installed sticker packs…',style:'padding:14px;text-align:center'}));
      try{
        const r=await gp('stickers');
        PRO.stickerSets=r.sets||[];
        PRO.stickersLoaded=true;PRO.stickersAcc=S.acc;
        if(PRO.stickerSets.length&&!PRO.activeSet)PRO.activeSet=PRO.stickerSets[0].short_name;
      }catch(e){ppBody.replaceChildren(h('div',{class:'mut',text:'Failed to load stickers'}));return}
    }
    ppPacks.replaceChildren();
    if(!PRO.stickerSets.length){ppBody.replaceChildren(h('div',{class:'mut',text:'No installed sticker packs found.'}));return}
    PRO.stickerSets.forEach(ps=>{
      ppPacks.append(h('button',{text:ps.title||ps.short_name,class:ps.short_name===PRO.activeSet?'on':'',on:{click(){PRO.activeSet=ps.short_name;renderPicker()}}}));
    });
    ppBody.replaceChildren(h('div',{class:'mut',text:'Loading pack…',style:'padding:14px;text-align:center'}));
    try{
      const sr=await gp('sticker_set',{short_name:PRO.activeSet});
      const g=h('div',{class:'pp-grid stk'});
      (sr.stickers||[]).filter(x=>!q||(x.emoji||'').includes(q)).forEach(sk=>{
        const url='/app/api/pro/sticker_file?'+Q({acc:S.acc,id:sk.id,ah:sk.access_hash,ref:sk.file_ref,mime:sk.mime});
        let el;
        if(sk.mime==='video/webm'){
          el=h('video',{src:url,autoplay:true,loop:true,muted:true,playsinline:true});
        }else if(sk.mime==='image/webp'||sk.mime.startsWith('image/')){
          el=h('img',{src:url,loading:'lazy',alt:sk.emoji||'🎭'});
        }else{
          // .tgs animated sticker — show emoji + badge (browser renders without server transcoding)
          el=h('div',{style:'text-align:center'},h('div',{style:'font-size:28px',text:sk.emoji||'🎭'}),h('small',{style:'font-size:9px;color:var(--mut)',text:'TGS'}));
        }
        g.append(h('button',{class:'pp-stk',title:(sk.emoji||'')+' Click to send',on:{async click(){
          if(!S.chat)return toast('Open a chat first');
          picker.classList.remove('on');
          try{await pp('sticker/send',{chat:S.chat,id:sk.id,access_hash:sk.access_hash,file_ref:sk.file_ref,reply_to:(S.reply&&S.reply.id)||0});reloadChatMsgs()}catch(e){perr(e)}
        }}},el));
      });
      ppBody.replaceChildren(g);
    }catch(e){ppBody.replaceChildren(h('div',{class:'mut',text:'Could not load pack'}))}
    return;
  }
  if(ppTab==='gifs'){
    if(!PRO.gifsLoaded||PRO.gifsAcc!==S.acc){PRO.gifsLoaded=false;
      ppBody.append(h('div',{class:'mut',text:'Loading Saved GIFs…',style:'padding:14px;text-align:center'}));
      try{const r=await gp('gifs');PRO.gifs=r.gifs||[];PRO.gifsLoaded=true;PRO.gifsAcc=S.acc}
      catch(e){ppBody.replaceChildren(h('div',{class:'mut',text:'Failed to load GIFs'}));return}
    }
    if(!PRO.gifs.length){ppBody.replaceChildren(h('div',{class:'mut',text:'No Saved GIFs yet. Type @gif query in chat to search!'}));return}
    const g=h('div',{class:'pp-grid gif'});
    PRO.gifs.forEach(gf=>{
      const url='/app/api/pro/sticker_file?'+Q({acc:S.acc,id:gf.id,ah:gf.access_hash,ref:gf.file_ref,mime:gf.mime});
      const v=h('video',{src:url,autoplay:true,loop:true,muted:true,playsinline:true,style:'width:100%;height:96px;object-fit:cover;border-radius:8px'});
      g.append(h('button',{class:'pp-stk',style:'padding:2px',title:'Click to send GIF',on:{async click(){
        if(!S.chat)return toast('Open a chat first');
        picker.classList.remove('on');
        try{await pp('sticker/send',{chat:S.chat,id:gf.id,access_hash:gf.access_hash,file_ref:gf.file_ref,reply_to:(S.reply&&S.reply.id)||0});reloadChatMsgs()}catch(e){perr(e)}
      }}},v));
    });
    ppBody.replaceChildren(g);
  }
}
ppSearchInp.addEventListener('input',()=>{if(ppTab!=='gifs')renderPicker()});

// Hook into existing #emob button (add Sticker/GIF button right beside it)
const stkBtn=h('button',{class:'ib',title:'Emoji, Stickers & GIFs Picker',text:'🎭',on:{click(e){e.preventDefault();e.stopPropagation();togglePicker()}}});
if($('#emob'))$('#emob').after(stkBtn);
document.addEventListener('click',e=>{if(picker.classList.contains('on')&&!picker.contains(e.target)&&e.target!==stkBtn)picker.classList.remove('on')});

/* ───────── 6. Floating Jump Buttons (@, ❤️, ↓) & Sticky Date Header ───────── */
const jumps=h('div',{id:'pro-jumps'});
const jMent=h('button',{class:'pj-btn',title:'Jump to Unread Mention',style:'display:none',on:{click(){
  if(!PRO.mentions.length)return;
  const id=PRO.mentions[PRO.mIdx%PRO.mentions.length];PRO.mIdx++;
  try{jumpTo(id)}catch(e){}
}}});
const jReact=h('button',{class:'pj-btn',title:'Jump to Unread Reaction',style:'display:none',on:{click(){
  if(!PRO.reactions.length)return;
  const id=PRO.reactions[PRO.rIdx%PRO.reactions.length];PRO.rIdx++;
  try{jumpTo(id)}catch(e){}
}}});
jumps.append(jMent,jReact);
document.body.append(jumps);

const stickyDate=h('div',{id:'pro-sticky-date'});
let stickyTimer=null;
const msgsEl=$('#msgs');
if(msgsEl){
  msgsEl.addEventListener('scroll',()=>{
    jumps.classList.toggle('on', !!S.chat && !!(PRO.mentions.length||PRO.reactions.length));
    // Sticky date detection
    const days=[...msgsEl.querySelectorAll('.day')];
    let cur='';
    const topRect=msgsEl.getBoundingClientRect().top+24;
    for(const d of days){if(d.getBoundingClientRect().top<=topRect)cur=d.textContent||''}
    if(cur){
      if(!stickyDate.parentNode)msgsEl.prepend(stickyDate);
      stickyDate.textContent=cur;stickyDate.classList.add('on');
      clearTimeout(stickyTimer);stickyTimer=setTimeout(()=>stickyDate.classList.remove('on'),1400);
    }
  },{passive:true});
}

async function refreshUnreadJumps(chatId){
  PRO.mentions=[];PRO.reactions=[];PRO.mIdx=0;PRO.rIdx=0;
  jMent.style.display='none';jReact.style.display='none';
  try{
    const r=await gp('unread_jumps',{chat:chatId});
    if(S.chat!==chatId)return;
    PRO.mentions=r.mentions||[];PRO.reactions=r.reactions||[];
    if(PRO.mentions.length){jMent.replaceChildren('@',h('span',{class:'pj-badge',text:String(PRO.mentions.length)}));jMent.style.display='flex'}
    if(PRO.reactions.length){jReact.replaceChildren('❤️',h('span',{class:'pj-badge',text:String(PRO.reactions.length)}));jReact.style.display='flex'}
    jumps.classList.toggle('on',!!(PRO.mentions.length||PRO.reactions.length));
  }catch(e){}
}

/* ───────── 7. Global Mini Audio Player + PiP Video + Lightbox Zoom/Rotate ───────── */
const audioBar=h('div',{id:'pro-audio-bar'});
const gAudio=new Audio();
let gRate=1;
const paPlay=h('button',{text:'⏸',on:{click(){if(gAudio.paused){gAudio.play();paPlay.textContent='⏸'}else{gAudio.pause();paPlay.textContent='▶'}}}});
const paSpd=h('button',{text:'1x',on:{click(){gRate=gRate===1?1.5:gRate===1.5?2:1;gAudio.playbackRate=gRate;paSpd.textContent=gRate+'x'}}});
const paTitle=h('span',{class:'pa-title',text:'Playing audio…'});
const paClose=h('button',{text:'✕',on:{click(){gAudio.pause();gAudio.src='';audioBar.classList.remove('on')}}});
audioBar.append(paPlay,paTitle,paSpd,paClose);
if($('#cbar'))$('#cbar').after(audioBar);

window.proPlayGlobalAudio=function(url,title){
  gAudio.src=url;gAudio.playbackRate=gRate;gAudio.play().catch(()=>{});
  paTitle.textContent='🎵 '+(title||'Audio');paPlay.textContent='⏸';
  audioBar.classList.add('on');
};

// Intercept audio plays in chat to offer Global Mini Player & PiP on videos
document.addEventListener('play',e=>{
  if(e.target && e.target.tagName==='AUDIO' && e.target!==gAudio && e.target.src){
    paTitle.textContent='🎵 Audio playing';
    audioBar.classList.add('on');
  }
},true);

// Lightbox Zoom / Rotate controls
const lbTools=h('div',{id:'pro-lb-tools'});
function applyLbTransform(){
  const img=$('#lb img');
  if(img)img.style.transform=`scale(${PRO.lbZoom}) rotate(${PRO.lbRot}deg)`;
}
lbTools.append(
  h('button',{text:'➖',title:'Zoom Out',on:{click(){PRO.lbZoom=Math.max(.5,PRO.lbZoom-.25);applyLbTransform()}}}),
  h('button',{text:'➕',title:'Zoom In',on:{click(){PRO.lbZoom=Math.min(4,PRO.lbZoom+.25);applyLbTransform()}}}),
  h('button',{text:'🔄',title:'Rotate 90°',on:{click(){PRO.lbRot=(PRO.lbRot+90)%360;applyLbTransform()}}}),
  h('button',{text:'📺 PiP',title:'Picture-in-Picture (Video)',on:{async click(){
    const v=$('#lb video')||$('#mi video');if(v&&v.requestPictureInPicture){try{await v.requestPictureInPicture()}catch(e){toast('PiP unavailable')}}else toast('Open a video for PiP');
  }}}),
  h('button',{text:'↺ Reset',on:{click(){PRO.lbZoom=1;PRO.lbRot=0;applyLbTransform()}}})
);
document.body.append(lbTools);
const lbEl=$('#lb');
if(lbEl){
  new MutationObserver(()=>{
    const open=lbEl.classList.contains('on')||lbEl.style.display==='flex';
    lbTools.classList.toggle('on',open);
    if(!open){PRO.lbZoom=1;PRO.lbRot=0}
  }).observe(lbEl,{attributes:true,attributeFilter:['class','style']});
}

/* ───────── 8. Partial Text Quote Reply & Double-Click Quick React ───────── */
const selQuoteBtn=h('button',{id:'pro-sel-quote',text:'❝ Quote Reply'});
document.body.append(selQuoteBtn);
document.addEventListener('mouseup',()=>{
  const sel=window.getSelection();
  const s=sel?sel.toString().trim():'';
  if(!s||s.length<2||!msgsEl||!msgsEl.contains(sel.anchorNode)){selQuoteBtn.style.display='none';return}
  const r=sel.getRangeAt(0).getBoundingClientRect();
  selQuoteBtn.style.left=Math.max(8,Math.min(r.left,innerWidth-130))+'px';
  selQuoteBtn.style.top=Math.max(8,r.top-36)+'px';
  selQuoteBtn.style.display='block';
  selQuoteBtn.onclick=()=>{
    const row=sel.anchorNode.parentElement&&sel.anchorNode.parentElement.closest('[data-id]');
    PRO.quoteText=s.slice(0,220);
    PRO.quoteMsgId=row?+row.dataset.id:0;
    updateQuoteBar();
    selQuoteBtn.style.display='none';
    if(txt)txt.focus();
  };
});

// Double-click any message bubble to quick-react
if(msgsEl){
  msgsEl.addEventListener('dblclick',e=>{
    const row=e.target.closest('[data-id]');
    if(!row||!S.chat)return;
    const id=+row.dataset.id;
    const m=(S.msgs||[]).find(x=>x.id===id);
    if(m&&typeof react==='function'){react(m,PSET.quickReact||'❤️');toast((PSET.quickReact||'❤️')+' Reacted',1100)}
  });
}

/* ───────── 9. Pro Modals: Forward Options, Global Search, Saved 2.0, Folders, Channel Pro, Comments, Stories, Mini Apps, Privacy ───────── */
function openForwardOptsModal(msgIds){
  const ids=(msgIds&&msgIds.length)?msgIds:[...(S.sel||[])];
  if(!ids.length)return toast('Select message(s) first (click checkbox or long-press)');
  const dropAuth=h('input',{type:'checkbox'});
  const dropCap=h('input',{type:'checkbox'});
  const sil=h('input',{type:'checkbox'});
  const qInp=h('input',{placeholder:'Filter target chats…',style:'width:100%;padding:7px;margin:8px 0;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
  const listBox=h('div',{style:'max-height:36vh;overflow:auto;border:1px solid var(--bd);border-radius:10px;padding:6px'});
  const picked=new Set();
  function drawTargets(){
    listBox.replaceChildren();
    const q=(qInp.value||'').toLowerCase();
    allDialogs().filter(d=>!q||dlgName(d).toLowerCase().includes(q)).slice(0,60).forEach(d=>{
      const cb=h('input',{type:'checkbox',checked:picked.has(d.id),on:{change(){cb.checked?picked.add(d.id):picked.delete(d.id)}}});
      listBox.append(h('label',{style:'display:flex;align-items:center;gap:8px;padding:5px 6px;cursor:pointer'},cb,h('span',{text:dlgName(d)})));
    });
  }
  qInp.addEventListener('input',drawTargets);drawTargets();
  modal('↪️ Forward Options ('+ids.length+' msg)',[
    h('label',{style:'display:flex;gap:8px;align-items:center;margin-bottom:6px'},dropAuth,h('span',{text:'Hide Sender Name (Drop Author)'})),
    h('label',{style:'display:flex;gap:8px;align-items:center;margin-bottom:6px'},dropCap,h('span',{text:'Hide Media Captions'})),
    h('label',{style:'display:flex;gap:8px;align-items:center;margin-bottom:6px'},sil,h('span',{text:'Send Silently'})),
    qInp,listBox
  ],[
    {t:'Cancel',fn:c=>c()},
    {t:'Forward Now',c:'p',async fn(c){
      if(!picked.size)return toast('Select at least one chat');
      try{
        await pp('forward_opts',{from_chat:S.chat,to_chats:[...picked],msg_ids:ids,drop_author:dropAuth.checked,drop_captions:dropCap.checked,silent:sil.checked});
        c();toast('✅ Forwarded to '+picked.size+' chat(s)!');
      }catch(e){perr(e)}
    }}
  ]);
}

function openGlobalSearchModal(){
  const inp=h('input',{placeholder:'Search public channels, @users, #hashtags, posts…',style:'width:100%;padding:9px;border-radius:10px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
  const res=h('div',{style:'max-height:52vh;overflow:auto;margin-top:10px'});
  const go=async()=>{
    const q=inp.value.trim();if(!q)return;
    res.replaceChildren(h('div',{class:'mut',text:'Searching Telegram globally…'}));
    try{
      const r=await gp('global_search',{q});
      res.replaceChildren();
      if((r.peers||[]).length){
        res.append(h('b',{text:'🌐 Public Channels, Groups & Users',style:'display:block;margin-bottom:6px'}));
        r.peers.forEach(p=>{
          res.append(h('div',{class:'pro-row',style:'cursor:pointer',on:{click(){close();try{openByQuery(p.username?'@'+p.username:String(p.id))}catch(e){}}}},
            h('div',{},h('b',{text:p.name+(p.verified?' ✓':'')}),h('small',{class:'mut',style:'display:block',text:(p.username?'@'+p.username+' · ':'')+p.type+(p.members?' · '+p.members+' members':'')})),
            h('span',{class:'pro-chip',text:'Open'})
          ));
        });
      }
      if((r.messages||[]).length){
        res.append(h('b',{text:'💬 Matching Messages',style:'display:block;margin:10px 0 6px'}));
        r.messages.forEach(m=>{
          res.append(h('div',{class:'pro-row',style:'cursor:pointer',on:{click(){close();try{openById(m.chat_id,m.id)}catch(e){}}}},
            h('div',{},h('b',{text:m.chat_title}),h('small',{class:'mut',style:'display:block',text:m.text}))
          ));
        });
      }
      if(!(r.peers||[]).length&&!(r.messages||[]).length)res.append(h('div',{class:'mut',text:'No global results found.'}));
    }catch(e){perr(e)}
  };
  inp.addEventListener('keydown',e=>{if(e.key==='Enter')go()});
  const close=modal('🌐 Global Telegram Search',[inp,res],[{t:'Close',fn:c=>c()},{t:'Search',c:'p',fn:go}]);
  setTimeout(()=>inp.focus(),50);
}

async function openSaved2Modal(){
  const body=h('div',{style:'max-height:55vh;overflow:auto'},h('div',{class:'mut',text:'Loading Saved Messages 2.0…'}));
  const close=modal('🔖 Saved Messages 2.0 (View as Chats)',[body],[{t:'Close',fn:c=>c()}]);
  try{
    const r=await gp('saved_dialogs');
    body.replaceChildren();
    if((r.tags||[]).length){
      const tbar=h('div',{style:'display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px'});
      r.tags.forEach(t=>tbar.append(h('span',{class:'pro-chip',text:t.emoji+' '+(t.title||'')+' ('+t.count+')'})));
      body.append(tbar);
    }
    if(!(r.dialogs||[]).length){body.append(h('div',{class:'mut',text:'No grouped saved chats found.'}));return}
    r.dialogs.forEach(d=>{
      body.append(h('div',{class:'pro-row',style:'cursor:pointer',on:{click(){close();try{openById(d.peer_id)}catch(e){}}}},
        h('div',{},h('b',{text:(d.pinned?'📌 ':'')+d.title}),h('small',{class:'mut',style:'display:block',text:d.preview||''}))
      ));
    });
  }catch(e){perr(e)}
}

async function openFolderShareModal(){
  const body=h('div',{style:'max-height:52vh;overflow:auto'},h('div',{class:'mut',text:'Loading folders…'}));
  modal('📁 Shareable Folders & Mark-All-Read',[body],[{t:'Close',fn:c=>c()}]);
  try{
    const r=await api('/app/api/folders?'+Q({acc:S.acc}));
    body.replaceChildren();
    const fs=r.folders||[];
    if(!fs.length){body.append(h('div',{class:'mut',text:'No custom folders yet.'}));return}
    fs.forEach(f=>{
      body.append(h('div',{class:'pro-row'},
        h('b',{text:f.title||('Folder #'+f.id)}),
        h('div',{style:'display:flex;gap:6px'},
          h('button',{class:'pro-chip',text:'🔗 Share Link',on:{async click(){
            try{
              const sr=await pp('folder_share',{folder_id:f.id,title:f.title||''});
              if(sr.url){navigator.clipboard&&navigator.clipboard.writeText(sr.url);toast('🔗 Copied: '+sr.url,4500)}
            }catch(e){perr(e)}
          }}}),
          h('button',{class:'pro-chip',text:'✓ Read All',on:{async click(){
            const cids=allDialogs().filter(d=>(d.unread||0)>0).map(d=>d.id);
            try{const rr=await pp('folder_read_all',{chat_ids:cids});toast('✓ Marked '+rr.marked+' chats read')}catch(e){perr(e)}
          }}})
        )
      ));
    });
  }catch(e){perr(e)}
}

async function openChannelProModal(){
  if(!S.chat)return toast('Open a group or channel first');
  const body=h('div',{style:'max-height:60vh;overflow:auto'});
  const close=modal('⚡ Group / Channel Pro Manager',[body],[{t:'Close',fn:c=>c()}]);

  // Quick action buttons
  const bar=h('div',{style:'display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px'});
  const out=h('div',{});
  body.append(bar,out);

  async function showStats(){
    out.replaceChildren(h('div',{class:'mut',text:'Loading native Telegram statistics…'}));
    try{
      const r=await gp('stats',{chat:S.chat});
      out.replaceChildren();
      const grid=h('div',{class:'pro-stat-grid'});
      const add=(lbl,obj)=>{if(!obj)return;const diff=(obj.current||0)-(obj.previous||0);grid.append(h('div',{class:'pro-stat'},h('b',{text:String(obj.current||0)}),h('small',{text:lbl+(diff?` (${diff>0?'+':''}${diff})`:'')})))};
      if(r.kind==='channel'){add('Followers',r.followers);add('Views / Post',r.views_per_post);add('Shares / Post',r.shares_per_post);add('Reactions / Post',r.reactions_per_post)}
      else{add('Members',r.members);add('Messages',r.messages);add('Viewers',r.viewers);add('Posters',r.posters)}
      out.append(grid);
    }catch(e){out.replaceChildren(h('div',{class:'mut',text:(e&&e.message)||'Stats require 50+ channel subscribers or 500+ group members'}))}
  }

  async function showBoosts(){
    out.replaceChildren(h('div',{class:'mut',text:'Loading boosts status…'}));
    try{
      const r=await gp('boosts',{chat:S.chat});
      out.replaceChildren(h('div',{class:'pro-card'},
        h('b',{text:`⚡ Level ${r.level} · ${r.boosts} Boosts`}),
        h('div',{class:'mut',style:'margin-top:4px',text:`Next level requires: ${r.next_level_boosts} boosts`}),
        r.boost_url?h('button',{class:'pro-chip',style:'margin-top:8px',text:'📋 Copy Boost Link',on:{click(){navigator.clipboard&&navigator.clipboard.writeText(r.boost_url);toast('Copied boost link!')}}}):null
      ));
    }catch(e){out.replaceChildren(h('div',{class:'mut',text:(e&&e.message)||'Could not load boosts'}))}
  }

  function showColor(){
    const colors=['#e17076','#faa774','#a695e7','#7bc862','#6ec9cb','#65aadd','#ee7aae'];
    const wrap=h('div',{class:'pro-card'},h('b',{text:'🎨 Pick Channel / Group Accent Color',style:'display:block;margin-bottom:8px'}));
    colors.forEach((hex,idx)=>{
      wrap.append(h('span',{class:'pro-color-dot',style:'background:'+hex,title:'Color #'+idx,on:{async click(){
        try{await pp('chat_color',{chat:S.chat,color_id:idx});toast('🎨 Chat color updated!')}catch(e){perr(e)}
      }}}));
    });
    out.replaceChildren(wrap);
  }

  function showTransfer(){
    const uid=h('input',{placeholder:'New Owner User ID (numeric)',style:'width:100%;padding:8px;margin-bottom:8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
    const pwd=h('input',{type:'password',placeholder:'Your 2FA Cloud Password',style:'width:100%;padding:8px;margin-bottom:8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
    const go=h('button',{class:'pro-chip',style:'background:#dc2626;color:#fff;border-color:#dc2626',text:'⚠️ Transfer Ownership',on:{async click(){
      if(!confirm('Transfer ownership permanently?'))return;
      try{await pp('transfer_owner',{chat:S.chat,user_id:+uid.value,password:pwd.value});toast('✅ Ownership transferred!');close()}catch(e){perr(e)}
    }}});
    out.replaceChildren(h('div',{class:'pro-card'},h('b',{text:'👑 Transfer Ownership (2FA Required)',style:'display:block;margin-bottom:8px'}),uid,pwd,go));
  }

  async function showClean(){
    if(!confirm('Scan & kick Deleted Accounts from this group/channel?'))return;
    out.replaceChildren(h('div',{class:'mut',text:'Scanning & removing deleted accounts…'}));
    try{
      const r=await pp('clean_deleted',{chat:S.chat});
      out.replaceChildren(h('div',{class:'pro-card',text:`🧹 Found ${r.found} deleted account(s), kicked ${r.kicked}.`}));
    }catch(e){perr(e)}
  }


  async function showAdminLogFilter(){
    const cats=['all','admin','ban','delete','edit','pin','settings','link','info'];
    const bar2=h('div',{style:'display:flex;gap:4px;flex-wrap:wrap;margin-bottom:8px'});
    const list=h('div',{});
    let items=[];
    function draw(cat){
      list.replaceChildren();
      const fl=cat==='all'?items:items.filter(x=>x.cat===cat);
      if(!fl.length){list.append(h('div',{class:'mut',text:'No log entries for filter: '+cat}));return}
      fl.slice(0,40).forEach(e=>list.append(h('div',{class:'pro-row'},h('span',{text:(e.who?e.who+': ':'')+(e.text||'')}),h('small',{class:'mut',text:e.cat||''}))));
    }
    cats.forEach(c=>bar2.append(h('button',{class:'pro-chip',text:c,on:{click:()=>draw(c)}})));
    out.replaceChildren(bar2,list);
    list.append(h('div',{class:'mut',text:'Loading admin log…'}));
    try{
      const r=await api('/app/api/mg/log?'+Q({acc:S.acc,chat:S.chat}));
      items=r.items||[];draw('all');
    }catch(e){list.replaceChildren(h('div',{class:'mut',text:(e&&e.message)||'Admin log requires admin rights'}))}
  }

  async function showSimilar(){
    out.replaceChildren(h('div',{class:'mut',text:'Finding similar channels…'}));
    try{
      const r=await gp('similar_channels',{chat:S.chat});
      out.replaceChildren();
      if(!(r.channels||[]).length){out.append(h('div',{class:'mut',text:'No similar channels found.'}));return}
      r.channels.forEach(c=>{
        out.append(h('div',{class:'pro-row',style:'cursor:pointer',on:{click(){close();try{openByQuery(c.username?'@'+c.username:String(c.id))}catch(e){}}}},
          h('div',{},h('b',{text:c.title+(c.verified?' ✓':'')}),h('small',{class:'mut',style:'display:block',text:(c.username?'@'+c.username+' · ':'')+c.members+' subscribers'}))
        ));
      });
    }catch(e){perr(e)}
  }

  function showLinkImporters(){
    const li=h('input',{placeholder:'Paste Invite Link (https://t.me/+...)',style:'width:100%;padding:8px;margin-bottom:8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
    const list=h('div',{});
    const btn=h('button',{class:'pro-chip',text:'🔍 View Joiners',on:{async click(){
      list.replaceChildren(h('div',{class:'mut',text:'Loading…'}));
      try{
        const r=await gp('invite_importers',{chat:S.chat,link:li.value.trim()});
        list.replaceChildren(h('small',{class:'mut',text:'Total: '+r.count}));
        (r.importers||[]).forEach(u=>list.append(h('div',{class:'pro-row'},h('span',{text:u.name+(u.username?' (@'+u.username+')':'')}),h('small',{class:'mut',text:(u.date||'').slice(0,10)}))));
      }catch(e){perr(e)}
    }}});
    out.replaceChildren(h('div',{class:'pro-card'},li,btn,list));
  }

  [
    ['📊 Stats',showStats],['⚡ Boosts',showBoosts],['🎨 Accent Color',showColor],
    ['🔗 Link Joiners',showLinkImporters],['🧹 Clean Deleted',showClean],
    ['📜 Admin Log Filter',showAdminLogFilter],['📡 Similar Channels',showSimilar],['👑 Transfer Owner',showTransfer]
  ].forEach(([lbl,fn])=>bar.append(h('button',{class:'pro-chip',text:lbl,on:{click:fn}})));
  showStats();
}

async function openSendAsModal(){
  if(!S.chat)return;
  try{
    const r=await gp('send_as',{chat:S.chat});
    const peers=r.peers||[];
    if(!peers.length)return toast('No alternate Send-As profiles for this chat');
    const body=h('div',{});
    const close=modal('👤 Send Messages As…',[body],[{t:'Close',fn:c=>c()}]);
    body.append(h('div',{class:'pro-row',style:'cursor:pointer',on:{click(){PRO.sendAs=0;sendAsBtn.textContent='👤 Send As';close();toast('Switched to default profile')}}},h('b',{text:'Default Personal Account'})));
    peers.forEach(p=>{
      body.append(h('div',{class:'pro-row',style:'cursor:pointer',on:{click(){PRO.sendAs=p.id;sendAsBtn.textContent='👤 '+p.name.slice(0,12);close();toast('Sending as '+p.name)}}},
        h('b',{text:p.name+(p.premium?' ⭐':'')})
      ));
    });
  }catch(e){perr(e)}
}

async function openCommentsModal(msgId){
  if(!S.chat||!msgId)return;
  const list=h('div',{style:'max-height:46vh;overflow:auto;margin-bottom:8px'},h('div',{class:'mut',text:'Loading comments…'}));
  const inp=h('input',{placeholder:'Write a comment…',style:'flex:1;padding:8px;border-radius:9px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
  const sendC=async()=>{
    const t=inp.value.trim();if(!t)return;
    try{await pp('comment_send',{chat:S.chat,msg_id:msgId,text:t});inp.value='';loadC()}catch(e){perr(e)}
  };
  const row=h('div',{style:'display:flex;gap:6px'},inp,h('button',{class:'pro-chip',text:'Send',on:{click:sendC}}));
  inp.addEventListener('keydown',e=>{if(e.key==='Enter')sendC()});
  modal('💬 Channel Comments (Post #'+msgId+')',[list,row],[{t:'Close',fn:c=>c()}]);
  async function loadC(){
    try{
      const r=await gp('comments',{chat:S.chat,msg_id:msgId});
      list.replaceChildren();
      if(!(r.comments||[]).length){list.append(h('div',{class:'mut',text:'No comments yet — be the first!'}));return}
      r.comments.forEach(cm=>{
        list.append(h('div',{class:'pro-card'},h('b',{text:cm.sender,style:'font-size:12.5px;color:var(--acc)'}),h('div',{text:cm.text,style:'margin-top:3px'})));
      });
    }catch(e){list.replaceChildren(h('div',{class:'mut',text:(e&&e.message)||'Comments unavailable for this post'}))}
  }
  loadC();
}

async function openReadByModal(msgId){
  if(!S.chat||!msgId)return;
  const body=h('div',{style:'max-height:46vh;overflow:auto'},h('div',{class:'mut',text:'Loading readers…'}));
  modal('👁 Read By (Message #'+msgId+')',[body],[{t:'Close',fn:c=>c()}]);
  try{
    const r=await gp('read_by',{chat:S.chat,msg_id:msgId});
    body.replaceChildren();
    if(!(r.users||[]).length){body.append(h('div',{class:'mut',text:'No read receipts yet (or chat > 100 members).'}));return}
    r.users.forEach(u=>body.append(h('div',{class:'pro-row'},h('b',{text:u.name+(u.username?' (@'+u.username+')':'')}),h('small',{class:'mut',text:(u.date||'').slice(11,16)}))));
  }catch(e){body.replaceChildren(h('div',{class:'mut',text:(e&&e.message)||'Read receipts unavailable'}))}
}

async function openStoriesProModal(){
  const body=h('div',{style:'max-height:56vh;overflow:auto'},h('div',{class:'mut',text:'Loading stories…'}));
  const upInp=h('input',{type:'file',accept:'image/*,video/*',style:'display:none'});
  upInp.onchange=async()=>{
    const f=upInp.files[0];if(!f)return;
    const cap=prompt('Story caption (optional):','')||'';
    const fd=new FormData();fd.append('file',f);fd.append('caption',cap);fd.append('period','86400');fd.append('privacy','everybody');
    toast('Uploading story…');
    try{
      const res=await fetch('/app/api/pro/story_post?'+Q({acc:S.acc}),{method:'POST',body:fd,headers:{'X-Requested-With':'app'}});
      const j=await res.json();if(!res.ok)throw new Error(j.error||'Failed');
      toast('✅ Story posted!');
    }catch(e){perr(e)}
  };
  modal('📸 Stories (View & Post)',[upInp,body],[
    {t:'➕ Post Story',c:'p',fn:()=>upInp.click()},
    {t:'Close',fn:c=>c()}
  ]);
  try{
    const r=await gp('stories_full');
    body.replaceChildren();
    if(!(r.peers||[]).length){body.append(h('div',{class:'mut',text:'No active stories right now.'}));return}
    r.peers.forEach(p=>{
      const card=h('div',{class:'pro-card'},h('b',{text:p.name+' ('+p.stories.length+')'}));
      p.stories.forEach(st=>{
        card.append(h('div',{class:'pro-row'},
          h('div',{},h('div',{text:st.caption||('Story #'+st.id)}),h('small',{class:'mut',text:`👁 ${st.views} · ❤️ ${st.reactions}`})),
          h('button',{class:'pro-chip',text:'❤️ React',on:{async click(){try{await pp('story_react',{peer_id:p.peer_id,story_id:st.id,emoji:'❤️'});toast('❤️ Reacted to story!')}catch(e){perr(e)}}}})
        ));
      });
      body.append(card);
    });
  }catch(e){perr(e)}
}

async function openMiniAppModal(botId,url){
  if(!botId)return toast('Open a bot chat first');
  try{
    const r=await pp('webapp',{bot_id:botId,chat_id:S.chat||0,url:url||''});
    if(!r.url)return toast('Bot did not return a Mini App URL');
    const fr=h('iframe',{src:r.url,style:'width:100%;height:65vh;border:0;border-radius:10px',sandbox:'allow-scripts allow-same-origin allow-forms allow-popups'});
    modal('🧩 Telegram Mini App',[fr],[
      {t:'↗ Open in Tab',fn:()=>window.open(r.url,'_blank','noopener')},
      {t:'Close',fn:c=>c()}
    ]);
  }catch(e){perr(e)}
}

async function openPrivacySettingsModal(){
  const body=h('div',{style:'max-height:62vh;overflow:auto'},h('div',{class:'mut',text:'Loading Privacy & App Settings…'}));
  modal('🛡️ Privacy, Security & Appearance',[body],[{t:'Close',fn:c=>c()}]);
  try{
    const [pr,bl]=await Promise.all([gp('privacy'),gp('blocked').catch(()=>({blocked:[]}))]);
    body.replaceChildren();

    // Section A: Granular Privacy Rules
    const pCard=h('div',{class:'pro-card'},h('b',{text:'🔒 Telegram Privacy Rules',style:'display:block;margin-bottom:6px'}));
    const labels={status:'Last Seen & Online',phone:'Phone Number',photo:'Profile Photos',forwards:'Forwarded Messages',calls:'Calls',invites:'Group & Channel Invites',voice:'Voice Messages',about:'Bio',birthday:'Birthday'};
    Object.entries(pr.privacy||{}).forEach(([k,v])=>{
      const sel=h('select',{style:'padding:4px 8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)',on:{async change(){
        try{await pp('privacy',{key:k,rule:sel.value});toast('✅ Updated '+(labels[k]||k))}catch(e){perr(e)}
      }}},
        h('option',{value:'everybody',text:'Everybody',selected:v==='everybody'}),
        h('option',{value:'contacts',text:'My Contacts',selected:v==='contacts'}),
        h('option',{value:'nobody',text:'Nobody',selected:v==='nobody'})
      );
      pCard.append(h('div',{class:'pro-row'},h('span',{text:labels[k]||k}),sel));
    });
    // Global Auto-Delete Timer
    const ttlSel=h('select',{style:'padding:4px 8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)',on:{async change(){
      try{await pp('global_ttl',{period:+ttlSel.value});toast('✅ Global Auto-Delete updated')}catch(e){perr(e)}
    }}},
      [[0,'Off'],[86400,'1 Day'],[604800,'1 Week'],[2592000,'1 Month']].map(([s,l])=>h('option',{value:String(s),text:l,selected:(pr.global_ttl||0)===s}))
    );
    pCard.append(h('div',{class:'pro-row'},h('span',{text:'⏱ Global Auto-Delete (New Chats)'}),ttlSel));
    body.append(pCard);

    // Section B: Blocked Users
    const bCard=h('div',{class:'pro-card'},h('b',{text:`🚫 Blocked Users (${(bl.blocked||[]).length})`,style:'display:block;margin-bottom:6px'}));
    if(!(bl.blocked||[]).length)bCard.append(h('small',{class:'mut',text:'No blocked users.'}));
    (bl.blocked||[]).forEach(u=>{
      const row=h('div',{class:'pro-row'},
        h('span',{text:u.name+(u.username?' (@'+u.username+')':'')}),
        h('button',{class:'pro-chip',text:'Unblock',on:{async click(){try{await pp('unblock',{user_id:u.id});row.remove();toast('Unblocked '+u.name)}catch(e){perr(e)}}}})
      );
      bCard.append(row);
    });
    body.append(bCard);

    // Section C: Appearance & UX Preferences
    const aCard=h('div',{class:'pro-card'},h('b',{text:'🎨 Appearance & Shortcuts',style:'display:block;margin-bottom:6px'}));
    const amCb=h('input',{type:'checkbox',checked:PSET.amoled,on:{change(){PSET.amoled=amCb.checked;savePSet();if(!PSET.amoled)try{applyTheme()}catch(e){}}}});
    const fsRng=h('input',{type:'range',min:12,max:20,value:PSET.fontSize||14,on:{input(){PSET.fontSize=+fsRng.value;savePSet()}}});
    const qrInp=h('input',{value:PSET.quickReact||'❤️',style:'width:54px;text-align:center;padding:4px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)',on:{change(){PSET.quickReact=qrInp.value.trim()||'❤️';savePSet()}}});
    const wpInp=h('input',{value:PSET.wallpaper||'',placeholder:'Image URL or CSS gradient…',style:'width:160px;padding:4px 8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)',on:{change(){PSET.wallpaper=wpInp.value.trim();savePSet()}}});
    const entCb=h('input',{type:'checkbox',checked:PSET.enterToSend!==false,on:{change(){PSET.enterToSend=entCb.checked;savePSet()}}});
    aCard.append(
      h('div',{class:'pro-row'},h('span',{text:'🖤 AMOLED Pitch Black Theme'}),amCb),
      h('div',{class:'pro-row'},h('span',{text:'🔤 Chat Font Size'}),fsRng),
      h('div',{class:'pro-row'},h('span',{text:'⚡ Double-Click Quick Reaction'}),qrInp),
      h('div',{class:'pro-row'},h('span',{text:'🖼 Custom Chat Wallpaper'}),wpInp),
      h('div',{class:'pro-row'},h('span',{text:'↵ Enter to Send (unchecked = Ctrl+Enter)'}),entCb),
      h('div',{class:'pro-row'},h('span',{text:'🕒 24-Hour Clock Format'}),h('input',{type:'checkbox',checked:!!PSET.clock24,on:{change(ev){PSET.clock24=ev.target.checked;savePSet();toast('Clock format saved')}}})),
      h('div',{class:'pro-row'},h('span',{text:'🔔 Browser Push Notifications'}),h('button',{class:'pro-chip',text:(typeof Notification!=='undefined'&&Notification.permission==='granted')?'✅ Enabled':'Enable Push',on:{async click(){if(typeof Notification==='undefined')return toast('Notifications unsupported');const p=await Notification.requestPermission();toast(p==='granted'?'🔔 Notifications enabled!':'Permission: '+p)}}})),
      h('small',{class:'mut',style:'display:block;margin-top:6px',text:'Shortcuts: Ctrl+K Quick Chat Switch · Ctrl+F Search · ↑ Edit Last · Alt+↑/↓ Prev/Next Chat · Esc Close'})
    );
    body.append(aCard);
  }catch(e){perr(e)}
}

/* ───────── 10. Quick Chat Switcher (Ctrl+K) & Global Keyboard Shortcuts ───────── */
function openQuickSwitcher(){
  const inp=h('input',{placeholder:'Type chat name to jump (Ctrl+K)…',style:'width:100%;padding:9px;border-radius:10px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
  const list=h('div',{id:'pro-qk-list'});
  let rows=[],idx=0;
  function render(){
    const q=(inp.value||'').toLowerCase();
    rows=allDialogs().filter(d=>!q||dlgName(d).toLowerCase().includes(q)).slice(0,25);
    idx=Math.min(idx,Math.max(0,rows.length-1));
    list.replaceChildren();
    rows.forEach((d,i)=>{
      list.append(h('div',{class:'pro-qk-item'+(i===idx?' on':''),on:{click(){close();try{openChat(d)}catch(e){}}}},
        h('b',{text:dlgName(d)}),
        d.unread?h('span',{class:'pro-chip',style:'margin-left:auto',text:String(d.unread)}):null
      ));
    });
  }
  inp.addEventListener('input',()=>{idx=0;render()});
  inp.addEventListener('keydown',e=>{
    if(e.key==='ArrowDown'){e.preventDefault();idx=Math.min(rows.length-1,idx+1);render()}
    else if(e.key==='ArrowUp'){e.preventDefault();idx=Math.max(0,idx-1);render()}
    else if(e.key==='Enter'&&rows[idx]){e.preventDefault();close();try{openChat(rows[idx])}catch(x){}}
  });
  const close=modal('⚡ Quick Chat Switcher',[inp,list],[{t:'Close',fn:c=>c()}]);
  render();setTimeout(()=>inp.focus(),40);
}

document.addEventListener('keydown',e=>{
  if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='k'){e.preventDefault();openQuickSwitcher();return}
  if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='f'&&S.chat){
    const sb=$('#csr');if(sb){e.preventDefault();sb.click()}return;
  }
  if(e.altKey&&(e.key==='ArrowDown'||e.key==='ArrowUp')){
    const ds=S.dl||[];const i=ds.findIndex(d=>d.id===S.chat);
    if(i>=0){
      const ni=e.key==='ArrowDown'?Math.min(ds.length-1,i+1):Math.max(0,i-1);
      if(ds[ni]){e.preventDefault();try{openChat(ds[ni])}catch(x){}}
    }
    return;
  }
  if(e.key==='ArrowUp'&&document.activeElement===txt&&!txt.value&&S.chat){
    const mine=[...(S.msgs||[])].reverse().find(m=>m.out&&m.text);
    if(mine){e.preventDefault();S.edit=mine;txt.value=mine.text;try{autosize();barUpdate()}catch(x){}}
  }
  if(e.key==='Escape'){
    if(picker.classList.contains('on'))picker.classList.remove('on');
    if(PRO.quoteText){PRO.quoteText='';PRO.quoteMsgId=0;updateQuoteBar()}
  }
});

/* ───────── 11. Inject Pro Toolbar Buttons into Sidebar & Chat Header ───────── */
// Sidebar Pro Bar (Global Search, Saved 2.0, Stories, Folders, Privacy/Settings)
const sidePro=h('div',{style:'display:flex;gap:5px;flex-wrap:wrap;padding:6px 10px;border-bottom:1px solid var(--bd)'},
  h('button',{class:'pro-chip',text:'🌐 Global',title:'Global Telegram Search',on:{click:openGlobalSearchModal}}),
  h('button',{class:'pro-chip',text:'🔖 Saved 2.0',title:'Saved Messages as Chats',on:{click:openSaved2Modal}}),
  h('button',{class:'pro-chip',text:'📸 Stories',title:'View & Post Stories',on:{click:openStoriesProModal}}),
  h('button',{class:'pro-chip',text:'📁 Folders',title:'Shareable Folders & Read All',on:{click:openFolderShareModal}}),
  h('button',{class:'pro-chip',text:'🛡️ Privacy',title:'Privacy, Blocked & Appearance',on:{click:openPrivacySettingsModal}})
);
if($('#folders'))$('#folders').after(sidePro);else if($('#list'))$('#list').before(sidePro);

// Chat Header Pro Menu Button (Channel Pro Stats/Boosts/Owner, Forward Opts, Read-By, Comments, Mini App)
const proChatBtn=h('button',{class:'ib',title:'Pro Tools (Stats, Boosts, Comments, Forward Opts, Mini App)',text:'⚡',on:{click(e){
  if(!S.chat)return toast('Open a chat first');
  const items=[
    {ic:'📊',t:'Group / Channel Pro (Stats, Boosts, Color, Owner)',fn:openChannelProModal},
    {ic:'↪️',t:'Forward Selected (Hide Sender / Captions)',fn:()=>openForwardOptsModal()},
    {ic:'💬',t:'Channel Post Comments (Pick Post)',fn:()=>openMsgPickerModal('💬 Pick Post for Comments', openCommentsModal)},
    {ic:'👁',t:'Who Read Message (Pick Message)',fn:()=>openMsgPickerModal('👁 Pick Message for Read-By', openReadByModal)},
    {ic:'🖼',t:'Profile Photos History',fn:openUserPhotosModal},
    {ic:'🧩',t:'Open Bot Mini App (WebView)',fn:()=>openMiniAppModal(S.chat)},
    {ic:'👤',t:'Switch Send-As Profile/Channel',fn:openSendAsModal},
  ];
  popMenu(e,items);
}}});
if($('#cmore'))$('#cmore').before(proChatBtn);

// Hook into openChat to auto-load Cloud Draft & Unread Jumps
if(typeof window.openChat==='function'){
  const _origOpenChat=window.openChat;
  window.openChat=function(d,opts){
    const r=_origOpenChat.apply(this,arguments);
    if(d&&d.id){
      PRO.sendAs=0;sendAsBtn.textContent='👤 Send As';
      PRO.quoteText='';PRO.quoteMsgId=0;updateQuoteBar();
      setTimeout(()=>{if(S.chat===d.id){loadCloudDraft(d.id);refreshUnreadJumps(d.id)}},450);
    }
    return r;
  };
}

// Wire Enter vs Ctrl+Enter preference in capture phase on #txt
if(txt){
  txt.addEventListener('keydown',e=>{
    if(PSET.enterToSend===false && e.key==='Enter'){
      if(e.ctrlKey||e.metaKey){
        e.preventDefault();e.stopImmediatePropagation();
        if(typeof send==='function')send();
      }else{
        e.stopImmediatePropagation();
      }
    }
  },true);
}


function openMsgPickerModal(title, onPick){
  const list=h('div',{style:'max-height:50vh;overflow:auto'});
  const msgs=[...(S.msgs||[])].reverse().slice(0,30);
  if(!msgs.length){return toast('No loaded messages in this chat yet')}
  const close=modal(title,[list],[{t:'Close',fn:c=>c()}]);
  msgs.forEach(m=>{
    const txtPreview=(m.text||(m.media?'📎 '+m.media.kind:'Message'))+'';
    list.append(h('div',{class:'pro-row',style:'cursor:pointer',on:{click(){close();onPick(m.id)}}},
      h('div',{style:'min-width:0;flex:1'},
        h('b',{text:'#'+m.id+' · '+(m.out?'You':(m.from||'Post'))}),
        h('small',{class:'mut',style:'display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap',text:txtPreview.slice(0,90)})
      ),
      h('span',{class:'pro-chip',text:'Open'})
    ));
  });
}

async function openUserPhotosModal(){
  if(!S.chat||S.chat<0)return toast('Open a user chat to view profile photo history');
  const body=h('div',{style:'max-height:50vh;overflow:auto'},h('div',{class:'mut',text:'Loading profile photos…'}));
  modal('🖼 Profile Photos History',[body],[{t:'Close',fn:c=>c()}]);
  try{
    const r=await gp('user_photos',{user_id:S.chat});
    body.replaceChildren(h('div',{class:'pro-card',text:`Total profile photos on Telegram: ${r.count||0}`}));
    (r.photos||[]).forEach((p,i)=>body.append(h('div',{class:'pro-row'},h('b',{text:'Photo #'+(i+1)+' (ID '+p.id+')'}),h('small',{class:'mut',text:(p.date||'').slice(0,10)}))));
  }catch(e){perr(e)}
}

function openProMediaModal(){
  if(!S.chat)return toast('Open a chat first');
  let curFile=null, rot=0;
  const fInp=h('input',{type:'file',accept:'image/*,video/*,.pdf,*/*',style:'margin-bottom:8px;width:100%'});
  const preview=h('canvas',{style:'display:none;max-width:100%;max-height:200px;border-radius:10px;margin:6px auto;border:1px solid var(--bd)'});
  const rotBtn=h('button',{class:'pro-chip',text:'🔄 Rotate 90° (Browser)',style:'display:none;margin-bottom:8px',on:{click(){rot=(rot+90)%360;drawPrev()}}});
  const cap=h('input',{placeholder:'Caption (optional)',style:'width:100%;padding:8px;margin-bottom:8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'});
  const spCb=h('input',{type:'checkbox'});
  const docCb=h('input',{type:'checkbox'});
  const invCb=h('input',{type:'checkbox'});
  const silCb=h('input',{type:'checkbox'});
  const ttlSel=h('select',{style:'padding:5px 8px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--fg)'},
    [[0,'No Self-Destruct'],[5,'5s'],[10,'10s'],[30,'30s'],[60,'1 min']].map(([v,l])=>h('option',{value:String(v),text:l}))
  );
  let imgObj=null;
  function drawPrev(){
    if(!imgObj)return;
    const ctx=preview.getContext('2d');
    const sw=rot%180?imgObj.height:imgObj.width, sh=rot%180?imgObj.width:imgObj.height;
    const scale=Math.min(1, 1280/Math.max(sw,sh));
    preview.width=Math.round(sw*scale); preview.height=Math.round(sh*scale);
    ctx.save(); ctx.translate(preview.width/2, preview.height/2); ctx.rotate(rot*Math.PI/180);
    ctx.drawImage(imgObj, -imgObj.width*scale/2, -imgObj.height*scale/2, imgObj.width*scale, imgObj.height*scale);
    ctx.restore();
  }
  fInp.onchange=()=>{
    curFile=fInp.files&&fInp.files[0]; rot=0; imgObj=null;
    preview.style.display='none'; rotBtn.style.display='none';
    if(curFile&&curFile.type.startsWith('image/')){
      const rd=new FileReader();
      rd.onload=()=>{
        const im=new Image();
        im.onload=()=>{imgObj=im;preview.style.display='block';rotBtn.style.display='inline-flex';drawPrev()};
        im.src=rd.result;
      };
      rd.readAsDataURL(curFile);
    }
  };
  modal('🖼 Pro Media Send (Browser-Side)',[
    fInp, preview, rotBtn, cap,
    h('label',{style:'display:flex;gap:8px;margin:4px 0'},spCb,h('span',{text:'🌫 Spoiler Blur'})),
    h('label',{style:'display:flex;gap:8px;margin:4px 0'},docCb,h('span',{text:'📄 Send as Uncompressed File'})),
    h('label',{style:'display:flex;gap:8px;margin:4px 0'},invCb,h('span',{text:'↕ Show Media Above Caption'})),
    h('label',{style:'display:flex;gap:8px;margin:4px 0'},silCb,h('span',{text:'🔕 Send Silently'})),
    h('div',{class:'pro-row'},h('span',{text:'⏱ Self-Destruct Timer'}),ttlSel)
  ],[
    {t:'Cancel',fn:c=>c()},
    {t:'Send Media',c:'p',async fn(c){
      if(!curFile)return toast('Choose a file first');
      let blob=curFile, fname=curFile.name;
      if(imgObj&&rot!==0&&!docCb.checked){
        blob=await new Promise(res=>preview.toBlob(res,'image/jpeg',0.9));
        fname=fname.replace(/\.[^.]+$/,'')+'_rot.jpg';
      }
      const fd=new FormData();
      fd.append('file',blob,fname); fd.append('caption',cap.value||'');
      if(spCb.checked)fd.append('spoiler','1');
      if(docCb.checked)fd.append('force_document','1');
      if(invCb.checked)fd.append('invert_media','1');
      if(silCb.checked)fd.append('silent','1');
      if(+ttlSel.value)fd.append('ttl_seconds',ttlSel.value);
      toast('Uploading media…');
      try{
        const res=await fetch('/app/api/pro/send_media_opts?'+Q({acc:S.acc,chat:S.chat}),{method:'POST',body:fd,headers:{'X-Requested-With':'app'}});
        const j=await res.json(); if(!res.ok)throw new Error(j.error||'Upload failed');
        c(); toast('✅ Sent!'); reloadChatMsgs();
      }catch(e){perr(e)}
    }}
  ]);
}

// Hide floating overlays when leaving a chat (mobile back button or showEmpty)
function cleanupProOverlays(){
  jumps.classList.remove('on');
  picker.classList.remove('on');
  selQuoteBtn.style.display='none';
  fmtBar.classList.remove('on');
}
if($('#back'))$('#back').addEventListener('click',cleanupProOverlays);
if(typeof window.showEmpty==='function'){
  const _origShowEmpty=window.showEmpty;
  window.showEmpty=function(){cleanupProOverlays();return _origShowEmpty.apply(this,arguments)};
}

// Phone back button closes the chat without clicking #back: clean up there too
if(typeof window.closeChatView==='function'){
  const _origCloseChat=window.closeChatView;
  window.closeChatView=function(){cleanupProOverlays();return _origCloseChat.apply(this,arguments)};
}
// Mouse wheel scrolls the tab rows sideways (their scrollbar is hidden, so PC users could not reach the last tabs)
document.addEventListener('wheel',e=>{
  const row=e.target.closest&&e.target.closest('#folders,#tbar,.tabs');
  if(row&&row.scrollWidth>row.clientWidth&&Math.abs(e.deltaY)>Math.abs(e.deltaX)){e.preventDefault();row.scrollLeft+=e.deltaY}
},{passive:false});

// Clickable #hashtag search inside messages
if(msgsEl){
  msgsEl.addEventListener('click',e=>{
    const t=e.target&&e.target.textContent?e.target.textContent.trim():'';
    if(/^#[A-Za-z0-9_]{2,40}$/.test(t)){
      e.preventDefault();
      openGlobalSearchModal();
      setTimeout(()=>{const inp=document.querySelector('.mdl input');if(inp){inp.value=t;inp.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter'}))}},80);
    }
  });
}

// Expose read-only hook for automated mock-DOM testing
window.__TGPRO__={
  PRO, PSET, allDialogs, popMenu, wrapSel, doProSend, togglePicker,
  openSendOptionsMenu, openEffectsModal, openDiceModal, openQuizModal,
  openChecklistModal, openContactCardModal, openLocationModal,
  openForwardOptsModal, openGlobalSearchModal, openSaved2Modal,
  openFolderShareModal, openChannelProModal, openSendAsModal,
  openCommentsModal, openReadByModal, openStoriesProModal,
  openMiniAppModal, openPrivacySettingsModal, openQuickSwitcher,
  loadCloudDraft, refreshUnreadJumps, openProMediaModal, openMsgPickerModal, openUserPhotosModal, cleanupProOverlays
};
})();
'''
