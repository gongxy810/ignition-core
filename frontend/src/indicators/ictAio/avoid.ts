/** 共振标签避让（纯函数）。矩形一律为左上角 + 宽高，单位 CSS 像素。 */
export interface Rect { x:number; y:number; w:number; h:number }
export const overlaps=(a:Rect,b:Rect,gap=2)=>a.x<b.x+b.w+gap&&a.x+a.w+gap>b.x&&a.y<b.y+b.h+gap&&a.y+a.h+gap>b.y;
/**
 * 从 tipY 外侧开始，沿 dir（1 = 向下 / 多头，-1 = 向上 / 空头）每次顺移 h + 6px，直到与所有障碍不重叠。
 * 超出 [top, bottom] 仍放不下 → null（由调用方改用更短的标签，绝不压在别的元素上）。
 */
export function placeOutside(x:number,tipY:number,w:number,h:number,dir:1|-1,obstacles:readonly Rect[],top:number,bottom:number,gap=8):Rect|null {
  const step=h+6;
  for(let y=dir>0?tipY+gap:tipY-gap-h;dir>0?y+h<=bottom:y>=top;y+=dir*step){
    const r={x,y,w,h};
    if(y>=top&&y+h<=bottom&&!obstacles.some(o=>overlaps(r,o)))return r;
  }
  return null;
}
