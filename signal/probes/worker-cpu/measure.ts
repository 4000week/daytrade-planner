// 讀取 wrangler tail --format json 的輸出，判定 PLAN 0-3 是否通過。
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

export interface TailEvent { outcome?: string; cpuTime?: number }

/** 輸出可能是一行一筆，也可能是展開成多行的 JSON，所以用大括號配對切開。 */
export function parseEvents(text: string): TailEvent[] {
  const out: TailEvent[] = [];
  let depth = 0, start = 0, inString = false, escaped = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (inString) {
      if (escaped) escaped = false;
      else if (ch === "\\") escaped = true;
      else if (ch === '"') inString = false;
      continue;
    }
    if (ch === '"' && depth > 0) inString = true;
    else if (ch === "{") {
      if (depth++ === 0) start = i;
    } else if (ch === "}" && depth > 0 && --depth === 0) {
      try {
        const e = JSON.parse(text.slice(start, i + 1)) as TailEvent;
        if (typeof e.outcome === "string") out.push(e);
      } catch {
        // 不是事件，略過
      }
    }
  }
  return out;
}

export function judge(events: TailEvent[], minRuns = 55, limitMs = 8): { ok: boolean; message: string } {
  const bad = events.filter((e) => e.outcome !== "ok");
  if (bad.length) return { ok: false, message: `沒過：${bad.length} 次異常（${[...new Set(bad.map((e) => e.outcome))].join("、")}）` };
  if (events.length < minRuns) return { ok: false, message: `樣本不足：只收到 ${events.length} 次，需要 ${minRuns} 次` };
  const cpu = events.map((e) => e.cpuTime).filter((x): x is number => typeof x === "number").sort((a, b) => a - b);
  if (cpu.length < events.length) return { ok: false, message: "輸出沒有 cpuTime，請到 Cloudflare 儀表板的 Worker 紀錄查看" };
  const at = (p: number) => cpu[Math.max(0, Math.ceil(cpu.length * p) - 1)]!;
  const ok = at(0.99) < limitMs;
  return { ok, message: `${ok ? "通過" : "沒過"}：${cpu.length} 次｜中位數 ${at(0.5)} 毫秒｜p99 ${at(0.99)} 毫秒｜最大 ${at(1)} 毫秒` };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const r = judge(parseEvents(readFileSync(process.argv[2]!, "utf8")));
  console.log(r.message);
  process.exitCode = r.ok ? 0 : 1;
}
