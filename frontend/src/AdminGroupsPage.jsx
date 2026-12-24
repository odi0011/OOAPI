import {useState} from 'react';
import {App,Button,Card,Form,Grid,Select,Spin,Tabs} from 'antd';
import {SaveOutlined} from '@ant-design/icons';
import {api} from './api';
import { GatewaySettings, GroupSettings, PricingSettings } from './GatewayAdmin';

export function AdminGroupsPage({ accounts = [], apps, catalogs, icons, gateway, onSaved }) {
  const { message } = App.useApp();
  const { md } = Grid.useBreakpoint();
  const [tab, setTab] = useState('groups');
  const [saving, setSaving] = useState(false);
  async function saveGateway(values) {
    setSaving(true);
    try {
      await api('/api/settings', { method: 'PUT', body: { gateway: values.gateway } });
      message.success('网关配置已保存');
      await onSaved?.();
    } catch (err) { message.error(err.message); }
    finally { setSaving(false); }
  }
  const sections = [
    { key: 'groups', label: '账户分组与权限', children: <GroupSettings {...{accounts, apps, catalogs, icons}} /> },
    { key: 'pricing', label: '官方标准定价库', children: <PricingSettings apps={apps} icons={icons} /> },
    { key: 'gateway', label: '统一网关配置', children: gateway ? (
      <Form layout="vertical" initialValues={{ gateway }} onFinish={saveGateway} disabled={saving}>
        <GatewaySettings />
        <Button type="primary" htmlType="submit" loading={saving}>保存网关配置</Button>
      </Form>
    ) : <Spin /> },
  ];
  return (
    <Card size="small" title="分组与定价管理">
      {!md && <Select className="settings-nav" aria-label="分组管理分类" value={tab} onChange={setTab}
        options={sections.map(({ key, label }) => ({ value: key, label }))} />}
      <Tabs activeKey={tab} onChange={setTab} items={sections} renderTabBar={md ? undefined : () => null} />
    </Card>
  );
}
