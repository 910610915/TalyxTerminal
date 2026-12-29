use std::collections::HashMap;
use std::sync::Arc;
use talyx_quant_engine::bar_data::BarMatrixData;
use talyx_quant_engine::driver::{
    run_bar_range, run_tick_driver, run_tick_driver_windowed, CoreCell, StrategyHost, TickSource,
};
use talyx_quant_engine::engine::{CallbackDispatch, SimulationCore, StrategyHooks};
use talyx_quant_engine::event_clock::{
    build_tick_mmap_from_parquet, build_tick_mmap_from_records, CancelFlag, EventClock,
    MarketEvent, MmapTickReader, ParquetTickStream, ThrottleFilter,
};
use talyx_quant_engine::parquet_sink::StreamingParquetSink;
use talyx_quant_engine::rules::{
    allowed_position_modes, compute_mt5_swap_cash_delta, count_mt5_rollover_days,
    execution_price, ordinal_from_iso, round_to_tick, tick_size, validate_position_mode,
    TickRoundMode,
};
use talyx_quant_engine::streaming::{
    AggregatedBar, BarAggregator, HistorySample, QuotePriceBasis, RollingHistoryBuffer,
    StreamingIndicatorEngine,
};
use talyx_quant_engine::types::{
    CorporateActionRs, EngineConfigRs, FillRs, FundingEventRs, FxEventRs, InstrumentSpecRs,
    MarketKind, OrderRequest, OrderSide, OrderStatus, OrderType, PositionMode, PositionSide,
    SessionBoundaryRs, TaxScheduleRow, TickAuxData, TickBandRs, TickRecord, TickSchedulePhaseRs,
    TimeInForce, TriggerBasis, DAY_NS,
};

fn make_spec(symbol: &str, market: MarketKind, quote_ccy: &str) -> InstrumentSpecRs {
    let mut s = InstrumentSpecRs::default();
    s.symbol = symbol.to_string();
    s.instrument_id = format!("{}:{}", market.as_str(), symbol);
    s.market = market;
    s.currency = quote_ccy.to_string();
    s.qty_step = 0.01;
    s.min_qty = 0.01;
    s.contract_multiplier = 1.0;
    s.leverage = match market {
        MarketKind::CryptoPerp | MarketKind::Fx | MarketKind::Mt5Cfd => 20.0,
        _ => 1.0,
    };
    s.maintenance_margin_rate = 0.025;
    s
}

fn make_mt5_gold_spec() -> InstrumentSpecRs {
    let mut s = make_spec("XAUUSD", MarketKind::Mt5Cfd, "USD");
    s.contract_multiplier = 100.0;
    s.price_tick = 0.01;
    s.qty_step = 0.01;
    s.min_qty = 0.01;
    s.half_spread_abs = 0.20;
    s.cfd_point = 0.01;
    s.cfd_calc_mode = 4; // CFD
    s.cfd_margin_rate = 0.05;
    s.cfd_margin_hedged = 50.0;
    s.cfd_currency_profit = "USD".to_string();
    s.cfd_currency_margin = "USD".to_string();
    s.cfd_currency_base = "XAU".to_string();
    s.cfd_swap_enabled = true;
    s
}

#[test]
fn test_bankers_rounding_and_7_market_rules() {
    // Exact IEEE-754 banker's rounding (round_ties_even) matches Python round(price / tick) * tick
    assert!((round_to_tick(1.25, 0.5, TickRoundMode::Nearest) - 1.0).abs() < 1e-12); // 2.5 -> 2.0
    assert!((round_to_tick(1.75, 0.5, TickRoundMode::Nearest) - 2.0).abs() < 1e-12); // 3.5 -> 4.0
    assert!((round_to_tick(2.25, 0.5, TickRoundMode::Nearest) - 2.0).abs() < 1e-12); // 4.5 -> 4.0
    assert!((round_to_tick(2.75, 0.5, TickRoundMode::Nearest) - 3.0).abs() < 1e-12); // 5.5 -> 6.0
    // And verify exact IEEE-754 parity on 1.015 / 0.01 == 101.49999999999999 -> 1.01
    assert!((round_to_tick(1.015, 0.01, TickRoundMode::Nearest) - 1.01).abs() < 1e-12);

    // Table-driven HKEX 3-phase tick size schedule (Pre, P1 >= 2025-08-04, P2 >= 2026-08-03, inclusiveUpper=true)
    let d_pre = ordinal_from_iso("2025-07-01").unwrap();
    let d_p1 = ordinal_from_iso("2025-08-04").unwrap();
    let d_p2 = ordinal_from_iso("2026-08-03").unwrap();
    let mut hk_spec = make_spec("0700.HK", MarketKind::Hk, "HKD");
    hk_spec.tick_schedule = vec![
        TickSchedulePhaseRs {
            start_ord: None,
            end_ord: Some(ordinal_from_iso("2025-08-03").unwrap()),
            inclusive_upper: true,
            bands: vec![
                TickBandRs { up_to: Some(10.0), increment: 0.01 },
                TickBandRs { up_to: Some(20.0), increment: 0.02 },
                TickBandRs { up_to: None, increment: 0.05 },
            ],
        },
        TickSchedulePhaseRs {
            start_ord: Some(d_p1),
            end_ord: Some(ordinal_from_iso("2026-08-02").unwrap()),
            inclusive_upper: true,
            bands: vec![
                TickBandRs { up_to: Some(10.0), increment: 0.01 },
                TickBandRs { up_to: Some(20.0), increment: 0.01 },
                TickBandRs { up_to: None, increment: 0.02 },
            ],
        },
        TickSchedulePhaseRs {
            start_ord: Some(d_p2),
            end_ord: None,
            inclusive_upper: true,
            bands: vec![
                TickBandRs { up_to: Some(10.0), increment: 0.005 },
                TickBandRs { up_to: None, increment: 0.01 },
            ],
        },
    ];
    assert!((tick_size(&hk_spec, 15.0, d_pre) - 0.02).abs() < 1e-12);
    assert!((tick_size(&hk_spec, 15.0, d_p1) - 0.01).abs() < 1e-12);
    assert!((tick_size(&hk_spec, 5.0, d_p1) - 0.01).abs() < 1e-12);
    assert!((tick_size(&hk_spec, 5.0, d_p2) - 0.005).abs() < 1e-12);
    assert!((tick_size(&hk_spec, 10.0, d_p2) - 0.005).abs() < 1e-12); // inclusiveUpper=true: <= 10.0

    // Table-driven US Reg NMS tick size (inclusiveUpper=false: < 1.00 -> 0.0001, >= 1.00 -> 0.01)
    let mut us_spec = make_spec("AAPL", MarketKind::Us, "USD");
    us_spec.tick_schedule = vec![TickSchedulePhaseRs {
        start_ord: None,
        end_ord: None,
        inclusive_upper: false,
        bands: vec![
            TickBandRs { up_to: Some(1.0), increment: 0.0001 },
            TickBandRs { up_to: None, increment: 0.01 },
        ],
    }];
    assert!((tick_size(&us_spec, 0.9999, d_p1) - 0.0001).abs() < 1e-12);
    assert!((tick_size(&us_spec, 1.0000, d_p1) - 0.01).abs() < 1e-12);

    // Allowed position modes per market
    assert_eq!(allowed_position_modes(MarketKind::Cn), &[PositionMode::Net]);
    assert_eq!(allowed_position_modes(MarketKind::Us), &[PositionMode::Net]);
    assert_eq!(allowed_position_modes(MarketKind::Hk), &[PositionMode::Net]);
    assert_eq!(
        allowed_position_modes(MarketKind::CryptoSpot),
        &[PositionMode::Net]
    );
    assert_eq!(allowed_position_modes(MarketKind::Fx), &[PositionMode::Net]);
    assert_eq!(
        allowed_position_modes(MarketKind::CryptoPerp),
        &[PositionMode::Net, PositionMode::DualSide]
    );
    assert_eq!(
        allowed_position_modes(MarketKind::Mt5Cfd),
        &[PositionMode::Net, PositionMode::Ticket]
    );
    assert!(validate_position_mode(MarketKind::Cn, PositionMode::Ticket).is_err());
    assert!(validate_position_mode(MarketKind::Us, PositionMode::DualSide).is_err());
    assert!(validate_position_mode(MarketKind::CryptoPerp, PositionMode::DualSide).is_ok());
    assert!(validate_position_mode(MarketKind::Mt5Cfd, PositionMode::Ticket).is_ok());

    // MT5 all 9 swap modes (0..=8) + triple swap Wednesday
    let tue = ordinal_from_iso("2025-01-07").unwrap(); // Tuesday
    let thu = ordinal_from_iso("2025-01-09").unwrap(); // Thursday -> crosses Tue->Wed (1) and Wed->Thu (triple=3)
    assert_eq!(count_mt5_rollover_days(tue, thu, 3), 4);

    let mut cfd = make_mt5_gold_spec();
    cfd.cfd_swap_long = -5.0;
    cfd.cfd_swap_short = 2.0;
    cfd.cfd_swap_mode = 1; // points
    let d1 = compute_mt5_swap_cash_delta(&cfd, 1.0, 2000.0, 2000.0, 1, 1.0, "USD", None, None);
    assert!((d1 - (-5.0 * 0.01 * 100.0)).abs() < 1e-10);
    for mode in 0..=8 {
        cfd.cfd_swap_mode = mode;
        let v = compute_mt5_swap_cash_delta(
            &cfd,
            1.0,
            2000.0,
            2000.0,
            3,
            1.0,
            "USD",
            Some(1.0),
            Some(1.0),
        );
        assert!(v.is_finite(), "swap_mode {mode} produced non-finite value");
    }

    // Real quote execution MUST NOT add fixed half_spread_abs on top of real Ask/Bid!
    let (px_buy, sp_buy, _) = execution_price(
        &cfd,
        OrderSide::Buy,
        2000.50,
        1.0,
        1000.0,
        1000.0 * 2000.50,
        false,
        1.0,
        true,
    );
    assert!((px_buy - 2000.50).abs() < 1e-12);
    assert!(sp_buy.abs() < 1e-12);
}

#[test]
fn test_event_clock_priority_and_book_snapshot_slot() {
    let mut clock = EventClock::new();
    let t = 1_700_000_000_000_000_000i64;
    clock.push(0, MarketEvent::Timer {
        ts_ns: t,
        timer_id: 1,
    });
    clock.push(0, MarketEvent::BarClose {
        ts_ns: t,
        open_ns: t - 300_000_000_000,
        symbol_idx: 0,
        timeframe_rank: 2,
        open: 100.0,
        high: 101.0,
        low: 99.0,
        close: 100.5,
        volume: 10.0,
    });
    clock.push(0, MarketEvent::BarClose {
        ts_ns: t,
        open_ns: t - 60_000_000_000,
        symbol_idx: 0,
        timeframe_rank: 1,
        open: 100.0,
        high: 101.0,
        low: 99.0,
        close: 100.5,
        volume: 10.0,
    });
    clock.push(0, MarketEvent::BookSnapshot {
        ts_ns: t,
        symbol_idx: 0,
    });
    clock.push(0, MarketEvent::TradeTick {
        ts_ns: t,
        symbol_idx: 0,
        price: 100.0,
        size: 1.0,
        side: 1,
    });
    clock.push(0, MarketEvent::QuoteTick {
        ts_ns: t,
        symbol_idx: 0,
        bid: 99.9,
        ask: 100.1,
        bid_size: 10.0,
        ask_size: 10.0,
    });
    clock.push(0, MarketEvent::MagnifierBar {
        ts_ns: t,
        open_ns: t - 1_000_000_000,
        symbol_idx: 0,
        open: 100.0,
        high: 100.2,
        low: 99.8,
        close: 100.1,
        volume: 5.0,
    });
    clock.push(0, MarketEvent::Funding {
        ts_ns: t,
        symbol_idx: 0,
        rate: 0.0001,
        mark_price: 100.0,
    });

    let mut ranks = Vec::new();
    while let Some((_, ev)) = clock.pop() {
        ranks.push(ev.priority());
    }
    assert_eq!(ranks, vec![0, 1, 2, 3, 4, 11, 12, 1000]);
}

#[test]
fn test_real_bid_ask_sl_latency_and_same_callback_cancel() {
    let spec = make_mt5_gold_spec();
    let mut cfg = EngineConfigRs::default();
    cfg.initial_capital = 100_000.0;
    cfg.currency = "USD".to_string();
    cfg.position_mode = PositionMode::Ticket;
    cfg.latency_ns = 100_000_000; // 100 ms

    let mut core = SimulationCore::new(
        vec![spec],
        cfg,
        false,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks {
            on_fill: true,
            on_order_accepted: true,
            on_order_cancelled: true,
            ..Default::default()
        },
        CancelFlag::new(),
    )
    .unwrap();

    // Tick 0 at t = 1000ms: bid=2000.00, ask=2000.50
    let t0 = 1_000_000_000i64;
    core.process_tick_record(
        &TickRecord {
            ts_ns: t0,
            price_a: 2000.00,
            price_b: 2000.50,
            aux: 1.0,
            ..Default::default()
        },
        false,
    )
    .unwrap();

    // Strategy submits TWO buy orders at t = 1000ms; cancels order 1 in the SAME callback!
    let mut r1 = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 0.1);
    r1.tag = "cancel_me".to_string();
    let o1 = core.submit_order_from_strategy(None, r1).unwrap().unwrap();
    let mut r2 = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 0.1);
    r2.tag = "keep_me".to_string();
    r2.stop_loss = 1995.0;
    let o2 = core.submit_order_from_strategy(None, r2).unwrap().unwrap();

    // Same-callback open_orders() MUST see both orders immediately!
    let vis = core.venue.visible_open_orders(None);
    assert_eq!(vis.len(), 2);
    assert!(core.cancel_order_from_strategy(o1.order_id, "same_cb_cancel".to_string()));
    assert_eq!(core.venue.visible_open_orders(None).len(), 1);
    assert_eq!(core.venue.visible_open_orders(None)[0].order_id, o2.order_id);

    core.drain_strategy_commands(false).unwrap();
    // Still in-flight because latency = 100ms (activates at t = 1100ms)
    assert!(core.fills.is_empty());

    // Tick at t = 1050ms: still in-flight!
    core.process_tick_record(
        &TickRecord {
            ts_ns: t0 + 50_000_000,
            price_a: 2000.10,
            price_b: 2000.60,
            aux: 1.0,
            ..Default::default()
        },
        false,
    )
    .unwrap();
    assert!(core.fills.is_empty());

    // Tick at t = 1100ms: bid=2000.00, ask=2000.50 -> fills at EXACT Ask = 2000.50 (NOT 2000.70!)
    core.process_tick_record(
        &TickRecord {
            ts_ns: t0 + 100_000_000,
            price_a: 2000.00,
            price_b: 2000.50,
            aux: 1.0,
            ..Default::default()
        },
        false,
    )
    .unwrap();
    assert_eq!(core.fills.len(), 1);
    assert!((core.fills[0].price - 2000.50).abs() < 1e-12);
    assert!(core.fills[0].spread_cost.abs() < 1e-12);

    // Submit a 2nd independent ticket (0.1 lot, SL=1990)
    let mut r3 = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 0.1);
    r3.tag = "ticket2".to_string();
    r3.stop_loss = 1990.0;
    core.submit_order_from_strategy(None, r3).unwrap();
    core.drain_strategy_commands(false).unwrap();

    // Tick at t = 1300ms fills ticket 2
    core.process_tick_record(
        &TickRecord {
            ts_ns: t0 + 300_000_000,
            price_a: 2000.00,
            price_b: 2000.50,
            aux: 1.0,
            ..Default::default()
        },
        false,
    )
    .unwrap();
    assert_eq!(core.ledger.active_indices.len(), 2);

    // Test WF Snapshot & Restore preserves BOTH alive tickets and BOTH protective SL orders!
    let snap = core.snapshot_state();
    assert_eq!(snap.positions.len(), 2);
    assert_eq!(snap.protective_orders.len(), 2);
    let mut core2 = SimulationCore::new(
        vec![make_mt5_gold_spec()],
        core.config.clone(),
        false,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks::default(),
        CancelFlag::new(),
    )
    .unwrap();
    core2.restore_snapshot(snap).unwrap();
    assert_eq!(core2.ledger.active_indices.len(), 2);
    assert_eq!(core2.venue.open_orders_slice().len(), 2);

    // Tick at bid=1994.00, ask=1994.50 -> closes ONLY the SL=1995 ticket, leaves SL=1990 alive!
    core2
        .process_tick_record(
            &TickRecord {
                ts_ns: t0 + 500_000_000,
                price_a: 1994.00,
                price_b: 1994.50,
                aux: 1.0,
                ..Default::default()
            },
            false,
        )
        .unwrap();
    assert_eq!(core2.ledger.active_indices.len(), 1);
    assert_eq!(core2.venue.open_orders_slice().len(), 1);
    assert!((core2.venue.open_orders_slice()[0].trigger_price - 1990.0).abs() < 1e-12);
}

#[test]
fn test_crypto_perp_dual_side_and_post_only_trailing_modify() {
    let mut spec = make_spec("BTCUSDT", MarketKind::CryptoPerp, "USDT");
    spec.qty_step = 0.001;
    spec.min_qty = 0.001;
    spec.price_tick = 0.1;
    spec.leverage = 10.0;
    spec.maintenance_margin_rate = 0.05;

    let mut cfg = EngineConfigRs::default();
    cfg.initial_capital = 100_000.0;
    cfg.currency = "USDT".to_string();
    cfg.position_mode = PositionMode::DualSide;
    cfg.latency_ns = 0;

    let mut core = SimulationCore::new(
        vec![spec],
        cfg,
        false,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks::default(),
        CancelFlag::new(),
    )
    .unwrap();

    // Seed quote bid=50000, ask=50001
    let t0 = 1_700_000_000_000_000_000i64;
    core.process_tick_record(
        &TickRecord {
            ts_ns: t0,
            price_a: 50000.0,
            price_b: 50001.0,
            aux: 10.0,
            ..Default::default()
        },
        false,
    )
    .unwrap();

    // Open Long 1.0 and Short 0.4 simultaneously in DUAL_SIDE!
    let mut rl = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 1.0);
    rl.position_side = PositionSide::Long;
    rl.tag = "long_leg".to_string();
    core.submit_order_from_strategy(None, rl).unwrap();

    let mut rs = OrderRequest::new(0, OrderSide::Sell, OrderType::Market, 0.4);
    rs.position_side = PositionSide::Short;
    rs.tag = "short_leg".to_string();
    core.submit_order_from_strategy(None, rs).unwrap();

    // Post-only Buy Limit at 50002 (>= ask 50001) MUST be rejected!
    let mut rpo = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 0.1);
    rpo.limit_price = 50002.0;
    rpo.post_only = true;
    rpo.position_side = PositionSide::Long;
    rpo.tag = "post_only_cross".to_string();
    let po = core.submit_order_from_strategy(None, rpo).unwrap().unwrap();
    core.drain_strategy_commands(false).unwrap();

    // Next tick executes the two market orders
    core.process_tick_record(
        &TickRecord {
            ts_ns: t0 + 1_000_000,
            price_a: 50000.0,
            price_b: 50001.0,
            aux: 10.0,
            ..Default::default()
        },
        false,
    )
    .unwrap();
    assert_eq!(core.ledger.active_indices.len(), 2);
    let long_p = core
        .ledger
        .positions
        .iter()
        .find(|p| p.position_side == PositionSide::Long)
        .unwrap();
    let short_p = core
        .ledger
        .positions
        .iter()
        .find(|p| p.position_side == PositionSide::Short)
        .unwrap();
    assert!((long_p.qty - 1.0).abs() < 1e-12);
    assert!((short_p.qty + 0.4).abs() < 1e-12);

    // Check post-only was rejected (O(1) lookup via find_order_by_id!)
    let po_arc = core.venue.find_order_by_id(po.order_id).unwrap();
    assert_eq!(po_arc.status, OrderStatus::Rejected);
    assert_eq!(po_arc.reason, "post_only_would_cross");

    // Trailing Stop on Long leg (trail_offset = 100.0): modify to 50.0 -> rise to 50500 -> stop=50450 -> drop to 50440 -> closes!
    let long_pid = long_p.position_id;
    let mut rts = OrderRequest::new(0, OrderSide::Sell, OrderType::TrailingStop, 1.0);
    rts.trail_offset = 100.0;
    rts.reduce_only = true;
    rts.position_side = PositionSide::Long;
    rts.position_id = long_pid;
    rts.tag = "trail".to_string();
    rts.is_strategy_risk_order = true;
    let ts_ord = core.submit_order_from_strategy(None, rts).unwrap().unwrap();
    core.drain_strategy_commands(false).unwrap();
    // Modify trail_offset from 100 -> 50
    assert!(core.modify_order_from_strategy(
        ts_ord.order_id,
        None,
        None,
        None,
        None,
        None,
        Some(50.0),
        None,
    ));
    core.drain_strategy_commands(false).unwrap();

    core.process_tick_record(
        &TickRecord {
            ts_ns: t0 + 2_000_000,
            price_a: 50500.0,
            price_b: 50501.0,
            aux: 10.0,
            ..Default::default()
        },
        false,
    )
    .unwrap();
    // Still open; stop ratcheted to 50450
    assert_eq!(core.ledger.active_indices.len(), 2);

    core.process_tick_record(
        &TickRecord {
            ts_ns: t0 + 3_000_000,
            price_a: 50440.0,
            price_b: 50441.0,
            aux: 10.0,
            ..Default::default()
        },
        false,
    )
    .unwrap();
    // Long closed at 50440; Short 0.4 still open!
    assert_eq!(core.ledger.active_indices.len(), 1);
    assert_eq!(
        core.ledger.positions[core.ledger.active_indices[0]].position_side,
        PositionSide::Short
    );
}

#[test]
fn test_pure_ohlc_hedged_ambiguity_and_streaming_primitives() {
    // 1. Streaming BarAggregator, RollingHistoryBuffer, StreamingIndicatorEngine
    let mut agg = BarAggregator::new(1, 60_000_000_000, QuotePriceBasis::Mid);
    assert!(agg.on_quote(0, 0, 99.9, 100.1, 1.0).is_none());
    assert!(agg.on_quote(0, 30_000_000_000, 100.9, 101.1, 2.0).is_none());
    // Next minute opens -> closes minute 0 strictly post-close!
    let closed = agg.on_quote(0, 60_000_000_000, 101.9, 102.1, 1.0).unwrap();
    assert_eq!(closed.open_time_ns, 0);
    assert_eq!(closed.close_time_ns, 60_000_000_000);
    assert!((closed.open - 100.0).abs() < 1e-12);
    assert!((closed.close - 101.0).abs() < 1e-12);
    assert!((closed.mean_spread - 0.2).abs() < 1e-12);

    let mut hb = RollingHistoryBuffer::new(1, 4);
    let mut ind = StreamingIndicatorEngine::new(1);
    ind.register("sma3".to_string(), "sma", 3, 12, 26, 9, 2.0)
        .unwrap();
    for v in [10.0, 20.0, 30.0, 40.0] {
        hb.push(
            0,
            HistorySample {
                ts_ns: 0,
                open: v,
                high: v,
                low: v,
                close: v,
                volume: 1.0,
                turnover: v,
                bid: v,
                ask: v,
            },
        );
        ind.update_price(0, v, 1.0);
    }
    assert_eq!(hb.closes(0, 3), vec![20.0, 30.0, 40.0]);
    assert!((ind.value("sma3", 0) - 30.0).abs() < 1e-12);

    // 2. ThrottleFilter
    let mut tf = ThrottleFilter::new(1, 1_000_000_000, 0.0, 0.0);
    assert!(tf.should_dispatch(0, 0, 100.0, 0.0));
    assert!(!tf.should_dispatch(0, 500_000_000, 100.0, 0.0));
    assert!(tf.should_dispatch(0, 1_000_000_000, 100.0, 0.0));

    // 3. Mmap roundtrip + explicit drop + immediate Windows file delete + StreamingParquetSink
    let tmp = std::env::temp_dir().join("talyx_quant_engine_unit_rs_test");
    let _ = std::fs::remove_dir_all(&tmp);
    std::fs::create_dir_all(&tmp).unwrap();
    let mmap_file = tmp.join("ticks.mmap");
    let recs = vec![
        TickRecord {
            ts_ns: 100,
            price_a: 10.0,
            price_b: 10.1,
            aux: 1.0,
            aux_b: 3.5,
            ..Default::default()
        },
        TickRecord {
            ts_ns: 200,
            price_a: 10.2,
            price_b: 10.3,
            aux: 2.0,
            aux_b: 4.5,
            ..Default::default()
        },
    ];
    build_tick_mmap_from_records(&recs, &mmap_file, 0, 1).unwrap();
    {
        let reader = MmapTickReader::open(&mmap_file).unwrap();
        assert_eq!(reader.records().len(), 2);
        assert_eq!(reader.records()[1].ts_ns, 200);
        assert!((reader.records()[1].aux_b - 4.5).abs() < 1e-6);
        drop(reader);
    }
    // File MUST be deletable immediately on Windows after explicit drop!
    std::fs::remove_file(&mmap_file).unwrap();

    // StreamingParquetSink roundtrip
    let pdir = tmp.join("tables");
    let mut sink = StreamingParquetSink::create(pdir.clone()).unwrap();
    sink.push_fill(FillRs {
        fill_id: 1,
        order_id: 1,
        position_id: 1,
        symbol_idx: 0,
        symbol: "XAUUSD".to_string(),
        instrument_id: "MT5_CFD:XAUUSD".to_string(),
        side: OrderSide::Buy,
        position_side: PositionSide::Net,
        qty: 0.1,
        price: 2000.5,
        base_price: 2000.5,
        bar_idx: 0,
        bar_open_time_ns: 0,
        fill_time_ns: 1000,
        fee: 0.5,
        tax: 0.0,
        spread_cost: 0.0,
        impact_cost: 0.0,
        tag: "test".to_string(),
        is_liquidation: false,
        fx_rate: 1.0,
    })
    .unwrap();
    sink.finish().unwrap();
    assert!(pdir.join("fills.parquet").exists());
    assert!(pdir.join("orders.parquet").exists());
    assert!(pdir.join("trades.parquet").exists());
    assert!(pdir.join("ledger.parquet").exists());
    let _ = std::fs::remove_dir_all(&tmp);

    // 4. Pure OHLC hedged ambiguity counter increments when both Long & Short exist on same symbol
    let mut spec = make_spec("BTCUSDT", MarketKind::CryptoPerp, "USDT");
    spec.qty_step = 0.01;
    let mut cfg = EngineConfigRs::default();
    cfg.initial_capital = 100_000.0;
    cfg.currency = "USDT".to_string();
    cfg.position_mode = PositionMode::DualSide;
    let mut core = SimulationCore::new(
        vec![spec.clone()],
        cfg,
        false,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks::default(),
        CancelFlag::new(),
    )
    .unwrap();
    // DualSide pre-allocates Long at index 0 and Short at index 1!
    core.ledger.positions[0].qty = 1.0;
    core.ledger.positions[0].avg_entry_price = 100.0;
    core.ledger.positions[1].qty = -0.5;
    core.ledger.positions[1].avg_entry_price = 100.0;
    core.ledger.recompute_active();

    let data = BarMatrixData {
        n_bars: 1,
        n_syms: 1,
        specs: vec![spec],
        open_times_ns: vec![0],
        close_times_ns: vec![60_000_000_000],
        known_times_ns: vec![60_000_000_000],
        session_ids: vec![739_000],
        daily_day_ids: vec![739_000],
        session_ends: vec![true],
        sym_session_ends: vec![true],
        raw_open: vec![100.0],
        raw_high: vec![105.0],
        raw_low: vec![95.0],
        raw_close: vec![102.0],
        raw_volume: vec![1000.0],
        valid: vec![true],
        all_valid: true,
        mark_open: None,
        mark_high: None,
        mark_low: None,
        mark_close: None,
        index_open: None,
        index_high: None,
        index_low: None,
        index_close: None,
        lower_limit: None,
        upper_limit: None,
        impact_vol: None,
        impact_adv: None,
        bar_open_times_ns: None,
        bar_close_times_ns: None,
        fx_rates: None,
        tax_fx_rates: None,
        margin_fx_rates: None,
        membership: None,
        is_multi_calendar: false,
        interest_days: HashMap::new(),
        corporate_actions: vec![vec![]],
        funding_events: vec![vec![]],
        magnifier_bars: vec![vec![]],
    };
    core.phase2_intraday(&data, 0).unwrap();
    assert_eq!(core.venue.assumptions.hedged_ohlc_ambiguity, 1);
}

#[test]
fn test_review_1r_core_regression_fixes() {
    use arrow_array::{Float64Array, Int64Array, RecordBatch};
    use arrow_schema::{DataType, Field, Schema};
    use parquet::arrow::ArrowWriter;
    use std::sync::Arc;

    // 1. Multi-symbol ParquetTickStream & build_tick_mmap_from_parquet k-way chronological merge
    let tmp = std::env::temp_dir().join(format!(
        "talyx_rev1r_kway_{}_{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    std::fs::create_dir_all(&tmp).unwrap();
    let schema = Arc::new(Schema::new(vec![
        Field::new("ts_ns", DataType::Int64, false),
        Field::new("bid", DataType::Float64, false),
        Field::new("ask", DataType::Float64, false),
    ]));
    let write_pq = |path: &std::path::Path, ts: &[i64], bids: &[f64], asks: &[f64]| {
        let batch = RecordBatch::try_new(
            schema.clone(),
            vec![
                Arc::new(Int64Array::from(ts.to_vec())),
                Arc::new(Float64Array::from(bids.to_vec())),
                Arc::new(Float64Array::from(asks.to_vec())),
            ],
        )
        .unwrap();
        let file = std::fs::File::create(path).unwrap();
        let mut w = ArrowWriter::try_new(file, schema.clone(), None).unwrap();
        w.write(&batch).unwrap();
        w.close().unwrap();
    };
    let pq0 = tmp.join("sym0.parquet");
    let pq1 = tmp.join("sym1.parquet");
    write_pq(&pq0, &[100, 300, 500], &[10.0, 10.1, 10.2], &[10.1, 10.2, 10.3]);
    write_pq(&pq1, &[200, 300, 400], &[20.0, 20.1, 20.2], &[20.1, 20.2, 20.3]);

    let files = vec![(pq0.clone(), 0u16), (pq1.clone(), 1u16)];
    let mut stream = ParquetTickStream::new(files.clone(), false, None, None);
    let mut got: Vec<(i64, u16)> = Vec::new();
    while let Some(rec) = stream.next_tick().unwrap() {
        got.push((rec.ts_ns, rec.symbol_idx));
    }
    assert_eq!(
        got,
        vec![(100, 0), (200, 1), (300, 0), (300, 1), (400, 1), (500, 0)]
    );

    let mmap_path = tmp.join("merged.mmap");
    let hdr = build_tick_mmap_from_parquet(&files, &mmap_path, false, 2, None, None).unwrap();
    assert_eq!(hdr.record_count, 6);
    {
        let reader = MmapTickReader::open(&mmap_path).unwrap();
        let mm_got: Vec<(i64, u16)> = reader
            .records()
            .iter()
            .map(|r| (r.ts_ns, r.symbol_idx))
            .collect();
        assert_eq!(mm_got, got);
    }
    let _ = std::fs::remove_dir_all(&tmp);

    // 2. TrailingStop modify immediately recalculates trigger_price on tightening AND widening
    let mut spec = make_spec("BTCUSDT", MarketKind::CryptoPerp, "USDT");
    spec.qty_step = 0.1;
    spec.min_qty = 0.1;
    let mut cfg = EngineConfigRs::default();
    cfg.initial_capital = 100_000.0;
    cfg.currency = "USDT".to_string();
    let mut core = SimulationCore::new(
        vec![spec.clone()],
        cfg,
        false,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks::default(),
        CancelFlag::new(),
    )
    .unwrap();
    // Seed a quote at bid=100, ask=100.2 and open a long
    let tick0 = TickRecord {
        ts_ns: 1_000_000_000,
        price_a: 100.0,
        price_b: 100.2,
        aux: 1.0,
        ..Default::default()
    };
    core.process_tick_record(&tick0, false).unwrap();
    let mut r_entry = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 1.0);
    r_entry.tag = "entry".to_string();
    core.submit_order_from_strategy(None, r_entry).unwrap();
    core.drain_strategy_commands(false).unwrap();
    let tick1 = TickRecord {
        ts_ns: 2_000_000_000,
        price_a: 100.0,
        price_b: 100.2,
        aux: 1.0,
        ..Default::default()
    };
    core.process_tick_record(&tick1, false).unwrap();
    assert!((core.ledger.positions[0].qty - 1.0).abs() < 1e-12);

    // Submit TrailingStop Sell with trail_offset = 5.0 (anchor=100 -> trigger=95)
    let mut r_ts = OrderRequest::new(0, OrderSide::Sell, OrderType::TrailingStop, 1.0);
    r_ts.trail_offset = 5.0;
    r_ts.reduce_only = true;
    r_ts.tag = "trail".to_string();
    r_ts.is_strategy_risk_order = true;
    let ts_ord = core.submit_order_from_strategy(None, r_ts).unwrap().unwrap();
    core.drain_strategy_commands(false).unwrap();
    let cur = core.venue.find_open_order(ts_ord.order_id).unwrap();
    assert!((cur.trigger_price - 95.0).abs() < 1e-12);

    // Tighten trail_offset to 2.0 -> trigger MUST immediately move to 98.0 (without a new high!)
    core.venue
        .enqueue_modify(ts_ord.order_id, None, None, None, None, None, Some(2.0), None, core.event_ns);
    core.drain_strategy_commands(false).unwrap();
    let cur = core.venue.find_open_order(ts_ord.order_id).unwrap();
    assert!((cur.trigger_price - 98.0).abs() < 1e-12);

    // Widen trail_offset to 8.0 -> trigger MUST immediately move to 92.0!
    core.venue
        .enqueue_modify(ts_ord.order_id, None, None, None, None, None, Some(8.0), None, core.event_ns);
    core.drain_strategy_commands(false).unwrap();
    let cur = core.venue.find_open_order(ts_ord.order_id).unwrap();
    assert!((cur.trigger_price - 92.0).abs() < 1e-12);

    // 3. DUAL_SIDE implicit PositionSide::Net resolution & attached SL/TP isolation
    let mut cfg_ds = EngineConfigRs::default();
    cfg_ds.initial_capital = 100_000.0;
    cfg_ds.currency = "USDT".to_string();
    cfg_ds.position_mode = PositionMode::DualSide;
    let mut core_ds = SimulationCore::new(
        vec![spec.clone()],
        cfg_ds,
        false,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks::default(),
        CancelFlag::new(),
    )
    .unwrap();
    core_ds.process_tick_record(&tick0, false).unwrap();
    // Open Long (with SL=90) and Short (with SL=110) using implicit PositionSide::Net!
    let mut r_le = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 1.0);
    r_le.tag = "long_entry".to_string();
    r_le.stop_loss = 90.0;
    core_ds.submit_order_from_strategy(None, r_le).unwrap();
    let mut r_se = OrderRequest::new(0, OrderSide::Sell, OrderType::Market, 1.0);
    r_se.tag = "short_entry".to_string();
    r_se.stop_loss = 110.0;
    core_ds.submit_order_from_strategy(None, r_se).unwrap();
    core_ds.drain_strategy_commands(false).unwrap();
    core_ds.process_tick_record(&tick1, false).unwrap();
    assert!((core_ds.ledger.positions[0].qty - 1.0).abs() < 1e-12);
    assert!((core_ds.ledger.positions[1].qty + 1.0).abs() < 1e-12);
    assert_eq!(core_ds.venue.open_orders_slice().len(), 2); // Long SL @ 90 & Short SL @ 110

    // Close ONLY Short via Buy reduce_only=true with implicit PositionSide::Net!
    let mut r_cs = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 1.0);
    r_cs.reduce_only = true;
    r_cs.tag = "close_short".to_string();
    core_ds.submit_order_from_strategy(None, r_cs).unwrap();
    core_ds.drain_strategy_commands(false).unwrap();
    let tick2 = TickRecord {
        ts_ns: 3_000_000_000,
        price_a: 100.0,
        price_b: 100.2,
        aux: 1.0,
        ..Default::default()
    };
    core_ds.process_tick_record(&tick2, false).unwrap();
    assert!((core_ds.ledger.positions[0].qty - 1.0).abs() < 1e-12); // Long untouched
    assert!(core_ds.ledger.positions[1].qty.abs() < 1e-12); // Short closed
    // Long's SL @ 90 MUST still be alive (only Short's SL @ 110 cancelled)!
    assert_eq!(core_ds.venue.open_orders_slice().len(), 1);
    assert!((core_ds.venue.open_orders_slice()[0].trigger_price - 90.0).abs() < 1e-12);

    // 4. Fast-path tick liquidation FX parity (maintenance_margin_rate uses fx, NOT margin_fx!)
    let mut fx_spec = make_spec("EURJPY", MarketKind::Fx, "JPY");
    fx_spec.contract_multiplier = 1.0;
    fx_spec.leverage = 20.0;
    fx_spec.maintenance_margin_rate = 0.10;
    let mut cfg_fx = EngineConfigRs::default();
    cfg_fx.initial_capital = 100.0;
    cfg_fx.currency = "USD".to_string();
    let mut core_fx = SimulationCore::new(
        vec![fx_spec],
        cfg_fx,
        true,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks::default(),
        CancelFlag::new(),
    )
    .unwrap();
    core_fx.fx_cache[0] = 0.01; // 1 JPY = 0.01 USD
    core_fx.margin_fx_cache[0] = 5.0; // Deliberately huge margin_fx (e.g., EUR->USD != JPY->USD)
    core_fx.ledger.positions[0].qty = 100.0;
    core_fx.ledger.positions[0].avg_entry_price = 150.0;
    core_fx.ledger.recompute_active();
    let tick_fx = TickRecord {
        ts_ns: 1_000_000_000,
        price_a: 150.0,
        price_b: 150.02,
        aux: 1.0,
        ..Default::default()
    };
    core_fx.process_tick_record(&tick_fx, false).unwrap();
    assert!(!core_fx.ledger.bankrupt);
    assert!((core_fx.ledger.positions[0].qty - 100.0).abs() < 1e-12);

    // 5. CRYPTO_PERP tick mode TriggerBasis::Mark uses set_reference_prices + emits warning
    let mut cfg_mk = EngineConfigRs::default();
    cfg_mk.initial_capital = 100_000.0;
    cfg_mk.currency = "USDT".to_string();
    let mut core_mk = SimulationCore::new(
        vec![spec],
        cfg_mk,
        false,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks::default(),
        CancelFlag::new(),
    )
    .unwrap();
    core_mk.set_reference_prices(0, Some(95.0), None);
    core_mk.ledger.positions[0].qty = 1.0;
    core_mk.ledger.positions[0].avg_entry_price = 100.0;
    core_mk.ledger.recompute_active();
    let mut r_mk = OrderRequest::new(0, OrderSide::Sell, OrderType::StopMarket, 1.0);
    r_mk.trigger_price = 96.0;
    r_mk.reduce_only = true;
    r_mk.trigger_basis = TriggerBasis::Mark;
    r_mk.tag = "mark_sl".to_string();
    r_mk.is_strategy_risk_order = true;
    core_mk.submit_order_from_strategy(None, r_mk).unwrap();
    core_mk.drain_strategy_commands(false).unwrap();
    core_mk.process_tick_record(&tick0, false).unwrap();
    assert!(core_mk.ledger.positions[0].qty.abs() < 1e-12);
    assert!(core_mk
        .warnings
        .iter()
        .any(|w| w.code == "tick_stop_trigger_bar_fallback"));
}

// ── Phase 2 Pure-Rust Driver, Accounting Events, O(1) Streaming & Error Tests ─

struct RustFnHost<'a, FBar, FTick> {
    core: &'a CoreCell,
    on_bar_fn: FBar,
    on_tick_fn: FTick,
    callbacks: Vec<CallbackDispatch>,
    timers: Vec<(u32, i64)>,
}

impl<'a, FBar, FTick> StrategyHost for RustFnHost<'a, FBar, FTick>
where
    FBar: FnMut(&CoreCell, usize) -> Result<(), String>,
    FTick: FnMut(&CoreCell, &TickRecord, &str) -> Result<(), String>,
{
    type Error = String;

    fn engine_error(msg: String) -> String {
        msg
    }

    fn on_bar_step(&mut self, bar: usize) -> Result<(), String> {
        (self.on_bar_fn)(self.core, bar)
    }

    fn on_tick(&mut self, rec: &TickRecord, symbol: &str) -> Result<(), String> {
        (self.on_tick_fn)(self.core, rec, symbol)
    }

    fn on_trade(&mut self, rec: &TickRecord, symbol: &str) -> Result<(), String> {
        (self.on_tick_fn)(self.core, rec, symbol)
    }

    fn on_timer(&mut self, timer_id: u32, fire_ns: i64) -> Result<(), String> {
        self.timers.push((timer_id, fire_ns));
        Ok(())
    }

    fn on_aggregated_bar(
        &mut self,
        _rank: u16,
        _bar: &AggregatedBar,
        _symbol: &str,
    ) -> Result<(), String> {
        Ok(())
    }

    fn on_callback(&mut self, cb: CallbackDispatch) -> Result<(), String> {
        self.callbacks.push(cb);
        Ok(())
    }
}

#[test]
fn test_phase2_pure_rust_strategy_host_bar_and_tick_driver() {
    // 1. Drive a Bar run strictly in pure Rust via StrategyHost (zero Python!)
    let mut spec = make_spec("AAPL", MarketKind::Us, "USD");
    spec.qty_step = 1.0;
    spec.min_qty = 1.0;
    let mut cfg = EngineConfigRs::default();
    cfg.initial_capital = 10_000.0;
    cfg.currency = "USD".to_string();
    let core = SimulationCore::new(
        vec![spec.clone()],
        cfg,
        false,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks {
            on_bar: true,
            on_fill: true,
            ..Default::default()
        },
        CancelFlag::new(),
    )
    .unwrap();
    let cell = CoreCell::new(core);
    let data = Arc::new(BarMatrixData {
        n_bars: 3,
        n_syms: 1,
        specs: vec![spec],
        open_times_ns: vec![0, DAY_NS, 2 * DAY_NS],
        close_times_ns: vec![DAY_NS - 1, 2 * DAY_NS - 1, 3 * DAY_NS - 1],
        known_times_ns: vec![DAY_NS - 1, 2 * DAY_NS - 1, 3 * DAY_NS - 1],
        session_ids: vec![739_000, 739_001, 739_002],
        daily_day_ids: vec![739_000, 739_001, 739_002],
        session_ends: vec![true, true, true],
        sym_session_ends: vec![true, true, true],
        raw_open: vec![100.0, 100.0, 110.0],
        raw_high: vec![101.0, 112.0, 115.0],
        raw_low: vec![99.0, 99.0, 109.0],
        raw_close: vec![100.0, 110.0, 110.0],
        raw_volume: vec![1000.0, 1000.0, 1000.0],
        valid: vec![true, true, true],
        all_valid: true,
        mark_open: None,
        mark_high: None,
        mark_low: None,
        mark_close: None,
        index_open: None,
        index_high: None,
        index_low: None,
        index_close: None,
        lower_limit: None,
        upper_limit: None,
        impact_vol: None,
        impact_adv: None,
        bar_open_times_ns: None,
        bar_close_times_ns: None,
        fx_rates: None,
        tax_fx_rates: None,
        margin_fx_rates: None,
        membership: None,
        is_multi_calendar: false,
        interest_days: HashMap::new(),
        corporate_actions: vec![vec![]],
        funding_events: vec![vec![]],
        magnifier_bars: vec![vec![]],
    });
    let mut host = RustFnHost {
        core: &cell,
        on_bar_fn: |c: &CoreCell, bar: usize| {
            if bar == 0 {
                let req = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 10.0);
                c.borrow_mut().submit_order_from_strategy(None, req)?;
            } else if bar == 1 {
                let mut req = OrderRequest::new(0, OrderSide::Sell, OrderType::Market, 10.0);
                req.reduce_only = true;
                c.borrow_mut().submit_order_from_strategy(None, req)?;
            }
            Ok(())
        },
        on_tick_fn: |_: &CoreCell, _: &TickRecord, _: &str| Ok(()),
        callbacks: Vec::new(),
        timers: Vec::new(),
    };
    let out = run_bar_range(&cell, &data, &mut host, 0, 3, -1, None, None, false).unwrap();
    cell.borrow_mut()
        .finalize_run(Some(&data), 2, data.close_times_ns[2])
        .unwrap();
    assert_eq!(out.equity_slice.len(), 3);
    // Bought 10 @ 100 on bar 1 open, sold 10 @ 110 on bar 2 open -> +100 profit!
    assert!((cell.borrow().ledger.cash - 10_100.0).abs() < 1e-9);
    assert_eq!(cell.borrow().fills.len(), 2);
}

#[test]
fn test_phase2_pure_tick_accounting_swap_funding_ca_t1_gfd_and_multisym_valuation() {
    // A. MT5 CFD overnight swap (with triple Wednesday rollover) in pure Tick mode!
    let mut cfd = make_mt5_gold_spec();
    cfd.cfd_swap_mode = 1; // points
    cfd.cfd_swap_long = -5.0; // -5 pts/day = -$5/lot/day
    cfd.cfd_swap_rollover_3days = 3; // Wednesday
    let tue_ord = ordinal_from_iso("2025-01-07").unwrap(); // Tuesday
    let thu_ord = ordinal_from_iso("2025-01-09").unwrap(); // Thursday -> 4 rollover days (1 + 3)!
    let tue_ns = (tue_ord as i64 - 719_163) * DAY_NS + 3_600_000_000_000;
    let thu_ns = (thu_ord as i64 - 719_163) * DAY_NS + 3_600_000_000_000;

    let mut cfg_cfd = EngineConfigRs::default();
    cfg_cfd.initial_capital = 100_000.0;
    cfg_cfd.max_position = 5.0;
    cfg_cfd.currency = "USD".to_string();
    let core_cfd = SimulationCore::new(
        vec![cfd],
        cfg_cfd,
        false,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks {
            on_tick: true,
            ..Default::default()
        },
        CancelFlag::new(),
    )
    .unwrap();
    let cell_cfd = CoreCell::new(core_cfd);
    let ticks_cfd = vec![
        TickRecord { ts_ns: tue_ns, price_a: 2000.0, price_b: 2000.0, aux: 1.0, ..Default::default() },
        TickRecord { ts_ns: tue_ns + 1_000_000_000, price_a: 2000.0, price_b: 2000.0, aux: 1.0, ..Default::default() },
        TickRecord { ts_ns: thu_ns, price_a: 2000.0, price_b: 2000.0, aux: 1.0, ..Default::default() },
    ];
    let mut step = 0usize;
    let mut host_cfd = RustFnHost {
        core: &cell_cfd,
        on_bar_fn: |_: &CoreCell, _: usize| Ok(()),
        on_tick_fn: |c: &CoreCell, _: &TickRecord, _: &str| {
            step += 1;
            if step == 1 {
                let req = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 1.0);
                c.borrow_mut().submit_order_from_strategy(None, req)?;
            }
            Ok(())
        },
        callbacks: Vec::new(),
        timers: Vec::new(),
    };
    let out_cfd = run_tick_driver(&cell_cfd, TickSource::Slice(&ticks_cfd), &mut host_cfd, false, 300_000_000_000).unwrap();
    // 4 rollover days * $5/day = $20 swap cost!
    assert!((cell_cfd.borrow().ledger.total_swap - 20.0).abs() < 1e-9);
    assert!((out_cfd.final_equity - 99_980.0).abs() < 1e-9);
    assert!(cell_cfd.borrow().ledger_entries.iter().any(|e| e.kind == "swap"));

    // B. Perpetual 8h Funding + FX event in pure Tick mode via EventClock!
    let mut perp = make_spec("BTCUSDT", MarketKind::CryptoPerp, "USDT");
    perp.qty_step = 0.1;
    perp.min_qty = 0.1;
    let mut cfg_p = EngineConfigRs::default();
    cfg_p.initial_capital = 100_000.0;
    cfg_p.currency = "USD".to_string();
    let mut core_p = SimulationCore::new(
        vec![perp],
        cfg_p,
        true,
        false,
        true,
        false,
        2_000_000_000,
        StrategyHooks {
            on_tick: true,
            ..Default::default()
        },
        CancelFlag::new(),
    )
    .unwrap();
    let mut aux_p = TickAuxData::empty(1);
    aux_p.fx_events[0].push(FxEventRs {
        symbol_idx: 0,
        time_ns: 500_000_000,
        fx_rate: 1.0,
        tax_fx_rate: None,
        margin_fx_rate: None,
    });
    aux_p.funding_events[0].push(FundingEventRs {
        symbol_idx: 0,
        time_ns: 2_500_000_000,
        rate: 0.001, // 0.1% funding
        mark_price: 50_000.0,
    });
    core_p.set_tick_aux(aux_p);
    let cell_p = CoreCell::new(core_p);
    let ticks_p = vec![
        TickRecord { ts_ns: 1_000_000_000, price_a: 50_000.0, price_b: 50_000.0, aux: 1.0, ..Default::default() },
        TickRecord { ts_ns: 2_000_000_000, price_a: 50_000.0, price_b: 50_000.0, aux: 1.0, ..Default::default() },
        TickRecord { ts_ns: 3_000_000_000, price_a: 50_000.0, price_b: 50_000.0, aux: 1.0, ..Default::default() },
    ];
    let mut step_p = 0usize;
    let mut host_p = RustFnHost {
        core: &cell_p,
        on_bar_fn: |_: &CoreCell, _: usize| Ok(()),
        on_tick_fn: |c: &CoreCell, _: &TickRecord, _: &str| {
            step_p += 1;
            if step_p == 1 {
                let req = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 1.0);
                c.borrow_mut().submit_order_from_strategy(None, req)?;
            }
            Ok(())
        },
        callbacks: Vec::new(),
        timers: Vec::new(),
    };
    let out_p = run_tick_driver(&cell_p, TickSource::Slice(&ticks_p), &mut host_p, false, 300_000_000_000).unwrap();
    // 1.0 BTC * 50,000 * 0.001 = $50 funding cost!
    assert!((cell_p.borrow().ledger.total_funding - 50.0).abs() < 1e-9);
    assert!((out_p.final_equity - 99_950.0).abs() < 1e-9);

    // C. CN Stock T+1 unlock + Corporate Action (2-for-1 split + $1 div) + GFD expiry in pure Tick mode!
    let mut cn = make_spec("600519", MarketKind::Cn, "CNY");
    cn.qty_step = 100.0;
    cn.min_qty = 100.0;
    cn.sell_after_trading_days = 1;
    cn.stamp_duty_enabled = false;
    let d1_ord = ordinal_from_iso("2025-03-03").unwrap();
    let d2_ord = ordinal_from_iso("2025-03-04").unwrap();
    let d1_open = (d1_ord as i64 - 719_163) * DAY_NS + 3_600_000_000_000;
    let d1_close = d1_open + 14_400_000_000_000;
    let d2_open = (d2_ord as i64 - 719_163) * DAY_NS + 3_600_000_000_000;

    let mut cfg_cn = EngineConfigRs::default();
    cfg_cn.initial_capital = 100_000.0;
    cfg_cn.currency = "CNY".to_string();
    cfg_cn.shorting_allowed = false;
    let mut core_cn = SimulationCore::new(
        vec![cn],
        cfg_cn,
        false,
        true,
        false,
        false,
        1i64 << 62,
        StrategyHooks {
            on_tick: true,
            on_corporate_action: true,
            ..Default::default()
        },
        CancelFlag::new(),
    )
    .unwrap();
    let mut aux_cn = TickAuxData::empty(1);
    aux_cn.session_boundaries[0].push(SessionBoundaryRs {
        symbol_idx: 0,
        time_ns: d1_open,
        session_id: d1_ord,
        is_open: true,
        interest_days: 1,
    });
    aux_cn.session_boundaries[0].push(SessionBoundaryRs {
        symbol_idx: 0,
        time_ns: d1_close,
        session_id: d1_ord,
        is_open: false,
        interest_days: 1,
    });
    aux_cn.session_boundaries[0].push(SessionBoundaryRs {
        symbol_idx: 0,
        time_ns: d2_open,
        session_id: d2_ord,
        is_open: true,
        interest_days: 1,
    });
    aux_cn.corporate_actions[0].push(CorporateActionRs {
        symbol_idx: 0,
        ex_date: "2025-03-04".to_string(),
        ex_session_id: d2_ord,
        ex_time_ns: d2_open,
        split_ratio: 2.0,
        cash_dividend: 1.0,
        dividend_factor: 1.0,
        source: "test".to_string(),
    });
    core_cn.set_tick_aux(aux_cn);
    let cell_cn = CoreCell::new(core_cn);
    let ticks_cn = vec![
        TickRecord { ts_ns: d1_open + 1_000, price_a: 100.0, price_b: 100.0, aux: 1.0, ..Default::default() },
        TickRecord { ts_ns: d1_open + 2_000, price_a: 100.0, price_b: 100.0, aux: 1.0, ..Default::default() },
        TickRecord { ts_ns: d1_open + 3_000, price_a: 100.0, price_b: 100.0, aux: 1.0, ..Default::default() },
        TickRecord { ts_ns: d2_open + 1_000, price_a: 49.5, price_b: 49.5, aux: 1.0, ..Default::default() },
        TickRecord { ts_ns: d2_open + 2_000, price_a: 49.5, price_b: 49.5, aux: 1.0, ..Default::default() },
    ];
    let mut step_cn = 0usize;
    let mut gfd_oid = 0u64;
    let mut host_cn = RustFnHost {
        core: &cell_cn,
        on_bar_fn: |_: &CoreCell, _: usize| Ok(()),
        on_tick_fn: |c: &CoreCell, _: &TickRecord, _: &str| {
            step_cn += 1;
            if step_cn == 1 {
                // Buy 100 shares @ 100 + submit resting GFD limit Buy @ 50 (expires on d1_close!)
                let req_b = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 100.0);
                c.borrow_mut().submit_order_from_strategy(None, req_b)?;
                let mut req_gfd = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 100.0);
                req_gfd.limit_price = 50.0;
                req_gfd.tif = TimeInForce::Gfd;
                if let Some(o) = c.borrow_mut().submit_order_from_strategy(None, req_gfd)? {
                    gfd_oid = o.order_id;
                }
            } else if step_cn == 2 {
                // Same-day sell MUST be rejected by CN T+1!
                let mut req_s = OrderRequest::new(0, OrderSide::Sell, OrderType::Market, 100.0);
                req_s.reduce_only = true;
                c.borrow_mut().submit_order_from_strategy(None, req_s)?;
            } else if step_cn == 4 {
                // Day 2: T+1 unlocked AND 2-for-1 split turned 100 -> 200 shares! Sell all 200!
                let qty_now = c.borrow().ledger.positions[0].qty;
                assert!((qty_now - 200.0).abs() < 1e-9);
                let mut req_s2 = OrderRequest::new(0, OrderSide::Sell, OrderType::Market, 200.0);
                req_s2.reduce_only = true;
                c.borrow_mut().submit_order_from_strategy(None, req_s2)?;
            }
            Ok(())
        },
        callbacks: Vec::new(),
        timers: Vec::new(),
    };
    let out_cn = run_tick_driver(&cell_cn, TickSource::Slice(&ticks_cn), &mut host_cn, false, 300_000_000_000).unwrap();
    // Bought 100 @ 100 (-10,000), received $1/sh dividend (+100), split to 200, sold 200 @ 49.5 (+9,900) => net 0 => equity = 100,000!
    assert!((out_cn.final_equity - 100_000.0).abs() < 1e-6);
    assert!(host_cn.callbacks.iter().any(|c| matches!(c, CallbackDispatch::OnCorporateAction { .. })));
    drop(host_cn);
    assert_eq!(cell_cn.borrow().venue.find_order_by_id(gfd_oid).unwrap().status, OrderStatus::Expired);

    // D. Multi-symbol Tick valuation safety: symbol B has open position & NO ticks yet while A ticks -> NO NaN, NO false liquidation!
    let sym_a = make_spec("EURUSD", MarketKind::Fx, "USD");
    let sym_b = make_spec("GBPUSD", MarketKind::Fx, "USD");
    let mut cfg_m = EngineConfigRs::default();
    cfg_m.initial_capital = 10_000.0;
    cfg_m.currency = "USD".to_string();
    let mut core_m = SimulationCore::new(
        vec![sym_a, sym_b],
        cfg_m,
        false,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks::default(),
        CancelFlag::new(),
    )
    .unwrap();
    // Symbol B holds a carried Long position of 10,000 units @ 1.25 (last_valid_price = 1.25), while event_quotes[1] is still 0.0!
    core_m.ledger.positions[1].qty = 10_000.0;
    core_m.ledger.positions[1].avg_entry_price = 1.25;
    core_m.ledger.positions[1].last_valid_price = 1.25;
    core_m.ledger.recompute_active();
    // Resting market sell on symbol B MUST NOT match when only symbol A ticks!
    let mut req_b = OrderRequest::new(1, OrderSide::Sell, OrderType::Market, 10_000.0);
    req_b.immediate_direct = true;
    core_m.submit_order_from_strategy(None, req_b).unwrap();

    // Symbol A ticks while symbol B has ZERO ticks:
    core_m
        .process_tick_record(
            &TickRecord {
                ts_ns: 1_000_000_000,
                price_a: 1.10,
                price_b: 1.1002,
                aux: 1.0,
                ..Default::default()
            },
            false,
        )
        .unwrap();
    let eq_m = core_m.current_equity();
    assert!(eq_m.is_finite());
    assert!((eq_m - 10_000.0).abs() < 1e-9);
    assert!(!core_m.ledger.bankrupt);
    // Symbol B position was NOT falsely liquidated AND its order was NOT matched on symbol A's tick!
    assert!((core_m.ledger.positions[1].qty - 10_000.0).abs() < 1e-9);
}

#[test]
fn test_phase2_o1_streaming_order_eviction_and_sink_error_propagation() {
    // 1. Verify O(1) archive eviction keeps `all_orders_len()` tiny (<= 1) across 10,000 streamed terminal orders!
    let tmp = std::env::temp_dir().join(format!(
        "talyx_p2_stream_evict_{}_{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    let mut spec = make_spec("XAUUSD", MarketKind::Mt5Cfd, "USD");
    spec.contract_multiplier = 1.0;
    spec.qty_step = 0.1;
    spec.min_qty = 0.1;
    let mut cfg = EngineConfigRs::default();
    cfg.initial_capital = 1_000_000.0;
    cfg.currency = "USD".to_string();
    let mut core = SimulationCore::new(
        vec![spec],
        cfg,
        false,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks::default(),
        CancelFlag::new(),
    )
    .unwrap();
    core.enable_parquet_sink(tmp.clone()).unwrap();

    let mut ts = 1_000_000_000i64;
    for k in 0..5_000usize {
        let side = if k % 2 == 0 {
            OrderSide::Buy
        } else {
            OrderSide::Sell
        };
        let req = OrderRequest::new(0, side, OrderType::Market, 0.1);
        core.submit_order_from_strategy(None, req).unwrap();
        core.drain_strategy_commands(false).unwrap();
        core.process_tick_record(
            &TickRecord {
                ts_ns: ts,
                price_a: 2000.0,
                price_b: 2000.1,
                aux: 1.0,
                ..Default::default()
            },
            false,
        )
        .unwrap();
        ts += 1_000_000;
        // Every filled order is immediately evicted from `all_orders` and streamed to sink!
        assert!(
            core.venue.all_orders_len() <= 1,
            "Expected O(1) terminal order eviction, got {} orders in memory at iter {k}",
            core.venue.all_orders_len()
        );
    }
    core.finalize_run(None, -1, ts).unwrap();
    assert_eq!(core.orders_total, 5_000);
    assert_eq!(core.fills_total, 5_000);
    assert_eq!(core.trades_total, 2_500);
    assert_eq!(core.venue.all_orders_len(), 0);
    assert!(tmp.join("orders.parquet").is_file());
    let _ = std::fs::remove_dir_all(&tmp);

    // 2. Verify sink creation error propagates cleanly (never silently swallowed!)
    let mut core_err = SimulationCore::new(
        vec![make_mt5_gold_spec()],
        EngineConfigRs::default(),
        false,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks::default(),
        CancelFlag::new(),
    )
    .unwrap();
    // Create a regular file, then try to use it as a parquet output directory -> MUST return Err!
    let bad_file = std::env::temp_dir().join(format!("talyx_p2_bad_dir_{}.txt", std::process::id()));
    std::fs::write(&bad_file, b"not a directory").unwrap();
    let err_res = core_err.enable_parquet_sink(bad_file.clone());
    let _ = std::fs::remove_file(&bad_file);
    assert!(err_res.is_err());
}

#[test]
fn test_review_a_h5_h6_h7_m1_m6_l4_l5_core_invariants() {
    // 1) A-H7: PricePointMatcher::crossing_bar rejects NaN / non-finite values
    let spec_us = make_spec("AAPL", MarketKind::Us, "USD");
    let data1 = BarMatrixData {
        n_bars: 1,
        n_syms: 1,
        specs: vec![spec_us.clone()],
        open_times_ns: vec![DAY_NS],
        close_times_ns: vec![2 * DAY_NS],
        known_times_ns: vec![2 * DAY_NS],
        session_ids: vec![739_000],
        daily_day_ids: vec![739_000],
        session_ends: vec![true],
        sym_session_ends: vec![true],
        raw_open: vec![100.0],
        raw_high: vec![110.0],
        raw_low: vec![90.0],
        raw_close: vec![105.0],
        raw_volume: vec![10_000.0],
        valid: vec![true],
        all_valid: true,
        is_multi_calendar: false,
        mark_open: None,
        mark_high: None,
        mark_low: None,
        mark_close: None,
        index_open: None,
        index_high: None,
        index_low: None,
        index_close: None,
        lower_limit: None,
        upper_limit: None,
        impact_vol: None,
        impact_adv: None,
        bar_open_times_ns: None,
        bar_close_times_ns: None,
        fx_rates: None,
        tax_fx_rates: None,
        margin_fx_rates: None,
        membership: None,
        corporate_actions: vec![vec![]],
        funding_events: vec![vec![]],
        interest_days: HashMap::new(),
        magnifier_bars: vec![vec![]],
    };
    let core_h7 = SimulationCore::new(
        vec![spec_us.clone()],
        EngineConfigRs::default(),
        false,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks::default(),
        CancelFlag::new(),
    )
    .unwrap();
    let mut lim_ord = talyx_quant_engine::venue::SimulatedVenue::make_order_from_request(
        1,
        "AAPL".to_string(),
        &{
            let mut r = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 10.0);
            r.limit_price = 95.0;
            r
        },
        0,
        0,
        DAY_NS,
        DAY_NS,
    );
    assert!(
        talyx_quant_engine::matcher::PricePointMatcher::crossing_bar(
            &core_h7, &data1, &lim_ord, 0, f64::NAN, 90.0
        )
        .is_none()
    );
    assert!(
        talyx_quant_engine::matcher::PricePointMatcher::crossing_bar(
            &core_h7, &data1, &lim_ord, 0, 100.0, f64::NAN
        )
        .is_none()
    );
    lim_ord.limit_price = f64::NAN;
    assert!(
        talyx_quant_engine::matcher::PricePointMatcher::crossing_bar(
            &core_h7, &data1, &lim_ord, 0, 100.0, 90.0
        )
        .is_none()
    );

    // 2) A-H6: CapitalModel::Cash shrink-to-fit with cost_multiple + per-share + min fee + HK ceil stamp duty
    //    must NEVER drive cash negative and must record reason="insufficient_cash".
    let mut hk = make_spec("0700.HK", MarketKind::Hk, "HKD");
    hk.min_qty = 100.0;
    hk.qty_step = 100.0;
    hk.commission_rate = 0.001;
    hk.commission_min = 50.0;
    hk.commission_per_share = 0.25;
    hk.stamp_duty_enabled = true;
    hk.tax_schedule = vec![TaxScheduleRow {
        start_ord: i32::MIN,
        end_ord: None,
        buy_rate: 0.001,
        sell_rate: 0.001,
        has_rounding: true,
        rounding_unit: Some(1.0),
    }];
    hk.half_spread_bps = 0.0;
    hk.slippage_bps = 0.0;
    let mut cfg_cash = EngineConfigRs::default();
    cfg_cash.initial_capital = 20_100.0; // Enough for 100 shares (~10,000 + fees), NOT 200 shares (~20,000 + 3x fees + stamp)
    cfg_cash.currency = "HKD".to_string();
    cfg_cash.shorting_allowed = false;
    cfg_cash.max_position = 10.0;
    cfg_cash.cost_multiple = 3.0;
    let mut core_cash = SimulationCore::new(
        vec![hk],
        cfg_cash,
        false,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks::default(),
        CancelFlag::new(),
    )
    .unwrap();
    core_cash.event_ns = DAY_NS;
    let mut req = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 200.0);
    req.immediate_direct = true;
    let ord = core_cash.submit_order_from_strategy(None, req).unwrap().unwrap();
    let filled = core_cash
        .try_fill_order(None, ord.order_id, -1, 100.0, 2, false, false, true, None)
        .unwrap();
    assert!(filled);
    assert!(
        core_cash.ledger.cash >= -1e-9,
        "Cash mode buy drove cash negative: {}",
        core_cash.ledger.cash
    );
    assert_eq!(core_cash.ledger.net_qty_for_symbol(0), 100.0);
    let archived = core_cash.venue.find_order_by_id(ord.order_id).unwrap();
    assert_eq!(archived.reason, "insufficient_cash");

    // 3) A-H5: Delayed liquidation completion on financed StockMargin long with positive equity must NOT trigger bankruptcy
    let mut us1 = make_spec("SPY", MarketKind::Us, "USD");
    us1.leverage = 2.0;
    us1.maintenance_margin_rate = 0.25;
    let mut us2 = make_spec("QQQ", MarketKind::Us, "USD");
    us2.leverage = 2.0;
    us2.maintenance_margin_rate = 0.25;
    let mut cfg_sm = EngineConfigRs::default();
    cfg_sm.initial_capital = 100_000.0;
    cfg_sm.currency = "USD".to_string();
    cfg_sm.max_position = 2.0;
    let mut core_sm = SimulationCore::new(
        vec![us1, us2],
        cfg_sm,
        false,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks::default(),
        CancelFlag::new(),
    )
    .unwrap();
    // Buy 1500 SPY @ 100 (financed long -> cash = -50,000, equity = +100,000) and 100 QQQ @ 100 (cash = -60,000, equity = +100,000)
    core_sm.event_ns = DAY_NS;
    core_sm.event_quotes[0] = talyx_quant_engine::ledger::QuoteVal::from_single(100.0);
    core_sm.event_quotes[1] = talyx_quant_engine::ledger::QuoteVal::from_single(100.0);
    for (s, q) in [(0usize, 1500.0), (1usize, 100.0)] {
        let mut r = OrderRequest::new(s, OrderSide::Buy, OrderType::Market, q);
        r.immediate_direct = true;
        let o = core_sm.submit_order_from_strategy(None, r).unwrap().unwrap();
        core_sm
            .try_fill_order(None, o.order_id, -1, 100.0, 2, false, false, true, None)
            .unwrap();
    }
    assert!(core_sm.ledger.cash < 0.0);
    // Mark symbol 1 as pending liquidation, then deliver a valid tick on symbol 1 while symbol 0 remains strongly positive equity
    core_sm.pending_liquidation_syms.insert(1);
    // A-L4: Also verify PortfolioSnapshot preserves pending_liquidation_syms roundtrip!
    let snap = core_sm.snapshot_state();
    assert_eq!(snap.pending_liquidation_syms, vec![1]);
    let snap_json = serde_json::to_string(&snap).unwrap();
    let snap_rt: talyx_quant_engine::types::PortfolioSnapshot = serde_json::from_str(&snap_json).unwrap();
    assert_eq!(snap_rt.pending_liquidation_syms, vec![1]);
    core_sm.pending_liquidation_syms.clear();
    core_sm.restore_snapshot(snap_rt).unwrap();
    assert!(core_sm.pending_liquidation_syms.contains(&1));

    core_sm
        .process_tick_record(
            &TickRecord {
                ts_ns: DAY_NS + 1_000_000_000,
                price_a: 100.0,
                price_b: 100.0,
                aux: 0.0,
                symbol_idx: 1,
                ..Default::default()
            },
            false,
        )
        .unwrap();
    assert!(core_sm.pending_liquidation_syms.is_empty());
    assert!(core_sm.ledger.cash < 0.0); // Still financed on symbol 0
    assert!(core_sm.current_equity() > 50_000.0);
    assert!(!core_sm.ledger.bankrupt, "Financed positive-equity account must NOT be falsely bankrupted");

    // 4) A-M1: PositionMode::Ticket preserves strict FIFO order after closing middle ticket,
    //    and position_id == 0 reduce_only spans multiple tickets without truncating!
    let mut cfg_tkt = EngineConfigRs::default();
    cfg_tkt.initial_capital = 100_000.0;
    cfg_tkt.currency = "USD".to_string();
    cfg_tkt.position_mode = PositionMode::Ticket;
    cfg_tkt.max_position = 10.0;
    let mut spec_tkt = make_spec("XAUUSD", MarketKind::Mt5Cfd, "USD");
    spec_tkt.contract_multiplier = 1.0;
    spec_tkt.min_qty = 1.0;
    spec_tkt.qty_step = 1.0;
    spec_tkt.price_tick = 0.01;
    spec_tkt.half_spread_abs = 0.0;
    spec_tkt.half_spread_bps = 0.0;
    spec_tkt.slippage_bps = 0.0;
    let mut core_tkt = SimulationCore::new(
        vec![spec_tkt],
        cfg_tkt,
        false,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks::default(),
        CancelFlag::new(),
    )
    .unwrap();
    core_tkt.event_ns = DAY_NS;
    let mut pids = Vec::new();
    for (k, px) in [(0, 100.0), (1, 110.0), (2, 120.0)] {
        core_tkt.event_ns = DAY_NS + (k as i64) * 1_000_000_000;
        let mut r = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 10.0);
        r.immediate_direct = true;
        r.stop_loss = px - 10.0; // Also tests A-L4 attached order resize archive sync!
        let o = core_tkt.submit_order_from_strategy(None, r).unwrap().unwrap();
        core_tkt
            .try_fill_order(None, o.order_id, -1, px, 2, false, false, true, None)
            .unwrap();
        pids.push(core_tkt.ledger.positions.last().unwrap().position_id);
    }
    // Close middle ticket (pids[1]) explicitly -> remaining tickets MUST keep FIFO order [pids[0], pids[2]]!
    let mut close_mid = OrderRequest::new(0, OrderSide::Sell, OrderType::Market, 10.0);
    close_mid.reduce_only = true;
    close_mid.position_id = pids[1];
    close_mid.immediate_direct = true;
    let o_mid = core_tkt.submit_order_from_strategy(None, close_mid).unwrap().unwrap();
    core_tkt
        .try_fill_order(None, o_mid.order_id, -1, 115.0, 2, false, false, true, None)
        .unwrap();
    let rem_pids: Vec<u64> = core_tkt.ledger.positions.iter().map(|p| p.position_id).collect();
    assert_eq!(rem_pids, vec![pids[0], pids[2]], "Ticket removal must preserve FIFO order");

    // Now submit reduce_only sell of 15 with position_id == 0 -> must close ALL 10 of pids[0] + 5 of pids[2]!
    let mut cross_close = OrderRequest::new(0, OrderSide::Sell, OrderType::Market, 15.0);
    cross_close.reduce_only = true;
    cross_close.position_id = 0;
    cross_close.immediate_direct = true;
    let o_cross = core_tkt.submit_order_from_strategy(None, cross_close).unwrap().unwrap();
    core_tkt
        .try_fill_order(None, o_cross.order_id, -1, 130.0, 2, false, false, true, None)
        .unwrap();
    assert_eq!(core_tkt.ledger.positions.len(), 1);
    assert_eq!(core_tkt.ledger.positions[0].position_id, pids[2]);
    assert!((core_tkt.ledger.positions[0].qty - 5.0).abs() < 1e-9);
    let o_cross_arc = core_tkt.venue.find_order_by_id(o_cross.order_id).unwrap();
    assert!((o_cross_arc.filled_qty - 15.0).abs() < 1e-9);
    assert_eq!(o_cross_arc.status, talyx_quant_engine::types::OrderStatus::Filled);
    // A-L4: Attached SL on pids[2] was resized from 10.0 to 5.0 AND synced in archive!
    let sl_pid2 = core_tkt.ledger.positions[0].sl_order_id;
    let sl_arc = core_tkt.venue.find_order_by_id(sl_pid2).unwrap();
    assert!((sl_arc.qty - 5.0).abs() < 1e-9, "Attached order resize must sync archive");

    // 5) A-M6: TrailingStop split adjusts trail_anchor & trail_offset; StreamingIndicatorEngine turnover_sma = close * volume
    let mut ts_req = OrderRequest::new(0, OrderSide::Sell, OrderType::TrailingStop, 5.0);
    ts_req.trail_offset = 10.0;
    ts_req.reduce_only = true;
    ts_req.position_id = pids[2];
    ts_req.immediate_direct = true;
    core_tkt.live_bids[0] = 100.0;
    core_tkt.live_asks[0] = 100.0;
    let o_ts = core_tkt.submit_order_from_strategy(None, ts_req).unwrap().unwrap();
    let ts_before = core_tkt.venue.find_open_order(o_ts.order_id).unwrap().clone();
    assert!((ts_before.trail_anchor - 100.0).abs() < 1e-9);
    assert!((ts_before.trail_offset - 10.0).abs() < 1e-9);
    core_tkt.venue.adjust_orders_for_corporate_action(
        0,
        2.0,
        |_| 10.0,
        &core_tkt.ledger.specs[0],
        |px| px / 2.0,
        false,
    );
    let ts_after = core_tkt.venue.find_open_order(o_ts.order_id).unwrap();
    assert!((ts_after.trail_anchor - 50.0).abs() < 1e-9);
    assert!((ts_after.trail_offset - 5.0).abs() < 1e-9);

    let mut stream_ind = talyx_quant_engine::streaming::StreamingIndicatorEngine::new(1);
    stream_ind
        .register("vol".to_string(), "volume_sma", 2, 12, 26, 9, 2.0)
        .unwrap();
    stream_ind
        .register("turn".to_string(), "turnover_sma", 2, 12, 26, 9, 2.0)
        .unwrap();
    stream_ind.update_bar(0, 10.0, 10.0, 10.0, 100.0);
    stream_ind.update_bar(0, 20.0, 20.0, 20.0, 200.0);
    assert!((stream_ind.value("vol", 0) - 150.0).abs() < 1e-9);
    assert!((stream_ind.value("turn", 0) - 2500.0).abs() < 1e-9);

    // 6) A-L5: FillRs records causal fx_rate from fx_cache
    core_tkt.apply_fx_event(0, 0.13, None, None);
    let mut r_fx = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 1.0);
    r_fx.immediate_direct = true;
    let o_fx = core_tkt.submit_order_from_strategy(None, r_fx).unwrap().unwrap();
    core_tkt
        .try_fill_order(None, o_fx.order_id, -1, 50.0, 2, false, false, true, None)
        .unwrap();
    assert!((core_tkt.fills.last().unwrap().fx_rate - 0.13).abs() < 1e-12);
}

#[test]
fn test_review_a_h8_m3_m5_tick_driver_invariants() {
    use std::sync::atomic::{AtomicBool, Ordering};
    use talyx_quant_engine::driver::{run_bar_range, run_tick_driver, StrategyHost, TickSource};
    use talyx_quant_engine::types::{EventMode, IntrabarMode, SessionBoundaryRs, TickAuxData};

    // 1) A-M5 (timer before tick quote update -> zero lookahead!) + A-H8 (exit_at_end in pure tick)
    struct TimerLookaheadHost<'a> {
        core_ref: &'a CoreCell,
        timer_seen_prices: Vec<(u32, i64, f64)>,
        bought: bool,
    }
    impl<'a> StrategyHost for TimerLookaheadHost<'a> {
        type Error = String;
        fn engine_error(msg: String) -> String { msg }
        fn on_bar_step(&mut self, _bar: usize) -> Result<(), String> { Ok(()) }
        fn on_tick(&mut self, rec: &TickRecord, _sym: &str) -> Result<(), String> {
            if !self.bought {
                self.bought = true;
                let mut core = self.core_ref.borrow_mut();
                let req = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 1.0);
                core.submit_order_from_strategy(None, req)?;
                core.schedule_timer(9, 60_000_000_000, rec.ts_ns + 60_000_000_000);
            }
            Ok(())
        }
        fn on_trade(&mut self, _rec: &TickRecord, _sym: &str) -> Result<(), String> { Ok(()) }
        fn on_timer(&mut self, tid: u32, fire_ns: i64) -> Result<(), String> {
            let core = self.core_ref.borrow();
            self.timer_seen_prices.push((tid, fire_ns, core.live_bids[0]));
            Ok(())
        }
        fn on_aggregated_bar(&mut self, _r: u16, _b: &talyx_quant_engine::streaming::AggregatedBar, _s: &str) -> Result<(), String> { Ok(()) }
        fn on_callback(&mut self, _cb: talyx_quant_engine::engine::CallbackDispatch) -> Result<(), String> { Ok(()) }
        fn take_has_pending_cmds(&self) -> bool { true }
    }

    let mut spec = make_spec("XAUUSD", MarketKind::Mt5Cfd, "USD");
    spec.contract_multiplier = 1.0;
    spec.min_qty = 1.0;
    spec.qty_step = 1.0;
    spec.half_spread_abs = 0.0;
    spec.half_spread_bps = 0.0;
    spec.slippage_bps = 0.0;
    let mut cfg = EngineConfigRs::default();
    cfg.initial_capital = 10_000.0;
    cfg.event_mode = EventMode::Quotes;
    cfg.exit_at_end = true;
    let mut hooks = StrategyHooks::default();
    hooks.on_tick = true;
    hooks.on_timer = true;

    let core_cell = CoreCell::new(
        SimulationCore::new(
            vec![spec.clone()],
            cfg,
            false,
            false,
            false,
            false,
            1i64 << 62,
            hooks,
            CancelFlag::new(),
        )
        .unwrap(),
    );
    let t0 = 1_735_689_600_000_000_000i64;
    let ticks = vec![
        TickRecord { ts_ns: t0, price_a: 100.0, price_b: 100.0, ..Default::default() },
        TickRecord { ts_ns: t0 + 30_000_000_000, price_a: 105.0, price_b: 105.0, ..Default::default() },
        // Tick at t0 + 60s jumps to 500.0; timer fires at t0 + 60s MUST see pre-tick 105.0, NOT 500.0!
        TickRecord { ts_ns: t0 + 60_000_000_000, price_a: 500.0, price_b: 500.0, ..Default::default() },
    ];
    let mut host = TimerLookaheadHost {
        core_ref: &core_cell,
        timer_seen_prices: Vec::new(),
        bought: false,
    };
    let out = run_tick_driver(&core_cell, TickSource::Slice(&ticks), &mut host, false, 60_000_000_000).unwrap();
    assert_eq!(host.timer_seen_prices.len(), 1);
    assert_eq!(host.timer_seen_prices[0], (9, t0 + 60_000_000_000, 105.0));
    // A-H8 exit_at_end: bought 1 @ 105.0, closed @ 500.0 -> equity = 10,395.0, zero open positions!
    let core_end = core_cell.borrow();
    assert!(!core_end.ledger.has_positions, "exit_at_end must close all positions in pure tick mode");
    assert!((out.final_equity - 10_395.0).abs() < 1e-6);
    assert_eq!(core_end.trades.len(), 1);
    assert!(core_end.trades[0].exit_time_ns.is_some());
    drop(core_end);

    // 2) A-M5: Warmup day roll advances prev_session_id so post-warmup swap only charges 1 day,
    //    AND multi-timezone SessionClose on same session_id overwrites with later market valuation!
    let mut cfd_swap = make_mt5_gold_spec();
    cfd_swap.cfd_swap_mode = 1; // points
    cfd_swap.cfd_swap_long = -10.0;
    cfd_swap.cfd_swap_rollover_3days = 3;
    let mut cfg_w = EngineConfigRs::default();
    cfg_w.initial_capital = 100_000.0;
    cfg_w.event_mode = EventMode::Quotes;
    let core_w = CoreCell::new(
        SimulationCore::new(
            vec![cfd_swap],
            cfg_w,
            false,
            false,
            false,
            false,
            1i64 << 62,
            StrategyHooks::default(),
            CancelFlag::new(),
        )
        .unwrap(),
    );
    core_w.borrow_mut().warmup_mode = true;
    let warm_ticks = vec![
        TickRecord { ts_ns: t0, price_a: 2000.0, price_b: 2000.0, ..Default::default() },
        TickRecord { ts_ns: t0 + 10 * DAY_NS, price_a: 2000.0, price_b: 2000.0, ..Default::default() },
    ];
    struct NullHost;
    impl StrategyHost for NullHost {
        type Error = String;
        fn engine_error(msg: String) -> String { msg }
        fn on_bar_step(&mut self, _b: usize) -> Result<(), String> { Ok(()) }
        fn on_tick(&mut self, _r: &TickRecord, _s: &str) -> Result<(), String> { Ok(()) }
        fn on_trade(&mut self, _r: &TickRecord, _s: &str) -> Result<(), String> { Ok(()) }
        fn on_timer(&mut self, _t: u32, _f: i64) -> Result<(), String> { Ok(()) }
        fn on_aggregated_bar(&mut self, _r: u16, _b: &talyx_quant_engine::streaming::AggregatedBar, _s: &str) -> Result<(), String> { Ok(()) }
        fn on_callback(&mut self, _cb: talyx_quant_engine::engine::CallbackDispatch) -> Result<(), String> { Ok(()) }
        fn take_has_pending_cmds(&self) -> bool { false }
    }
    let mut nh = NullHost;
    run_tick_driver(&core_w, TickSource::Slice(&warm_ticks), &mut nh, false, DAY_NS).unwrap();
    let expected_day_after_warm = ((t0 + 10 * DAY_NS).div_euclid(DAY_NS) + 719_163) as i32;
    assert_eq!(core_w.borrow().prev_session_id[0], expected_day_after_warm);

    // Multi-tz SessionClose overwrite on same session_id
    let mut s_tz0 = spec.clone();
    s_tz0.symbol = "JP".to_string();
    let mut s_tz1 = spec.clone();
    s_tz1.symbol = "US".to_string();
    let mut cfg_tz = EngineConfigRs::default();
    cfg_tz.initial_capital = 10_000.0;
    cfg_tz.event_mode = EventMode::Quotes;
    let mut core_tz = SimulationCore::new(
        vec![s_tz0, s_tz1],
        cfg_tz,
        false,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks::default(),
        CancelFlag::new(),
    )
    .unwrap();
    let mut aux = TickAuxData::empty(2);
    let sid = 739_252i32;
    aux.session_boundaries[0].push(SessionBoundaryRs {
        symbol_idx: 0,
        time_ns: t0 + 6 * 3_600_000_000_000,
        session_id: sid,
        is_open: false,
        interest_days: 1,
    });
    aux.session_boundaries[1].push(SessionBoundaryRs {
        symbol_idx: 1,
        time_ns: t0 + 21 * 3_600_000_000_000,
        session_id: sid,
        is_open: false,
        interest_days: 1,
    });
    core_tz.set_tick_aux(aux);
    // Open 1 unit of US @ 100 before JP close
    core_tz.event_ns = t0;
    let mut r_us = OrderRequest::new(1, OrderSide::Buy, OrderType::Market, 1.0);
    r_us.immediate_direct = true;
    let o_us = core_tz.submit_order_from_strategy(None, r_us).unwrap().unwrap();
    core_tz
        .try_fill_order(None, o_us.order_id, -1, 100.0, 2, false, false, true, None)
        .unwrap();
    let core_tz_cell = CoreCell::new(core_tz);
    let tz_ticks = vec![
        TickRecord { ts_ns: t0 + 5 * 3_600_000_000_000, price_a: 100.0, price_b: 100.0, ..Default::default() },
        // After JP closes at +6h, US rallies from 100 -> 250 before US closes at +21h!
        TickRecord { ts_ns: t0 + 20 * 3_600_000_000_000, price_a: 250.0, price_b: 250.0, symbol_idx: 1, ..Default::default() },
    ];
    let tz_out = run_tick_driver(&core_tz_cell, TickSource::Slice(&tz_ticks), &mut nh, false, DAY_NS).unwrap();
    assert_eq!(tz_out.daily_session_ids, vec![sid]);
    assert!(
        (tz_out.daily_equity_pts[0] - 10_150.0).abs() < 1e-6,
        "Later-closing market on same session_id must overwrite daily equity snapshot, got {}",
        tz_out.daily_equity_pts[0]
    );

    // 3) A-M5: Trade-tick volume cap blocks v <= 0 and accumulates across fills at same timestamp
    let mut spec_vc = make_spec("BTCUSDT", MarketKind::CryptoSpot, "USD");
    spec_vc.min_qty = 1.0;
    spec_vc.qty_step = 1.0;
    spec_vc.volume_cap_pct = Some(50.0); // max 50% of trade tick volume
    spec_vc.half_spread_bps = 0.0;
    spec_vc.slippage_bps = 0.0;
    let mut cfg_vc = EngineConfigRs::default();
    cfg_vc.initial_capital = 100_000.0;
    cfg_vc.event_mode = EventMode::Trades;
    let mut core_vc = SimulationCore::new(
        vec![spec_vc],
        cfg_vc,
        false,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks::default(),
        CancelFlag::new(),
    )
    .unwrap();
    let mut r0 = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 10.0);
    r0.immediate_direct = true;
    core_vc.submit_order_from_strategy(None, r0).unwrap();
    // Trade tick with volume == 0.0 MUST NOT fill!
    core_vc
        .process_tick_record(
            &TickRecord { ts_ns: t0, price_a: 100.0, price_b: 0.0, aux: 1.0, kind: 1, ..Default::default() },
            false,
        )
        .unwrap();
    assert_eq!(core_vc.ledger.net_qty_for_symbol(0), 0.0, "Zero-volume trade tick must block volume-capped fill");

    // Two orders of 10 each at same timestamp with trade vol = 20 (50% cap = 10 total):
    // First order fills 10, second order MUST be blocked (not another 10)!
    let mut r1 = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 10.0);
    r1.immediate_direct = true;
    let mut r2 = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 10.0);
    r2.immediate_direct = true;
    core_vc.submit_order_from_strategy(None, r1).unwrap();
    core_vc.submit_order_from_strategy(None, r2).unwrap();
    core_vc
        .process_tick_record(
            &TickRecord { ts_ns: t0 + 1_000, price_a: 100.0, price_b: 20.0, aux: 1.0, kind: 1, ..Default::default() },
            false,
        )
        .unwrap();
    assert!(
        (core_vc.ledger.net_qty_for_symbol(0) - 10.0).abs() < 1e-9,
        "Cumulative trade-tick volume cap at same ts must cap total fills at 10, got {}",
        core_vc.ledger.net_qty_for_symbol(0)
    );

    // 4) A-M3: intrabar="tick" preserves nextClose queue semantics and expires bar IOC orders at close
    let tmp_mmap = std::env::temp_dir().join(format!("talyx_a_m3_intrabar_{}.mmap", std::process::id()));
    let ib_ticks = vec![
        TickRecord { ts_ns: t0 + 1000, price_a: 100.0, price_b: 100.0, ..Default::default() },
        TickRecord { ts_ns: t0 + DAY_NS + 1000, price_a: 101.0, price_b: 101.0, ..Default::default() },
    ];
    talyx_quant_engine::event_clock::build_tick_mmap_from_records(&ib_ticks, &tmp_mmap, 0, 1).unwrap();
    let bar_data = Arc::new(BarMatrixData {
        n_bars: 2,
        n_syms: 1,
        specs: vec![spec.clone()],
        open_times_ns: vec![t0, t0 + DAY_NS],
        close_times_ns: vec![t0 + DAY_NS, t0 + 2 * DAY_NS],
        known_times_ns: vec![t0 + DAY_NS, t0 + 2 * DAY_NS],
        session_ids: vec![739_252, 739_253],
        daily_day_ids: vec![739_252, 739_253],
        session_ends: vec![true, true],
        sym_session_ends: vec![true, true],
        raw_open: vec![100.0, 101.0],
        raw_high: vec![110.0, 120.0],
        raw_low: vec![95.0, 99.0],
        raw_close: vec![102.0, 115.0],
        raw_volume: vec![1000.0, 1000.0],
        valid: vec![true, true],
        all_valid: true,
        is_multi_calendar: false,
        mark_open: None, mark_high: None, mark_low: None, mark_close: None,
        index_open: None, index_high: None, index_low: None, index_close: None,
        lower_limit: None, upper_limit: None, impact_vol: None, impact_adv: None,
        bar_open_times_ns: None, bar_close_times_ns: None,
        fx_rates: None, tax_fx_rates: None, margin_fx_rates: None, membership: None,
        corporate_actions: vec![vec![]], funding_events: vec![vec![]],
        interest_days: HashMap::new(), magnifier_bars: vec![vec![]],
    });
    let mut cfg_ib = EngineConfigRs::default();
    cfg_ib.initial_capital = 10_000.0;
    cfg_ib.event_mode = EventMode::Bars;
    cfg_ib.intrabar_mode = IntrabarMode::Tick;
    cfg_ib.fill_on_close = true;
    let mut hooks_ib = StrategyHooks::default();
    hooks_ib.on_bar = true;
    let core_ib = CoreCell::new(
        SimulationCore::new(
            vec![spec],
            cfg_ib,
            false, false, false, false, 1i64 << 62,
            hooks_ib,
            CancelFlag::new(),
        )
        .unwrap(),
    );
    struct IntrabarBarHost<'a> {
        core_ref: &'a CoreCell,
        pending: AtomicBool,
        ioc_id: u64,
        mkt_id: u64,
    }
    impl<'a> StrategyHost for IntrabarBarHost<'a> {
        type Error = String;
        fn engine_error(msg: String) -> String { msg }
        fn on_bar_step(&mut self, bar: usize) -> Result<(), String> {
            if bar == 0 {
                let mut core = self.core_ref.borrow_mut();
                // 1) nextClose market order -> must fill at bar 1 close (115.0), NOT bar 1 tick (101.0)!
                let mut mkt = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 1.0);
                mkt.fill_on_close = true;
                self.mkt_id = core.submit_order_from_strategy(None, mkt)?.unwrap().order_id;
                // 2) Unreachable IOC limit buy @ 50.0 -> must expire at bar 1 close!
                let mut ioc = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 1.0);
                ioc.limit_price = 50.0;
                ioc.tif = talyx_quant_engine::types::TimeInForce::Ioc;
                self.ioc_id = core.submit_order_from_strategy(None, ioc)?.unwrap().order_id;
                self.pending.store(true, Ordering::Relaxed);
            }
            Ok(())
        }
        fn on_tick(&mut self, _r: &TickRecord, _s: &str) -> Result<(), String> { Ok(()) }
        fn on_trade(&mut self, _r: &TickRecord, _s: &str) -> Result<(), String> { Ok(()) }
        fn on_timer(&mut self, _t: u32, _f: i64) -> Result<(), String> { Ok(()) }
        fn on_aggregated_bar(&mut self, _r: u16, _b: &talyx_quant_engine::streaming::AggregatedBar, _s: &str) -> Result<(), String> { Ok(()) }
        fn on_callback(&mut self, _cb: talyx_quant_engine::engine::CallbackDispatch) -> Result<(), String> { Ok(()) }
        fn take_has_pending_cmds(&self) -> bool {
            self.pending.swap(false, Ordering::Relaxed)
        }
    }
    let mut ib_host = IntrabarBarHost {
        core_ref: &core_ib,
        pending: AtomicBool::new(false),
        ioc_id: 0,
        mkt_id: 0,
    };
    run_bar_range(
        &core_ib,
        &bar_data,
        &mut ib_host,
        0,
        2,
        -1,
        Some(tmp_mmap.to_string_lossy().into_owned()),
        None,
        false,
    )
    .unwrap();
    let _ = std::fs::remove_file(&tmp_mmap);
    let c_ib = core_ib.borrow();
    let mkt_ord = c_ib.venue.find_order_by_id(ib_host.mkt_id).unwrap();
    assert_eq!(mkt_ord.status, talyx_quant_engine::types::OrderStatus::Filled);
    assert!(
        (mkt_ord.avg_fill_price - 115.0).abs() < 1e-6,
        "intrabar='tick' nextClose market order must fill at bar close 115.0, got {}",
        mkt_ord.avg_fill_price
    );
    let ioc_ord = c_ib.venue.find_order_by_id(ib_host.ioc_id).unwrap();
    assert_eq!(ioc_ord.status, talyx_quant_engine::types::OrderStatus::Expired);
    assert_eq!(ioc_ord.reason, "ioc_expired");
}

#[test]
fn test_remediation_q01_q04_q06_rust_core() {
    use talyx_quant_engine::bar_data::SubBarRs;
    use talyx_quant_engine::ledger::QuoteVal;

    // 1) Q-01: Windowed AuxEventScheduler skips pre-window funding/CA/session_close while applying causal FX!
    let mut perp = make_spec("BTCUSDT", MarketKind::CryptoPerp, "USDT");
    perp.qty_step = 0.1;
    perp.min_qty = 0.1;
    let mut cfg = EngineConfigRs::default();
    cfg.initial_capital = 100_000.0;
    cfg.currency = "USD".to_string();
    let mut core = SimulationCore::new(
        vec![perp.clone()],
        cfg,
        true,
        false,
        true,
        false,
        1_000,
        StrategyHooks::default(),
        CancelFlag::new(),
    )
    .unwrap();
    let mut aux = TickAuxData::empty(1);
    aux.fx_events[0].push(FxEventRs {
        symbol_idx: 0,
        time_ns: 1_000,
        fx_rate: 1.25,
        tax_fx_rate: None,
        margin_fx_rate: None,
    });
    // Historical funding BEFORE window start (must NOT charge!)
    aux.funding_events[0].push(FundingEventRs {
        symbol_idx: 0,
        time_ns: 5_000,
        rate: 0.01,
        mark_price: 50_000.0,
    });
    // In-window funding (MUST charge exactly once using fx_rate=1.25!)
    aux.funding_events[0].push(FundingEventRs {
        symbol_idx: 0,
        time_ns: 15_000,
        rate: 0.001,
        mark_price: 50_000.0,
    });
    // Historical SessionClose BEFORE window start (must NOT emit flat daily point!)
    aux.session_boundaries[0].push(SessionBoundaryRs {
        symbol_idx: 0,
        time_ns: 4_000,
        session_id: 739_000,
        is_open: false,
        interest_days: 1,
    });
    core.set_tick_aux(aux);
    // Carried 1.0 BTC long into window [10_000, 20_000)
    core.ledger.positions[0].qty = 1.0;
    core.ledger.positions[0].avg_entry_price = 50_000.0;
    core.ledger.positions[0].last_valid_price = 50_000.0;
    core.ledger.recompute_active();
    let cell = CoreCell::new(core);
    let ticks = vec![
        TickRecord { ts_ns: 12_000, price_a: 50_000.0, price_b: 50_000.0, ..Default::default() },
        TickRecord { ts_ns: 18_000, price_a: 50_000.0, price_b: 50_000.0, ..Default::default() },
    ];
    let mut host = RustFnHost {
        core: &cell,
        on_bar_fn: |_: &CoreCell, _: usize| Ok(()),
        on_tick_fn: |_: &CoreCell, _: &TickRecord, _: &str| Ok(()),
        callbacks: Vec::new(),
        timers: Vec::new(),
    };
    let out = run_tick_driver_windowed(
        &cell,
        TickSource::Slice(&ticks),
        &mut host,
        false,
        300_000_000_000,
        Some(10_000),
        Some(20_000),
    )
    .unwrap();
    // Only the 15_000 funding (1.0 * 50_000 * 0.001 * 1.25 = 62.5) charged!
    assert!((cell.borrow().ledger.total_funding - 62.5).abs() < 1e-9);
    assert!((out.final_equity - 99_937.5).abs() < 1e-9);
    assert!(!out.daily_session_ids.contains(&739_000));

    // 2) Q-06.1: Crossing limit pays taker fee + slippage; passive limit honors limit_through_ticks & pays maker fee
    let mut fee_spec = make_spec("BTCUSDT", MarketKind::CryptoPerp, "USDT");
    fee_spec.qty_step = 0.1;
    fee_spec.min_qty = 0.1;
    fee_spec.price_tick = 0.5;
    fee_spec.maker_fee = 0.0002;
    fee_spec.taker_fee = 0.0010;
    fee_spec.slippage_bps = 10.0; // 0.1%
    fee_spec.limit_through_ticks = 2; // 1.0 price buffer for passive resting limits
    let mut cfg_l = EngineConfigRs::default();
    cfg_l.initial_capital = 100_000.0;
    cfg_l.currency = "USDT".to_string();
    let mut core_l = SimulationCore::new(
        vec![fee_spec],
        cfg_l,
        false,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks::default(),
        CancelFlag::new(),
    )
    .unwrap();
    core_l
        .process_tick_record(
            &TickRecord { ts_ns: 1_000, price_a: 100.0, price_b: 100.5, ..Default::default() },
            false,
        )
        .unwrap();
    // Aggressive Buy Limit @ 102.0 (>= ask 100.5) -> crosses immediately as TAKER (pays taker fee + 10bps slippage!)
    let mut r_aggr = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 1.0);
    r_aggr.limit_price = 102.0;
    core_l.submit_order_from_strategy(None, r_aggr).unwrap();
    // Passive Buy Limit @ 99.0 (< ask 100.5) -> rests on book, needs ask <= 99.0 - 2*0.5 = 98.0!
    let mut r_pass = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 1.0);
    r_pass.limit_price = 99.0;
    core_l.submit_order_from_strategy(None, r_pass).unwrap();
    core_l.drain_strategy_commands(false).unwrap();
    // Tick at ask=98.5: aggressive fills as taker (~98.5 * 1.001 = 98.5985), passive does NOT fill yet (98.5 > 98.0)!
    core_l
        .process_tick_record(
            &TickRecord { ts_ns: 2_000, price_a: 98.0, price_b: 98.5, ..Default::default() },
            false,
        )
        .unwrap();
    assert_eq!(core_l.fills.len(), 1);
    assert!(core_l.fills[0].price > 98.5); // Slippage applied on aggressive taker limit!
    assert!((core_l.fills[0].fee - core_l.fills[0].price * 0.0010).abs() < 1e-9); // Taker fee!
    // Tick at ask=98.0: passive resting limit hits eff_limit=98.0 and fills at resting limit_price=99.0 as MAKER!
    core_l
        .process_tick_record(
            &TickRecord { ts_ns: 3_000, price_a: 97.5, price_b: 98.0, ..Default::default() },
            false,
        )
        .unwrap();
    assert_eq!(core_l.fills.len(), 2);
    assert!((core_l.fills[1].price - 99.0).abs() < 1e-9);
    assert!((core_l.fills[1].fee - 99.0 * 0.0002).abs() < 1e-9); // Maker fee!

    // 3) Q-06.2: Magnifier sub-bar partial fill continues across sub-bars + Mark stop ignores last wick
    let mut mag_spec = make_spec("BTCUSDT", MarketKind::CryptoPerp, "USDT");
    mag_spec.qty_step = 1.0;
    mag_spec.min_qty = 1.0;
    mag_spec.volume_cap_pct = Some(50.0);
    let mut cfg_m = EngineConfigRs::default();
    cfg_m.initial_capital = 100_000.0;
    cfg_m.currency = "USDT".to_string();
    cfg_m.intrabar_mode = talyx_quant_engine::types::IntrabarMode::Magnifier;
    let mut core_m = SimulationCore::new(
        vec![mag_spec.clone()],
        cfg_m,
        false,
        false,
        false,
        true,
        1i64 << 62,
        StrategyHooks::default(),
        CancelFlag::new(),
    )
    .unwrap();
    let mag_data = BarMatrixData {
        n_bars: 1,
        n_syms: 1,
        specs: vec![mag_spec],
        open_times_ns: vec![0],
        close_times_ns: vec![3_600_000_000_000],
        known_times_ns: vec![3_600_000_000_000],
        session_ids: vec![739_000],
        daily_day_ids: vec![739_000],
        session_ends: vec![true],
        sym_session_ends: vec![true],
        raw_open: vec![100.0],
        raw_high: vec![105.0],
        raw_low: vec![90.0],
        raw_close: vec![100.0],
        raw_volume: vec![20.0],
        valid: vec![true],
        all_valid: true,
        mark_open: Some(vec![100.0]),
        mark_high: Some(vec![102.0]),
        mark_low: Some(vec![98.0]), // Mark never drops below 98 despite raw wick to 90!
        mark_close: Some(vec![100.0]),
        index_open: None,
        index_high: None,
        index_low: None,
        index_close: None,
        lower_limit: None,
        upper_limit: None,
        impact_vol: None,
        impact_adv: None,
        bar_open_times_ns: None,
        bar_close_times_ns: None,
        fx_rates: None,
        tax_fx_rates: None,
        margin_fx_rates: None,
        membership: None,
        is_multi_calendar: false,
        interest_days: HashMap::new(),
        corporate_actions: vec![vec![]],
        funding_events: vec![vec![]],
        magnifier_bars: vec![vec![
            SubBarRs { open_time_ns: 0, close_time_ns: 1_800_000_000_000, open: 100.0, high: 101.0, low: 90.0, close: 99.0, volume: 8.0, mark_open: 100.0, mark_high: 101.0, mark_low: 98.0, mark_close: 99.5, ..SubBarRs::default() },
            SubBarRs { open_time_ns: 1_800_000_000_000, close_time_ns: 3_600_000_000_000, open: 99.0, high: 105.0, low: 95.0, close: 100.0, volume: 12.0, mark_open: 99.5, mark_high: 102.0, mark_low: 98.0, mark_close: 100.0, ..SubBarRs::default() },
        ]],
    };
    // Limit Buy 10 @ 98: sub-bar 0 vol=8 -> 50% cap = 4; sub-bar 1 vol=12 -> 50% cap = 6 => total 10 filled inside ONE parent bar!
    let mut r_lim = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 10.0);
    r_lim.limit_price = 98.0;
    r_lim.immediate_direct = true;
    core_m.submit_order_from_strategy(Some(&mag_data), r_lim).unwrap();
    // Mark Stop Sell @ 95 must NOT trigger on raw wick to 90 because mark_low = 98!
    let mut r_sl = OrderRequest::new(0, OrderSide::Sell, OrderType::StopMarket, 10.0);
    r_sl.trigger_price = 95.0;
    r_sl.trigger_basis = TriggerBasis::Mark;
    r_sl.reduce_only = true;
    r_sl.immediate_direct = true;
    core_m.submit_order_from_strategy(Some(&mag_data), r_sl).unwrap();
    core_m.phase2_intraday(&mag_data, 0).unwrap();
    assert!((core_m.ledger.net_qty_for_symbol(0) - 10.0).abs() < 1e-9);
    assert_eq!(core_m.fills.len(), 2); // Filled 4 on sub-bar 0, 6 on sub-bar 1; SL never triggered!

    // 4) Q-06.5: MT5 cfd_margin_hedged contract-size formula (cfd_margin_initial == 0) & absolute formula (cfd_margin_initial > 0)
    let gold = make_mt5_gold_spec(); // contract_multiplier=100, cfd_margin_rate=0.05, cfd_margin_hedged=50, cfd_margin_initial=0
    let mut cfg_g = EngineConfigRs::default();
    cfg_g.initial_capital = 100_000.0;
    cfg_g.currency = "USD".to_string();
    cfg_g.position_mode = PositionMode::Ticket;
    let mut core_g = SimulationCore::new(
        vec![gold],
        cfg_g,
        false,
        false,
        false,
        false,
        1i64 << 62,
        StrategyHooks::default(),
        CancelFlag::new(),
    )
    .unwrap();
    core_g.ledger.positions.push(talyx_quant_engine::types::PositionRs::new(1, 0, "XAUUSD".to_string(), PositionSide::Long));
    core_g.ledger.positions[0].qty = 1.0;
    core_g.ledger.positions[0].last_valid_price = 2000.0;
    core_g.ledger.positions.push(talyx_quant_engine::types::PositionRs::new(2, 0, "XAUUSD".to_string(), PositionSide::Short));
    core_g.ledger.positions[1].qty = -1.0;
    core_g.ledger.positions[1].last_valid_price = 2000.0;
    core_g.ledger.recompute_active();
    let im = core_g.ledger.initial_margin_at(&[QuoteVal::from_single(2000.0)], &[1.0], &[1.0]);
    let mm = core_g.ledger.maintenance_margin_at(&[QuoteVal::from_single(2000.0)], &[1.0], &[1.0]);
    // 1 hedged lot * 50 oz * $2000 * 0.05 = $5,000 initial margin (50% of 1 unhedged lot $10,000!)
    assert!((im - 5_000.0).abs() < 1e-9, "Expected $5,000 hedged IM, got {im}");
    // 1 hedged lot * 50 oz * $2000 * 0.025 = $2,500 maintenance margin
    assert!((mm - 2_500.0).abs() < 1e-9, "Expected $2,500 hedged MM, got {mm}");

    // 5) Q-06.8: O(1) StreamingIndicatorEngine exact numerical match vs naive on large prices + long window
    let mut ind = StreamingIndicatorEngine::new(1);
    for (name, kind) in [
        ("sma", "sma"),
        ("atr", "atr"),
        ("dh", "donchian_high"),
        ("dl", "donchian_low"),
        ("bbu", "bb_upper"),
        ("bbl", "bb_lower"),
        ("zs", "zscore"),
    ] {
        ind.register(name.to_string(), kind, 50, 12, 26, 9, 2.0).unwrap();
    }
    let mut closes = Vec::new();
    let mut highs = Vec::new();
    let mut lows = Vec::new();
    for k in 0..5000usize {
        let base = 100_000.0 + ((k as f64) * 0.13).sin() * 50.0 + ((k % 17) as f64) * 0.37;
        let h = base + 3.0;
        let l = base - 2.5;
        closes.push(base);
        highs.push(h);
        lows.push(l);
        ind.update_bar(0, h, l, base, 10.0);
    }
    let tail_c = &closes[4950..];
    let tail_h = &highs[4950..];
    let tail_l = &lows[4950..];
    let mu = tail_c.iter().sum::<f64>() / 50.0;
    let var = tail_c.iter().map(|x| (x - mu) * (x - mu)).sum::<f64>() / 50.0;
    let std = var.sqrt();
    let dh = tail_h.iter().copied().fold(f64::NEG_INFINITY, f64::max);
    let dl = tail_l.iter().copied().fold(f64::INFINITY, f64::min);
    assert!((ind.value("sma", 0) - mu).abs() < 1e-9);
    assert!((ind.value("bbu", 0) - (mu + 2.0 * std)).abs() < 1e-8);
    assert!((ind.value("bbl", 0) - (mu - 2.0 * std)).abs() < 1e-8);
    assert!((ind.value("zs", 0) - ((tail_c[49] - mu) / std)).abs() < 1e-8);
    assert!((ind.value("dh", 0) - dh).abs() < 1e-12);
    assert!((ind.value("dl", 0) - dl).abs() < 1e-12);

    // 6) Streaming Bollinger & ZScore large-drift flat plateau and tiny oscillation after huge anchor shift
    let mut drift_ind = StreamingIndicatorEngine::new(1);
    drift_ind.register("bbu".to_string(), "bb_upper", 20, 12, 26, 9, 2.0).unwrap();
    drift_ind.register("bbl".to_string(), "bb_lower", 20, 12, 26, 9, 2.0).unwrap();
    drift_ind.register("zs".to_string(), "zscore", 20, 12, 26, 9, 2.0).unwrap();
    // Anchor initialized at 1_000.0, then jump to 100_000.0 and hold flat for 25 bars (< STREAM_RESYNC_STRIDE)
    drift_ind.update_price(0, 1_000.0, 1.0);
    for _ in 0..25 {
        drift_ind.update_price(0, 100_000.0, 1.0);
    }
    assert!((drift_ind.value("bbu", 0) - 100_000.0).abs() < 1e-12);
    assert!((drift_ind.value("bbl", 0) - 100_000.0).abs() < 1e-12);
    assert!(drift_ind.value("zs", 0).is_nan());
    // Now tiny +-0.01 oscillation around 100_000.0 after re-anchoring must match naive variance cleanly
    let mut tiny_win = Vec::new();
    for k in 0..40usize {
        let px = 100_000.0 + if k % 2 == 0 { 0.01 } else { -0.01 };
        tiny_win.push(px);
        drift_ind.update_price(0, px, 1.0);
    }
    let t_mu = tiny_win[20..].iter().sum::<f64>() / 20.0;
    let t_std = (tiny_win[20..].iter().map(|x| (x - t_mu).powi(2)).sum::<f64>() / 20.0).sqrt();
    assert!((drift_ind.value("bbu", 0) - (t_mu + 2.0 * t_std)).abs() < 1e-10);
    assert!((drift_ind.value("zs", 0) - ((tiny_win[39] - t_mu) / t_std)).abs() < 1e-10);
}

// ── Round 2 Stage 1 Core Regression Tests (Q2-01, Q2-04, Q2-05, Q2-06, Q2-08..Q2-11, Q2-14, Q2-15) ──

#[test]
fn test_q2_01_safe_rounding_idempotency_dust_and_mt5_spread() {
    use talyx_quant_engine::rules::{commission_and_tax_with_fx, round_qty};

    // 1. round_qty 100% idempotency across ALL 1..=100,000 steps at step=0.001 (incl. 32.0, 32.615, 32.648)
    let mut crypto = make_spec("ETHUSDT", MarketKind::CryptoPerp, "USDT");
    crypto.min_qty = 0.001;
    crypto.qty_step = 0.001;
    for k in 1u64..=100_000 {
        let exact = (k as f64) / 1000.0;
        let mul_val = (k as f64) * 0.001;
        let (q1, r1) = round_qty(&crypto, mul_val, false, 0.0, OrderSide::Buy);
        assert!(r1.is_none(), "Unexpected reject at k={k}: {r1:?}");
        assert_eq!(q1, exact, "Step mismatch at k={k}: got {q1}, expected {exact}");
        let (q2, r2) = round_qty(&crypto, q1, false, 0.0, OrderSide::Buy);
        assert!(r2.is_none());
        assert_eq!(q1, q2, "Non-idempotent round_qty at k={k}: {q1} -> {q2}");
    }
    for special in [32.0, 32.615, 32.648] {
        let (q1, _) = round_qty(&crypto, special, false, 0.0, OrderSide::Buy);
        let (q2, _) = round_qty(&crypto, q1, false, 0.0, OrderSide::Sell);
        assert_eq!(q1, special);
        assert_eq!(q2, special);
    }

    // 2. round_to_tick exact & idempotent at BTC $100,000 with tick=0.01
    for k in 0u64..5_000 {
        let px = 100_000.0 + (k as f64) / 100.0;
        for mode in [TickRoundMode::Floor, TickRoundMode::Ceil, TickRoundMode::Nearest] {
            let r1 = round_to_tick(px, 0.01, mode);
            let r2 = round_to_tick(r1, 0.01, mode);
            assert!(
                (r1 - px).abs() < 1e-12,
                "round_to_tick drift at {px} ({mode:?}): got {r1}"
            );
            assert_eq!(r1, r2, "Non-idempotent round_to_tick at {px} ({mode:?})");
        }
    }
    assert_eq!(round_to_tick(100_000.001, 0.01, TickRoundMode::Ceil), 100_000.01);
    assert_eq!(round_to_tick(100_000.001, 0.01, TickRoundMode::Floor), 100_000.0);

    // 3. Sub-1e-10 valid quantities MUST NOT be zeroed or snapped to integers!
    let mut tiny = make_spec("SHIB", MarketKind::CryptoSpot, "USDT");
    tiny.min_qty = 1e-11;
    tiny.qty_step = 1e-11;
    let (qt, rt) = round_qty(&tiny, 1e-11, false, 0.0, OrderSide::Buy);
    assert!(rt.is_none());
    assert!((qt - 1e-11).abs() < 1e-22, "Sub-1e-10 qty was zeroed: {qt}");
    let (qt2, rt2) = round_qty(&tiny, 1.0 + 5e-11, false, 0.0, OrderSide::Buy);
    assert!(rt2.is_none());
    assert!(
        (qt2 - (1.0 + 5e-11)).abs() < 1e-15,
        "1.0 + 5e-11 was falsely snapped to integer: {qt2}"
    );

    // 4. MT5 volume_max snaps onto min_q + k * qty_step grid (0.05 + 31*0.03 = 0.98, NOT 0.99!)
    let mut mt5 = make_mt5_gold_spec();
    mt5.min_qty = 0.05;
    mt5.qty_step = 0.03;
    mt5.volume_max = 1.0;
    let (qmax, rmax) = round_qty(&mt5, 5.0, false, 0.0, OrderSide::Buy);
    assert!(rmax.is_none());
    assert_eq!(qmax, 0.98, "MT5 volume_max must snap onto min_q + k*step grid (0.98), got {qmax}");
    assert_eq!(round_qty(&mt5, qmax, false, 0.0, OrderSide::Buy).0, 0.98);

    // 5. Full-close dust exemption across ALL 7 markets
    for market in [
        MarketKind::Cn,
        MarketKind::Us,
        MarketKind::Hk,
        MarketKind::CryptoSpot,
        MarketKind::CryptoPerp,
        MarketKind::Fx,
        MarketKind::Mt5Cfd,
    ] {
        let mut sp = make_spec("TEST", market, "USD");
        sp.min_qty = 10.0;
        sp.qty_step = 10.0;
        sp.odd_lot_sell_all = matches!(market, MarketKind::Cn | MarketKind::Hk);
        // Closing exact residual dust 3.5 (< min_qty 10) MUST succeed for both full_close=true and false!
        assert_eq!(round_qty(&sp, 3.5, true, 3.5, OrderSide::Sell), (3.5, None));
        assert_eq!(round_qty(&sp, 3.5, false, 3.5, OrderSide::Sell), (3.5, None));
        assert_eq!(round_qty(&sp, 3.5, true, -3.5, OrderSide::Buy), (3.5, None));
        // Opening or partial reduce below min_lot MUST still reject!
        assert_eq!(
            round_qty(&sp, 3.5, false, 0.0, OrderSide::Buy),
            (0.0, Some("below_min_lot"))
        );
        assert_eq!(
            round_qty(&sp, 3.5, false, 20.0, OrderSide::Sell),
            (0.0, Some("below_min_lot"))
        );
    }

    // 6. MT5 explicit half_spread_abs = 0.0 MUST NOT fall through to cfd_spread_points (Q2-15)
    let mut cfd0 = make_mt5_gold_spec();
    cfd0.half_spread_abs = 0.0;
    cfd0.cfd_spread_points = 40.0;
    cfd0.cfd_point = 0.01;
    cfd0.cfd_chart_mode = "bid".to_string();
    let (ep0, sp0, _) = execution_price(&cfd0, OrderSide::Buy, 2000.0, 1.0, 0.0, 0.0, false, 1.0, false);
    assert_eq!(ep0, 2000.0);
    assert_eq!(sp0, 0.0);
    // Unset sentinel (NaN) falls back to cfd_spread_points
    cfd0.half_spread_abs = f64::NAN;
    let (ep_fb, sp_fb, _) = execution_price(&cfd0, OrderSide::Buy, 2000.0, 1.0, 0.0, 0.0, false, 1.0, false);
    assert!((ep_fb - 2000.40).abs() < 1e-12);
    assert!((sp_fb - 40.0).abs() < 1e-12);

    // 7. Stamp duty ceil without fixed 1e-12 drift at large notional
    let mut hk = make_spec("0700.HK", MarketKind::Hk, "HKD");
    hk.stamp_duty_enabled = true;
    hk.tax_rounding = Some(1.0);
    hk.tax_schedule = vec![TaxScheduleRow {
        start_ord: ordinal_from_iso("2023-11-17").unwrap(),
        end_ord: None,
        buy_rate: 0.001,
        sell_rate: 0.001,
        has_rounding: true,
        rounding_unit: Some(1.0),
    }];
    let d_ord = ordinal_from_iso("2024-06-01").unwrap();
    let (_, tax_exact) = commission_and_tax_with_fx(&hk, OrderSide::Buy, 1_000_000.0, 100.0, d_ord, false, 1.0, 1.0, 1.0);
    assert_eq!(tax_exact, 100_000.0);
}

#[test]
fn test_q2_04_trailing_stop_no_intrabar_lookahead() {
    let make_single_bar = |spec: &InstrumentSpecRs, o: f64, l: f64, h: f64, c: f64| BarMatrixData {
        n_bars: 1,
        n_syms: 1,
        specs: vec![spec.clone()],
        open_times_ns: vec![DAY_NS],
        close_times_ns: vec![2 * DAY_NS],
        known_times_ns: vec![2 * DAY_NS],
        session_ids: vec![739_000],
        daily_day_ids: vec![739_000],
        session_ends: vec![true],
        sym_session_ends: vec![true],
        raw_open: vec![o],
        raw_high: vec![h],
        raw_low: vec![l],
        raw_close: vec![c],
        raw_volume: vec![10_000.0],
        valid: vec![true],
        all_valid: true,
        is_multi_calendar: false,
        mark_open: None, mark_high: None, mark_low: None, mark_close: None,
        index_open: None, index_high: None, index_low: None, index_close: None,
        lower_limit: None, upper_limit: None, impact_vol: None, impact_adv: None,
        bar_open_times_ns: None, bar_close_times_ns: None,
        fx_rates: None, tax_fx_rates: None, margin_fx_rates: None, membership: None,
        corporate_actions: vec![vec![]], funding_events: vec![vec![]],
        interest_days: HashMap::new(), magnifier_bars: vec![vec![]],
    };

    let mut spec = make_spec("AAPL", MarketKind::Us, "USD");
    spec.min_qty = 1.0;
    spec.qty_step = 1.0;

    // Case 1: Long 1 @ 100, Sell TrailingStop offset=5.0, Bar O=100, L=96, H=110, C=104
    // Path: 100 -> 96 (no hit vs 95) -> 110 (favorable, ratchets trigger to 105 AFTER leg) -> 104 (hits at 105.0!)
    let mut cfg = EngineConfigRs::default();
    cfg.initial_capital = 10_000.0;
    let mut core1 = SimulationCore::new(
        vec![spec.clone()], cfg.clone(), false, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    core1.ledger.positions[0].qty = 1.0;
    core1.ledger.positions[0].avg_entry_price = 100.0;
    core1.ledger.positions[0].cost_basis = 100.0;
    core1.ledger.positions[0].last_valid_price = 100.0;
    core1.ledger.recompute_active();
    core1.event_ns = DAY_NS;
    let mut r_ts = OrderRequest::new(0, OrderSide::Sell, OrderType::TrailingStop, 1.0);
    r_ts.trail_offset = 5.0;
    r_ts.reduce_only = true;
    r_ts.allow_same_bar_phase2 = true;
    r_ts.immediate_direct = true;
    let data1 = make_single_bar(&spec, 100.0, 96.0, 110.0, 104.0);
    core1.submit_order_from_strategy(Some(&data1), r_ts).unwrap();
    core1.phase1_open(&data1, 0).unwrap();
    core1.phase2_intraday(&data1, 0).unwrap();
    assert_eq!(core1.fills.len(), 1, "TrailingStop must trigger on pullback 110 -> 104");
    assert!(
        (core1.fills[0].price - 105.0).abs() < 1e-9,
        "Expected fill at 105.0 (NOT lookahead 96.0!), got {}",
        core1.fills[0].price
    );

    // Case 2: Long 1 @ 100, Sell TrailingStop offset=5.0, Bar O=100, L=96, H=112, C=112 (zero pullback!)
    // MUST NOT trigger; anchor ratchets to 112.0, trigger to 107.0!
    let mut core2 = SimulationCore::new(
        vec![spec.clone()], cfg.clone(), false, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    core2.ledger.positions[0].qty = 1.0;
    core2.ledger.positions[0].avg_entry_price = 100.0;
    core2.ledger.positions[0].cost_basis = 100.0;
    core2.ledger.positions[0].last_valid_price = 100.0;
    core2.ledger.recompute_active();
    core2.event_ns = DAY_NS;
    let mut r_ts2 = OrderRequest::new(0, OrderSide::Sell, OrderType::TrailingStop, 1.0);
    r_ts2.trail_offset = 5.0;
    r_ts2.reduce_only = true;
    r_ts2.allow_same_bar_phase2 = true;
    r_ts2.immediate_direct = true;
    let data2 = make_single_bar(&spec, 100.0, 96.0, 112.0, 112.0);
    let ts_ord2 = core2.submit_order_from_strategy(Some(&data2), r_ts2).unwrap().unwrap();
    core2.phase1_open(&data2, 0).unwrap();
    core2.phase2_intraday(&data2, 0).unwrap();
    assert!(core2.fills.is_empty(), "Monotonic rise 96 -> 112 MUST NOT trigger Sell TrailingStop!");
    assert_eq!(core2.ledger.positions[0].qty, 1.0);
    let open_ts2 = core2.venue.find_open_order(ts_ord2.order_id).unwrap();
    assert!((open_ts2.trail_anchor - 112.0).abs() < 1e-9);
    assert!((open_ts2.trigger_price - 107.0).abs() < 1e-9);

    // Case 3: Short 1 @ 100, Buy TrailingStop offset=5.0, Bar O=100, H=104, L=90, C=96 -> fills at 95.0!
    let mut cfg_short = EngineConfigRs::default();
    cfg_short.initial_capital = 10_000.0;
    cfg_short.shorting_allowed = true;
    let mut core3 = SimulationCore::new(
        vec![spec.clone()], cfg_short, false, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    core3.ledger.positions[0].qty = -1.0;
    core3.ledger.positions[0].avg_entry_price = 100.0;
    core3.ledger.positions[0].cost_basis = 100.0;
    core3.ledger.positions[0].locked_short_proceeds = 100.0;
    core3.ledger.positions[0].last_valid_price = 100.0;
    core3.ledger.recompute_active();
    core3.event_ns = DAY_NS;
    let mut r_ts3 = OrderRequest::new(0, OrderSide::Buy, OrderType::TrailingStop, 1.0);
    r_ts3.trail_offset = 5.0;
    r_ts3.reduce_only = true;
    r_ts3.allow_same_bar_phase2 = true;
    r_ts3.immediate_direct = true;
    let data3 = make_single_bar(&spec, 100.0, 90.0, 104.0, 96.0);
    core3.submit_order_from_strategy(Some(&data3), r_ts3).unwrap();
    core3.phase1_open(&data3, 0).unwrap();
    core3.phase2_intraday(&data3, 0).unwrap();
    assert_eq!(core3.fills.len(), 1);
    assert!(
        (core3.fills[0].price - 95.0).abs() < 1e-9,
        "Short TrailingStop expected fill at 95.0, got {}",
        core3.fills[0].price
    );
}

#[test]
fn test_q2_05_corporate_action_margin_wallet_stock_margin_fractional_cfd_and_hedged_sl() {
    use talyx_quant_engine::ledger::QuoteVal;

    // 1. MarginWallet cash dividend: Long & Short zero economic return -> equity == initial_capital exact!
    for (is_long, side) in [(true, OrderSide::Buy), (false, OrderSide::Sell)] {
        let mut cfd = make_spec("SPYCFD", MarketKind::Mt5Cfd, "USD");
        cfd.min_qty = 1.0;
        cfd.qty_step = 1.0;
        cfd.half_spread_abs = 0.0;
        let mut cfg = EngineConfigRs::default();
        cfg.initial_capital = 10_000.0;
        cfg.max_position = 10.0;
        let mut core = SimulationCore::new(
            vec![cfd], cfg, false, true, false, false, 1i64 << 62,
            StrategyHooks::default(), CancelFlag::new(),
        ).unwrap();
        core.event_ns = DAY_NS;
        core.live_last[0] = 100.0;
        core.live_bids[0] = 99.9;
        core.live_asks[0] = 100.1;
        core.has_live_real_quote[0] = true;
        let mut r = OrderRequest::new(0, side, OrderType::Market, 100.0);
        r.immediate_direct = true;
        let o = core.submit_order_from_strategy(None, r).unwrap().unwrap();
        core.try_fill_order(None, o.order_id, -1, 100.0, 2, false, false, true, None).unwrap();

        let ca = CorporateActionRs {
            symbol_idx: 0,
            ex_date: "2025-03-04".to_string(),
            ex_session_id: 739_314,
            ex_time_ns: 2 * DAY_NS,
            split_ratio: 1.0,
            cash_dividend: 10.0,
            dividend_factor: 1.0,
            source: "test".to_string(),
        };
        core.apply_corporate_action(None, 0, &ca, -1, 2 * DAY_NS).unwrap();
        // Pre-CA live_bids/live_asks MUST be invalidated/reset to p_ex = 90.0!
        assert!(!core.has_live_real_quote[0]);
        assert!((core.live_bids[0] - 90.0).abs() < 1e-12);
        assert!((core.live_asks[0] - 90.0).abs() < 1e-12);
        // Equity at P_ex = 90 MUST equal initial_capital 10,000.00!
        let eq = core.ledger.equity_at(&[QuoteVal::from_single(90.0)], &[1.0]);
        assert!(
            (eq - 10_000.0).abs() < 1e-9,
            "MarginWallet dividend (is_long={is_long}) leaked equity: got {eq}"
        );
        // Close at P_ex = 90 -> cash == 10,000.00 and trade net_pnl == 0.00!
        let mut rc = OrderRequest::new(0, side.opposite(), OrderType::Market, 100.0);
        rc.reduce_only = true;
        rc.immediate_direct = true;
        let oc = core.submit_order_from_strategy(None, rc).unwrap().unwrap();
        core.try_fill_order(None, oc.order_id, -1, 90.0, 2, false, false, true, None).unwrap();
        assert!((core.ledger.cash - 10_000.0).abs() < 1e-9);
        assert!(core.trades.last().unwrap().pnl.abs() < 1e-9);
    }

    // 2. MarginWallet reverse-split CIL (both partial new_qty > 0 and full-zero new_qty == 0)
    {
        let mut cfd = make_spec("RVS", MarketKind::Mt5Cfd, "USD");
        cfd.min_qty = 1.0;
        cfd.qty_step = 1.0;
        cfd.half_spread_abs = 0.0;
        let mut cfg = EngineConfigRs::default();
        cfg.initial_capital = 10_000.0;
        let mut core = SimulationCore::new(
            vec![cfd.clone()], cfg.clone(), false, true, false, false, 1i64 << 62,
            StrategyHooks::default(), CancelFlag::new(),
        ).unwrap();
        core.event_ns = DAY_NS;
        let mut r = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 10.0);
        r.immediate_direct = true;
        let o = core.submit_order_from_strategy(None, r).unwrap().unwrap();
        core.try_fill_order(None, o.order_id, -1, 100.0, 2, false, false, true, None).unwrap();
        core.live_last[0] = 100.0;
        let ca = CorporateActionRs {
            symbol_idx: 0,
            ex_date: "2025-03-04".to_string(),
            ex_session_id: 739_314,
            ex_time_ns: 2 * DAY_NS,
            split_ratio: 1.0 / 3.0,
            cash_dividend: 0.0,
            dividend_factor: 1.0,
            source: "test".to_string(),
        };
        core.apply_corporate_action(None, 0, &ca, -1, 2 * DAY_NS).unwrap();
        let eq = core.ledger.equity_at(&[QuoteVal::from_single(300.0)], &[1.0]);
        assert!((eq - 10_000.0).abs() < 1e-9, "MarginWallet 1:3 reverse split leaked equity: {eq}");
        assert!((core.ledger.positions[0].qty - 3.0).abs() < 1e-9);

        // Full-zero reverse split (Long 2 @ 100, prev_close = 130, 1:3 -> p_ex = 390, realized PnL = +60!)
        let mut core_z = SimulationCore::new(
            vec![cfd], cfg, false, true, false, false, 1i64 << 62,
            StrategyHooks::default(), CancelFlag::new(),
        ).unwrap();
        core_z.event_ns = DAY_NS;
        let mut rz = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 2.0);
        rz.immediate_direct = true;
        let oz = core_z.submit_order_from_strategy(None, rz).unwrap().unwrap();
        core_z.try_fill_order(None, oz.order_id, -1, 100.0, 2, false, false, true, None).unwrap();
        core_z.live_last[0] = 130.0;
        core_z.apply_corporate_action(None, 0, &ca, -1, 2 * DAY_NS).unwrap();
        assert_eq!(core_z.ledger.positions[0].qty, 0.0);
        assert!((core_z.ledger.cash - 10_060.0).abs() < 1e-9, "Got cash {}", core_z.ledger.cash);
        assert!((core_z.trades[0].pnl - 60.0).abs() < 1e-9, "Got pnl {}", core_z.trades[0].pnl);
    }

    // 3. StockMargin short reverse split: proportionally releases locked_short_proceeds & cost_basis
    {
        let mut us = make_spec("XYZ", MarketKind::Us, "USD");
        us.min_qty = 1.0;
        us.qty_step = 1.0;
        let mut cfg = EngineConfigRs::default();
        cfg.initial_capital = 10_000.0;
        cfg.shorting_allowed = true;
        let mut core = SimulationCore::new(
            vec![us], cfg, false, true, false, false, 1i64 << 62,
            StrategyHooks::default(), CancelFlag::new(),
        ).unwrap();
        core.event_ns = DAY_NS;
        let mut r = OrderRequest::new(0, OrderSide::Sell, OrderType::Market, 10.0);
        r.immediate_direct = true;
        let o = core.submit_order_from_strategy(None, r).unwrap().unwrap();
        core.try_fill_order(None, o.order_id, -1, 100.0, 2, false, false, true, None).unwrap();
        assert!((core.ledger.positions[0].locked_short_proceeds - 1_000.0).abs() < 1e-9);
        core.live_last[0] = 130.0; // Short down $300 before split -> equity = 9,700
        let ca = CorporateActionRs {
            symbol_idx: 0,
            ex_date: "2025-03-04".to_string(),
            ex_session_id: 739_314,
            ex_time_ns: 2 * DAY_NS,
            split_ratio: 1.0 / 3.0,
            cash_dividend: 0.0,
            dividend_factor: 1.0,
            source: "test".to_string(),
        };
        core.apply_corporate_action(None, 0, &ca, -1, 2 * DAY_NS).unwrap();
        assert!((core.ledger.positions[0].qty + 3.0).abs() < 1e-9);
        assert!((core.ledger.positions[0].locked_short_proceeds - 900.0).abs() < 1e-9);
        assert!((core.ledger.positions[0].cost_basis - 900.0).abs() < 1e-9);
        assert!((core.ledger.cash - 9_970.0).abs() < 1e-9);
        let eq = core.ledger.equity_at(&[QuoteVal::from_single(390.0)], &[1.0]);
        assert!((eq - 9_700.0).abs() < 1e-9);
        // Close remaining -3 @ 390 -> cash == 9,700, net_pnl == -300
        let mut rc = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 3.0);
        rc.reduce_only = true;
        rc.immediate_direct = true;
        let oc = core.submit_order_from_strategy(None, rc).unwrap().unwrap();
        core.try_fill_order(None, oc.order_id, -1, 390.0, 2, false, false, true, None).unwrap();
        assert!((core.ledger.cash - 9_700.0).abs() < 1e-9);
        assert!((core.trades[0].pnl + 300.0).abs() < 1e-9);
    }

    // 4. Fractional CFD 0.30 lots on 2:1 split in hedged TICKET mode (net_qty == 0) keeps BOTH legs & SLs!
    {
        let mut cfd = make_mt5_gold_spec();
        cfd.half_spread_abs = 0.0;
        let mut cfg = EngineConfigRs::default();
        cfg.initial_capital = 100_000.0;
        cfg.position_mode = PositionMode::Ticket;
        cfg.max_position = 10.0;
        let mut core = SimulationCore::new(
            vec![cfd], cfg, false, true, false, false, 1i64 << 62,
            StrategyHooks::default(), CancelFlag::new(),
        ).unwrap();
        core.event_ns = DAY_NS;
        let mut rl = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 0.30);
        rl.stop_loss = 1900.0;
        rl.immediate_direct = true;
        let ol = core.submit_order_from_strategy(None, rl).unwrap().unwrap();
        core.try_fill_order(None, ol.order_id, -1, 2000.0, 2, false, false, true, None).unwrap();

        let mut rs = OrderRequest::new(0, OrderSide::Sell, OrderType::Market, 0.30);
        rs.stop_loss = 2100.0;
        rs.immediate_direct = true;
        let os = core.submit_order_from_strategy(None, rs).unwrap().unwrap();
        core.try_fill_order(None, os.order_id, -1, 2000.0, 2, false, false, true, None).unwrap();

        assert!(core.ledger.net_qty_for_symbol(0).abs() < 1e-12); // Hedged net == 0!
        assert_eq!(core.venue.open_orders_slice().len(), 2);
        core.live_last[0] = 2000.0;

        let ca = CorporateActionRs {
            symbol_idx: 0,
            ex_date: "2025-03-04".to_string(),
            ex_session_id: 739_314,
            ex_time_ns: 2 * DAY_NS,
            split_ratio: 2.0,
            cash_dividend: 0.0,
            dividend_factor: 1.0,
            source: "test".to_string(),
        };
        core.apply_corporate_action(None, 0, &ca, -1, 2 * DAY_NS).unwrap();
        // Positions became +0.60 and -0.60 lots (NOT floored to 0!)
        assert_eq!(core.ledger.positions.len(), 2);
        assert!((core.ledger.positions[0].qty - 0.60).abs() < 1e-9);
        assert!((core.ledger.positions[1].qty + 0.60).abs() < 1e-9);
        // BOTH SL orders survived and resized to 0.60 lots with halved trigger prices!
        assert_eq!(core.venue.open_orders_slice().len(), 2);
        for sl in core.venue.open_orders_slice() {
            assert!((sl.qty - 0.60).abs() < 1e-9, "SL qty not resized to 0.60: {}", sl.qty);
        }
        assert!(core.venue.open_orders_slice().iter().any(|o| (o.trigger_price - 950.0).abs() < 1e-9));
        assert!(core.venue.open_orders_slice().iter().any(|o| (o.trigger_price - 1050.0).abs() < 1e-9));
    }
}

#[test]
fn test_q2_06_q2_14_oco_partial_fill_bracket_partial_entry_inflight_cancel_and_stop_limit_sl() {
    // 1. OCO partial fill MUST keep sibling SL active and resized (only cancel once completely filled!)
    let mut spec = make_spec("AAPL", MarketKind::Us, "USD");
    spec.min_qty = 1.0;
    spec.qty_step = 1.0;
    spec.volume_cap_pct = Some(20.0); // 20% of volume=100 -> max 20 shares per tick/bar!
    let mut cfg = EngineConfigRs::default();
    cfg.initial_capital = 100_000.0;
    let mut core = SimulationCore::new(
        vec![spec.clone()], cfg.clone(), false, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    core.event_ns = DAY_NS;
    core.ledger.positions[0].qty = 100.0;
    core.ledger.positions[0].avg_entry_price = 100.0;
    core.ledger.positions[0].cost_basis = 10_000.0;
    core.ledger.positions[0].last_valid_price = 100.0;
    core.ledger.recompute_active();
    let gid = core.venue.next_oco_group();
    let mut r_sl = OrderRequest::new(0, OrderSide::Sell, OrderType::StopMarket, 100.0);
    r_sl.trigger_price = 95.0;
    r_sl.reduce_only = true;
    r_sl.oco_group = gid;
    r_sl.immediate_direct = true;
    let sl = core.submit_order_from_strategy(None, r_sl).unwrap().unwrap();
    let mut r_tp = OrderRequest::new(0, OrderSide::Sell, OrderType::TakeProfit, 100.0);
    r_tp.trigger_price = 110.0;
    r_tp.reduce_only = true;
    r_tp.oco_group = gid;
    r_tp.immediate_direct = true;
    let tp = core.submit_order_from_strategy(None, r_tp).unwrap().unwrap();

    // Trade tick vol=100 @ 111.0 -> TP fills 20/100! SL MUST stay open and resize to 80!
    core.process_tick_record(
        &TickRecord { ts_ns: DAY_NS + 1_000, price_a: 111.0, price_b: 100.0, kind: 1, ..Default::default() },
        false,
    ).unwrap();
    assert!((core.ledger.positions[0].qty - 80.0).abs() < 1e-9);
    let sl_after_partial = core.venue.find_open_order(sl.order_id).expect("SL MUST NOT be cancelled on partial TP fill!");
    assert!((sl_after_partial.qty - 80.0).abs() < 1e-9);

    // Trade tick vol=400 @ 111.0 -> TP fills remaining 80/100! Now SL MUST be cancelled!
    core.process_tick_record(
        &TickRecord { ts_ns: DAY_NS + 2_000, price_a: 111.0, price_b: 400.0, kind: 1, ..Default::default() },
        false,
    ).unwrap();
    assert!(core.ledger.positions[0].qty.abs() < 1e-9);
    assert!(core.venue.find_open_order(sl.order_id).is_none());
    assert_eq!(core.venue.find_order_by_id(sl.order_id).unwrap().status, OrderStatus::Cancelled);
    assert_eq!(core.venue.find_order_by_id(tp.order_id).unwrap().status, OrderStatus::Filled);

    // 2. Bracket entry partial fills across 2 tranches increment ONE SL/TP pair + honor stop_limit_price!
    let mut core_b = SimulationCore::new(
        vec![spec.clone()], cfg.clone(), false, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    core_b.event_ns = DAY_NS;
    let mut r_brk = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 100.0);
    r_brk.limit_price = 100.0;
    r_brk.stop_loss = 95.0;
    r_brk.stop_limit_price = 94.5; // Q2-14: MUST spawn OrderType::StopLimit!
    r_brk.take_profit = 110.0;
    r_brk.immediate_direct = true;
    core_b.submit_order_from_strategy(None, r_brk).unwrap();

    // Tranche 1: vol=200 (20% = 40 shares) @ 100.0
    core_b.process_tick_record(
        &TickRecord { ts_ns: DAY_NS + 1_000, price_a: 100.0, price_b: 200.0, kind: 1, ..Default::default() },
        false,
    ).unwrap();
    assert!((core_b.ledger.positions[0].qty - 40.0).abs() < 1e-9);
    let sl_id_1 = core_b.ledger.positions[0].sl_order_id;
    let tp_id_1 = core_b.ledger.positions[0].tp_order_id;
    assert!(sl_id_1 > 0 && tp_id_1 > 0);
    let sl1 = core_b.venue.find_open_order(sl_id_1).unwrap();
    assert_eq!(sl1.order_type, OrderType::StopLimit);
    assert!((sl1.trigger_price - 95.0).abs() < 1e-9);
    assert!((sl1.limit_price - 94.5).abs() < 1e-9);
    assert!((sl1.qty - 40.0).abs() < 1e-9);

    // Tranche 2: vol=300 (20% = 60 shares) @ 100.0 -> increments SAME SL/TP to 100, zero duplicates!
    core_b.process_tick_record(
        &TickRecord { ts_ns: DAY_NS + 2_000, price_a: 100.0, price_b: 300.0, kind: 1, ..Default::default() },
        false,
    ).unwrap();
    assert!((core_b.ledger.positions[0].qty - 100.0).abs() < 1e-9);
    assert_eq!(core_b.venue.open_orders_slice().len(), 2, "Must have exactly 1 SL + 1 TP, no orphan duplicates!");
    assert_eq!(core_b.ledger.positions[0].sl_order_id, sl_id_1);
    assert_eq!(core_b.ledger.positions[0].tp_order_id, tp_id_1);
    assert!((core_b.venue.find_open_order(sl_id_1).unwrap().qty - 100.0).abs() < 1e-9);
    assert!((core_b.venue.find_open_order(tp_id_1).unwrap().qty - 100.0).abs() < 1e-9);

    // 3. OCO cancellation also cancels sibling in `in_flight_commands` under latency > 0!
    let mut spec_nolim = spec;
    spec_nolim.volume_cap_pct = None;
    let mut cfg_lat = EngineConfigRs::default();
    cfg_lat.initial_capital = 100_000.0;
    cfg_lat.latency_ns = 100_000_000;
    let mut core_lat = SimulationCore::new(
        vec![spec_nolim], cfg_lat, false, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    core_lat.event_ns = DAY_NS;
    let g_lat = core_lat.venue.next_oco_group();
    // Leg A submitted at t0 (activates at t0 + 100ms)
    let mut ra = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 10.0);
    ra.limit_price = 100.0;
    ra.oco_group = g_lat;
    core_lat.submit_order_from_strategy(None, ra).unwrap();
    core_lat.drain_strategy_commands(false).unwrap();
    // Tick at t0 + 100ms admits Leg A at non-crossing ask=105.0
    core_lat.process_tick_record(
        &TickRecord { ts_ns: DAY_NS + 100_000_000, price_a: 104.5, price_b: 105.0, ..Default::default() },
        false,
    ).unwrap();
    assert_eq!(core_lat.venue.open_orders_slice().len(), 1);
    // Leg B submitted at t0 + 100ms (in-flight until t0 + 200ms!)
    let mut rb = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 10.0);
    rb.limit_price = 100.0;
    rb.oco_group = g_lat;
    let ob = core_lat.submit_order_from_strategy(None, rb).unwrap().unwrap();
    core_lat.drain_strategy_commands(false).unwrap();
    assert!(core_lat.venue.has_in_flight());

    // Tick at t0 + 150ms fills Leg A -> MUST cancel in-flight Leg B BEFORE t0 + 200ms!
    core_lat.process_tick_record(
        &TickRecord { ts_ns: DAY_NS + 150_000_000, price_a: 99.0, price_b: 100.0, ..Default::default() },
        false,
    ).unwrap();
    assert!(!core_lat.venue.has_in_flight());
    assert_eq!(core_lat.venue.find_order_by_id(ob.order_id).unwrap().status, OrderStatus::Cancelled);
    assert_eq!(core_lat.venue.find_order_by_id(ob.order_id).unwrap().reason, "oco_sibling_filled");
    // Tick at t0 + 250ms MUST NOT fill cancelled Leg B!
    core_lat.process_tick_record(
        &TickRecord { ts_ns: DAY_NS + 250_000_000, price_a: 99.0, price_b: 100.0, ..Default::default() },
        false,
    ).unwrap();
    assert_eq!(core_lat.fills.len(), 1);

    // 4. Closing a position also cancels attached order bound by `position_id` sitting in `in_flight_commands`!
    let mut cfg_lat_ds = EngineConfigRs::default();
    cfg_lat_ds.initial_capital = 100_000.0;
    cfg_lat_ds.currency = "USDT".to_string();
    cfg_lat_ds.position_mode = PositionMode::DualSide;
    cfg_lat_ds.latency_ns = 100_000_000;
    let mut perp_lat = make_spec("ETHUSDT", MarketKind::CryptoPerp, "USDT");
    perp_lat.min_qty = 1.0;
    perp_lat.qty_step = 1.0;
    let mut core_lat_ds = SimulationCore::new(
        vec![perp_lat], cfg_lat_ds, false, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    core_lat_ds.event_ns = DAY_NS;
    let mut r_open = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 10.0);
    r_open.position_side = PositionSide::Long;
    r_open.immediate_direct = true;
    let o_open = core_lat_ds.submit_order_from_strategy(None, r_open).unwrap().unwrap();
    core_lat_ds.try_fill_order(None, o_open.order_id, -1, 100.0, 2, false, false, true, None).unwrap();
    let pid_lat = core_lat_ds.ledger.positions[0].position_id;
    // Submit SL bound to `position_id = pid_lat` -> goes into `in_flight_commands` under latency > 0!
    let mut r_att = OrderRequest::new(0, OrderSide::Sell, OrderType::StopMarket, 10.0);
    r_att.trigger_price = 90.0;
    r_att.reduce_only = true;
    r_att.position_side = PositionSide::Long;
    r_att.position_id = pid_lat;
    let o_att = core_lat_ds.submit_order_from_strategy(None, r_att).unwrap().unwrap();
    core_lat_ds.drain_strategy_commands(false).unwrap();
    assert!(core_lat_ds.venue.has_in_flight());
    // Close position immediately before SL arrives at venue -> MUST cancel in-flight SL!
    let mut r_cls = OrderRequest::new(0, OrderSide::Sell, OrderType::Market, 10.0);
    r_cls.position_side = PositionSide::Long;
    r_cls.position_id = pid_lat;
    r_cls.reduce_only = true;
    r_cls.immediate_direct = true;
    let o_cls = core_lat_ds.submit_order_from_strategy(None, r_cls).unwrap().unwrap();
    core_lat_ds.try_fill_order(None, o_cls.order_id, -1, 101.0, 2, false, false, true, None).unwrap();
    assert!(!core_lat_ds.venue.has_in_flight());
    assert_eq!(core_lat_ds.venue.find_order_by_id(o_att.order_id).unwrap().status, OrderStatus::Cancelled);
    assert_eq!(core_lat_ds.venue.find_order_by_id(o_att.order_id).unwrap().reason, "position_closed");
}

#[test]
fn test_q2_08_q2_09_limit_matching_post_only_ioc_and_modify_validation() {
    // 1. Tick-mode marketable limit partial fill stays non-rested and fills remainder at live price (not stale limit!)
    let mut sp = make_spec("BTCUSDT", MarketKind::CryptoPerp, "USDT");
    sp.min_qty = 1.0;
    sp.qty_step = 1.0;
    sp.volume_cap_pct = Some(50.0);
    sp.maker_fee = 0.0002;
    sp.taker_fee = 0.0010;
    let mut cfg = EngineConfigRs::default();
    cfg.initial_capital = 100_000.0;
    cfg.currency = "USDT".to_string();
    let mut core = SimulationCore::new(
        vec![sp.clone()], cfg.clone(), false, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    core.process_tick_record(
        &TickRecord { ts_ns: 1_000, price_a: 100.0, price_b: 8.0, kind: 1, ..Default::default() },
        false,
    ).unwrap();
    let mut r_aggr = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 10.0);
    r_aggr.limit_price = 105.0; // Crosses 100.0!
    core.submit_order_from_strategy(None, r_aggr).unwrap();
    core.drain_strategy_commands(false).unwrap();
    // Tick 2: price=100.0, vol=8 (50%=4) -> fills 4 @ 100.0, remainder 6 still crosses!
    core.process_tick_record(
        &TickRecord { ts_ns: 2_000, price_a: 100.0, price_b: 8.0, kind: 1, ..Default::default() },
        false,
    ).unwrap();
    // Tick 3: price=100.5, vol=20 (50%=10) -> MUST fill remaining 6 at 100.5 (NOT 105.0!)
    core.process_tick_record(
        &TickRecord { ts_ns: 3_000, price_a: 100.5, price_b: 20.0, kind: 1, ..Default::default() },
        false,
    ).unwrap();
    assert_eq!(core.fills.len(), 2);
    assert!((core.fills[0].price - 100.0).abs() < 1e-9);
    assert!((core.fills[1].price - 100.5).abs() < 1e-9, "Got stale limit fill price {}", core.fills[1].price);

    // 2. Resting limit gap-through (limit_through_ticks=0) fills strictly at own resting limit price (no free tick-gap improvement)!
    let mut sp_gap = sp.clone();
    sp_gap.volume_cap_pct = None;
    let mut core_gap = SimulationCore::new(
        vec![sp_gap.clone()], cfg.clone(), false, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    core_gap.process_tick_record(
        &TickRecord { ts_ns: 1_000, price_a: 100.0, price_b: 100.5, ..Default::default() },
        false,
    ).unwrap();
    let mut r_rest = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 1.0);
    r_rest.limit_price = 99.0; // Rests passively (< ask 100.5)
    core_gap.submit_order_from_strategy(None, r_rest).unwrap();
    core_gap.drain_strategy_commands(false).unwrap();
    // Gap down to bid=94.5, ask=95.0 -> passive resting buy limit fills at its own resting price 99.0!
    core_gap.process_tick_record(
        &TickRecord { ts_ns: 2_000, price_a: 94.5, price_b: 95.0, ..Default::default() },
        false,
    ).unwrap();
    assert_eq!(core_gap.fills.len(), 1);
    assert!((core_gap.fills[0].price - 99.0).abs() < 1e-9, "Expected resting limit fill at 99.0, got {}", core_gap.fills[0].price);

    // 3. Tick-mode IOC non-crossing expires immediately on admission + pre-first-quote & StopLimit post_only reject!
    let mut core_pi = SimulationCore::new(
        vec![sp_gap.clone()], cfg.clone(), false, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    core_pi.config.event_mode = talyx_quant_engine::types::EventMode::Quotes;
    // Pre-first-quote post_only Buy Limit @ 105.0 (no quote yet -> admitted, MUST reject on first tick ask=100!)
    let mut r_po_pre = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 1.0);
    r_po_pre.limit_price = 105.0;
    r_po_pre.post_only = true;
    let po_pre = core_pi.submit_order_from_strategy(None, r_po_pre).unwrap().unwrap();
    core_pi.drain_strategy_commands(false).unwrap();
    core_pi.process_tick_record(
        &TickRecord { ts_ns: 1_000, price_a: 99.5, price_b: 100.0, ..Default::default() },
        false,
    ).unwrap();
    assert!(core_pi.fills.is_empty());
    assert_eq!(core_pi.venue.find_order_by_id(po_pre.order_id).unwrap().status, OrderStatus::Rejected);
    assert_eq!(core_pi.venue.find_order_by_id(po_pre.order_id).unwrap().reason, "post_only_would_cross");

    // Non-crossing IOC Buy Limit @ 98.0 (ask=100.0) -> immediately expired on admission!
    let mut r_ioc = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 1.0);
    r_ioc.limit_price = 98.0;
    r_ioc.tif = TimeInForce::Ioc;
    let ioc = core_pi.submit_order_from_strategy(None, r_ioc).unwrap().unwrap();
    core_pi.drain_strategy_commands(false).unwrap();
    assert_eq!(core_pi.venue.find_order_by_id(ioc.order_id).unwrap().status, OrderStatus::Expired);
    assert_eq!(core_pi.venue.find_order_by_id(ioc.order_id).unwrap().reason, "ioc_expired");
    // Drop to ask=97.0 MUST NOT fill the already-expired IOC!
    core_pi.process_tick_record(
        &TickRecord { ts_ns: 2_000, price_a: 96.5, price_b: 97.0, ..Default::default() },
        false,
    ).unwrap();
    assert!(core_pi.fills.is_empty());

    // StopLimit with post_only=true crossing on trigger -> REJECTED!
    let mut r_slpo = OrderRequest::new(0, OrderSide::Buy, OrderType::StopLimit, 1.0);
    r_slpo.trigger_price = 98.0;
    r_slpo.limit_price = 102.0;
    r_slpo.post_only = true;
    let slpo = core_pi.submit_order_from_strategy(None, r_slpo).unwrap().unwrap();
    core_pi.drain_strategy_commands(false).unwrap();
    core_pi.process_tick_record(
        &TickRecord { ts_ns: 3_000, price_a: 99.0, price_b: 99.5, ..Default::default() },
        false,
    ).unwrap();
    assert!(core_pi.fills.is_empty());
    assert_eq!(core_pi.venue.find_order_by_id(slpo.order_id).unwrap().status, OrderStatus::Rejected);
    assert_eq!(core_pi.venue.find_order_by_id(slpo.order_id).unwrap().reason, "post_only_would_cross");

    // 4. OHLC limit_through_ticks > 0 is trigger barrier only (fills at limit_price!) AND marketable Limit pays Taker fee!
    let mut sp_ohlc = sp_gap;
    sp_ohlc.price_tick = 0.5;
    sp_ohlc.limit_through_ticks = 2; // barrier = 1.0 below buy limit
    sp_ohlc.slippage_bps = 10.0;
    let mut core_o = SimulationCore::new(
        vec![sp_ohlc.clone()], cfg, false, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    let data_o = BarMatrixData {
        n_bars: 1, n_syms: 1, specs: vec![sp_ohlc],
        open_times_ns: vec![DAY_NS], close_times_ns: vec![2 * DAY_NS], known_times_ns: vec![2 * DAY_NS],
        session_ids: vec![739_000], daily_day_ids: vec![739_000],
        session_ends: vec![true], sym_session_ends: vec![true],
        raw_open: vec![102.0], raw_high: vec![103.0], raw_low: vec![98.0], raw_close: vec![101.0],
        raw_volume: vec![10_000.0], valid: vec![true], all_valid: true, is_multi_calendar: false,
        mark_open: None, mark_high: None, mark_low: None, mark_close: None,
        index_open: None, index_high: None, index_low: None, index_close: None,
        lower_limit: None, upper_limit: None, impact_vol: None, impact_adv: None,
        bar_open_times_ns: None, bar_close_times_ns: None,
        fx_rates: None, tax_fx_rates: None, margin_fx_rates: None, membership: None,
        corporate_actions: vec![vec![]], funding_events: vec![vec![]],
        interest_days: HashMap::new(), magnifier_bars: vec![vec![]],
    };
    core_o.event_ns = DAY_NS;
    core_o.live_bids[0] = 102.0;
    core_o.live_asks[0] = 102.0;
    // (a) Marketable Buy Limit @ 105.0 (>= open 102.0) -> Taker fee + slippage!
    let mut r_mkt_lim = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 1.0);
    r_mkt_lim.limit_price = 105.0;
    r_mkt_lim.allow_same_bar_phase2 = true;
    r_mkt_lim.immediate_direct = true;
    core_o.submit_order_from_strategy(Some(&data_o), r_mkt_lim).unwrap();
    // (b) Passive Buy Limit @ 100.0 (< open 102.0): barrier=99.0 crossed intraday (low=98), fills at 100.0 as Maker!
    let mut r_pass_lim = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 1.0);
    r_pass_lim.limit_price = 100.0;
    r_pass_lim.allow_same_bar_phase2 = true;
    r_pass_lim.immediate_direct = true;
    core_o.submit_order_from_strategy(Some(&data_o), r_pass_lim).unwrap();
    core_o.phase1_open(&data_o, 0).unwrap();
    core_o.phase2_intraday(&data_o, 0).unwrap();
    assert_eq!(core_o.fills.len(), 2);
    // Fill 0: marketable limit -> Taker (price = 102 * 1.001 = 102.102, taker_fee = 0.001)
    assert!((core_o.fills[0].price - 102.102).abs() < 1e-9);
    assert!((core_o.fills[0].fee - 102.102 * 0.0010).abs() < 1e-9);
    // Fill 1: passive limit -> Maker at EXACT 100.0 (NOT 99.0!), maker_fee = 0.0002
    assert!((core_o.fills[1].price - 100.0).abs() < 1e-9, "Got {}", core_o.fills[1].price);
    assert!((core_o.fills[1].fee - 100.0 * 0.0002).abs() < 1e-9);

    // 5. Q2-09: modify_order & submit_order enforce round_qty, volume_max, and finite positive prices!
    let mut cn = make_spec("600519.SH", MarketKind::Cn, "CNY");
    cn.min_qty = 100.0;
    cn.qty_step = 100.0;
    let mut mt5 = make_mt5_gold_spec();
    mt5.volume_max = 1.0;
    let mut cfg_v = EngineConfigRs::default();
    cfg_v.initial_capital = 100_000.0;
    let mut core_v = SimulationCore::new(
        vec![cn, mt5], cfg_v, true, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    core_v.event_ns = DAY_NS;
    // Invalid submit_order prices rejected
    let mut bad_sub = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 100.0);
    bad_sub.limit_price = -10.0;
    assert!(core_v.submit_order_from_strategy(None, bad_sub).unwrap().is_none());
    let mut bad_sub2 = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 100.0);
    bad_sub2.limit_price = f64::INFINITY;
    assert!(core_v.submit_order_from_strategy(None, bad_sub2).unwrap().is_none());

    // Valid CN & MT5 orders
    let mut cn_ord_req = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 200.0);
    cn_ord_req.limit_price = 10.0;
    cn_ord_req.immediate_direct = true;
    let cn_o = core_v.submit_order_from_strategy(None, cn_ord_req).unwrap().unwrap();
    let mut mt5_req = OrderRequest::new(1, OrderSide::Buy, OrderType::Limit, 0.50);
    mt5_req.limit_price = 1900.0;
    mt5_req.immediate_direct = true;
    let mt5_o = core_v.submit_order_from_strategy(None, mt5_req).unwrap().unwrap();

    // CN modify to 137.42 -> rounded to 100.0 (NOT 137.42!)
    assert!(core_v.modify_order_from_strategy(cn_o.order_id, Some(137.42), None, None, None, None, None, None));
    core_v.drain_strategy_commands(false).unwrap();
    assert_eq!(core_v.venue.find_open_order(cn_o.order_id).unwrap().qty, 100.0);
    // CN modify to 50.0 (< min_qty 100) -> rejected, order stays at 100.0!
    core_v.modify_order_from_strategy(cn_o.order_id, Some(50.0), None, None, None, None, None, None);
    core_v.drain_strategy_commands(false).unwrap();
    assert_eq!(core_v.venue.find_open_order(cn_o.order_id).unwrap().qty, 100.0);
    // MT5 modify to 5.0 (> volume_max 1.0) -> capped to 1.0!
    assert!(core_v.modify_order_from_strategy(mt5_o.order_id, Some(5.0), None, None, None, None, None, None));
    core_v.drain_strategy_commands(false).unwrap();
    assert_eq!(core_v.venue.find_open_order(mt5_o.order_id).unwrap().qty, 1.0);
    // Negative / Inf / NaN price or qty modifies rejected cleanly, original price preserved!
    assert!(!core_v.modify_order_from_strategy(cn_o.order_id, None, Some(-50.0), None, None, None, None, None));
    assert!(!core_v.modify_order_from_strategy(cn_o.order_id, None, Some(f64::INFINITY), None, None, None, None, None));
    assert!(!core_v.modify_order_from_strategy(cn_o.order_id, None, Some(f64::NAN), None, None, None, None, None));
    assert_eq!(core_v.venue.find_open_order(cn_o.order_id).unwrap().limit_price, 10.0);
}

#[test]
fn test_q2_10_q2_11_margin_hedge_affordability_interest_dedup_slot_safety_liquidation_and_hk_dual_counter() {
    use talyx_quant_engine::ledger::QuoteVal;

    // 1. DUAL_SIDE zero-incremental-margin hedge leg MUST NOT be clamped!
    let mut perp = make_spec("BTCUSDT", MarketKind::CryptoPerp, "USDT");
    perp.min_qty = 0.1;
    perp.qty_step = 0.1;
    perp.leverage = 10.0;
    let mut cfg_ds = EngineConfigRs::default();
    cfg_ds.initial_capital = 10_000.0;
    cfg_ds.currency = "USDT".to_string();
    cfg_ds.position_mode = PositionMode::DualSide;
    cfg_ds.max_position = 100.0;
    let mut core_ds = SimulationCore::new(
        vec![perp.clone()], cfg_ds, false, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    core_ds.event_ns = DAY_NS;
    core_ds.event_quotes[0] = QuoteVal::from_single(10_000.0);
    // Open Long 9.0 @ 10,000 -> used_im = 9,000 (90% of equity), free_im = 1,000
    let mut rl = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 9.0);
    rl.position_side = PositionSide::Long;
    rl.immediate_direct = true;
    let ol = core_ds.submit_order_from_strategy(None, rl).unwrap().unwrap();
    core_ds.try_fill_order(None, ol.order_id, -1, 10_000.0, 2, false, false, true, None).unwrap();
    assert!((core_ds.ledger.positions[0].qty - 9.0).abs() < 1e-9);
    // Now open Short 9.0 @ 10,000 (0 incremental IM!) -> MUST fill FULL 9.0 (NOT clamped to 1.0!)
    let mut rs = OrderRequest::new(0, OrderSide::Sell, OrderType::Market, 9.0);
    rs.position_side = PositionSide::Short;
    rs.immediate_direct = true;
    let os = core_ds.submit_order_from_strategy(None, rs).unwrap().unwrap();
    core_ds.try_fill_order(None, os.order_id, -1, 10_000.0, 2, false, false, true, None).unwrap();
    assert!(
        (core_ds.ledger.positions[1].qty + 9.0).abs() < 1e-9,
        "DUAL_SIDE zero-incremental-margin hedge was clamped: got {}",
        core_ds.ledger.positions[1].qty
    );

    // 2. DUAL_SIDE & TICKET slot-sign safety: non-reduce_only Sell targeting Long slot/ticket MUST NOT invert sign!
    let mut r_inv = OrderRequest::new(0, OrderSide::Sell, OrderType::Market, 15.0);
    r_inv.position_side = PositionSide::Long;
    r_inv.reduce_only = false; // Deliberately non-reduce-only!
    r_inv.immediate_direct = true;
    let o_inv = core_ds.submit_order_from_strategy(None, r_inv).unwrap().unwrap();
    core_ds.try_fill_order(None, o_inv.order_id, -1, 10_000.0, 2, false, false, true, None).unwrap();
    assert_eq!(core_ds.ledger.positions[0].qty, 0.0, "Long slot inverted sign!");
    // Selling into empty Long slot MUST be rejected!
    let mut r_inv2 = OrderRequest::new(0, OrderSide::Sell, OrderType::Market, 1.0);
    r_inv2.position_side = PositionSide::Long;
    r_inv2.reduce_only = false;
    r_inv2.immediate_direct = true;
    let o_inv2 = core_ds.submit_order_from_strategy(None, r_inv2).unwrap().unwrap();
    assert!(!core_ds.try_fill_order(None, o_inv2.order_id, -1, 10_000.0, 2, false, false, true, None).unwrap());
    assert_eq!(core_ds.ledger.positions[0].qty, 0.0);
    assert_eq!(core_ds.venue.find_order_by_id(o_inv2.order_id).unwrap().reason, "slot_sign_violation");

    // TICKET mode: MT5 hedged affordability + slot-sign safety
    let mut gold = make_mt5_gold_spec(); // contract_multiplier=100, cfd_margin_rate=0.05, cfd_margin_hedged=50
    gold.half_spread_abs = 0.0;
    let mut cfg_tkt = EngineConfigRs::default();
    cfg_tkt.initial_capital = 10_500.0;
    cfg_tkt.position_mode = PositionMode::Ticket;
    cfg_tkt.max_position = 100.0;
    let mut core_tkt = SimulationCore::new(
        vec![gold], cfg_tkt, false, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    core_tkt.event_ns = DAY_NS;
    core_tkt.event_quotes[0] = QuoteVal::from_single(2000.0);
    // Long 1.0 lot -> IM = 10,000, free IM = 500
    let mut r_tl = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 1.0);
    r_tl.immediate_direct = true;
    let o_tl = core_tkt.submit_order_from_strategy(None, r_tl).unwrap().unwrap();
    core_tkt.try_fill_order(None, o_tl.order_id, -1, 2000.0, 2, false, false, true, None).unwrap();
    let long_pid = core_tkt.ledger.positions[0].position_id;
    // Short 1.0 lot reduces IM from 10,000 -> 5,000 -> MUST fill FULL 1.0 lot!
    let mut r_ts = OrderRequest::new(0, OrderSide::Sell, OrderType::Market, 1.0);
    r_ts.immediate_direct = true;
    let o_ts = core_tkt.submit_order_from_strategy(None, r_ts).unwrap().unwrap();
    core_tkt.try_fill_order(None, o_ts.order_id, -1, 2000.0, 2, false, false, true, None).unwrap();
    assert_eq!(core_tkt.ledger.positions.len(), 2);
    assert!((core_tkt.ledger.positions[1].qty + 1.0).abs() < 1e-9);
    // Non-reduce-only Sell 2.0 targeting Long ticket `long_pid` MUST clamp to 1.0 and close cleanly!
    let mut r_tinv = OrderRequest::new(0, OrderSide::Sell, OrderType::Market, 2.0);
    r_tinv.position_id = long_pid;
    r_tinv.reduce_only = false;
    r_tinv.immediate_direct = true;
    let o_tinv = core_tkt.submit_order_from_strategy(None, r_tinv).unwrap().unwrap();
    core_tkt.try_fill_order(None, o_tinv.order_id, -1, 2000.0, 2, false, false, true, None).unwrap();
    assert_eq!(core_tkt.ledger.positions.len(), 1);
    assert!(core_tkt.ledger.positions[0].qty < 0.0);

    // 3. StockMargin 1x HK buy affordability MUST include buy-side stamp duty (zero negative cash!)
    let mut hk_sm = make_spec("0700.HK", MarketKind::Hk, "HKD");
    hk_sm.min_qty = 100.0;
    hk_sm.qty_step = 100.0;
    hk_sm.leverage = 1.0;
    hk_sm.commission_min = 18.0;
    hk_sm.commission_rate = 0.0003;
    hk_sm.stamp_duty_enabled = true;
    hk_sm.tax_schedule = vec![TaxScheduleRow {
        start_ord: ordinal_from_iso("2023-11-17").unwrap(),
        end_ord: None,
        buy_rate: 0.001,
        sell_rate: 0.001,
        has_rounding: true,
        rounding_unit: Some(1.0),
    }];
    let mut cfg_hk = EngineConfigRs::default();
    cfg_hk.initial_capital = 20_025.0; // 200*100 + 18 comm = 20,018 <= 20,025, BUT +20 stamp = 20,038 > 20,025!
    cfg_hk.currency = "HKD".to_string();
    cfg_hk.shorting_allowed = true; // Activates StockMargin at 1x leverage!
    cfg_hk.max_position = 10.0;
    let mut core_hk = SimulationCore::new(
        vec![hk_sm], cfg_hk, false, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    core_hk.event_ns = (ordinal_from_iso("2024-06-01").unwrap() as i64 - 719_163) * DAY_NS;
    let mut r_hk = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 200.0);
    r_hk.immediate_direct = true;
    let o_hk = core_hk.submit_order_from_strategy(None, r_hk).unwrap().unwrap();
    core_hk.try_fill_order(None, o_hk.order_id, -1, 100.0, 2, false, false, true, None).unwrap();
    assert_eq!(core_hk.ledger.positions[0].qty, 100.0, "Must shrink to 100 when buy stamp duty exceeds cash!");
    assert!(core_hk.ledger.cash >= 0.0, "1x StockMargin buy drove cash negative: {}", core_hk.ledger.cash);

    // 4. Multi-calendar StockMargin margin interest deduped by daily_day_ids[bar] (NOT bar_idx!)
    let mut s_hk = make_spec("0700.HK", MarketKind::Hk, "USD");
    s_hk.leverage = 2.0;
    s_hk.margin_interest_rate_annual = 0.073; // 0.02%/day
    let mut s_us = make_spec("AAPL", MarketKind::Us, "USD");
    s_us.leverage = 2.0;
    s_us.margin_interest_rate_annual = 0.073;
    let mut cfg_mc = EngineConfigRs::default();
    cfg_mc.initial_capital = 10_000.0;
    cfg_mc.currency = "USD".to_string();
    cfg_mc.shorting_allowed = true;
    let mut core_mc = SimulationCore::new(
        vec![s_hk.clone(), s_us.clone()], cfg_mc, false, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    // Simulate financed long (cash = -10,000, long 200 shares @ 100)
    core_mc.ledger.cash = -10_000.0;
    core_mc.ledger.positions[0].qty = 200.0;
    core_mc.ledger.positions[0].last_valid_price = 100.0;
    core_mc.ledger.recompute_active();
    let mut int_days = HashMap::new();
    int_days.insert(739_313, 1);
    int_days.insert(739_314, 1);
    let data_mc = BarMatrixData {
        n_bars: 3, n_syms: 2, specs: vec![s_hk, s_us],
        open_times_ns: vec![DAY_NS, DAY_NS + 10_000, 2 * DAY_NS],
        close_times_ns: vec![DAY_NS + 5_000, DAY_NS + 15_000, 2 * DAY_NS + 5_000],
        known_times_ns: vec![DAY_NS + 5_000, DAY_NS + 15_000, 2 * DAY_NS + 5_000],
        session_ids: vec![739_313, 739_313, 739_313, 739_313, 739_314, 739_314],
        daily_day_ids: vec![739_313, 739_313, 739_314], // Bars 0 & 1 are HK close + US close on SAME day!
        session_ends: vec![true, true, true],
        sym_session_ends: vec![true, false, false, true, true, true],
        raw_open: vec![100.0; 6], raw_high: vec![100.0; 6], raw_low: vec![100.0; 6], raw_close: vec![100.0; 6],
        raw_volume: vec![1000.0; 6], valid: vec![true; 6], all_valid: true, is_multi_calendar: true,
        mark_open: None, mark_high: None, mark_low: None, mark_close: None,
        index_open: None, index_high: None, index_low: None, index_close: None,
        lower_limit: None, upper_limit: None, impact_vol: None, impact_adv: None,
        bar_open_times_ns: None, bar_close_times_ns: None,
        fx_rates: None, tax_fx_rates: None, margin_fx_rates: None, membership: None,
        corporate_actions: vec![vec![], vec![]], funding_events: vec![vec![], vec![]],
        interest_days: int_days, magnifier_bars: vec![vec![], vec![]],
    };
    core_mc.phase3_close(&data_mc, 0).unwrap();
    let int_after_hk = core_mc.ledger.total_margin_interest;
    assert!((int_after_hk - 2.0).abs() < 1e-9); // 10,000 * 0.073 / 365 = $2.00
    core_mc.phase3_close(&data_mc, 1).unwrap();
    // Bar 1 is US close on the SAME calendar day 739_313 -> MUST NOT double-charge!
    assert!(
        (core_mc.ledger.total_margin_interest - int_after_hk).abs() < 1e-12,
        "Multi-calendar double-charged margin interest on same day: {} vs {}",
        core_mc.ledger.total_margin_interest,
        int_after_hk
    );
    core_mc.phase3_close(&data_mc, 2).unwrap();
    // Bar 2 is next day 739_314 -> charges once more!
    assert!(core_mc.ledger.total_margin_interest > int_after_hk + 1.9);

    // 5. Liquidation uses execution_price() -> MT5 Bid-chart OHLC Short closes at Ask (not Bid)!
    let mut cfd_liq = make_mt5_gold_spec();
    cfd_liq.contract_multiplier = 1.0;
    cfd_liq.min_qty = 1.0;
    cfd_liq.qty_step = 1.0;
    cfd_liq.half_spread_abs = 2.0; // full_spread = 4.0 on bid chart -> Buy closes at bid + 4.0!
    cfd_liq.cfd_chart_mode = "bid".to_string();
    cfd_liq.cfd_margin_rate = 0.05;
    cfd_liq.maintenance_margin_rate = 0.05;
    let mut cfg_liq = EngineConfigRs::default();
    cfg_liq.initial_capital = 100.0;
    cfg_liq.currency = "USD".to_string();
    cfg_liq.max_position = 100.0;
    let mut core_liq = SimulationCore::new(
        vec![cfd_liq.clone()], cfg_liq, false, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    core_liq.ledger.positions[0].qty = -10.0;
    core_liq.ledger.positions[0].avg_entry_price = 100.0;
    core_liq.ledger.positions[0].last_valid_price = 100.0;
    core_liq.ledger.recompute_active();
    // Price jumps to bid=110.0 -> equity = 100 - 10*(110-100) = 0 <= mm -> forced liquidation Buy!
    let q_liq = [QuoteVal::from_single(110.0)];
    let breached = core_liq.check_margin(None, -1, &q_liq, &q_liq, 2, None, None).unwrap();
    assert!(breached);
    assert_eq!(core_liq.fills.len(), 1);
    assert!(
        (core_liq.fills[0].price - 114.0).abs() < 1e-9,
        "MT5 Bid-chart Short liquidation MUST close at Ask (114.0), got {}",
        core_liq.fills[0].price
    );
    assert!((core_liq.fills[0].spread_cost - 40.0).abs() < 1e-9);

    // 6. Q2-11: HK dual-counter USD ETF stamp duty converts notional to HKD BEFORE ceil(1 HKD)!
    let mut hk_usd = make_spec("09801.HK", MarketKind::Hk, "USD");
    hk_usd.min_qty = 100.0;
    hk_usd.qty_step = 100.0;
    hk_usd.stamp_duty_enabled = true;
    hk_usd.tax_currency = "HKD".to_string();
    hk_usd.tax_rounding = Some(1.0);
    hk_usd.tax_schedule = vec![TaxScheduleRow {
        start_ord: ordinal_from_iso("2023-11-17").unwrap(),
        end_ord: None,
        buy_rate: 0.001,
        sell_rate: 0.001,
        has_rounding: true,
        rounding_unit: Some(1.0),
    }];
    hk_usd.commission_rate = 0.0;
    hk_usd.commission_min = 0.0;
    let mut cfg_dc = EngineConfigRs::default();
    cfg_dc.initial_capital = 100_000.0;
    cfg_dc.currency = "USD".to_string();
    let mut core_dc = SimulationCore::new(
        vec![hk_usd], cfg_dc, true, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    core_dc.event_ns = (ordinal_from_iso("2024-06-01").unwrap() as i64 - 719_163) * DAY_NS;
    core_dc.fx_cache[0] = 1.0;            // USD -> USD
    core_dc.tax_fx_cache[0] = 1.0 / 7.8;  // HKD -> USD
    let mut r_dc = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 100.0);
    r_dc.immediate_direct = true;
    let o_dc = core_dc.submit_order_from_strategy(None, r_dc).unwrap().unwrap();
    // $10,000 USD fill = 78,000 HKD -> 0.1% stamp = ceil(78.0) = 78 HKD = $10.00 USD (NOT $1.28 USD!)
    core_dc.try_fill_order(None, o_dc.order_id, -1, 100.0, 2, false, false, true, None).unwrap();
    assert!((core_dc.fills[0].tax - 78.0).abs() < 1e-9, "Expected 78 HKD tax, got {}", core_dc.fills[0].tax);
    assert!(
        (core_dc.ledger.total_tax - 10.0).abs() < 1e-9,
        "Expected $10.00 USD stamp duty (NOT $1.28!), got {}",
        core_dc.ledger.total_tax
    );
    // $10,001 USD fill -> 78,007.8 HKD -> 0.1% = 78.0078 -> ceil = 79 HKD -> 79/7.8 USD!
    let mut r_dc2 = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 100.0);
    r_dc2.immediate_direct = true;
    let o_dc2 = core_dc.submit_order_from_strategy(None, r_dc2).unwrap().unwrap();
    core_dc.try_fill_order(None, o_dc2.order_id, -1, 100.01, 2, false, false, true, None).unwrap();
    assert!((core_dc.fills[1].tax - 79.0).abs() < 1e-9, "Expected 79 HKD ceil tax, got {}", core_dc.fills[1].tax);
    assert!((core_dc.ledger.total_tax - (10.0 + 79.0 / 7.8)).abs() < 1e-9);
}

#[test]
fn test_stage2_q2_07_intrabar_tick_conservation_exit_at_end_and_midbar_funding() {
    use std::sync::atomic::{AtomicBool, Ordering};
    use talyx_quant_engine::bar_data::SubBarRs;
    use talyx_quant_engine::driver::{run_bar_range, StrategyHost};
    use talyx_quant_engine::types::{EventMode, IntrabarMode, OrderStatus};

    let t0 = 1_735_689_600_000_000_000i64; // 2025-01-01T00:00:00Z

    // 1) intrabar="tick" open-at-end conservation & exit_at_end real quote (zero synthetic spread double-charge)
    let mut gold = make_mt5_gold_spec();
    gold.commission_per_lot = 0.0;
    gold.half_spread_abs = 5.0; // Large synthetic spread that MUST NOT be charged when live Bid/Ask exists!
    gold.cfd_spread_points = 0.0;
    let bar_data = Arc::new(BarMatrixData {
        n_bars: 2,
        n_syms: 1,
        specs: vec![gold.clone()],
        open_times_ns: vec![t0, t0 + DAY_NS],
        close_times_ns: vec![t0 + DAY_NS, t0 + 2 * DAY_NS],
        known_times_ns: vec![t0 + DAY_NS, t0 + 2 * DAY_NS],
        session_ids: vec![739_252, 739_253],
        daily_day_ids: vec![739_252, 739_253],
        session_ends: vec![true, true],
        sym_session_ends: vec![true, true],
        raw_open: vec![2000.0, 2000.0],
        raw_high: vec![2010.0, 2010.0],
        raw_low: vec![1990.0, 1990.0],
        raw_close: vec![2005.0, 2005.0], // Bar close differs from live Bid=2004.0!
        raw_volume: vec![1000.0, 1000.0],
        valid: vec![true, true],
        all_valid: true,
        is_multi_calendar: false,
        mark_open: None, mark_high: None, mark_low: None, mark_close: None,
        index_open: None, index_high: None, index_low: None, index_close: None,
        lower_limit: None, upper_limit: None, impact_vol: None, impact_adv: None,
        bar_open_times_ns: None, bar_close_times_ns: None,
        fx_rates: None, tax_fx_rates: None, margin_fx_rates: None, membership: None,
        corporate_actions: vec![vec![]], funding_events: vec![vec![]],
        interest_days: HashMap::new(), magnifier_bars: vec![vec![]],
    });
    let ticks = vec![
        TickRecord { ts_ns: t0 + 1_000, price_a: 1999.5, price_b: 2000.0, ..Default::default() },
        TickRecord { ts_ns: t0 + DAY_NS + 1_000, price_a: 2004.0, price_b: 2005.0, ..Default::default() },
    ];
    let tmp_mmap = std::env::temp_dir().join(format!("talyx_s2_q207_{}.mmap", std::process::id()));
    talyx_quant_engine::event_clock::build_tick_mmap_from_records(&ticks, &tmp_mmap, 0, 1).unwrap();

    for exit_at_end in [false, true] {
        let mut cfg = EngineConfigRs::default();
        cfg.initial_capital = 100_000.0;
        cfg.max_position = 10.0;
        cfg.currency = "USD".to_string();
        cfg.event_mode = EventMode::Bars;
        cfg.intrabar_mode = IntrabarMode::Tick;
        cfg.exit_at_end = exit_at_end;
        let mut hooks = StrategyHooks::default();
        hooks.on_bar = true;
        let core_cell = CoreCell::new(
            SimulationCore::new(
                vec![gold.clone()], cfg, false, false, false, false, 1i64 << 62, hooks, CancelFlag::new(),
            ).unwrap(),
        );
        struct BuyOnBar0<'a> { core_ref: &'a CoreCell, pending: AtomicBool }
        impl<'a> StrategyHost for BuyOnBar0<'a> {
            type Error = String;
            fn engine_error(msg: String) -> String { msg }
            fn on_bar_step(&mut self, bar: usize) -> Result<(), String> {
                if bar == 0 {
                    let mut c = self.core_ref.borrow_mut();
                    let req = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 1.0);
                    c.submit_order_from_strategy(None, req)?;
                    self.pending.store(true, Ordering::Relaxed);
                }
                Ok(())
            }
            fn on_tick(&mut self, _r: &TickRecord, _s: &str) -> Result<(), String> { Ok(()) }
            fn on_trade(&mut self, _r: &TickRecord, _s: &str) -> Result<(), String> { Ok(()) }
            fn on_timer(&mut self, _t: u32, _f: i64) -> Result<(), String> { Ok(()) }
            fn on_aggregated_bar(&mut self, _r: u16, _b: &talyx_quant_engine::streaming::AggregatedBar, _s: &str) -> Result<(), String> { Ok(()) }
            fn on_callback(&mut self, _cb: talyx_quant_engine::engine::CallbackDispatch) -> Result<(), String> { Ok(()) }
            fn take_has_pending_cmds(&self) -> bool { self.pending.swap(false, Ordering::Relaxed) }
        }
        let mut host = BuyOnBar0 { core_ref: &core_cell, pending: AtomicBool::new(false) };
        let out = run_bar_range(
            &core_cell, &bar_data, &mut host, 0, 2, -1,
            Some(tmp_mmap.to_string_lossy().into_owned()), None, false,
        ).unwrap();
        core_cell.borrow_mut().finalize_run(Some(&bar_data), 1, t0 + 2 * DAY_NS).unwrap();
        let c = core_cell.borrow();
        let final_eq = *out.equity_slice.last().unwrap();
        let trade_pnl: f64 = c.trades.iter().map(|t| t.pnl).sum();
        assert_eq!(c.trades.len(), 1);
        // Entry at Ask=2005.0, marked/exited at live Bid=2004.0 -> PnL = (2004-2005)*100 = -100.0 (EXACT conservation!)
        assert!((final_eq - 100_000.0 - trade_pnl).abs() < 1e-9,
            "exit_at_end={exit_at_end}: final_eq delta {} != trade_pnl {}", final_eq - 100_000.0, trade_pnl);
        assert!((trade_pnl - (-100.0)).abs() < 1e-9, "Expected -100.0 PnL, got {trade_pnl}");
        assert!(c.ledger.total_spread.abs() < 1e-9, "Live Bid/Ask must NOT double-charge synthetic spread!");
    }
    let _ = std::fs::remove_file(&tmp_mmap);

    // 2) Interleaved mid-bar funding in BOTH intrabar="tick" AND intrabar="magnifier"
    // Bar [0, 1000): funding at t=500. Limit buy hits at t=200 (BEFORE funding -> MUST pay funding)
    // vs limit buy hits at t=800 (AFTER funding -> MUST NOT pay funding)!
    let mut perp = make_spec("BTCUSDT", MarketKind::CryptoPerp, "USDT");
    perp.qty_step = 0.1;
    perp.min_qty = 0.1;
    perp.maker_fee = 0.0;
    perp.taker_fee = 0.0;
    for (buy_before_funding, is_mag) in [(true, false), (false, false), (true, true), (false, true)] {
        let mut cfg = EngineConfigRs::default();
        cfg.initial_capital = 100_000.0;
        cfg.currency = "USDT".to_string();
        cfg.event_mode = EventMode::Bars;
        cfg.intrabar_mode = if is_mag { IntrabarMode::Magnifier } else { IntrabarMode::Tick };
        let trig_price = if buy_before_funding { 95.0 } else { 90.0 };
        let mag_bars = vec![vec![
            SubBarRs { open_time_ns: t0 + 100, close_time_ns: t0 + 300, open: 100.0, high: 100.0, low: 95.0, close: 96.0, volume: 100.0, ..SubBarRs::default() },
            SubBarRs { open_time_ns: t0 + 700, close_time_ns: t0 + 900, open: 96.0, high: 96.0, low: 90.0, close: 91.0, volume: 100.0, ..SubBarRs::default() },
        ]];
        let bdata = Arc::new(BarMatrixData {
            n_bars: 1, n_syms: 1, specs: vec![perp.clone()],
            open_times_ns: vec![t0], close_times_ns: vec![t0 + 1_000], known_times_ns: vec![t0 + 1_000],
            session_ids: vec![739_252], daily_day_ids: vec![739_252],
            session_ends: vec![true], sym_session_ends: vec![true],
            raw_open: vec![100.0], raw_high: vec![100.0], raw_low: vec![90.0], raw_close: vec![91.0],
            raw_volume: vec![200.0], valid: vec![true], all_valid: true, is_multi_calendar: false,
            mark_open: None, mark_high: None, mark_low: None, mark_close: None,
            index_open: None, index_high: None, index_low: None, index_close: None,
            lower_limit: None, upper_limit: None, impact_vol: None, impact_adv: None,
            bar_open_times_ns: None, bar_close_times_ns: None,
            fx_rates: None, tax_fx_rates: None, margin_fx_rates: None, membership: None,
            corporate_actions: vec![vec![]],
            funding_events: vec![vec![FundingEventRs { symbol_idx: 0, time_ns: t0 + 500, rate: 0.01, mark_price: 100.0 }]],
            interest_days: HashMap::new(),
            magnifier_bars: if is_mag { mag_bars } else { vec![vec![]] },
        });
        let mut core = SimulationCore::new(
            vec![perp.clone()], cfg, false, false, true, false, t0 + 500,
            StrategyHooks::default(), CancelFlag::new(),
        ).unwrap();
        let mut lim = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 10.0);
        lim.limit_price = trig_price;
        lim.allow_same_bar_phase2 = true;
        lim.immediate_direct = true;
        core.submit_order_from_strategy(Some(&bdata), lim).unwrap();
        if is_mag {
            core.phase1_open(&bdata, 0).unwrap();
            core.phase2_intraday(&bdata, 0).unwrap();
            core.phase3_close(&bdata, 0).unwrap();
            let expected = if buy_before_funding { 10.0 } else { 0.0 };
            assert!((core.ledger.total_funding - expected).abs() < 1e-9,
                "magnifier buy_before={buy_before_funding}: expected funding {expected}, got {}", core.ledger.total_funding);
        } else {
            let f_ticks = vec![
                TickRecord { ts_ns: t0 + 200, price_a: 95.0, price_b: 95.0, ..Default::default() },
                TickRecord { ts_ns: t0 + 800, price_a: 90.0, price_b: 90.0, ..Default::default() },
            ];
            let p_mm = std::env::temp_dir().join(format!("talyx_s2_fund_{}_{}.mmap", std::process::id(), buy_before_funding as u8));
            talyx_quant_engine::event_clock::build_tick_mmap_from_records(&f_ticks, &p_mm, 0, 1).unwrap();
            let cell = CoreCell::new(core);
            let mut host = RustFnHost {
                core: &cell,
                on_bar_fn: |_: &CoreCell, _: usize| Ok(()),
                on_tick_fn: |_: &CoreCell, _: &TickRecord, _: &str| Ok(()),
                callbacks: Vec::new(),
                timers: Vec::new(),
            };
            run_bar_range(&cell, &bdata, &mut host, 0, 1, -1, Some(p_mm.to_string_lossy().into_owned()), None, false).unwrap();
            let _ = std::fs::remove_file(&p_mm);
            let expected = if buy_before_funding { 10.0 } else { 0.0 };
            let got = cell.borrow().ledger.total_funding;
            assert!((got - expected).abs() < 1e-9,
                "intrabar_tick buy_before={buy_before_funding}: expected funding {expected}, got {got}");
        }
    }

    // 3) Multi-symbol magnifier: Symbol A has sub-bars, Symbol B has NONE -> Symbol B still fills via OHLC fallback!
    let sp_a = make_spec("AAA", MarketKind::Us, "USD");
    let sp_b = make_spec("BBB", MarketKind::Us, "USD");
    let mut cfg_ms = EngineConfigRs::default();
    cfg_ms.initial_capital = 100_000.0;
    cfg_ms.intrabar_mode = IntrabarMode::Magnifier;
    let ms_data = BarMatrixData {
        n_bars: 1, n_syms: 2, specs: vec![sp_a.clone(), sp_b.clone()],
        open_times_ns: vec![t0], close_times_ns: vec![t0 + 1_000], known_times_ns: vec![t0 + 1_000],
        session_ids: vec![739_252, 739_252], daily_day_ids: vec![739_252],
        session_ends: vec![true], sym_session_ends: vec![true, true],
        raw_open: vec![100.0, 50.0], raw_high: vec![102.0, 55.0], raw_low: vec![99.0, 45.0], raw_close: vec![101.0, 52.0],
        raw_volume: vec![1000.0, 1000.0], valid: vec![true, true], all_valid: true, is_multi_calendar: false,
        mark_open: None, mark_high: None, mark_low: None, mark_close: None,
        index_open: None, index_high: None, index_low: None, index_close: None,
        lower_limit: None, upper_limit: None, impact_vol: None, impact_adv: None,
        bar_open_times_ns: None, bar_close_times_ns: None,
        fx_rates: None, tax_fx_rates: None, margin_fx_rates: None, membership: None,
        corporate_actions: vec![vec![], vec![]], funding_events: vec![vec![], vec![]],
        interest_days: HashMap::new(),
        magnifier_bars: vec![
            vec![SubBarRs { open_time_ns: t0 + 100, close_time_ns: t0 + 500, open: 100.0, high: 102.0, low: 99.0, close: 101.0, volume: 500.0, ..SubBarRs::default() }],
            vec![], // Symbol B has NO magnifier sub-bars on this bar!
        ],
    };
    let mut core_ms = SimulationCore::new(
        vec![sp_a, sp_b], cfg_ms, false, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    let mut lim_b = OrderRequest::new(1, OrderSide::Buy, OrderType::Limit, 10.0);
    lim_b.limit_price = 46.0;
    lim_b.allow_same_bar_phase2 = true;
    lim_b.immediate_direct = true;
    let oid_b = core_ms.submit_order_from_strategy(Some(&ms_data), lim_b).unwrap().unwrap().order_id;
    core_ms.phase1_open(&ms_data, 0).unwrap();
    core_ms.phase2_intraday(&ms_data, 0).unwrap();
    assert_eq!(core_ms.venue.find_order_by_id(oid_b).unwrap().status, OrderStatus::Filled);
    assert!((core_ms.ledger.net_qty_for_symbol(1) - 10.0).abs() < 1e-9);
}

#[test]
fn test_stage2_q2_12_tick_mark_index_etf_factor_base_margin_fx_and_dayroll_timer() {
    use talyx_quant_engine::types::{CorporateActionRs, OrderStatus, RefPriceEventRs, TimeInForce};

    let day1 = 1_735_689_600_000_000_000i64; // 2025-01-01T00:00:00Z
    let day2 = day1 + DAY_NS;

    // 1) Pure-tick Mark & Index channels: perp liquidation uses mark_events, index stop uses index_events (0 fallback warnings!)
    let mut perp = make_spec("BTCUSDT", MarketKind::CryptoPerp, "USDT");
    perp.qty_step = 0.1;
    perp.min_qty = 0.1;
    perp.leverage = 10.0;
    perp.maintenance_margin_rate = 0.05;
    let mut cfg_p = EngineConfigRs::default();
    cfg_p.initial_capital = 10_000.0;
    cfg_p.currency = "USDT".to_string();
    let mut core_p = SimulationCore::new(
        vec![perp.clone()], cfg_p, false, false, false, true, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    let mut aux_p = TickAuxData::empty(1);
    aux_p.mark_events[0].push(RefPriceEventRs { symbol_idx: 0, time_ns: day1 + 1_000, price: 100.0 });
    aux_p.index_events[0].push(RefPriceEventRs { symbol_idx: 0, time_ns: day1 + 1_000, price: 100.0 });
    aux_p.index_events[0].push(RefPriceEventRs { symbol_idx: 0, time_ns: day1 + 2_500, price: 94.0 }); // Triggers Index SL @ 95!
    core_p.set_tick_aux(aux_p);
    let mut sl_req = OrderRequest::new(0, OrderSide::Sell, OrderType::StopMarket, 10.0);
    sl_req.trigger_price = 95.0;
    sl_req.trigger_basis = TriggerBasis::Index;
    sl_req.reduce_only = true;
    sl_req.immediate_direct = true;
    core_p.ledger.positions[0].qty = 10.0;
    core_p.ledger.positions[0].avg_entry_price = 100.0;
    core_p.ledger.positions[0].last_valid_price = 100.0;
    core_p.ledger.recompute_active();
    let sl_id = core_p.submit_order_from_strategy(None, sl_req).unwrap().unwrap().order_id;
    let ticks_p = vec![
        TickRecord { ts_ns: day1 + 1_500, price_a: 99.0, price_b: 100.0, ..Default::default() },
        TickRecord { ts_ns: day1 + 3_000, price_a: 99.0, price_b: 100.0, ..Default::default() },
    ];
    let cell_p = CoreCell::new(core_p);
    let mut host_p = RustFnHost {
        core: &cell_p,
        on_bar_fn: |_: &CoreCell, _: usize| Ok(()),
        on_tick_fn: |_: &CoreCell, _: &TickRecord, _: &str| Ok(()),
        callbacks: Vec::new(),
        timers: Vec::new(),
    };
    run_tick_driver_windowed(&cell_p, TickSource::Slice(&ticks_p), &mut host_p, false, 300_000_000_000, None, None).unwrap();
    {
        let c = cell_p.borrow();
        assert_eq!(c.venue.find_order_by_id(sl_id).unwrap().status, OrderStatus::Filled);
        assert!(c.ledger.net_qty_for_symbol(0).abs() < 1e-9);
        assert!(c.warnings.iter().all(|w| w.code != "tick_stop_trigger_bar_fallback"));
    }

    // 2) Pure-tick factor-only ETF corporate actions (dividend_factor=0.98 inferred dividend + 0.5 split)
    let mut etf = make_spec("SPY", MarketKind::Us, "USD");
    etf.commission_rate = 0.0;
    etf.commission_min = 0.0;
    let mut core_e = SimulationCore::new(
        vec![etf], EngineConfigRs::default(), false, true, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    core_e.ledger.positions[0].qty = 100.0;
    core_e.ledger.positions[0].avg_entry_price = 100.0;
    core_e.ledger.positions[0].last_valid_price = 100.0;
    core_e.ledger.recompute_active();
    core_e.live_last[0] = 100.0;
    let ca_div = CorporateActionRs {
        symbol_idx: 0,
        ex_date: "2025-01-02".to_string(),
        ex_session_id: 739_253,
        ex_time_ns: day2,
        split_ratio: 1.0,
        cash_dividend: 0.0,
        dividend_factor: 0.98, // infers $2.00 dividend per share -> +$200 cash!
        source: "etf_factor".to_string(),
    };
    core_e.apply_corporate_action(None, 0, &ca_div, -1, day2).unwrap();
    assert!((core_e.ledger.cash - 100_200.0).abs() < 1e-9);
    assert!(core_e.warnings.iter().any(|w| w.code == "etf_inferred_dividend"));
    let ca_spl = CorporateActionRs {
        symbol_idx: 0,
        ex_date: "2025-01-03".to_string(),
        ex_session_id: 739_254,
        ex_time_ns: day2 + DAY_NS,
        split_ratio: 1.0,
        cash_dividend: 0.0,
        dividend_factor: 0.5, // infers 2:1 split -> 200 shares!
        source: "etf_factor".to_string(),
    };
    core_e.apply_corporate_action(None, 0, &ca_spl, -1, day2 + DAY_NS).unwrap();
    assert!((core_e.ledger.positions[0].qty - 200.0).abs() < 1e-9);
    assert!(core_e.warnings.iter().any(|w| w.code == "etf_inferred_split"));

    // 3) Base-currency MT5 CFD `margin_fx_cache` dynamically refreshes from live tick price
    let mut eurusd = make_mt5_gold_spec();
    eurusd.symbol = "EURUSD".to_string();
    eurusd.contract_multiplier = 100_000.0;
    eurusd.cfd_currency_base = "EUR".to_string();
    eurusd.cfd_currency_margin = "EUR".to_string();
    eurusd.cfd_currency_profit = "USD".to_string();
    eurusd.currency = "USD".to_string();
    let mut core_fx = SimulationCore::new(
        vec![eurusd], EngineConfigRs::default(), false, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    core_fx.process_tick_record(&TickRecord { ts_ns: day1 + 100, price_a: 1.0999, price_b: 1.1001, ..Default::default() }, false).unwrap();
    assert!((core_fx.margin_fx_cache[0] - 1.10).abs() < 1e-9);
    core_fx.process_tick_record(&TickRecord { ts_ns: day1 + 200, price_a: 1.2499, price_b: 1.2501, ..Default::default() }, false).unwrap();
    assert!((core_fx.margin_fx_cache[0] - 1.25).abs() < 1e-9);

    // 4) Implicit UTC day-roll runs BEFORE 00:00 Day 2 timer & stamps Day 1 daily point with Day 1 ts!
    let stock = make_spec("AAPL", MarketKind::Us, "USD");
    let mut cfg_t = EngineConfigRs::default();
    cfg_t.initial_capital = 100_000.0;
    let mut hooks_t = StrategyHooks::default();
    hooks_t.on_timer = true;
    let mut core_t = SimulationCore::new(
        vec![stock], cfg_t, false, false, false, false, 1i64 << 62, hooks_t, CancelFlag::new(),
    ).unwrap();
    core_t.schedule_timer(1, DAY_NS, day2); // Fires exactly at Day 2 00:00:00Z!
    let cell_t = CoreCell::new(core_t);
    struct TimerGfdHost<'a> { core_ref: &'a CoreCell, gfd_id: u64 }
    impl<'a> StrategyHost for TimerGfdHost<'a> {
        type Error = String;
        fn engine_error(msg: String) -> String { msg }
        fn on_bar_step(&mut self, _b: usize) -> Result<(), String> { Ok(()) }
        fn on_tick(&mut self, _r: &TickRecord, _s: &str) -> Result<(), String> { Ok(()) }
        fn on_trade(&mut self, _r: &TickRecord, _s: &str) -> Result<(), String> { Ok(()) }
        fn on_timer(&mut self, _t: u32, _f: i64) -> Result<(), String> {
            let mut c = self.core_ref.borrow_mut();
            let mut lim = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 1.0);
            lim.limit_price = 90.0;
            lim.tif = TimeInForce::Gfd;
            self.gfd_id = c.submit_order_from_strategy(None, lim)?.unwrap().order_id;
            Ok(())
        }
        fn on_aggregated_bar(&mut self, _r: u16, _b: &talyx_quant_engine::streaming::AggregatedBar, _s: &str) -> Result<(), String> { Ok(()) }
        fn on_callback(&mut self, _cb: talyx_quant_engine::engine::CallbackDispatch) -> Result<(), String> { Ok(()) }
    }
    let ticks_t = vec![
        TickRecord { ts_ns: day1 + 10_000, price_a: 100.0, price_b: 100.5, ..Default::default() },
        TickRecord { ts_ns: day2 + 10_000, price_a: 100.0, price_b: 100.5, ..Default::default() },
    ];
    let mut host_t = TimerGfdHost { core_ref: &cell_t, gfd_id: 0 };
    let out_t = run_tick_driver_windowed(&cell_t, TickSource::Slice(&ticks_t), &mut host_t, false, 300_000_000_000, None, None).unwrap();
    // Day 1 daily point MUST be stamped with Day 1's last tick (`day1 + 10_000`), NOT Day 2!
    assert_eq!(out_t.daily_times_ns[0], day1 + 10_000);
    // Day 2 GFD order placed in 00:00 Day 2 timer MUST still be alive (NOT expired as Day 1 close)!
    let gfd_ord = cell_t.borrow().venue.find_open_order(host_t.gfd_id).cloned();
    assert!(gfd_ord.is_some(), "Day 2 00:00 timer GFD order was prematurely expired by Day 1 close!");
}

#[test]
fn test_stage2_d05_d06_streaming_23_indicators_modify_position_bracket_trail_and_wf_snapshot() {
    use talyx_quant_engine::types::OrderStatus;

    // 1) D-05: Streaming RSI flat -> 50.0, EMA warmup non-finite -> NaN, plus wma/slope/adx/cci/volatility
    let mut ind = StreamingIndicatorEngine::new(1);
    ind.register("rsi".to_string(), "rsi", 3, 12, 26, 9, 2.0).unwrap();
    ind.register("ema".to_string(), "ema", 3, 12, 26, 9, 2.0).unwrap();
    ind.register("wma".to_string(), "wma", 3, 12, 26, 9, 2.0).unwrap();
    ind.register("slope".to_string(), "slope", 4, 12, 26, 9, 2.0).unwrap();
    ind.register("adx".to_string(), "adx", 3, 12, 26, 9, 2.0).unwrap();
    ind.register("cci".to_string(), "cci", 3, 12, 26, 9, 2.0).unwrap();
    ind.register("vol".to_string(), "volatility", 3, 12, 26, 9, 2.0).unwrap();
    ind.register_with_field("sma_h".to_string(), "sma", 2, 12, 26, 9, 2.0, "high").unwrap();
    // EMA warmup non-finite input must return NaN (never unready internal seed!)
    ind.update_price(0, 100.0, 1.0);
    ind.update_price(0, f64::NAN, 1.0);
    assert!(ind.value("ema", 0).is_nan());
    // Flat prices -> RSI must be 50.0 (neutral), NOT 100.0!
    for _ in 0..4 {
        ind.update_price(0, 100.0, 1.0);
    }
    assert!((ind.value("rsi", 0) - 50.0).abs() < 1e-12, "Flat RSI must be 50.0, got {}", ind.value("rsi", 0));

    // Exact math checks for wma, slope, cci, adx, volatility, field="high"
    let mut ind2 = StreamingIndicatorEngine::new(1);
    ind2.register("wma".to_string(), "wma", 3, 12, 26, 9, 2.0).unwrap();
    ind2.register("slope".to_string(), "slope", 4, 12, 26, 9, 2.0).unwrap();
    ind2.register("cci".to_string(), "cci", 3, 12, 26, 9, 2.0).unwrap();
    ind2.register("adx".to_string(), "adx", 3, 12, 26, 9, 2.0).unwrap();
    ind2.register("vol".to_string(), "volatility", 3, 12, 26, 9, 2.0).unwrap();
    ind2.register_with_field("sma_h".to_string(), "sma", 2, 12, 26, 9, 2.0, "high").unwrap();
    let series = [
        (10.0, 12.0, 9.0, 10.0),
        (11.0, 14.0, 10.0, 12.0),
        (13.0, 16.0, 12.0, 14.0),
        (15.0, 18.0, 14.0, 16.0),
        (17.0, 20.0, 16.0, 18.0),
        (19.0, 22.0, 18.0, 20.0),
    ];
    for &(o, h, l, c) in &series {
        ind2.update_ohlcv(0, o, h, l, c, 10.0, c * 10.0);
    }
    // Last 3 closes: [16, 18, 20] -> wma = (1*16 + 2*18 + 3*20)/6 = 112/6
    assert!((ind2.value("wma", 0) - 112.0 / 6.0).abs() < 1e-12);
    // Exact linear step +2.0/bar -> slope == 2.0
    assert!((ind2.value("slope", 0) - 2.0).abs() < 1e-12);
    // Pure uptrend -> ADX == 100.0 after 2*3 = 6 bars
    assert!((ind2.value("adx", 0) - 100.0).abs() < 1e-9);
    // Last 3 typical prices: 16, 18, 20 -> mu=18, mad=4/3 -> cci = (20-18)/(0.015 * 4/3) = 100.0
    assert!((ind2.value("cci", 0) - 100.0).abs() < 1e-12);
    // Volatility finite & positive
    assert!(ind2.value("vol", 0).is_finite() && ind2.value("vol", 0) > 0.0);
    // Last 2 highs: [20, 22] -> sma_h = 21.0
    assert!((ind2.value("sma_h", 0) - 21.0).abs() < 1e-12);

    // 2) D-06: modify_position atomic create/modify/cancel + NET position close cancels risk orders + bracket trailing
    let stock = make_spec("AAPL", MarketKind::Us, "USD");
    let mut core = SimulationCore::new(
        vec![stock], EngineConfigRs::default(), false, false, false, false, 1i64 << 62,
        StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    core.event_ns = 1_000;
    core.live_bids[0] = 100.0;
    core.live_asks[0] = 100.0;
    core.live_last[0] = 100.0;
    // Open 10 shares via bracket with trail_offset = 5.0
    let mut br = OrderRequest::new(0, OrderSide::Buy, OrderType::Market, 10.0);
    br.trail_offset = 5.0;
    br.take_profit = 120.0;
    br.immediate_direct = true;
    let br_ord = core.submit_order_from_strategy(None, br).unwrap().unwrap();
    core.try_fill_order(None, br_ord.order_id, -1, 100.0, 2, false, false, false, None).unwrap();
    let sl_id_init = core.ledger.positions[0].sl_order_id;
    let tp_id_init = core.ledger.positions[0].tp_order_id;
    assert!(sl_id_init > 0 && tp_id_init > 0);
    let sl_ord = core.venue.find_open_order(sl_id_init).unwrap();
    assert_eq!(sl_ord.order_type, OrderType::TrailingStop);
    assert!((sl_ord.trigger_price - 95.0).abs() < 1e-9);
    // Replace TrailingStop SL with fixed SL=92.0 and modify TP=125.0 atomically
    assert!(core.modify_position_from_strategy(None, Some(0), None, None, Some(92.0), Some(125.0), None).unwrap());
    core.drain_strategy_commands(false).unwrap();
    let sl_id_new = core.ledger.positions[0].sl_order_id;
    let tp_id_new = core.ledger.positions[0].tp_order_id;
    assert_ne!(sl_id_new, sl_id_init);
    assert_eq!(tp_id_new, tp_id_init);
    let sl_fixed = core.venue.find_open_order(sl_id_new).unwrap();
    let tp_mod = core.venue.find_open_order(tp_id_new).unwrap();
    assert_eq!(sl_fixed.order_type, OrderType::StopMarket);
    assert!((sl_fixed.trigger_price - 92.0).abs() < 1e-9);
    assert!((tp_mod.trigger_price - 125.0).abs() < 1e-9);
    assert!(sl_fixed.oco_group > 0 && sl_fixed.oco_group == tp_mod.oco_group);

    // 3) Q2-14: Snapshot persists peak_bar_equity, intraday_max_dd, margin_interest_charged_session, tax_notes,
    //    and restore_protective_orders merges restored orders into all_orders without wiping pre-existing orders!
    core.ledger.peak_bar_equity = 125_000.0;
    core.ledger.intraday_max_dd = -0.15;
    core.margin_interest_charged_session = 739_252;
    core.venue.tax_notes.insert(99, (739_252, 50_000.0, 50.0));
    let snap = core.snapshot_state();
    let json = serde_json::to_string(&snap).unwrap();
    let snap_back: talyx_quant_engine::types::PortfolioSnapshot = serde_json::from_str(&json).unwrap();
    let mut core2 = SimulationCore::new(
        vec![make_spec("AAPL", MarketKind::Us, "USD")], EngineConfigRs::default(),
        false, false, false, false, 1i64 << 62, StrategyHooks::default(), CancelFlag::new(),
    ).unwrap();
    let mut on_start_ord = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 1.0);
    on_start_ord.limit_price = 50.0;
    on_start_ord.immediate_direct = true;
    let pre_id = core2.submit_order_from_strategy(None, on_start_ord).unwrap().unwrap().order_id;
    core2.restore_snapshot(snap_back).unwrap();
    assert!((core2.ledger.peak_bar_equity - 125_000.0).abs() < 1e-9);
    assert!((core2.ledger.intraday_max_dd - (-0.15)).abs() < 1e-9);
    assert_eq!(core2.margin_interest_charged_session, 739_252);
    assert!(core2.venue.tax_notes.contains_key(&99));
    // Both pre-existing on_start order AND restored protective SL/TP orders are alive and indexed!
    assert!(core2.venue.find_open_order(pre_id).is_some());
    assert!(core2.venue.find_order_by_id(sl_id_new).is_some());
    assert_eq!(core2.venue.find_open_order(sl_id_new).unwrap().status, OrderStatus::Open);
}

#[test]
fn test_rev1_remediation_trailing_entry_warmup_isolation_trade_limit_and_defaults() {
    use talyx_quant_engine::bar_data::SubBarRs;
    use talyx_quant_engine::rules::round_qty;
    use talyx_quant_engine::types::{CorporateActionRs, EventMode, IntrabarMode, OrderStatus};

    let day1 = 1_735_689_600_000_000_000i64; // 2025-01-01T00:00:00Z
    let day2 = day1 + DAY_NS;
    let day3 = day2 + DAY_NS;

    // 1. Entry OrderType::TrailingStop (non-reduce-only, NO bracket SL/TP) MUST NOT spawn an unrequested child!
    {
        let mut stock = make_spec("AAPL", MarketKind::Us, "USD");
        stock.min_qty = 1.0;
        stock.qty_step = 1.0;
        let mut core = SimulationCore::new(
            vec![stock],
            EngineConfigRs::default(),
            false,
            false,
            false,
            false,
            1i64 << 62,
            StrategyHooks::default(),
            CancelFlag::new(),
        )
        .unwrap();
        core.event_ns = day1;
        let mut req = OrderRequest::new(0, OrderSide::Buy, OrderType::TrailingStop, 10.0);
        req.trail_offset = 5.0;
        req.reduce_only = false;
        req.immediate_direct = true;
        let ord = core.submit_order_from_strategy(None, req).unwrap().unwrap();
        core.try_fill_order(None, ord.order_id, -1, 105.0, 2, false, false, false, None)
            .unwrap();
        assert!((core.ledger.positions[0].qty - 10.0).abs() < 1e-9);
        assert!(
            core.venue.open_orders_slice().is_empty(),
            "Entry TrailingStop spawned unexpected child order(s): {:?}",
            core.venue.open_orders_slice()
        );
        assert_eq!(core.ledger.positions[0].sl_order_id, 0);
    }

    // 2. InstrumentSpecRs::default() MT5_CFD honors cfd_spread_points & JSON-serializes cleanly
    {
        let mut cfd = InstrumentSpecRs::default();
        cfd.symbol = "XAUUSD".to_string();
        cfd.market = MarketKind::Mt5Cfd;
        cfd.contract_multiplier = 100.0;
        cfd.cfd_spread_points = 40.0;
        cfd.cfd_point = 0.01;
        cfd.cfd_chart_mode = "bid".to_string();
        let json = serde_json::to_string(&cfd).unwrap();
        let cfd_rt: InstrumentSpecRs = serde_json::from_str(&json).unwrap();
        let (ep, sp, _) = execution_price(&cfd_rt, OrderSide::Buy, 2000.0, 1.0, 0.0, 0.0, false, 1.0, false);
        assert!((ep - 2000.40).abs() < 1e-12, "Default MT5 spec must honor cfd_spread_points, got {ep}");
        assert!((sp - 40.0).abs() < 1e-12);
        // Explicit 0.0 override still overrides to zero spread
        let mut cfd0 = cfd_rt;
        cfd0.half_spread_abs = 0.0;
        let (ep0, sp0, _) = execution_price(&cfd0, OrderSide::Buy, 2000.0, 1.0, 0.0, 0.0, false, 1.0, false);
        assert_eq!(ep0, 2000.0);
        assert_eq!(sp0, 0.0);
    }

    // 3. MT5 round_qty volume_max fallback when qty_step == 0.0 uses min_qty grid (NOT hardcoded 0.01)
    {
        let mut mt5 = make_mt5_gold_spec();
        mt5.min_qty = 0.1;
        mt5.qty_step = 0.0;
        mt5.volume_max = 0.95;
        let (q, r) = round_qty(&mt5, 2.0, false, 0.0, OrderSide::Buy);
        assert!(r.is_none());
        assert!((q - 0.9).abs() < 1e-12, "Expected 0.9 on min_qty=0.1 grid, got {q}");
    }

    // 4. Trade-tick (is_real_quote=false) resting Limit on MT5_CFD with synthetic spread & limit_through_ticks=1
    {
        let mut cfd = make_mt5_gold_spec();
        cfd.contract_multiplier = 1.0;
        cfd.min_qty = 1.0;
        cfd.qty_step = 1.0;
        cfd.price_tick = 0.01;
        cfd.half_spread_abs = 0.50; // full_spread = 1.0 on bid chart
        cfd.cfd_chart_mode = "bid".to_string();
        cfd.limit_through_ticks = 1; // barrier = 0.01
        let mut cfg = EngineConfigRs::default();
        cfg.initial_capital = 100_000.0;
        cfg.event_mode = EventMode::Trades;
        let mut core = SimulationCore::new(
            vec![cfd],
            cfg,
            false,
            false,
            false,
            false,
            1i64 << 62,
            StrategyHooks::default(),
            CancelFlag::new(),
        )
        .unwrap();
        // Establish initial market @ 105.0 (ask = 106.0)
        core.process_tick_record(
            &TickRecord { ts_ns: day1 + 1_000, price_a: 105.0, price_b: 10.0, kind: 1, ..Default::default() },
            false,
        )
        .unwrap();
        let mut lim = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 1.0);
        lim.limit_price = 100.0;
        core.submit_order_from_strategy(None, lim).unwrap();
        core.drain_strategy_commands(false).unwrap();
        // Tick @ 99.5 -> effective ask = 100.5 > 100.0: MUST NOT fill!
        core.process_tick_record(
            &TickRecord { ts_ns: day1 + 2_000, price_a: 99.5, price_b: 10.0, kind: 1, ..Default::default() },
            false,
        )
        .unwrap();
        assert!(core.fills.is_empty());
        // Tick @ 98.5 -> effective ask = 99.5 <= 99.99: MUST fill at EXACT limit_price = 100.0!
        core.process_tick_record(
            &TickRecord { ts_ns: day1 + 3_000, price_a: 98.5, price_b: 10.0, kind: 1, ..Default::default() },
            false,
        )
        .unwrap();
        assert_eq!(core.fills.len(), 1, "Trade-tick resting Limit on MT5_CFD failed to fill!");
        assert!((core.fills[0].price - 100.0).abs() < 1e-9, "Got {}", core.fills[0].price);
    }

    // 5. WarmupIsolationStash preserves prev_session_id, ticks_processed, timers & suppresses warmup timers (zero duplicate MT5 swap!)
    {
        let mut cfd = make_mt5_gold_spec();
        cfd.half_spread_abs = 0.0;
        cfd.cfd_swap_mode = 1; // points
        cfd.cfd_swap_long = -10.0;
        cfd.cfd_swap_rollover_3days = 3;
        let mut cfg = EngineConfigRs::default();
        cfg.initial_capital = 100_000.0;
        cfg.event_mode = EventMode::Quotes;
        cfg.swap_enabled = true;
        let mut hooks = StrategyHooks::default();
        hooks.on_timer = true;
        let mut core = SimulationCore::new(
            vec![cfd],
            cfg,
            false,
            false,
            false,
            false,
            1i64 << 62,
            hooks,
            CancelFlag::new(),
        )
        .unwrap();
        // Carried Window 1 state: Long 1.0 lot held through Day 2 (prev_session_id = day2_ord)
        let day2_ord = (day2.div_euclid(DAY_NS) + 719_163) as i32;
        core.ledger.positions[0].qty = 1.0;
        core.ledger.positions[0].avg_entry_price = 2000.0;
        core.ledger.positions[0].last_valid_price = 2000.0;
        core.ledger.recompute_active();
        core.prev_session_id[0] = day2_ord;
        core.schedule_timer(1, DAY_NS, day1 + 5_000); // Due during warmup if not suppressed!
        let cell = CoreCell::new(core);
        let mut host = RustFnHost {
            core: &cell,
            on_bar_fn: |_: &CoreCell, _: usize| Ok(()),
            on_tick_fn: |_: &CoreCell, _: &TickRecord, _: &str| Ok(()),
            callbacks: Vec::new(),
            timers: Vec::new(),
        };
        // Warmup over Day 1 -> Day 2
        cell.borrow_mut().begin_warmup_isolation();
        let warm_ticks = vec![
            TickRecord { ts_ns: day1 + 1_000, price_a: 1990.0, price_b: 1990.0, ..Default::default() },
            TickRecord { ts_ns: day1 + 10_000, price_a: 1995.0, price_b: 1995.0, ..Default::default() },
        ];
        run_tick_driver_windowed(&cell, TickSource::Slice(&warm_ticks), &mut host, false, 300_000_000_000, None, None).unwrap();
        cell.borrow_mut().end_warmup_isolation();
        // Zero timers fired during warmup, prev_session_id restored to day2_ord, ticks_processed == 0!
        assert!(host.timers.is_empty(), "Timers MUST NOT fire during tick warmup!");
        assert_eq!(cell.borrow().prev_session_id[0], day2_ord);
        assert_eq!(cell.borrow().ticks_processed, 0);
        // Window 2 OOS on Day 2 MUST NOT charge a duplicate Day 1 -> Day 2 rollover swap!
        let oos_ticks = vec![
            TickRecord { ts_ns: day2 + 1_000, price_a: 2000.0, price_b: 2000.0, ..Default::default() },
            TickRecord { ts_ns: day3 + 1_000, price_a: 2000.0, price_b: 2000.0, ..Default::default() },
        ];
        run_tick_driver_windowed(&cell, TickSource::Slice(&oos_ticks), &mut host, false, 300_000_000_000, None, None).unwrap();
        // Exactly ONE Day 2 -> Day 3 swap (1 rollover day: Thursday -> Friday? 2025-01-02 Thu -> 2025-01-03 Fri = 1 day -> -10 * 0.01 * 100 = -10.0)
        assert!(
            (cell.borrow().ledger.total_swap - 10.0).abs() < 1e-9,
            "Expected exactly 1 day swap (10.0), got {}",
            cell.borrow().ledger.total_swap
        );
    }

    // 6. Magnifier `advance_price_segment` respects `o.activate_time_ns > now_ns`!
    {
        let stock = make_spec("AAPL", MarketKind::Us, "USD");
        let mut cfg = EngineConfigRs::default();
        cfg.initial_capital = 100_000.0;
        cfg.intrabar_mode = IntrabarMode::Magnifier;
        cfg.latency_ns = 500;
        let bdata = BarMatrixData {
            n_bars: 1,
            n_syms: 1,
            specs: vec![stock.clone()],
            open_times_ns: vec![day1],
            close_times_ns: vec![day1 + 1_000],
            known_times_ns: vec![day1 + 1_000],
            session_ids: vec![739_252],
            daily_day_ids: vec![739_252],
            session_ends: vec![true],
            sym_session_ends: vec![true],
            raw_open: vec![100.0],
            raw_high: vec![102.0],
            raw_low: vec![90.0],
            raw_close: vec![101.0],
            raw_volume: vec![1000.0],
            valid: vec![true],
            all_valid: true,
            is_multi_calendar: false,
            mark_open: None, mark_high: None, mark_low: None, mark_close: None,
            index_open: None, index_high: None, index_low: None, index_close: None,
            lower_limit: None, upper_limit: None, impact_vol: None, impact_adv: None,
            bar_open_times_ns: None, bar_close_times_ns: None,
            fx_rates: None, tax_fx_rates: None, margin_fx_rates: None, membership: None,
            corporate_actions: vec![vec![]],
            funding_events: vec![vec![]],
            interest_days: HashMap::new(),
            magnifier_bars: vec![vec![
                // Sub-bar 0 [100, 300] dips to 90.0 BEFORE order activate_time_ns=500!
                SubBarRs { open_time_ns: day1 + 100, close_time_ns: day1 + 300, open: 100.0, high: 100.0, low: 90.0, close: 101.0, volume: 500.0, ..SubBarRs::default() },
                // Sub-bar 1 [600, 900] stays above 101.0 AFTER activate_time_ns=500!
                SubBarRs { open_time_ns: day1 + 600, close_time_ns: day1 + 900, open: 101.0, high: 102.0, low: 100.5, close: 101.0, volume: 500.0, ..SubBarRs::default() },
            ]],
        };
        let mut core = SimulationCore::new(
            vec![stock],
            cfg,
            false,
            false,
            false,
            false,
            1i64 << 62,
            StrategyHooks::default(),
            CancelFlag::new(),
        )
        .unwrap();
        core.event_ns = day1;
        let mut lim = OrderRequest::new(0, OrderSide::Buy, OrderType::Limit, 1.0);
        lim.limit_price = 95.0;
        lim.allow_same_bar_phase2 = true;
        lim.immediate_direct = true;
        let oid = core.submit_order_from_strategy(Some(&bdata), lim).unwrap().unwrap().order_id;
        core.phase1_open(&bdata, 0).unwrap();
        core.phase2_intraday(&bdata, 0).unwrap();
        assert!(
            core.fills.is_empty() && core.venue.find_open_order(oid).unwrap().status == OrderStatus::Open,
            "Magnifier filled order BEFORE activate_time_ns!"
        );
    }

    // 7. process_tick_record_with_bar sanitizes NaN / negative trade size before streaming indicators & history_buf
    {
        let stock = make_spec("AAPL", MarketKind::Us, "USD");
        let mut core = SimulationCore::new(
            vec![stock],
            EngineConfigRs::default(),
            false,
            false,
            false,
            false,
            1i64 << 62,
            StrategyHooks::default(),
            CancelFlag::new(),
        )
        .unwrap();
        core.stream_indicators.register("vsma".to_string(), "volume_sma", 2, 12, 26, 9, 2.0).unwrap();
        core.stream_indicators.register("obv".to_string(), "obv", 1, 12, 26, 9, 2.0).unwrap();
        core.process_tick_record(
            &TickRecord { ts_ns: day1 + 1_000, price_a: 100.0, price_b: 10.0, kind: 1, ..Default::default() },
            true,
        ).unwrap();
        core.process_tick_record(
            &TickRecord { ts_ns: day1 + 2_000, price_a: 105.0, price_b: f64::NAN, kind: 1, ..Default::default() },
            true,
        ).unwrap();
        assert!((core.stream_indicators.value("vsma", 0) - 5.0).abs() < 1e-12);
        assert!(core.stream_indicators.value("obv", 0).is_finite());
        assert_eq!(core.history_buf.volumes(0, 2), vec![10.0, 0.0]);
    }

    // 8. ETF factor-only corporate action warnings use aligned severities ("strong" / "warn")
    {
        let etf = make_spec("SPY", MarketKind::Us, "USD");
        let mut core = SimulationCore::new(
            vec![etf],
            EngineConfigRs::default(),
            false,
            true,
            false,
            false,
            1i64 << 62,
            StrategyHooks::default(),
            CancelFlag::new(),
        )
        .unwrap();
        core.live_last[0] = 100.0;
        let ca_div = CorporateActionRs {
            symbol_idx: 0, ex_date: "2025-01-02".to_string(), ex_session_id: 739_253,
            ex_time_ns: day2, split_ratio: 1.0, cash_dividend: 0.0, dividend_factor: 0.98,
            source: "etf_factor".to_string(),
        };
        core.apply_corporate_action(None, 0, &ca_div, -1, day2).unwrap();
        let w = core.warnings.iter().find(|w| w.code == "etf_inferred_dividend").unwrap();
        assert_eq!(w.severity, "strong");
    }
}

#[test]
fn test_tw_market_rules_limits_commission_tax_and_margin_hook() {
    use talyx_quant_engine::rules::{
        allowed_position_modes, can_fill_bar, capital_model_for, commission_and_tax,
        has_stock_margin_close_hook, is_t_plus_1, ordinal_from_iso, round_qty, tick_size,
    };
    use talyx_quant_engine::types::{
        CapitalModel, PositionMode, TaxScheduleRow, TickBandRs, TickSchedulePhaseRs,
    };

    assert_eq!(MarketKind::parse("TW").unwrap(), MarketKind::Tw);
    assert_eq!(MarketKind::Tw.as_str(), "TW");
    assert_eq!(allowed_position_modes(MarketKind::Tw), &[PositionMode::Net]);
    assert!(has_stock_margin_close_hook(MarketKind::Tw));

    let mut tw = make_spec("TW:2330.TW", MarketKind::Tw, "TWD");
    tw.min_qty = 1000.0;
    tw.qty_step = 1000.0;
    tw.odd_lot_sell_only = true;
    tw.odd_lot_sell_all = true;
    tw.sell_after_trading_days = 0;
    tw.commission_rate = 0.001425;
    tw.commission_min = 20.0;
    tw.stamp_duty_enabled = true;
    tw.tax_currency = "TWD".to_string();
    tw.tax_schedule = vec![TaxScheduleRow {
        start_ord: ordinal_from_iso("1900-01-01").unwrap(),
        end_ord: None,
        buy_rate: 0.0,
        sell_rate: 0.003,
        has_rounding: false,
        rounding_unit: None,
    }];
    tw.tick_schedule = vec![
        TickSchedulePhaseRs {
            start_ord: None,
            end_ord: ordinal_from_iso("2027-07-04"),
            inclusive_upper: false,
            bands: vec![
                TickBandRs { up_to: Some(10.0), increment: 0.01 },
                TickBandRs { up_to: Some(50.0), increment: 0.05 },
                TickBandRs { up_to: Some(100.0), increment: 0.1 },
                TickBandRs { up_to: Some(500.0), increment: 0.5 },
                TickBandRs { up_to: Some(1000.0), increment: 1.0 },
                TickBandRs { up_to: None, increment: 5.0 },
            ],
        },
        TickSchedulePhaseRs {
            start_ord: ordinal_from_iso("2027-07-05"),
            end_ord: None,
            inclusive_upper: false,
            bands: vec![
                TickBandRs { up_to: Some(10.0), increment: 0.01 },
                TickBandRs { up_to: Some(50.0), increment: 0.05 },
                TickBandRs { up_to: Some(100.0), increment: 0.1 },
                TickBandRs { up_to: Some(500.0), increment: 0.5 },
                TickBandRs { up_to: None, increment: 1.0 },
            ],
        },
    ];

    assert!(!is_t_plus_1(&tw));
    assert_eq!(capital_model_for(&tw, false), CapitalModel::Cash);
    assert_eq!(capital_model_for(&tw, true), CapitalModel::StockMargin);

    let pre = ordinal_from_iso("2027-07-04").unwrap();
    let post = ordinal_from_iso("2027-07-05").unwrap();
    assert!((tick_size(&tw, 1000.0, pre) - 5.0).abs() < 1e-12);
    assert!((tick_size(&tw, 1000.0, post) - 1.0).abs() < 1e-12);
    assert!((tick_size(&tw, 999.0, pre) - 1.0).abs() < 1e-12);

    // Commission & sell-only 0.3% STT
    let (buy_fee, buy_tax) = commission_and_tax(&tw, OrderSide::Buy, 1000.0, 2000.0, pre, false, 1.0);
    assert!((buy_fee - 2850.0).abs() < 1e-9);
    assert_eq!(buy_tax, 0.0);
    let (sell_fee, sell_tax) = commission_and_tax(&tw, OrderSide::Sell, 1000.0, 2000.0, pre, false, 1.0);
    assert!((sell_fee - 2850.0).abs() < 1e-9);
    assert!((sell_tax - 6000.0).abs() < 1e-9);
    let (min_fee, _) = commission_and_tax(&tw, OrderSide::Buy, 1000.0, 10.0, pre, false, 1.0);
    assert!((min_fee - 20.0).abs() < 1e-9);

    // Board lot & odd-lot full close
    assert_eq!(round_qty(&tw, 500.0, false, 0.0, OrderSide::Buy), (0.0, Some("below_min_lot")));
    assert_eq!(round_qty(&tw, 2500.0, false, 0.0, OrderSide::Buy), (2000.0, None));
    assert_eq!(round_qty(&tw, 20.0, false, 20.0, OrderSide::Sell), (20.0, None));

    // Limit-up / limit-down gating in can_fill_bar; NaN limits (ETF) bypass gating
    assert_eq!(
        can_fill_bar(&tw, OrderSide::Buy, false, true, 2270.0, 2270.0, 2270.0, 2270.0, 1000.0, 2270.0, 1860.0, 2270.0, 1),
        Err("limit_up")
    );
    assert_eq!(
        can_fill_bar(&tw, OrderSide::Sell, false, true, 1860.0, 1860.0, 1860.0, 1860.0, 1000.0, 1860.0, 1860.0, 2270.0, 1),
        Err("limit_down")
    );
    assert!(
        can_fill_bar(&tw, OrderSide::Buy, false, true, 100.0, 115.0, 99.0, 115.0, 1000.0, 115.0, f64::NAN, f64::NAN, 1).is_ok()
    );
}
