from flask import Flask, jsonify
import requests, time, concurrent.futures, statistics
app=Flask(__name__)
BASE='https://api.india.delta.exchange/v2'
def get(path,params=None):
 r=requests.get(BASE+path,params=params,timeout=12); r.raise_for_status(); d=r.json(); return d['result']
def analyze(t):
 try:
  now=int(time.time()); c=get('/history/candles',dict(symbol=t['symbol'],resolution='5m',start=now-3600*5,end=now)); c=sorted([x for x in c if int(x['time'])+300<=now],key=lambda x:x['time']);
  if len(c)<25:return None
  p=[float(x['close']) for x in c]; v=[float(x['volume']) for x in c]; a=c[-14:]; atr=statistics.mean(max(float(x['high'])-float(x['low']),abs(float(x['high'])-p[len(c)-14+i-1]),abs(float(x['low'])-p[len(c)-14+i-1])) for i,x in enumerate(a));
  if not atr or not p[-1]:return None
  trend=(statistics.mean(p[-5:])-statistics.mean(p[-20:]))/atr; momentum=(p[-1]-p[-6])/atr; pressure=sum(vv*(1 if float(x['close'])>float(x['open']) else -1 if float(x['close'])<float(x['open']) else 0) for x,vv in zip(c[-10:],v[-10:]))/max(sum(v[-10:]),1); score=0.5*trend+0.3*momentum+0.2*pressure; direction=1 if score>0 else -1
  return dict(symbol=t['symbol'],underlying=(t.get('underlying_asset_symbol') or t['symbol'].removesuffix('USDT').removesuffix('USD')),score=round(score,3),price=p[-1],volatility=round(100*atr/p[-1],3),stop=round(p[-1]-direction*1.5*atr,8),target=round(p[-1]+direction*3*atr,8),candles=c[-30:])
 except (ValueError,KeyError,TypeError,requests.RequestException):return None
@app.get('/api/scan')
def scan():
 try:
  ts=get('/tickers'); ts=[t for t in ts if t.get('contract_type')=='perpetual_futures']; ts.sort(key=lambda t:float(t.get('turnover_usd') or 0),reverse=True)
  with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex: rows=[x for x in ex.map(analyze,ts[:20]) if x]
  if not rows:return jsonify(error='No valid candle data returned'),502
  return jsonify(bullish=sorted([x for x in rows if x['score']>0],key=lambda x:-x['score'])[:4],bearish=sorted([x for x in rows if x['score']<0],key=lambda x:x['score'])[:4],analyzed=len(rows))
 except Exception:return jsonify(error='Exchange data unavailable. Try again.'),502
@app.get('/')
def home():return '''<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><title>Crypto Scanner</title><style>body{background:#10151e;color:#eee;font:16px system-ui;margin:18px}button{padding:12px;border-radius:8px}article{background:#202938;padding:15px;margin:12px 0;border-radius:12px}a.trade-card{display:block;color:inherit;text-decoration:none}a.trade-card:focus-visible{outline:2px solid #60a5fa;border-radius:12px}article{cursor:pointer}.trade-label{color:#60a5fa;font-weight:600}svg{width:100%;height:160px}small{color:#bbc}</style><h1>Crypto Scanner</h1><p>Delta India • 5-minute closed candles • Experimental signals</p><button onclick="scan()">Scan market</button><p id="status"></p><main id="out"></main><script>async function scan(){let s=document.getElementById('status'),o=document.getElementById('out');s.textContent='Scanning...';o.replaceChildren();try{let r=await fetch('/api/scan'),d=await r.json();if(!r.ok)throw Error(d.error);s.textContent='Analyzed '+d.analyzed+' contracts';for(let k of ['bullish','bearish']){let h=document.createElement('h2');h.textContent=k.toUpperCase();o.append(h);for(let x of d[k]){let a=document.createElement('article');let p=document.createElement('p');p.textContent=x.symbol+' | Score '+x.score+' | ATR '+x.volatility+'%';a.append(p);let q=document.createElement('p');q.textContent='Reference entry '+x.price+' | Stop '+x.stop+' | Target '+x.target;a.append(q);let vals=x.candles.map(c=>Number(c.close)),lo=Math.min(...vals,x.stop,x.target),hi=Math.max(...vals,x.stop,x.target),y=v=>140-120*(v-lo)/(hi-lo||1);let svg=document.createElementNS('http://www.w3.org/2000/svg','svg');svg.setAttribute('viewBox','0 0 320 160');function line(points,color){let z=document.createElementNS(svg.namespaceURI,'polyline');z.setAttribute('points',points);z.setAttribute('stroke',color);z.setAttribute('fill','none');z.setAttribute('stroke-width','2');svg.append(z)}line(vals.map((v,i)=>`${i*310/(vals.length-1)},${y(v)}`).join(' '),'white');for(let [v,c] of [[x.price,'#60a5fa'],[x.stop,'#ef4444'],[x.target,'#22c55e']])line(`0,${y(v)} 320,${y(v)}`,c);a.append(svg);let label=document.createElement('p');label.className='trade-label';label.textContent='Open '+x.symbol+' on Delta Exchange ↗';a.append(label);let link=document.createElement('a');link.className='trade-card';link.href='https://www.delta.exchange/app/futures/trade/'+encodeURIComponent(x.underlying)+'/'+encodeURIComponent(x.symbol);link.target='_blank';link.rel='noopener noreferrer';link.append(a);o.append(link)}}}catch(e){s.textContent=e.message}} </script><small>Blue: entry • Red: stop • Green: target. Illustrative levels, not orders. No login or trading enabled. Scores are directional, not probabilities.</small>'''
