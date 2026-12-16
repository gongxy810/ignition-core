// MPL-2.0 · ICT-AIO v21.2 © ICT_ES_NQ_Quant_Research_Lab
import { compute, type Request } from './engine';
self.onmessage = ({data}:MessageEvent<Request>) => {
  try { self.postMessage({ scene:compute(data) }); }
  catch(error) { self.postMessage({ error:String(error) }); }
};
