import React from 'react';
import { createRoot } from 'react-dom/client';
import { App as AntApp, ConfigProvider } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import 'antd/dist/reset.css';
import ODAIApp from './App.jsx';
import ErrorBoundary from './ErrorBoundary.jsx';
import './styles.css';

const theme = {
  token: {
    colorPrimary: '#315fde', colorInfo: '#315fde', colorSuccess: '#14a679',
    colorPrimaryHover: '#254fc5', colorLink: '#2855c5', colorLinkHover: '#1c42a3',
    colorWarning: '#dd911e', colorError: '#bf3142',
    colorText: '#17243b', colorTextSecondary: '#53637a', colorTextTertiary: '#586982', colorTextPlaceholder: '#64748b',
    colorBorder: '#d9e0eb', colorBorderSecondary: '#e5eaf2', colorSplit: '#e9edf4',
    colorBgLayout: '#f5f7fb', colorFillAlter: '#f6f8fc',
    borderRadius: 8, borderRadiusLG: 14, controlHeight: 36, controlHeightSM: 28,
    fontFamily: '-apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif',
  },
  components: {
    Button: { defaultShadow: 'none', primaryShadow: '0 2px 4px rgba(33, 79, 192, 0.12)', fontWeight: 500 },
    Card: { bodyPadding: 20, bodyPaddingSM: 16 },
    Form: { itemMarginBottom: 16, labelColor: '#374661' },
    Select: { optionSelectedBg: '#eaf1ff', optionSelectedColor: '#204ab7', optionActiveBg: '#f3f6fb', optionHeight: 38, optionPadding: '8px 12px' },
    Tabs: { horizontalItemGutter: 24, itemHoverColor: '#244ab6' },
    Menu: { itemHeight: 42, itemMarginInline: 12, itemMarginBlock: 4, itemBorderRadius: 9,
      itemColor: '#40516a', itemSelectedColor: '#214fc3', itemSelectedBg: '#eaf1ff', iconSize: 17, iconMarginInlineEnd: 12 },
    Tag: { defaultBg: '#f0f3f8', defaultColor: '#52637d', borderRadiusSM: 5 },
  },
};

createRoot(document.getElementById('root')).render(
  <React.StrictMode>
    <ConfigProvider locale={zhCN} theme={theme} button={{ autoInsertSpace: false }}>
      <AntApp message={{ getContainer: () => document.getElementById('feedback') }}>
        <ErrorBoundary>
          <ODAIApp />
        </ErrorBoundary>
      </AntApp>
    </ConfigProvider>
  </React.StrictMode>
);
