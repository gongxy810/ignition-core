// MPL-2.0 · ICT-AIO v21.2 © ICT_ES_NQ_Quant_Research_Lab
import type { Settings } from './inputs';
import { rank, tag, type Bar, type Frame } from './time';
export const tick=.01;

export function shortFvgEnabled(s:Settings,minutes:number){
  return minutes===2?s.showM2Fvg:minutes===3?s.showM3Fvg:minutes===5?s.showM5Fvg:false;
}

export function cisdEnabled(s:Settings,minutes:number,chart:number){
  if(minutes>=15)return s.showHtfCisd;
  if(minutes===chart&&s.showLtfCisd)return true;
  return minutes===2?s.showM2Cisd:minutes===3?s.showM3Cisd:minutes===5?s.showM5Cisd:false;
}

function inverseEnabled(s:Settings,minutes:number,chart:number){
  if(minutes>=15)return s.showHtfIfvg;
  return shortFvgEnabled(s,minutes)||(minutes===chart&&s.showLtfIfvg);
}
export const bodyHi=(b:Bar)=>Math.max(b.open,b.close);
export const bodyLo=(b:Bar)=>Math.min(b.open,b.close);
export function keep<T>(xs:T[],x:T,max:number) { xs.push(x); if(xs.length>max)xs.splice(0,xs.length-max); }
export interface Zone { top:number; bottom:number; u:number; l:number; dir:number; start:number; created:number; inverted:number; filled:number; tf:number; kind:'gap'|'first'|'fvg'; name:string; day:number; count:number }
export function zone(top:number,bottom:number,dir:number,start:number,created:number,tf:number,day:number,kind:Zone['kind']='fvg',name=tag(tf)):Zone {
  return {top,bottom,u:top,l:bottom,dir,start,created,tf,day,kind,name,inverted:-1,filled:-1,count:1};
}
export function fvg(a:Bar,c:Bar,min:number,start:number,end:number,tf:number,day:number,first=false) {
  const up=c.low-a.high>=min;
  if(!up && a.low-c.high<min)return;
  return zone(up?c.low:a.low,up?a.high:c.high,up?1:-1,start,end,tf,day,first?'first':'fvg');
}
/** 共振「FVG」维度，Pine 原文第 1188–1191 行：未失效 / 未反转的 M5 及以上缺口（或 09:30 首缺口）被回踩 ≥35% 且收盘未穿越。
 *  与 updateZone 的作废判定相互独立：原版先登记回踩、再判作废，同一根可以两者同时成立。 */
export function ceTouched(z:Zone,b:Bar,i:number,day:number) {
  const first=z.kind==='first',span=z.top-z.bottom;
  if(z.kind==='gap'||z.inverted>=0||first&&z.day<day||!first&&rank(z.tf)<100||i<=z.created||i<=z.start+2)return false;
  return z.dir===1?b.low<=z.top-.35*span&&b.close>=z.bottom:b.high>=z.bottom+.35*span&&b.close<=z.top;
}
export function updateZone(z:Zone,b:Bar,i:number,day:number,s:Settings,tf:number,atr:number,a15:number,prev:number,chg5:boolean,chg15:boolean) {
  const first=z.kind==='first', gap=z.kind==='gap', span=z.top-z.bottom, bull=z.dir===1, inv=z.inverted>=0;
  if((first||inv)&&z.day<day)return 'remove';
  if(i<=z.created||(!gap&&i<=z.start+2))return '';
  if(gap || !first&&!inv){
    if(z.filled<0){
      if(bull)z.u=Math.max(z.bottom,Math.min(b.low,z.u)); else z.l=Math.min(z.top,Math.max(b.high,z.l));
      if((bull?b.low<=z.bottom+2*tick:b.high>=z.top-2*tick)||z.u-z.l<=(gap?2*tick:Math.max(4*tick,.22*span))){
        z.filled=i; if(gap && s.gapFillMode==='仅未完全回补')return 'remove';
      }
    }
  }else if(inv&&!first){
    const pad=Math.max(4*tick,span*.35);
    if(!bull&&bodyLo(b)<z.u&&bodyHi(b)>=z.u)z.u=Math.max(z.bottom+pad,bodyLo(b));
    if(bull&&bodyHi(b)>z.l&&bodyLo(b)<=z.l)z.l=Math.min(z.top-pad,bodyHi(b));
  }
  if(gap)return '';
  const r=rank(z.tf), up=inv?!bull:bull;
  const htf=!inv && r>=400, mid=(r===200||r===300)&&tf<5;
  const beyond=(close:number,pad:number)=>up?close<z.bottom-pad:close>z.top+pad;
  const broken=htf||mid?((htf?chg15:chg5)&&beyond(prev,2*tick))||beyond(b.close,htf?a15*.35:atr*.45):beyond(b.close,2*tick);
  if(broken){
    if(!inv && z.day===day && (first && s.showFirst930 || !first && inverseEnabled(s,z.tf,tf) && r<=300 && (r>=100 || span>=atr*.18) && i-z.start<=(tf<=1?300:120))){
      z.inverted=i; z.u=z.top; z.l=z.bottom; z.filled=-1; return 'invert';
    }
    return 'remove';
  }
  if(!inv && (first||r>=100) && (bull?b.low<=z.top-.35*span&&b.close>=z.bottom:b.high>=z.bottom+.35*span&&b.close<=z.top))return 'ce';
  return '';
}
/** 合并只作用于展示副本，不能改变原缺口的后续失效条件。 */
export function fuseZones(input:Zone[],s:Settings,tf:number,slow:number,a5:number,a15:number,a60:number,day:number) {
  const out:Zone[]=[];
  const order=(z:Zone)=>z.kind==='gap'?350:z.kind==='first'?250:rank(z.tf);
  for(const raw of [...input].reverse().sort((a,b)=>order(b)-order(a))){
    const z={...raw}, cur=tf===z.tf, gap=z.kind==='gap', first=z.kind==='first', inv=z.inverted>=0;
    const enabled=gap?s.showPriceGaps:first?s.showFirst930:inv?inverseEnabled(s,z.tf,tf):
      z.tf>=15?s.showHtfFvg:shortFvgEnabled(s,z.tf)||cur&&(s.showCurTfFvg||s.showLtfDispFvg);
    if(!enabled)continue;
    if(z.filled>=0){
      if(z.day!==day || !(gap?s.gapFillMode:s.fvgFillMode).startsWith('回补即止'))continue;
      z.u=z.top;z.l=z.bottom;
    }
    if(z.u-z.l<=2*tick)continue;
    let joined=false;
    if(!gap&&!first&&!inv&&z.filled<0)for(const f of out){
      if(f.kind!=='fvg'||f.inverted>=0||f.filled>=0||f.dir!==z.dir)continue;
      const r=order(z), overlap=Math.min(f.u,z.u)-Math.max(f.l,z.l), width=z.u-z.l+f.u-f.l;
      const distance=Math.max(0,f.start-z.start,z.start-f.created), upper=Math.max(f.u,z.u), lower=Math.min(f.l,z.l);
      const near=s.showLtfDispFvg && distance<=(r<100?14:Math.round((r===100?30:90)/tf)) && -overlap<=Math.min((r<100?slow*1.48:r===100?a5*1.45:a15*.85),width*1.35) && upper-lower<=(r<100?a15:a60)*1.15;
      const hit=overlap>0&&overlap/(z.u-z.l)>=.16;
      if(order(f)>=r&&r<=200&&(hit||near)||order(f)>r&&hit){
        if(near||order(f)===r){f.u=upper;f.l=lower;f.start=Math.min(f.start,z.start);f.created=Math.max(f.created,z.created);}
        f.count++;
        if(order(f)<=200 && (order(f)===r||f.name.includes('融合'))){
          f.tf=Math.max(f.tf,r<100?(f.count>=3||upper-lower>=a5*.85?15:5):r===100?15:60);f.name=tag(f.tf)+' FVG(融合)';
        }
        joined=true; break;
      }
    }
    if(!joined)out.push(z);
  }
  return out.filter(z=>z.kind!=='fvg'||z.inverted>=0||z.tf!==tf||z.count>=2||s.showCurTfFvg||shortFvgEnabled(s,z.tf)||z.tf>=15);
}

export interface Box {start:number;end:number;top:number;bottom:number;poc:number;tf:number;htf:boolean;day:number;dir:number;breakAt:number;extreme:number;extAt:number; trapHi?:[number,number];trapLo?:[number,number];raidHi?:[number,number];raidLo?:[number,number]}
export function balance(rows:Bar[],start:number,end:number,atr:number,scale:number,span:number,tf:number,day:number,htf=false):Box|undefined {
  const n=rows.length, half=Math.floor(n/2);
  if(n<6||!(atr>0))return;
  let h1=-Infinity,h2=h1,l1=Infinity,l2=l1,hi=h1,lo=l1,ih=0,il=0,raw=0,total=0,drift=0;
  for(let j=0;j<n;j++){
    const b=rows[j]; hi=Math.max(hi,bodyHi(b));lo=Math.min(lo,bodyLo(b));raw+=b.high-b.low;total+=Math.min(b.high-b.low,scale*2.3);
    drift+=(j<half?-1:1)*(b.open+b.close)/2;
    if(b.high>=h1){h2=h1;h1=b.high;ih=j;}else h2=Math.max(h2,b.high);
    if(b.low<=l1){l2=l1;l1=b.low;il=j;}else l2=Math.min(l2,b.low);
  }
  const pad=Math.max(tick,hi-lo)*(htf?.22:.25), top=Math.max(hi,Math.min(h2,hi+pad)),bottom=Math.min(lo,Math.max(l2,lo-pad)),height=top-bottom;
  const poc=(top+bottom)/2;
  if(htf){if(height<atr*.75||height>Math.min(atr*2.35,span*.34)||raw/height<n*.42)return;}
  else if(Math.abs(drift)>.32*height*half||Math.abs(rows[n-1].close-rows[0].open)>.62*height||raw/n>.58*height||height<atr*.85||height>Math.min(scale*(1.48+.036*n),span*.2)||total/height<Math.max(2.6,n*.2))return;
  let hits=0,inside=0,side=0,turns=0;
  for(const b of rows){
    const z=height*(htf?.15:.14);
    if(bodyHi(b)<=top+z&&bodyLo(b)>=bottom-z)inside++;
    if(b.high>=bottom+.25*height&&b.low<=top-.25*height)hits++;
    const h=b.high>=poc+.24*height,l=b.low<=poc-.24*height;
    const next=h&&!l?1:l&&!h?-1:h&&l&&b.high-b.low<=.78*height?(b.close>=b.open?1:-1):side;
    if(next!==side){turns++;side=next;}
  }
  if(inside*5<n*4||!htf&&(turns<4||hits*5<n*3))return;
  const box:Box={top,bottom,poc,start,end,tf,day,htf,dir:0,breakAt:-1,extreme:NaN,extAt:-1};
  const mx=Math.max(height*.95,atr*1.45);
  if(!htf&&h1>top+atr*.16&&h1<=top+mx)box.trapHi=box.raidHi=[start+ih,h1];
  if(!htf&&l1<bottom-atr*.16&&l1>=bottom-mx)box.trapLo=box.raidLo=[start+il,l1];
  return box;
}
export function advanceBox(c:Box,b:Bar,i:number,prev:number,atr:number) {
  const height=Math.max(tick,c.top-c.bottom),mx=Math.max(height*.95,atr*1.45),pad=Math.max(atr*.40,height*.28);
  if(c.dir){
    if(i<=c.breakAt||i-c.breakAt>(c.htf?16:8))return 0;
    const up=c.dir>0;
    if(up?b.high>=c.extreme:b.low<=c.extreme){c.extreme=up?b.high:b.low;c.extAt=i;}
    if(up?c.extreme-c.top<=height*1.15&&b.close<c.top-atr*.06:c.bottom-c.extreme<=height*1.15&&b.close>c.bottom+atr*.06){
      if(up)c.trapHi=c.raidHi=[c.extAt,c.extreme];else c.trapLo=c.raidLo=[c.extAt,c.extreme];
      c.dir=0;c.breakAt=-1;c.end=i;return up?-1:1;
    }
    return 0;
  }
  if(i<=c.end)return 0;
  c.end=i;
  for(const d of [1,-1]){
    const edge=d>0?c.top:c.bottom,dc=(b.close-edge)*d,ex=d>0?b.high:b.low;
    if(dc>atr*.15&&(prev-edge)*d>2*tick||dc>pad&&(b.close-b.open)*d>=atr*.35||dc>0&&(ex-edge)*d>mx){
      const trap=d>0?c.trapLo:c.trapHi;c.dir=trap?2*d:d;c.breakAt=c.extAt=i;c.extreme=ex;
      return trap||(b.close-b.open)*d>=atr*.32?d:0;
    }
  }
  let signal=0;
  if(b.high>c.top+atr*.1&&(!c.raidHi||b.high>=c.raidHi[1]))c.raidHi=[i,b.high];
  if(b.low<c.bottom-atr*.1&&(!c.raidLo||b.low<=c.raidLo[1]))c.raidLo=[i,b.low];
  if(c.raidHi&&b.close<=c.top){if(!c.trapHi&&b.close<c.poc)signal=-1;c.trapHi=c.raidHi;}
  if(c.raidLo&&b.close>=c.bottom){if(!c.trapLo&&b.close>c.poc)signal=1;c.trapLo=c.raidLo;}
  return signal;
}

interface Side { o:number; start:number; ex:number; at:number; candidate?:Side }
export interface Cisd { start:number; at:number; end:number; price:number; ex:number; extAt:number; dir:number; tf:number; rank:number; chain:string[]; invalid:boolean; done:boolean }
export class Wave {
  dir=0; sides: Array<Side|undefined>=[];
  constructor(readonly tf:number,readonly rank:number) {}
  step(b:Frame,min:number):Cisd|undefined {
    let hit:Cisd|undefined;
    for(const d of [1,-1]){
      const side=d===1?0:1,ex=d===1?b.high:b.low,at=d===1?b.hi:b.lo;
      let w=this.sides[side]; const c=w?.candidate;
      if(c&&w){
        if((ex-c.ex)*d>=0){c.ex=ex;c.at=at;}
        if((c.ex-w.ex)*d>=0||(c.ex-c.o)*d>=min)w=this.sides[side]=c;
      }
      if(w&&b.end>w.start&&(b.close-w.o)*d<0&&(b.close-b.open)*d<0&&(w.ex-w.o)*d>=min){
        this.dir=-d;this.sides[side]=undefined;
        hit={start:w.start,at:b.end,end:b.end+2,price:w.o,ex:w.ex,extAt:w.at,dir:-d,tf:this.tf,rank:this.rank,chain:[tag(this.tf)],invalid:false,done:false};
      }
    }
    const d=Math.abs(b.close-b.open)/Math.max(tick,b.high-b.low)<=.16?this.dir:b.close>b.open?1:-1;
    if(d){
      const side=d>0?0:1, w=this.sides[side], other=this.sides[1-side], ex=d>0?b.high:b.low,at=d>0?b.hi:b.lo;
      if(other)other.candidate=undefined;
      if(!w||d!==this.dir){
        const next={o:b.open,start:b.start,ex,at};
        if(w&&Math.abs(w.ex-w.o)>=min&&(ex-w.ex)*d<0&&(ex-b.open)*d<min)w.candidate=next;
        else this.sides[side]=next;
      }else if(!w.candidate){
        if((ex-w.ex)*d>=0){w.ex=ex;w.at=at;}
        if(Math.abs(ex-w.o)>=min*2.8&&Math.abs(ex-b.open)>=min*1.1&&(b.close-b.open)*d>0){w.o=b.open;w.start=b.start;}
      }
      this.dir=d;
    }
    return hit;
  }
}
export function advanceCisd(c:Cisd,b:Bar,i:number,atr:number) {
  if(i<=c.at||c.invalid)return;
  const pad=Math.max(atr*.85,Math.abs(c.price-c.ex)*.55);
  if(c.dir>0?b.low<c.ex-2*tick||b.close<c.price-pad:b.high>c.ex+2*tick||b.close>c.price+pad){
    c.invalid=c.done=true;c.end=Math.max(c.at+2,i);
  }else if(!c.done&&i>c.at+1&&(c.dir>0?b.low<=c.price:b.high>=c.price)){c.done=true;c.end=Math.max(c.at+3,i);}
}
