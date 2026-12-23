// PLAN 0-2：目前這台機器能否取得 SPEC 4.1 的證交所資料。只讀取公開資料。
// 用法：node probes/twse-reach.ts [近期交易日 YYYY-MM-DD]
import { pathToFileURL } from "node:url";

const RWD = "https://www.twse.com.tw/rwd/zh";
const OPENAPI = "https://openapi.twse.com.tw/v1";
const PAST = "2023-06-01"; // 回測需要的歷史日期

export interface Check { name: string; url: string; required: boolean; fields: string[]; allowEmpty?: boolean }

const ymd = (d: string) => d.replaceAll("-", "");
const q = (path: string, params: Record<string, string>) => `${path}?${new URLSearchParams({ ...params, response: "json" })}`;

export function checks(recent: string): Check[] {
  const list: Check[] = [];
  for (const [label, d] of [["近期", recent], ["歷史", PAST]] as const) {
    const back = new Date(Date.parse(`${d}T00:00:00Z`) - 45 * 86_400_000).toISOString().slice(0, 10);
    list.push(
      { name: `${label} 每日行情`, required: true, fields: ["證券代號", "收盤價", "開盤價", "成交金額"], url: q(`${RWD}/afterTrading/MI_INDEX`, { date: ymd(d), type: "ALLBUT0999" }) },
      { name: `${label} 三大法人`, required: false, fields: ["證券代號", "投信買賣超股數"], url: q(`${RWD}/fund/T86`, { date: ymd(d), selectType: "ALLBUT0999" }) },
      { name: `${label} 可當沖名單`, required: true, fields: ["證券代號"], url: q("https://www.twse.com.tw/exchangeReport/TWTB4U", { date: ymd(d), selectType: "All" }) },
      { name: `${label} 處置股`, required: true, fields: ["證券代號"], url: q(`${RWD}/announcement/punish`, { querytype: "1", startDate: ymd(back), endDate: ymd(d) }) },
      { name: `${label} 注意股`, required: true, allowEmpty: true, fields: ["證券代號"], url: q(`${RWD}/announcement/notice`, { querytype: "1", startDate: ymd(d), endDate: ymd(d) }) },
      { name: `${label} 除權息`, required: true, allowEmpty: true, fields: ["代號"], url: q(`${RWD}/exRight/TWT49U`, { startDate: ymd(d), endDate: ymd(d) }) },
    );
  }
  list.push(
    { name: "預告 除權息", required: true, allowEmpty: true, fields: ["代號"], url: q(`${RWD}/exRight/TWT48U`, {}) },
    { name: "當日 可當沖名單", required: true, fields: ["Code"], url: `${OPENAPI}/exchangeReport/TWTB4U` },
    { name: "產業別", required: false, fields: ["公司代號", "產業別"], url: `${OPENAPI}/opendata/t187ap03_L` },
  );
  return list;
}

/** 檢查內容是否真的是資料，而不是封鎖頁或錯誤訊息。 */
export function inspect(c: Check, status: number, text: string): { ok: boolean; note: string } {
  if (status !== 200) return { ok: false, note: `HTTP ${status}` };
  let body: any;
  try {
    body = JSON.parse(text);
  } catch {
    return { ok: false, note: `不是 JSON（${text.length} 字元），可能是封鎖頁` };
  }
  const missing = (names: string[]) => c.fields.filter((f) => !names.some((n) => n.includes(f)));
  if (Array.isArray(body)) {
    if (body.length === 0) return { ok: !!c.allowEmpty, note: "0 筆" };
    const m = missing(Object.keys(body[0]));
    const date = body[0].Date ? `｜名單日期 ${body[0].Date}` : "";
    return { ok: m.length === 0, note: m.length ? `缺欄位 ${m.join("、")}` : `${body.length} 筆${date}` };
  }
  const stat = String(body?.stat ?? "");
  if (stat !== "OK") return { ok: !!c.allowEmpty && stat.includes("沒有"), note: stat.slice(0, 60) || "沒有 stat 欄位" };
  const tables = [...(Array.isArray(body.tables) ? body.tables : []), body].filter((t) => Array.isArray(t?.fields));
  const hit = tables.find((t) => missing(t.fields).length === 0);
  if (!hit) return c.allowEmpty && tables.every((t) => !t.data?.length) ? { ok: true, note: "0 筆" } : { ok: false, note: "找不到需要的欄位" };
  const n = hit.data?.length ?? 0;
  return { ok: n > 0 || !!c.allowEmpty, note: `${n} 筆` };
}

export function lastWeekday(now: number): string {
  let t = now + 8 * 3_600_000 - 86_400_000; // 台北時間的前一天
  while ([0, 6].includes(new Date(t).getUTCDay())) t -= 86_400_000;
  return new Date(t).toISOString().slice(0, 10);
}

async function main() {
  const recent = process.argv[2] ?? lastWeekday(Date.now());
  const now = new Date().toLocaleString("zh-TW", { timeZone: "Asia/Taipei", hour12: false });
  console.log(`台北時間 ${now}｜近期交易日 ${recent}｜歷史日期 ${PAST}`);
  let failed = 0;
  for (const c of checks(recent)) {
    let r: { ok: boolean; note: string };
    try {
      const res = await fetch(c.url, { signal: AbortSignal.timeout(30_000) });
      r = inspect(c, res.status, await res.text());
    } catch (e) {
      const err = e as Error & { cause?: { code?: string } };
      r = { ok: false, note: `連線失敗 ${err.cause?.code ?? err.name}` };
    }
    if (!r.ok && c.required) failed++;
    console.log(`${r.ok ? "通過" : c.required ? "失敗" : "失敗（非必要）"}｜${c.name}｜${r.note}`);
    await new Promise((done) => setTimeout(done, 2500));
  }
  console.log(failed ? `判定：${failed} 個必要端點失敗` : "判定：必要端點全部通過");
  process.exitCode = failed ? 1 : 0;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) await main();
