// @vitest-environment jsdom
import React,{act} from 'react';
import {createRoot} from 'react-dom/client';
import {describe,it,expect,vi} from 'vitest';
import {clock,advanceQt,Tracker,frame,macroAt,peerPlan,divergence,type Bar} from '../indicators/ictAio/time';
import {defaults,groups,load,settings,STORE_KEY} from '../indicators/ictAio/inputs';
import {cisdEnabled,fvg,zone,updateZone,fuseZones,balance,advanceBox,Wave,advanceCisd} from '../indicators/ictAio/structures';
import {makeRR,advanceRR,DualPool,clean} from '../indicators/ictAio/signals';
import {compute} from '../indicators/ictAio/engine';
import {ribbon} from '../indicators/ictAio/render';
import {IctAioSettingsModal} from '../indicators/ictAio/IctAioSettingsModal';
vi.mock('../indicators/ictAio/plugin',()=>({effectivePeers:{subscribe:()=>()=>{},get:()=>''}}));
(globalThis as {IS_REACT_ACT_ENVIRONMENT?:boolean}).IS_REACT_ACT_ENVIRONMENT=true;
const base=Date.UTC(2026,11,11,9,30)/1000;
const bar=(i:number,open=100,high=102,low=99,close=101):Bar=>({time:base+i*60,open,high,low,close});
describe('ICT-AIO v21.2',()=>{
  it('确认下一桶才公开高周期 OHLC；未完成的后续极值不倒灌',()=>{
    for(const m of [5,15,60,240,1440,10080]){
      const tr=new Tracker(m); const b=bar(0);
      tr.push(b,0,clock(b.time));tr.push(bar(1,101,108,97,106),1,clock(b.time+60));expect(tr.closed).toHaveLength(0);
      const done=tr.push(bar(m,120,130,110,125),2,clock(b.time+m*60));expect(done).toMatchObject({open:100,high:108,low:97,close:106});
      expect(tr.cur?.high).toBe(130);
    }
  });
  it('美东 CME 六点换日、DST、五层 QT 与周末推演',()=>{
    const t=Date.UTC(2026,11,13,18)/1000;
    expect(clock(t)).toMatchObject({weekly:1,daily:1,m90:1,micro:1,nano:1,code:'1-1-1',highlight:true});
    expect(clock(t+338).nano).toBe(2);expect(clock(t+1350).micro).toBe(2);expect(clock(t+5400).m90).toBe(2);
    expect(clock(t+21600).daily).toBe(2);expect(clock(t-1).pause).toBe(true);
    expect(advanceQt(Date.UTC(2026,11,11,16,59)/1000,1,'America/New_York')).toBe(t);
    expect(clock(Date.UTC(2026,6,6,9,30)/1000,'UTC-5 (EST)').minute).toBe(510);
    expect(clock(base,'UTC-4 (EDT)').minute).toBe(630);
    const r=compute({ticker:'SPY',bars:Array.from({length:60},(_,i)=>bar(i)),tf:1,peers:{}})!;
    expect([...new Set(ribbon(r).map(z=>z.row))]).toEqual([0,1,2]);
    const micro=ribbon({...r,settings:{...defaults,showQtMicro:true}});
    expect([...new Set(micro.map(z=>z.row))]).toEqual([0,1,2,3]);
    const nano=ribbon({...r,settings:{...defaults,showQtNano:true}});
    expect([...new Set(nano.map(z=>z.row))]).toEqual([0,1,2,4]);
    const blocks=ribbon({...r,settings:{...defaults,showQtMicro:true,showQtNano:true}});expect(new Set(blocks.map(z=>z.row)).size).toBe(5);expect(blocks.some(z=>z.hot&&z.future)).toBe(true);
  });
  it('缺口残余、反转、失效和展示融合不改变原区间',()=>{
    const z=fvg(bar(0),bar(2,104,105,103,104),.2,0,2,1,3)!;
    const step=(b:Bar,i:number)=>updateZone(z,b,i,3,{...defaults,showLtfIfvg:true},1,1,2,104,false,false);
    step(bar(3,104,105,102.6,104),3);expect(z.u).toBe(102.6);
    expect(step(bar(4,103,103,100,101),4)).toBe('invert');expect(z.inverted).toBe(4);
    expect(step(bar(5,101,105,101,104),5)).toBe('remove');
    const zs=[zone(103,102,1,0,2,1,3),zone(103.4,102.9,1,3,5,1,3)];
    const fused=fuseZones(zs,{...defaults,showLtfDispFvg:true},1,1,2,3,4,3);expect(fused[0].count).toBe(2);expect(fused[0].tf).toBe(5);expect(zs[0].count).toBe(1);
  });
  it('CISD 锁定开盘锚点，后续破极值作废',()=>{
    const w=new Wave(1,1);w.step(frame(bar(0),0),.5);
    const c=w.step(frame(bar(1,101,101.5,98,99),1),.5)!;expect(c).toMatchObject({start:0,at:1,dir:-1,price:100});
    advanceCisd(c,bar(2,100,104,99,103),2,1);expect(c.invalid).toBe(true);
  });
  it('平衡区去孤立影线，破位后收回标记诱导',()=>{
    const a=Array.from({length:10},(_,i)=>i%2?bar(i,100.5,101,100.46,100.9):bar(i,100.3,100.44,99.9,100));
    a[1].high=101.5;const c=balance(a,0,9,1,1,20,1,1)!;
    expect(c.top).toBeLessThan(101.5);expect(c.poc).toBeCloseTo((c.top+c.bottom)/2);
    advanceBox(c,bar(10,100.8,101.8,100.7,101.7),10,100.7,1);expect(c.dir).toBeGreaterThan(0);
    expect(advanceBox(c,bar(11,101.5,101.7,100.1,100.5),11,101.7,1)).toBe(-1);expect(c.trapHi?.[0]).toBe(10);expect(c.dir).toBe(0);
  });
  it('唯一活跃 Auto RR 选择最近达标结构，TP1 保本，TP2 平仓',()=>{
    const rr=makeRR(bar(0),0,1,100.25,1,2,3,5,1,defaults,[['HOD',102.9],['PDH',102.65]],'趋势')!;
    expect(rr.tp1).toBe(102);expect(rr.tp2).toBe(102.65);
    expect(advanceRR(rr,bar(1,101.8,102.1,101.5,102),1,false,50)).toBe(true);expect(rr.hit).toBe(true);
    expect(advanceRR(rr,bar(2,102,102.2,101,101.2),2,false,50)).toBe(false);
    expect(advanceRR(rr,bar(2,102,103,101.9,102.8),2,false,50)).toBe(false);
  });
  it('仅本地可用对照、SMT 几何与双指扫池',()=>{
    expect(peerPlan('SPY',['QQQ','SPY'],{...defaults,customPeer1:'ABC'})).toEqual({names:['QQQ'],missing:['ABC','YM1!','RTY1!']});
    expect(peerPlan('QQQ',['SPX','SPY'],defaults).names).toEqual(['SPX']);
    expect(peerPlan('SPX',['QQQ','IWM','SPX'],defaults)).toEqual({names:['QQQ','IWM'],missing:['YM1!']});
    expect(divergence(true,100,101,{QQQ:bar(0)},{QQQ:bar(1,99,101)})).toBe('QQQ');
    expect(clean([bar(0),bar(1,103,105,99,104),bar(2)],{a:0,b:2,p:102,q:102,high:true,name:'',rank:50},.1)).toBe(false);
    const dp=new DualPool('盘前池');dp.add(bar(0),bar(0),0);
    const up=bar(1,102,104,101,103);dp.check(up,up,1,1,1,0,'SPY','QQQ');expect(dp.check(up,up,2,1,1,0,'SPY','QQQ')[0].kind).toBe(1);
    expect(macroAt(590,defaults)).toBe('Macro 09:50');expect(macroAt(0,defaults)).toBe('');expect(macroAt(0,{...defaults,macGrpAsia:true})).toBe('Macro 23:50');
  });
  const quiet=['showCurTfFvg','showLtfIfvg','showLtfDispFvg','showFirst930',
    'showM2Fvg','showM3Fvg','showM5Fvg','showLtfCisd','showM2Cisd','showM3Cisd',
    'showM5Cisd','showEqHl','showLtfEqHl','showLtfSmt','showHtfSmt','showSweepLines','showMacroBoxes','showMacroLabels',
    'showM5EqHl','showQtMicro','showQtNano'] as const;
  it('默认关闭短周期标记，保留高周期与中文核心信号',()=>{
    for(const k of quiet)expect(defaults[k],k).toBe(false);
    expect(defaults).toMatchObject({showMtfRange:true,showJudasPin:true,showBrkPin:true,showConfBadges:true,showHtfRange:false,showHtfFvg:true,showHtfIfvg:true,
      showHtfCisd:true,showQtBottomBar:false});
    for(const m of [1,2,3,5,15,60,240,1440]){
      for(const inverted of [-1,3]){
        const z={...zone(103,102,1,0,2,m,3),inverted};
        expect(fuseZones([z],defaults,1,1,2,3,4,3)).toHaveLength(m>=15?1:0);
      }
      expect(cisdEnabled(defaults,m,1)).toBe(m>=15);
    }
  });
  it('低周期可单独开启且不放行相邻周期',()=>{
    for(const m of [2,3,5] as const){
      const settings={...defaults,showM5Cisd:false,[`showM${m}Fvg`]:true,[`showM${m}Cisd`]:true};
      for(const n of [2,3,5]){
        expect(cisdEnabled(settings,n,1)).toBe(m===n);
        const z=zone(103,102,1,0,2,n,3);
        expect(fuseZones([z],settings,1,1,2,3,4,3)).toHaveLength(m===n?1:0);
      }
    }
  });
  it('M1 回放中 M5 缺口只在开启后显示',()=>{
    const bars=Array.from({length:16},(_,i)=>{
      const p=i<5?100:i<10?104:108;
      return bar(i,p,p+1,p-1,p+.5);
    });
    const zones=(showM5Fvg:boolean)=>compute({ticker:'SPY',bars,tf:1,peers:{},
      settings:{...defaults,showM5Fvg}})!.zones.filter(z=>z.kind==='fvg'&&z.tf===5);
    expect(zones(false)).toHaveLength(0);
    expect(zones(true)).toHaveLength(1);
  });
  it('十组全量字段、预览、默认、保存及取消',()=>{
    localStorage.clear();load();settings.set(defaults);const el=document.body.appendChild(document.createElement('div')),root=createRoot(el);
    const close=vi.fn();const show=(key:number)=>act(()=>root.render(<IctAioSettingsModal key={key} ticker="SPY" close={close}/>));
    const click=(name:string)=>act(()=>{(document.querySelector(`[name=${name}]`) as HTMLInputElement).click();});
    const command=(text:string)=>act(()=>[...document.querySelectorAll('footer button')].find(b=>b.textContent?.includes(text))!.dispatchEvent(new MouseEvent('click',{bubbles:true})) as unknown as void);
    show(1);expect(document.querySelectorAll('details')).toHaveLength(10);
    expect(groups.reduce((v,f)=>v+f[2].length,0)).toBe(Object.keys(defaults).length);
    for(const k of Object.keys(defaults))expect(document.querySelector(`[name=${k}]`)).not.toBeNull();
    click('show4hGauge');expect(settings.get().show4hGauge).toBe(true);expect(localStorage.getItem(STORE_KEY)).toBeNull();
    for(const k of quiet)click(k);
    command('OK');
    for(const k of quiet)expect(load()[k],k).toBe(true);
    show(3);command('Defaults');expect(settings.get().show4hGauge).toBe(false);
    for(const k of quiet){
      expect(document.querySelector<HTMLInputElement>(`[name=${k}]`)!.checked,k).toBe(false);
      expect(load()[k],k).toBe(true);
    }
    click('cleanMode');command('OK');expect(load().cleanMode).toBe(true);
    for(const k of quiet)expect(load()[k],k).toBe(false);
    show(2);click('cleanMode');command('Cancel');expect(settings.get().cleanMode).toBe(true);act(()=>root.unmount());el.remove();settings.set(defaults);localStorage.clear();
  });
});
