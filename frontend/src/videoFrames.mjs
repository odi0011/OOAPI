// Browser-only. No media URL, filename or pixel data crosses a network boundary.
export function sampleTimes(duration, count) {
  if (!Number.isFinite(duration) || duration <= 0 || ![3, 6, 9].includes(count)) {
    throw new Error('无法读取视频时长');
  }
  return Array.from({ length: count }, (_, i) => duration * (i + 0.5) / count);
}

export function timestamp(time) {
  const tenths = Math.floor(time * 10);
  const minutes = Math.floor(tenths / 600);
  const seconds = String(Math.floor(tenths / 10) % 60).padStart(2, '0');
  return String(minutes).padStart(2, '0') + ':' + seconds + '.' + tenths % 10;
}

function waitFor(video, event, signal, start) {
  return new Promise((resolve, reject) => {
    signal.throwIfAborted();
    const wait = new AbortController();
    const opts = { signal: wait.signal };
    const finish = (error) => {
      wait.abort();
      clearTimeout(timer);
      if (error) reject(error);
      else resolve();
    };
    const timer = setTimeout(() => finish(new Error('解码超时，请换用较短的视频')), 12000);
    video.addEventListener(event, () => finish(), opts);
    video.addEventListener('error', () => finish(new Error('此浏览器无法解码该视频，请尝试 H.264 编码的 MP4')), opts);
    signal.addEventListener('abort', () => finish(signal.reason), opts);
    try { start(); } catch (error) { finish(error); }
  });
}

export async function makeSheet(file, count, signal, onProgress) {
  const video = document.createElement('video');
  const url = URL.createObjectURL(file);
  video.muted = true;
  video.playsInline = true;
  video.preload = 'auto';
  try {
    await waitFor(video, 'loadedmetadata', signal, () => { video.src = url; });
    const times = sampleTimes(video.duration, count);
    const { videoWidth: w, videoHeight: h } = video;
    if (!w || !h) throw new Error('文件中没有可读取的画面');
    const width = w >= h ? 600 : 360;
    const height = Math.round(Math.min(640, Math.max(180, width * h / w)));
    const scale = Math.min(width / w, height / h);
    const canvas = document.createElement('canvas');
    canvas.width = width * 3 + 8;
    canvas.height = (height + 4) * count / 3 - 4;
    const ctx = canvas.getContext('2d', { alpha: false });
    if (!ctx) throw new Error('当前浏览器不支持生成图片');
    ctx.fillStyle = '#121620';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.font = '500 22px monospace';
    for (const [i, time] of times.entries()) {
      await waitFor(video, 'seeked', signal, () => { video.currentTime = time; });
      signal.throwIfAborted();
      const x = (i % 3) * (width + 4);
      const y = Math.floor(i / 3) * (height + 4);
      ctx.drawImage(video, x + (width - w * scale) / 2, y + (height - h * scale) / 2, w * scale, h * scale);
      const label = timestamp(video.currentTime);
      ctx.fillStyle = 'rgba(0,0,0,.72)';
      ctx.fillRect(x + 8, y + height - 40, ctx.measureText(label).width + 16, 32);
      ctx.fillStyle = '#fff';
      ctx.fillText(label, x + 16, y + height - 16);
      onProgress(i + 1);
    }
    const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/png'));
    signal.throwIfAborted();
    if (!blob) throw new Error('生成图片失败');
    return blob;
  } finally {
    video.removeAttribute('src');
    video.load();
    URL.revokeObjectURL(url);
  }
}
