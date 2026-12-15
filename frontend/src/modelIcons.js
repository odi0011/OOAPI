// Family names take priority over the hosting platform in namespaced model IDs.
export const brands = {
  openai: 'OpenAI', claude: 'Claude', deepseek: 'DeepSeek', qwen: '通义千问', zhipu: '智谱 GLM',
  gemini: 'Gemini', google: 'Google', hunyuan: '腾讯混元', doubao: '豆包', kimi: 'Kimi',
  minimax: 'MiniMax', stepfun: '阶跃星辰', xiaomimimo: '小米 MiMo', grok: 'Grok', meta: 'Meta Llama',
  mistral: 'Mistral', cohere: 'Cohere', gemma: 'Gemma', baichuan: '百川', wenxin: '文心一言',
  spark: '讯飞星火', yi: '零一万物', internlm: '书生', longcat: 'LongCat', sensenova: '商汤', ling: '蚂蚁百灵',
  nvidia: 'NVIDIA', microsoft: 'Microsoft', aws: 'AWS', nova: 'Amazon Nova', ai21: 'AI21', ai2: 'AI2',
  ibm: 'IBM', huggingface: 'Hugging Face', perplexity: 'Perplexity', groq: 'Groq', midjourney: 'Midjourney',
  stability: 'Stability AI', flux: 'FLUX', dalle: 'DALL·E', sora: 'Sora', kling: '可灵', hailuo: '海螺',
  runway: 'Runway', jimeng: '即梦', vidu: 'Vidu', luma: 'Luma', ideogram: 'Ideogram', recraft: 'Recraft',
  suno: 'Suno', elevenlabs: 'ElevenLabs', jina: 'Jina', baai: '智源 BGE', voyage: 'Voyage', codex: 'Codex',
  chatglm: 'ChatGLM', bytedance: '字节跳动', alibaba: '阿里巴巴', tencent: '腾讯', baidu: '百度',
  xai: 'xAI', deepmind: 'DeepMind', googlecloud: 'Google Cloud', openrouter: 'OpenRouter', llamaindex: 'LlamaIndex',
  cursor: 'Cursor', morph: 'Morph', coqui: 'Coqui', bfl: 'Black Forest Labs', fal: 'fal', rwkv: 'RWKV',
  llava: 'LLaVA', nousresearch: 'Nous Research', liquid: 'Liquid AI', arcee: 'Arcee', reka: 'Reka',
  together: 'Together', siliconcloud: '硅基流动', volcengine: '火山引擎', openchat: 'OpenChat',
  nanobanana: 'Nano Banana', cogvideo: 'CogVideo', cogview: 'CogView', deepcogito: 'Deep Cogito',
  anthropic: 'Anthropic', moonshot: '月之暗面', zai: 'Z.ai',
};

const families = [
  ['deepseek', /deep[\s_-]*seek|深度求索/], ['qwen', /qwen|qwq|qvq|通义|千问/],
  ['claude', /claude|sonnet|haiku|opus|anthropic/], ['zhipu', /glm|智谱|\bz\.ai\b/],
  ['nanobanana', /nano[\s_-]*banana/], ['gemini', /gemini|\bveo\d*|imagen|learnlm/], ['gemma', /gemma/],
  ['dalle', /dall[\s·_-]?e\b/], ['sora', /\bsora\b/],
  ['openai', /gpt|codex|(?:^|[^a-z0-9])o[1-9](?!\d)|whisper|text-embedding-(?:3|ada)|chatgpt/],
  ['kimi', /kimi|moonshot|月之暗面/], ['minimax', /minimax|海螺文本/], ['stepfun', /stepfun|step[-_ ]?\d|阶跃/],
  ['hunyuan', /hunyuan|混元|(?:^|[^a-z])hy[-_ ]?\d/], ['doubao', /doubao|豆包|seed[-_ ]?(?:\d|m\d|code|ance|ream)/],
  ['xiaomimimo', /mimo|小米/], ['grok', /grok|\bx[-.]?ai\b/], ['meta', /llama|meta[ -]?ai/],
  ['mistral', /mistral|mixtral|codestral|ministral|pixtral|devstral|magistral/], ['cohere', /cohere|command[-_ ]?r|command-a/],
  ['wenxin', /ernie|文心/], ['baichuan', /baichuan|百川/], ['spark', /iflytek|sparkdesk|星火/],
  ['yi', /(?:^|[^a-z])yi[-_ ]|零一万物/], ['internlm', /internlm|书生/], ['sensenova', /sense(nova|chat)|商汤/],
  ['ling', /\bling[-_ ]?\d|百灵/], ['longcat', /longcat/], ['microsoft', /\bphi[-_ ]?\d|microsoft/],
  ['nvidia', /nemotron|nvidia/], ['perplexity', /perplexity|sonar/], ['nova', /\bnova[-_. ]/],
  ['ibm', /granite|\bibm\b/], ['ai21', /jamba|ai21/], ['ai2', /olmo/], ['huggingface', /smollm|huggingface/],
  ['stability', /stable[-_ ]?diffusion|sdxl|stability/], ['flux', /flux/], ['kling', /kling|可灵/],
  ['hailuo', /hailuo|海螺/], ['jimeng', /jimeng|即梦/], ['baai', /\bbge[-_]|baai/],
  ['nousresearch', /hermes|nousresearch/], ['liquid', /\blfm[-_]?\d|liquid/],
];

export function brandFor(model) {
  const name = `${model.name || ''} ${model.id}`.toLowerCase();
  if (/(?:^|\/)(?:auto|automatic|default|smart|自动选择|自动)(?::[^/]+)?$/i.test(model.id)) return null;
  const tokens = name.split(/[^a-z0-9]+/);
  return families.find(([, pattern]) => pattern.test(name))?.[0] ||
    tokens.find((key) => key.length > 2 && Object.hasOwn(brands, key)) || null;
}

export const brandImage = (id) => `/static/icons/models/${id}.svg`;
export const modelKey = (app, model) => `model:${app.id}:${model.id}`;
export function modelIcon(app, model, overrides = {}) {
  const family = brandFor(model);
  const icon = overrides[modelKey(app, model)] || (family && overrides[`brand:${family}`]) || family;
  if (icon?.startsWith('data:image/png;base64,')) return icon;
  return Object.hasOwn(brands, icon) ? brandImage(icon) : app.icon;
}
