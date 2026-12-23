// PLAN 0-1：富果分 K 能回溯多久。只讀取行情，不輸出金鑰。
// 用法：FUGLE_API_KEY=... node probes/fugle-depth.ts
import { pathToFileURL } from "node:url";

const BASE = "https://api.fugle.tw/marketdata/v1.0/stock/historical/candles";
const SYMBOLS = ["2330", "2603", "1504"];
const REQUIRED_SINCE = "2023-12-22"; // 3 年
const FLOOR = "2010-01-01";
const DAY = 86_400_000;

/** 回傳該區間的 K 棒日期（YYYY-MM-DD，可重複）；沒有資料回空陣列。 */
export type Fetcher = (symbol: string, timeframe: string, from: string, to: string) => Promise<string[]>;

export const iso = (ms: number): string => new Date(ms).toISOString().slice(0, 10);
const ms = (d: string): number => Date.parse(`${d}T00:00:00Z`);

/** 找出最早有資料的日期。假設資料一旦開始就持續存在；春節最長休市不到 14 天，所以以 14 天為一格。 */
export async function earliest(fetcher: Fetcher, symbol: string, timeframe: string, today: string): Promise<string | null> {
  const WINDOW = 14;
  const window = (i: number): [string, string] => {
    const end = ms(today) - i * WINDOW * DAY;
    return [iso(end - (WINDOW - 1) * DAY), iso(end)];
  };
  const has = async (i: number) => (await fetcher(symbol, timeframe, ...window(i))).length > 0;
  if (!(await has(0))) return null;
  let lo = 0; // 確定有資料
  let hi = Math.ceil((ms(today) - ms(FLOOR)) / (WINDOW * DAY)) + 1; // 視為沒有資料
  while (hi - lo > 1) {
    const mid = (lo + hi) >> 1;
    if (await has(mid)) lo = mid;
    else hi = mid;
  }
  const dates = await fetcher(symbol, timeframe, ...window(lo));
  return dates.reduce((a, b) => (a < b ? a : b));
}

export function verdict(oneMin: (string | null)[], fiveMin: (string | null)[]): "A" | "ASK_5M" | "B" {
  const enough = (xs: (string | null)[]) => xs.length > 0 && xs.every((d) => d !== null && d <= REQUIRED_SINCE);
  if (enough(oneMin)) return "A";
  return enough(fiveMin) ? "ASK_5M" : "B";
}

const sleep = (t: number) => new Promise((r) => setTimeout(r, t));

const live: Fetcher = async (symbol, timeframe, from, to) => {
  const key = process.env.FUGLE_API_KEY;
  if (!key) throw new Error("沒有設定 FUGLE_API_KEY");
  await sleep(1300); // 每分鐘不超過 50 次
  const url = `${BASE}/${symbol}?${new URLSearchParams({ from, to, timeframe })}`;
  const res = await fetch(url, { headers: { "X-API-KEY": key }, signal: AbortSignal.timeout(20_000) });
  if (res.status === 404) return [];
  if (!res.ok) throw new Error(`HTTP ${res.status}（${symbol} ${timeframe} 分 K ${from}～${to}）：${(await res.text()).slice(0, 200)}`);
  const body = (await res.json()) as { data?: { date: string }[] };
  return (body.data ?? []).map((c) => c.date.slice(0, 10));
};

async function main() {
  const today = iso(Date.now() + 8 * 3_600_000);
  const found: Record<"1" | "5", (string | null)[]> = { "1": [], "5": [] };
  for (const tf of ["1", "5"] as const) {
    for (const s of SYMBOLS) {
      const d = await earliest(live, s, tf, today);
      found[tf].push(d);
      console.log(`${s}｜${tf} 分 K｜最早 ${d ?? "沒有資料"}`);
    }
  }
  for (const days of [30, 90, 180, 360]) {
    const end = Date.now() - DAY;
    try {
      const rows = await live("2330", "1", iso(end - (days - 1) * DAY), iso(end));
      console.log(`單次查 ${days} 天｜${rows.length} 根｜實際涵蓋 ${new Set(rows).size} 個交易日`);
    } catch (e) {
      console.log(`單次查 ${days} 天｜失敗：${(e as Error).message}`);
    }
  }
  const v = verdict(found["1"], found["5"]);
  console.log(`判定：${{ A: "情境 A（1 分 K 滿 3 年）", ASK_5M: "只有 5 分 K 足夠，需詢問使用者", B: "情境 B（不滿 3 年）" }[v]}`);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) await main();
