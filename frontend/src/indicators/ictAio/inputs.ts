// MPL-2.0 https://mozilla.org/MPL/2.0/ · ICT-AIO v21.2 © ICT_ES_NQ_Quant_Research_Lab
export const STORE_KEY = 'ignition-ict-aio-v212';
const sizes = ['极简微字','小','标准','大'];
const weights = ['标准','加粗'];
const lines = ['───','- - -','····'];
const zonePos = ['框外右侧','右走廊对齐','框外上方','框外下方','框内靠右','隐藏文字'];
export type Value = number | string | boolean;
type Field = readonly [string,string,Value,(number | readonly string[] | undefined)?,number?,number?];
export const groups = [
  ['G1','全局设置 · 多根高周期 K 线 PO3',[
    ['cleanMode','极简净图模式',false],['rightPad','右走廊留白 K 数',8,4,35],['tzMode','时区','America/New_York',['America/New_York','UTC-5 (EST)','UTC-4 (EDT)','交易所时区']],['calcBars','回看 K 线数',4200,500,4850],
    ['hudPosIn','决策面板位置','右下角',['右下角','右上角','左上角','隐藏']],['mainFontIn','面板字号','小',['小','标准','大']],['boldModeIn','字重','标准字重',['标准字重','全局加粗']],
    ['show4hGauge','右侧多根高周期 K 线 PO3',false],['po3Tf1In','第一组周期','自动上一级',['自动上一级','M5','M15','H1','H4','1D']],['po3Cnt1','第一组数量',5,1,12],
    ['showPo3Tf2','叠加更高周期第二组',true],['po3Tf2In','第二组周期','自动上两级',['自动上两级','M15','H1','H4','1D']],['po3Cnt2','第二组数量',4,1,10],
    ['colPo3Bull','阳线色','#26A69A'],['colPo3Bear','阴线色','#EF5350'],['colPo3Wick','影线色','#475569'],['po3BarW','K 线宽',2,1,4],['po3RightOff','右偏移',12,4,40],
  ]],
  ['G2','多维共振提示 · 开盘双指双扫 / 单扫',[
    ['showConfBadges','多维拐点共振提示',true],['colConfBullIn','共振多头色','#047857'],['colConfBearIn','共振空头色','#D97706'],['minConfScore','最低共振评分',3,3,5],
    ['confSymIn','共振图案','★ 星标',['★ 星标','◆ 菱标','⚡ 闪电','● 圆点']],['confTxtMode','文本模式','图标+共振明细',['图标+共振明细','图标+简短提示','仅大图标']],['confFontIn','共振字号','标准',sizes],['confBoldMode','共振粗细','加粗',weights],
    ['enableDualSweep','双指双扫同向与单扫不跟随',true],['dualSwScope','双扫时段','开盘黄金窗(08:00-11:30)',['开盘黄金窗(08:00-11:30)','美盘全时段(08:00-16:00)','全天24h关键池']],['colDualContIn','双扫顺势色','#0284C7'],['colSingleRevIn','反转色','#DC2626'],
    ['dualSwPosIn','提示位置','K线针尖外侧',['K线针尖外侧','右走廊对齐']],['dualSwFontIn','双扫字号','标准',sizes],['dualSwBoldMode','双扫粗细','加粗',weights],
  ]],
  ['G3','保守阶梯 Auto RR · TP1 保本 + TP2 目标',[
    ['enableAutoRr','保守阶梯 Auto RR',true],['colRrWinIn','盈利区（透明度 90%）','#10B981'],['colRrLossIn','风险区（透明度 90%）','#F43F5E'],['rrLineWidth','入场线宽',2,1,4],
    ['rrSessionMode','时段','美盘核心(08:30-15:45)',['美盘核心(08:30-15:45)','美盘+伦盘(02-05&08:30-15:45)','黄金Macro(08:50-11:30&13:15-15:45)','全时段']],['tp1RatioIn','TP1 (R)',1,.6,1.6,.1],['minRrTarget','最小 TP2',1.4,1.1,2.4,.1],['maxRrTarget','封顶 TP2',2,1.5,3.5,.1],
    ['rrTxtPosIn','RR 文本位置','框外右侧',['框外右侧','右走廊对齐','框外上下方','隐藏文字']],['rrFontIn','字号','小',sizes],['rrBoldMode','粗细','加粗',weights],['colRrTxtIn','文本色','#047857'],
    ['rrGateMode','门控策略','HTF顺势+Q4禁追锁',['HTF顺势+Q4禁追锁','仅HTF顺势门控','宽松全信号']],['rrMaxHoldBars','最大存活 K 数',50,15,150],['riskUsd','单笔风险 $',500,50,undefined,.01],
  ]],
  ['G4','FVG · iFVG 与跳空缺口',[
    ['showM2Fvg','M2 FVG / iFVG',false],['showM3Fvg','M3 FVG / iFVG',false],['showM5Fvg','M5 FVG / iFVG',false],
    ['showCurTfFvg','LTF 当前周期 FVG',false],['colLtfFvgBull','LTF 多头色','#60A5FA'],['colLtfFvgBear','LTF 空头色','#94A3B8'],['ltfZoneFontIn','LTF 字号','小',sizes],['ltfZoneBoldIn','LTF 粗细','标准',weights],
    ['showLtfIfvg','LTF 反转 iFVG',false],['colLtfIfvgIn','LTF iFVG 色','#A855F7'],['showLtfDispFvg','连续未回补缺口融合升维',false],['showHtfFvg','HTF 高周期 FVG（M15 及以上）',true],['colFvgBullIn','HTF 多头色','#2563EB'],['colFvgBearIn','HTF 空头色','#475569'],['zoneFontIn','HTF 字号','小',sizes],['zoneBoldMode','HTF 粗细','加粗',weights],
    ['showHtfIfvg','HTF 反转 iFVG',true],['colIfvgIn','HTF iFVG 色','#7E22CE'],['zoneBorderW','边框宽',0,0,3],['zoneBorderSt','边框线型','····',lines],
    ['showFirst930','09:30 1st FVG / iFVG',false],['colFirst930In','首缺口色','#DB2777'],['colFirst930Inv','首反转色','#059669'],['first930Rule','开盘规则','含09:30开盘位移K',['含09:30开盘位移K','09:32起纯RTH三柱']],
    ['fvgFillMode','回补过滤','仅未回补(Unfilled)',['仅未回补(Unfilled)','回补即止(复盘模式)']],['zoneCeStyle','CE 中轴','····',['····','- - -','───','隐藏']],['unfTranspIn','透明度 %',88,76,95],['rGapRatio','最小 ATR 比',.14,.05,.50,.01],['zoneTxtPosIn','文本位置','框外右侧',zonePos],['zoneColMode','文本配色模式','跟随缺口同色',['跟随缺口同色','统一自定义色']],['colZoneTxtIn','自定义文本色','#334155'],
    ['showPriceGaps','跳空缺口 NWOG / NDOG / RTH',true],['gapModeIn','缺口模式','开盘+盘中K线真跳空',['开盘+盘中K线真跳空','含VI实体跳空','仅NWOG/NDOG/RTH开盘']],['colGapBullIn','向上跳空色','#0D9488'],['colGapBearIn','向下跳空色','#E11D48'],['gapFontIn','跳空字号','小',sizes],['gapBoldMode','跳空粗细','加粗',weights],['minGapAtrIn','最小跳空 ATR 比',.14,.04,.80,.01],['gapFillMode','跳空回补过滤','仅未完全回补',['仅未完全回补','回补即止(保留当日)']],
  ]],
  ['G5','关键价格水平 · 流动性与 R/EQH·L',[
    ['showSwingLiq','HTF 高周期 / 跨日显性流动性',true],['colBslIn','HTF BSL','#BE123C'],['colSslIn','HTF SSL','#1D4ED8'],['liqMajorSt','主线型','───',lines],['liqMajorW','主线宽',1,1,4],['liqFontIn','HTF 字号','小',sizes],['liqBoldMode','HTF 粗细','加粗',weights],
    ['liqFmtMode','价格格式','标准固定格式(PDH | Day | 价)',['标准固定格式(PDH | Day | 价)','极简竖线(PDH | 价)','价格前置(价 [TF] BSL)']],['liqTxtPosIn','文本位置','右走廊对齐',['右走廊对齐','线端外右侧','线上方靠右','隐藏文字']],['showIntraWeek','PWH / PWL / MonH / MonL',true],
    ['showPdrSess','LTF 盘中与时段流动性',true],['colLtfBslIn','LTF BSL','#E11D48'],['colLtfSslIn','LTF SSL','#3B82F6'],['liqMinorSt','次线型','····',lines],['ltfLiqFontIn','LTF 字号','小',sizes],['ltfLiqBoldIn','LTF 粗细','标准',weights],
    ['showKeyOpens','关键开盘价',true],['openSetMode','开盘价组合','Midnight+09:30+08:30',['Midnight+09:30+08:30','Midnight+09:30','仅Midnight']],['colMidnightIn','Midnight 色','#334155'],['colOpen930In','09:30 色','#B45309'],
    ['showM5EqHl','M5 EQH / EQL / REQH / REQL',false],
    ['showEqHl','HTF 平齐流动性',false],['colEqIn','HTF 等高低色','#0F766E'],['eqStyleIn','连线线型','───',lines],['eqWidthIn','连线宽度',1,1,3],['eqFontIn','HTF 等高低字号','小',sizes],['eqBoldMode','HTF 等高低粗细','加粗',weights],['showLtfEqHl','LTF 平齐流动性',false],['colLtfEqIn','LTF 等高低色','#14B8A6'],['ltfEqFontIn','LTF 等高低字号','小',sizes],['ltfEqBoldIn','LTF 等高低粗细','标准',weights],['reqTolAtr','平齐容差 ATR',.30,.10,.65,.01],['eqTxtPosIn','R/EQH·L 文本位置','线端外右侧',['线端外右侧','连线上下居中','起点外侧','隐藏文字']],
    ['showSweepLines','未破极值 Sweep 猎杀连线',false],['colSweepHiIn','高点扫池色','#BE123C'],['colSweepLoIn','低点扫池色','#047857'],['sweepStyleIn','猎杀线型','····',lines],['sweepWidthIn','猎杀线宽',1,1,4],
  ]],
  ['G6','渐进确认 CISD · 右延防遮挡',[
    ['showM2Cisd','M2 CISD',false],['showM3Cisd','M3 CISD',false],['showM5Cisd','M5 CISD',false],
    ['showLtfCisd','LTF 当前周期 CISD',false],['colLtfCisdBull','LTF 多头色','#3B82F6'],['colLtfCisdBear','LTF 空头色','#E11D48'],['ltfCisdStyleIn','LTF 线型','───',lines],['ltfCisdWidthIn','LTF 线宽',1,1,4],['ltfCisdFontIn','LTF 字号','小',sizes],['ltfCisdBoldIn','LTF 粗细','标准',weights],['ltfCisdRightOff','LTF 右延 K 数',5,2,35],
    ['showHtfCisd','HTF 多维 CISD（M15 及以上）',true],['colCisdBullIn','HTF 多头色','#1D4ED8'],['colCisdBearIn','HTF 空头色','#BE123C'],['cisdStyleIn','HTF 线型','───',lines],['cisdWidthIn','HTF 线宽',2,1,4],['cisdFontIn','HTF 字号','标准',sizes],['cisdBoldMode','HTF 粗细','加粗',weights],['htfCisdRightOff','HTF 右延 K 数',9,3,45],['cisdTxtPosIn','文本位置','线端外右侧',['线端外右侧','线上/下方靠右','隐藏文字']],['showInvalidCs','保留历史已完结 CISD',false],['cisdMinSwingR','波段灵敏度',.22,.10,.80,.01],
  ]],
  ['G7','四指数 SMT 背离',[
    ['smtPairMode','对照指数','四指(ES·NQ·YM·RTY)',['四指(ES·NQ·YM·RTY)','三指(+YM)','双指(ES↔NQ)']],['smtTxtPosIn','文本位置','连线外上下方',['连线外上下方','终点针尖外','起点针尖外','隐藏文字']],['customPeer1','自定义本地合约 1',''],['customPeer2','自定义本地合约 2',''],
    ['showLtfSmt','LTF 低周期 SMT',false],['colLtfSmtBear','LTF 空头色','#F59E0B'],['colLtfSmtBull','LTF 多头色','#3B82F6'],['ltfSmtStyleIn','LTF 线型','───',lines],['ltfSmtWidthIn','LTF 线宽',1,1,4],['ltfSmtFontIn','LTF 字号','小',sizes],['ltfSmtBoldIn','LTF 粗细','标准',weights],
    ['showHtfSmt','HTF 高周期 SMT',false],['colSmtBearIn','HTF 空头色','#D97706'],['colSmtBullIn','HTF 多头色','#1D4ED8'],['smtStyleIn','HTF 线型','───',lines],['smtWidthIn','HTF 线宽',2,1,4],['smtFontIn','HTF 字号','标准',sizes],['smtBoldMode','HTF 粗细','加粗',weights],
  ]],
  ['G8','AMT × ICT 横盘箱体',[
    ['showMtfRange','LTF 当前周期箱体',true],['colRngBoxIn','箱体色','#F59E0B'],['rngBorderSt','线型','- - -',lines],['rngBorderW','线宽',1,1,4],['rngTxtSzIn','LTF 字号','小',sizes],['rngBoldMode','LTF 粗细','标准',weights],['colRngTxtIn','标题色','#92400E'],['rngTxtPosIn','标题位置','框外上方靠右',['框外上方靠右','框外下方靠右','框外右侧','仅显突破与诱导','隐藏文字']],
    ['showHtfRange','HTF 上两级横盘箱体',false],['colHtfRngIn','HTF 颜色','#0284C7'],['htfRngW','HTF 线宽',2,1,4],['htfRngFontIn','HTF 字号','小',sizes],['htfRngBoldIn','HTF 粗细','加粗',weights],['rngHistMode','历史保留','保留当日已完成箱体',['保留当日已完成箱体','仅显示当前进行中']],
    ['showJudasPin','破位回收与刺破诱导',true],['colJudasBearIn','诱导空头色','#DC2626'],['colJudasBullIn','诱导多头色','#059669'],['judasFontIn','诱导字号','小',sizes],['judasBoldMode','诱导粗细','加粗',weights],['showBrkPin','箱体突破文字',true],['brkPosIn','突破位置','突破K线上下方',['突破K线上下方','箱体外右侧']],['colBrkBullIn','突破多头色','#047857'],['colBrkBearIn','突破空头色','#BE123C'],['brkFontIn','突破字号','小',sizes],['showHtfOpenRay','4H Open 水平开盘线',false],['syncLineSt','开盘线型','- - -',lines],['syncLineW','开盘线宽',1,1,4],['colSync4hOpen','开盘线色','#B45309'],
  ]],
  ['G9','亚 / 欧 / 美盘与全时段 Macro Time',[
    ['enableAsiaSess','亚盘 20:00–00:00 ET',true],['asiaBoxMode','亚盘背景','仅高低流动性',['仅高低流动性','叠加时段背景框']],['colAsiaSess','亚盘色','#64748B'],['enableLonSess','伦敦 02:00–05:00 ET',true],['lonBoxMode','欧盘背景','仅高低流动性',['仅高低流动性','叠加时段背景框']],['colLonSess','欧盘色','#0284C7'],['enableNySess','纽约 08:30–16:00 ET',true],['nyBoxMode','美盘背景','仅高低流动性',['仅高低流动性','叠加时段背景框']],['colNySess','美盘色','#D97706'],
    ['showMacroBoxes','ICT Macro 时段框',false],['colMacroIn','Macro 边框色','#64748B'],['macroBorderSt','边框线型','- - -',lines],['showMacroLabels','Macro 文字标签',false],['macroTxtPosIn','文本位置','框外顶部居中',['框外顶部居中','框外底部居中','框外顶部靠左','框内左上','隐藏文字']],['macroFontIn','字号','小',sizes],['macroBoldMode','字重','标准',weights],['colMacroTxtIn','文本颜色','#475569'],
    ['macGrpAsia','亚盘 Macro 组',false],['mac1950','19:50–20:10 · Asia Open',true],['mac2350','23:50–00:10 · Midnight',true],['macGrpLon','欧盘 Macro 组',false],['mac0150','01:50–02:10 · London Open',true],['mac0233','02:33–03:00 · London Killzone',true],['mac0403','04:03–04:30 · London Close',true],
    ['macGrpNy','纽约 Macro 组',true],['mac0850','08:50–09:10 · NY Pre-Market',true],['mac0950','09:50–10:10 · NY Opening Bell',true],['mac1050','10:50–11:10 · NY Late Morning',true],['mac1150','11:50–12:10 · NY Lunch',true],['mac1310','13:10–13:40 · NY Afternoon',true],['mac1350','13:50–14:10 · NY PM Trend',true],['mac1515','15:15–15:45 · NY MOC Closing',true],
  ]],
  ['G0','Daye 季度理论 · QT 五层序列色带',[
    ['showQtMicro','Micro 22.5m 色带',false],['showQtNano','Nano 5.625m 色带',false],
    ['showQtBottomBar','五层时间轴贴底色带',false],['qtHistMode','历史保留','保留前1个Session+当前',['保留前1个Session+当前','保留前2个Session+当前','仅当前Session']],['qtFwdHours','提前推演（小时）',3,1,8],['qtBarFontIn','色带字号','小',sizes],['qtBarBoldMode','色带字重','加粗',weights],['qtGapPctIn','距低点 %',3.5,1,16,.1],['qtHgtPctIn','总高度 %',16,6,28,.1],['qt369Mode','高亮与提示','3-6-9高亮+实战提示',['3-6-9高亮+实战提示','仅高亮3-6-9数字和','仅显示序列号']],
    ['enableQtSsmt','季度跨季极值裂痕 SSMT',true],['ssmtStyleIn','SSMT 线型','- - -',lines],['ssmtWidthIn','SSMT 线宽',1,1,4],['colSsmtBearIn','SSMT 空头色','#9A3412'],['colSsmtBullIn','SSMT 多头色','#1E40AF'],['showTrueOpens','TSO / T90mO True Open',false],
  ]],
] as const satisfies readonly (readonly [string,string,readonly Field[]])[];
const fields: readonly Field[] = groups.flatMap(g => [...g[2]] as Field[]);
type Entry = typeof groups[number][2][number];
export type Settings = { [T in Entry as T[0]]: T[2] extends number ? number : T[2] extends boolean ? boolean : string };
export const defaults = Object.fromEntries(fields.map(([key,,v]) => [key,v])) as Settings;
export function normalize(values: Record<string, unknown>): Settings {
  const out: Record<string,Value> = {...defaults};
  for (const [k,,initial,opt,max,step] of fields) {
    const v = values[k];
    if (typeof v !== typeof initial) continue;
    if (typeof v === 'number' && Number.isFinite(v)) out[k] = Math.min(max ?? Infinity, Math.max(Number(opt),step ? v : Math.round(v)));
    if (typeof v === 'boolean') out[k] = v;
    if (typeof v === 'string' && (!Array.isArray(opt) || opt.includes(v)) && (!String(initial).startsWith('#') || /^#[\da-f]{6}$/i.test(v))) out[k] = v;
  }
  return out as Settings;
}
/** 2026-12-16：五层 QT 贴底色带与 HTF 上两级横盘箱体默认改为关闭。已保存过设置的用户只迁移一次（之后手动开启的不再覆盖）。 */
const MIGRATE_KEY = `${STORE_KEY}:off-qtbar-htfrange-v1`;
/** 2026-12-16：LTF 箱体、诱导/突破文字、Macro 标签、M5 CISD 默认恢复开启；已保存设置的用户一次性迁移。 */
const MIGRATE_ON_KEY = `${STORE_KEY}:on-box-macro-m5cisd-v1`;
/** 2026-12-16：净图默认——这些只是画面开关，关闭后照常计算并参与共振；已保存设置的用户一次性迁移，之后尊重手动修改。 */
const MIGRATE_CLEAN_KEY = `${STORE_KEY}:clean-visual-v1`;
export const CLEAN_OFF = ['showLtfSmt','showHtfSmt','showEqHl','showLtfEqHl','showM5EqHl','showSweepLines','showMacroBoxes','showMacroLabels','showM5Cisd'] as const;
export function load(): Settings {
  try {
    const raw = JSON.parse(localStorage.getItem(STORE_KEY) || '{}') as Record<string, unknown>;
    if (localStorage.getItem(MIGRATE_KEY) === null) {
      if (Object.keys(raw).length) {
        raw.showQtBottomBar = false; raw.showHtfRange = false;
        localStorage.setItem(STORE_KEY, JSON.stringify(raw));
      }
      localStorage.setItem(MIGRATE_KEY, '1');
    }
    if (localStorage.getItem(MIGRATE_ON_KEY) === null) {
      if (Object.keys(raw).length) {
        raw.showMtfRange = true; raw.showJudasPin = true; raw.showMacroLabels = true; raw.showM5Cisd = true;
        localStorage.setItem(STORE_KEY, JSON.stringify(raw));
      }
      localStorage.setItem(MIGRATE_ON_KEY, '1');
    }
    if (localStorage.getItem(MIGRATE_CLEAN_KEY) === null) {
      if (Object.keys(raw).length) {
        for (const k of CLEAN_OFF) raw[k] = false;
        localStorage.setItem(STORE_KEY, JSON.stringify(raw));
      }
      localStorage.setItem(MIGRATE_CLEAN_KEY, '1');
    }
    return normalize(raw);
  } catch { return {...defaults}; }
}
let current = load();
const listeners = new Set<() => void>();
export const settings = {
  get: () => current,
  subscribe(fn: () => void) { listeners.add(fn); return () => { listeners.delete(fn); }; },
  set(v: Settings, persist = false) {
    current = normalize(v);
    if (persist) try { localStorage.setItem(STORE_KEY,JSON.stringify(current)); } catch { /* 会话仍可用 */ }
    listeners.forEach(fn => fn());
  },
};
