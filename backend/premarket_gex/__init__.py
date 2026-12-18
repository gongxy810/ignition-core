"""盘前 GEX 扫描：09:12 ET 起用 OpenD 快照（不占订阅额度）抓 35 只标的的单一最近到期期权链，
09:15 算出 GEX 结构、埋伏计划卡片、TradingView 画线配置，落盘并推送 Discord。

- fetcher：OpenD 抓取（与 8765 共享同一连接与 get_option_chain 限频器）
- calculator：BS Gamma 重算、GEX、7 类节点、环境 / 波动 / Wall 邻近分层（纯函数）
- planner：飞升 / 下坠雷达、条件偏向、埋伏卡片、6 类分支（纯函数）
- tvconfig / report / discord_pusher：输出
- service：8765 内的调度与接口；runner：命令行（python -m premarket_gex.runner）
"""
