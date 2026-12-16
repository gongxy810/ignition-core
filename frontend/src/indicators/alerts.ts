/** ICT 警报出口：只在界面上用 Vela 的提示（toast）显示，不接任何外部推送（followup-1206 C.2.1）。 */
type Sink = (msg: string) => void;
let sink: Sink | null = null;
export function setIctAlertSink(fn: Sink | null): void { sink = fn; }
export function emitIctAlert(msg: string): void { sink?.(msg); }
