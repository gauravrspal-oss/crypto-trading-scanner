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
def evaluate(c,m,h):
 p=[x['close'] for x in c]; price=p[-1]; a=st.mean(max(x['high']-x['low'],abs(x['high']-p[i-1]),abs(x['low']-p[i-1])) for i,x in enumerate(c) if i>=len(c)-14)
 if a<=0 or price<=0: raise ValueError('Invalid price')
 d=trend(h); reasons=[]; status='WAIT FOR ENTRY'; stop=target=None
 v=sum(x['volume'] for x in c[-10:]); pressure=sum(x['volume']*(1 if x['close']>x['open'] else -1 if x['close']<x['open'] else 0) for x in c[-10:])/max(v,1e-12)
 recent=c[-6:-1]; prior=c[-11:-6]; structure=(max(x['high'] for x in recent)>max(x['high'] for x in prior) and min(x['low'] for x in recent)>min(x['low'] for x in prior)) if d==1 else (max(x['high'] for x in recent)<max(x['high'] for x in prior) and min(x['low'] for x in recent)<min(x['low'] for x in prior))
 if not d or trend(m)!=d: reasons.append('15m / 1h trend not aligned'); status='NO TRADE'
 if not structure or trend(c)!=d: reasons.append('5m structure not confirmed')
 if d*pressure<0.2: reasons.append('Weak directional volume proxy')
 if abs(price-st.mean(p[-20:]))>1.5*a or abs(price-p[-6])>2.5*a: reasons.append('Extended move: do not chase')
 if not 0.15<=100*a/price<=3: reasons.append('ATR outside experimental range'); status='NO TRADE'
 level=st.mean(p[-10:-1]); last=c[-1]
 if d==1: retest=min(x['low'] for x in c[-3:])<=level+0.25*a and price>level and last['close']>last['open'] and price>c[-2]['high']; stop=min(x['low'] for x in c[-6:])-0.25*a; stop=min(stop,price-a); barrier=max(x['high'] for x in m[-30:-1]); room=barrier-price
 else: retest=max(x['high'] for x in c[-3:])>=level-0.25*a and price<level and last['close']<last['open'] and price<c[-2]['low']; stop=max(x['high'] for x in c[-6:])+0.25*a; stop=max(stop,price+a); barrier=min(x['low'] for x in m[-30:-1]); room=price-barrier
 risk=abs(price-stop)
 if not retest: reasons.append('Pullback / candle confirmation pending')
 if room<2*risk: reasons.append('Insufficient room to historical support/resistance')
 if risk>3*a: reasons.append('Stop too wide')
 if not reasons and d: status='LONG READY' if d==1 else 'SHORT READY'; target=price+d*2*risk
 else: stop=None
 return dict(status=status,direction=d,price=price,stop=stop,target=target,volatility=round(100*a/price,3),pressure=round(pressure,2),reasons=reasons,candles=c[-30:],score=round(100*(0.4*(trend(m)==d and d!=0)+0.3*structure+0.2*(d*pressure>=0.2)+0.1*retest)))
def analyze(t,now):
 try:
  s=t['symbol']; r=evaluate(candles(s,'5m',300,now),candles(s,'15m',900,now),candles(s,'1h',3600,now)); r.update(symbol=s,underlying=t.get('underlying_asset_symbol') or s.removesuffix('USDT').removesuffix('USD')); return r
 except (ValueError,KeyError,TypeError,requests.RequestException): return None
@app.get('/api/scan')
def scan():
 try:
  ts=[t for t in get('/tickers') if t.get('contract_type')=='perpetual_futures']; ts.sort(key=lambda t:float(t.get('turnover_usd') or 0),reverse=True); ts=ts[:20]; now=int(time.time())
  with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex: rows=[x for x in ex.map(lambda t:analyze(t,now),ts) if x]
  if not rows:return jsonify(error='No valid candle data returned'),502
  rows.sort(key=lambda x:-x['score']); return jsonify(bullish=[x for x in rows if x['status']=='LONG READY'][:4],bearish=[x for x in rows if x['status']=='SHORT READY'][:4],waiting=[x for x in rows if not x['status'].endswith('READY')],analyzed=len(rows),failed=len(ts)-len(rows))
 except Exception:return jsonify(error='Exchange data unavailable. Try again.'),502
@app.get('/')
def home():return '''<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><title>Crypto Scanner V2</title><style>body{background:#10151e;color:#eee;font:16px system-ui;margin:18px}button{padding:12px;border-radius:8px}article{background:#202938;padding:15px;margin:12px 0;border-radius:12px}a{color:#60a5fa}svg{width:100%;height:160px}small{color:#bbc}</style><h1>Crypto Scanner V2</h1><p>5m / 15m / 1h • Experimental paper-trade setups</p><button onclick="scan()">Scan market</button><p id="status"></p><main id="out"></main><script>async function scan(){let s=document.getElementById('status'),o=document.getElementById('out');s.textContent='Scanning...';o.replaceChildren();try{let r=await fetch('/api/scan'),d=await r.json();if(!r.ok)throw Error(d.error);s.textContent='Analyzed '+d.analyzed+' | unavailable '+d.failed;for(let k of ['bullish','bearish','waiting']){let h=document.createElement('h2');h.textContent=k.toUpperCase();o.append(h);if(!d[k].length)o.append('No qualifying setups');for(let x of d[k]){let a=document.createElement('article');function p(t){let e=document.createElement('p');e.textContent=t;a.append(e)}p(x.symbol+' | '+x.status);p('Trend score '+x.score+' | ATR '+x.volatility+'% | Volume proxy '+x.pressure);p(x.reasons.join(' • '));if(x.stop!==null){p('Reference entry '+x.price+' | Stop '+x.stop.toPrecision(7)+' | Target '+x.target.toPrecision(7));}let vals=x.candles.map(c=>c.close),levels=x.stop===null?[]:[[x.price,'#60a5fa'],[x.stop,'#ef4444'],[x.target,'#22c55e']],lo=Math.min(...vals,...levels.map(z=>z[0])),hi=Math.max(...vals,...levels.map(z=>z[0])),y=v=>140-120*(v-lo)/(hi-lo||1);let svg=document.createElementNS('http://www.w3.org/2000/svg','svg');svg.setAttribute('viewBox','0 0 320 160');function line(points,color){let z=document.createElementNS(svg.namespaceURI,'polyline');z.setAttribute('points',points);z.setAttribute('stroke',color);z.setAttribute('fill','none');svg.append(z)}line(vals.map((v,i)=>`${i*310/(vals.length-1)},${y(v)}`).join(' '),'white');for(let [v,c] of levels)line(`0,${y(v)} 320,${y(v)}`,c);a.append(svg);let link=document.createElement('a');link.href='https://www.delta.exchange/app/futures/trade/'+encodeURIComponent(x.underlying)+'/'+encodeURIComponent(x.symbol);link.target='_blank';link.rel='noopener noreferrer';link.textContent='Open chart on Delta';a.append(link);o.append(a)}}}catch(e){s.textContent=e.message}}</script><small>Scores are not probabilities. Levels are hypothetical, before fees and slippage. No orders are placed.</small>'''
if __name__=='__main__':app.run(host='0.0.0.0',port=int(os.environ.get('PORT',5000)))
