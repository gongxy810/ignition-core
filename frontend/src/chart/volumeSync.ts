/**
 * Volume 副图的增删决策（纯函数，便于单测）。
 * - 无量标的（has_volume=false，如 SPX）且图上有 Volume → remove，并记住是我们移除的。
 * - 有量标的、之前被我们自动移除、当前图上没有 → add。
 * - 用户手动删掉的（autoRemoved=false）不自动加回。
 */
export type VolumeAction = 'remove' | 'add' | 'none';

export function volumeAction(hasVol: boolean, present: number, autoRemoved: boolean): VolumeAction {
  if (!hasVol && present > 0) return 'remove';
  if (hasVol && autoRemoved && present === 0) return 'add';
  return 'none';
}
