"""Safety stock from the actual spread of 3-week demand, tested in the same year-2 replay.

The current policy sizes safety stock with the normal formula z x sigma x sqrt(3), where sigma is
the trailing 52-week standard deviation of weekly demand. That assumes weekly demand is roughly
normal and independent from week to week. Most SKUs here sell in lumps, so neither holds.

The empirical version skips the formula. Every week, for each SKU, it takes the 3-week demand
totals seen in the last 52 weeks (50 overlapping windows, past data only) and reads the service
target straight off that list:
  Empirical safety stock   S = 3 x forecast + (q-quantile of 3-week totals - mean of 3-week totals)
                           The forecast (13-week average) is unchanged; only the safety stock changes.
  Empirical order-up-to    S = q-quantile of 3-week totals (no separate forecast)
Each method runs across the same service targets as the current policy and is compared at equal
fill rate on the full year 2. Nothing is fitted. History length (26 weeks, 52 weeks, all history
to date) is shown as a sensitivity.
"""
import numpy as np
import pandas as pd

import config as C
import intermittent
import inventory as inv

L = C.PROTECTION_WEEKS
LEVELS = sorted(set(C.UNIFORM_GRID) | {0.50, 0.60, 0.70, 0.75, 0.91, 0.93, 0.995})
CLASSES = ["smooth", "erratic", "intermittent", "lumpy"]


def three_week_totals(d):
    """s3[:, t] = demand in weeks t-2..t (NaN for the first two weeks)."""
    s3 = np.full(d.shape, np.nan)
    s3[:, L - 1:] = sum(d[:, i:d.shape[1] - L + 1 + i] for i in range(L))
    return s3


def empirical_quantiles(d, n_y1, levels, window=52):
    """Quantiles and mean of the 3-week totals seen at the end of each week from n_y1-1 on.
    window = weeks of history (None = everything to date). Returns {level: SKU x week}, mean."""
    s3 = three_week_totals(d)
    T = d.shape[1] - n_y1
    q = {lvl: np.zeros((d.shape[0], T + 1)) for lvl in levels}
    mean = np.zeros((d.shape[0], T + 1))
    for j, t in enumerate(range(n_y1 - 1, d.shape[1])):
        lo = 0 if window is None else max(0, t + 1 - window)
        hist = s3[:, max(lo + L - 1, L - 1):t + 1]       # 3-week windows that lie inside the history
        qs = np.quantile(hist, levels, axis=1)
        for k, lvl in enumerate(levels):
            q[lvl][:, j] = qs[k]
        mean[:, j] = hist.mean(axis=1)
    return q, mean


def coverage(d, n_y1, order_up_to, rows):
    """Share of SKU-weeks in year 2 where the next 3 weeks' demand fit within the order-up-to level."""
    T = d.shape[1] - n_y1
    fwd = sum(d[:, n_y1 + i:n_y1 + i + T - L + 1] for i in range(L))   # demand in weeks t+1..t+3
    s = order_up_to[:, :T - L + 1]
    return float((fwd[rows] <= s[rows] + 1e-9).mean())


def _sweep(d, n_y1, price, fc, sd, ss_by_level, name):
    rows = []
    for lvl in LEVELS:
        z = np.full(d.shape[0], inv.z_for(lvl))
        ss = None if ss_by_level is None else ss_by_level[lvl]
        res = inv.simulate(d, n_y1, z, price, (fc, sd), ss)
        rows.append({"method": name, "target": lvl, "_res": res, **inv.summarize(res)})
    return rows


def run(weekly, segments, dormancy_weeks=8):
    d, n_y1 = inv.matrices(weekly, segments)
    price = segments.unit_price.to_numpy()
    cls = intermittent.classify(d, n_y1).sb_class.to_numpy()
    dead = d[:, n_y1:].sum(axis=1) == 0
    fc, sd = inv.rolling_stats(d, n_y1)

    q52, m52 = empirical_quantiles(d, n_y1, LEVELS, 52)
    emp_ss = {lvl: q52[lvl] - m52 for lvl in LEVELS}
    emp_s = {lvl: q52[lvl] - L * fc for lvl in LEVELS}            # target = L x fc + ss = quantile
    dormant = pd.DataFrame(d.T).rolling(dormancy_weeks, min_periods=1).sum().to_numpy().T[:, n_y1 - 1:] == 0
    fc_d, sd_d = np.where(dormant, 0, fc), np.where(dormant, 0, sd)

    rows = []
    rows += _sweep(d, n_y1, price, fc, sd, None, "Normal formula (current)")
    rows += _sweep(d, n_y1, price, fc, sd, emp_ss, "Empirical safety stock")
    rows += _sweep(d, n_y1, price, fc, sd, emp_s, "Empirical order-up-to")
    rows += _sweep(d, n_y1, price, fc_d, sd_d, None, f"Normal formula + {dormancy_weeks}-week dormancy rule")
    rows += _sweep(d, n_y1, price, fc_d, sd_d, {k: np.where(dormant, 0, v) for k, v in emp_ss.items()},
                   f"Empirical safety stock + {dormancy_weeks}-week dormancy rule")
    curves = pd.DataFrame([{k: v for k, v in r.items() if k != "_res"} for r in rows])
    sims = {(r["method"], r["target"]): r["_res"] for r in rows}

    # Compare at the current policy's fill rate (normal formula, 95% target)
    base_name = "Normal formula (current)"
    base = curves[(curves.method == base_name) & (curves.target == C.UNIFORM_DEFAULT)].iloc[0]
    comp = []
    for name, g in curves.groupby("method", sort=False):
        at95 = g[g.target == C.UNIFORM_DEFAULT].iloc[0]
        same = inv.frontier(g)(base.revenue_fill_rate)
        comp.append({"method": name, "fill_rate_at_95_target": at95.revenue_fill_rate,
                     "inventory_at_95_target": at95.avg_inventory_value,
                     "inventory_at_current_fill": same,
                     "inventory_vs_current_same_fill": same / base.avg_inventory_value - 1})
    comparison = pd.DataFrame(comp)

    # Does the 95% level actually cover 95% of 3-week windows? (order-up-to vs next 3 weeks' demand)
    s_normal = L * fc + inv.z_for(C.UNIFORM_DEFAULT) * sd * np.sqrt(L)
    s_emp = L * fc + emp_ss[C.UNIFORM_DEFAULT]
    groups = [("All SKUs that sold in year 2", ~dead)] + [(c.capitalize(), (cls == c) & ~dead) for c in CLASSES]
    cov = pd.DataFrame([{"group": g, "skus": int(m.sum()),
                         "normal_formula": coverage(d, n_y1, s_normal, m),
                         "empirical_safety_stock": coverage(d, n_y1, s_emp, m)} for g, m in groups])

    # By Syntetos-Boylan class: each class's own trade-off curve, compared at the class's current fill rate
    by_class = []
    for c in CLASSES:
        m = cls == c
        g_by = {}
        for name in [base_name, "Empirical safety stock", "Empirical order-up-to"]:
            g_by[name] = pd.DataFrame([{"target": lvl, **inv.summarize(sims[(name, lvl)], rows=m)} for lvl in LEVELS])
        b95 = g_by[base_name].set_index("target").loc[C.UNIFORM_DEFAULT]
        row = {"sb_class": c, "skus": int(m.sum()), "current_fill": b95.revenue_fill_rate,
               "current_inventory": b95.avg_inventory_value,
               "normal_ss_share_of_inventory": np.nan}
        for name, short in [("Empirical safety stock", "emp_ss"), ("Empirical order-up-to", "emp_s")]:
            e95 = g_by[name].set_index("target").loc[C.UNIFORM_DEFAULT]
            same = inv.frontier(g_by[name])(b95.revenue_fill_rate)
            row[f"{short}_fill_at_95"] = e95.revenue_fill_rate
            row[f"{short}_inventory_at_95"] = e95.avg_inventory_value
            row[f"{short}_vs_current_same_fill"] = same / b95.avg_inventory_value - 1 if same == same else np.nan
        by_class.append(row)
    by_class = pd.DataFrame(by_class).drop(columns="normal_ss_share_of_inventory")

    # Safety stock held at the 95% target, by class (average over year 2 weeks, valued at price)
    ss_n = inv.z_for(C.UNIFORM_DEFAULT) * sd * np.sqrt(L)
    ss_e = emp_ss[C.UNIFORM_DEFAULT]
    ss_rows = []
    for c in CLASSES:
        m = (cls == c) & ~dead
        ss_rows.append({"sb_class": c, "live_skus": int(m.sum()),
                        "normal_ss_value": (ss_n[m, :-1] * price[m, None]).sum(axis=0).mean(),
                        "empirical_ss_value": (ss_e[m, :-1] * price[m, None]).sum(axis=0).mean(),
                        "share_sku_weeks_empirical_ss_below_zero": float((ss_e[m, :-1] < 0).mean())})
    safety_by_class = pd.DataFrame(ss_rows)
    safety_by_class["empirical_vs_normal"] = safety_by_class.empirical_ss_value / safety_by_class.normal_ss_value - 1

    # Same overall fill rate, group by group: find the empirical target that matches today's fill rate,
    # then compare stock and fill by class and for items that never sold again
    def emp_at(level):
        q, mu = empirical_quantiles(d, n_y1, [level], 52)
        return inv.simulate(d, n_y1, None, price, (fc, sd), q[level] - mu)
    lo, hi = 0.85, 0.95
    for _ in range(30):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if inv.summarize(emp_at(mid))["revenue_fill_rate"] < base.revenue_fill_rate else (lo, mid)
    matched_level = (lo + hi) / 2
    emp_m, cur = emp_at(matched_level), sims[(base_name, C.UNIFORM_DEFAULT)]
    split = []
    groups = [(f"{c.capitalize()} (sold in year 2)", (cls == c) & ~dead) for c in CLASSES]
    for g, m in groups + [("Never sold in year 2", dead), ("All SKUs", np.ones(len(cls), bool))]:
        a, b = inv.summarize(cur, rows=m), inv.summarize(emp_m, rows=m)
        split.append({"group": g, "skus": int(m.sum()), "current_fill": a["revenue_fill_rate"],
                      "empirical_fill": b["revenue_fill_rate"], "current_inventory": a["avg_inventory_value"],
                      "empirical_inventory": b["avg_inventory_value"],
                      "inventory_change": b["avg_inventory_value"] - a["avg_inventory_value"],
                      "lost_sales_change": b["lost_sales_value"] - a["lost_sales_value"]})
    matched = pd.DataFrame(split)
    matched.insert(1, "empirical_target", matched_level)

    # Overlapping windows: a single big week sits in 3 of them, so the top of the list is often one order
    s3 = three_week_totals(d)[:, L - 1:n_y1]
    top_week = np.argmax(d[:, :n_y1], axis=1)
    top3 = np.argsort(s3, axis=1)[:, ::-1][:, :L] + L - 1
    sold_y1 = d[:, :n_y1].sum(axis=1) > 0
    spike_share = float(((top3 >= top_week[:, None]) & (top3 <= top_week[:, None] + L - 1)).all(axis=1)[sold_y1].mean())

    # Sensitivity: how much history the quantiles use
    sens = []
    for label, w in [("26 weeks", 26), ("52 weeks", 52), ("All history to date (52-104 weeks)", None)]:
        q, mu = (q52, m52) if w == 52 else empirical_quantiles(d, n_y1, LEVELS, w)
        g = pd.DataFrame(_sweep(d, n_y1, price, fc, sd, {lvl: q[lvl] - mu for lvl in LEVELS}, label)).drop(columns="_res")
        same = inv.frontier(g)(base.revenue_fill_rate)
        at95 = g[g.target == C.UNIFORM_DEFAULT].iloc[0]
        sens.append({"history": label, "fill_rate_at_95_target": at95.revenue_fill_rate,
                     "inventory_vs_current_same_fill": same / base.avg_inventory_value - 1})
    sensitivity = pd.DataFrame(sens)

    return {"curves": curves, "comparison": comparison, "coverage": cov, "by_class": by_class,
            "safety_by_class": safety_by_class, "sensitivity": sensitivity, "matched": matched,
            "matched_level": matched_level, "top3_one_week_share": spike_share,
            "current_fill": base.revenue_fill_rate}
