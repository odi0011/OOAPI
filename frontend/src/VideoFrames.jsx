import { useEffect, useState } from 'react';
import { Alert, App, Button, Flex, Modal, Progress, Segmented, Typography, Upload } from 'antd';
import { CopyOutlined, DownloadOutlined, VideoCameraOutlined } from '@ant-design/icons';
import { makeSheet } from './videoFrames.mjs';

function FrameDialog({ close }) {
  const { message } = App.useApp();
  const [file, setFile] = useState(null);
  const [count, setCount] = useState(6);
  const [result, setResult] = useState(null);
  const [progress, setProgress] = useState(0);
  const [error, setError] = useState('');

  useEffect(() => {
    if (!file) return;
    const controller = new AbortController();
    let url;
    setError('');
    setProgress(0);
    setResult(null);
    makeSheet(file, count, controller.signal, setProgress).then(blob => {
      if (controller.signal.aborted) return;
      url = URL.createObjectURL(blob);
      setResult({ blob, url, file, count });
    }).catch(e => {
      if (!controller.signal.aborted) setError(e.message || '读取视频失败');
    });
    return () => {
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [file, count]);

  const ready = result && result.file === file && result.count === count;
  const copy = async () => {
    try {
      await navigator.clipboard.write([new ClipboardItem({ 'image/png': result.blob })]);
      message.success('已复制，可粘贴到支持图片的客户端');
    } catch {
      message.warning('无法复制，请下载图片后发送');
    }
  };
  const select = {
    accept: 'video/*,.mp4,.mov,.webm,.m4v',
    showUploadList: false,
    multiple: false,
    beforeUpload: item => { setFile(item); return Upload.LIST_IGNORE; },
  };
  return (
    <Modal open centered width={620} title="视频转图" onCancel={close} footer={null}>
      <Flex vertical gap={14}>
        <Flex align="center" justify="space-between" gap={8} wrap>
          <Typography.Text type="secondary">在本机截取画面，不上传视频，不含声音</Typography.Text>
          <Segmented value={count} onChange={setCount} options={[3, 6, 9].map(value => ({ value, label: value + ' 帧' }))} />
        </Flex>
        {!file ? (
          <Upload.Dragger {...select}>
            <Flex vertical align="center" gap={8} style={{ paddingBlock: 32 }}>
              <VideoCameraOutlined style={{ fontSize: 26, color: 'var(--ant-color-primary, #315fe8)' }} />
              <Typography.Text>选择视频或拖放到这里</Typography.Text>
            </Flex>
          </Upload.Dragger>
        ) : <>
          {error ? <Alert type="error" showIcon message={error} /> : ready ? (
            <img src={result.url} alt={'按时间排列的 ' + count + ' 帧视频截图'} style={{
              maxHeight: '52dvh', maxWidth: '100%', objectFit: 'contain', alignSelf: 'center', borderRadius: 8,
            }} />
          ) : <Progress percent={Math.round(progress * 100 / count)} aria-label="截取画面" />}
          <Flex wrap align="center" gap={8}>
            <Upload {...select}><Button>更换视频</Button></Upload>
            {ready && <>
              <Button style={{ marginInlineStart: 'auto' }} href={result.url} download="视频截图.png" icon={<DownloadOutlined />}>下载</Button>
              <Button type="primary" icon={<CopyOutlined />} onClick={copy}>复制图片</Button>
            </>}
          </Flex>
        </>}
      </Flex>
    </Modal>
  );
}

export default function VideoFrames() {
  const [open, setOpen] = useState(false);
  return <>
    <Button type="text" icon={<VideoCameraOutlined />} onClick={() => setOpen(true)}>视频转图</Button>
    {open && <FrameDialog close={() => setOpen(false)} />}
  </>;
}
