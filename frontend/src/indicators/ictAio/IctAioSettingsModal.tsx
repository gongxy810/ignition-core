// MPL-2.0 · ICT-AIO v21.2 © ICT_ES_NQ_Quant_Research_Lab
import React,{useEffect,useRef,useState,useSyncExternalStore} from 'react';
import {createPortal} from 'react-dom';
import {defaults,groups,settings,type Settings,type Value} from './inputs';
import {peerPlan} from './time';
import {effectivePeers} from './plugin';
import {tickerMeta} from '../../chart/ignitionProvider';

export function IctAioSettingsModal({ticker,close}:{ticker:string;close:(saved:boolean)=>void}){
  const original=useRef(settings.get());
  const current=useSyncExternalStore(settings.subscribe,settings.get);
  const active=useSyncExternalStore(effectivePeers.subscribe,effectivePeers.get);
  const [reset,setReset]=useState(0);
  const [opened,setOpened]=useState('G1');const modal=useRef<HTMLDialogElement>(null);
  const committed=useRef(false);
  useEffect(()=>{
    const el=modal.current;el?.showModal?.();
    return ()=>{el?.close?.();if(!committed.current)settings.set(original.current);};
  },[]);
  function finish(ok:boolean){committed.current=true;settings.set(ok?current:original.current,ok);close(ok);}
  const set=(key:keyof Settings,value:Value)=>settings.set({...current,[key]:value});
  const plan=peerPlan(ticker,[...tickerMeta.keys()],current);
  return createPortal(<dialog ref={modal} className="aio-dialog" aria-label="ICT-AIO 设置" onCancel={e=>{e.preventDefault();finish(false);}}>
    <header><strong>ICT · All-in-One</strong><span>v21.2</span><span className="spacer"/><span>即时预览</span><button aria-label="关闭" onClick={()=>finish(false)}>×</button></header>
    <div className="aio-body"><nav>{groups.map(([id,title],i)=><button className={opened===id?'selected':''} key={id} onClick={()=>{
      const group=modal.current?.querySelector<HTMLDetailsElement>(`[data-group=${id}]`);if(group){group.open=true;setOpened(id);group.scrollIntoView?.({block:'start'});}
    }}><span>{String(i+1).padStart(2,'0')}</span>{title.split(' · ')[0]}</button>)}</nav>
    <main>{groups.map(([id,title,fields],i)=><details key={id} data-group={id} open={i===0||undefined} onToggle={e=>{if(e.currentTarget.open)setOpened(id);}}>
      <summary>{i+1}. {title}<small>{fields.length}</small></summary>
      {id==='G7'&&<p>仅使用本机行情。{active||`候选 ${plan.names.join(' / ')||'无'} · 缺 ${plan.missing.join(' / ')||'无'}`}。缺同刻 K 线时不推断背离。</p>}
      {id==='G1'&&<p>本机美股时区为纽约。PO3 在最新 K 线右侧绘制，向左拖动图表可留出更多空间。</p>}
      {id==='G3'&&<p>单笔风险用于标注，不连接交易账户。TP1 达成后按入场价保护。</p>}
      {id==='G0'&&<p>虚线仅推演交易时钟，不生成未来价格或信号。Nano 在 5 分钟及以下显示。</p>}
      {fields.map(f=>{
        const [key,label,initial,opt,max,step]=f as readonly [keyof Settings,string,Value,(number|readonly string[])?,number?,number?];
        const value=current[key];const attrs={name:key,'aria-label':label};
        return <label key={key}><span>{label}</span>{typeof value==='boolean'?<input {...attrs} type="checkbox" checked={value} onChange={e=>set(key,e.target.checked)}/>:
          typeof value==='number'?<input {...attrs} type="number" min={Number(opt)} max={max} step={step??1} key={`${key}:${reset}`} defaultValue={value}
            onChange={e=>{const v=e.target.valueAsNumber;if(Number.isFinite(v)&&v>=Number(opt)&&v<=(max??Infinity))set(key,v);}}
            onBlur={e=>{e.target.value=String(settings.get()[key]);}}/>:
          Array.isArray(opt)?<select {...attrs} value={value} onChange={e=>set(key,e.target.value)}>{opt.map(t=><option key={t}>{t}</option>)}</select>:
          String(initial).startsWith('#')?<span className="aio-color">{value}<input {...attrs} type="color" value={value} onChange={e=>set(key,e.target.value.toUpperCase())}/></span>:
          <input {...attrs} placeholder="自动匹配" value={value} onChange={e=>set(key,e.target.value)}/>}</label>;
      })}</details>)}</main></div>
    <footer><button onClick={()=>{settings.set({...defaults});setReset(reset+1);}}>恢复默认 (Defaults)</button><span className="spacer"/><button onClick={()=>finish(false)}>取消 (Cancel)</button><button className="confirm" onClick={()=>finish(true)}>确定 (OK)</button></footer>
  </dialog>,document.body);
}
