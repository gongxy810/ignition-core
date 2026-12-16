// MPL-2.0 · ICT-AIO v21.2 © ICT_ES_NQ_Quant_Research_Lab
import type { Settings } from './inputs';
export interface Bar { time: number; open: number; high: number; low: number; close: number }
export type PeerBars = Record<string,Bar[]>;
export type Peer = Record<string,Bar>;
export interface Frame extends Bar { start: number; hi: number; lo: number; end: number; peers: Peer }
const mod = (x:number,n:number) => ((x%n)+n)%n;
// 输入 time 为美东挂钟开盘秒，不对它再做一次本地时区转换。美国 2007 年后夏令时规则。
function dst(t:number) {
  const y = new Date(t*1000).getUTCFullYear();
  const sunday = (month:number, day:number) => Date.UTC(y,month,day + (7-new Date(Date.UTC(y,month,day)).getUTCDay())%7,2)/1000;
  return t >= sunday(2,8) && t < sunday(10,1);
}
export function clock(time:number, mode='America/New_York') {
  const offset = mode==='UTC-5 (EST)' ? (dst(time) ? -3600 : 0) : mode==='UTC-4 (EDT)' ? (dst(time) ? 0 : 3600) : 0;
  const t = time + offset, seconds = mod(t,86400), minute = Math.floor(seconds/60);
  const day = Math.floor((t+21600)/86400), elapsed = mod(t+21600,86400);
  const dow = mod(day+4,7)+1, week = Math.floor((day+3)/7);
  const weekly = dow>=2 && dow<=5 ? dow-1 : 5;
  const daily = Math.floor(elapsed/21600)+1, m90 = Math.floor(elapsed%21600/5400)+1;
  const micro = Math.floor(elapsed%5400/1350)+1, nano = Math.floor(elapsed%1350/337.5)+1;
  const sum = daily + m90 + micro;
  return { t, day, week, dow, minute, elapsed, weekly, daily, m90, micro, nano, code:`${daily}-${m90}-${micro}`, highlight:sum%3===0, digit:sum>9?sum-9:sum, pause:minute>=1020 && minute<1080 };
}
export type Clock = ReturnType<typeof clock>;
export const tag = (m:number) => m===1440?'1D':m===10080?'1W':m>=60 && m%60===0?`H${m/60}`:`M${m}`;
export const rank = (m:number) => m>=1440?500:m>=240?400:m>=60?300:m>=15?200:m>=5?100:60;
export function bucket(q:Clock,m:number) { return m===10080?q.week:m===1440?q.day:Math.floor((q.t+21600)/(60*m)); }
export function frame(b:Bar,i:number,peers:Peer={}):Frame { return {...b,start:i,end:i,hi:i,lo:i,peers:{...peers}}; }
export function accumulate(f:Frame,b:Bar,i:number,peers:Peer={}) {
  if (b.high>=f.high) { f.high=b.high; f.hi=i; }
  if (b.low<=f.low) { f.low=b.low; f.lo=i; }
  f.close=b.close; f.end=i;
  for (const k in peers) {
    const p=peers[k], prev=f.peers[k];
    f.peers[k]=prev ? {...prev,high:Math.max(prev.high,p.high), low:Math.min(prev.low,p.low),close:p.close} : p;
  }
}
export class Wilder {
  count=0; total=0; value=0; last=NaN;
  constructor(readonly n:number) {}
  add(b:Bar) {
    const tr = Math.max(b.high-b.low, Number.isFinite(this.last)?Math.max(Math.abs(b.high-this.last),Math.abs(b.low-this.last)):0);
    this.last=b.close; this.count++;
    if (this.count<=this.n) { this.total+=tr; this.value=this.total/this.count; }
    else this.value+=(tr-this.value)/this.n;
    return this.value;
  }
}
/** closed 只在下一桶第一根到来时改变；未完成的 cur 仅用于当前 PO3 展示和当下状态。 */
export class Tracker {
  cur?:Frame; closed:Frame[]=[]; key=NaN; atr=new Wilder(14); ema=NaN;
  swingH=NaN; swingL=NaN; structure=0; order=0;
  constructor(readonly minutes:number) {}
  push(b:Bar,i:number,q:Clock,peers:Peer={},gap=.14) {
    const id=bucket(q,this.minutes);
    if (this.cur && this.key===id) { accumulate(this.cur,b,i,peers); return undefined; }
    const last=this.cur;
    this.cur=frame(b,i,peers); this.key=id;
    if (!last) return;
    const a=this.closed; a.push(last); if(a.length>28)a.shift();
    const atr=this.atr.add(last); this.ema=Number.isFinite(this.ema)?this.ema+2/21*(last.close-this.ema):last.close;
    if(a.length>=6){
      const x=a.slice(-6), p=x[3];
      if(x.every((r,j)=>j<=3?r.high<=p.high:r.high<p.high))this.swingH=p.high;
      if(x.every((r,j)=>j<=3?r.low>=p.low:r.low>p.low))this.swingL=p.low;
    }
    if(last.close>this.swingH)this.structure=1; else if(last.close<this.swingL)this.structure=-1;
    const old=a[a.length-3];
    if(old && last.low-old.high>=atr*gap)this.order=1; else if(old && old.low-last.high>=atr*gap)this.order=-1;
    return last;
  }
  bias(close:number) { return close>this.swingH?1:close<this.swingL?-1:this.structure; }
}
export const macros = [
  ['mac1950',1190,1210,'macGrpAsia'],['mac2350',1430,10,'macGrpAsia'],['mac0150',110,130,'macGrpLon'],['mac0233',153,180,'macGrpLon'],['mac0403',243,270,'macGrpLon'],
  ['mac0850',530,550,'macGrpNy'],['mac0950',590,610,'macGrpNy'],['mac1050',650,670,'macGrpNy'],['mac1150',710,730,'macGrpNy'],['mac1310',790,820,'macGrpNy'],['mac1350',830,850,'macGrpNy'],['mac1515',915,945,'macGrpNy'],
] as const;
export function macroAt(m:number,s:Settings) {
  if(s.showMacroBoxes) for(const [key,a,b,group] of macros) if(s[group] && s[key] && (a>b?m>=a||m<b:m>=a&&m<b))return `Macro ${key.slice(3,5)}:${key.slice(5)}`;
  return '';
}
export function peerPlan(ticker:string,available:string[],s:Settings) {
  const nq=/NQ|QQQ|NAS/.test(ticker);
  const primary=nq?['ES1!','ES','SPX','SPY']:['NQ1!','NQ','QQQ'];
  const secondary=/YM|DJI|US30/.test(ticker)?['ES1!','ES','SPX','SPY']:['YM1!','YM'];
  const tertiary=/RTY|IWM/.test(ticker)?['NQ1!','NQ','QQQ']:['RTY1!','RTY'];
  const names:string[]=[], missing:string[]=[];
  const add=(custom:string, fallback:string[])=>{
    const c=custom.trim().toUpperCase().replace(/^[^:]*:/,'');
    const usable=(x:string)=>x!==ticker && !names.includes(x) && available.includes(x);
    if(c && !usable(c))missing.push(c);
    const pick=[c,...fallback].find(x=>x && usable(x));
    if(pick) names.push(pick); else if(!missing.includes(fallback[0])) missing.push(fallback[0]);
  };
  add(s.customPeer1,primary);
  if(!s.smtPairMode.startsWith('双指') || s.customPeer2.trim()) add(s.customPeer2,secondary);
  if(s.smtPairMode.startsWith('四指')) add('',tertiary);
  return {names,missing};
}
export function divergence(high:boolean,a:number,b:number,p:Peer,q:Peer) {
  const k=high?'high':'low';
  return Object.keys(p).filter(name=>q[name] && (high?b>a:b<a)!==(high?q[name][k]>p[name][k]:q[name][k]<p[name][k])).join('+');
}
export function advanceQt(time:number,minutes:number,mode:string) {
  let t=time+minutes*60;
  // 只推进日历，不生成未来 OHLC。周五 17:00 至周日 18:00 不交易。
  for(let i=0;i<4;i++) {
    const q=clock(t,mode);
    if(q.pause) t+=86400-q.elapsed;
    else if(q.dow===7 || q.dow===1)t+=86400-q.elapsed;
    else break;
  }
  return t;
}
