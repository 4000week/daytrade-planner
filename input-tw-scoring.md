# 台股選股評分函式細部係數規格（input-tw-scoring.md）

- **對應文件**：`plan.md` 第 8.1 節、`spec.md` 第 5.1.2 節與第 15 章（`strategy_config.params_json`）
- **撰寫**：台股情報員
- **日期**：2026-12-01（Asia/Taipei）
- **用途**：將台股盤前選股排序評分（滿分 100 分）的權重、指標公式、標準化方式、邊界處理與平手規則寫死為可直接實作與單元測試的純函式規格。

---

## 1. 共通計算約定

1. **定點運算**：所有指標與分數一律使用十進位定點數（Python `Decimal`），禁止使用浮點數。
2. **精度與捨入**：中間運算保留至少 6 位小數；各因子得分與總分一律採四捨五入（`ROUND_HALF_UP`，不可使用銀行家捨入）至小數第 4 位。
3. **時間索引（嚴禁偷看未來）**：
   - 設當日為交易日 $t$，盤前（最晚 08:30）僅能讀取 $t-1$ 及以前的已收盤資料。
   - 歷史交易日依「由近到遠」編號為 $d_1, d_2, \dots, d_{20}$，其中 $d_1 = t-1$（最近一個交易日）、$d_2 = t-2$、$d_3 = t-3$、…、$d_{20} = t-20$。
4. **成交量單位**：量比計算統一以證交所原始**股數**（`volume_shares`）計算，避免換算張數時產生截斷誤差。
5. **前置條件**：僅通過 `spec.md` 第 5.1.1 節硬性門檻（TW-H1～TW-H5）的候選股才會進入本評分函式。

---

## 2. 總分公式與權重分配

$$S_{\text{total}} = \text{round\_half\_up}\bigl(S_{\text{vol}} + S_{\text{range}} + S_{\text{trend\_inst}},\; 4\bigr)$$

- 總分區間：`[0.0000, 100.0000]`
- 權重設定（三項之和必為 `1.00`，實作時須做設定校驗）：
  - `w_vol = 0.40`（量能動能，滿分 40.0000）
  - `w_range = 0.30`（振幅適中度，滿分 30.0000）
  - `w_trend_inst = 0.30`（趨勢與籌碼，滿分 30.0000）

---

## 3. 各因子精確公式與標準化方式

### 3.1 因子一：量能動能 $S_{\text{vol}}$（權重 40%，滿分 40 分）

#### 指標定義
- 近 5 日均量（含 $d_1$）：
  $$\text{MAV}_5 = \frac{1}{5} \sum_{i=1}^{5} V_{d_i}$$
- 量比：
  $$R_{\text{vol}} = \frac{V_{d_1}}{\text{MAV}_5}$$

#### 標準化與計分公式
- 飽和上限：`vol_ratio_cap = 2.0`（量比達 2.0 倍即滿分，避免單日爆量過度拉高分數、追到出貨尖峰）
- 低量門檻：`vol_ratio_threshold = 1.2`
- 低量折減係數：`vol_ratio_below_penalty = 0.5`

$$u_{\text{vol}} = \min\!\left(\max\!\left(\frac{R_{\text{vol}}}{\text{vol\_ratio\_cap}},\; 0\right),\; 1\right)$$

$$S_{\text{vol}} = \begin{cases}
100 \times w_{\text{vol}} \times u_{\text{vol}} & \text{if } R_{\text{vol}} \ge 1.2 \\
100 \times w_{\text{vol}} \times u_{\text{vol}} \times 0.5 & \text{if } R_{\text{vol}} < 1.2
\end{cases}$$

- 邊界說明：$R_{\text{vol}} = 1.2000$ 時不折減（得 `24.0000` 分）；$R_{\text{vol}} < 1.2$ 時乘以 `0.5`，明確拉開「有放量」與「沒放量」的層級。

---

### 3.2 因子二：振幅適中度 $S_{\text{range}}$（權重 30%，滿分 30 分）

#### 指標定義
- 單日振幅（與 TW-H5 口徑一致）：
  $$A_{d_i} = \frac{H_{d_i} - L_{d_i}}{C_{d_{i+1}}}, \quad i \in \{1, 2, 3\}$$
  （注意：計算 $A_{d_3}$ 需要 $d_4$ 的收盤價 $C_{d_4}$。）
- 前 3 日平均振幅（以小數表示，例如 4.5% 為 `0.045`）：
  $$\bar{A}_3 = \frac{1}{3} \sum_{i=1}^{3} A_{d_i}$$

#### 標準化與計分公式（梯形線性遞減）
- 理想甜蜜點區間：`[range_sweet_min, range_sweet_max] = [0.040, 0.050]`（4.0% ～ 5.0%）
- 零分最大距離：`range_max_distance = 0.025`（2.5 個百分點）

$$d_{\text{range}} = \begin{cases}
0.040 - \bar{A}_3 & \text{if } \bar{A}_3 < 0.040 \\
0 & \text{if } 0.040 \le \bar{A}_3 \le 0.050 \\
\bar{A}_3 - 0.050 & \text{if } \bar{A}_3 > 0.050
\end{cases}$$

$$u_{\text{range}} = \max\!\left(0,\; 1 - \frac{d_{\text{range}}}{0.025}\right)$$

$$S_{\text{range}} = 100 \times w_{\text{range}} \times u_{\text{range}}$$

- 搭配 TW-H5（$\bar{A}_3 \in [0.025, 0.075]$）的效果：
  - 落在 4.0% ～ 5.0%（含端點）：得滿分 `30.0000`。
  - 落在下緣 2.5%：$d_{\text{range}} = 0.015$，得 `12.0000` 分（波動偏小但不至於歸零）。
  - 落在上緣 7.5%：$d_{\text{range}} = 0.025$，得 `0.0000` 分（越貼近過熱上緣給分越低）。

---

### 3.3 因子三：趨勢與籌碼 $S_{\text{trend\_inst}}$（權重 30%，滿分 30 分）

分為三個等權子項，各占 `100 × w_trend_inst ÷ 3 = 10.0000` 分（子項原始滿分為 10 分）：

$$S_{\text{trend\_inst}} = S_{\text{ma5}} + S_{\text{ma20}} + S_{\text{inst}}$$

#### 子項 3A：站上 5 日均線（滿分 10 分）
- $\text{MA}_5 = \frac{1}{5} \sum_{i=1}^{5} C_{d_i}$
- 若 $C_{d_1} \ge \text{MA}_5$，得 `10.0000`；否則得 `0.0000`。

#### 子項 3B：站上 20 日均線（滿分 10 分）
- $\text{MA}_{20} = \frac{1}{20} \sum_{i=1}^{20} C_{d_i}$
- 若 $C_{d_1} \ge \text{MA}_{20}$，得 `10.0000`；否則得 `0.0000`。

#### 子項 3C：法人籌碼（滿分 10 分，資料來源證交所 `T86`）
- 每日欄位定義（統一為**股數**，與證交所三大法人總表 `BFI82U` 口徑一致）：
  - `foreign_net_shares` = `外陸資買賣超股數(不含外資自營商)` + `外資自營商買賣超股數`
  - `trust_net_shares` = `投信買賣超股數`
- 前 3 日合計（$d_1, d_2, d_3$）：
  - $F_3 = \sum_{i=1}^{3} \text{foreign\_net\_shares}_{d_i}$
  - $I_3 = \sum_{i=1}^{3} \text{trust\_net\_shares}_{d_i}$
- 分級計分（避免「投信小買、外資大倒貨」還拿滿分的盲點）：

| 條件 | 說明 | 得分 |
|---|---|---|
| $F_3 > 0$ 且 $I_3 > 0$ | 外資與投信同步買超（土洋同買） | `10.0000` |
| 僅單邊買超（$F_3 > 0$ 或 $I_3 > 0$），且 $F_3 + I_3 > 0$ | 單邊買超且雙法人合計淨買超 | `7.0000` |
| 僅單邊買超（$F_3 > 0$ 或 $I_3 > 0$），且 $F_3 + I_3 \le 0$ | 單邊小買但另一方賣壓更大 | `3.0000` |
| $F_3 \le 0$ 且 $I_3 \le 0$ | 雙賣或無買超 | `0.0000` |

> 若日後調整 `w_trend_inst`，三個子項得分皆依比例縮放：`子項實得分 = 子項原始分 × (w_trend_inst ÷ 0.30)`。

---

## 4. 邊界處理與異常規則

| 情況 | 處理方式 | 狀態／警示旗標 |
|---|---|---|
| 歷史日線不足 20 個交易日（如新上市股） | 不進評分，於硬性過濾階段直接排除 | `EXCLUDED_INSUFFICIENT_HISTORY` |
| $\text{MAV}_5 \le 0$ 或近 5 日任一日成交量缺失 | 直接排除，避免零除錯誤 | `EXCLUDED_INSUFFICIENT_HISTORY` |
| $C_{d_2}, C_{d_3}, C_{d_4}$ 任一 $\le 0$ 或 $H_{d_i} < L_{d_i}$ | 直接排除，避免異常振幅 | `EXCLUDED_INVALID_OHLC` |
| 當日全市場 `T86` 抓取失敗 | 不空手，全部候選股 $S_{\text{inst}} = 0$，其餘照常評分並推播警示 | `T86_MISSING_DEGRADED` |
| 全市場 `T86` 正常，某檔某日不在 `T86` 名單中 | 視為當日法人無進出，補 `0`（`foreign_net_shares = 0`, `trust_net_shares = 0`） | 正常，無警示 |
| $R_{\text{vol}} > 2.0$ | $u_{\text{vol}}$ 截斷於 `1.0`，不超過滿分 40 | 正常 |
| $R_{\text{vol}} < 0$（異常資料） | 視為異常直接排除 | `EXCLUDED_INVALID_OHLC` |

---

## 5. 同分平手規則（Tie-Breaker）與入選流程

### 5.1 排序鍵（確保 100% 決定性）

依下列順序比較，遇到相等再比下一項：

1. `S_total`（總分，**降冪**，比較至小數第 4 位）
2. `avg_value_3d`（前 3 日平均成交值，**降冪**；流動性越高越優先）
3. `R_vol`（量比，**降冪**）
4. `symbol`（證券代號字典序，**升冪**，例 `"2317" < "2330"`）

### 5.2 族群分散與挑檔

1. 依 5.1 排好序後，從第 1 名依序掃描。
2. 以證交所產業別代碼作為族群代理，單一產業最多入選 `tw.max_per_group`（預設 `2`）檔；超過上限則跳過該檔、繼續看下一名。
3. 集滿 `max_picks`（`3` 檔）即停止。
4. 掃描完畢後若入選不足 `tw.min_picks`（`2` 檔），當日台股**空手**（`EMPTY_DAY_INSUFFICIENT_PICKS`）。

---

## 6. 對應 `strategy_config.params_json` 結構

建議於 `spec.md` 第 15 章將 `tw.scoring` 寫入 `strategy_config.params_json`（與原有 `tw.score_weights` 保持一致）：

```json
{
  "tw": {
    "scoring": {
      "weights": {
        "volume_momentum": "0.40",
        "range_fitness": "0.30",
        "trend_and_inst": "0.30"
      },
      "volume": {
        "mav_days": 5,
        "ratio_cap": "2.0",
        "ratio_threshold": "1.2",
        "below_threshold_penalty": "0.5"
      },
      "range": {
        "avg_days": 3,
        "sweet_min": "0.040",
        "sweet_max": "0.050",
        "max_distance": "0.025"
      },
      "trend_and_inst": {
        "ma_short_days": 5,
        "ma_long_days": 20,
        "ma_short_points": "10.0",
        "ma_long_points": "10.0",
        "inst_lookback_days": 3,
        "inst_both_buy_points": "10.0",
        "inst_one_buy_net_pos_points": "7.0",
        "inst_one_buy_net_nonpos_points": "3.0",
        "inst_none_buy_points": "0.0"
      },
      "precision_decimals": 4,
      "rounding_mode": "ROUND_HALF_UP"
    }
  }
}
```

> 所有數值欄位以字串存於 JSON，讀取時直接轉成 `Decimal`，避免 JSON parser 引入浮點誤差。

---

## 7. 單元測試驗算範例

| 案例 | 輸入摘要 | $S_{\text{vol}}$ | $S_{\text{range}}$ | $S_{\text{trend\_inst}}$ | $S_{\text{total}}$ |
|---|---|---|---|---|---|
| 案例 A（強勢標準股） | $R_{\text{vol}}=1.6$；$\bar{A}_3=0.045$；站上 5/20 日線；$F_3>0, I_3>0$ | `32.0000` | `30.0000` | `30.0000`（10+10+10） | **`92.0000`** |
| 案例 B（量縮偏過熱） | $R_{\text{vol}}=1.0$；$\bar{A}_3=0.065$；站上 5 日線、跌破 20 日線；$I_3=+20\text{萬}, F_3=-100\text{萬}$ | `10.0000` | `12.0000` | `13.0000`（10+0+3） | **`35.0000`** |
| 案例 C（爆量封頂、下緣振幅、雙賣） | $R_{\text{vol}}=2.5$；$\bar{A}_3=0.025$；站上 5/20 日線；$F_3\le 0, I_3\le 0$ | `40.0000` | `12.0000` | `20.0000`（10+10+0） | **`72.0000`** |
