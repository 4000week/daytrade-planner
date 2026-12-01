from fakes import make_ctx, run_day, set_tw_day

from daytrade.api import readonly


def test_readonly_queries(tmp_path):
    ctx, clock = make_ctx(tmp_path)
    set_tw_day(ctx.data, "2026-12-02", ["1101", "1201"])
    run_day(ctx, clock, "TW", "2026-12-02")
    before = ctx.conn.total_changes
    pools = readonly.list_pools(ctx.conn)
    assert {p["pool_id"] for p in pools} == {"TW-MAIN", "US-MAIN"}
    assert readonly.equity_curve(ctx.conn, "TW-MAIN")[0]["equity_close"]["text"].startswith("NT$")
    day = readonly.day_detail(ctx.conn, "TW-MAIN", "2026-12-02")
    assert len(day["orders"]) == 2 and len(day["fills"]) == 2
    t = readonly.trades(ctx.conn, "TW-MAIN", limit=1)
    assert len(t["items"]) == 1 and t["next_cursor"]
    assert readonly.stats(ctx.conn, "TW-MAIN")["gate_detail"]["pass_lines"]["P6"]["reference_only"]
    assert readonly.config(ctx.conn, 1)["params"]["tw"]["scoring"]["weights"]["volume_momentum"] == "0.40"
    readonly.alerts(ctx.conn, resolved=False)
    assert ctx.conn.total_changes == before
