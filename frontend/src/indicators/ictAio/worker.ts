// MPL-2.0 · ICT-AIO v21.2 © ICT_ES_NQ_Quant_Research_Lab
import { compute, liveScene, type LiveRequest } from './engine';
let lastKey = '';
let confirmed: ReturnType<typeof compute> = null;
self.onmessage = ({data}:MessageEvent<LiveRequest>) => {
  try {
    const bars = data.bars.slice(0, data.confirmedCount);
    const cutoff = bars[bars.length - 1]?.time ?? -Infinity;
    const peers = Object.fromEntries(Object.entries(data.peers).map(([ticker, list]) => [ticker, list.filter(b => b.time <= cutoff)]));
    const request = { ...data, bars, peers };
    const key = JSON.stringify(request);
    if (key !== lastKey) {
      confirmed = compute(request);
      lastKey = key;
    }
    const scene = data.confirmedCount === data.bars.length ? confirmed : liveScene(compute(data), confirmed);
    self.postMessage({ scene });
  }
  catch(error) { self.postMessage({ error:String(error) }); }
};
