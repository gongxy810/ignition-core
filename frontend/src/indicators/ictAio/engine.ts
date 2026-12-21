// MPL-2.0 · ICT-AIO v21.2 © ICT_ES_NQ_Quant_Research_Lab
import { defaults, type Settings } from './inputs';
import { Tracker, Wilder, accumulate, clock, divergence, frame, macroAt, rank, tag, type Frame, type Bar, type Peer, type PeerBars } from './time';
import { shortFvgEnabled, cisdEnabled, Wave, advanceBox, advanceCisd, balance, bodyHi, bodyLo, ceTouched, fuseZones, fvg, keep, tick, updateZone, zone, type Box, type Cisd, type Zone } from './structures';
import { DualPool, Quarter, Sync, advanceRR, clean, confluence, confSync, makeRR, rrWindow, type Badge, type Link, type RR } from './signals';
export interface Level { i:number; price:number; high:boolean; text:string; sub:string; rank:number; kind:'day'|'week'|'pivot'|'session'|'open'|'intraday' }
interface Pivot { high:boolean; i:number; price:number; rank:number; tf:number; peers:Peer; atr:number; swept:boolean }
export interface SessionBox { start:number; end:number; top:number; bottom:number; name:string; color:string; session:boolean }
export interface Request { bars:Bar[]; ticker:string; tf:number; peers:PeerBars; settings?:Settings; missing?:string[] }
export interface LiveRequest extends Request { confirmedCount: number }
const last=<T>(a:T[],n=1)=>a[a.length-n];
const sign=(x:number)=>x>=2?1:x<=-2?-1:0;
const sideKey=(h:boolean)=>h?'high':'low';
const weekDays=['','Sunday','Monday','Tuesday','Wednesday','Thursday','Friday','Saturday'];
const same=(a:number,b:number)=>Math.abs(a-b)<=2*tick;
const invalidBody=(l:Link,b:Bar)=>l.high?bodyHi(b)>Math.max(l.p,l.q)+2*tick:bodyLo(b)<Math.min(l.p,l.q)-2*tick;

/** SMT、R/EQH·L、× Sweep 连线、Macro 框、M5 CISD 的显示开关只在 render.ts 生效：这里始终完整计算，信号不随画面开关变化。
 * 流式回放：只读 [0,i]；右侧枢轴确认后才能产生事件，锚点不等于可交易的确认时间。 */
export function compute({bars:input,ticker,tf,peers,settings:s=defaults,missing=[]}:Request){
  const bars=input.slice(-s.calcBars), n=bars.length;
  if(!n||!(tf>0))return null;
  const maps=Object.entries(peers).map(([key,list])=>[key,new Map(list.map(b=>[b.time,b]))] as const);
  const active=new Set<string>(), firstPeer=maps[0]?.[0];
  const tracks:Record<number,Tracker>={};
  const periods=[2,3,5,15,60,240,1440,10080];for(const m of periods)tracks[m]=new Tracker(m);
  const waves=[new Wave(tf,tf===1?1:tf<=3?2:tf===5?4:5),...periods.slice(0,6).map((v,j)=>new Wave(v,j+2))];
  // 仅供共振评分：被显示开关隐藏的 CISD 周期与 FVG。原版的显示开关只管画不画，不影响评分；
  // 单独成列，避免改动绘图 / 合并 / Auto RR 的既有计算。
  const quietWaves=waves.map(w=>new Wave(w.tf,w.rank));let quietZones:Zone[]=[];
  const fast=new Wilder(14),slow=new Wilder(120),imp:number[]=[];
  const slots=[new Quarter(),new Quarter()],sync=new Sync();
  let zones:Zone[]=[],pools:Level[]=[],sweeps:Link[]=[],eq:Link[]=[],smts:Link[]=[],ssmt:Link[]=[],cisds:Cisd[]=[],badges:Badge[]=[],dual:Badge[]=[];
  const pivots:Pivot[]=[],boxes:Box[]=[],sessions:SessionBox[]=[],opens:Record<string,Level>={};
  const events:{time:number;text:string}[]=[];
  const sessionAcc:Record<string,Frame>={},sessionActive:Record<string,SessionBox>={};
  let dualPools:DualPool[]=[], dualText='待命', rr:RR|undefined,fire=-999, firstDone=false,prevClose=NaN,rthClose=NaN;
  let a=0,a5=0,a15=0,a60=0,a240=0,span=0,bias=0,score=0,q2=false,qtBull=false,qtBear=false,above=0,below=0;
  let dayBar:Frame|undefined,weekBar:Frame|undefined,monday:Frame|undefined,prevDay:Frame|undefined;
  let peerDir=0,peerBo=NaN,peerSo=NaN,seenBuy=false,seenSell=false;
  let eqH=NaN,eqL=NaN,firstPin:Badge|undefined;
  const recent:Record<string,number>={};
  const stamp=(key:string,i:number)=>{recent[key]=i;};
  const hit=(key:string,i:number,limit:number)=>i-(recent[key]??-9999)<=limit;
  const qs=bars.map(b=>clock(b.time,s.tzMode));
  const peerHistory:Peer[]=[];
  const addPool=(p:Level)=>keep(pools,p,p.kind==='pivot'?360:220);
  function pair(b:Frame,kind:Level['kind'],prefix:string,sub:string,r:number){
    for(const high of [true,false])addPool({i:high?b.hi:b.lo,high,price:b[sideKey(high)],kind,text:kind==='session'?(high?'BSL':'SSL'):prefix+(high?'H':'L'),sub,rank:r});
  }
  function pushZone(z?:Zone,quiet=false){
    const list=quiet?quietZones:zones;
    if(!z||z.top<=z.bottom||list.slice(-18).some(o=>o.name===z.name&&o.kind===z.kind&&same(o.top,z.top)&&same(o.bottom,z.bottom)))return;
    keep(list,z,220);
  }
  function sweep(i:number,origin:number,p:number,high:boolean,r:number,name:string,major:boolean){
    const b=bars[i],k=high?'H':'L'; stamp('raid'+k,i); if(major)stamp('major'+k,i);
    if(i-origin<=3 || (high?b.low>p:b.high<p))return;
    const item={a:origin,b:i,p,q:p,high,rank:r,name,extreme:b[sideKey(high)]};
    const near=sweeps.slice(-10).reverse().find(l=>l.high===high&&i-l.b<=6);
    if(!near)keep(sweeps,item,60);else if(r>near.rank)Object.assign(near,item);else near.extreme=high?Math.max(near.extreme!,b.high):Math.min(near.extreme!,b.low);
  }
  function pivot(pc:Pivot,i:number){
    if(pc.i<=0||pivots.slice(-32).some(p=>p.high===pc.high&&p.rank===pc.rank&&Math.abs(p.i-pc.i)<=2))return;
    const high=pc.high,d=high?1:-1,after=bars.slice(pc.i+1,i+1);
    pc.swept=after.some(b=>(b[sideKey(high)]-pc.price)*d>tick*2);
    const broken=after.some(b=>((high?bodyHi(b):bodyLo(b))-pc.price)*d>tick*2);
    let linked=false,spokes=0,prior=-999;
    const max=pc.rank>=400?2800:pc.rank>=200?1600:pc.rank>=100?720:420;
    const prom=pc.rank>=100||bars.slice(Math.max(i-11,0),i+1).some(b=>(pc.price-(high?b.low:b.high))*d>=a*1.05);
    if(!broken)for(let k=pivots.length-1;k>=0;k--){
      const p=pivots[k],len=pc.i-p.i;
      if(high!==p.high||len<(pc.rank>=300?5:4)||len>max)continue;
      const diff=Math.abs(pc.price-p.price),r=Math.max(pc.rank,p.rank),width=Math.max(pc.atr,a*1.5);
      const l={a:p.i,b:pc.i,p:p.price,q:pc.price,high,rank:r,name:''};
      const eqTf=pc.rank>=p.rank?pc.tf:p.tf;
      if(!linked&&Math.abs(p.rank-pc.rank)<=100&&diff<=width*s.reqTolAtr&&clean(bars,l,width*.16)){
        linked=true;const mid=(p.price+pc.price)/2;if(high)eqH=mid;else eqL=mid;
        keep(eq,{...l,tf:eqTf,name:`${diff<=width*s.reqTolAtr*.38?'':'R'}EQ${high?'H':'L'} [${tag(eqTf)}]`},140);
      }
      if(p.rank!==pc.rank||!prom)continue;
      const beyond=(pc.price-p.price)*d>=-2*tick;
      if(len>(beyond?max:r>=200?600:r>=100?140:50)||prior>=0&&prior-p.i<Math.max(18,len*.35)||spokes>=(beyond&&r>=100?2:1)||diff>pc.atr*(beyond?1.65:.65))continue;
      const name=divergence(high,p.price,pc.price,p.peers,pc.peers);
      if(name&&clean(bars,l,tick*2)){spokes++;prior=p.i;stamp('smt'+(high?'H':'L'),i);keep(smts,{...l,name:name+'·'+tag(pc.tf)},120);}
      if(linked&&spokes>=2)break;
    }
    keep(pivots,pc,340);
  }
  for(let i=0;i<n;i++){
    const b=bars[i],prev=bars[i-1],q=qs[i],old=qs[i-1],m=q.minute;
    const newDay=!old||old.day!==q.day,newWeek=!old||old.week!==q.week;
    const ps:Peer={};for(const [name,map] of maps){const peer=map.get(b.time);if(peer){ps[name]=peer;active.add(name);}}
    peerHistory.push(ps);const p=ps[firstPeer];
    fast.add(b);slow.add(b);a=fast.count<14?20*tick:Math.max(tick,fast.value);
    keep(imp,a,28);
    const window=bars.slice(Math.max(0,i-(tf<=1?259:tf<=5?899:499)),i+1);
    let vh=-Infinity,vl=Infinity;for(const w of window){vh=Math.max(vh,w.high);vl=Math.min(vl,w.low);}span=Math.max(vh-vl,a*12);
    const closed:Record<number,Frame|undefined>={};
    for(const per of periods)if(per>=tf)closed[per]=tracks[per].push(b,i,q,ps,s.rGapRatio);
    const atr=(per:number,fallback:number)=>tracks[per].atr.count>=14?tracks[per].atr.value:fallback;
    a5=tf<=3?Math.max((slow.count>=120?slow.value:a)*2.1,a*1.9):a;
    a15=Math.max(atr(15,a5*1.8),a*2.2);a60=Math.max(atr(60,a15*1.9),a15*1.4);a240=Math.max(atr(240,a60*1.9),a60*1.4);
    const atrBy:Record<number,number>={5:a5,15:a15,60:a60,240:a240,1440:Math.max(atr(1440,a15*4.5),a15*2.5)};
    function mark(text:string,price=b.open){opens[text]={i,price,kind:'open',high:price>b.close,rank:0,text,sub:''};}
    if(newWeek){if(weekBar)pair(weekBar,'week','PW','Weekly',480);weekBar=frame(b,i);mark('Weekly Open');}else if(weekBar)accumulate(weekBar,b,i);
    if(newDay){
      if(dayBar){prevDay=dayBar;pair(dayBar,'day','PD',weekDays[old.dow],450);}
      if(monday){pair(monday,'week','Mon','IB',360);monday=undefined;}
      dayBar=frame(b,i);firstDone=false;firstPin=undefined;dualText='待命';dualPools=['盘前池','隔夜池','开盘IB'].map(name=>new DualPool(name));
      for(const key of Object.keys(opens))if(key!=='Weekly Open')delete opens[key];
      for(const key of Object.keys(sessionAcc))delete sessionAcc[key];
    }else if(dayBar)accumulate(dayBar,b,i);
    if(q.dow===2){if(!monday)monday=frame(b,i);else accumulate(monday,b,i);}
    if(m===0)mark('Midnight'); if(m===510)mark('08:30 Open'); if(m===570)mark('09:30 Open');
    const ses:[string,boolean,boolean,boolean,string][]=[['Asia',s.enableAsiaSess,m>=1200||m===0,s.asiaBoxMode.startsWith('叠加'),s.colAsiaSess],['London',s.enableLonSess,m>=120&&m<=300,s.lonBoxMode.startsWith('叠加'),s.colLonSess],['NY',s.enableNySess,m>=510&&m<=960,s.nyBoxMode.startsWith('叠加'),s.colNySess]];
    function range(key:string,name:string,color:string,session:boolean){
      if(!name){delete sessionActive[key];return;}
      const box=sessionActive[key];
      if(!box||box.name!==name||box.end!==i-1||newDay){const item={start:i,end:i,top:b.high,bottom:b.low,name,color,session};sessionActive[key]=item;keep(sessions,item,26);}
      else{box.end=i;box.top=Math.max(box.top,b.high);box.bottom=Math.min(box.bottom,b.low);}
    }
    for(const [name,en,inside,paint,color] of ses){
      const key=name==='NY'?'Pre-NY':name;
      if(en && (name==='NY'?m>=480&&m<570:inside)){
        if(!sessionAcc[key])sessionAcc[key]=frame(b,i);else accumulate(sessionAcc[key],b,i);
      }else if(sessionAcc[key]){pair(sessionAcc[key],'session','',key,150);delete sessionAcc[key];}
      if(tf<=15)range(name,en&&paint&&inside?name:'',color,true);
    }
    if(tf<=15)range('macro',macroAt(m,s),s.colMacroIn,false);
    pools=pools.filter(l=>{
      const v=l.price;if(i<=l.i+2||!(l.high?b.high>v+tick:b.low<v-tick))return true;
      if((l.high?b.close<v&&b.low<=v:b.close>v&&b.high>=v)&&(l.kind!=='pivot'||l.rank>=200))sweep(i,l.i,v,l.high,l.rank>=300||l.kind==='day'?4:3,l.text,l.rank>=200||l.sub==='London'||l.sub==='Pre-NY');
      return false;
    });
    sweeps=sweeps.filter(x=>i<=x.b||!(x.high?b.high>x.extreme!+2*tick:b.low<x.extreme!-2*tick));
    const mid=opens.Midnight?.price,o=opens['09:30 Open']?.price;
    const pos=o!=null?b.close>o&&b.close>(mid??o-1)?1:b.close<o&&b.close<(mid??o+1)?-1:0:mid!=null?b.close>mid?1:-1:0;
    const tr15=tracks[15],tr60=tracks[60];
    score=tr15.bias(b.close)+2*tr60.bias(b.close)+2*(tr15.order+tr60.order)+pos;bias=sign(score);
    if(tr15.cur)sync.step(i,b,tf,q,a15,closed[15],last(tr15.closed,2),tr15.cur,s);
    const pending:Pivot[]=[];
    for(const per of [1440,240,60,15,5,3,2]){
      const c=closed[per],list=tracks[per].closed;
      if(!c||list.length<3||per===tf&&per!==5||per<5&&!shortFvgEnabled(s,per))continue;
      const x=last(list,3),y=last(list,2),ar=atrBy[per]??atr(per,a);
      const z=fvg(x,c,ar*s.rGapRatio*(per===5?1.15:per===1440?.85:1),x.hi,i-1,per,q.day);
      if(z&&z.dir<0)z.start=x.lo;
      if(per>=15||shortFvgEnabled(s,per)||per===tf&&(s.showCurTfFvg||s.showLtfIfvg||s.showLtfDispFvg))pushZone(z);else if(per===5)pushZone(z,true);
      if(per<5||per===1440)continue;
      for(const high of [true,false]){
        const key=sideKey(high),d=high?1:-1;
        if((y[key]-x[key])*d<0||(y[key]-c[key])*d<0||y[key]===x[key]&&y[key]===c[key])continue;
        const pc={i:high?y.hi:y.lo,price:y[key],high,tf:per,rank:rank(per),peers:y.peers,atr:ar,swept:false};pending.push(pc);
        const amp=high?y.high-Math.min(x.low,c.low):Math.max(x.high,c.high)-y.low;
        if((per===240||per===60&&amp>=ar*.55||per===15&&amp>=ar*.65||per===5&&tf<=3&&amp>=ar*.9)&&(b[key]-pc.price)*d<=tick)
          addPool({...pc,text:high?'BSL':'SSL',sub:tag(per),kind:'pivot'});
      }
    }
    if(i>=6){
      for(const high of [true,false]){
        const k=sideKey(high),d=high?1:-1,j=i-2;
        if(bars.slice(i-6,i+1).every((w,z)=>(w[k]-bars[j][k])*d<=(z>4?-Number.EPSILON:0))){
          const peer:Peer={};for(const name of Object.keys(peerHistory[j])){
            const xs=peerHistory.slice(i-3,i).map(v=>v[name]).filter(Boolean);peer[name]={...xs[0],high:Math.max(...xs.map(x=>x.high)),low:Math.min(...xs.map(x=>x.low))};
          }
          pending.push({i:j,price:bars[j][k],high,tf,rank:50,peers:peer,atr:a5*.75,swept:false});
        }
        const left=tf<=1?16:tf<=5?10:6,right=tf<=1?5:tf<=5?4:3,h=i-right;
        if(tf<=15&&h>=left){
          const price=bars[h][k],win=bars.slice(h-left,i+1),opp=sideKey(!high);
          if(win.every((x,l)=>(x[k]-price)*d<=(l>left?-Number.EPSILON:0))&&win.slice(left).some(x=>(price-x[opp])*d>=a*1.35)&&win.some(x=>(price-x[opp])*d>=Math.max(a*2.2,Math.min(a15*.8,span*.08))))
            addPool({i:h,price,high,rank:260,kind:'pivot',text:high?'BSL':'SSL',sub:'Intraday'});
        }
      }
    }
    if(i>=2 && tf<=3 && (s.showCurTfFvg||s.showLtfDispFvg||s.showLtfIfvg||shortFvgEnabled(s,tf))){
      const r=Math.max(prev.high-prev.low,tick);if(Math.abs(prev.close-prev.open)>=.38*r&&r>=a*.78)pushZone(fvg(bars[i-2],b,a*.18,i-2,i,tf,q.day));
    }
    if(m>=960&&old?.minute<960)rthClose=prev.close;
    if(i&&s.showPriceGaps){
      const min=Math.max(tick*2,a*s.minGapAtrIn), ref=newDay?prevClose:m===570?rthClose:NaN;
      if(Math.abs(b.open-ref)>=Math.max(min,a*(newWeek?.2:newDay?.18:.35)))pushZone(zone(Math.max(ref,b.open),Math.min(ref,b.open),b.open>=ref?1:-1,i,i,tf,q.day,'gap',newWeek?'NWOG 周跳空':newDay?'NDOG 日跳空':'09:30 RTH跳空'));
      else if(!s.gapModeIn.startsWith('仅')&&!q.pause&&!old.pause){
        const up=b.low-prev.high>=min;
        if(up||prev.low-b.high>=min)pushZone(zone(up?b.low:prev.low,up?prev.high:b.high,up?1:-1,i-1,i,tf,q.day,'gap',tag(tf)+(up?' 跳空▲':' 跳空▼')));
        else if(s.gapModeIn.startsWith('含VI')){
          const bull=b.close>b.open&&prev.close>prev.open&&bodyLo(b)-bodyHi(prev)>=min*1.25;
          if(bull||b.close<b.open&&prev.close<prev.open&&bodyLo(prev)-bodyHi(b)>=min*1.25)pushZone(zone(bull?bodyLo(b):bodyLo(prev),bull?bodyHi(prev):bodyHi(b),bull?1:-1,i-1,i,tf,q.day,'gap',tag(tf)+' VI跳空'));
        }
      }
    }
    if(!q.pause)prevClose=b.close;
    const at930=opens['09:30 Open']?.i,offset=s.first930Rule.startsWith('含')?1:2;
    if(!firstDone&&tf<=5&&i>=2&&at930!=null&&i>=at930+offset&&m<=615){
      const first=fvg(bars[i-2],b,Math.max(2*tick,a*.10),Math.max(at930,i-2),i,tf,q.day,true);
      if(first){firstDone=true;pushZone(first,!s.showFirst930);}
    }
    let firstDir=0,inv=0,quietFirst=0;
    const touch=(z:Zone)=>{if(ceTouched(z,b,i,q.day))stamp(z.dir>0?'confCeL':'confCeH',i);};
    quietZones=quietZones.filter(z=>{
      touch(z);
      const action=updateZone(z,b,i,q.day,z.kind==='first'?{...s,showFirst930:true}:s,tf,a,a15,prev?.close,!!closed[5],!!closed[15]);
      if(action==='invert'&&z.kind==='first')quietFirst=-z.dir;
      return action!=='remove'&&action!=='invert';
    });
    zones=zones.filter(z=>{
      touch(z);
      const action=updateZone(z,b,i,q.day,s,tf,a,a15,prev?.close,!!closed[5],!!closed[15]);
      if(action==='remove'){if(z.kind==='first')firstPin=undefined;return false;}
      if(action==='ce')stamp(z.dir>0?'ceL':'ceH',i);
      if(action==='invert'){
        if(z.kind==='first'){
          firstDir=-z.dir;const price=firstDir>0?b.low:b.high;
          firstPin={i,p:price,dir:firstDir,kind:4,text:'⚡09:30 1st iFVG'+(firstDir>0?'▲':'▼'),tip:'09:30 1st iFVG',invalid:price,score:0};
        }else inv=-z.dir;
      }
      return true;
    });
    let boxDir=0,boxStop=NaN,doneLow=-99,doneHigh=-99;
    for(const box of boxes){
      const dir=advanceBox(box,b,i,prev?.close,a);
      if(dir){boxDir=dir;boxStop=box.dir===0?box.extreme:Math.abs(box.dir)===2?(dir>0?box.trapLo:box.trapHi)![1]:box.poc;}
      if(box.dir){if(box.htf)doneHigh=Math.max(doneHigh,box.end);else doneLow=Math.max(doneLow,box.end);}
    }
    if(s.showMtfRange&&tf<=60&&!q.pause&&i>35&&!boxes.some(x=>!x.htf&&!x.dir))for(const count of [30,24,18,14,10]){
      const start=i-count+1;
      if(i<count+10||start<doneLow+6||at930!=null&&(tf<=3&&start>=at930&&start<at930+11||tf<=5&&start<at930-2&&i>=at930+2))continue;
      const scale=Math.min(Math.max(...imp),span*.085);
      const c=balance(bars.slice(start,i+1),start,i,a,scale,span,tf,q.day);
      if(c){keep(boxes,c,36);break;}
    }
    if(s.showHtfRange&&tf<=15&&!q.pause&&(closed[5]||closed[15]||closed[60])&&!boxes.some(x=>x.htf&&!x.dir)){
      htf:for(const per of tf<=1?[15,5]:tf<=5?[60,15]:[240,60])for(const count of [10,8,6]){
        const x=tracks[per].closed.slice(-count);if(x.length<count||x[0].start<doneHigh+4)continue;
        const c=balance(x,x[0].start,i,atrBy[per],a,span,per,q.day,true);
        if(c&&Math.abs(b.close-c.poc)<=.65*(c.top-c.bottom)){keep(boxes,c,36);break htf;}
      }
    }
    const new90=newDay||q.daily!==old.daily||q.m90!==old.m90,newMicro=new90||q.micro!==old.micro;
    if(newDay||old.daily!==q.daily)delete opens.TSO;
    if(new90){delete opens.T90mO;if(q.m90===2)mark('TSO');}
    if(newMicro&&q.micro===2)mark('T90mO');
    const refs=[q.daily>=2?mid:NaN,opens.TSO?.price,opens.T90mO?.price];above=refs.filter(x=>b.close>x).length;below=refs.filter(x=>b.close<x).length;
    slots[0].step(`${q.daily}-${q.m90}`,b,i,ps,newDay);slots[1].step(q.code,b,i,ps,newDay);
    qtBear=qtBull=false;
    if(s.enableQtSsmt&&tf<=15)for(const high of [true,false]){
      const l=slots[0].link(high,q.day,90),u=tf<=5?slots[1].link(high,q.day,22):undefined,link=l||u;
      if(!link||!(l&&u||(high?above:below)>=2))continue;
      if(high)qtBear=true;else qtBull=true;stamp(high?'qtH':'qtL',i);
      if(link.b>link.a&&Math.abs(link.q-link.p)<=1.45*a15){const x=ssmt.find(c=>c.key===link.key);if(x)Object.assign(x,link);else keep(ssmt,link,30);}
    }
    ssmt=ssmt.filter(l=>i<=l.b||!invalidBody(l,b));
    for(const x of pivots){
      const high=x.high,d=high?1:-1;
      if(x.swept||i<=x.i+3||(b[sideKey(high)]-x.price)*d<=tick)continue;
      x.swept=true;
      if((b.close-x.price)*d<0&&(x.rank>=(tf<5?100:200)||tf<=1&&i-x.i>=12))sweep(i,x.i,x.price,high,x.rank>=300?3:1,tag(x.tf),true);
    }
    eq=eq.filter(l=>{
      if(i<=l.b+1)return true;
      const p=l.high?Math.max(l.p,l.q):Math.min(l.p,l.q);
      if(l.high?b.high>p+tick*2&&b.close<p:b.low<p-tick*2&&b.close>p){sweep(i,l.b,p,l.high,l.rank>=200?2:1,l.name,false);return false;}
      return !invalidBody(l,b);
    });
    smts=smts.filter(l=>i<=l.b||!invalidBody(l,b));
    for(const pc of pending)pivot(pc,i);
    if(p){
      if(!Number.isFinite(peerBo))peerBo=peerSo=p.open;
      if(!seenBuy&&p.close<peerBo&&p.close<p.open){seenBuy=true;stamp('peerH',i);}
      if(!seenSell&&p.close>peerSo&&p.close>p.open){seenSell=true;stamp('peerL',i);}
      const d=Math.abs(p.close-p.open)<=.16*Math.max(tick,p.high-p.low)?peerDir:Math.sign(p.close-p.open);
      if(d&&d!==peerDir){if(d>0){peerBo=p.open;seenBuy=false;}else{peerSo=p.open;seenSell=false;}peerDir=d;}
    }
    let wave=0,best=-1;
    const enabled=[true,tf<2,tf<3,tf<5,tf<15,tf<60,tf>=5&&tf<240];
    for(let j=0;j<waves.length;j++){
      const w=waves[j],bar=j?closed[w.tf]:frame(b,i); if(!enabled[j]||!bar)continue;
      const swing=[a*1.15,a*1.35,a*1.55,a5*.85,a15*.78,a60*.72,a240*.68][j]*s.cisdMinSwingR;
      if(w.tf!==5&&!cisdEnabled(s,w.tf,tf)){const x=quietWaves[j].step(bar,swing);if(x&&w.rank>=3)stamp(x.dir>0?'confCsL':'confCsH',i);continue;}
      const sig=w.step(bar,swing);
      if(!sig)continue;
      const tol=Math.max(tick*8,a*.42),pad=w.rank>=4?Math.round([0,0,0,0,5,15,60,240][w.rank]/tf):5;
      const sameWave=cisds.filter(x=>!x.invalid&&x.dir===sig.dir&&(Math.abs(x.extAt-sig.extAt)<=Math.max(4,Math.round(8/tf))&&Math.abs(x.ex-sig.ex)<=tol||Math.abs(x.price-sig.price)<=tol*1.2&&Math.abs(x.start-sig.start)<=Math.max(3,pad)));
      const highest=[...sameWave,sig].sort((x,y)=>y.rank-x.rank)[0];
      highest.chain=[...new Set([...sameWave,sig].flatMap(x=>x.chain))];
      cisds=cisds.filter(x=>!sameWave.includes(x));keep(cisds,highest,160);
      if(w.rank>=3){stamp(sig.dir>0?'csL':'csH',i);stamp(sig.dir>0?'confCsL':'confCsH',i);}
      if(j<=3&&w.rank>=best){best=w.rank;wave=sig.dir;}
    }
    const seen=new Set<string>();
    for(let j=cisds.length-1;j>=0;j--){
      const c=cisds[j];advanceCisd(c,b,i,a);if(c.invalid)continue;
      const key=`${c.dir}:${c.rank}`;
      if(seen.has(key)&&!c.done){c.done=true;c.end=Math.min(i,Math.max(c.at+(c.rank>=5?16:10),c.start+6));}
      seen.add(key);
    }
    if(!s.showInvalidCs)cisds=cisds.filter(c=>!c.invalid);
    let dualDir=0;
    if(s.enableDualSweep&&p&&tf<=15){
      const [pre,on,ib]=dualPools;
      if(m>=1080||m<570){on.add(b,p,i);if(m>=480&&m<570)pre.add(b,p,i);}else if(m<585)ib.add(b,p,i);
      const limit=s.dualSwScope.startsWith('开盘')?690:s.dualSwScope.startsWith('美盘')?960:1019;
      if(m>=570&&m<=limit)for(const dp of dualPools){
        if(dp===ib&&m<585||dp===on&&pre.main&&on.main&&Math.abs(pre.main.high-on.main.high)<=a*.5&&Math.abs(pre.main.low-on.main.low)<=a*.5)continue;
        for(const x of dp.check(b,p,i,a,tf,wave,ticker,firstPeer)){
          dualDir=x.dir;dualText=x.tip;
          if(!dual.some(prev=>prev.dir===x.dir&&prev.kind===x.kind&&Math.abs(x.i-prev.i)<=12))keep(dual,x,24);     // 同向同类 12 根内去重：扫全表而非只看末尾
        }
      }
    }
    dual=dual.filter(x=>i<=x.i+1||(x.kind===1?(b.close-x.invalid)*x.dir>=0:x.dir===1?b.low>=x.p-2*tick:b.high<=x.p+2*tick));
    for(const d of [-1,1]){
      const side=d===1?'L':'H',major=hit('major'+side,i,6),smt=hit('smt'+side,i,8),qt=hit('qt'+side,i,8),f9=firstDir===d||quietFirst===d;
      if(i>20)confluence(badges,s,d,{sweep:major,smt,ssmt:qt,sync:confSync(m,tf),fvg:hit('confCe'+side,i,6)||f9,cisd:hit('confCs'+side,i,3)||f9},i,bars);
    }
    for(const x of badges)if(i>x.i+1&&(x.dir===1?b.low<x.p-2*tick:b.high>x.p+2*tick))x.dead=true;
    if(rr&&!advanceRR(rr,b,i,q.pause,s.rrMaxHoldBars))rr=undefined;
    const dir=dualDir||wave||firstDir||boxDir||inv,up=dir>0,side=up?'L':'H',lunch=m>705&&m<795;
    const extreme=(count:number,d:number)=>{let x=d>0?Infinity:-Infinity;for(let j=Math.max(0,i-count+1);j<=i;j++)x=d>0?Math.min(x,bars[j].low):Math.max(x,bars[j].high);return x;};
    q2=!!sync.dir&&i-sync.end>=2&&i-sync.end<=Math.max(2,Math.round(25/tf))&&(sync.qTier===2||sync.strong)&&(b.close-sync.qOpen)*sync.dir>0&&(extreme(12,sync.dir)-sync.qOpen)*sync.dir<=0;
    if(s.enableAutoRr&&rrWindow(q,s)&&dir&&!rr&&i-fire>=(tf<=1?18:4)&&sync.lock!==dir){
      const align=dir===bias,body=Math.abs(b.close-b.open)/Math.max(tick,b.high-b.low),cs=hit('cs'+side,i,5),smt=hit('smt'+side,i,16)||hit('qt'+side,i,10);
      const mtf=cs||[waves[2],waves[3]].some(w=>(b.close-(w.sides[up?1:0]?.o??NaN))*dir>0);
      const x=tr15.closed.slice(-16),mid15=x.length?(Math.max(...x.map(y=>y.high))+Math.min(...x.map(y=>y.low)))/2:(b.high+b.low)/2;
      const isQ=(!lunch||sync.qTier===2)&&q2&&sync.dir===dir&&align&&mtf&&body>=.4;
      const trend=!lunch&&align&&(!Number.isFinite(tr15.ema)||Math.abs(b.close-tr15.ema)<=1.28*a15)&&!hit(up?'majorH':'majorL',i,25)&&mtf&&(b.close-mid15)*dir<=.08*a15&&(hit('ce'+side,i,10)||hit('raid'+side,i,8))&&cs&&body>=.4;
      const brk=!lunch&&boxDir===dir&&align,first=firstDir===dir&&(align||smt),rev=hit('major'+side,i,16)&&smt&&cs&&body>=.38;
      if((s.rrGateMode==='宽松全信号'||dualDir||isQ||trend||brk||first||rev)&&(!p||dualDir||hit('peer'+side,i,8)||(p.close-p.open)*dir>=0)){
        const range=boxes.find(c=>!c.htf&&!c.dir);
        const name=dualDir?'双指双扫/单扫':isQ?(sync.qTier===2?'4H同开回踩O':'1H同开回踩O'):first?'09:30 1st iFVG':brk?'箱体突破/诱反':rev?'Sweep+SMT反转':'HTF顺势回踩';
        const targets:[string,number][]=[[up?'箱体上沿':'箱体下沿',range?(up?range.top:range.bottom):NaN],[up?'R/EQH':'R/EQL',up?eqH:eqL],[up?'15mH':'15mL',up?sync.relHi:sync.relLo],[up?'HOD':'LOD',dayBar?.[sideKey(up)]??NaN],['09:30 Open',o],['Midnight',mid],[up?'PDH':'PDL',prevDay?.[sideKey(up)]??NaN]];
        rr=makeRR(b,i,dir,isQ?sync.pin:brk&&Number.isFinite(boxStop)?boxStop:extreme(5,dir),a,a5,a15,a60,tf,s,targets,name,isQ?sync.target:NaN);
        if(rr){fire=i;events.push({time:b.time,text:`Auto RR ${up?'多头':'空头'} · ${name}`});}
      }
    }
    if(dualDir)events.push({time:b.time,text:dualText});
    if(firstDir)events.push({time:b.time,text:'09:30 1st iFVG 反转'});
    if(q2&&sync.dir===dir)events.push({time:b.time,text:'Q2 同开价回踩'});
    if(dir<0?hit('qtH',i,8)&&above>=2:dir>0&&hit('qtL',i,8)&&below>=2)events.push({time:b.time,text:'SSMT + True Opens'});
  }
  badges=badges.filter(x=>!x.dead);
  const q=last(qs),b=last(bars),levels:Level[]=[];
  if(s.showPdrSess&&dayBar&&tf<=15)for(const high of [true,false]){
    const j=high?dayBar.hi:dayBar.lo,p=dayBar[sideKey(high)];
    if(n-1-j>=(tf<=1?8:3)&&Math.abs(b.close-p)>=a*1.4)levels.push({i:j,price:p,high,rank:0,kind:'intraday',text:high?'HOD':'LOD',sub:'Intraday'});
  }
  if(s.showHtfOpenRay&&tracks[240].cur&&tf<=15)mark4h(tracks[240].cur);
  function mark4h(x:Frame){opens['4H Open']={price:x.open,i:x.start,kind:'open',high:x.open>b.close,rank:400,text:'4H Open',sub:''};}
  for(const x of Object.values(opens)){
    if(x.text==='Weekly Open'?s.showIntraWeek&&!s.cleanMode:x.text==='4H Open'?s.showHtfOpenRay:x.text.startsWith('T')?s.showTrueOpens:tf<=15&&s.showKeyOpens&&s.openSetMode.includes(x.text.split(' ')[0]))levels.push(x);
  }
  const distinct=Math.max(tick*8,span*.004),spacing=Math.max(a*1.4,span*.025);
  for(const x of pools.sort((a,b)=>b.rank-a.rank||b.i-a.i)){
    if(x.high?x.price<=b.high:x.price>=b.low)continue;
    if(x.kind==='week'?!s.showIntraWeek||!s.showSwingLiq:x.kind==='day'||x.rank>=300?!s.showSwingLiq:!s.showPdrSess)continue;
    if(levels.some(v=>v.kind!=='open'&&Math.abs(v.price-x.price)<(x.kind==='pivot'&&v.kind==='pivot'?spacing:distinct)))continue;
    levels.push(x);if(levels.length>=72)break;
  }
  if(firstPin&&(firstPin.dir>0?b.close>=firstPin.p:b.close<=firstPin.p))badges.push(firstPin);
  const hud=[['HTF偏置',`${bias===1?'▲ 多头':bias===-1?'▼ 空头':'◆ 震荡'} (${score>0?'+':''}${score})`],['执行窗',sync.lock?'Q4禁追锁':q2?'★ Q2回踩O':q.minute>705&&q.minute<795?'午间休整':rrWindow(q,s)?'核心窗':'观望'],['双指扫池',dualText],['QT序列提示',`${q.code}${q.highlight?' ⚡':''} ${['','积累禁追','操纵防假破','主推顺势','止盈防变盘'][q.micro]}${qtBear?' ▼SSMT':qtBull?' ▲SSMT':''}`],['Auto RR',rr?`${rr.dir>0?'▲':'▼'} ${rr.name}${rr.hit?' TP1✓ 保本':''}`:'待命 · 保守TP1/TP2']];
  const unavailable=[...new Set([...missing,...maps.map(([k])=>k).filter(k=>!active.has(k))])];
  return {bars,tf,ticker,qs,settings:s,atr:a,levels,eq,smts,ssmt:ssmt.filter(l=>n-l.a<=241&&l.b>=l.a+4&&Math.abs(l.p-l.q)<=a15*.95&&clean(bars,l,a*.14,false)),sweeps,dual,badges,cisds,boxes,sessions,rr,hud,events,
    zones:fuseZones(zones,s,tf,slow.value,a5,a15,a60,q.day),po3:periods.filter(m=>m>=5&&tracks[m].cur).map(m=>({m,rows:[...tracks[m].closed,tracks[m].cur!]})),peers:[...active],missing:unavailable};
}
export type Scene=NonNullable<ReturnType<typeof compute>>;

/** Only session ranges, opening references and current PO3 may use forming OHLC. */
export function liveScene(preview: Scene | null, confirmed: Scene | null): Scene | null {
  if (!preview || !confirmed) return confirmed;
  return {
    ...confirmed,
    bars: preview.bars,
    qs: preview.qs,
    sessions: preview.sessions,
    po3: preview.po3,
    levels: [...confirmed.levels.filter(l => l.kind !== 'open'), ...preview.levels.filter(l => l.kind === 'open')],
  };
}
