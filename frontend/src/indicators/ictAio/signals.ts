// MPL-2.0 · ICT-AIO v21.2 © ICT_ES_NQ_Quant_Research_Lab
import type { Settings } from './inputs';
import { accumulate, frame, divergence, type Bar, type Peer, type Frame, type Clock } from './time';
import { tick, keep, bodyHi, bodyLo } from './structures';
export interface Link { a:number; b:number; p:number; q:number; high:boolean; name:string; rank:number; key?:string; extreme?:number; tf?:number }
export interface Badge { i:number; p:number; dir:number; text:string; tip:string; score:number; kind:number; invalid:number; dead?:boolean }
export function clean(bars:Bar[],l:Link,tolerance:number,body=true) {
  const n=l.b-l.a;
  if(n<=1||n>3600)return false;
  for(let i=l.a+1;i<l.b;i++){
    const b=bars[i],y=l.p+(l.q-l.p)*(i-l.a)/n;
    if(body ? l.high ? bodyHi(b)>y+2*tick||b.high>Math.max(l.p,l.q)+tolerance : bodyLo(b)<y-2*tick||b.low<Math.min(l.p,l.q)-tolerance : l.high?b.high>y+tolerance:b.low<y-tolerance)return false;
  }
  return true;
}
export class Quarter {
  prev?:Frame; cur?:Frame; id='';
  step(key:string,b:Bar,i:number,peers:Peer,reset:boolean) {
    if(key!==this.id){this.prev=reset?undefined:this.cur;this.cur=frame(b,i,peers);this.id=key;}
    else if(this.cur)accumulate(this.cur,b,i,peers);
  }
  link(high:boolean,day:number,rank:number): Link|undefined {
    if(!this.prev||!this.cur)return;
    const k=high?'high':'low', j=high?'hi':'lo', a=this.prev,b=this.cur;
    const name=divergence(high,a[k],b[k],a.peers,b.peers);
    if(name)return {a:a[j],b:b[j],p:a[k],q:b[k],high,rank,name:name+(rank===90?'·m90':'·μQ'),key:`${day}:${this.id}:${high}`};
  }
}
interface DualSide { i:number; main:boolean; peer:boolean; ex:number; at:number; done:boolean }
export class DualPool {
  main?:Frame; peer?:Frame; sides:Partial<Record<number,DualSide>>={};
  constructor(readonly name:string) {}
  add(b:Bar,p:Bar,i:number){
    if(!this.main||!this.peer){this.main=frame(b,i);this.peer=frame(p,i);}
    else {accumulate(this.main,b,i);accumulate(this.peer,p,i);}
  }
  check(b:Bar,p:Bar,i:number,atr:number,tf:number,wave:number,mainName:string,peerName:string): Badge[] {
    if(!this.main||!this.peer)return [];
    const hits:Badge[]=[];
    for(const d of [1,-1]){
      const k=d===1?'high':'low',m=this.main[k],r=this.peer[k],mh=(b[k]-m)*d>tick,ph=(p[k]-r)*d>tick;
      const s=this.sides[d];
      if(!s){if(mh||ph)this.sides[d]={i,main:mh,peer:ph,ex:b[k],at:i,done:false};continue;}
      if(s.done)continue;
      s.main ||= mh; s.peer ||= ph;
      if((b[k]-s.ex)*d>=0){s.ex=b[k];s.at=i;}
      const age=i-s.i, dm=(b.close-m)*d,dp=(p.close-r)*d, mb=(b.close-b.open)*d,pb=(p.close-p.open)*d;
      const both=s.main&&s.peer, reject=dm<0&&dp<0&&mb<0&&pb<0;
      const kind=both&&dm>atr*.10&&dp>0&&mb>0&&pb>=0?1:both&&age>=1&&reject&&dm<-atr*.15?2:!both&&age>=1&&reject&&(wave===-d||Math.abs(s.ex-b.close)>=atr*.35)?3:0;
      if(kind){
        const dir=kind===1?d:-d;
        const tip=(kind===1?'⚡双扫同向·顺势':kind===2?'双扫收回·假破':`★单扫不跟·反转 ${s.main?mainName:peerName}独扫`)+(dir>0?'▲':'▼');
        hits.push({i:kind===1?i:s.at,p:kind===1?(d===1?b.low:b.high):s.ex,dir,kind,score:0,text:`${tip} [${this.name}]`,tip,invalid:kind===1?m-d*atr*.8:s.ex});
        s.done=true;
      }else if(age>Math.max(2,Math.round(8/tf))+4)s.done=true;
    }
    return hits;
  }
}
export interface RR { dir:number; start:number; entry:number; sl:number; tp1:number; tp2:number; hit:boolean; name:string; target:string }
export function advanceRR(rr:RR,b:Bar,i:number,pause:boolean,hold:number){
  const up=rr.dir>0;
  if(up?b.high>=rr.tp1:b.low<=rr.tp1)rr.hit=true;
  const sl=rr.hit?rr.entry:rr.sl;
  return !(pause || i-rr.start>=hold || (up?b.low<=sl||b.high>=rr.tp2:b.high>=sl||b.low<=rr.tp2));
}
export function makeRR(b:Bar,i:number,dir:number,ext:number,atr:number,a5:number,a15:number,a60:number,tf:number,s:Settings,targets:[string,number][],name:string,q1=NaN):RR|undefined {
  const entry=b.close,sl=ext-dir*.25*atr,risk=Math.abs(entry-sl);
  if(!Number.isFinite(risk)||risk<atr*.60||risk>(tf<=1?Math.min(a5*1.15,atr*3.1):a15*.9)||(entry-sl)*dir<=0)return;
  const cap=Math.min(s.maxRrTarget*risk,tf<=1?a15*1.25:a60*1.35),min=Math.min(s.minRrTarget*risk,cap*.92);
  let distance=Infinity,target='';
  const qd=(q1-entry)*dir;
  if(qd>=min&&qd<=cap){distance=qd;target='Q1极值';}
  else for(const [id,p] of targets){const d=(p-entry)*dir;if(d>=min&&d<=cap&&d<distance){distance=d;target=id;}}
  if(!Number.isFinite(distance)){
    distance=Math.min(Math.max(s.minRrTarget,1.65)*risk,cap);
    if(distance<(s.minRrTarget-.15)*risk)return;
    target=(distance/risk).toFixed(1)+'R目标';
  }
  const tp1=entry+dir*Math.max(.6*risk,Math.min(s.tp1RatioIn*risk,distance*.68));
  return {dir,start:i,entry,sl,tp1,tp2:entry+dir*distance,hit:false,target,name};
}
export function rrWindow(q:Clock,s:Settings){
  const m=q.minute,core=m>=510&&m<=945,mode=s.rrSessionMode;
  return mode.startsWith('美盘核心')?core:mode.startsWith('美盘+')?core||m>=120&&m<=300:mode.startsWith('黄金')?m>=530&&m<=690||m>=795&&m<=945:!q.pause;
}
export class Sync {
  hour=NaN; open=NaN; tier=0; lock=0; lockAt=-999; dir=0; pin=NaN; qOpen=NaN; target=NaN; strong=false; qTier=0; end=-999; relHi=NaN; relLo=NaN;
  step(i:number,b:Bar,tf:number,q:Clock,a15:number,last:Frame|undefined,previous:Frame|undefined,current:Frame,s:Settings){
    if(tf>15)return;
    const minute=q.minute, isNewHour=minute%60===0;
    if(!Number.isFinite(this.hour)||isNewHour||this.lock&&i-this.lockAt>Math.round(16/tf)){this.hour=b.open;this.lock=0;}
    const tier=(m:number)=>m%240===0?2:m%60===0?1:0;
    if(last){
      const range=Math.max(tick,last.high-last.low);
      if(this.tier&&range>=.42*a15){
        const up=last.close-last.open>=.35*range&&last.open-last.low>=.20*range&&last.lo<last.hi;
        const dn=last.open-last.close>=.35*range&&last.high-last.open>=.20*range&&last.hi<last.lo;
        this.dir=up?1:dn?-1:0;
        if(this.dir){this.pin=up?last.low:last.high;this.qOpen=last.open;this.target=up?last.high:last.low;this.end=i-1;this.strong=range>=.82*a15;this.qTier=this.tier;}
      }
      if(this.tier||tier(minute)||previous&&last.high>previous.high)this.relHi=last.high;
      if(this.tier||tier(minute)||previous&&last.low<previous.low)this.relLo=last.low;
      this.tier=tier(minute);this.open=b.open;
    }
    if(this.dir===1&&b.low<this.pin||this.dir===-1&&b.high>this.pin)this.dir=0;
    const mv=this.open-this.hour;
    if(s.rrGateMode.endsWith('禁追锁') && tier(Math.floor(minute/15)*15+15) && !this.lock && current.high-current.low>=1.85*a15 && Math.abs(mv)>=1.6*a15&&(b.close-this.open)*mv>0){this.lock=Math.sign(mv);this.lockAt=i;}
  }
}
export interface ConfDims { sweep:boolean; smt:boolean; ssmt:boolean; sync:boolean; fvg:boolean; cisd:boolean }
/** Pine 原文第 1811 行：六个维度各计 1 分。双指 / 四指 SMT 同属 SMT 一维，多个对照同时背离不加分。 */
export const confScore=(d:ConfDims)=>[d.sweep,d.smt,d.ssmt,d.sync,d.fvg,d.cisd].filter(Boolean).length;
/** Pine liveOpenTier==2：当前 15m 桶与 4H 桶同开（4H 以 18:00 为锚：18/22/02/06/10/14 点，与本地 H4 聚合一致），或 09:30–10:10。 */
export const confSync=(minute:number,tf:number)=>tf<=15&&(minute+360)%240<15||minute>=570&&minute<=610;
export function confluence(out:Badge[],s:Settings,dir:number,dims:ConfDims,i:number,bars:Bar[]){
  const score=confScore(dims),{smt,fvg:zone}=dims;
  // Pine 第 1812 行：Sweep、SMT 或 SSMT、CISD 三项必备
  if(!s.showConfBadges||score<s.minConfScore||!dims.sweep||!(smt||dims.ssmt)||!dims.cisd)return;
  const up=dir>0, k=up?'low':'high'; let j=i;
  for(let a=i-1;a>=Math.max(0,i-4);a--)if((bars[j][k]-bars[a][k])*dir>0)j=a;
  const symbol=s.confSymIn.split(' ')[0],title=up?'多头共振':'空头共振';
  const full=`${title}(Sweep+${smt?'SMT':'SSMT'}+CISD${zone?'+FVG':''})`;
  const names=[['Sweep',dims.sweep],['SMT',smt],['SSMT',dims.ssmt],['4H同开/开盘窗',dims.sync],['FVG',zone],['CISD',dims.cisd]].filter(x=>x[1]).map(x=>x[0]).join(' · ');
  const tip=`${symbol}${full} [${score}维] ${names}`;
  const text=symbol+(s.confTxtMode==='仅大图标'?'':s.confTxtMode==='图标+简短提示'?title+(up?'▲':'▼'):full);
  const item={i:j,p:bars[j][k],text,tip,score,dir,kind:0,invalid:bars[j][k]};
  // 同向合并：找「同方向最近一条」，不能只看数组末尾——多空共振在同一批 K 线上交替入列时，末尾永远是对侧，同向标记就会每根柱子各追加一条
  // （原版 Pine 只比较末尾，大幅跳空后连续几根都满足条件时会复现同一标记）。同向 40 根内只保留一条，维度更高（或相等取最新）者覆盖。
  const prev=lastSameDir(out,dir);
  if(prev&&!prev.dead&&Math.abs(j-prev.i)<=40){if(score>=prev.score)Object.assign(prev,item);}else keep(out,item,20);
}
export function lastSameDir(out:readonly Badge[],dir:number):Badge|undefined{
  for(let k=out.length-1;k>=0;k--){const x=out[k];if(!x.kind&&x.dir===dir)return x;}
}
