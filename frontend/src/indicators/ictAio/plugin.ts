// MPL-2.0 · ICT-AIO v21.2 © ICT_ES_NQ_Quant_Research_Lab
import { registerNativeIndicator, registerRendererLayer, type NativeIndicator, type NativeIndicatorContext } from '@luxalgo/vela/plugin';
import { barsStore, marketKey, normVelaTf, tickerOf } from '../../chart/marketStore';
import { hasVolume, tickerMeta } from '../../chart/ignitionProvider';
import { marketData, displayBarsFor } from '../../chart/marketData';
import { liveSocket } from '../../services/ws';
import { chartVisible, onChartVisible } from '../../chart/visibility';
import { canvasLayer } from '../ema';
import { emitIctAlert } from '../alerts';
import { settings } from './inputs';
import { peerPlan, type Bar, type PeerBars } from './time';
import type { LiveRequest, Scene } from './engine';
import { draw } from './render';

export const AIO_TYPE='ignition_ict_aio_v212';
const compact=({time,open,high,low,close}:Bar):Bar=>({time,open,high,low,close});
const listeners=new Set<()=>void>();
let summary='';
export const effectivePeers={get:()=>summary,subscribe:(fn:()=>void)=>{listeners.add(fn);return ()=>{listeners.delete(fn);};}};
function describe(text:string){if(summary!==text){summary=text;listeners.forEach(fn=>fn());}}
function native():NativeIndicator {
  let ctx:NativeIndicatorContext, worker:Worker|undefined, running=false, queued=false, busy=false, raf=0;
  let stop: Array<()=>void>=[],detach: Array<()=>void>=[],watching='',generation=0;
  let previousTime=0; const notified=new Set<string>();
  const schedule=()=>{if(!running)return; queued=true; if(chartVisible()&&!busy&&!raf)raf=requestAnimationFrame(send);};
  function plan(){
    const available=[...tickerMeta.keys()].filter(k=>!['empty','error'].includes(marketData.peek(k)?.status??''));
    return peerPlan(tickerOf(ctx.symbol),available,settings.get());
  }
  function syncPeers(){
    const {names}=plan(), key=names.join(',');
    if(key===watching)return;
    watching=key;detach.forEach(f=>f());detach=[];
    if(!names.length)return;
    detach.push(liveSocket.subscribe(names.flatMap(t=>[`bar:${t}`,`klines:${t}`])));
    for(const t of names){
      const series=marketData.get(t,hasVolume(t));
      detach.push(series.onChange(schedule));
      // 同一个 TickerSeries 与主图共用，load 自带并发去重；只读 /api/klines。
      if(series.status==='idle')void series.load();
    }
  }
  function send(){
    raf=0;if(!running||busy||!queued||!worker||!chartVisible())return;queued=false;syncPeers();
    const ticker=tickerOf(ctx.symbol), tfKey=normVelaTf(ctx.timeframe),session=ctx.session==='regular'?'regular':'extended';
    const m=barsStore.get(marketKey(ticker,tfKey,session));
    const canonical=ctx.bars(),cut=canonical[canonical.length-1]?.time;
    if(!m||!cut){ctx.pushData(undefined);return;}
    const conf=settings.get(),tf=tfKey==='1D'?1440:tfKey==='1W'?10080:Number(tfKey);
    const bars:Bar[]=[],times:number[]=[];
    const minuteBars = marketData.peek(ticker)?.bars;
    const lastMinute = minuteBars?.[minuteBars.length-1]?.time;
    let confirmedCount = 0;
    for(let i=m.timesMs.length-1;i>=0&&bars.length<conf.calcBars;i--){
      const time=m.timesMs[i],bar=m.displayBars[i];
      if(time==null||time>cut)continue;
      bars.push(compact(bar));times.push(time);
      if(!ctx.live || (lastMinute!==undefined && (bar._endChartTs??bar.time+tf*60)<=lastMinute))confirmedCount++;
    }
    if(!bars.length)return;
    bars.reverse();times.reverse();
    const {names,missing}=plan(),peers:PeerBars={};
    for(const t of names){
      const series=marketData.peek(t);if(!series?.bars.length){missing.push(t);continue;}
      const last=bars[bars.length-1].time;
      const peerMinute=series.bars[series.bars.length-1].time;
      peers[t]=displayBarsFor(series.bars,tfKey,session)
        .filter(x=>x.time>=bars[0].time&&x.time<=last&&x.ohlc_valid!==false
          &&(!ctx.live||(x._endChartTs??x.time+tf*60)<=peerMinute)).map(compact);
    }
    const revision=generation;
    busy=true;
    worker.onmessage=({data}:{data:{scene?:Scene;error?:string}})=>{
      busy=false;if(!running)return;
      if(!chartVisible()){queued=true;return;}
      if(revision===generation){
        const scene=data.scene;
        if(scene){
          const info=`对照 ${scene.peers.join(' / ')||'无同步数据'}${scene.missing.length?' · 降级：缺 '+scene.missing.join(' / '):''}`;
          describe(info);ctx.pushData({scene,times,key:marketKey(ticker,tfKey,session)});ctx.emit({title:'ICT-AIO v21.2',series:[]});ctx.setStatus('live');
          const latest=bars[confirmedCount-1]?.time??0;
          if(ctx.live&&previousTime&&latest>=previousTime)for(const e of scene.events){
            const key=e.time+e.text;
            if(e.time===latest&&!notified.has(key)){emitIctAlert(`ICT-AIO · ${ticker} · ${e.text}`);notified.add(key);}
          }
          previousTime=latest;
        }else {ctx.pushData(undefined);ctx.setStatus('idle');describe('指标计算失败');console.warn(data.error);}
      }
      if(queued)schedule();
    };
    worker.postMessage({bars,ticker,tf,peers,settings:conf,missing,confirmedCount} satisfies LiveRequest);
  }
  function activate(){
    if(running)return;
    running=true;worker=new Worker(new URL('./worker.ts',import.meta.url),{type:'module'});
    worker.onerror=()=>{busy=false;describe('指标工作线程不可用');ctx.setStatus('idle');};
    stop=[barsStore.subscribe(marketKey(ctx.symbol,ctx.timeframe,ctx.session),schedule),
      onChartVisible(v=>{if(v)schedule();}),settings.subscribe(()=>{generation++;previousTime=0;schedule();})];
    schedule();
  }
  function release(){
    running=false;generation++;stop.forEach(f=>f());detach.forEach(f=>f());stop=[];detach=[];watching='';
    if(raf)cancelAnimationFrame(raf);raf=0;worker?.terminate();worker=undefined;busy=queued=false;ctx.pushData(undefined);describe('');
  }
  return {start(c){ctx=c;activate();},onBars:schedule,onViewport(){},setInputs:schedule,suspend:release,resume:activate,stop:release};
}
let installed=false;
export function registerAio(){
  if(installed)return;installed=true;
  registerRendererLayer({id:AIO_TYPE,placement:'above-data',repaintOnCursor:true,create:canvasLayer((g,a)=>draw(g,a,a.data as Parameters<typeof draw>[2]))});
  registerNativeIndicator({type:AIO_TYPE,title:'ICT · All-in-One v21.2',shortTitle:'ICT-AIO',overlay:true,legend:false,paneHint:'price',multiInstance:false,inputsSchema:()=>[],defaultInputs:()=>({}),create:native});
}
