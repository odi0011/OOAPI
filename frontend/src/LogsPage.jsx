import LogDetail, { NativeModel } from './LogDetail';
import LoadingIcon from './LoadingIcon';
import { ArrowDownOutlined, ArrowUpOutlined } from '@ant-design/icons';
import { Database } from 'lucide-react';
import CacheRing from './CacheRing';
import { ModelIcon } from './Models';
import { GroupFactor, GroupIcon } from './GroupIcon';
import { CLIENT_CATALOG, clientIcon, clients as clientCatalogMap } from './clientIcons';
import { GitHubActivity } from '@/components/ui/github-activity';
import { SubscriptionCalendar } from '@/components/ui/subscription-calendar';
import TokenMilestoneCard from './TokenMilestoneCard';
import UsageTrend from './UsageTrend';
import { buildDailyContributions, buildGroupActivity, buildModelActivity, formatTokens } from './logAnalytics';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  App, Button, Card, DatePicker, Flex, Input, Segmented, Select, Table, Tabs, Tag, Tooltip, Typography,
} from 'antd';
import { ReloadOutlined, SearchOutlined } from '@ant-design/icons';
import { api } from './api';
import { fmtOD } from './shared';

const { Text } = Typography;

const CATEGORY_LABELS = {
  auth: { label: '登录注册', color: 'blue' },
  usage: { label: '调用记录', color: 'green' },
  access: { label: '访问记录', color: 'cyan' },
  redeem: { label: '兑换记录', color: 'gold' },
  mutate: { label: '修改记录', color: 'purple' },
};

const number = n => Number(n || 0).toLocaleString('zh-CN');
const duration = ms => !ms ? '—' : ms < 1000 ? ms + ' ms' : (Math.round(ms / 10) / 100).toFixed(2) + ' s';
const protocols = {openai_images:'图片生成',openai:'Chat Completions',openai_responses:'Responses',openai_responses_compact:'Responses Compact',
  claude:'Claude',gemini:'Gemini',plain:'Plain'};

function Tokens({row:r}) {
  const read = r.cache_read_tokens || 0, write = r.cache_write_tokens || 0;
  const ratio = r.prompt_tokens && !r.legacy_cache_unverified ? Math.min(100, read * 100 / r.prompt_tokens) : null;
  const tone = ratio == null ? undefined : ratio < 30 ? 'bad' : ratio < 80 ? 'warn' : 'good';
  const emptyCache = r.legacy_cache_unverified || !read;
  return <Tooltip title={<div>输入 {number(r.prompt_tokens)} · 输出 {number(r.completion_tokens)}<br/>
    缓存读取 {number(read)} · 写入 {number(write)} · 命中率 {ratio == null ? '—' : ratio.toFixed(1)+'%'}
    {r.legacy_cache_unverified && <><br/>旧版未解析 DeepSeek 缓存字段，原记录为 0，实际命中未知</>}</div>}>
    <div className="log-tokens">
      <div><span><ArrowDownOutlined aria-label="输入" />{number(r.prompt_tokens)}</span>
        <span><ArrowUpOutlined aria-label="输出" />{number(r.completion_tokens)}</span></div>
      <small className="log-cache">
        <span className={'log-cache-read' + (emptyCache ? ' is-empty' : '')}>
          <Database size={12} strokeWidth={1.9} aria-hidden="true" />
          <span className="sr-only">缓存读取 </span>
          {r.legacy_cache_unverified ? '—' : number(read)}
        </span>
        <span className="log-cache-hit" data-tone={tone}>
          <CacheRing ratio={ratio} />
          <span className="sr-only">缓存命中 </span>
          {ratio == null ? '—' : ratio.toFixed(1)+'%'}
        </span>
      </small>
    </div>
  </Tooltip>;
}

function Timing({row:r}) {
  const first = r.ttft_ms, total = r.latency_ms;
  const measured = first > 0 && first < total;
  const rate = measured && r.completion_tokens > 1 ? (r.completion_tokens-1)*1000/(total-first) : null;
  const tone = !measured ? undefined : first <= 1000 ? 'good' : first <= 3000 ? 'warn' : 'bad';
  return <div className="log-timing">
    <span>首字</span><b data-tone={tone}>{measured ? duration(first) : '—'}</b>
    <span>总耗时</span><b>{duration(total)}</b>
    <span>输出</span><b>{rate == null ? '—' : rate.toFixed(1)+' tok/s'}</b>
  </div>;
}

const legacyPaths = {openai:'/chat/completions',openai_responses:'/responses',
  openai_responses_compact:'/responses/compact',claude:'/messages',plain:'/chat'};
const effortNames = {none:'关闭',minimal:'极低',low:'低',medium:'中',high:'高',xhigh:'极高',
  default:'默认',max:'最高',ultra:'超高',adaptive:'自适应',auto:'自动'};
const typeColors = {生图:'purple', WS:'purple', Live:'magenta', 流式:'blue', 同步:'default' };
function requestType(r) {
  if (r.protocol === 'openai_images') return '生图';
  const transport = String(r.request_type || r.protocol || '').toLowerCase();
  if (['ws','websocket'].includes(transport)) return 'WS';
  if (transport === 'live') return 'Live';
  return r.is_stream == null ? '—' : r.is_stream ? '流式' : '同步';
}
const compact = r => r.protocol === 'openai_responses_compact' || /[/]responses[/]compact[/]?$/.test(r.endpoint || '');
const failedStatus = r => r.status_code != null && Number(r.status_code) !== 200;
function RequestTags({row}) {
  const type = requestType(row);
  return <Flex align="center" gap={5}>
    {type === '—' ? '—' : <Tag bordered={false} color={typeColors[type]}>{type}</Tag>}
    {compact(row) && <Tag bordered={false} color="cyan">压缩</Tag>}
  </Flex>;
}
const pathFor = r => r.endpoint || legacyPaths[r.protocol] || '—';
const clientIdByName = Object.fromEntries(CLIENT_CATALOG.map((item) => [item.name.toLowerCase(), item.id]));

function ClientTag({ row, icons }) {
  const cid = row.client_id || '';
  const cname = row.client_name || (cid ? clientCatalogMap[cid] : '');
  if (!cid && !cname) return null;
  const label = cname || cid;
  const src = clientIcon(cid, icons);
  const tip = [
    label,
    row.client_version && `v${row.client_version}`,
    row.client_ua && row.client_ua !== label && row.client_ua,
  ].filter(Boolean).join(' · ');
  return (
    <Tooltip title={tip}>
      <span className="log-client-tag">
        <LoadingIcon className="log-client-icon" src={src} fallback={label} size={14} />
        <span className="log-client-name">{label}</span>
      </span>
    </Tooltip>
  );
}

function GroupDetail({ group }) {
  const keys = (group.keys || []).join('、') || '—';
  const models = (group.models || []).join('、') || '—';
  return (
    <span className="cal-group-detail">

      <span className="cal-kv"><small>密钥</small><b title={keys}>{keys}</b></span>
      <span className="cal-kv"><small>模型</small><b title={models}>{models}</b></span>
      <span className="cal-kv-pair">
        <span><small>总词元</small><b>{formatTokens(group.tokens)}</b></span>
        <span><small>消耗（OD币）</small><b title={`${fmtOD(group.cost)} OD币`}>{fmtOD(group.cost)}</b></span>
      </span>
    </span>
  );
}

function OverviewSkeleton() {
  return (
    <div className="logs-overview" aria-busy="true" aria-label="概览加载中">
      <div className="logs-widget logs-skeleton gh-skeleton">
        <div className="logs-sk-row"><i className="logs-sk-line" style={{ width: '52%' }} /><i className="logs-sk-line short" style={{ width: '20%' }} /></div>
        <div className="logs-sk-heat">{Array.from({ length: 189 }, (_, i) => <i key={i} />)}</div>
        <div className="logs-sk-panel">
          <span className="logs-sk-avatar" />
          <div><i className="logs-sk-line" style={{ width: '58%' }} /><i className="logs-sk-line short" style={{ width: '32%' }} /></div>
        </div>
      </div>
      <div className="logs-widget logs-skeleton cal-skeleton">
        <div className="logs-sk-row"><i className="logs-sk-line" style={{ width: '42%' }} /><i className="logs-sk-line short" style={{ width: '14%' }} /></div>
        <div className="logs-sk-week">{Array.from({ length: 7 }, (_, i) => <i key={i} />)}</div>
        <div className="logs-sk-cal">{Array.from({ length: 35 }, (_, i) => <i key={i} />)}</div>
      </div>
      <div className="logs-widget logs-skeleton trend-skeleton">
        <div className="logs-sk-kpis">
          {Array.from({ length: 4 }, (_, i) => (
            <div key={i}><i className="logs-sk-line short" style={{ width: '46%' }} /><i className="logs-sk-line" style={{ width: '68%' }} /><i className="logs-sk-line short" style={{ width: '34%' }} /></div>
          ))}
        </div>
        <div className="logs-sk-legend">{Array.from({ length: 4 }, (_, i) => <i key={i} />)}</div>
        <div className="logs-sk-chart">
          <svg viewBox="0 0 600 120" preserveAspectRatio="none" aria-hidden="true">
            <path d="M0 92 C80 70, 130 82, 190 58 S300 76, 380 42 S510 54, 600 22" />
            <path d="M0 106 C90 96, 140 100, 210 82 S340 92, 420 68 S520 74, 600 54" />
          </svg>
        </div>
      </div>
    </div>
  );
}

export function LogsPage({ isAdminView = false, isSuperadmin = false }) {
  const { message } = App.useApp();
  const [category, setCategory] = useState('all');
  const [filters,setFilters] = useState({});
  const [dates,setDates] = useState(null);
  const [facets,setFacets] = useState({});
  const revision = useRef(0);
  const loadFacets = useCallback(() => api('/api/logs/facets?global_view='+isAdminView)
    .then(setFacets).catch(err=>message.error(err.message)), [isAdminView,message]);
  useEffect(()=>{loadFacets();},[loadFacets]);
  const [q, setQ] = useState('');
  const [loading, setLoading] = useState(true);
  const [auditLogs, setAuditLogs] = useState([]);
  const [detail,setDetail] = useState(null);
  const host = useRef(null);
  const [width, setWidth] = useState(1200);
  useEffect(() => {
    const observer = new ResizeObserver(([entry]) => setWidth(entry.contentRect.width));
    observer.observe(host.current);
    return () => observer.disconnect();
  }, []);
  const [usageLogs, setUsageLogs] = useState([]);
  const [modelIcons, setModelIcons] = useState({});
  const [clientIcons, setClientIcons] = useState({});
  const [overviewLogs, setOverviewLogs] = useState([]);
  const [todayUsage, setTodayUsage] = useState(null);
  const [milestone, setMilestone] = useState(null);
  const [overviewLoading, setOverviewLoading] = useState(true);
  const [activeTab, setActiveTab] = useState('usage');

  const showSensitive = isAdminView && isSuperadmin;

  const auditQuery = activeTab === 'usage' ? '' : q.trim();
  const load = useCallback(async () => {
    const seq=++revision.current;
    setLoading(true);
    try {
      const endpoint = isAdminView ? '/api/admin/logs' : '/api/logs/my';
      const params = new URLSearchParams({ category, limit: isAdminView ? '150' : '100' });
      for (const [k,v] of Object.entries(filters)) if(v) params.set('f_'+k,v);
      if(dates){params.set('f_from',dates[0].format('YYYY-MM-DD'));params.set('f_to',dates[1].format('YYYY-MM-DD'));}
      if (auditQuery) params.set('q', auditQuery);
      const data = await api(`${endpoint}?${params.toString()}`);
      if(seq!==revision.current) return;
      setAuditLogs(data.audit_logs || []);
      setUsageLogs(data.usage_logs || []);
      if (data.model_icons) setModelIcons(data.model_icons);
      if (data.client_icons) setClientIcons(data.client_icons);
    } catch (err) {
      message.error(err.message);
    } finally {
      if(seq===revision.current) setLoading(false);
    }
  }, [isAdminView, category, auditQuery, message, filters, dates]);
  const loadOverview = useCallback(async () => {
    setOverviewLoading(true);
    try {
      const endpoint = isAdminView ? '/api/admin/logs' : '/api/logs/my';
      const [ov, today, ms] = await Promise.all([
        api(`${endpoint}?category=usage&limit=300`).catch(() => ({ usage_logs: [] })),
        api(`/api/logs/today?global_view=${isAdminView}`).catch(() => null),
        isAdminView ? Promise.resolve(null) : api('/api/logs/milestone').catch(() => null),
      ]);
      setOverviewLogs(ov?.usage_logs || []);
      setTodayUsage(today);
      setMilestone(ms);
    } finally {
      setOverviewLoading(false);
    }
  }, [isAdminView]);

  useEffect(() => { load(); }, [load]);
  useEffect(() => { loadOverview(); }, [loadOverview]);

  const modelActivity = useMemo(() => buildModelActivity(overviewLogs), [overviewLogs]);
  const groupActivity = useMemo(() => buildGroupActivity(overviewLogs), [overviewLogs]);
  const contributions = useMemo(() => buildDailyContributions(overviewLogs, 36), [overviewLogs]);
  const modelRepos = useMemo(() => modelActivity.slice(0, 8).map(item => ({
    name: item.name,
    count: item.tokens,
    logo: <ModelIcon app={item.iconData.app} model={item.iconData.model} icons={item.iconData.icons} size={18} />,
  })), [modelActivity]);
  const modelTokenTotal = useMemo(() => modelActivity.reduce((sum, item) => sum + item.tokens, 0), [modelActivity]);
  const calendarSubscriptions = useMemo(() => {
    const days = new Map();
    for (const row of overviewLogs) {
      const date = row.created_at?.slice(0,10);
      if (!date) continue;
      if (!days.has(date)) days.set(date, []);
      days.get(date).push(row);
    }
    return [...days].flatMap(([date,logs])=>buildGroupActivity(logs).map(group=>({
      id: date+'-'+group.id, date, name: group.name,
      icon: <GroupIcon apps={group.apps} size={15}/>,
      color:'#315fde', details:<GroupDetail group={group}/>
    })));
  },[overviewLogs]);
  const refresh = () => { load(); loadOverview(); loadFacets(); };

  const activeModelIcons = facets.model_icons || modelIcons;
  const activeClientIcons = facets.client_icons || clientIcons;
  const facetMeta = facets.meta || {};
  const facetLabel = (field, v, display) => {
    if (field === 'group') {
      const apps = facetMeta.group?.[v];
      return <span className="entity-opt">{!!apps?.length && <GroupIcon apps={apps} size={18} />}<span>{display}</span></span>;
    }
    if (field === 'app') {
      const info = facetMeta.app?.[v];
      return <span className="entity-opt"><LoadingIcon src={info?.icon} fallback={display} size={16} /><span>{display}</span></span>;
    }
    if (field === 'model' || field === 'native') {
      const info = facetMeta[field]?.[v];
      const app = { id: info?.app || 'gateway', icon: info?.icon || '/static/icons/odai-logo.png' };
      return <span className="entity-opt"><ModelIcon app={app} model={{ id: v, name: v }} icons={activeModelIcons} size={16} /><span>{display}</span></span>;
    }
    if (field === 'client') {
      const cid = facetMeta.client?.[v] || clientIdByName[String(v).toLowerCase()] || (Object.hasOwn(clientCatalogMap, v) ? v : '');
      return <span className="entity-opt"><LoadingIcon className="log-client-icon" src={clientIcon(cid, activeClientIcons)} fallback={display} size={15} /><span>{display}</span></span>;
    }
    if (field === 'user') {
      const avatar = facetMeta.user?.[v] || '';
      return <span className="entity-opt"><LoadingIcon className="facet-avatar" src={avatar} fallback={display} size={18} /><span>{display}</span></span>;
    }
    return display;
  };
  const visibleLogs = usageLogs.filter(r => !q.trim() || [r.model,r.native_model,r.native_label,r.status_label,r.key_name,r.key_prefix,r.group_name,r.account_name,r.account_id != null ? `#${r.account_id}` : '',r.client_name,r.client_id,r.client_ua,r.protocol,r.username,r.client_ip,pathFor(r),r.reasoning_effort,effortNames[r.reasoning_effort],requestType(r),compact(r) ? '压缩' : ''].some(v=>v?.toLowerCase().includes(q.trim().toLowerCase())));
  const mobile = width < 790;
  const user = r => <div className="log-identity log-user">
    <LoadingIcon src={r.avatar} fallback={r.username || '—'} size={28} />
    <div className="log-pair"><b title={r.username}>{r.username || '—'}</b>
      <small title={r.client_ip || r.ip}>{r.client_ip || r.ip || '—'}</small></div>
  </div>;
  const time = r => <div className="log-pair"><b>{r.created_at?.slice(11,19) || '—'}</b><small>{r.created_at?.slice(0,10)}</small></div>;
  const model = r => {
    const sameOpenAIModel = (r.native_app || r.icon_app) === 'openai' && r.native_model === r.model;
    const app = {id:r.native_app || r.icon_app || 'gateway',icon:r.native_icon || '/static/icons/odai-logo.png'};
    return <div className="log-identity"><ModelIcon app={app} model={{id:r.model || '',name:r.model || ''}} icons={r.model_icons} size={21}/>
      <div className="log-pair"><b title={r.model}>{r.model || '—'}</b>
        {r.native_model ? !sameOpenAIModel && <NativeModel row={r} showRate={showSensitive}/> : <small title={[protocols[r.protocol] || r.protocol, pathFor(r), !r.endpoint && legacyPaths[r.protocol] && "推断"].filter(Boolean).join(" · ")}>{pathFor(r)}</small>}</div></div>;
  };
  const group = r => {
    const sub = showSensitive
      ? (r.account_name || (r.account_id != null ? `#${r.account_id}` : '—'))
      : (r.account_id != null ? `#${r.account_id}` : null);
    const subTitle = showSensitive
      ? [r.account_name, r.account_id != null && `#${r.account_id}`].filter(Boolean).join(' · ')
      : (r.account_id != null ? `账户 #${r.account_id}` : undefined);
    return <div className="log-identity">
      {!!r.group_apps?.length && <GroupIcon size={25} apps={r.group_apps}/>}
      <div className="log-pair">
        <b title={r.group_name}>{r.group_name || '历史未留存'}</b>
        {(sub || r.group_factor!=null) && <small className="log-group-meta" title={subTitle}>
          <GroupFactor value={r.group_factor}/><span className="log-account-id">{sub}</span>
        </small>}
      </div>
    </div>;
  };
  const key = r => <div className="log-pair"><b title={r.backfilled ? '旧记录，按迁移时可查信息补录' : r.key_name}>{r.key_name || '历史未留存'}</b>
    <small title={r.key_prefix} className="log-prefix">{r.key_prefix || '—'}</small></div>;
  const fee = r => {
    const imageWithoutCost = r.protocol === 'openai_images' && !(r.price_snapshot?.version === 2 && r.price_snapshot?.meter?.known);
    const failedZero = r.status_code >= 400 && !r.cost_od && !r.upstream_cost_od && !r.profit_od;
    const hasProfit = showSensitive && r.profit_od != null && !imageWithoutCost && !failedZero;
    const profitColor = r.profit_od < 0 ? '#cf3646' : r.profit_od > 0 ? '#00865f' : undefined;
    return (
      <div className="log-pair log-charge">
        <b title={`${fmtOD(r.cost_od)} OD币`}>{fmtOD(r.cost_od)}</b>
        {hasProfit && (
          <small className="log-profit" title={`毛利：${fmtOD(r.profit_od)} OD币`}>
            毛利：<span style={{ color: profitColor }}>{fmtOD(r.profit_od)}</span>
          </small>
        )}
      </div>
    );
  };
  const status = r => {
    if (r.status_code >= 200 && r.status_code < 300) return <Tag bordered={false} color="success">{r.status_code}</Tag>;
    const reason = r.status_hint || (r.error?.includes('11128') ? '渠道未经上游授权 · 11128'
      : r.error?.includes('11148') ? '工具调用与结果不匹配 · 11148' : r.error || '请求失败');
    return <Tooltip title={`HTTP ${r.status_code} · ${reason}`}><Tag tabIndex={0} aria-label={reason} bordered={false} color="error">{r.status_label || r.status_code}</Tag></Tooltip>;
  };
  const effort = r => effortNames[r.reasoning_effort] || r.reasoning_effort || '—';
  const col = (title, render, width, fixed) => ({title,key:title,width,fixed,render:(_,r)=>render(r)});
  const usageColumns = [
    col('时间',time,99,'left'),
    ...(isAdminView ? [col('用户 / IP',user,163)] : []),
    col('模型 / 上游 ID',model,224),
    col('账户所有',r=>r.owner?.username?<span><LoadingIcon size={22} src={r.owner.avatar} fallback={r.owner.username}/> {r.owner.username}</span>:'—',130),
    col('KEY',key,168),
    col(showSensitive?'分组 / 上游':'分组',group,145),
    col('用量',r=>r.protocol==='openai_images'?<span>{r.status_code===200?1:0} 张</span>:<Tokens row={r}/>,188),
    col('扣费 (OD币)', fee, showSensitive ? 132 : 115),
    col('耗时',r=><Timing row={r}/>,155),
    col('端点',r=><div className="log-pair log-endpoint-cell">
      <ClientTag row={r} icons={clientIcons} />
      <small title={r.endpoint || '按协议推断'}>{pathFor(r)}</small>
      <small>{protocols[r.protocol] || r.protocol}</small>
    </div>,186),
    col('类型',r=><RequestTags row={r}/>,122),
    col('推理强度',r=><span title={[r.reasoning_effort,r.effective_effort].filter(Boolean).join(' → ')}>
      {effort(r)}{r.effective_effort && <small style={{display:'block',color:'var(--ant-color-text-secondary, #667792)'}}>↳ {effortNames[r.effective_effort] || r.effective_effort}</small>}
    </span>,96),
    ...(!isAdminView ? [col('IP',r=><div className="log-pair"><small title={r.client_ip}>{r.client_ip || '—'}</small></div>,136)] : []),
    col('状态',status,108,'right')
  ];
  const usageWidth = usageColumns.reduce((sum,column)=>sum+column.width,0);
  const categoryTag = r => {
    const m = CATEGORY_LABELS[r.category] || {label:r.category,color:'default'};
    return <Tag color={m.color}>{m.label}</Tag>;
  };
  const auditColumns = mobile ? [col('操作记录',r=><div className="log-mobile">
    <div>{isAdminView ? user(r) : categoryTag(r)}{time(r)}</div>
    <b>{r.action}</b><span>{r.summary}</span></div>)] : [
    col('时间',time,106), ...(isAdminView ? [col('用户 / IP',user,'23%')] : []),
    col('分类',categoryTag,100),col('动作',r=><Text code>{r.action}</Text>,'19%'),
    col('摘要',r=><div className="log-pair"><span>{r.summary}</span>{r.target_name && <small>{r.target_name}</small>}</div>)
  ];

  return (
    <div ref={host} className="logs-page">
      {overviewLoading ? <OverviewSkeleton /> : (
        <div className="logs-overview">
          <GitHubActivity
            className="gh-activity-shell"
            style={{ width: '100%' }}
            contributions={contributions}
            repos={modelRepos}
            heading={`模型用量 · ${formatTokens(modelTokenTotal, true)} 词元`}
            label="模型排行"
            cellSize={11}
            showMonths months={8}
            accent="#39d353"
          />
          {isAdminView ? (
            <div className="logs-widget sub-cal-shell">
              <SubscriptionCalendar
                subscriptions={calendarSubscriptions}
                showNavigation
                summaryLabel="分组"
                summaryValue={groupActivity.length}
              />
            </div>
          ) : (
            <TokenMilestoneCard data={milestone} />
          )}
          <UsageTrend data={todayUsage} />
        </div>
      )}
      <Card className="logs-panel" size="small">
      <Flex wrap gap={8} align="center" style={{ marginBottom: 12 }} className="logs-toolbar">
          <Input
            size="small"
            allowClear
            prefix={<SearchOutlined />}
            placeholder={activeTab === 'usage' ? '模型、KEY、分组、客户端、IP' : '搜索动作或摘要'}
            aria-label="搜索日志"
            value={q}
            onChange={(e) => setQ(e.target.value)}
            onPressEnter={load}
            style={{ width: 180 }}
          />
          <Segmented
            aria-label="日志分类"
            className="log-categories"
            size="small"
            value={category}
            onChange={(val) => {
              setCategory(val);
              if (val === 'usage') setActiveTab('usage');
              else if (val !== 'all') setActiveTab('audit');
            }}
            options={[
              { label: '全部', value: 'all' },
              { label: '调用记录', value: 'usage' },
              { label: '登录注册', value: 'auth' },
              { label: '兑换记录', value: 'redeem' },
              { label: '修改记录', value: 'mutate' },
              { label: '访问记录', value: 'access' },
            ]}
          />
          <Button size="small" icon={<ReloadOutlined />} onClick={refresh} loading={loading}>
            刷新
          </Button>
      </Flex>

      {activeTab==='usage' && <Flex wrap gap={7} align="center" className="log-facets">
        {Object.entries({group:'分组',app:'应用',key:'Key',model:'模型',native:'上游模型',
          client:'客户端',type:'请求类型',endpoint:'端点',effort:'推理强度',status:'状态',...(isAdminView ? {user:'用户'}:{})})
          .map(([field,label])=><Select key={field} size="small" showSearch allowClear
            aria-label={'筛选'+label} placeholder={label} optionFilterProp="search"
            value={filters[field]} popupMatchSelectWidth={field==='key'?300:224}
            onChange={v=>setFilters(prev=>({...prev,[field]:v}))}
            options={(field==='type'?Object.keys(typeColors):facets[field]||[]).map(v=>{
              const display=field==='effort'?effortNames[v]||v:field==='status'?({200:'200 成功',400:'400 请求错误',429:'429 限流',503:'503 暂不可用'})[v]||v:v;
              return {value:v,search:v+' '+display,label:facetLabel(field,v,display)};
            })}/>)}
        <DatePicker.RangePicker size="small" value={dates} onChange={setDates} placeholder={['开始日期','结束日期']}/>
        <Button size="small" type="link" onClick={()=>{setFilters({});setDates(null);setQ('');}}>重置</Button>
      </Flex>}

      {loading && !usageLogs.length && !auditLogs.length ? <div className="logs-widget logs-skeleton sk-records" aria-label="日志加载中" aria-busy="true">
        {Array.from({length:6},(_,i)=><div key={i}>{Array.from({length:6},(_,j)=><i key={j}/>)}</div>)}
      </div> : <Tabs
        activeKey={activeTab}
        onChange={setActiveTab}
        items={[
          {
            key: 'usage',
            label: `API 调用记录 (${visibleLogs.length})`,
            children: (
              <Table
                size="small"
                rowKey="id"
                loading={loading}
                className="usage-table record-table" tableLayout="fixed"
                rowClassName={r => failedStatus(r) ? 'record-failed-row' : ''}
                dataSource={visibleLogs}
                columns={usageColumns}
                onRow={showSensitive ? row=>({tabIndex:0,className:'trace-row','aria-haspopup':'dialog',
                  onClick:()=>{if (!window.getSelection()?.toString()) setDetail(row);},
                  onKeyDown:e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();setDetail(row);}}
                }) : undefined}
                scroll={{x:usageWidth}}
                pagination={{ pageSize: 20, showSizeChanger: false, hideOnSinglePage:true }}
              />
            ),
          },
          {
            key: 'audit',
            label: `操作审计日志 (${auditLogs.length})`,
            children: (
              <Table
                size="small"
                rowKey="id"
                loading={loading}
                dataSource={auditLogs}
                columns={auditColumns}
                tableLayout="fixed" showHeader={!mobile} className="usage-table"
                pagination={{ pageSize: 20, showSizeChanger: false }}
              />
            ),
          },
        ]}
      />}
      {detail && showSensitive && <LogDetail key={detail.id} row={detail} clientIcons={clientIcons} onClose={()=>setDetail(null)}/>}
      </Card>
    </div>
  );
}
