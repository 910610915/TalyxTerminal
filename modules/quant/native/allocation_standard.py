"""TALYX standard allocation settings (exact 42-field closure: 10 primary + advanced collapse, 15 legacy items removed).

Primary (10 controls -> 13 fields):
  pool (no proxy; versionId replaces runId), currency, objective (7 primary + 7 advanced),
  risk_measure, covariance (default ledoit_wolf), lookback, frequency (weekly/monthly/quarterly/yearly),
  min_weight, max_weight, benchmark, costs (with Strategies=0 bps), risk_free, risk_free_pct.

Advanced collapse (19 kept + 2 new):
  budget (risk_budget), risk_aversion (max_utility), ew_half_life (ew covariance),
  expected_returns, min_return (min_risk), confidence (cvar_beta/cdar_beta),
  l1, l2, long_cap, short_cap, net, group_limits (no count column), max_turnover (8 convex),
  max_tracking, risk_cap_measure, risk_cap, cost_aware (4 objectives),
  distance, linkage, align, capital.
"""
import talyx_quant as q

# ── Primary (Asset pool & Rebalance & Core objective) ─────────────────────────
pool = q.table(
    "pool",
    [],
    columns=["ticker", "group", "currency", "from", "kind", "versionId"],
    label="Assets",
    group="Asset pool",
    help="Market instruments and immutable strategy_returns snapshot versions with their group",
)
currency = q.param("currency", "USD", label="Currency", group="Asset pool")
align = q.choice(
    "align",
    "auto",
    [("auto", "Auto (weekly for cross-timezone)"), ("common", "Daily"), ("weekly", "Weekly (W-FRI)"), ("monthly", "Monthly")],
    label="Align",
    group="Advanced",
)

objective = q.choice(
    "objective",
    "min_risk",
    [
        # 7 Primary methods
        ("equal_weight", "Equal weight"),
        ("inverse_volatility", "Inverse volatility"),
        ("min_risk", "Minimum risk"),
        ("max_ratio", "Maximum ratio"),
        ("risk_parity", "Risk parity"),
        ("hrp", "Hierarchical risk parity"),
        ("benchmark_tracking", "Benchmark tracking"),
        # 7 Advanced methods
        ("max_utility", "Maximum utility"),
        ("max_return", "Maximum return"),
        ("risk_budget", "Risk budget by group"),
        ("max_diversification", "Maximum diversification"),
        ("herc", "Hierarchical equal risk contribution"),
        ("nco", "Nested clusters"),
        ("schur", "Schur complementary"),
    ],
    label="Objective",
    group="Objective",
)
risk_measure = q.choice(
    "risk_measure",
    "variance",
    [
        ("variance", "Variance"),
        ("standard_deviation", "Standard deviation"),
        ("cvar", "CVaR"),
        ("max_drawdown", "Max drawdown"),
        ("cdar", "CDaR"),
        ("semi_deviation", "Semi deviation"),
        ("semi_variance", "Semi variance"),
        ("mean_absolute_deviation", "Mean absolute deviation"),
        ("evar", "EVaR"),
        ("worst_realization", "Worst realization"),
        ("average_drawdown", "Average drawdown"),
        ("edar", "EDaR"),
        ("first_lower_partial_moment", "First lower partial moment"),
        ("ulcer_index", "Ulcer index"),
        ("gini_mean_difference", "Gini mean difference"),
    ],
    label="Risk measure",
    group="Objective",
)
covariance = q.choice(
    "covariance",
    "ledoit_wolf",
    [
        ("ledoit_wolf", "Ledoit-Wolf shrinkage"),
        ("empirical", "Sample"),
        ("ew", "Exponentially weighted"),
        ("denoise", "Denoised"),
        ("oas", "Oracle approximating shrinkage"),
        ("shrunk", "Shrunk"),
        ("gerber", "Gerber"),
        ("detone", "Detoned"),
        ("graphical_lasso", "Graphical lasso"),
        ("geodesic", "Geodesic shrinkage"),
    ],
    label="Covariance",
    group="Risk estimate",
)
lookback = q.param("lookback", 252, min=20, max=2520, label="Lookback", group="Risk estimate", help="Trading days before each rebalance")
frequency = q.choice(
    "frequency",
    "monthly",
    [("weekly", "Weekly"), ("monthly", "Monthly"), ("quarterly", "Quarterly"), ("yearly", "Yearly")],
    label="Rebalance",
    group="Rebalance",
)
min_weight = q.param("min_weight", "", label="Each asset, at least", group="Limits")
max_weight = q.param("max_weight", "", label="Each asset, at most", group="Limits")
benchmark = q.param(
    "benchmark",
    "",
    label="Benchmark",
    group="Run settings",
    help="Blank uses equal weight; or enter symbols with weights, e.g. SPY 60%, IEF 40%",
)
costs = q.table(
    "costs",
    [
        {"group": "Strategies", "bps": 0.0},
        {"group": "Stocks", "bps": 5.0},
        {"group": "Funds", "bps": 5.0},
        {"group": "Bonds", "bps": 5.0},
        {"group": "Crypto", "bps": 10.0},
        {"group": "Commodities", "bps": 10.0},
        {"group": "Other", "bps": 10.0},
    ],
    columns=["group", "bps"],
    label="Costs by group",
    group="Costs by group",
)
risk_free = q.choice(
    "risk_free",
    "zero",
    [("tbill", "13-week T-bill"), ("fixed", "Fixed"), ("zero", "Zero")],
    label="Risk-free",
    group="Run settings",
)
risk_free_pct = q.param("risk_free_pct", 4.0, min=-5.0, max=50.0, label="Rate", group="Run settings", show_if={"risk_free": "fixed"})

# ── Advanced collapse ─────────────────────────────────────────────────────────
budget = q.table("budget", [], columns=["group", "share"], label="Risk shares", group="Advanced", show_if={"objective": "risk_budget"})
risk_aversion = q.param("risk_aversion", 1.0, min=0.01, max=100.0, label="Risk aversion", group="Advanced", show_if={"objective": "max_utility"})
ew_half_life = q.param("ew_half_life", 40, min=2, max=500, label="EW half-life (trading days)", group="Advanced", show_if={"covariance": "ew"})
expected_returns = q.choice(
    "expected_returns",
    "historical",
    [("historical", "Historical"), ("shrunk", "Shrunk"), ("equilibrium", "Equilibrium")],
    label="Expected returns",
    group="Advanced",
    show_if={"objective": ["max_ratio", "max_utility", "max_return", "min_risk"]},
)
min_return = q.param("min_return", "", label="Return at least (% / yr)", group="Advanced", show_if={"objective": "min_risk"})
confidence = q.param(
    "confidence",
    95.0,
    min=50.0,
    max=99.9,
    label="Confidence (%)",
    group="Advanced",
    show_if={"objective": ["min_risk", "max_ratio", "max_utility", "max_return", "risk_parity", "risk_budget"]},
)
l1 = q.param("l1", 0.0, min=0.0, label="L1", group="Advanced")
l2 = q.param("l2", 0.0, min=0.0, label="L2", group="Advanced")
long_cap = q.param("long_cap", 100.0, min=0.0, label="Long cap (%)", group="Advanced")
short_cap = q.param("short_cap", 0.0, min=0.0, label="Short cap (%)", group="Advanced")
borrow_pct = q.param(
    "borrow_pct",
    0.3,
    min=0.0,
    max=100.0,
    label="Short borrow rate (%/yr)",
    group="Advanced",
    help="Annualized borrow fee for non-perpetual shorts; perpetuals settle via funding rates instead",
)
margin_interest_pct = q.param(
    "margin_interest_pct",
    6.0,
    min=0.0,
    max=100.0,
    label="Margin interest (%/yr)",
    group="Advanced",
    help="Annualized interest rate on borrowed cash when non-perpetual long exposure exceeds 100%",
)
include_funding = q.param(
    "include_funding",
    True,
    label="Include perpetual funding",
    group="Run settings",
    help="Apply historical perpetual funding rate settlements to daily returns",
)
net = q.param("net", 100.0, label="Net exposure (%)", group="Advanced")
group_limits = q.table("group_limits", [], columns=["group", "max", "min"], label="By group", group="Advanced")
max_turnover = q.param("max_turnover", "", label="Portfolio turnover cap (%)", group="Advanced")
max_tracking = q.param("max_tracking", "", label="Tracking error cap (% / yr)", group="Advanced")
risk_cap_measure = q.choice(
    "risk_cap_measure",
    "cvar",
    [
        ("variance", "Variance"),
        ("standard_deviation", "Standard deviation"),
        ("cvar", "CVaR"),
        ("cdar", "CDaR"),
        ("max_drawdown", "Max drawdown"),
        ("semi_deviation", "Semi deviation"),
    ],
    label="Risk cap measure",
    group="Advanced",
)
risk_cap = q.param("risk_cap", "", label="Risk cap", group="Advanced")
cost_aware = q.param(
    "cost_aware",
    False,
    label="Cost-aware",
    group="Advanced",
    show_if={"objective": ["max_ratio", "max_utility", "max_return", "max_diversification"]},
)
distance = q.choice(
    "distance",
    "pearson",
    [
        ("pearson", "Pearson"),
        ("kendall", "Kendall"),
        ("spearman", "Spearman"),
        ("covariance", "Covariance"),
        ("mutual_information", "Mutual information"),
    ],
    label="Distance",
    group="Advanced",
    show_if={"objective": ["hrp", "herc", "nco", "schur"]},
)
linkage = q.choice(
    "linkage",
    "ward",
    [("ward", "Ward"), ("single", "Single"), ("complete", "Complete"), ("average", "Average")],
    label="Linkage",
    group="Advanced",
    show_if={"objective": ["hrp", "herc", "nco", "schur"]},
)
capital = q.param("capital", 1000000.0, min=0.0, label="Capital", group="Advanced")

settings = {
    "pool": pool,
    "currency": currency,
    "align": align,
    "objective": objective,
    "risk_measure": risk_measure,
    "covariance": covariance,
    "lookback": lookback,
    "frequency": frequency,
    "min_weight": min_weight,
    "max_weight": max_weight,
    "benchmark": benchmark,
    "costs": costs,
    "risk_free": risk_free,
    "risk_free_pct": risk_free_pct,
    "budget": budget,
    "risk_aversion": risk_aversion,
    "ew_half_life": ew_half_life,
    "expected_returns": expected_returns,
    "min_return": min_return,
    "confidence": confidence,
    "l1": l1,
    "l2": l2,
    "long_cap": long_cap,
    "short_cap": short_cap,
    "borrow_pct": borrow_pct,
    "margin_interest_pct": margin_interest_pct,
    "include_funding": include_funding,
    "net": net,
    "group_limits": group_limits,
    "max_turnover": max_turnover,
    "max_tracking": max_tracking,
    "risk_cap_measure": risk_cap_measure,
    "risk_cap": risk_cap,
    "cost_aware": cost_aware,
    "distance": distance,
    "linkage": linkage,
    "capital": capital,
}
