// 產生固定的測試資料，避免把「產生資料」的時間算進 Worker 運算時間。
import { writeFileSync } from "node:fs";
import { makePayload } from "./work.ts";

const payloads = [0, 1, 2, 3, 4].map((s) => makePayload(s));
writeFileSync(new URL("./payload.ts", import.meta.url), `export const PAYLOADS: string[] = ${JSON.stringify(payloads)};\n`);
console.log(`已產生 ${payloads.length} 檔，共 ${Math.round(payloads.join("").length / 1024)} KB`);
