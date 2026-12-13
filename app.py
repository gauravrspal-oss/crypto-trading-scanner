from flask import Flask, jsonify
import requests, time, concurrent.futures, statistics as st, os
app=Flask(__name__)
BASE='https://api.india.delta.exchange/v2'
def get(path,params=None):
 r=requests.get(BASE+path,params=params,timeout=8); r.raise_for_status(); return r.json()['result']
def candles(symbol,res,seconds,now):
 rows=get('/history/candles',dict(symbol=symbol,resolution=res,start=now-seconds*85,end=now))
 c=sorted({int(x['time']):x for x in rows if int(x['time'])+seconds<=now}.values(),key=lambda x:int(x['time']))
 if len(c)<45 or now-int(c[-1]['time'])>seconds*2+30 or any(int(b['time'])-int(a['time'])!=seconds for a,b in zip(c[-45:],c[-44:])): raise ValueError('Incomplete candles')
 return [{k:float(x[k]) for k in ('open','high','low','close','volume')}|{'time':int(x['time'])} for x in c]
def trend(c):
 p=[x['close'] for x in c]; return 1 if p[-1]>st.mean(p[-20:])>st.mean(p[-40:]) else -1 if p[-1]<st.mean(p[-20:])<st.mean(p[-40:]) else 0
def atr(c):
 return st.mean(max(x['high']-x['low'],abs(x['high']-c[i-1]['close']),abs(x['low']-c[i-1]['close'])) for i,x in enumerate(c) if i>=len(c)-14)
def evaluate(c,m,h=None):
 # c: 1m, m: 5m; h: 15m context
 p=[x['close'] for x in m]; price=c[-1]['close']; a=atr(c); b=atr(m)
 if min(a,b,price)<=0: raise ValueError('Invalid prices')
 clamp=lambda x:max(-1,min(1,x))
 structure=clamp((st.mean(p[-5:])-st.mean(p[-20:]))/b)
 pressure=sum(x['volume']*(1 if x['close']>x['open'] else -1 if x['close']<x['open'] else 0) for x in m[-8:])/max(sum(x['volume'] for x in m[-8:]),1e-12)
 momentum=clamp((p[-1]-p[-4])/(2*b)); d=1 if .3*structure+.25*pressure+.2*momentum>0 else -1
 context=h or m; upper=max(x['high'] for x in context[-20:-1]); lower=min(x['low'] for x in context[-20:-1]); room=upper-price if d==1 else price-lower
 vol=100*b/price; quality=30*d*structure+25*d*pressure+20*d*momentum+15*max(0,min(1,room/(3*a)))+10*max(0,1-abs(vol-.5)/2)
 reasons=[]; status='WAIT FOR ENTRY'; last=c[-1]; level=st.mean(x['close'] for x in c[-10:-1]); spike=last['volume']/max(st.mean(x['volume'] for x in c[-21:-1]),1e-12)
 breakout=last['close']>max(x['high'] for x in c[-6:-1]) if d==1 else last['close']<min(x['low'] for x in c[-6:-1])
 retest=(min(x['low'] for x in c[-3:])<=level+.25*a and price>level and price>c[-2]['high']) if d==1 else (max(x['high'] for x in c[-3:])>=level-.25*a and price<level and price<c[-2]['low'])
 if not (breakout or retest) or d*(last['close']-last['open'])<=0: reasons.append('1m confirmation pending')
 if spike<1.2: reasons.append('Volume spike pending')
 if d*structure<=0 or d*momentum<=0: reasons.append('5m momentum not aligned')
 if abs(price-level)>2*a or abs(price-p[-4])>3*b: reasons.append('Extended move: do not chase')
 if not .08<=vol<=3: reasons.append('ATR outside test range'); status='NO TRADE'
 stop=min(min(x['low'] for x in c[-6:])-.2*a,price-a) if d==1 else max(max(x['high'] for x in c[-6:])+.2*a,price+a)
 risk=abs(price-stop); cost=price*.002; reward=1.5*(risk+cost)+cost; target=price+d*reward
 if room<reward: reasons.append('Insufficient room to 15m barrier')
 if risk>3*a or cost>risk*.5 or target<=0 or stop<=0: reasons.append('Risk or estimated costs too high'); status='NO TRADE'
 if quality<45: reasons.append('Weak directional score')
 if not reasons: status='LONG READY' if d==1 else 'SHORT READY'
 else: stop=target=None
 return dict(status=status,direction=d,price=price,stop=stop,target=target,volatility=round(vol,3),pressure=round(pressure,2),spike=round(spike,2),reasons=reasons,candles=c[-30:],score=round(max(0,min(100,quality))))
def analyze(t,now):
 try:
  s=t['symbol']; r=evaluate(candles(s,'1m',60,now),candles(s,'5m',300,now),candles(s,'15m',900,now)); r.update(symbol=s,underlying=t.get('underlying_asset_symbol') or s.removesuffix('USDT').removesuffix('USD')); return r
 except (ValueError,KeyError,TypeError,requests.RequestException): return None
import threading
lock=threading.Lock(); state={'running':False,'result':None,'error':None}
def worker():
 try:
  ts=[t for t in get('/tickers') if t.get('contract_type')=='perpetual_futures' and float(t.get('turnover_usd') or 0)>0]; ts.sort(key=lambda t:float(t.get('turnover_usd') or 0),reverse=True); ts=ts[:100]; now=int(time.time())
  with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex: rows=[x for x in ex.map(lambda t:analyze(t,now),ts) if x]
  if not rows: raise ValueError('No valid candle data')
  rows.sort(key=lambda x:-x['score']); result=dict(bullish=sorted([x for x in rows if x['direction']==1],key=lambda x:(x['status']=='LONG READY',x['score']),reverse=True)[:4],bearish=sorted([x for x in rows if x['direction']==-1],key=lambda x:(x['status']=='SHORT READY',x['score']),reverse=True)[:4],analyzed=len(rows),failed=len(ts)-len(rows),selected=len(ts),asof=now)
  with lock: state.update(result=result,running=False)
 except Exception:
  with lock: state.update(error='Exchange data unavailable. Try again.',running=False)
@app.get('/api/scan')
def scan():
 with lock:
  if not state['running']:
   state.update(running=True,result=None,error=None); threading.Thread(target=worker,daemon=True).start()
 return jsonify(running=True),202
@app.get('/api/status')
def status():
 with lock:
  if state['running']: return jsonify(running=True),202
  if state['error']: return jsonify(error=state['error']),502
  return jsonify(state['result'] or {'error':'Start a scan first'})
@app.get('/')
def home():return '''<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><title>Crypto Scalping Scanner V4.1</title><style>body{background:#10151e;color:#eee;font:16px system-ui;margin:18px}button{padding:12px;border-radius:8px}article{background:#202938;padding:15px;margin:12px 0;border-radius:12px}a{color:#60a5fa}svg{width:100%;height:160px}small{color:#bbc}</style><h1>Crypto Scalping Scanner V4.1</h1><p>Top 100 • 1m / 5m / 15m • Experimental paper-trade setups</p><button onclick="scan()">Scan market</button><p id="status"></p><main id="out"></main><script>async function scan(){let s=document.getElementById('status'),o=document.getElementById('out');s.textContent='Scanning...';o.replaceChildren();try{let r=await fetch('/api/scan'),d=await r.json();while(r.status===202){await new Promise(resolve=>setTimeout(resolve,2000));r=await fetch('/api/status');d=await r.json();}if(!r.ok)throw Error(d.error);s.textContent='Analyzed '+d.analyzed+'/'+d.selected+' | unavailable '+d.failed+' | Snapshot '+new Date(d.asof*1000).toLocaleTimeString();for(let k of ['bullish','bearish']){let h=document.createElement('h2');h.textContent=k==='bullish'?'BULLISH — LONG CANDIDATES':'BEARISH — SHORT CANDIDATES';o.append(h);if(!d[k].length)o.append('NO TRADE — no confirmed setup');for(let x of d[k]){let a=document.createElement('article');function p(t){let e=document.createElement('p');e.textContent=t;a.append(e)}p(x.symbol+' | '+x.status+(Date.now()/1000-d.asof>120?' — STALE, DO NOT ENTER':''));if(x.reasons.length)p(x.reasons.join(' • '));p('Trend score '+x.score+'/100 | ATR '+x.volatility+'%');if(x.stop!==null){p('Reference entry '+x.price+' | Stop '+x.stop.toPrecision(7)+' | Target '+x.target.toPrecision(7)+' | Net R:R 1:1.5 (estimated) | Target move '+(100*Math.abs(x.target-x.price)/x.price).toFixed(2)+'%');}let vals=x.candles.map(c=>c.close),levels=x.stop===null?[]:[[x.price,'#60a5fa'],[x.stop,'#ef4444'],[x.target,'#22c55e']],lo=Math.min(...vals,...levels.map(z=>z[0])),hi=Math.max(...vals,...levels.map(z=>z[0])),y=v=>140-120*(v-lo)/(hi-lo||1);let svg=document.createElementNS('http://www.w3.org/2000/svg','svg');svg.setAttribute('viewBox','0 0 320 160');function line(points,color){let z=document.createElementNS(svg.namespaceURI,'polyline');z.setAttribute('points',points);z.setAttribute('stroke',color);z.setAttribute('fill','none');svg.append(z)}line(vals.map((v,i)=>`${i*310/(vals.length-1)},${y(v)}`).join(' '),'white');for(let [v,c] of levels)line(`0,${y(v)} 320,${y(v)}`,c);a.append(svg);let link=document.createElement('a');let path='/app/futures/trade/'+encodeURIComponent(x.underlying)+'/'+encodeURIComponent(x.symbol);let web='https://www.delta.exchange'+path;link.href=/Android/i.test(navigator.userAgent)?'intent://www.delta.exchange'+path+'#Intent;scheme=https;package=com.deltaexchangeindia;S.browser_fallback_url='+encodeURIComponent(web)+';end':web;link.textContent='Open in Delta app';a.append(link);let fallback=document.createElement('p');let w=document.createElement('a');w.href=web;w.target='_blank';w.rel='noopener noreferrer';w.textContent='Open website instead';fallback.append(w);a.append(fallback);o.append(a)}}}catch(e){s.textContent=e.message}}</script><small>Reference entries are closed-candle prices, not live quotes. Recheck price before any paper trade. Scores are not probabilities. Levels are hypothetical; 0.20% round-trip cost assumption, actual costs may differ. 1h context omitted to reduce API load. No orders are placed.</small>'''
if __name__=='__main__':app.run(host='0.0.0.0',port=int(os.environ.get('PORT',5000)))
