import assert from "node:assert/strict";
import { test } from "node:test";
import { earliest, verdict, iso, type Fetcher } from "./fugle-depth.ts";
import { checks, inspect, lastWeekday } from "./twse-reach.ts";
import { analyse, makePayload } from "./worker-cpu/work.ts";
import { judge, parseEvents } from "./worker-cpu/measure.ts";

const fake = (start: string, calls: string[] = []): Fetcher => async (_s, _t, from, to) => {
  calls.push(from);
  const out: string[] = [];
  for (let t = Date.parse(from); t <= Date.parse(to); t += 86_400_000) {
    const wd = new Date(t).getUTCDay();
    if (wd !== 0 && wd !== 6 && iso(t) >= start) out.push(iso(t));
  }
  return out;
};

test("找到最早日期，查詢次數不多", async () => {
  for (const start of ["2023-05-23", "2026-11-23", "2018-12-07", "2010-01-04"]) {
    const calls: string[] = [];
    assert.equal(await earliest(fake(start, calls), "2330", "1", "2026-12-22"), start);
    assert.ok(calls.length <= 14, `${calls.length} 次`);
  }
});
test("完全沒有資料", async () => assert.equal(await earliest(async () => [], "1", "1", "2026-12-22"), null));
test("情境判定", () => {
  assert.equal(verdict(["2023-05-23", "2023-12-22"], []), "A");
  assert.equal(verdict(["2023-05-23", "2024-01-02"], ["2023-05-23"]), "ASK_5M");
  assert.equal(verdict(["2026-11-23"], ["2026-11-23"]), "B");
  assert.equal(verdict([null], [null]), "B");
});

const c = checks("2026-12-21");
const by = (n: string) => c.find((x) => x.name === n)!;
test("證交所：封鎖頁、錯誤碼、查無資料都不能算通過", () => {
  assert.equal(inspect(by("近期 每日行情"), 200, "<html>blocked</html>").ok, false);
  assert.equal(inspect(by("近期 每日行情"), 403, "{}").ok, false);
  assert.equal(inspect(by("近期 每日行情"), 200, '{"stat":"很抱歉，沒有符合條件的資料!"}').ok, false);
  assert.equal(inspect(by("近期 除權息"), 200, '{"stat":"很抱歉，沒有符合條件的資料!"}').ok, true);
});
test("證交所：表格在 tables 或最外層都能辨識", () => {
  const f = ["證券代號", "開盤價", "收盤價", "成交金額"];
  assert.equal(inspect(by("近期 每日行情"), 200, JSON.stringify({ stat: "OK", tables: [{}, { fields: f, data: [[1]] }] })).ok, true);
  assert.equal(inspect(by("近期 處置股"), 200, JSON.stringify({ stat: "OK", fields: ["編號", "證券代號"], data: [[1, 2]] })).ok, true);
  assert.equal(inspect(by("近期 處置股"), 200, JSON.stringify({ stat: "OK", fields: ["編號"], data: [[1]] })).ok, false);
  assert.equal(inspect(by("當日 可當沖名單"), 200, '[{"Code":"2330"}]').ok, true);
});
test("前一個平日以台北時間計算", () => {
  assert.equal(lastWeekday(Date.parse("2026-12-21T01:00:00Z")), "2026-12-18"); // 週一 → 週五
  assert.equal(lastWeekday(Date.parse("2026-12-21T17:00:00Z")), "2026-12-21"); // 台北已是週二
});
test("運算測試會真的走到訊號判斷", () => assert.ok(analyse(makePayload(0), 79) > 0));

const ev = (cpuTime: number | undefined, outcome = "ok") => ({ outcome, cpuTime, logs: [{ message: ['{"probe":"cpu"} } {'] }] });
test("運算時間：單行與多行 JSON 都能解析", () => {
  const text = `啟動訊息\n${JSON.stringify(ev(1))}\n${JSON.stringify(ev(2), null, 2)}\n`;
  assert.deepEqual(parseEvents(text).map((e) => e.cpuTime), [1, 2]);
});
test("運算時間：超時、樣本不足、沒有數字都不能算通過", () => {
  const many = (n: number, c: number | undefined) => Array.from({ length: n }, () => ev(c));
  assert.equal(judge(many(60, 3)).ok, true);
  assert.equal(judge(many(60, 8)).ok, false);
  assert.equal(judge(many(10, 3)).ok, false);
  assert.equal(judge(many(60, undefined)).ok, false);
  assert.equal(judge([...many(60, 3), ev(10, "exceededCpu")]).ok, false);
});
