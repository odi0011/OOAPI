// Match the authoritative public card IDs. Only pass the viewer projection here.
const ranks = ['3','4','5','6','7','8','9','10','J','Q','K','A','2'];
const suits = ['S','H','C','D'];
const suitNames = ['黑桃','红桃','梅花','方块'];
export const card = c => c < 52 ? {rank:ranks[Math.floor(c / 4)], suit:suits[c % 4]} : {rank:c === 52 ? '小王' : '大王', suit:'★'};
export function cardSpeech(c) {
  if (!Number.isInteger(c) || c < 0 || c > 53) return '';
  const {rank} = card(c);
  return c >= 52 ? rank : suitNames[c % 4] + rank;
}
export function publicCardGroup(label, values, back = false) {
  if (!label || !Array.isArray(values) || !values.length) return undefined;
  // A face-down stack may report its size, never the identities of its cards.
  if (back) return label + '：' + values.length + ' 张牌背';
  const names = values.map(cardSpeech).filter(Boolean);
  return names.length ? label + '：' + names.join('、') : undefined;
}
