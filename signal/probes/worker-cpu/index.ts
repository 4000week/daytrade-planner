// PLAN 0-3：部署後每分鐘執行一次，到 Workers Logs 查看 cpuTime。實測結束後請刪除這支 Worker。
import { analyse } from "./work.ts";
import { PAYLOADS } from "./payload.ts";

export default {
  async scheduled(): Promise<void> {
    let hits = 0;
    for (const p of PAYLOADS) hits += analyse(p, 79);
    console.log(JSON.stringify({ probe: "cpu", symbols: PAYLOADS.length, hits }));
  },
};
