// MPL-2.0 · ICT-AIO v21.2 © ICT_ES_NQ_Quant_Research_Lab
import type { RendererLayerArgs } from '@luxalgo/vela/plugin';
import type { Scene } from './engine';
import { advanceQt, clock, tag, type Clock } from './time';
import type { Link } from './signals';
import { cisdEnabled } from './structures';
import type { Settings } from './inputs';
import { timeToLogical } from '../indicators';
import { foreignLabels } from '../labelRegistry';
import { placeOutside, type Rect } from './avoid';
import { HALO_STYLES, drawHalo, drawHaloAnchor, haloFont, haloSize, type HaloKind } from './halo';
export interface Payload { scene:Scene; times:number[]; key?:string }
const size=(font:string)=>font==='极简微字'?9:font==='小'?11:font==='大'?16:13;
const dash=(st:string)=>st==='····'?[1.5,3]:st==='- - -'?[5,4]:[];
const price=(x:number)=>x.toFixed(2);
const ink='#E2E8F0',muted='#94A3B8';
const act=['','Q1 积累 · 定锚观察禁追','Q2 操纵 · 防假破，等 SSMT + CISD','Q3 主推 · 回踩 T90mO / FVG','Q4 延续或变盘 · 分批止盈，防衰竭'];
const shades=['','#687586','#B74B59','#237F68','#285DAB','#475569'];
const qtRows=({settings:s,tf}:Scene)=>[0,1,2,...(s.showQtMicro?[3]:[]),...(tf<=5&&s.showQtNano?[4]:[])];
export function ribbon(scene:Scene){
  const {qs,settings:s,tf}=scene,n=qs.length;
  const count=s.qtHistMode.startsWith('仅')?0:s.qtHistMode.includes('2')?2:1;
  let start=n-1,transitions=0;
  for(;start>0&&n-start<1120;start--){if(qs[start].daily!==qs[start-1].daily||qs[start].day!==qs[start-1].day){if(++transitions>count)break;}}
  const end=n-1+Math.min(480,Math.max(8,Math.round(s.qtFwdHours*60/tf)));
  const slots=qs.slice(start);let time=scene.bars[n-1].time;
  for(let i=n;i<=end;i++){time=advanceQt(time,tf,s.tzMode);slots.push(clock(time,s.tzMode));}
  const result:{row:number;left:number;right:number;idx:number;txt:string;tip:string;hot:boolean;future:boolean}[]=[];
  const keys=(q:Clock)=>[q.weekly,q.daily,q.m90,q.micro,q.nano];
  for(const row of qtRows(scene)){
    let from=0;
    for(let j=1;j<=slots.length;j++){
      const q=slots[from],idx=keys(q)[row];
      if(j<slots.length&&start+j!==n&&keys(slots[j]).slice(0,row+1).every((x,z)=>x===keys(q)[z]))continue;
      const code=row===2?[q.weekly,q.daily,q.m90]:[q.daily,q.m90,q.micro];
      const sum=code[0]+code[1]+code[2], hot=sum%3===0&&s.qt369Mode!=='仅显示序列号'&&row>=2&&row<=3;
      const text=row===0?`W-Q${idx} ${['','积累','操纵','主推','延续','收敛'][idx]}`:row===1?`D${idx} ${['','亚盘','欧盘','美早盘','美午后'][idx]}`:row===4?`N${idx}`:code.join('-')+(hot?` (${sum>9?sum-9:sum})`:'');
      const future=from+start>=n;
      const tip=`${['Weekly','Daily','90m','Micro 22.5m','Nano 5.625m'][row]} · ${future?'时钟推演':'历史'} ${text}${hot?' · 3-6-9':''} · ${act[idx]??'周五收敛'}`;
      result.push({row,left:start+from,right:start+j,idx,txt:text,tip,hot,future});from=j;
    }
  }
  return result;
}
/** 纯画面过滤：引擎照常算全，关掉的项只是不画。 */
const highLink=(l:Link,tf:number)=>l.rank>=200||tf<=1&&l.rank>=100;
export function visible(r:Scene,s:Settings=r.settings){
  return {
    sessions:r.sessions.filter(m=>m.session||s.showMacroBoxes),
    cisds:r.cisds.filter(c=>cisdEnabled(s,c.tf,r.tf)),
    eq:r.eq.filter(l=>l.tf===5?s.showM5EqHl:l.rank>=200?s.showEqHl:s.showLtfEqHl),
    smts:r.smts.filter(l=>highLink(l,r.tf)?s.showHtfSmt:s.showLtfSmt),
    sweeps:s.showSweepLines?r.sweeps:[],
  };
}
const ribbons=new WeakMap<Scene,ReturnType<typeof ribbon>>();
export function draw(g:CanvasRenderingContext2D,a:RendererLayerArgs,data?:Payload){
  if(!data||!a.bars.length)return;
  const {scene:r,times}=data,{bars,tf,settings:s}=r,n=bars.length-1,b=bars[n],q=r.qs[n];
  const shown=visible(r);
  const W=a.coords.width,T=a.bounds.top,H=a.bounds.height,B=T+H;
  if(W<50||H<60)return;
  const pitch=a.coords.logicalToX(1)-a.coords.logicalToX(0);
  const X=(i:number)=>a.coords.logicalToX(timeToLogical(timesView,times[Math.min(n,Math.max(0,Math.round(i)))],tf*60000)+Math.max(0,i-n));
  const Y=(p:number)=>a.coords.priceToY(p,a.scale,a.bounds);
  const timesView=a.bars.map(v=>v.time),endX=X(n+s.rightPad),floor=s.cleanMode?n-(tf<=1?1440:2000):0;
  const bold=(v:string)=>s.boldModeIn==='全局加粗'||v==='加粗';
  const font=(sz:string,wt:string)=>`${bold(wt)?700:400} ${size(sz)}px "Microsoft YaHei", sans-serif`;
  let lines=0,labels=0,boxes=0,tip='';
  const painted:Rect[]=[],rangeRects:[number,number,number,number][]=[];   // 已画文字包围盒 / 可见横盘箱体，供共振标签避让
  const hover=(x:number,y:number,w:number,h:number)=>a.cursor&&a.cursor.x>=x&&a.cursor.x<=x+w&&a.cursor.y>=y&&a.cursor.y<=y+h;
  const line=(x:number,y:number,u:number,v:number,c:string,st='───',width=1)=>{
    if(lines>=496||u<0||x>W||!Number.isFinite(x+y+u+v))return false;
    g.strokeStyle=c;g.lineWidth=width;g.setLineDash(dash(st));g.beginPath();g.moveTo(x,y);g.lineTo(u,v);g.stroke();lines++;return true;
  };
  const rect=(x:number,y:number,u:number,v:number,c:string,opacity:number,st:string,width:number)=>{
    if(boxes>=496||u<=0||x>=W||v<T||y>B||!Number.isFinite(x+y+u+v))return false;
    g.fillStyle=c;g.globalAlpha=opacity;g.fillRect(x,y,u-x,v-y);g.globalAlpha=1;
    if(width>0){g.strokeStyle=c;g.lineWidth=width;g.setLineDash(dash(st));g.strokeRect(x,y,u-x,v-y);}boxes++;return true;
  };
  function text(x:number,y:number,txt:string,c:string,sz='小',wt='标准',align:CanvasTextAlign='left',back=true){
    if(!txt||labels>=496||y<T||y>B||x<0||x>W)return;
    g.font=font(sz,wt);g.textBaseline='middle';g.textAlign=align;
    const w=g.measureText(txt).width,h=size(sz)+3;
    if(back){g.fillStyle='rgba(8,11,16,.83)';g.fillRect(x-(align==='center'?w/2:align==='right'?w:0)-2,y-h/2,w+4,h);}
    painted.push({x:x-(align==='center'?w/2:align==='right'?w:0)-2,y:y-h/2,w:w+4,h});
    g.fillStyle=c;g.fillText(txt,x,y);labels++;
  }
  const claims:{x:number;y:number;w:number;h:number}[]=[];
  const pins:{i:number;p:number;dir:1|-1;text:string;tip:string}[]=[];   // 突破 / 诱导：收集后在 drawConfluence 里以紧凑 Halo 绘制
  function label(x:number,y:number,txt:string,c:string,sz:string,wt:string,dir=0,tooltip=''){
    if(x<0||y<T-12||y>B+12||!txt)return;
    g.font=font(sz,wt); const w=g.measureText(txt).width,h=size(sz)+4;
    const pos=Math.min(W-w-4,Math.max(4,dir?x-w/2:x+4));
    for(let lane=0;lane<10;lane++){
      const yy=y+(dir?dir*(lane+1):Math.ceil(lane/2)*(lane%2?1:-1))*h;
      if(yy<T+h/2||yy>B-h/2||claims.some(l=>pos<l.x+l.w+4&&pos+w+4>l.x&&Math.abs(yy-l.y)<(h+l.h)/2))continue;
      claims.push({x:pos,y:yy,w,h});text(pos,yy,txt,c,sz,wt);if(tooltip&&hover(pos,yy-h/2,w,h))tip=tooltip;break;
    }
  }
  function annotate(pos:string,x:number,u:number,y:number,v:number,txt:string,c:string,sz:string,wt:string){
    if(pos.includes('隐藏')||pos.includes('仅显'))return;
    if(pos.startsWith('框内')){text(pos.includes('左')?x+3:Math.min(W,u)-3,pos.includes('左')?y+9:(y+v)/2,txt,c,sz,wt,pos.includes('左')?'left':'right');return;}
    if(pos.includes('右侧')||pos.includes('走廊'))label(pos.includes('走廊')?endX:u,(y+v)/2,txt,c,sz,wt);
    else {const up=!pos.includes('下')&&!pos.includes('底');label(pos.includes('左')?x:pos.includes('右')?u:(Math.max(0,x)+Math.min(W,u))/2,up?y:v,txt,c,sz,wt,up?-1:1);}
  }
  g.save();g.beginPath();g.rect(0,T,W,H);g.clip();
  for(const m of shown.sessions){
    if(m.end<floor)continue;
    const x=X(m.start),u=X(m.end)+pitch*.5,y=Y(m.top),v=Y(m.bottom);
    if(rect(x,y,u,v,m.color,m.session?.055:.02,m.session?'····':s.macroBorderSt,1)&&!m.session&&s.showMacroLabels)annotate(s.macroTxtPosIn,x,u,y,v,m.name,s.colMacroTxtIn,s.macroFontIn,s.macroBoldMode);
  }
  const rr=r.rr;
  if(rr){
    const x=X(rr.start),u=X(Math.max(rr.start+8,n+s.rightPad-1)),e=Y(rr.entry),sl=Y(rr.sl),p=Y(rr.tp2),p1=Y(rr.tp1),risk=Math.abs(rr.sl-rr.entry);
    rect(x,Math.min(e,p),u,Math.max(e,p),s.colRrWinIn,.1,'───',1);rect(x,Math.min(e,sl),u,Math.max(e,sl),s.colRrLossIn,.1,'───',1);
    line(x,e,u,e,ink,'───',s.rrLineWidth);line(x,p1,u,p1,s.colRrWinIn,'- - -');
    const desc=`${rr.name} · E ${price(rr.entry)} · SL ${price(rr.hit?rr.entry:rr.sl)} · $${s.riskUsd}`;
    const t1=`${rr.hit?'✓ TP1 已达 · 保本':`TP1 ${(Math.abs(rr.tp1-rr.entry)/risk).toFixed(1)}R`} | ${price(rr.tp1)}`;
    const t2=`TP2 ${(Math.abs(rr.tp2-rr.entry)/risk).toFixed(1)}R · ${rr.target} | ${price(rr.tp2)}`;
    const c=rr.dir>0?s.colRrTxtIn:'#FB7185',pos=s.rrTxtPosIn;
    if(pos==='框外上下方'){
      label((x+u)/2,Math.min(p,sl),t2+' / '+t1,c,s.rrFontIn,s.rrBoldMode,-1);label((x+u)/2,Math.max(p,sl),desc,ink,s.rrFontIn,s.rrBoldMode,1);
    }else if(pos!=='隐藏文字')for(const [y,txt,color] of [[p,t2,c],[p1,t1,s.colRrWinIn],[e,desc,ink]] as const)label(pos==='右走廊对齐'?endX:u,y,txt,color,s.rrFontIn,s.rrBoldMode);
  }
  for(const box of r.boxes.slice().reverse().filter(c=>!c.dir||s.rngHistMode.startsWith('保留')&&c.day===q.day).slice(0,18)){
    if(box.end<floor)continue;
    const x=X(box.start),u=box.dir?X(box.end):endX-pitch,y=Y(box.top),v=Y(box.bottom),ht=box.htf;
    const c=box.dir?(box.dir>0?s.colBrkBullIn:s.colBrkBearIn):ht?s.colHtfRngIn:s.colRngBoxIn;
    if(!rect(x,y,u,v,c,box.dir?.06:.1,box.dir?s.rngBorderSt:'───',ht?s.htfRngW:s.rngBorderW))continue;
    rangeRects.push([x,y,u,v]);
    line(x,Y(box.poc),u,Y(box.poc),c,'····');annotate(s.rngTxtPosIn,x,u,y,v,`箱体 [${tf>=60?tf/60+'h':tf+'m'}${ht?' HTF':''} · ${Math.max(1,box.end-box.start+1)}根 · ${price(box.top-box.bottom)}]`,ht?s.colHtfRngIn:s.colRngTxtIn,ht?s.htfRngFontIn:s.rngTxtSzIn,ht?s.htfRngBoldIn:s.rngBoldMode);
    if(s.showBrkPin&&box.dir){
      const bar=bars[box.breakAt],up=box.dir>0;
      pins.push({i:box.breakAt,p:up?bar.low:bar.high,dir:up?1:-1,text:up?'突破▲':'突破▼',tip:`${up?'向上':'向下'}突破箱体 @ ${price(up?box.top:box.bottom)}`});
    }
    if(s.showJudasPin)for(const [raid,hi] of [[box.trapHi,true],[box.trapLo,false]] as const)if(raid)pins.push({i:raid[0],p:raid[1],dir:hi?-1:1,text:hi?'诱导▼':'诱导▲',tip:`${hi?'上方':'下方'}诱导扫损 @ ${price(raid[1])}`});
  }
  for(const z of r.zones.slice(0,58)){
    if(z.created<floor)continue;
    const inv=z.inverted>=0,gap=z.kind==='gap',first=z.kind==='first',ltf=z.tf<=tf,up=z.dir>0;
    const x=X(inv?z.inverted:z.start),u=z.filled>=0?X(z.filled):endX-pitch,y=Y(z.u),v=Y(z.l);
    const c=gap?(up?s.colGapBullIn:s.colGapBearIn):first?(inv?s.colFirst930Inv:s.colFirst930In):inv?(ltf?s.colLtfIfvgIn:s.colIfvgIn):ltf?(up?s.colLtfFvgBull:s.colLtfFvgBear):(up?s.colFvgBullIn:s.colFvgBearIn);
    const width=gap||first||z.tf>=240||z.count>=2?Math.max(1,s.zoneBorderW):s.zoneBorderW;
    const txt=gap?z.name:first?`09:30 1st ${inv?'i':''}FVG`:z.count>1&&z.name.includes('融合')?z.name:`${z.name} ${inv?'i':''}FVG`;
    if(!rect(x,y,u,v,c,Math.max(.05,1-s.unfTranspIn/100+(z.filled>=0?-.05:gap||first?.04:0)),gap||first?' - - -'.trim():s.zoneBorderSt,width))continue;
    if(z.filled<0&&s.zoneCeStyle!=='隐藏'&&(gap||first||z.tf>=5||inv))line(x,(y+v)/2,u,(y+v)/2,c,s.zoneCeStyle);
    annotate(s.zoneTxtPosIn,x,u,y,v,txt,s.zoneColMode==='统一自定义色'&&!gap?s.colZoneTxtIn:c,gap?s.gapFontIn:ltf?s.ltfZoneFontIn:s.zoneFontIn,gap?s.gapBoldMode:ltf?s.ltfZoneBoldIn:s.zoneBoldMode);
  }
  /** 强信号（★共振 / 双扫）Halo 光晕胶囊，最后绘制；多头在触发 K 线低点下方、空头在高点上方；避开全部已画文字、K 线、箱体、Macro 框文字、色带、面板与其他图层标签。 */
  function drawConfluence(){
    const side=s.dualSwPosIn==='右走廊对齐';
    const list=[...conf.filter(x=>!x.kind),...r.dual.slice(s.cleanMode?-6:-14)].filter(x=>x.i>=floor&&X(x.i)>=0&&X(x.i)<=W);
    if(!list.length&&!pins.length)return;
    const blocked:Rect[]=[...painted];
    if(hudRect)blocked.push(hudRect);
    const foot=s.showQtBottomBar&&tf<=15?bottom-height:B;
    for(let i=n;i>=0;i--){
      const x=X(i);if(x<-pitch)break;if(x>W+pitch)continue;
      blocked.push({x:x-pitch*.4,y:Y(bars[i].high),w:pitch*.8,h:Math.max(1,Y(bars[i].low)-Y(bars[i].high))});
    }
    for(const [x,y,u,v] of rangeRects)blocked.push({x,y,w:u-x,h:v-y});
    for(const l of foreignLabels(data!.key)){
      g.font=`${l.px}px ${l.font}`;const w=g.measureText(l.text).width,x=a.coords.logicalToX(timeToLogical(timesView,l.time,tf*60000)),y=Y(l.price);
      blocked.push({x:l.ax==='left'?x+3:l.ax==='right'?x-3-w:x-w/2,y:l.ay==='top'?y+3:l.ay==='bottom'?y-3-l.px:y-l.px/2,w,h:l.px});
    }
    type Op={at:Rect;txt:string;kind:HaloKind;px:number;tipY:number;d:1|-1;tip:string;compact:boolean};
    const plan=(txts:string[],kind:HaloKind,ax:number,px:number,tipY:number,d:1|-1,tip:string,compact:boolean):Op|null=>{
      // 完整文字外侧放不下 → 退回短文字；还放不下 → 不画，绝不压住其他元素。胶囊宽高含 padding，用同一组数避让
      for(const txt of new Set(txts)){
        g.font=haloFont(compact);const {w,h}=haloSize(g.measureText(txt).width,compact);
        const left=Math.min(W-w-4,Math.max(4,ax-w/2)),at=placeOutside(left,tipY,w,h,d,blocked,T+1,foot-1);
        if(at){blocked.push(at);return {at,txt,kind,px,tipY,d,tip,compact};}
      }
      return null;
    };
    const paint=(o:Op)=>{
      const {at,txt,kind,px,tipY,d,compact}=o,near=d>0?at.y:at.y+at.h;
      if(Math.abs(near-tipY)>6){
        g.save();g.globalAlpha=.55;line(px,tipY+d*(compact?2:2),Math.min(at.x+at.w,Math.max(at.x,px)),near,HALO_STYLES[kind].border,'····',.9);g.restore();
      }
      drawHaloAnchor(g,px,tipY,kind,compact);
      drawHalo(g,at.x,at.y,at.w,at.h,txt,kind,compact);
      if(hover(at.x,at.y,at.w,at.h))tip=o.tip;
    };
    // 占位优先级：★共振 / 双扫 先占，突破 / 诱导 后占；绘制顺序相反（突破 / 诱导 在下，★共振 / 双扫 在最上）
    const strong:Op[]=[],weak:Op[]=[];
    for(const x of list){
      const kind:HaloKind=x.kind?'dual':x.dir>0?'bull':'bear',d=x.dir>0?1 as const:-1 as const,ax=side&&x.kind?endX:X(x.i),px=X(x.i),tipY=Y(x.p);
      if(!Number.isFinite(px+tipY)||tipY<T||tipY>foot)continue;
      const o=plan(x.kind?[x.text,x.tip]:[x.text,s.confSymIn.split(' ')[0]],kind,ax,px,tipY,d,x.tip,false);if(o)strong.push(o);
    }
    for(const x of pins){
      const px=X(x.i),tipY=Y(x.p);
      if(!Number.isFinite(px+tipY)||px<0||px>W||tipY<T||tipY>foot)continue;
      const o=plan([x.text],x.dir>0?'bull':'bear',px,px,tipY,x.dir,x.tip,true);if(o)weak.push(o);
    }
    weak.forEach(paint);strong.forEach(paint);
  }
  const lanes:{x:number;y:number;d:number}[]=[];
  for(const c of [...shown.cisds].reverse()){
    const h=c.tf>=15;if(c.at<floor||c.invalid&&!s.showInvalidCs)continue;
    const x=X(c.start),y=Y(c.price),color=h?(c.dir>0?s.colCisdBullIn:s.colCisdBearIn):(c.dir>0?s.colLtfCisdBull:s.colLtfCisdBear);
    let u=X(c.done?c.end:n+(h?s.htfCisdRightOff:s.ltfCisdRightOff));
    if(!c.done){
      if(lanes.some(l=>l.d===c.dir&&Math.abs(l.y-y)<3))continue;
      for(let j=0;j<5&&lanes.some(l=>Math.abs(l.x-u)<6*pitch&&Math.abs(l.y-y)<16);j++)u+=6*pitch;
      lanes.push({x:u,y,d:c.dir});
    }
    if(u<=x || y<T||y>B || !line(x,y,u,y,color,c.invalid?'····':h?s.cisdStyleIn:s.ltfCisdStyleIn,h?s.cisdWidthIn:s.ltfCisdWidthIn))continue;
    if(s.cisdTxtPosIn!=='隐藏文字')label(Math.min(W-2,u),y,`${tag(c.tf)} CISD${c.chain.length>1?' ✓':''}${c.dir>0?'▲':'▼'}`,color,h?s.cisdFontIn:s.ltfCisdFontIn,h?s.cisdBoldMode:s.ltfCisdBoldIn,s.cisdTxtPosIn==='线端外右侧'?0:-c.dir,c.chain.join(' → ')+' @ '+price(c.price));
  }
  for(const lv of r.levels){
    const open=lv.kind==='open', ray=lv.text==='4H Open', h=lv.rank>=300;
    if(lv.i<floor&&!h)continue;
    const y=Y(lv.price);if(y<T||y>B)continue;
    const c=ray?s.colSync4hOpen:open?(lv.text==='Midnight'?s.colMidnightIn:lv.text==='09:30 Open'?s.colOpen930In:lv.text==='08:30 Open'?'#0F766E':'#A78BFA'):h?(lv.high?s.colBslIn:s.colSslIn):(lv.high?s.colLtfBslIn:s.colLtfSslIn);
    const u=s.liqTxtPosIn==='线端外右侧'?X(n+3):endX;
    if(!line(X(lv.i),y,u,y,c,ray?s.syncLineSt:h?s.liqMajorSt:s.liqMinorSt,ray?s.syncLineW:h?s.liqMajorW:1))continue;
    const ps=price(lv.price),sub=lv.sub?` | ${lv.sub}`:'';
    const txt=s.liqFmtMode.startsWith('价格')?`${ps} ${lv.sub?'['+lv.sub+'] ':''}${lv.text}`:s.liqFmtMode.startsWith('极简')?`${lv.text} | ${ps}`:`${lv.text}${sub} | ${ps}`;
    if(s.liqTxtPosIn!=='隐藏文字')label(u,y,txt,c,h?s.liqFontIn:s.ltfLiqFontIn,h?s.liqBoldMode:s.ltfLiqBoldIn,s.liqTxtPosIn==='线上方靠右'?-1:0);
  }
  function link(l:Link,kind:'eq'|'smt'|'ssmt'|'sweep'){
    const eq=kind==='eq',sw=kind==='sweep',qt=kind==='ssmt', h=eq?l.rank>=200:highLink(l,tf);
    if(l.b<floor||X(l.b)<0||X(l.a)>W)return;
    const c=sw?(l.high?s.colSweepHiIn:s.colSweepLoIn):eq?(h?s.colEqIn:s.colLtfEqIn):qt?(l.high?s.colSsmtBearIn:s.colSsmtBullIn):h?(l.high?s.colSmtBearIn:s.colSmtBullIn):(l.high?s.colLtfSmtBear:s.colLtfSmtBull);
    const st=sw?s.sweepStyleIn:eq?s.eqStyleIn:qt?s.ssmtStyleIn:h?s.smtStyleIn:s.ltfSmtStyleIn;
    const width=sw?s.sweepWidthIn:eq?s.eqWidthIn:qt?s.ssmtWidthIn:h?s.smtWidthIn:s.ltfSmtWidthIn;
    if(!line(X(l.a),Y(l.p),X(l.b),Y(l.q),c,st,width))return;
    const pos=sw?'终点':eq?s.eqTxtPosIn:s.smtTxtPosIn;
    if(pos==='隐藏文字')return;
    const j=pos.includes('起点')?l.a:pos.includes('居中')||pos.includes('上下方')?Math.round((l.a+l.b)/2):l.b;
    const y=sw?l.extreme!:l.p+(l.q-l.p)*(j-l.a)/(l.b-l.a);
    const sz=sw?s.liqFontIn:eq?(h?s.eqFontIn:s.ltfEqFontIn):h?s.smtFontIn:s.ltfSmtFontIn;
    const wt=sw?'标准':eq?(h?s.eqBoldMode:s.ltfEqBoldIn):h?s.smtBoldMode:s.ltfSmtBoldIn;
    label(X(j),Y(y),sw?'✕ '+l.name:l.name,c,sz,wt,pos==='线端外右侧'?0:l.high?-1:1,`${kind.toUpperCase()} ${l.name} @ ${price(y)}`);
  }
  shown.sweeps.slice(-22).forEach(l=>link(l,'sweep'));
  shown.eq.slice(-38).forEach(l=>link(l,'eq'));shown.smts.slice(s.cleanMode?-14:-24).forEach(l=>link(l,'smt'));r.ssmt.slice(s.cleanMode?-3:-8).forEach(l=>link(l,'ssmt'));
  const conf=r.badges.slice(s.cleanMode?-5:-12);      // 共振（kind 0）留到所有标签之后再画
  for(const x of conf.filter(x=>x.kind)){
    if(x.i<floor||X(x.i)<0||X(x.i)>W)continue;
    const dual=x.kind>0&&x.kind<4, side=dual&&s.dualSwPosIn==='右走廊对齐';
    label(side?endX:X(x.i),Y(x.p),x.text,dual?(x.kind===1?s.colDualContIn:s.colSingleRevIn):x.kind===4?s.colFirst930Inv:x.dir>0?s.colConfBullIn:s.colConfBearIn,dual?s.dualSwFontIn:s.confFontIn,dual?s.dualSwBoldMode:s.confBoldMode,side?0:-x.dir,x.tip);
  }
  if(s.show4hGauge&&tf<1440){
    const options=r.po3.filter(x=>x.m>tf&&x.m<=1440);
    const pick=(v:string)=>v.startsWith('自动')?options[v==='自动上一级'?0:1]:options.find(x=>tag(x.m)===v);
    const one=pick(s.po3Tf1In),two=pick(s.po3Tf2In);
    let cx=X(n+s.po3RightOff);
    for(const [set,count] of [[one,s.po3Cnt1],[s.showPo3Tf2&&two&&(!one||two.m>one.m)?two:undefined,s.po3Cnt2]] as const){
      if(!set)continue;
      const start=cx;let top=B;
      for(const candle of set.rows.slice(-count)){
        const col=candle.close>=candle.open?s.colPo3Bull:s.colPo3Bear,half=pitch*s.po3BarW/2;
        line(cx,Y(candle.high),cx,Y(candle.low),s.colPo3Wick);top=Math.min(top,Y(candle.high));
        const y=Y(Math.max(candle.open,candle.close));rect(cx-half,y,cx+half,Math.max(y+1,Y(Math.min(candle.open,candle.close))),col,.88,'───',1);cx+=pitch*(s.po3BarW+1);
      }
      text((start+cx)/2,top-10,tag(set.m),ink,'小','加粗','center');cx+=pitch*3;
    }
  }
  const qt=s.showQtBottomBar&&tf<=15, tips=qt&&s.qt369Mode==='3-6-9高亮+实战提示';
  const rows=qtRows(r);
  const bottom=B-H*s.qtGapPctIn/100,height=Math.min(H*.4,Math.max(42,H*s.qtHgtPctIn/100)),rh=height/rows.length;
  if(qt){
    let blocks=ribbons.get(r);if(!blocks){blocks=ribbon(r);ribbons.set(r,blocks);}
    for(const z of blocks){
      const x=X(z.left)-pitch*.5,u=X(z.right)-pitch*.5,y=bottom-rh*(rows.indexOf(z.row)+1);
      if(u<0||x>W)continue;
      const color=shades[z.idx];rect(x,y,u,y+rh-1,color,z.hot?.96:z.future?.32:.63,z.future?'- - -':'───',1);
      const txt=z.txt;
      g.font=font(s.qtBarFontIn,s.qtBarBoldMode);
      if(u-x>g.measureText(txt).width+5)text((x+u)/2,y+rh/2,txt,ink,s.qtBarFontIn,s.qtBarBoldMode,'center',false);
      if(hover(x,y,u-x,rh))tip=z.tip;
    }
    const names=['Weekly','Daily','90m','Micro','Nano'];
    rows.forEach((row,i)=>text(5,bottom-(i+.5)*rh,names[row],ink,s.qtBarFontIn,s.qtBarBoldMode));
    line(X(n),bottom-height,X(n),bottom,ink,'- - -',2);
    if(tips)text(6,bottom-height-10,`QT ${q.code} ${q.highlight?'⚡ 3-6-9':''} · ${act[q.micro]} · 虚线为未来 ${s.qtFwdHours}h 时钟推演`,ink,s.qtBarFontIn,s.qtBarBoldMode);
  }
  let hudRect:Rect|undefined;
  if(s.hudPosIn!=='隐藏'){
    const sz=s.mainFontIn,wt=s.boldModeIn,rowH=size(sz)+8;
    const detail=`对照 ${r.peers.join(' · ')||'无'}${r.missing.length?' · 缺 '+r.missing.join('/') : ''}`;
    g.font=font(sz,wt);const width=Math.min(W-12,Math.max(196,...r.hud.map(([,v])=>g.measureText(v).width+93),g.measureText(detail).width+20));
    const x=s.hudPosIn==='左上角'?8:W-width-8,ht=rowH*6+6;
    const y=s.hudPosIn==='右下角'?Math.max(T+4,(qt?bottom-height-(tips?24:6):B-8)-ht):T+20;
    hudRect={x,y,w:width,h:ht};
    rect(x,y,x+width,y+ht,'#101927',.94,'───',1);
    r.hud.forEach(([k,v],j)=>{text(x+8,y+rowH*(j+.65),k,muted,sz,wt,'left',false);text(x+width-8,y+rowH*(j+.65),v,ink,sz,wt,'right',false);});
    text(x+8,y+rowH*5.65,detail,r.missing.length?'#FBBF24':'#67E8F9','小',wt,'left',false);
  }
  drawConfluence();
  if(tip&&a.cursor){g.font=font('小','标准');const w=g.measureText(tip).width+16;const x=Math.max(2,Math.min(W-w-2,a.cursor.x+10)),y=Math.max(T+2,a.cursor.y-34);rect(x,y,x+w,y+24,'#263548',.98,'───',1);text(x+8,y+12,tip,ink,'小','标准','left',false);}
  g.restore();
}
