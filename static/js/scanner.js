'use strict';
const el=id=>document.getElementById(id);
const themeToggle=el('theme-toggle');
const themeMeta=document.querySelector('meta[name="theme-color"]');
function applyTheme(theme){
 document.documentElement.dataset.theme=theme;
 const light=theme==='light';
 themeToggle.textContent=light?'☾':'☀';
 themeToggle.setAttribute('aria-label',light?'Switch to dark theme':'Switch to light theme');
 themeToggle.setAttribute('title',light?'Switch to dark theme':'Switch to light theme');
 themeMeta.setAttribute('content',light?'#f4f7fb':'#0b1016');
}
applyTheme(document.documentElement.dataset.theme==='light'?'light':'dark');
themeToggle.addEventListener('click',()=>{
 const theme=document.documentElement.dataset.theme==='light'?'dark':'light';
 applyTheme(theme);
 try{localStorage.setItem('scalp360-theme',theme)}catch(e){}
});
const nodes=new Map(), tape=new Map(), retired=new Set();
const WATCH_GRACE=10; // Display only; never extends a usable quote or setup.
const STATUS_POLL_MS=4000;
const READY_HOLD_MS=8000, MAX_OBSERVATION_GAP_MS=1500, MIN_OPEN_WINDOW_SECS=5;
const fmt=n=>Number.isFinite(n)?Number(n.toPrecision(9)).toString():'—';
const hms=t=>new Date(t*1000).toLocaleTimeString([],{hour12:false});
const countdown=seconds=>Math.floor(seconds/60)+'m '+String(seconds%60).padStart(2,'0')+'s';
let active=false, paused=false, filter='ready', generation=0, reply=null, server=0, mark=0, wall=0, displayedCycle=null;
let snapshotHold=false;
let socket=null, subscriptions='', timer, controller, backoff=0, lastMessage=0, nextSocket=0;
const now=()=>server+Math.max(0,performance.now()-mark,Date.now()-wall)/1000;
const key=x=>x.symbol+'|'+x.candle_close+'|'+x.direction;
const isReady=x=>x.status==='LONG READY'||x.status==='SHORT READY';
const make=(tag,cls,text)=>{const n=document.createElement(tag);n.className=cls;if(text!==undefined)n.textContent=text;return n};
function shut(){
 if(socket){const old=socket;socket=null;old.onclose=null;old.close()}
 subscriptions='';tape.clear();
}
function connect(symbols){
 const list=symbols.slice().sort().join(',');
 if(!list){shut();return}
 if(!active||paused||!window.WebSocket||performance.now()<nextSocket)return;
 if(socket&&subscriptions===list&&performance.now()-lastMessage<15000)return;
 shut();subscriptions=list;lastMessage=performance.now();
 let ws;
 try{ws=new WebSocket('wss://public-socket.india.delta.exchange');socket=ws}
 catch{nextSocket=performance.now()+10000;return}
 ws.onopen=()=>{if(socket!==ws)return;
  ws.send(JSON.stringify({type:'subscribe',payload:{channels:['ob_l1','trades','candlestick_1m'].map(name=>({name,symbols}))}}));
 };
 ws.onmessage=ev=>{
  if(socket!==ws||!reply)return;
  let o;try{o=JSON.parse(ev.data)}catch{return}
  if(!symbols.includes(o.sy))return;
  const stamp=Number(o.ts)/1e6, t=now(), card=nodes.get(o.sy)?.data;
  if(!card||!Number.isFinite(stamp)||stamp>t+1||stamp<card.candle_close||stamp>=card.candle_close+60)return;
  let q=tape.get(o.sy);
  if(!q||q.edge!==card.candle_close)q={edge:card.candle_close,high:-Infinity,low:Infinity};
  if(o.type==='ob_l1'){
   if(stamp<(q.time||0)||stamp<t-6)return;
   const bid=Number(o.bp),ask=Number(o.ap);
   if(!(bid>0&&ask>=bid&&Number.isFinite(ask)))return;
   Object.assign(q,{bid,ask,time:stamp});
  }else if(o.type==='trades'||o.type==='candlestick_1m'){
   const trade=o.type==='trades', tick=trade?Number(o.t)/1e6:stamp;
   if(!trade&&o.cst!=null&&Number(o.cst)/1e6!==card.candle_close)return;
   if(!Number.isFinite(tick)||tick<card.candle_close||tick>=card.candle_close+60)return;
   const hi=Number(trade?o.p:o.h),lo=Number(trade?o.p:o.l),last=Number(trade?o.p:o.c);
   if(!(lo>0&&hi>=lo&&Number.isFinite(hi)&&last>=lo&&last<=hi))return;
   q.high=Math.max(q.high,hi);q.low=Math.min(q.low,lo);
   if(tick>=(q.tradeTime||0)){q.last=last;q.tradeTime=tick}
  }else return;
  lastMessage=performance.now();backoff=0;tape.set(o.sy,q);
  const node=nodes.get(o.sy);
  if(node&&isReady(card)&&!guard(card,t).ready){
   const wasPublished=node.confirmation?.published;
   node.confirmation=null;
   if(wasPublished)display();
  }
 };
 ws.onerror=()=>ws.close();
 ws.onclose=()=>{if(ws!==socket)return;socket=null;subscriptions='';tape.clear();
  nextSocket=performance.now()+Math.min(30000,1000*2**Math.min(5,backoff++))};
}
function guard(x,t){
 const result=(status,reason,price=null,quoteTime=null)=>({status,reason,price,quoteTime,ready:false});
 if(x.status==='INVALIDATED')retired.add(key(x));
 if(retired.has(key(x)))return result('INVALIDATED','Stop or target already reached');
 if(!active||paused||!reply||t>=x.expires||t>=x.decision_expires||t<x.candle_close)
  return result('EXPIRED','Waiting for a fresh check');
 const q=tape.get(x.symbol), same=q&&q.edge===x.candle_close;
 const use=same&&q.time>=x.quote_time&&q.time>t-6;
 const b=use?q.bid:x.bid,a=use?q.ask:x.ask,d=x.direction,p=d===1?a:b;
 const quoteTime=use?q.time:x.quote_time;
 if(!isReady(x))return result(x.status,x.reasons.join(' · '),p,quoteTime);
 if(!(b>0&&a>=b&&x.stop>0&&x.target>0&&x.atr>0))return result('EXPIRED','Quote unavailable');
 const hi=Math.max(x.high,a,same?q.high:-Infinity),lo=Math.min(x.low,b,same?q.low:Infinity);
 if(lo<=Math.min(x.stop,x.target)||hi>=Math.max(x.stop,x.target)){
  retired.add(key(x));return result('INVALIDATED','Stop or target already reached',p);
 }
 const limits=reply.limits, drift=d*(p-x.price)/x.atr;
 if((a-b)/((a+b)/2)>limits.spread)return result('NO TRADE','Spread above 0.10%',p,quoteTime);
 if(drift < -limits.against||(same&&q.tradeTime>=x.checked&&d*(q.last-x.price)<-limits.against*x.atr))
  return result('WAIT FOR ENTRY','Price turned against the setup',p,quoteTime);
 if(drift>limits.chase||Math.abs(p-x.mean)>2.5*x.atr)return result('WAIT FOR ENTRY','Move extended',p,quoteTime);
 if((d===1?hi-b:a-lo)>limits.pullback*x.atr)return result('WAIT FOR ENTRY','Intraminute reversal',p,quoteTime);
 return {ready:true,status:x.status,reason:'',price:p,quoteTime};
}
function presentation(o,t){
 const x=o.data, missing=o.missingSince!=null;
 const v=missing?{status:'EXPIRED',reason:'',price:null,ready:false}:guard(x,t);
 const refreshing=missing||v.status==='EXPIRED'||!(v.price>0);
 const watch=s=>s==='WAIT FOR ENTRY'||s==='NO TRADE';
 if(v.ready||isReady(x))o.watch=null;
 else if(!missing&&watch(v.status))o.watch={direction:x.direction,status:v.status,reason:v.reason};
 const kept=refreshing&&!isReady(x)&&o.watch?.direction===x.direction?o.watch:null;
 const terminal=retired.has(key(x))||x.status==='INVALIDATED'||v.status==='INVALIDATED';
 return {...v,refreshing,
  status:terminal?'INVALIDATED':kept?kept.status:refreshing&&watch(x.status)?x.status:v.status,
  reason:terminal?'Stop or target already reached':kept?kept.reason:refreshing&&watch(x.status)?x.reasons.join(' · '):v.reason,
  price:refreshing?null:v.price,ready:!refreshing&&v.ready};
}
function metric(box,label){
 const n=make('div','metric',label),v=make('b','');n.append(v);box.append(n);return v
}
function create(x){
 const a=make('article',''),head=make('div','row'),title=make('div',''),side=make('div','side');
 const badge=make('span','badge'),quote=make('span','quote'),age=make('span','age'),line=make('div','row prices');
 title.append(side,make('h2','',x.symbol));head.append(title,badge);line.append(quote,age);
 const stats=make('div','metrics'),pressure=make('div','age'),levels=make('div','levels'),note=make('p','note'),links=make('div','links');
 const trend=make('div','age'),setup=make('div','setup-details');
 const chart=document.createElementNS('http://www.w3.org/2000/svg','svg');
 chart.setAttribute('class','chart');chart.setAttribute('viewBox','0 0 320 99');chart.setAttribute('preserveAspectRatio','none');
 chart.setAttribute('aria-label','30 one-minute closing prices');
 const path='/app/futures/trade/'+encodeURIComponent(x.underlying)+'/'+encodeURIComponent(x.symbol);
 const url='https://www.delta.exchange'+path,appLink=make('a','','Open in Delta ↗'),web=make('a','','Website ↗');
 appLink.href=/Android/i.test(navigator.userAgent)?'intent://www.delta.exchange'+path+'#Intent;scheme=https;package=com.deltaexchangeindia;S.browser_fallback_url='+encodeURIComponent(url)+';end':url;
 web.href=url;web.target='_blank';web.rel='noopener noreferrer';links.append(appLink,web);
 a.append(head,line,trend,chart,stats,pressure,levels,note,links);
 const entry=metric(levels,'Simulated entry'),stop=metric(levels,'Stop'),target=metric(levels,'Target');
 levels.append(setup);
 return {a,side,badge,quote,age,trend,chart,levels,note,pressure,links,setup,entry,stop,target,
  score:metric(stats,'Strength'),volume:metric(stats,'Rel. volume'),atr:metric(stats,'5m ATR')};
}
function graph(o,x,valid){
 const id=[x.candle_close,x.direction,x.price,valid,x.stop,x.target].join('|');
 if(id===o.graphId)return;o.graphId=id;
 const vals=x.candles.map(v=>v.close),levels=valid?[[x.stop,'#ff958f'],[x.target,'#66e4bc'],[x.price,'#89bffe']]:[];
 const points=vals.concat(levels.map(s=>s[0])),lo=Math.min(...points),hi=Math.max(...points);
 const y=v=>92-85*(v-lo)/(hi-lo||1);o.chart.replaceChildren();
 function draw(p,c,dash){
  const n=document.createElementNS(o.chart.namespaceURI,'polyline');
  for(const [k,v] of Object.entries({points:p,fill:'none',stroke:c,'stroke-width':dash?1:2,'vector-effect':'non-scaling-stroke','stroke-linejoin':'round'}))n.setAttribute(k,v);
  if(dash)n.setAttribute('stroke-dasharray','4 4');o.chart.append(n)
 }
 for(const [v,c] of levels)draw('0,'+y(v)+' 320,'+y(v),c,true);
 draw(vals.map((v,i)=>(i*320/(vals.length-1))+','+y(v)).join(' '),'var(--accent)',false);
}
// Keep previously confirmed cards visible in Ready for this decision cycle only.
function keepInReady(o,t){
 return o.readyCycle!=null&&o.readyCycle===displayedCycle&&t<reply.next_decision_at;
}
// Display only: keep the last accepted quote on this card, never feed it into guard().
function showQuote(o,v,t,dir,inactiveInReady,terminal){
 const side=dir==='long'?'Ask':'Bid';
 if(!terminal&&!v.refreshing&&Number.isFinite(v.price)&&v.price>0&&Number.isFinite(v.quoteTime)){
  if(o.lastQuote?.side!==side||v.quoteTime>=o.lastQuote.time)o.lastQuote={side,price:v.price,time:v.quoteTime};
 }
 const last=o.lastQuote;
 if(v.refreshing&&v.status!=='INVALIDATED'&&last?.side===side){
  o.quote.textContent='Last seen '+side.toLowerCase()+' '+fmt(last.price);
  o.age.textContent=Math.max(0,Math.floor(t-last.time))+'s ago · Not live';
 }else{
  o.quote.textContent=side+'  '+fmt(inactiveInReady?null:v.price);
  o.age.textContent=v.refreshing?'Refreshing data':Math.max(0,Math.floor(t-o.data.candle_close))+'s since close';
 }
}
function setupDetails(x,price,limits,costRate){
 const a=x.atr,d=x.direction,ref=x.price,lo=Math.min(x.stop,x.target),hi=Math.max(x.stop,x.target);
 const low=Math.max(lo,ref-(d===1?limits.against:limits.chase)*a,x.mean-2.5*a);
 const high=Math.min(hi,ref+(d===1?limits.chase:limits.against)*a,x.mean+2.5*a);
 const band=low<=high?'Entry band '+fmt(low)+' – '+fmt(high):'';
 const cost=price*costRate,risk=d*(price-x.stop)+cost,reward=d*(x.target-price)-cost;
 const ratio=Number.isFinite(costRate)&&risk>0?'Est. net R/R '+(reward/risk).toFixed(2)+'×':'';
 return [band,ratio].filter(Boolean).join(' · ');
}
// Require sustained eligibility and a newer quote before promoting a card.
function confirmVisibleReady(o,v,t,clock){
 if(!v.ready||!Number.isFinite(v.quoteTime)){
  o.confirmation=null;
  return v.ready?{...v,ready:false,reason:'Waiting for a fresh quote'}:v;
 }
 const previous=o.confirmation;
 const setup=o.decisionCycle+'|'+o.data.direction;
 if(!previous||previous.setup!==setup||clock-previous.seen>MAX_OBSERVATION_GAP_MS){
  o.confirmation={setup,since:clock,seen:clock,firstQuote:v.quoteTime,published:false};
 }else{
  previous.seen=clock;
  const remaining=Math.min(o.data.expires,o.data.decision_expires)-t;
  if(!previous.published&&clock-previous.since>=READY_HOLD_MS
    &&v.quoteTime>previous.firstQuote&&remaining>=MIN_OPEN_WINDOW_SECS){
   previous.published=true;
  }
 }
 return o.confirmation.published?v:{...v,ready:false,reason:'Confirming a stable quote'};
}
function display(){
 if(!reply)return;
 let shown=0,live=0;const t=now();
 const clock=performance.now();
 const historical=snapshotHold||paused||(reply.next_decision_at>0&&t>=reply.next_decision_at);
 let fresh=0;
 for(const [symbol,o] of nodes){
  const keep=historical?o.readyCycle===displayedCycle:keepInReady(o,t);
  if(!historical&&!keep&&o.missingSince!=null&&t-o.missingSince>=WATCH_GRACE){o.a.remove();nodes.delete(symbol);continue}
  const x=o.data, dir=x.direction===1?'long':'short';
  const invalid=x.status==='INVALIDATED'||retired.has(key(x));
  const raw=historical?{ready:false,refreshing:true,price:null,status:invalid?'INVALIDATED':'EXPIRED',reason:''}:presentation(o,t);
  const v=confirmVisibleReady(o,raw,t,clock);
  const terminal=v.status==='INVALIDATED'||v.status==='EXPIRED';
  if(v.ready)o.readyCycle=displayedCycle;
  if(!historical&&v.status==='INVALIDATED'&&!keep){o.a.remove();nodes.delete(symbol);continue}
  if(!v.refreshing&&tape.get(x.symbol)?.time>t-6)live++;
  if(!v.refreshing)fresh++;
  const inactiveInReady=filter==='ready'&&keep&&!v.ready;
  o.a.hidden=filter==='ready'?!v.ready:v.status==='INVALIDATED'||!(filter==='all'||filter===dir);
  o.links.hidden=historical||inactiveInReady||terminal;
  if(!o.a.hidden)shown++;
  o.badge.className=v.ready?'badge ready':'badge';
  o.badge.textContent=historical?'LAST SCAN':v.ready?'READY':'WATCHING';
  showQuote(o,v,t,dir,inactiveInReady,terminal);
  o.levels.hidden=!v.ready;
  o.entry.textContent=v.ready?fmt(v.price):'';o.stop.textContent=v.ready?fmt(x.stop):'';o.target.textContent=v.ready?fmt(x.target):'';
  o.setup.textContent=v.ready?setupDetails(x,v.price,reply.limits,reply.round_trip_cost):'';
  o.note.textContent=v.ready?'Ref. '+fmt(x.price)+' · Expires in '+Math.max(0,Math.ceil(x.expires-t))+'s':
   v.status==='INVALIDATED'?'Setup invalidated · '+(v.reason||'Stop or target already reached'):
   historical?'Waiting for fresh data · Previous scan':v.reason||(v.refreshing?'Refreshing market data':'Waiting for a confirmed entry');
  graph(o,x,v.ready);
 }
 el('light').className=fresh?'ok':'';
 const remaining=Math.max(0,Math.ceil(reply.next_decision_at-t));
 el('feed').textContent=(live?'· Streaming quotes':'· Server checks')+
  (historical?' · Showing last scan':remaining?' · Next decision in '+countdown(remaining):' · Updating decisions');
 // Normal gaps between decisions are shown by the countdown, not as an empty-state banner.
 const emptyMessage=reply.error||(filter==='ready'?(historical||reply.running?'Checking for fresh setups…':'No READY setups right now. See All for watch candidates.'):
  !shown&&nodes.size&&filter!=='all'?'No cards match this filter.':'');
 el('empty').hidden=shown>0||!emptyMessage;
 if(emptyMessage)el('empty').textContent=emptyMessage;
}
function render(d){
 reply=d;
 const incoming=[...d.bullish,...d.bearish],t=now(),cycle=d.decision_cycle;
 // A new decision can be published before its first checked rows arrive.
 snapshotHold=nodes.size>0&&(!!d.error||incoming.every(x=>x.status==='EXPIRED'));
 if(snapshotHold){shut();el('state').textContent=d.error||'Updating market scan…';display();return;}
 if(displayedCycle!==cycle){
  for(const [sym,o] of nodes)if(o.decisionCycle!==cycle){o.a.remove();nodes.delete(sym)}
  displayedCycle=cycle;
 }
 for(const x of incoming)if(x.status==='INVALIDATED'||x.status==='EXPIRED'){
  if(x.status==='INVALIDATED')retired.add(key(x));
  const o=nodes.get(x.symbol);
  if(o&&(keepInReady(o,t)||x.status==='EXPIRED'))o.data=x;
  else if(o){o.a.remove();nodes.delete(x.symbol)}
 }
 const rows=incoming.filter(x=>x.status!=='INVALIDATED'&&(x.status!=='EXPIRED'||nodes.has(x.symbol)));
 const symbols=new Set(rows.map(x=>x.symbol));
 for(const k of retired)if(Number(k.split('|')[1])+60<=t)retired.delete(k);
 // Reserve only vacant slots for briefly missing cards; never keep their levels.
 const count={1:rows.filter(x=>x.direction===1).length,[-1]:rows.filter(x=>x.direction===-1).length};
 for(const [sym,o] of nodes)if(!symbols.has(sym)){
  o.missingSince??=t;
  if(keepInReady(o,t))continue;
  const side=o.data.direction;
  if(count[side]>=4||t-o.missingSince>=WATCH_GRACE){o.a.remove();nodes.delete(sym)}
  else count[side]++;
 }
 for(const x of rows){
  let o=nodes.get(x.symbol);if(!o){o=create(x);nodes.set(x.symbol,o)}
  o.data=x;o.decisionCycle=cycle;o.missingSince=null;o.a.className=x.direction===1?'long':'short';o.side.textContent=x.direction===1?'LONG WATCH':'SHORT WATCH';
  o.trend.textContent='15m trend: '+({up:'Up',down:'Down',sideways:'Sideways'}[x.trend_15m]||'Unavailable');
  o.pressure.textContent='Volume pressure '+(x.pressure>0?'+':'')+x.pressure;
  o.score.textContent=x.score+'/100';o.volume.textContent=x.spike+'×';o.atr.textContent=x.volatility+'%';
 }
 let i=0;
 for(const x of rows){
  const o=nodes.get(x.symbol),pos=el('grid').children[i++];
  if(!o)continue;
  if(filter==='ready'){if(!o.a.parentNode)el('grid').append(o.a)}
  else if(o.a!==pos)el('grid').insertBefore(o.a,pos||null)
 }
 const progress=d.selected?d.processed/d.selected:0;
 el('bar').style.width=(progress*100)+'%';
 el('state').textContent=d.error||(d.selected?(d.running?'Scanning '+d.processed+'/'+d.selected:d.analyzed+'/'+d.selected+' analyzed')+(rows.length?' · Checked '+hms(d.asof):''):'Connecting to Delta…');
 display();connect([...symbols]);
}
function clearView(message){
 reply=null;snapshotHold=false;nodes.clear();el('grid').replaceChildren();el('empty').hidden=false;el('empty').textContent=message;
 el('state').textContent='Checks paused';el('light').className='';el('bar').style.width='0';el('feed').textContent='';shut()
}
async function poll(id,first=false){
 if(!active||paused||id!==generation)return;
 const begin=performance.now(),request=new AbortController();controller=request;
 const abort=setTimeout(()=>request.abort(),6500);
 try{
  const r=await fetch(first?'/api/scan':'/api/status',{cache:'no-store',signal:request.signal});
  if(!r.ok)throw Error('Unavailable');
  const d=await r.json();if(id!==generation)return;
  if(d.version!==6||!Number.isFinite(d.server_time)||!Number.isFinite(d.decision_cycle)
      ||!Number.isFinite(d.next_decision_at))throw Error('Invalid response');
  const elapsed=performance.now()-begin;
  // Use a conservative upper bound for network delay, independent of device clock offsets.
  const previous=reply?Math.min(now(),d.server_time+elapsed/1000+.2):0;
  mark=performance.now();wall=Date.now();server=Math.max(previous,d.server_time+elapsed/1000);
  render(d)
 }catch(e){if(id===generation){
  if(reply)render({...reply,bullish:[],bearish:[],error:'Connection interrupted. Retrying…'});
  else clearView('Connection interrupted. Retrying…');
 }}
 finally{
  clearTimeout(abort);
  if(id===generation){
   if(active&&!paused)timer=setTimeout(()=>poll(id),STATUS_POLL_MS)
  }
 }
}
function startOrPause(){
 generation++;clearTimeout(timer);controller?.abort();
 paused=document.hidden||!navigator.onLine;
 const hidden=document.hidden,online=navigator.onLine;
 el('auto-refresh').textContent=hidden?'Paused in background':!online?'Waiting for connection':'Auto-refresh on';
 el('auto-refresh').className=paused?'auto-refresh paused':'auto-refresh';
 if(reply&&nodes.size){snapshotHold=true;shut();display()}
 else clearView(!active?'Loading the latest market data…':paused?hidden?'Updates pause while this tab is in the background.':'Checks paused until you are online.':'Checking prices and candles…');
 if(active&&!paused){el('state').textContent='Scanning…';poll(generation,true)}
}
document.querySelectorAll('nav button').forEach(b=>b.onclick=()=>{
 filter=b.dataset.filter;document.querySelectorAll('nav button').forEach(n=>n.setAttribute('aria-pressed',String(n===b)));display()
});
document.addEventListener('visibilitychange',startOrPause);
for(const name of ['online','offline'])window.addEventListener(name,()=>{if(active)startOrPause()});
window.addEventListener('pageshow',()=>{if(active&&paused)startOrPause()});
window.addEventListener('pagehide',()=>{paused=true;el('auto-refresh').textContent='Paused in background';el('auto-refresh').className='auto-refresh paused';generation++;controller?.abort();clearTimeout(timer);(reply&&nodes.size)?(snapshotHold=true,shut(),display()):clearView('Paused')});
setInterval(display,250);
active=true;startOrPause();
