import React, { useEffect } from 'react';
import { createRoot } from 'react-dom/client';
import { App as AntApp, ConfigProvider } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import 'antd/dist/reset.css';
import '@fontsource-variable/noto-sans-jp';
import ODAIApp from './App.jsx';
import ErrorBoundary from './ErrorBoundary.jsx';
import './styles.css';
import './hoverIntent.css';

const theme = {
  token: {
    colorPrimary: '#315fde', colorInfo: '#315fde', colorSuccess: '#14a679',
    colorPrimaryHover: '#254fc5', colorLink: '#2855c5', colorLinkHover: '#1c42a3',
    colorWarning: '#dd911e', colorError: '#bf3142',
    colorText: '#17243b', colorTextSecondary: '#53637a', colorTextTertiary: '#586982', colorTextPlaceholder: '#64748b',
    colorBorder: '#d9e0eb', colorBorderSecondary: '#e5eaf2', colorSplit: '#e9edf4',
    colorBgLayout: '#f4f6fa', colorFillAlter: '#f6f8fc',
    borderRadius: 8, borderRadiusLG: 14, controlHeight: 36, controlHeightSM: 28,
    fontFamily: 'var(--font-sans)',
  },
  components: {
    Button: { defaultShadow: 'none', primaryShadow: '0 1px 3px rgba(33, 79, 192, 0.16)', fontWeight: 500 },
    Card: { bodyPadding: 20, bodyPaddingSM: 16 },
    Form: { itemMarginBottom: 16, labelColor: '#344054' },
    Select: { optionSelectedBg: '#eaf1ff', optionSelectedColor: '#204ab7', optionActiveBg: '#f3f6fb', optionHeight: 38, optionPadding: '8px 12px' },
    Tabs: { horizontalItemGutter: 24, itemHoverColor: '#244ab6' },
    Menu: { itemHeight: 38, itemMarginInline: 0, itemMarginBlock: 2, itemBorderRadius: 9,
      itemColor: '#475467', itemSelectedColor: '#101828', itemSelectedBg: '#ffffff', iconSize: 18, iconMarginInlineEnd: 10 },
    Tag: { defaultBg: '#f0f3f8', defaultColor: '#52637d', borderRadiusSM: 5 },
  },
};

function NetworkStatusNotice() {
  const { message } = AntApp.useApp();
  useEffect(() => {
    let offline = typeof navigator !== 'undefined' && navigator.onLine === false;
    const handleOffline = () => {
      if (offline) return;
      offline = true;
      message.warning('当前离线，请检查网络后重试');
    };
    const handleOnline = () => {
      if (!offline) return;
      offline = false;
      message.success('网络连接已恢复');
    };
    window.addEventListener('offline', handleOffline);
    window.addEventListener('online', handleOnline);
    return () => {
      window.removeEventListener('offline', handleOffline);
      window.removeEventListener('online', handleOnline);
    };
  }, [message]);
  return null;
}

createRoot(document.getElementById('root')).render(
  <React.StrictMode>
    <ConfigProvider locale={zhCN} theme={theme} button={{ autoInsertSpace: false }}>
      <AntApp notification={{ top: 68, maxCount: 3 }} message={{ maxCount: 3, duration: 2.6, top: 18 }}>
        <NetworkStatusNotice />
        <ErrorBoundary>
          <ODAIApp />
        </ErrorBoundary>
      </AntApp>
    </ConfigProvider>
  </React.StrictMode>
);
