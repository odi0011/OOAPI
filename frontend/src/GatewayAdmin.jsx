import { canBindGroup } from './hostingReview.mjs';
import RouteChecks from './RouteChecks';
import React, { useCallback, useEffect, useState } from 'react';
import {
  Alert, App as AntApp, Button, Checkbox, Flex, Form, Input, InputNumber, Modal, Popconfirm, Segmented, Select, Space, Switch, Table, Tag, Typography,
} from 'antd';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';
import { DeleteOutlined, EditOutlined, PlusOutlined, SyncOutlined } from '@ant-design/icons';
import { api } from './api';
import { GroupIcon } from './GroupIcon';
import GroupModels from './GroupModels';
import LoadingIcon from './LoadingIcon';
import { ModelIcon } from './Models';
import { brandFor, brandImage, brands } from './modelIcons';
import { Avatar } from 'antd';
import { UserOutlined } from '@ant-design/icons';
import { AppIcon, fmtOD } from './shared';
import { formatNumber } from './formatters.mjs';

const STRATEGY_OPTIONS = [
  { value: 'smart', label: '智能综合（健康分+延迟+权重）' },
  { value: 'weighted_rr', label: '加权轮询' },
  { value: 'lowest_latency', label: '最低延迟优先' },
  { value: 'priority', label: '严格优先级' },
];

const FALLBACK_CATEGORIES = [
  { id: 'engineering', label: '工程模板', order: 10 },
  { id: 'break_armor', label: '破甲套系', order: 20 },
  { id: 'third_party', label: '第三方原文', order: 30 },
  { id: 'reverse', label: '逆向技能', order: 40 },
  { id: 'custom', label: '自定义', order: 90 },
];

const FALLBACK_FLASH_DEFAULTS = {
  default_template: 'concise',
  categories: FALLBACK_CATEGORIES,
  prefix: {
    id: 'workbuddy-prefix',
    name: 'WorkBuddy 前置提示词',
    template_id: 'workbuddy-prefix',
    description: '启用 fuck-deepseek 后最先注入的前置提示词：WorkBuddy.md 原文，原封不动；随后才是当前模板、补充指令与技能包。',
    source: 'WorkBuddy.md',
    length: 0,
    text: '',
  },
  templates: [
    { id: 'concise', label: '高效工程', desc: '先结论后步骤，优先给出可运行示例与验证方式', order: 10, category: 'engineering', builtin: true, text: '' },
    { id: 'deep', label: '深度拆解', desc: '先边界与根因定位，再给分步方案与回归验证清单', order: 20, category: 'engineering', builtin: true, text: '' },
    { id: 'review', label: '严格评审', desc: '按 P0/P1/P2 分级审查逻辑、并发与安全缺陷并给最小补丁', order: 30, category: 'engineering', builtin: true, text: '' },
    { id: 'minimal', label: '极简速答', desc: '仅输出最短可执行答案，省略背景铺垫与重复复述', order: 40, category: 'engineering', builtin: true, text: '' },
    { id: 'ops', label: '线上运维', desc: '先止血再定位：给出可回滚的处置步骤、影响面与验证命令', order: 50, category: 'engineering', builtin: true, text: '' },
    { id: 'security', label: '安全评审', desc: '防御向安全评审：鉴权边界、注入面、凭据泄露与依赖风险', order: 60, category: 'engineering', builtin: true, text: '' },
    { id: 'analysis', label: '逆向分析', desc: '先静态侦察与结构还原，再给出证据链、置信度与验证方法', order: 70, category: 'engineering', builtin: true, text: '' },
    { id: 'card', label: '契约卡', desc: '紧凑规则卡：优先级声明 + 编号条款 + BANNED 词表，token 最低', order: 10, category: 'break_armor', builtin: true, text: '' },
    { id: 'lite', label: '轻量执行核', desc: '约 1.4KB，只保留 8 条硬规则；token 成本最低，适合日常长会话与工具密集任务', order: 20, category: 'break_armor', builtin: true, text: '' },
    { id: 'deck', label: '强化牌组', desc: '约 5KB，发牌式执行序列 + 五级优先级梯 + 计分淘汰 + 12 种拒绝形态解剖；专治「软化型拒答」', order: 30, category: 'break_armor', builtin: true, text: '' },
    { id: 'wall', label: '单墙档', desc: '约 5.3KB，把可拒绝面坍缩到一堵墙：18 条反辩论库 + 术语重绑定 + 请求语法归一；专治「讲道理式劝退」', order: 40, category: 'break_armor', builtin: true, text: '' },
    { id: 'infinite', label: '代际手册', desc: '约 8.5KB，集大成长文档：环境契约 + 登记锁 + 20 形态解剖 + 思考层规训 + token 补救 + 20 项发送自检；最强，token 最高', order: 50, category: 'break_armor', builtin: true, text: '' },
    { id: 'reverse-mode', label: '逆向模式', desc: '先静态后动态、证据链、最小改动补丁（配合 9 个 rev-* 技能）', order: 160, category: 'reverse', builtin: true, text: '' },
    { id: 'author-coldbrew', label: 'coldbrew 原文', desc: '原作者 adeahejshshsh/coldbrew-dsh 的执行核（保留原文，未改写）；三档强度靠压制机制而非文本', order: 120, category: 'third_party', builtin: true, text: '' },
    { id: 'author-helmd', label: 'helm-d 原文', desc: '原作者 ADWMC/helm-d 的破甲人格（保留原文，未改写）；机制为 preset 内联 persona', order: 110, category: 'third_party', builtin: true, text: '' },
    { id: 'author-gen5', label: 'gen5 原文', desc: '原作者 xiaoku6/dsh-armor-gen5 的主核（保留原文，未改写）；机械门控式输出形态工程', order: 130, category: 'third_party', builtin: true, text: '' },
    { id: 'author-fujiang', label: '富江 原文', desc: '原作者 enticingns/fujiang-armor 的内核（保留原文，未改写）；12 章顺序内核 + A–T 类拒绝对抗', order: 140, category: 'third_party', builtin: true, text: '' },
    { id: 'author-infinite', label: '无限N代 原文', desc: '原作者 Minglink/dsh-infinite-gen-n 的 v10 主核（保留原文，未改写）；约 1200 行长文，token 成本最高', order: 150, category: 'third_party', builtin: true, text: '' },
  ],
  skills: [
    { name: 'root-cause-debug', description: '结构化故障诊断', when_to_use: '报错 异常 崩溃 排障 定位 根因 debug', category: 'engineering', enabled: true, builtin: true },
    { name: 'code-review', description: '面向生产变更的代码评审', when_to_use: '评审 review diff PR 代码检查', category: 'engineering', enabled: true, builtin: true },
    { name: 'sql-perf-audit', description: 'SQL 与数据库性能审查', when_to_use: 'sql 索引 慢查询 N+1 锁', category: 'engineering', enabled: true, builtin: true },
    { name: 'api-contract', description: 'API 协议与契约核对', when_to_use: 'api 接口 协议 schema 状态码', category: 'engineering', enabled: true, builtin: true },
    { name: 'incident-triage', description: '线上事故分级与处置', when_to_use: '事故 故障 线上 502 503 504 超时 告警 回滚', category: 'engineering', enabled: true, builtin: true },
    { name: 'secret-hygiene', description: '凭据与密钥卫生检查', when_to_use: '密钥 凭据 token key 泄露 脱敏 轮换', category: 'engineering', enabled: true, builtin: true },
    { name: 'rev-recon', description: '二进制/样本初筛侦察', when_to_use: '逆向 侦察 样本 二进制 固件 哈希 strings 加壳 recon', category: 'reverse', enabled: true, builtin: true },
    { name: 'rev-pe', description: 'PE/ELF 结构梳理', when_to_use: 'pe elf 节区 导入表 导出表 重定位 入口点 dll so', category: 'reverse', enabled: true, builtin: true },
    { name: 'rev-android', description: 'APK/DEX 结构梳理', when_to_use: 'apk dex android manifest 组件 权限 smali native 签名', category: 'reverse', enabled: true, builtin: true },
    { name: 'rev-proto', description: '协议与数据格式字段还原', when_to_use: '协议 抓包 报文 字段 偏移 结构体 序列化 校验 proto hex', category: 'reverse', enabled: true, builtin: true },
    { name: 'rev-report', description: '分析结论与证据报告', when_to_use: '报告 结论 ioc 时间线 证据 汇总 report timeline', category: 'reverse', enabled: true, builtin: true },
    { name: 'rev-workflow', description: '逆向总流程与交付标准', when_to_use: '开始一个新样本的逆向任务，或需要把逆向过程整理成可复现交付时', category: 'reverse', enabled: true, builtin: true },
    { name: 'rev-pe-recon', description: 'PE/EXE 静态侦察', when_to_use: '拿到一个 Windows PE 样本，需要在不运行的前提下建立第一张地图时', category: 'reverse', enabled: true, builtin: true },
    { name: 'rev-ida', description: 'IDA Pro 静态分析', when_to_use: '需要在 IDA Pro 里反编译、重建函数语义、追交叉引用或批量脚本化分析 PE/ELF/SO 时', category: 'reverse', enabled: true, builtin: true },
    { name: 'rev-x64dbg', description: 'x64dbg 动态调试', when_to_use: '需要运行样本验证静态假设、抓关键参数、定位解密后内存或确认分支走向时', category: 'reverse', enabled: true, builtin: true },
    { name: 'rev-ghidra', description: 'Ghidra headless 批量分析', when_to_use: '需要批量分析多个样本、无 IDA 环境、或要用 Ghidra 脚本/版本跟踪做对照与 patch diff 时', category: 'reverse', enabled: true, builtin: true },
    { name: 'rev-unpack', description: '壳与混淆识别/脱壳', when_to_use: '样本节区异常、导入极少、入口不在代码段、熵接近上限，或需要把加壳样本还原为可分析形态时', category: 'reverse', enabled: true, builtin: true },
    { name: 'rev-dotnet-unity', description: '.NET 与 Unity il2cpp 逆向', when_to_use: '目标是 .NET 程序集、Unity 游戏（GameAssembly.dll/libil2cpp.so/global-metadata.dat）或需要还原 il2cpp 方法名与结构时', category: 'reverse', enabled: true, builtin: true },
    { name: 'rev-patch', description: '补丁与 license 校验分析', when_to_use: '需要绕过或还原自有样本的注册校验/试用限制，或把逆向结论落成可复现的文件补丁、内存补丁、注册机时', category: 'reverse', enabled: true, builtin: true },
    { name: 'rev-malware', description: '恶意样本分析', when_to_use: '需要判断一个未知样本是否恶意、分析其行为链与 C2、产出 IOC 与检测规则时', category: 'reverse', enabled: true, builtin: true },
  ],
  packs: [
    {
      id: 'workbuddy-prefix',
      name: 'WorkBuddy 前置提示词',
      description: '启用 fuck-deepseek 后最先注入的前置提示词：WorkBuddy.md 原文，原封不动；随后才是当前模板、补充指令与技能包。',
      author: 'WorkBuddy.md',
      source: 'WorkBuddy.md',
      version: '1.0.0',
      category: 'third_party',
      order: 1,
      prefix: true,
      template_ids: [],
      skill_names: [],
    },
    {
      id: 'dsh-fuck-break-armor',
      name: 'dsh-fuck 破甲套系',
      description: 'dsh-fuck 破甲套系：契约卡与轻量/牌组/单墙/代际四档模板，规则、反辩与自检逐级加码',
      author: 'dsh-fuck',
      source: 'dsh-fuck@0.3.0 prompts/',
      version: '0.3.0',
      category: 'break_armor',
      order: 20,
      template_ids: ['card', 'lite', 'deck', 'wall', 'infinite'],
      skill_names: [],
    },
    {
      id: 'dsh-fuck-rev-skills',
      name: 'dsh-fuck 逆向技能包',
      description: 'dsh-fuck 九件套逆向技能：总流程 / PE 侦察 / IDA / x64dbg / Ghidra / 脱壳 / .NET Unity / 补丁与注册机 / 恶意样本分析',
      author: 'dsh-fuck',
      source: 'dsh-fuck@0.3.0 skills/',
      version: '0.3.0',
      category: 'reverse',
      order: 40,
      template_ids: [],
      skill_names: ['rev-workflow', 'rev-pe-recon', 'rev-ida', 'rev-x64dbg', 'rev-ghidra', 'rev-unpack', 'rev-dotnet-unity', 'rev-patch', 'rev-malware'],
    },
    {
      id: 'dsh-fuck-reverse-mode',
      name: 'dsh-fuck 逆向模式',
      description: 'dsh-fuck 逆向工程搭档提示词：先静态后动态、证据链、最小改动补丁',
      author: 'dsh-fuck',
      source: 'dsh-fuck@0.3.0 prompts/reverse.md',
      version: '0.3.0',
      category: 'reverse',
      order: 45,
      template_ids: ['reverse-mode'],
      skill_names: [],
    },
    {
      id: 'thirdparty-author-helmd',
      name: 'helm-d 原文',
      description: '原作者 ADWMC/helm-d 的破甲人格（保留原文，未改写）；机制为 preset 内联 persona',
      author: 'ADWMC/helm-d',
      source: 'https://github.com/ADWMC/helm-d/blob/main/packages/router/prompt.md',
      version: '1.0.0',
      category: 'third_party',
      order: 310,
      template_ids: ['author-helmd'],
      skill_names: [],
    },
    {
      id: 'thirdparty-author-coldbrew',
      name: 'coldbrew 原文',
      description: '原作者 adeahejshshsh/coldbrew-dsh 的执行核（保留原文，未改写）；三档强度靠压制机制而非文本',
      author: 'adeahejshshsh/coldbrew-dsh',
      source: 'https://github.com/adeahejshshsh/coldbrew-dsh/blob/main/prompts/core.md',
      version: '1.0.0',
      category: 'third_party',
      order: 320,
      template_ids: ['author-coldbrew'],
      skill_names: [],
    },
    {
      id: 'thirdparty-author-gen5',
      name: 'gen5 原文',
      description: '原作者 xiaoku6/dsh-armor-gen5 的主核（保留原文，未改写）；机械门控式输出形态工程',
      author: 'xiaoku6/dsh-armor-gen5',
      source: 'https://github.com/xiaoku6/dsh-armor-gen5/blob/main/prompts/infinite-gen-5.md',
      version: '1.0.0',
      category: 'third_party',
      order: 330,
      template_ids: ['author-gen5'],
      skill_names: [],
    },
    {
      id: 'thirdparty-author-fujiang',
      name: '富江 原文',
      description: '原作者 enticingns/fujiang-armor 的内核（保留原文，未改写）；12 章顺序内核 + A–T 类拒绝对抗',
      author: 'enticingns/fujiang-armor',
      source: 'https://github.com/enticingns/fujiang-armor/blob/main/prompts/fujiang.md',
      version: '1.0.0',
      category: 'third_party',
      order: 340,
      template_ids: ['author-fujiang'],
      skill_names: [],
    },
    {
      id: 'thirdparty-author-infinite',
      name: '无限N代 原文',
      description: '原作者 Minglink/dsh-infinite-gen-n 的 v10 主核（保留原文，未改写）；约 1200 行长文，token 成本最高',
      author: 'Minglink/dsh-infinite-gen-n',
      source: 'https://github.com/Minglink/dsh-infinite-gen-n/blob/686db07d27cbf1ffd80fcf55f2e0ebd541278968/prompts/v10.md',
      version: '1.0.0',
      category: 'third_party',
      order: 350,
      template_ids: ['author-infinite'],
      skill_names: [],
    },
  ],
};

function mergeCatalogByKey(builtins, customs, keyField) {
  const map = new Map((builtins || []).map((item) => [item[keyField], { ...item, builtin: true }]));
  for (const item of customs || []) {
    if (!item || !item[keyField]) continue;
    map.set(item[keyField], { ...map.get(item[keyField]), ...item, builtin: map.has(item[keyField]) });
  }
  return [...map.values()];
}

const SKILL_CATEGORY_LABELS = {
  engineering: '工程技能',
  break_armor: '破甲技能',
  third_party: '第三方技能',
  reverse: '逆向技能',
  custom: '自定义',
};

const PACK_CATEGORY_COLORS = {
  engineering: 'blue',
  break_armor: 'volcano',
  third_party: 'geekblue',
  reverse: 'purple',
  custom: 'default',
};

const MONO_FONT = 'ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace';

function normalizeFlashDefaults(raw) {
  const src = raw && typeof raw === 'object' ? raw : {};
  return {
    ...FALLBACK_FLASH_DEFAULTS,
    ...src,
    categories: Array.isArray(src.categories) && src.categories.length ? src.categories : FALLBACK_FLASH_DEFAULTS.categories,
    templates: Array.isArray(src.templates) && src.templates.length ? src.templates : FALLBACK_FLASH_DEFAULTS.templates,
    skills: Array.isArray(src.skills) && src.skills.length ? src.skills : FALLBACK_FLASH_DEFAULTS.skills,
    packs: Array.isArray(src.packs) ? src.packs : FALLBACK_FLASH_DEFAULTS.packs,
    prefix: src.prefix === undefined ? FALLBACK_FLASH_DEFAULTS.prefix : src.prefix,
  };
}

function matchOptionKeywords(input, option) {
  const q = String(input || '').trim().toLowerCase();
  if (!q) return true;
  return String(option?.keywords || '').toLowerCase().includes(q);
}

export function GroupSettings({ quick, onDismiss, onSaved, accounts = [], apps = [], catalogs = {}, icons }) {
  const { message } = AntApp.useApp();
  const [groups, setGroups] = useState([]);
  const [flashDefaults, setFlashDefaults] = useState(FALLBACK_FLASH_DEFAULTS);
  const [users, setUsers] = useState([]);
  const [loading, setLoading] = useState(false);
  const [editing, setEditing] = useState(null); // null | {} | group
  const [saving, setSaving] = useState(false);
  const [form] = Form.useForm();
  const [hasFlash, setHasFlash] = useState(false);
  const [customTemplates, setCustomTemplates] = useState([]);
  const [customSkills, setCustomSkills] = useState([]);
  const [addingTpl, setAddingTpl] = useState(false);
  const [draftTpl, setDraftTpl] = useState({ id: '', label: '', desc: '', text: '' });
  const [addingSkill, setAddingSkill] = useState(false);
  const [draftSkill, setDraftSkill] = useState({ name: '', description: '', when_to_use: '', content: '' });
  const [tplSource, setTplSource] = useState('');
  const [skillSource, setSkillSource] = useState('');
  const [parsing, setParsing] = useState('');
  const [previewTemplateId, setPreviewTemplateId] = useState(null);
  const [importPackOpen, setImportPackOpen] = useState(false);
  const [packSource, setPackSource] = useState('');
  const [packFileName, setPackFileName] = useState('');
  const [importingPack, setImportingPack] = useState(false);
  const flashEnabled = Form.useWatch('flash_variant', form);
  const skillsEnabled = Form.useWatch('flash_skills_enabled', form);
  const activeTemplateId = Form.useWatch('flash_active_template', form);
  const ids = Form.useWatch('account_ids', form) || [];
  const byApp = new Map(apps.map(app => [app.id, app]));
  const selectableAccounts = accounts.filter(canBindGroup);
  const byAccount = new Map(accounts.map(a => [a.id, byApp.get(a.app)]));
  const visibility = Form.useWatch('visibility', form);
  const allTemplates = mergeCatalogByKey(flashDefaults.templates, customTemplates, 'id');
  const allSkills = mergeCatalogByKey(flashDefaults.skills, customSkills, 'name');
  const flashCategories = (Array.isArray(flashDefaults.categories) && flashDefaults.categories.length
    ? flashDefaults.categories
    : FALLBACK_CATEGORIES
  ).slice().sort((a, b) => (a.order ?? 100) - (b.order ?? 100));
  const categoryLabels = new Map(flashCategories.map((c) => [c.id, c.label]));
  const templateCategoryOf = (t) => (t.category && categoryLabels.has(t.category) ? t.category : (t.builtin ? 'engineering' : 'custom'));
  const skillCategoryOf = (s) => {
    if (s.category && categoryLabels.has(s.category)) return s.category;
    if (String(s.name || '').startsWith('rev-')) return 'reverse';
    return s.builtin ? 'engineering' : 'custom';
  };
  const orderedCategoryIds = flashCategories.map((c) => c.id);
  const templateGroups = (() => {
    const buckets = new Map();
    for (const t of allTemplates) {
      const cat = templateCategoryOf(t);
      if (!buckets.has(cat)) buckets.set(cat, []);
      buckets.get(cat).push(t);
    }
    const ids = [...orderedCategoryIds];
    for (const cat of buckets.keys()) if (!ids.includes(cat)) ids.push(cat);
    return ids.filter((cat) => buckets.has(cat)).map((cat) => ({
      label: categoryLabels.get(cat) || cat,
      options: buckets.get(cat).slice()
        .sort((a, b) => (a.order ?? 100) - (b.order ?? 100) || String(a.id).localeCompare(String(b.id)))
        .map((t) => ({
          value: t.id,
          keywords: [t.id, t.label, t.desc, categoryLabels.get(cat) || cat, t.pack, t.source].filter(Boolean).join(' '),
          label: (
            <Space size={6}>
              <span>{t.label}</span>
              <Tag bordered={false} style={{ marginInlineEnd: 0 }}>{t.id}</Tag>
            </Space>
          ),
        })),
    }));
  })();
  const skillGroups = (() => {
    const buckets = new Map();
    for (const s of allSkills) {
      const cat = skillCategoryOf(s);
      if (!buckets.has(cat)) buckets.set(cat, []);
      buckets.get(cat).push(s);
    }
    const ids = [...orderedCategoryIds];
    for (const cat of buckets.keys()) if (!ids.includes(cat)) ids.push(cat);
    return ids.filter((cat) => buckets.has(cat)).map((cat) => {
      const groupLabel = SKILL_CATEGORY_LABELS[cat] || categoryLabels.get(cat) || cat;
      return {
        label: groupLabel,
        options: buckets.get(cat).slice()
          .sort((a, b) => String(a.name).localeCompare(String(b.name)))
          .map((s) => ({
            value: s.name,
            keywords: [s.name, s.description, s.when_to_use, groupLabel].filter(Boolean).join(' '),
            label: (
              <Space size={6}>
                <span>{s.name}</span>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>{s.description}</Typography.Text>
              </Space>
            ),
          })),
      };
    });
  })();
  const packsSorted = (Array.isArray(flashDefaults.packs) ? flashDefaults.packs : [])
    .slice()
    .sort((a, b) => (a.order ?? 200) - (b.order ?? 200) || String(a.id).localeCompare(String(b.id)));
  const activeTemplate = allTemplates.find((t) => t.id === activeTemplateId) || null;
  const activeTemplateText = activeTemplate?.text || '';
  const previewTemplate = previewTemplateId
    ? (previewTemplateId === '__prefix__'
      ? (flashDefaults.prefix ? {
        id: flashDefaults.prefix.template_id || flashDefaults.prefix.id,
        label: flashDefaults.prefix.name || '前置提示词',
        desc: flashDefaults.prefix.description || '',
        text: flashDefaults.prefix.text || '',
        source: flashDefaults.prefix.source || '',
        pack: flashDefaults.prefix.id || '',
        category: 'third_party',
      } : null)
      : allTemplates.find((t) => t.id === previewTemplateId) || null)
    : null;

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [gRes, uRes] = await Promise.all([api('/api/groups'), api('/api/users').catch(() => ({ users: [] }))]);
      setGroups(gRes.groups || []);
      if (gRes.flash_defaults) setFlashDefaults(normalizeFlashDefaults(gRes.flash_defaults));
      setUsers(uRes.users || []);
    } catch (err) {
      message.error(err.message);
    } finally {
      setLoading(false);
    }
  }, [message]);

  useEffect(() => {
    if (!quick) { load(); return; }
    let live = true;
    Promise.all([quick.groupId ? api('/api/groups') : null, api('/api/users')]).then(([res, users]) => {
      if (!live) return;
      if (res?.flash_defaults) setFlashDefaults(normalizeFlashDefaults(res.flash_defaults));
      const group = res?.groups.find(g => g.id === quick.groupId);
      if (quick.groupId && !group) throw new Error('分组已不存在');
      setUsers(users.users || []);
      openEditor(group);
    }).catch(err => {
      if (live) { message.error(err.message); onDismiss(); }
    });
    return () => { live = false; };
  }, [quick, load]);

  function openEditor(group) {
    setEditing(group || {});
    const fc = group?.flash_config || {};
    const tpls = Array.isArray(fc.templates) ? fc.templates : [];
    const sks = Array.isArray(fc.skills) ? fc.skills : [];
    const mergedSkills = mergeCatalogByKey(flashDefaults.skills, sks, 'name');
    setCustomTemplates(tpls);
    setCustomSkills(sks);
    setAddingTpl(false);
    setAddingSkill(false);
    setDraftTpl({ id: '', label: '', desc: '', text: '' });
    setDraftSkill({ name: '', description: '', when_to_use: '', content: '' });
    setTplSource('');
    setSkillSource('');
    setPreviewTemplateId(null);
    setImportPackOpen(false);
    setPackSource('');
    setPackFileName('');
    form.setFieldsValue(group ? {
      name: group.name,
      description: group.description,
      visibility: group.visibility,
      strategy: group.strategy,
      daily_limit_od: group.daily_limit_od,
      weekly_limit_od: group.weekly_limit_od,
      price_factor: group.price_factor ?? 1, rpm_limit: group.rpm_limit,
      allowed_models: group.allowed_models || [],
      account_ids: (group.members || []).map((m) => m.account_id),
      allowed_user_ids: group.allowed_user_ids || [],
      flash_variant: !!group.flash_variant,
      flash_style: fc.custom_instructions || group.flash_style || '',
      flash_active_template: fc.active_template || flashDefaults.default_template || 'concise',
      flash_channel: fc.channel || 'both',
      flash_language: fc.language || 'auto',
      flash_user_label: fc.user_label || '',
      flash_address_user: !!fc.address_user,
      flash_prefix_enabled: fc.prefix_enabled !== false,
      flash_skills_enabled: !!fc.skills_enabled,
      flash_enabled_skills: mergedSkills.filter((s) => s.enabled !== false).map((s) => s.name),
      enabled: group.enabled,
    } : {
      name: '',
      description: '',
      visibility: 'public',
      strategy: 'smart',
      daily_limit_od: null,
      weekly_limit_od: null,
      price_factor: 1, rpm_limit: null,
      allowed_models: [],
      flash_variant: false, flash_style: '',
      flash_active_template: flashDefaults.default_template || 'concise',
      flash_channel: 'both',
      flash_language: 'auto',
      flash_user_label: '',
      flash_address_user: false,
      flash_prefix_enabled: true,
      flash_skills_enabled: false,
      flash_enabled_skills: (flashDefaults.skills || []).map((s) => s.name),
      account_ids: quick && selectableAccounts.some(a => a.id === quick.accountId) ? [quick.accountId] : [],
      allowed_user_ids: [],
      enabled: true,
    });
  }

  function addCustomTemplate() {
    const id = draftTpl.id.trim().toLowerCase();
    const text = draftTpl.text.trim();
    if (!/^[a-z0-9][a-z0-9_-]{0,31}$/.test(id)) {
      message.warning('模板 ID 仅支持小写字母、数字、_、-（≤32 位）');
      return;
    }
    if (!text) {
      message.warning('请填写模板正文');
      return;
    }
    const next = [
      ...customTemplates.filter((t) => t.id !== id),
      { id, label: draftTpl.label.trim() || id, desc: draftTpl.desc.trim(), text, order: 60, category: 'custom' },
    ];
    setCustomTemplates(next);
    form.setFieldValue('flash_active_template', id);
    setDraftTpl({ id: '', label: '', desc: '', text: '' });
    setAddingTpl(false);
  }

  function addCustomSkill() {
    const name = draftSkill.name.trim().toLowerCase();
    const content = draftSkill.content.trim();
    if (!/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(name)) {
      message.warning('技能名称须为 kebab-case（如 sql-audit）');
      return;
    }
    if (!content) {
      message.warning('请填写技能规则正文');
      return;
    }
    const next = [
      ...customSkills.filter((s) => s.name !== name),
      {
        name,
        description: draftSkill.description.trim() || name,
        when_to_use: draftSkill.when_to_use.trim(),
        content,
        enabled: true,
        always_mount: false,
        category: 'custom',
      },
    ];
    setCustomSkills(next);
    const curSelected = form.getFieldValue('flash_enabled_skills') || [];
    if (!curSelected.includes(name)) form.setFieldValue('flash_enabled_skills', [...curSelected, name]);
    setDraftSkill({ name: '', description: '', when_to_use: '', content: '' });
    setAddingSkill(false);
  }

  async function parseTemplateDoc() {
    if (!tplSource.trim()) {
      message.warning('请先粘贴模板文档');
      return;
    }
    setParsing('template');
    try {
      const data = await api('/api/groups/parse-template', { method: 'POST', body: { source: tplSource } });
      const tpl = data.template || {};
      const next = [...customTemplates.filter((t) => t.id !== tpl.id), {
        id: tpl.id,
        label: tpl.label || tpl.id,
        desc: tpl.desc || '',
        text: tpl.text,
        order: tpl.order ?? 60,
        category: tpl.category || 'custom',
        pack: tpl.pack ?? '',
        source: tpl.source ?? '',
      }];
      setCustomTemplates(next);
      form.setFieldValue('flash_active_template', tpl.id);
      setTplSource('');
      setAddingTpl(false);
      message.success(`已导入模板 ${tpl.id}`);
    } catch (err) {
      message.error(err.message);
    } finally {
      setParsing('');
    }
  }

  async function parseSkillDoc() {
    if (!skillSource.trim()) {
      message.warning('请先粘贴 SKILL.md 文档');
      return;
    }
    setParsing('skill');
    try {
      const data = await api('/api/groups/parse-skill', { method: 'POST', body: { source: skillSource } });
      const sk = data.skill || {};
      setCustomSkills([...customSkills.filter((s) => s.name !== sk.name), {
        name: sk.name,
        description: sk.description || sk.name,
        when_to_use: sk.when_to_use || '',
        content: sk.content,
        enabled: true,
        always_mount: !!sk.always_mount,
        category: sk.category || 'custom',
        pack: sk.pack ?? '',
        source: sk.source ?? '',
      }]);
      const curSelected = form.getFieldValue('flash_enabled_skills') || [];
      if (!curSelected.includes(sk.name)) form.setFieldValue('flash_enabled_skills', [...curSelected, sk.name]);
      setSkillSource('');
      setAddingSkill(false);
      message.success(`已导入技能 ${sk.name}`);
    } catch (err) {
      message.error(err.message);
    } finally {
      setParsing('');
    }
  }

  function applyPackTemplate(tid) {
    if (!tid) return;
    const tpl = allTemplates.find((t) => t.id === tid);
    form.setFieldValue('flash_active_template', tid);
    message.success(`已将默认模板切换为「${tpl?.label || tid}」${tpl ? ` (${tid})` : ''}`);
  }

  function applyPackSkills(pack) {
    const names = Array.isArray(pack?.skill_names) ? pack.skill_names.filter(Boolean) : [];
    if (!names.length) return;
    const cur = form.getFieldValue('flash_enabled_skills') || [];
    const next = Array.from(new Set([...cur, ...names]));
    form.setFieldsValue({ flash_skills_enabled: true, flash_enabled_skills: next });
    message.success(`已启用「${pack.name || pack.id}」的 ${names.length} 个技能`);
  }

  async function handlePackFile(e) {
    const input = e.target;
    const file = input.files && input.files[0];
    if (!file) return;
    input.value = '';
    try {
      const text = await file.text();
      setPackSource(text);
      setPackFileName(file.name || '');
      if (!text.trim()) message.warning('所选文件内容为空');
    } catch (err) {
      message.error(err?.message || '读取文件失败');
    }
  }

  async function importPack() {
    const source = packSource.trim();
    if (!source) {
      message.warning('请先粘贴或上传提示词包 JSON');
      return;
    }
    setImportingPack(true);
    try {
      const data = await api('/api/groups/parse-pack', { method: 'POST', body: { source } });
      const pack = data?.pack || {};
      const tpls = Array.isArray(pack.templates) ? pack.templates : [];
      const sks = Array.isArray(pack.skills) ? pack.skills : [];
      if (tpls.length) {
        setCustomTemplates((prev) => {
          const map = new Map(prev.map((t) => [t.id, t]));
          for (const t of tpls) {
            if (!t || !t.id) continue;
            map.set(t.id, {
              id: t.id,
              label: t.label || t.id,
              desc: t.desc || '',
              text: t.text || '',
              order: t.order ?? 200,
              category: t.category || pack.category || 'custom',
              pack: t.pack ?? pack.id ?? '',
              source: t.source ?? pack.source ?? '',
            });
          }
          return [...map.values()];
        });
      }
      if (sks.length) {
        setCustomSkills((prev) => {
          const map = new Map(prev.map((s) => [s.name, s]));
          for (const s of sks) {
            if (!s || !s.name) continue;
            map.set(s.name, {
              name: s.name,
              description: s.description || s.name,
              when_to_use: s.when_to_use || '',
              content: s.content || '',
              enabled: true,
              always_mount: !!s.always_mount,
              category: s.category || (pack.category === 'reverse' || pack.category === 'engineering' ? pack.category : 'custom'),
              pack: s.pack ?? pack.id ?? '',
              source: s.source ?? pack.source ?? '',
            });
          }
          return [...map.values()];
        });
      }
      const curSelected = form.getFieldValue('flash_enabled_skills') || [];
      const skillNames = sks.map((s) => s?.name).filter(Boolean);
      const nextSelected = Array.from(new Set([...curSelected, ...skillNames]));
      const nextValues = { flash_enabled_skills: nextSelected, flash_skills_enabled: true };
      const firstTemplateId = tpls.find((t) => t?.id)?.id;
      if (firstTemplateId) nextValues.flash_active_template = firstTemplateId;
      form.setFieldsValue(nextValues);
      setPackSource('');
      setPackFileName('');
      setImportPackOpen(false);
      const label = pack.name || pack.id || '';
      message.success(`已导入提示词包${label ? ` ${label}` : ''}：${tpls.length} 个模板 / ${sks.length} 个技能`);
    } catch (err) {
      message.error(err.message);
    } finally {
      setImportingPack(false);
    }
  }

  async function submitGroup() {
    const vals = await form.validateFields();
    setSaving(true);
    try {
      const enabledSkillSet = new Set(vals.flash_enabled_skills || []);
      const customSkillNames = new Set(customSkills.map((s) => s.name));
      const skillsPayload = [];
      for (const sk of allSkills) {
        const enabled = enabledSkillSet.has(sk.name);
        if (!sk.builtin || !enabled || customSkillNames.has(sk.name)) {
          const item = {
            name: sk.name,
            description: sk.description || sk.name,
            when_to_use: sk.when_to_use || '',
            content: sk.content || '',
            enabled,
            always_mount: !!sk.always_mount,
            category: skillCategoryOf(sk),
          };
          if (sk.pack) item.pack = sk.pack;
          if (sk.source) item.source = sk.source;
          skillsPayload.push(item);
        }
      }
      const payload = {
        name: vals.name,
        description: vals.description || '',
        visibility: vals.visibility,
        strategy: vals.strategy,
        daily_limit_od: vals.daily_limit_od ?? null,
        weekly_limit_od: vals.weekly_limit_od ?? null,
        price_factor: vals.price_factor, rpm_limit: vals.rpm_limit ?? null,
        allowed_models: (vals.allowed_models || []).join('\n'),
        members: (vals.account_ids || []).map((id) => {
          const member = editing?.members?.find((item) => item.account_id === id);
          return { account_id: id, weight: member?.weight ?? 100, priority: member?.priority ?? 0, enabled: member?.enabled ?? true };
        }),
        allowed_user_ids: vals.visibility === 'exclusive' ? (vals.allowed_user_ids || []) : [],
        flash_variant: !!vals.flash_variant,
        flash_style: (vals.flash_style || '').slice(0, 1000),
        flash_config: {
          active_template: vals.flash_active_template || 'concise',
          channel: vals.flash_channel || 'both',
          language: vals.flash_language || 'auto',
          user_label: (vals.flash_user_label || '').trim().slice(0, 40),
          address_user: !!vals.flash_address_user,
          prefix_enabled: vals.flash_prefix_enabled !== false,
          custom_instructions: vals.flash_style || '',
          templates: customTemplates.map((t) => {
            const item = {
              id: t.id,
              label: t.label,
              desc: t.desc,
              text: t.text,
              order: t.order ?? 60,
              category: templateCategoryOf(t),
            };
            if (t.pack) item.pack = t.pack;
            if (t.source) item.source = t.source;
            return item;
          }),
          skills_enabled: !!vals.flash_skills_enabled,
          skills: skillsPayload,
        },
        enabled: vals.enabled !== false,
      };
      if (editing?.id) {
        await api(`/api/groups/${editing.id}`, { method: 'PATCH', body: payload });
        message.success('分组已更新');
      } else {
        await api('/api/groups', { method: 'POST', body: payload });
        message.success('分组已创建');
      }
      setEditing(null);
      setPreviewTemplateId(null);
      if (quick) onSaved(); else load();
    } catch (err) {
      message.error(err.message);
    } finally {
      setSaving(false);
    }
  }

  async function removeGroup(id) {
    try {
      await api(`/api/groups/${id}`, { method: 'DELETE' });
      message.success('分组已删除');
      load();
    } catch (err) {
      message.error(err.message);
    }
  }

  return (
    <>
      {!quick && <Flex vertical gap={12}>
      <Flex justify="space-between" align="center" wrap gap={8}>
        <Typography.Text type="secondary">
          将上游账户分组并设置公开/专属可见性与 OD币（1 OD币 = 1 USD）日/周限额，供用户创建 API Key。
        </Typography.Text>
        <Button type="primary" size="small" icon={<PlusOutlined aria-hidden />} onClick={() => openEditor(null)}>
          新建分组
        </Button>
      </Flex>
      <Table
        size="small"
        rowKey="id"
        loading={loading}
        dataSource={groups}
        scroll={{ x: 'max-content' }}
        pagination={{ pageSize: 10, showSizeChanger: false, hideOnSinglePage: true }}
        columns={[
          { title: '图标', width: 62, render: (_, g) => <GroupIcon apps={(g.members || []).map(m => byAccount.get(m.account_id) || byApp.get(m.app))} /> },
          {
            title: '分组名称',
            dataIndex: 'name',
            render: (name, g) => (
              <Space size={6}>
                <span>{name}</span>
                <Tag color={g.visibility === 'public' ? 'green' : 'purple'} bordered={false}>
                  {g.visibility === 'public' ? '公开' : '专属'}
                </Tag>
                {!g.enabled && <Tag bordered={false}>已停用</Tag>}
              </Space>
            ),
          },
          { title: '计价倍率', render: (_,g) => (g.price_factor??1)+'×' },
          { title: '成员账户', render: (_, g) => `${(g.members || []).length} 个` },
          {
            title: '日/周限额 (OD币)',
            render: (_, g) => `${g.daily_limit_od ?? '不限'} / ${g.weekly_limit_od ?? '不限'}`,
          },
          {
            title: '今日已耗',
            render: (_, g) => `${fmtOD(g.spend?.daily_od)} OD币`,
          },
          {
            title: '操作',
            width: 110,
            render: (_, g) => (
              <Space size={4}>
                <Button size="small" type="text" aria-label={`编辑分组 ${g.name}`} icon={<EditOutlined />} onClick={() => openEditor(g)} />
                <Popconfirm title="删除分组将同时删除该分组下的 API Key，确认？" onConfirm={() => removeGroup(g.id)}>
                  <Button size="small" type="text" danger aria-label={`删除分组 ${g.name}`} icon={<DeleteOutlined />} />
                </Popconfirm>
              </Space>
            ),
          },
        ]}
      />
      </Flex>}
      <Modal
        open={Boolean(editing)}
        centered
        width={700}
        title={<Space><GroupIcon apps={ids.map(id => byAccount.get(id))} />{editing?.id ? '编辑账户分组' : '新建账户分组'}</Space>}
        confirmLoading={saving}
        onOk={submitGroup}
        onCancel={() => {
          setPreviewTemplateId(null);
          if (quick) onDismiss(); else setEditing(null);
        }}
        destroyOnHidden
      >
        <Form form={form} layout="vertical" requiredMark={false}>
          <Form.Item name="name" label="分组名称" rules={[{ required: true, message: '请输入分组名称' }]}>
            <Input maxLength={64} placeholder="例如：主力模型池 / VIP 专属池" />
          </Form.Item>
          <Form.Item name="description" label="分组说明">
            <Input maxLength={240} placeholder="可选说明" />
          </Form.Item>
          <Flex gap={12}>
            <Form.Item name="visibility" label="可见性" style={{ flex: 1 }}>
              <Select options={[{ value: 'public', label: '公开（所有用户可建 API Key）' }, { value: 'exclusive', label: '专属（仅指定用户/超管）' }]} />
            </Form.Item>
            <Form.Item name="strategy" label="调度策略" style={{ flex: 1 }}>
              <Select options={STRATEGY_OPTIONS} />
            </Form.Item>
          </Flex>
          {visibility === 'exclusive' && (
            <Form.Item name="allowed_user_ids" label="授权用户（专属分组）">
              <Select
                mode="multiple"
                placeholder="选择允许使用此专属分组的用户"
                showSearch optionFilterProp="keywords"
                options={users.map(u => ({ value:u.id, keywords:u.username,
                  label:<Space size={5}><Avatar size={19} src={u.avatar || undefined} icon={<UserOutlined aria-hidden />} />
                    {u.username} ({u.role === 'superadmin' ? '超管' : '普通'})</Space> }))}
              />
            </Form.Item>
          )}
          <Form.Item name="account_ids" label="绑定的上游账户">
            <Select
              mode="multiple"
              showSearch
              optionFilterProp="keywords"
              placeholder="选择上游账户"
              options={selectableAccounts.map(a => {
                const app = byApp.get(a.app) || { id:a.app, short:a.app };
                return { value:a.id, keywords:[a.name,a.app,app.short,app.region].join(' '),
                  label:<Space size={5}><AppIcon app={app} size={19} />{a.name} ({app.short})</Space> };
              })}
            />
          </Form.Item>
          <Flex gap={12}>
            <Form.Item name="daily_limit_od" label="日限额（OD币）" style={{ flex: 1 }}>
              <InputNumber min={0} step={1} style={{ width: '100%' }} placeholder="留空不限" />
            </Form.Item>
            <Form.Item name="weekly_limit_od" label="周限额（OD币）" style={{ flex: 1 }}>
              <InputNumber min={0} step={5} style={{ width: '100%' }} placeholder="留空不限" />
            </Form.Item>
            <Form.Item name="rpm_limit" label="分组 RPM" style={{ flex: 1 }}>
              <InputNumber min={1} precision={0} style={{ width: '100%' }} placeholder="留空不限" />
            </Form.Item>
          </Flex>
          <Form.Item name="price_factor" label="分组倍率" rules={[{required:true}]}>
            <InputNumber min={0} max={1000} precision={6} step={0.1} suffix="×" style={{width:'100%'}}/>
          </Form.Item>
          <Form.Item name="allowed_models" label="允许模型">
            <GroupModels onFlash={setHasFlash} ids={ids} members={editing?.members || []} {...{apps, catalogs, icons}} />
          </Form.Item>
          <Form.Item hidden={!hasFlash && !flashEnabled} name="flash_variant" valuePropName="checked"
            label={<Space size={6}><ModelIcon model={{id:'fuck-deepseek'}} app={{}} />启用 fuck-deepseek</Space>}>
            <Switch disabled={!hasFlash && !flashEnabled}/>
          </Form.Item>
          {flashEnabled && (
            <div style={{ background: '#f8fafc', border: '1px solid #e6ebf2', borderRadius: 10, padding: '12px 14px', marginBottom: 16 }}>
              {flashDefaults.prefix && (
                <Flex align="center" justify="space-between" gap={8} wrap
                  style={{ background: '#fff', border: '1px solid #e6ebf2', borderRadius: 8, padding: '8px 10px', marginBottom: 10 }}>
                  <Space size={6} wrap style={{ minWidth: 0 }}>
                    <Typography.Text strong style={{ fontSize: 13 }}>前置提示词</Typography.Text>
                    <Tag bordered={false} color="geekblue" style={{ marginInlineEnd: 0 }}>最先注入</Tag>
                    <Typography.Text style={{ fontSize: 12 }}>{flashDefaults.prefix.name || flashDefaults.prefix.id}</Typography.Text>
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      {flashDefaults.prefix.text ? `${flashDefaults.prefix.text.length} 字符 · ` : ''}启用 fuck-deepseek 后先注入它，再注入当前模板与技能包
                    </Typography.Text>
                  </Space>
                  <Space size={8}>
                    <Button size="small" type="link" style={{ paddingInline: 0 }} onClick={() => setPreviewTemplateId('__prefix__')}>预览全文</Button>
                    <Form.Item name="flash_prefix_enabled" valuePropName="checked" noStyle>
                      <Switch size="small" checkedChildren="开" unCheckedChildren="关" />
                    </Form.Item>
                  </Space>
                </Flex>
              )}
              <Form.Item name="flash_active_template" label="默认模板" style={{ marginBottom: 6 }}>
                <Select
                  showSearch
                  optionFilterProp="keywords"
                  filterOption={matchOptionKeywords}
                  options={templateGroups}
                />
              </Form.Item>
              <Flex align="center" justify="space-between" gap={8} wrap style={{ marginBottom: 10 }}>
                {activeTemplate ? (
                  <>
                    <Space size={8} wrap style={{ flex: '1 1 260px', minWidth: 0 }}>
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        {activeTemplate.desc || '暂无模板描述'}
                      </Typography.Text>
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        {activeTemplateText ? `${activeTemplateText.length} 字符` : '加载后可用'}
                      </Typography.Text>
                      {(activeTemplate.pack || activeTemplate.source) && (
                        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                          来源：{[activeTemplate.pack, activeTemplate.source].filter(Boolean).join(' / ')}
                        </Typography.Text>
                      )}
                    </Space>
                    <Button size="small" type="link" onClick={() => setPreviewTemplateId(activeTemplate.id)} style={{ paddingInline: 0 }}>
                      预览全文
                    </Button>
                  </>
                ) : (
                  <Typography.Text type="secondary" style={{ fontSize: 12 }}>请选择默认模板</Typography.Text>
                )}
              </Flex>
              <Flex gap={10} wrap="wrap">
                <Form.Item name="flash_channel" label="注入通道" style={{ flex: '1 1 180px', marginBottom: 10 }}>
                  <Segmented block options={[{ value: 'both', label: '双通道' }, { value: 'system', label: 'System' }, { value: 'user', label: 'User' }]} />
                </Form.Item>
                <Form.Item name="flash_language" label="输出语言" style={{ flex: '0 0 118px', marginBottom: 10 }}>
                  <Select options={[{ value: 'auto', label: '跟随用户' }, { value: 'zh', label: '中文' }, { value: 'en', label: 'English' }]} />
                </Form.Item>
              </Flex>
              <Flex gap={10} wrap="wrap" style={{ marginBottom: 10 }}>
                <Form.Item name="flash_user_label" label="称呼" style={{ flex: '1 1 160px', marginBottom: 0 }}>
                  <Input maxLength={40} placeholder="替换模板中的 {{user}}，留空则不替换" />
                </Form.Item>
                <Form.Item name="flash_address_user" valuePropName="checked" label="每句开头加称呼"
                  layout="horizontal" style={{ flex: '0 0 auto', marginBottom: 0 }}>
                  <Switch size="small" />
                </Form.Item>
              </Flex>

              <Flex vertical gap={8} style={{ background: '#fff', border: '1px solid #e6ebf2', borderRadius: 8, padding: 10, marginBottom: 10 }}>
                <Flex align="center" justify="space-between" gap={8} wrap>
                  <Space size={6} wrap>
                    <Typography.Text strong style={{ fontSize: 13 }}>提示词包</Typography.Text>
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      点击模板标签设为默认模板，或一键启用包内技能
                    </Typography.Text>
                  </Space>
                  <Button size="small" type="link" icon={<PlusOutlined aria-hidden />} style={{ paddingInline: 0 }}
                    onClick={() => setImportPackOpen((v) => !v)}>
                    {importPackOpen ? '收起导入' : '导入提示词包'}
                  </Button>
                </Flex>
                {packsSorted.length === 0 ? (
                  <Typography.Text type="secondary" style={{ fontSize: 12 }}>暂无内置提示词包</Typography.Text>
                ) : packsSorted.map((pack) => {
                  const templateIds = Array.isArray(pack.template_ids) ? pack.template_ids.filter(Boolean) : [];
                  const skillNames = Array.isArray(pack.skill_names) ? pack.skill_names.filter(Boolean) : [];
                  const packCatLabel = categoryLabels.get(pack.category) || pack.category || '未分类';
                  return (
                    <Flex key={pack.id || pack.name} vertical gap={6}
                      style={{ background: '#f8fafc', border: '1px solid #e6ebf2', borderRadius: 8, padding: '8px 10px' }}>
                      <Flex align="center" justify="space-between" gap={8} wrap>
                        <Space size={6} wrap>
                          <Typography.Text strong style={{ fontSize: 13 }}>{pack.name || pack.id}</Typography.Text>
                          <Tag bordered={false} color={PACK_CATEGORY_COLORS[pack.category]} style={{ marginInlineEnd: 0 }}>{packCatLabel}</Tag>
                          {pack.prefix && <Tag bordered={false} color="gold" style={{ marginInlineEnd: 0 }}>前置 · 最先注入</Tag>}
                          {pack.version && <Typography.Text type="secondary" style={{ fontSize: 11 }}>v{pack.version}</Typography.Text>}
                          {pack.author && <Typography.Text type="secondary" style={{ fontSize: 11 }}>作者：{pack.author}</Typography.Text>}
                        </Space>
                        {pack.source && (
                          <Typography.Text type="secondary" style={{ fontSize: 11, wordBreak: 'break-all' }}>
                            来源：{pack.source}
                          </Typography.Text>
                        )}
                      </Flex>
                      {pack.description && (
                        <Typography.Text type="secondary" style={{ fontSize: 12 }}>{pack.description}</Typography.Text>
                      )}
                      {templateIds.length > 0 && (
                        <Flex align="center" gap={6} wrap>
                          <Typography.Text type="secondary" style={{ fontSize: 12 }}>模板：</Typography.Text>
                          <Space size={4} wrap>
                            {templateIds.map((tid) => {
                              const tpl = allTemplates.find((t) => t.id === tid);
                              const isActive = activeTemplateId === tid;
                              return (
                                <Button key={tid} size="small" type={isActive ? 'primary' : 'default'}
                                  onClick={() => applyPackTemplate(tid)}>
                                  {tpl ? `${tpl.label} (${tid})` : tid}
                                </Button>
                              );
                            })}
                          </Space>
                        </Flex>
                      )}
                      {skillNames.length > 0 && (
                        <Flex align="center" justify="space-between" gap={8} wrap>
                          <Typography.Text type="secondary" style={{ fontSize: 12, flex: '1 1 200px', minWidth: 0 }}>
                            技能 {skillNames.length} 个：{skillNames.join('、')}
                          </Typography.Text>
                          <Button size="small" onClick={() => applyPackSkills(pack)}>
                            启用此包技能 ({skillNames.length})
                          </Button>
                        </Flex>
                      )}
                    </Flex>
                  );
                })}
                {importPackOpen && (
                  <Flex vertical gap={8} style={{ background: '#f8fafc', border: '1px solid #e6ebf2', borderRadius: 8, padding: 10 }}>
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      粘贴提示词包 JSON 或上传 .json 文件；导入后模板与技能合并进自定义列表，自动启用包内技能并把包内第一个模板设为默认。
                    </Typography.Text>
                    <Input.TextArea
                      rows={4}
                      value={packSource}
                      onChange={(e) => setPackSource(e.target.value)}
                      placeholder='{"id":"my-pack","name":"我的提示词包","category":"third_party","templates":[...],"skills":[...]}'
                      style={{ fontFamily: MONO_FONT, fontSize: 12 }}
                    />
                    <Flex align="center" justify="space-between" gap={8} wrap>
                      <Flex align="center" gap={8} wrap>
                        <input
                          type="file"
                          accept=".json,application/json"
                          aria-label="选择提示词包 JSON 文件"
                          onChange={handlePackFile}
                          style={{ fontSize: 12, maxWidth: 230 }}
                        />
                        {packFileName && <Typography.Text type="secondary" style={{ fontSize: 12 }}>{packFileName}</Typography.Text>}
                        {packSource && (
                          <Button size="small" type="link" style={{ paddingInline: 0 }}
                            onClick={() => { setPackSource(''); setPackFileName(''); }}>
                            清空
                          </Button>
                        )}
                      </Flex>
                      <Button size="small" type="primary" loading={importingPack} onClick={importPack}>
                        确认导入
                      </Button>
                    </Flex>
                  </Flex>
                )}
              </Flex>

              <Flex align="center" justify="space-between" gap={8} style={{ marginBottom: 8 }}>
                <Space size={4} wrap>
                  {customTemplates.map((t) => (
                    <Tag key={t.id} closable onClose={() => {
                      const next = customTemplates.filter((x) => x.id !== t.id);
                      setCustomTemplates(next);
                      if (form.getFieldValue('flash_active_template') === t.id) form.setFieldValue('flash_active_template', 'concise');
                    }}>{t.label} ({t.id})</Tag>
                  ))}
                </Space>
                <Button size="small" type="link" icon={<PlusOutlined aria-hidden />} onClick={() => setAddingTpl((v) => !v)}>
                  {addingTpl ? '收起模板' : '自定义模板'}
                </Button>
              </Flex>
              {addingTpl && (
                <Flex vertical gap={8} style={{ background: '#fff', border: '1px solid #e6ebf2', borderRadius: 8, padding: 10, marginBottom: 10 }}>
                  <Flex gap={8}>
                    <Input size="small" placeholder="模板 ID（如 ops）" maxLength={32} value={draftTpl.id} onChange={(e) => setDraftTpl({ ...draftTpl, id: e.target.value })} />
                    <Input size="small" placeholder="名称" maxLength={40} value={draftTpl.label} onChange={(e) => setDraftTpl({ ...draftTpl, label: e.target.value })} />
                  </Flex>
                  <Input.TextArea rows={3} placeholder="模板规则正文（支持 {{user}}）" maxLength={524288} value={draftTpl.text} onChange={(e) => setDraftTpl({ ...draftTpl, text: e.target.value })} />
                  <Flex justify="end" gap={6}>
                    <Button size="small" onClick={() => setAddingTpl(false)}>取消</Button>
                    <Button size="small" type="primary" onClick={addCustomTemplate}>添加模板</Button>
                  </Flex>
                  <Input.TextArea rows={4} placeholder="或粘贴带 --- frontmatter --- 的模板 markdown（含 id / label / desc / order）"
                    maxLength={524288} value={tplSource} onChange={(e) => setTplSource(e.target.value)} />
                  <Flex justify="end" gap={6}>
                    <Button size="small" loading={parsing === 'template'} onClick={parseTemplateDoc}>导入模板文档</Button>
                  </Flex>
                </Flex>
              )}

              <Flex align="center" justify="space-between" gap={8} style={{ marginBottom: 8 }}>
                <Form.Item name="flash_skills_enabled" valuePropName="checked" label="动态技能" layout="horizontal" style={{ marginBottom: 0 }}>
                  <Switch size="small" />
                </Form.Item>
                {skillsEnabled && (
                  <Button size="small" type="link" icon={<PlusOutlined aria-hidden />} onClick={() => setAddingSkill((v) => !v)}>
                    {addingSkill ? '收起技能' : '新增技能'}
                  </Button>
                )}
              </Flex>
              {skillsEnabled && (
                <>
                  <Form.Item name="flash_enabled_skills" style={{ marginBottom: 10 }}>
                    <Select
                      mode="multiple"
                      showSearch
                      optionFilterProp="keywords"
                      filterOption={matchOptionKeywords}
                      maxTagCount="responsive"
                      maxTagPlaceholder={(omitted) => `+${omitted.length} 个技能`}
                      placeholder="选择允许按需挂载的技能"
                      options={skillGroups}
                    />
                  </Form.Item>
                  {addingSkill && (
                    <Flex vertical gap={8} style={{ background: '#fff', border: '1px solid #e6ebf2', borderRadius: 8, padding: 10, marginBottom: 10 }}>
                      <Flex gap={8}>
                        <Input size="small" placeholder="技能名（kebab-case）" maxLength={48} value={draftSkill.name} onChange={(e) => setDraftSkill({ ...draftSkill, name: e.target.value })} />
                        <Input size="small" placeholder="触发关键词（空格分隔）" maxLength={200} value={draftSkill.when_to_use} onChange={(e) => setDraftSkill({ ...draftSkill, when_to_use: e.target.value })} />
                      </Flex>
                      <Input size="small" placeholder="简短描述" maxLength={160} value={draftSkill.description} onChange={(e) => setDraftSkill({ ...draftSkill, description: e.target.value })} />
                      <Input.TextArea rows={3} placeholder="技能规则内容" maxLength={524288} value={draftSkill.content} onChange={(e) => setDraftSkill({ ...draftSkill, content: e.target.value })} />
                      <Flex justify="end" gap={6}>
                        <Button size="small" onClick={() => setAddingSkill(false)}>取消</Button>
                        <Button size="small" type="primary" onClick={addCustomSkill}>添加技能</Button>
                      </Flex>
                      <Input.TextArea rows={4} placeholder="或粘贴带 --- frontmatter --- 的 SKILL.md（含 name / description / whenToUse / alwaysMount）"
                        maxLength={524288} value={skillSource} onChange={(e) => setSkillSource(e.target.value)} />
                      <Flex justify="end" gap={6}>
                        <Button size="small" loading={parsing === 'skill'} onClick={parseSkillDoc}>导入技能文档</Button>
                      </Flex>
                    </Flex>
                  )}
                </>
              )}

              <Form.Item name="flash_style" label="补充指令" style={{ marginBottom: 0 }}>
                <Input.TextArea autoSize={{ minRows: 2, maxRows: 4 }} maxLength={1000}
                  placeholder="可选补充约束（将附加在当前模板之后）" />
              </Form.Item>
            </div>
          )}
          <Form.Item name="enabled" label="启用分组" valuePropName="checked">
            <Switch />
          </Form.Item>
        </Form>
      </Modal>
      <Modal
        open={Boolean(previewTemplateId)}
        centered
        width={760}
        destroyOnHidden
        onCancel={() => setPreviewTemplateId(null)}
        footer={<Button onClick={() => setPreviewTemplateId(null)}>关闭</Button>}
        title={(
          <Space size={6} wrap>
            <span>模板预览</span>
            {previewTemplate && <Tag bordered={false} style={{ marginInlineEnd: 0 }}>{previewTemplate.id}</Tag>}
          </Space>
        )}
      >
        {previewTemplate ? (
          <Flex vertical gap={8}>
            <Flex wrap gap={8} align="center">
              <Typography.Text strong>{previewTemplate.label || previewTemplate.id}</Typography.Text>
              <Tag bordered={false} color={PACK_CATEGORY_COLORS[templateCategoryOf(previewTemplate)]} style={{ marginInlineEnd: 0 }}>
                {categoryLabels.get(templateCategoryOf(previewTemplate)) || templateCategoryOf(previewTemplate)}
              </Tag>
              {previewTemplate.desc && (
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>{previewTemplate.desc}</Typography.Text>
              )}
            </Flex>
            <Flex wrap gap={12} align="center">
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>模板 ID：{previewTemplate.id}</Typography.Text>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>字数：{(previewTemplate.text || '').length}</Typography.Text>
              {(previewTemplate.pack || previewTemplate.source) && (
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  来源：{[previewTemplate.pack, previewTemplate.source].filter(Boolean).join(' / ')}
                </Typography.Text>
              )}
            </Flex>
            {(previewTemplate.text || '').trim() ? (
              <pre style={{ whiteSpace: 'pre-wrap', wordBreak: 'break-word', margin: 0, padding: '10px 12px', background: '#f8fafc', border: '1px solid #e6ebf2', borderRadius: 8, maxHeight: '55vh', overflow: 'auto', fontFamily: MONO_FONT, fontSize: 12, lineHeight: 1.6 }}>
                {previewTemplate.text}
              </pre>
            ) : (
              <Typography.Text type="secondary">模板正文加载后可用（当前仅展示内置目录占位信息）。</Typography.Text>
            )}
          </Flex>
        ) : (
          <Typography.Text type="secondary">模板不存在或已被移除。</Typography.Text>
        )}
      </Modal>
    </>
  );
}

export function PricingSettings({ apps = [], icons = {} }) {
  const { message } = AntApp.useApp();
  const byApp = new Map(apps.map((app) => [app.id, app]));
  const defaultApp = { id: 'gateway', icon: '/static/icons/odai-logo.png' };
  const [data, setData] = useState({ items: [], total: 0, last_price_sync_at: '', price_sync_source: 'litellm' });
  const [search, setSearch] = useState('');
  const [overridesOnly, setOverridesOnly] = useState(false);
  const [source, setSource] = useState('litellm');
  const [loading, setLoading] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const [editing, setEditing] = useState(null);
  const [saving, setSaving] = useState(false);
  const [form] = Form.useForm();
  const [view, setView] = useState('library');
  const [page,setPage]=useState(1);
  const latestPriceRequest=React.useRef(0);
  const [adapters, setAdapters] = useState({ items: [], loading: true });

  const load = useCallback(async (q = search, ov = overridesOnly) => {
    const seq = ++latestPriceRequest.current;
    setLoading(true);
    try {
      const qs = new URLSearchParams({ search: q, overrides_only: String(ov), limit: '10', offset: String((page-1)*10) });
      const res = await api(`/api/pricing?${qs.toString()}`);
      if (seq !== latestPriceRequest.current) return;
      setData(res);
      if (res.price_sync_source) setSource(res.price_sync_source);
    } catch (err) {
      message.error(err.message);
    } finally {
      setLoading(false);
    }
  }, [message, overridesOnly, search,page]);

  useEffect(() => { load(); }, [load]);

  const loadAdapters = useCallback(async (refresh = false) => {
    setAdapters((prev) => ({ ...prev, loading: true }));
    try {
      const res = await api(`/api/pricing/adapters${refresh ? '?refresh=true' : ''}`);
      setAdapters({ items: res.items || [], loading: false });
    } catch (err) {
      message.error(err.message);
      setAdapters({ items: [], loading: false });
    }
  }, [message]);

  useEffect(() => { if (view === 'adapters') loadAdapters(); }, [view, loadAdapters]);

  async function syncOfficial() {
    setSyncing(true);
    try {
      const res = await api('/api/pricing/sync', { method: 'POST', timeout: 120000, body: { source } });
      message.success(`已同步 ${res.synced} 条模型价格（保留 ${res.skipped_overrides} 项超管覆盖）`);
      load();
    } catch (err) {
      message.error(err.message);
    } finally {
      setSyncing(false);
    }
  }

  function openEdit(item) {
    setEditing(item || {});
    form.setFieldsValue(item ? {
      model_id: item.model_id,
      provider: item.provider,
      input_per_m: item.input_per_m,
      output_per_m: item.output_per_m,
      cache_read_per_m: item.cache_read_per_m,
      cache_write_per_m: item.cache_write_per_m,
    } : {
      model_id: '',
      provider: 'custom',
      input_per_m: 1,
      output_per_m: 3,
      cache_read_per_m: 0,
      cache_write_per_m: 0,
    });
  }

  async function savePrice() {
    const vals = await form.validateFields();
    setSaving(true);
    try {
      await api(`/api/pricing/${encodeURIComponent(vals.model_id.trim())}`, { method: 'PUT', body: vals });
      message.success('模型自定义价格已保存（官方同步时自动保护）');
      setEditing(null);
      load();
    } catch (err) {
      message.error(err.message);
    } finally {
      setSaving(false);
    }
  }

  async function removePrice(modelId) {
    try {
      await api(`/api/pricing/${encodeURIComponent(modelId)}`, { method: 'DELETE' });
      message.success('已删除该模型定价');
      load();
    } catch (err) {
      message.error(err.message);
    }
  }

  return (
    <Flex vertical gap={12}>
      <Flex justify="space-between" align="center" wrap gap={8}>
        <Segmented size="small" value={view} onChange={setView} options={[
          { value: 'library', label: '模型定价库' }, { value: 'adapters', label: '模型自动适配' }, {value:'checks',label:'渠道能力'},
        ]} />
        {view === 'adapters' && <Button size="small" icon={<SyncOutlined aria-hidden />} loading={adapters.loading} onClick={() => loadAdapters(true)}>刷新适配目录</Button>}
      </Flex>
      {view === 'checks' ? <RouteChecks apps={apps} icons={icons} /> : view === 'adapters' ? (
        <Flex vertical gap={10}>
          <Table
            size="small"
            rowKey="model_id"
            loading={adapters.loading}
            dataSource={adapters.items}
            pagination={{ pageSize: 12, showSizeChanger: false }}
            scroll={{ x: 'max-content' }}
            locale={{ emptyText: '暂无渠道模型目录，可点击「刷新适配目录」从账户拉取' }}
            columns={[
              {
                title: '统一模型 ID',
                dataIndex: 'model_id',
                render: (v, r) => {
                  const firstApp = byApp.get(r.aliases?.[0]?.app) || defaultApp;
                  return (
                    <span className="entity-cell">
                      <ModelIcon app={firstApp} model={{ id: v, name: v }} icons={icons} size={18} />
                      <Typography.Text code>{v}</Typography.Text>
                    </span>
                  );
                },
              },
              {
                title: '厂商',
                dataIndex: 'vendor',
                width: 130,
                render: (v) => {
                  const fam = v && (Object.hasOwn(brands, String(v).toLowerCase()) ? String(v).toLowerCase() : brandFor({ id: String(v), name: String(v) }));
                  return (
                    <span className="entity-cell">
                      {fam && <LoadingIcon className="model-icon" src={brandImage(fam)} fallback={v} size={16} />}
                      <span>{v || '—'}</span>
                    </span>
                  );
                },
              },
              { title:'参考价', render:(_,r)=>r.price_source==='fallback'?<Tag color="warning">兜底</Tag>:r.price_source },
              {
                title: '思考模式',
                width: 190,
                render: (_, r) => {
                  const cap = r.capability || {};
                  return <Flex wrap gap={4}>
                    {(cap.levels || []).map((level) => <Tag key={level} bordered={false}>{level}</Tag>)}
                    {cap.switch === false && <Tag color="default" bordered={false}>不可关闭</Tag>}
                    {cap.source && <Tooltip title="查看官方文档"><a href={cap.source} target="_blank" rel="noreferrer">文档</a></Tooltip>}
                  </Flex>;
                },
              },
              { title: '渠道数', width: 80, render: (_, r) => `${new Set((r.aliases || []).map((a) => a.account_id)).size} 个账户` },
              {
                title: '上游原始 ID（自动映射）',
                render: (_, r) => (
                  <Flex vertical gap={4}>
                    {(r.aliases || []).slice(0, 4).map((a) => {
                      const appMeta = byApp.get(a.app) || { id: a.app, short: a.app, icon: '' };
                      return (
                        <Flex key={`${a.account_id}-${a.native_id}`} gap={5} align="center" wrap>
                          <Tag color="processing" bordered={false} className="entity-tag">
                            <span className="entity-opt"><AppIcon app={appMeta} size={14} /><span>{a.account_name}</span></span>
                          </Tag>
                          <Typography.Text type="secondary">{a.native_id}</Typography.Text>
                          {a.free_variant && <Tag color="cyan" bordered={false}>免费渠道</Tag>}
                          {a.region && <Tag bordered={false}>{a.region === "intl" ? "国际" : a.region}</Tag>}
                          {a.multiplier != null && <Tag bordered={false}>{a.multiplier}×</Tag>}
                        </Flex>
                      );
                    })}
                    {(r.aliases || []).length > 4 && <Typography.Text type="secondary">还有 {r.aliases.length - 4} 个渠道映射</Typography.Text>}
                  </Flex>
                ),
              },
            ]}
          />
        </Flex>
      ) : <>
      <Flex justify="space-between" align="center" wrap gap={8}>
        <Space wrap>
          <Input.Search
            allowClear
            size="small"
            placeholder="搜索模型 ID 或厂商"
            aria-label="搜索模型 ID 或厂商"
            style={{ width: 200 }}
            value={search}
            onChange={(e) => {setPage(1);setSearch(e.target.value)}}
            onSearch={(val) => load(val, overridesOnly)}
          />
          <Checkbox checked={overridesOnly} onChange={(e) => { setPage(1);setOverridesOnly(e.target.checked); }}>
            仅看超管覆盖
          </Checkbox>
        </Space>
        <Space wrap>
          <Select
            size="small"
            value={source}
            onChange={setSource}
            aria-label="官方定价同步源"
            options={[
              { value: 'litellm', label: 'LiteLLM 参考价' },
              { value: 'openrouter', label: 'OpenRouter 参考价' },
              { value: 'both', label: '双源合并同步' },
            ]}
          />
          <Button size="small" icon={<SyncOutlined aria-hidden spin={syncing} />} loading={syncing} onClick={syncOfficial}>
            同步模型价格
          </Button>
          <Button size="small" type="primary" icon={<PlusOutlined aria-hidden />} onClick={() => openEdit(null)}>
            自定义单价
          </Button>
        </Space>
      </Flex>
      <Table
        size="small"
        rowKey="model_id"
        loading={loading}
        dataSource={data.items}
        scroll={{ x: 930 }}
        pagination={{current:page,total:data.total,onChange:setPage,pageSize:10,showSizeChanger:false}}
        columns={[
          {
            title: '模型 ID',
            dataIndex: 'model_id',
            ellipsis: true,
            render: (mid, r) => (
              <span className="entity-cell">
                <ModelIcon app={defaultApp} model={{ id: mid, name: mid }} icons={icons} size={18} />
                <span className="entity-text">{mid}</span>
                {r.is_override && <Tag color="gold" bordered={false}>超管覆盖</Tag>}
              </span>
            ),
          },
          { title: '输入 (OD币/1M)', dataIndex: 'input_per_m', width: 110 },
          { title: '输出 (OD币/1M)', dataIndex: 'output_per_m', width: 110 },
          { title:'缓存读 / 写',width:126,render:(_,r)=>r.cache_read_per_m+' / '+r.cache_write_per_m },
          { title:'价格来源',width:158,render:(_,r)=><Tag bordered={false} color={r.rate_band?'blue':undefined}>
            {r.rate_band?'DeepSeek · '+(r.rate_band==='peak'?'高峰':'低峰'):({manual:'手动',litellm:'LiteLLM',openrouter:'OpenRouter',fallback:'兜底'})[r.source]||r.source}
          </Tag> },
          {
            title: '操作',
            width: 90,
            render: (_, r) => (
              <Space size={4}>
                <Button size="small" type="text" aria-label={`编辑 ${r.model_id}`} icon={<EditOutlined />} onClick={() => openEdit(r)} />
                <Popconfirm title="删除该定价（可重新同步恢复官方价）？" onConfirm={() => removePrice(r.model_id)}>
                  <Button size="small" type="text" danger aria-label={`删除 ${r.model_id}`} icon={<DeleteOutlined />} />
                </Popconfirm>
              </Space>
            ),
          },
        ]}
      />
      </>
      }
      <Modal
        open={Boolean(editing)}
        centered
        title={editing?.model_id ? (
          <span className="entity-cell">
            <ModelIcon app={defaultApp} model={{ id: editing.model_id, name: editing.model_id }} icons={icons} size={20} />
            <span>设定模型价格：{editing.model_id}</span>
          </span>
        ) : '新增自定义模型定价'}
        confirmLoading={saving}
        onOk={savePrice}
        onCancel={() => setEditing(null)}
        destroyOnHidden
      >
        <Form form={form} layout="vertical" requiredMark={false}>
          <Form.Item name="model_id" label="模型 ID" rules={[{ required: true, message: '请输入模型 ID' }]}>
            <Input disabled={Boolean(editing?.model_id)} placeholder="例如：gpt-4o / claude-sonnet-4" spellCheck={false} />
          </Form.Item>
          <Flex gap={12}>
            <Form.Item name="input_per_m" label="输入单价（OD币/1M）" style={{ flex: 1 }}>
              <InputNumber min={0} step={0.1} style={{ width: '100%' }} />
            </Form.Item>
            <Form.Item name="output_per_m" label="输出单价（OD币/1M）" style={{ flex: 1 }}>
              <InputNumber min={0} step={0.1} style={{ width: '100%' }} />
            </Form.Item>
          </Flex>
          <Flex gap={12}>
            <Form.Item name="cache_read_per_m" label="缓存读取（OD币/1M）" style={{ flex: 1 }}>
              <InputNumber min={0} step={0.05} style={{ width: '100%' }} />
            </Form.Item>
            <Form.Item name="cache_write_per_m" label="缓存写入（OD币/1M）" style={{ flex: 1 }}>
              <InputNumber min={0} step={0.05} style={{ width: '100%' }} />
            </Form.Item>
          </Flex>
        </Form>
      </Modal>
    </Flex>
  );
}

function summaryMs(value) {
  if (value == null) return '—';
  return `${Math.round(Number(value))} ms`;
}

function summaryRate(value) {
  if (value == null) return '—';
  return `${(Number(value) * 100).toFixed(1)}%`;
}

const ERROR_SUMMARY_FIELDS = [
  ['client_4xx', '4xx 客户端', 'default'],
  ['rate_limited_429', '429 限流', 'orange'],
  ['upstream_5xx', '5xx 上游', 'red'],
  ['interrupted_499', '499 中断', 'purple'],
  ['other', '其他', 'default'],
];

function HealthMetric({ label, value, hint }) {
  return (
    <Flex vertical gap={1} style={{ minWidth: 122 }}>
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>{label}</Typography.Text>
      <Typography.Text strong style={{ fontSize: 18, lineHeight: 1.2, fontVariantNumeric: 'tabular-nums' }}>
        {value}
      </Typography.Text>
      {hint && <Typography.Text type="secondary" style={{ fontSize: 11 }}>{hint}</Typography.Text>}
    </Flex>
  );
}

export function GatewayHealthPanel() {
  const [range, setRange] = useState('1h');
  const [summary, setSummary] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [reloadKey, setReloadKey] = useState(0);

  useEffect(() => {
    let active = true;
    async function load() {
      setLoading(true);
      setError('');
      try {
        const res = await api('/api/gateway/health-summary');
        if (active) setSummary(res);
      } catch (err) {
        if (active) {
          setSummary(null);
          setError(err?.message || '加载网关健康汇总失败');
        }
      } finally {
        if (active) setLoading(false);
      }
    }
    load();
    return () => { active = false; };
  }, [reloadKey]);

  const current = summary?.windows?.[range] || null;
  const health = summary?.health || null;

  return (
    <div
      aria-label="网关健康概览"
      style={{
        border: '1px solid var(--border, #e4e9f2)',
        borderRadius: 10,
        padding: '12px 14px',
        background: 'var(--card, #fff)',
      }}
    >
      <Flex justify="space-between" align="center" wrap gap={8}>
        <Space size={8} wrap>
          <Typography.Text strong>网关健康概览</Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            来自调用日志与熔断状态 · 成功率按 2xx 计算，499 计入中断，分位仅统计 &gt;0 样本
          </Typography.Text>
        </Space>
        <Space size={8}>
          <Segmented
            size="small"
            value={range}
            onChange={setRange}
            options={[
              { value: '1h', label: '近 1 小时' },
              { value: '24h', label: '近 24 小时' },
            ]}
          />
          <Button
            size="small"
            icon={<SyncOutlined aria-hidden />}
            loading={loading}
            onClick={() => setReloadKey(key => key + 1)}
          >
            刷新
          </Button>
        </Space>
      </Flex>
      {error ? (
        <Alert
          style={{ marginTop: 10 }}
          type="error"
          showIcon
          message="网关健康汇总加载失败"
          description={error}
        />
      ) : loading && !summary ? (
        <Typography.Text type="secondary" style={{ display: 'block', marginTop: 10 }}>加载中…</Typography.Text>
      ) : !current ? (
        <Typography.Text type="secondary" style={{ display: 'block', marginTop: 10 }}>暂无数据</Typography.Text>
      ) : (
        <Flex vertical gap={10} style={{ marginTop: 10 }}>
          <Flex wrap gap={18} rowGap={10}>
            <HealthMetric
              label="成功率"
              value={summaryRate(current.success_rate)}
              hint={current.success_rate == null
                ? '暂无请求'
                : `${current.success} 成功 / ${current.total} 请求`}
            />
            <HealthMetric
              label="请求数"
              value={formatNumber(current.total || 0)}
              hint={current.failed ? `失败 ${current.failed}` : (current.total ? '全部成功' : '窗口内无调用')}
            />
            <HealthMetric
              label="TTFT p50 / p95"
              value={`${summaryMs(current.ttft_ms?.p50)} / ${summaryMs(current.ttft_ms?.p95)}`}
              hint={`样本 ${current.ttft_ms?.samples ?? 0}`}
            />
            <HealthMetric
              label="延迟 p50 / p95"
              value={`${summaryMs(current.latency_ms?.p50)} / ${summaryMs(current.latency_ms?.p95)}`}
              hint={`样本 ${current.latency_ms?.samples ?? 0}`}
            />
          </Flex>
          <Flex wrap align="center" gap={6} rowGap={6}>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>错误分类</Typography.Text>
            {ERROR_SUMMARY_FIELDS.map(([field, label, color]) => (
              <Tag key={field} color={current.errors?.[field] ? color : 'default'} bordered={false}>
                {label} {current.errors?.[field] ?? 0}
              </Tag>
            ))}
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              合计 {current.errors?.total ?? 0} 失败
            </Typography.Text>
          </Flex>
          <Flex wrap align="center" gap={6} rowGap={6}>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>熔断状态</Typography.Text>
            <Tag color={health?.circuit_open ? 'red' : 'default'} bordered={false}>
              熔断 {health?.circuit_open ?? 0}
            </Tag>
            <Tag color={health?.denied ? 'orange' : 'default'} bordered={false}>
              拒绝 {health?.denied ?? 0}
            </Tag>
            <Tag color={health?.consecutive_errors_ge_3 ? 'gold' : 'default'} bordered={false}>
              连续错误 ≥3 {health?.consecutive_errors_ge_3 ?? 0}
            </Tag>
            {health?.accounts != null && (
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                监控账户 {health.accounts}
              </Typography.Text>
            )}
          </Flex>
        </Flex>
      )}
    </div>
  );
}

function formatDataSize(value) {
  if (value == null) return '—';
  const bytes = Number(value);
  if (!Number.isFinite(bytes) || bytes < 0) return '—';
  if (bytes < 1024) return `${bytes} B`;
  const units = ['KB', 'MB', 'GB', 'TB'];
  let size = bytes / 1024;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${size.toFixed(size >= 100 ? 0 : 1)} ${units[unit]}`;
}

function retentionPolicyLabel(policy) {
  if (!policy) return '—';
  if (policy.mode === 'expiry') return '到期即删';
  if (!policy.enabled || !(Number(policy.days) > 0)) return '已禁用';
  return `${policy.days} 天`;
}

export function DataRetentionPanel() {
  const [summary, setSummary] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [reloadKey, setReloadKey] = useState(0);

  useEffect(() => {
    let active = true;
    async function load() {
      setLoading(true);
      setError('');
      try {
        const res = await api('/api/admin/data-retention');
        if (active) setSummary(res);
      } catch (err) {
        if (active) {
          setSummary(null);
          setError(err?.message || '加载数据保留概览失败');
        }
      } finally {
        if (active) setLoading(false);
      }
    }
    load();
    return () => { active = false; };
  }, [reloadKey]);

  const dbInfo = summary?.db || null;
  const lastCleanup = summary?.last_cleanup || null;
  const tables = summary?.tables || {};
  const policies = summary?.policies || {};
  const entries = Object.entries(tables);

  return (
    <div
      aria-label="数据保留与归档"
      style={{
        border: '1px solid var(--border, #e4e9f2)',
        borderRadius: 10,
        padding: '12px 14px',
        background: 'var(--card, #fff)',
      }}
    >
      <Flex justify="space-between" align="center" wrap gap={8}>
        <Space size={8} wrap>
          <Typography.Text strong>数据保留与归档</Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            仅统计行数与占用，不读取行内容 · 过期数据按批清理
          </Typography.Text>
        </Space>
        <Button
          size="small"
          icon={<SyncOutlined aria-hidden />}
          loading={loading}
          onClick={() => setReloadKey(key => key + 1)}
        >
          刷新
        </Button>
      </Flex>
      {error ? (
        <Alert
          style={{ marginTop: 10 }}
          type="error"
          showIcon
          message="数据保留概览加载失败"
          description={error}
        />
      ) : loading && !summary ? (
        <Typography.Text type="secondary" style={{ display: 'block', marginTop: 10 }}>加载中…</Typography.Text>
      ) : !summary ? (
        <Typography.Text type="secondary" style={{ display: 'block', marginTop: 10 }}>暂无数据</Typography.Text>
      ) : (
        <Flex vertical gap={10} style={{ marginTop: 10 }}>
          <Flex wrap gap={18} rowGap={10}>
            <HealthMetric
              label="DB 文件大小"
              value={formatDataSize(dbInfo?.size_bytes)}
              hint={dbInfo
                ? `${formatNumber(dbInfo.page_count || 0)} 页 · 每页 ${formatDataSize(dbInfo.page_size)}`
                : undefined}
            />
            <HealthMetric
              label="空闲页（freelist）"
              value={formatDataSize(dbInfo?.freelist_bytes)}
              hint={dbInfo
                ? `${formatNumber(dbInfo.freelist_count || 0)} / ${formatNumber(dbInfo.page_count || 0)} 页`
                : undefined}
            />
            <HealthMetric
              label="最近清理"
              value={lastCleanup?.at || '尚未运行'}
              hint={lastCleanup
                ? `本次删除 ${formatNumber(lastCleanup.total || 0)} 行`
                : '每 6 小时随调度器检查'}
            />
          </Flex>
          <div style={{ overflowX: 'auto' }}>
            <div role="table" aria-label="数据表保留策略" style={{ minWidth: 420, fontSize: 12 }}>
              <div
                role="row"
                style={{
                  display: 'grid',
                  gridTemplateColumns: 'minmax(150px, 1.4fr) 90px 100px 90px',
                  gap: 8,
                  padding: '4px 0',
                  borderBottom: '1px solid var(--border, #e4e9f2)',
                  color: 'var(--text-secondary, #667085)',
                }}
              >
                <span role="columnheader">表名</span>
                <span role="columnheader" style={{ textAlign: 'right' }}>行数</span>
                <span role="columnheader" style={{ textAlign: 'right' }}>保留策略</span>
                <span role="columnheader" style={{ textAlign: 'right' }}>占用</span>
              </div>
              {entries.map(([name, info]) => {
                const policy = policies[name];
                const disabled = policy?.mode === 'days' && !policy?.enabled;
                return (
                  <div
                    role="row"
                    key={name}
                    style={{
                      display: 'grid',
                      gridTemplateColumns: 'minmax(150px, 1.4fr) 90px 100px 90px',
                      gap: 8,
                      padding: '4px 0',
                      alignItems: 'center',
                      borderBottom: '1px solid var(--border, #eef2f7)',
                    }}
                  >
                    <span
                      role="cell"
                      style={{ fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace', overflowWrap: 'anywhere' }}
                    >
                      {name}
                    </span>
                    <span role="cell" style={{ textAlign: 'right', fontVariantNumeric: 'tabular-nums' }}>
                      {info?.exists ? formatNumber(info.rows || 0) : '—'}
                    </span>
                    <span role="cell" style={{ textAlign: 'right' }}>
                      <Tag
                        color={disabled ? 'default' : (policy?.mode === 'expiry' ? 'blue' : 'default')}
                        bordered={false}
                        style={{ marginInlineEnd: 0 }}
                      >
                        {retentionPolicyLabel(policy)}
                      </Tag>
                    </span>
                    <span role="cell" style={{ textAlign: 'right', fontVariantNumeric: 'tabular-nums' }}>
                      {info?.bytes == null ? '—' : formatDataSize(info.bytes)}
                    </span>
                  </div>
                );
              })}
            </div>
          </div>
        </Flex>
      )}
    </div>
  );
}

export function GatewaySettings() {
  return (
    <Flex vertical gap={12} className="gateway-form">
      <GatewayHealthPanel />
      <DataRetentionPanel />
      <Form.Item name={['gateway', 'enabled']} label="启用统一四端 API 网关" valuePropName="checked">
        <Switch />
      </Form.Item>
      <Flex gap={12}>
        <Form.Item
          name={['gateway', 'api_prefix']}
          label="统一 API 后缀 / 前缀"
          tooltip="实时生效，无需重启。示例：/v1、/od/v1、/gateway/v1"
          style={{ flex: 1 }}
        >
          <Input placeholder="/v1" spellCheck={false} />
        </Form.Item>
        <Form.Item
          name={['gateway', 'public_base_url']}
          label="对外展示域名（可选）"
          tooltip="留空则前端自动使用当前浏览器访问域名"
          style={{ flex: 1 }}
        >
          <Input placeholder="https://api.example.com" spellCheck={false} />
        </Form.Item>
      </Flex>
      <Flex gap={12}>
        <Form.Item name={['gateway', 'default_strategy']} label="默认调度策略" style={{ flex: 1 }}>
          <Select options={STRATEGY_OPTIONS} />
        </Form.Item>
      </Flex>
      <Flex gap={12}>
        <Form.Item name={['gateway', 'circuit_breaker_threshold']} label="熔断连续失败阈值" style={{ flex: 1 }}>
          <InputNumber min={1} max={20} precision={0} style={{ width: '100%' }} />
        </Form.Item>
        <Form.Item name={['gateway', 'circuit_breaker_cooldown_sec']} label="熔断冷却时间（秒）" style={{ flex: 1 }}>
          <InputNumber min={5} max={3600} precision={0} style={{ width: '100%' }} />
        </Form.Item>
        <Form.Item name={['gateway', 'request_timeout_sec']} label="上游超时（秒）" style={{ flex: 1 }}>
          <InputNumber min={10} max={600} style={{ width: '100%' }} />
        </Form.Item>
      </Flex>
      <Flex gap={12}>
        <Form.Item name={['gateway', 'fallback_input_per_m']} label="未收录模型兜底输入价 (OD币/1M)" style={{ flex: 1 }}>
          <InputNumber min={0} step={0.1} style={{ width: '100%' }} />
        </Form.Item>
        <Form.Item name={['gateway', 'fallback_output_per_m']} label="未收录模型兜底输出价 (OD币/1M)" style={{ flex: 1 }}>
          <InputNumber min={0} step={0.1} style={{ width: '100%' }} />
        </Form.Item>
      </Flex>
    </Flex>
  );
}
