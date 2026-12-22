# 中转应用清单：入口可以合并，账户类型不要合并

适用基线：ODAI 发布版 `1968541` 的应用、前端和网关代码。本文只盘点实现，不统计实际用户或断言某个站点已支持某项协议。

## 已注册的中转类型

| 分类 | 现有 app ID | 内部行为 |
| --- | --- | --- |
| New API 家族（11） | `newapi`、`oneapi`、`veloera`、`donehub`、`onehub`、`anyrouter`、`agentrouter`、`wong`、`rixapi`、`superapi`、`shellapi` | 共用 New API 账户协议；各变体仍有自己的账户标头和签到路径优先级。令牌额度、站点单位及定价是可选数据，不是 OD 钱包。 |
| VoAPI（1） | `voapi` | 有独立的账户、余额与签到适配；不是给 New API 换个图标。 |
| Sub2API（1） | `sub2api` | 有自己的额度和签到解析；压缩探测默认走原生 Responses。网关非流式和流式的处理分支与其他 relay 不同，因此不能把 ID 改成 newapi。 |

这 13 类复用中转的模型目录和候选 Key 选择逻辑，不等于每个站点都支持所有消息协议。能列模型不代表可用 Responses、工具调用或压缩。官方 OpenAI 项目 Key 与 ChatGPT 订阅 OAuth 是独立接入，不应触发中转站的余额／签到探测。

## 对界面的建议

- **新增中转账户**：默认显示「New API」「Sub2API」。将其余 11 种放在「更多中转类型」，并保留按原名称或 ID 搜索、新建和编辑。无需为 vm2api、CPA 临时注册品牌专属 ID。
- **已有账户**：按保存的 app ID 打开原编辑器。打开、改备注、保存均不迁移类型、路由、组绑定、已选 Key、历史用量或图标。
- **只改选择器，不改全局列表**：账户列表、设置范围、历史记录和分组授权仍接收完整应用注册表。第三方若只兼容数据调用接口，不应默认启用站点登录、签到或额度查询。
- **验收**：空搜索显示两种推荐；搜索 `voapi` 或 `veloera` 仍可新建对应类型。对这两种旧账户改备注，断言序列化 ID 和组绑定不变。关闭余额接口时仍应能使用已授权的数据面；额度显示未知。此处列的是验收标准，不是已完成测试。

源码定位：`app/db.py` 的 `NEWAPI_FAMILY_APPS`、`RELAY_APPS`；`app/providers.py` 的 `_RELAY_VARIANT_SPECS` 与各类型的账户/签到分支；`app/chat.py` 的 `probe_relay_key_meta`、`relay_route_candidates`、`compact_endpoint`；`app/gateway_api.py` 的流式与非流式上游选择；`frontend/src/AccountEditor.jsx` 的 `filteredApps`。不以分支名称推断外部站点的实际能力。
