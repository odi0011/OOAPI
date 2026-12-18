import LogDetail, { NativeModel } from './LogDetail';
import LoadingIcon from './LoadingIcon';
import { ArrowDownOutlined, ArrowUpOutlined } from '@ant-design/icons';
import { Archive } from 'lucide-react';
import { ModelIcon } from './Models';
import { GroupIcon } from './GroupIcon';
import { GitHubActivity } from '@/components/ui/github-activity';
import { SubscriptionCalendar } from '@/components/ui/subscription-calendar';
import UsageTrend from './UsageTrend';
import { buildDailyContributions, buildGroupActivity, buildModelActivity, formatTokens } from './logAnalytics';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  App, Button, Card, Flex, Input, Segmented, Select, Table, Tabs, Tag, Tooltip, Typography,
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
const protocols = {openai:'Chat Completions',openai_responses:'Responses',openai_responses_compact:'Responses Compact',
  claude:'Claude',gemini:'Gemini',plain:'Plain'};

function CacheRing({ ratio }) {
  const r = 5.5, c = 2 * Math.PI * r;
  const pct = ratio == null ? 0 : Math.min(100, Math.max(0, ratio));
  return (
    <svg className="cache-ring" viewBox="0 0 16 16" width="13" height="13" aria-hidden="true">
      <circle className="cache-ring-track" cx="8" cy="8" r={r} fill="none" strokeWidth="2.3" />
      {pct > 0 && (
        <circle
          className="cache-ring-arc"
          cx="8"
          cy="8"
          r={r}
          fill="none"
          stroke="currentColor"
          strokeWidth="2.3"
          strokeDasharray={c}
          strokeDashoffset={c * (1 - pct / 100)}
          transform="rotate(-90 8 8)"
        />
      )}
    </svg>
  );
}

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
        <span className="log-cache-hit" data-tone={tone}>
          <CacheRing ratio={ratio} />
          <span className="sr-only">缓存命中 </span>
          {ratio == null ? '—' : ratio.toFixed(1)+'%'}
        </span>
        <span className={'log-cache-read' + (emptyCache ? ' is-empty' : '')}>
          <Archive size={12} strokeWidth={1.9} aria-hidden="true" />
          <span className="sr-only">缓存读取 </span>
          {r.legacy_cache_unverified ? '—' : number(read)}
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
  max:'最高',ultra:'超高',adaptive:'自适应',auto:'自动'};
const typeColors = { WS:'purple', Live:'magenta', 流式:'blue', 同步:'default' };
const typeOptions = ['全部类型', ...Object.keys(typeColors)].map(label => ({label, value:label}));
function requestType(r) {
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
  const [typeFilter, setTypeFilter] = useState('全部类型');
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
  const [overviewLogs, setOverviewLogs] = useState([]);
  const [overviewLoading, setOverviewLoading] = useState(true);
  const [activeTab, setActiveTab] = useState('usage');

  const showSensitive = isAdminView && isSuperadmin;

  const auditQuery = activeTab === 'usage' ? '' : q.trim();
  const load = useCallback(async () => {
    setLoading(true);
    try {
      const endpoint = isAdminView ? '/api/admin/logs' : '/api/logs/my';
      const params = new URLSearchParams({ category, limit: isAdminView ? '150' : '100' });
      if (auditQuery) params.set('q', auditQuery);
      const data = await api(`${endpoint}?${params.toString()}`);
      setAuditLogs(data.audit_logs || []);
      setUsageLogs(data.usage_logs || []);
    } catch (err) {
      message.error(err.message);
    } finally {
      setLoading(false);
    }
  }, [isAdminView, category, auditQuery, message]);
  const loadOverview = useCallback(async () => {
    setOverviewLoading(true);
    try {
      const endpoint = isAdminView ? '/api/admin/logs' : '/api/logs/my';
      const data = await api(`${endpoint}?category=usage&limit=300`);
      setOverviewLogs(data.usage_logs || []);
    } catch {
      setOverviewLogs([]);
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
  const refresh = () => { load(); loadOverview(); };

  const visibleLogs = usageLogs.filter(r => typeFilter === '全部类型' || requestType(r) === typeFilter).filter(r => !q.trim() || [r.model,r.native_model,r.native_label,r.key_name,r.key_prefix,r.group_name,r.protocol,r.username,r.client_ip,pathFor(r),r.reasoning_effort,effortNames[r.reasoning_effort],requestType(r),compact(r) ? '压缩' : ''].some(v=>v?.toLowerCase().includes(q.trim().toLowerCase())));
  const mobile = width < 790;
  const user = r => <div className="log-identity log-user">
    <LoadingIcon src={r.avatar} fallback={r.username || '—'} size={28} />
    <div className="log-pair"><b title={r.username}>{r.username || '—'}</b>
      <small title={r.client_ip || r.ip}>{r.client_ip || r.ip || '—'}</small></div>
  </div>;
  const time = r => <div className="log-pair"><b>{r.created_at?.slice(11,19) || '—'}</b><small>{r.created_at?.slice(0,10)}</small></div>;
  const model = r => {
    const app = {id:r.native_app || r.icon_app || 'gateway',icon:r.native_icon || '/static/icons/odai-logo.png'};
    return <div className="log-identity"><ModelIcon app={app} model={{id:r.model || '',name:r.model || ''}} icons={r.model_icons} size={21}/>
      <div className="log-pair"><b title={r.model}>{r.model || '—'}</b>
        {r.native_model ? <NativeModel row={r} showRate={showSensitive}/> : <small title={[protocols[r.protocol] || r.protocol, pathFor(r), !r.endpoint && legacyPaths[r.protocol] && "推断"].filter(Boolean).join(" · ")}>{pathFor(r)}</small>}</div></div>;
  };
  const group = r => <div className="log-identity">
    {!!r.group_apps?.length && <GroupIcon size={25} apps={r.group_apps}/>}
    <div className="log-pair"><b title={r.group_name}>{r.group_name || '历史未留存'}</b>
      {showSensitive && <small title={r.account_name}>{r.account_name || '—'}</small>}</div></div>;
  const key = r => <div className="log-pair"><b title={r.backfilled ? '旧记录，按迁移时可查信息补录' : r.key_name}>{r.key_name || '历史未留存'}</b>
    <small title={r.key_prefix} className="log-prefix">{r.key_prefix || '—'}</small></div>;
  const fee = r => showSensitive
    ? <b style={{color:r.profit_od < 0 ? '#cf3646' : r.profit_od > 0 ? '#00865f' : undefined}}>{r.profit_od == null ? '—' : fmtOD(r.profit_od)}</b>
    : <div className="log-pair log-charge"><b>{fmtOD(r.cost_od)}</b></div>;
  const status = r => {
    if (r.status_code >= 200 && r.status_code < 300) return <Tag bordered={false} color="success">{r.status_code}</Tag>;
    const reason = r.error?.includes('11128') ? '渠道未经上游授权 · 11128'
      : r.error?.includes('11148') ? '工具调用与结果不匹配 · 11148' : r.error || '请求失败';
    return <Tooltip title={reason}><Tag tabIndex={0} aria-label={reason} bordered={false} color="error">{r.status_code}</Tag></Tooltip>;
  };
  const effort = r => effortNames[r.reasoning_effort] || r.reasoning_effort || '—';
  const col = (title, render, width, fixed) => ({title,key:title,width,fixed,render:(_,r)=>render(r)});
  const usageColumns = [
    col('时间',time,99,'left'),
    ...(isAdminView ? [col('用户 / IP',user,163)] : []),
    col('模型 / 上游 ID',model,224),
    col('KEY',key,168),
    col(showSensitive?'分组 / 上游':'分组',group,145),
    col('Token',r=><Tokens row={r}/>,188),
    col(showSensitive ? '毛利 (OD币)' : '扣费 (OD币)',fee,115),
    col('耗时',r=><Timing row={r}/>,155),
    col('端点',r=><div className="log-pair"><small title={r.endpoint || '按协议推断'}>{pathFor(r)}</small><small>{protocols[r.protocol] || r.protocol}</small></div>,168),
    col('类型',r=><RequestTags row={r}/>,122),
    col('推理强度',r=><span title={r.reasoning_effort || undefined}>{effort(r)}</span>,96),
    ...(!isAdminView ? [col('IP',r=><div className="log-pair"><small title={r.client_ip}>{r.client_ip || '—'}</small></div>,136)] : []),
    col('状态',status,66,'right')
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
          <div className="logs-widget sub-cal-shell">
            <SubscriptionCalendar
              subscriptions={calendarSubscriptions}
              showNavigation
              summaryLabel="分组"
              summaryValue={groupActivity.length}
            />
          </div>
          <UsageTrend rows={overviewLogs} />
        </div>
      )}
      <Card className="logs-panel" size="small">
      <Flex wrap gap={8} align="center" style={{ marginBottom: 12 }} className="logs-toolbar">
          <Input
            size="small"
            allowClear
            prefix={<SearchOutlined />}
            placeholder={activeTab === 'usage' ? '模型、KEY、分组、IP' : '搜索动作或摘要'}
            aria-label="搜索日志"
            value={q}
            onChange={(e) => setQ(e.target.value)}
            onPressEnter={load}
            style={{ width: 180 }}
          />
          {activeTab === 'usage' && <Select aria-label="请求类型" size="small" style={{width:112}}
            value={typeFilter} options={typeOptions} onChange={setTypeFilter} />}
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
      {detail && showSensitive && <LogDetail key={detail.id} row={detail} onClose={()=>setDetail(null)}/>}
      </Card>
    </div>
  );
}
