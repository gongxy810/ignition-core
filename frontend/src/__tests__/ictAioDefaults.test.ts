// @vitest-environment jsdom
import { beforeEach, describe, expect, it } from 'vitest';
import { CLEAN_OFF, STORE_KEY, defaults, load } from '../indicators/ictAio/inputs';

describe('ICT-AIO 默认：五层 QT 贴底色带、HTF 上两级横盘箱体关闭', () => {
  beforeEach(() => localStorage.clear());
  it('全新用户默认关；保留的箱体 / 文字 / 其他开关不变', () => {
    expect(defaults).toMatchObject({ showQtBottomBar: false, showHtfRange: false, showBrkPin: true, showMacroBoxes: false });
    expect(load()).toMatchObject({ showQtBottomBar: false, showHtfRange: false });
  });
  it('已保存过旧设置（两项仍为开）只迁移一次，之后手动开启的不再被覆盖', () => {
    localStorage.setItem(STORE_KEY, JSON.stringify({ showQtBottomBar: true, showHtfRange: true, showBrkPin: false }));
    const first = load();
    expect(first).toMatchObject({ showQtBottomBar: false, showHtfRange: false, showBrkPin: false });   // 其他自定义项保留
    localStorage.setItem(STORE_KEY, JSON.stringify({ ...first, showQtBottomBar: true }));               // 用户之后手动打开
    expect(load()).toMatchObject({ showQtBottomBar: true, showHtfRange: false });
  });
  it('净图迁移：旧配置一次性关掉 9 个画面开关，其余不动；之后手动打开的不再被覆盖', () => {
    localStorage.setItem(STORE_KEY, JSON.stringify({ ...defaults, ...Object.fromEntries(CLEAN_OFF.map((k) => [k, true])), showHtfCisd: false, minConfScore: 4 }));
    for (const k of ['off-qtbar-htfrange-v1', 'on-box-macro-m5cisd-v1']) localStorage.setItem(`${STORE_KEY}:${k}`, '1');   // 老用户：前两次迁移已做过
    const first = load();
    for (const k of CLEAN_OFF) expect(first[k], k).toBe(false);
    expect(first).toMatchObject({ showHtfCisd: false, minConfScore: 4, showConfBadges: true, showMtfRange: true, showJudasPin: true, showBrkPin: true });
    localStorage.setItem(STORE_KEY, JSON.stringify({ ...first, showHtfSmt: true }));
    expect(load()).toMatchObject({ showHtfSmt: true, showLtfSmt: false });
  });
});
