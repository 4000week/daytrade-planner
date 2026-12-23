// 模擬 Worker 每分鐘的運算：解析 5 檔整天的 1 分 K，計算三個策略需要的指標。
export interface Candle { date: string; open: number; high: number; low: number; close: number; volume: number; average: number }

export function makePayload(seed: number, bars = 270): string {
  let p = 80 + seed * 7;
  let x = 12345 + seed;
  const rnd = () => (x = (x * 1103515245 + 12345) % 2147483648) / 2147483648;
  const data: Candle[] = [];
  for (let i = 0; i < bars; i++) {
    const open = p;
    p = Math.max(30, p + (rnd() - 0.5) * 0.6);
    const r = (n: number) => Math.round(n * 100) / 100;
    const t = 540 + i;
    const hh = String(Math.floor(t / 60)).padStart(2, "0");
    const mm = String(t % 60).padStart(2, "0");
    data.push({ date: `2026-12-22T${hh}:${mm}:00.000+08:00`, open: r(open), high: r(Math.max(open, p) + 0.1), low: r(Math.min(open, p) - 0.1), close: r(p), volume: Math.floor(rnd() * 900) + 10, average: r((open + p) / 2) });
  }
  return JSON.stringify({ date: "2026-12-22", type: "EQUITY", exchange: "TWSE", market: "TSE", symbol: String(1000 + seed), timeframe: "1", data });
}

export function analyse(text: string, prevClose: number): number {
  const { data } = JSON.parse(text) as { data: Candle[] };
  let pv = 0, vol = 0, orHigh = 0, orVol = 0, dayHigh = 0, dayLow = Infinity, maxClose = 0, hits = 0, pulled = false;
  const vwap: number[] = [];
  for (let i = 0; i < data.length; i++) {
    const c = data[i]!;
    pv += ((c.high + c.low + c.close) / 3) * c.volume;
    vol += c.volume;
    vwap.push(pv / vol);
    if (i < 15) {
      orHigh = Math.max(orHigh, c.high);
      orVol += c.volume;
    } else {
      if (c.close > orHigh && c.volume >= (orVol / 15) * 1.5) hits++;
      if (maxClose >= prevClose * 1.015 && i >= 30) {
        let touched = false, held = true, turn = 0;
        for (let k = i - 9; k <= i; k++) {
          const b = data[k]!;
          if (b.low <= vwap[k]! * 1.001) touched = true;
          if (b.close < vwap[k]! * 0.995) held = false;
        }
        for (let k = i - 3; k < i; k++) turn = Math.max(turn, data[k]!.high);
        if (touched && held && c.close > vwap[i]! && c.close > turn) hits++;
      }
      if (pulled && dayLow >= prevClose && c.close > dayHigh) hits++;
    }
    if (c.low <= dayHigh * 0.995) pulled = true;
    dayHigh = Math.max(dayHigh, c.high);
    dayLow = Math.min(dayLow, c.low);
    maxClose = Math.max(maxClose, c.close);
  }
  return hits;
}
