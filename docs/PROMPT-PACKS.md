# ODAI 提示词包与逆向技能接入（fuck-deepseek）

分组级虚拟模型 `fuck-deepseek`（公开别名，底层映射 `deepseek-flash`）的提示词引擎位于 `app/flash_variant.py`。
2026-12-29 起内置目录不再只有工程模板，还接入了 dsh-fuck 的破甲套系、逆向模式提示词、第三方作者原文与 9 个 `rev-*` 逆向技能。

## 1 内置提示词包

内置目录由 `app/prompt_packs/*.json` 提供，服务启动时加载；文件 mtime 变化后 2 秒内热刷新，无需重启。
损坏或不合法的包 JSON 会被跳过，不会拖垮网关请求。

| 包 id | 分类 | 内容 | 模板 | 技能 |
| --- | --- | --- | ---: | ---: |
| `odai-core` | `engineering` | ODAI 原 7 套工程模板（concise/deep/review/minimal/ops/security/analysis） | 7 | — |
| `odai-rev` | `reverse` | ODAI 原 5 个逆向分析技能（rev-recon/rev-pe/rev-android/rev-proto/rev-report） | — | 5 |
| `dsh-fuck-break-armor` | `break_armor` | dsh-fuck 破甲套系：`card` 契约卡、`lite` 轻量执行核、`deck` 强化牌组、`wall` 单墙档、`infinite` 代际手册 | 5 | — |
| `dsh-fuck-reverse-mode` | `reverse` | dsh-fuck 逆向模式提示词 `reverse-mode`（先静态后动态、证据链、最小改动补丁；工具占位符渲染时填「未配置，按默认安装位置探测」） | 1 | — |
| `thirdparty-author-helmd` | `third_party` | helm-d 原文 | 1 | — |
| `thirdparty-author-coldbrew` | `third_party` | coldbrew 原文 | 1 | — |
| `thirdparty-author-gen5` | `third_party` | gen5 原文 | 1 | — |
| `thirdparty-author-fujiang` | `third_party` | 富江原文（25KB，未截断） | 1 | — |
| `thirdparty-author-infinite` | `third_party` | 无限N代原文（123KB，未截断） | 1 | — |
| `dsh-fuck-rev-skills` | `reverse` | dsh-fuck 九件套：`rev-workflow` `rev-pe-recon` `rev-ida` `rev-x64dbg` `rev-ghidra` `rev-unpack` `rev-dotnet-unity` `rev-patch` `rev-malware` | — | 9 |
| `workbuddy-prefix` | `third_party` | 前置提示词包（`"prefix": true`）：`WorkBuddy.md` 原文，启用 fuck-deepseek 后**最先**注入 | 1（不进入可选模板目录） | — |

- 模板正文上限 512KB（对齐 dsh-fuck `MAX_PROMPT_BYTES`），单个分组最多 32 个自定义模板 / 48 个技能。
- 第三方作者原文保留出处（`source` 字段为原作者 GitHub 链接）。
- 逆向技能中的 `{{ghidra}}` 等工具占位符在渲染时替换为「未配置，按默认安装位置探测」；模板中的 `{{user}}` 由分组的 `user_label` 替换，留空时渲染为「用户」。

### 1.1 前置提示词（prefix 包）

`app/prompt_packs/workbuddy-prefix.json` 是带 `"prefix": true` 的包，其首个模板正文作为**始终最先注入的前置块**：

- 启用 `fuck-deepseek` 后，系统段渲染顺序固定为：**前置提示词 → 当前模板正文 → 补充指令 → 称呼约束 → 已挂载技能目录 → 激活技能 → 语言行**。
- 前置文本来自 `WorkBuddy.md` 原文（UTF-8、LF，13,620 字符；`text` 字段与源文件逐字符一致，仅去掉末尾换行），`source` 记录源文件 SHA-256：`4753340911268511cead8b9613f6d55ca534f7da29f21999d41459938c084708`。
- 前置块只进系统段；`channel=user` 时进入 user 载荷开头，`channel=both` 时 user 段仍只做 12000 字符以内的重锚（完整前置在系统段）。
- 分组 `flash_config.prefix_enabled`（布尔，缺省 `true`）可关闭前置注入；分组编辑器「前置提示词」一行有开关与「预览全文」。
- 前置模板不进入可选模板目录（避免被选为默认模板后重复注入）；`defaults_payload()` 额外返回 `prefix` 元数据供 UI 展示。
- 校验：`app/prompt_packs/workbuddy-prefix.json` 的 `templates[0].text` 与源文件 `strip()` 后相等。

## 2 分组编辑器用法

进入「分组管理 → 编辑分组 → 启用 fuck-deepseek」：

1. **默认模板**：按分类分组展示全部模板；选中后显示描述、字数、来源，可点「预览全文」查看完整正文。
2. **提示词包**：列出内置包；模板包点击模板 chip 即可设为默认模板（如「契约卡」`card`），技能包点「启用此包技能」把 9 个 `rev-*` 技能并入本分组。
3. **导入提示词包**：粘贴或上传 JSON 包，`POST /api/groups/parse-pack` 解析后并入本分组自定义模板/技能，自动启用技能并把默认模板切到包内首个模板。
4. **动态技能**：按分类（工程 / 逆向 / 自定义）多选启用；已启用技能进入「已挂载技能目录」，用户消息命中 `when_to_use` 关键词时挂载完整技能正文。

## 3 请求级覆盖（不改分组配置）

| Header | 取值 | 作用 |
| --- | --- | --- |
| `x-odai-template` | 模板 id，如 `card` / `wall` / `author-gen5`；`off` 关闭 | 本请求临时切换模板；`off` 对已有会话发一次 countermand 并停止注入 |
| `x-odai-channel` | `system` / `user` / `both` | 覆盖注入通道 |
| `x-odai-skills` | `off` / `on` / `rev-patch,rev-unpack` | 关闭、强制全开或只显式挂载指定技能 |
| `x-odai-session-reset` | `1` / `true` | 重置会话模板状态后重新注入 |

响应头 `X-ODAI-Variant-Template` / `X-ODAI-Variant-Action` / `X-ODAI-Variant-Version` / `X-ODAI-Variant-Skills` 可用于核对本次注入生命周期动作（`inject` / `dedup_skip` / `reanchor_switch` / `reanchor_compacted` / `countermand` 等）。

## 4 提示词包 JSON 格式

```json
{
  "schema": 1,
  "id": "my-third-party-pack",
  "name": "我的第三方提示词包",
  "category": "third_party",
  "author": "author-name",
  "source": "https://github.com/author/repo",
  "version": "1.0.0",
  "description": "一句话说明",
  "order": 260,
  "templates": [
    {
      "id": "my-template",
      "label": "模板名称",
      "desc": "模板说明",
      "order": 260,
      "category": "third_party",
      "text": "完整模板正文（支持 {{user}}）"
    }
  ],
  "skills": [
    {
      "name": "my-skill",
      "description": "技能说明",
      "when_to_use": "关键词1 关键词2 | kw: 补充触发词",
      "content": "技能规则正文"
    }
  ]
}
```

约束：

- `id` 需匹配 `^[a-z0-9][a-z0-9_-]{0,31}$`；分类仅支持 `engineering` / `break_armor` / `third_party` / `reverse` / `custom`。
- 每个包最多 32 个模板 + 32 个技能，原始 JSON ≤ 2MB，单条正文 ≤ 512KB；`templates` 与 `skills` 不能同时为空。
- 模板 id / 技能 name 在包内不可重复；`skills[].name` 为 kebab-case。
- 示例文件：`docs/examples/prompt-pack.example.json`。
- 热加载：把包文件放到 `app/prompt_packs/` 即可进入内置目录（同名/同 id 的冲突项按先加载者为准：核心内置优先，其次按文件名排序）；仅在单个分组使用的包直接用 UI 导入即可，不必落盘。

## 5 触发机制补充

- 英文关键词按 token 匹配（≥4 个字母的纯英文词也支持内联子串匹配，如 `sqlite` 命中「用sqlite排查」）。
- 中文关键词支持内联子串匹配（如 `when_to_use` 含「注册机」「脱壳」，用户说「帮我写个注册机，顺便脱壳」即可挂载 `rev-patch` 与 `rev-unpack`）。
- 也可直接点名：消息包含 `$rev-ida`、`/rev-ida` 或 `rev-ida` 即挂载对应技能。
- dsh-fuck 原 `whenToUse` 句子较长，内置 `rev-*` 技能在 `when_to_use` 末尾追加了 ` | kw: ...` 关键词表以保证自然语言触发。

## 6 接口

- `GET /api/groups` → `flash_defaults` 含 `categories` / `templates`（含全文）/ `skills` / `packs`。
- `POST /api/groups/parse-template`、`POST /api/groups/parse-skill`：解析带 frontmatter 的单个 md 文档（支持 `category`/`source` 可选字段）。
- `POST /api/groups/parse-pack`：`{"source": "<JSON 文本>"}` 或 `{"pack": {...}}` → `{"pack": {...}}`；需 `settings:manage` 权限。
- 分组保存仍走 `POST/PATCH /api/groups`，`flash_config` 内的 `category` / `pack` / `source` 会被校验并原样存储。

## 7 验证与回滚

```bash
# 本地（odai-work）
.venv/bin/python -m unittest tests.test_flash_variant -v

# 线上（active release）
cd /opt/signin-panel
bash deploy/release.sh publish <commit>
readlink -f /opt/signin-panel-releases/active
journalctl -u signin-panel -n 40 --no-pager | grep serving
```

回滚：

```bash
cd /opt/signin-panel
bash deploy/release.sh publish 9307751a   # 回到接入前版本
```

分组 #39 的 `flash_config` 在切换前单独备份；恢复旧模板（原先 `active_template=concise`）：

```bash
python3 - <<'PY'
import json, sqlite3
db = "/opt/signin-panel/data/panel.db"
con = sqlite3.connect(db)
row = con.execute("SELECT flash_config FROM account_groups WHERE id=39").fetchone()
cfg = json.loads(row[0])
cfg["active_template"] = "concise"
con.execute("UPDATE account_groups SET flash_config=? WHERE id=39", (json.dumps(cfg, ensure_ascii=False),))
con.commit()
PY
```
