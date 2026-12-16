"""
generate_sources.py
-------------------
Generates the SIMULATED operational source systems that are linked to the
real IBM Telco customers through customer_id:

    billing.csv          one invoice per customer per month of tenure
    payments.csv         one payment record per invoice
    support_tickets.csv  customer support tickets
    network_usage.csv    monthly data / call / SMS usage per customer
    churn_records.csv    one row per churned customer (with churn_date)
    customer_lifecycle.csv  start / end / churn dates per customer

Input : data/processed/customers_clean.csv   (output of clean_customers.py)
Output: data/simulated/*.csv  + simulation_notes.txt

Run from the project root:
    python etl/generate_sources.py

IMPORTANT (state this in your report): these records are SIMULATED. The
customer attributes and churn labels are real (IBM Telco); billing, payments,
support, usage and churn dates are generated with a fixed random seed and
documented assumptions, only to demonstrate multi-source ETL, warehouse
integration and OLAP.
"""

from pathlib import Path

import numpy as np
import pandas as pd

# ----------------------------------------------------------------------
# CONFIG
# ----------------------------------------------------------------------
SEED = 42
SNAPSHOT_DATE = pd.Timestamp("2025-12-31")        # same as clean_customers.py
CHURN_WINDOW_START = pd.Timestamp("2025-01-01")   # churn dates spread over 2025

ROOT = Path(__file__).resolve().parents[1]
IN_FILE = ROOT / "data" / "processed" / "customers_clean.csv"
OUT_DIR = ROOT / "data" / "simulated"

rng = np.random.default_rng(SEED)

NOTES = [
    "SIMULATION NOTES",
    "================",
    f"Random seed: {SEED} | Snapshot date: {SNAPSHOT_DATE.date()}",
    "",
    "Real data: customer attributes, contract, payment method, charges, churn label (IBM Telco).",
    "Simulated data: everything listed below.",
    "",
    "Assumptions built into the simulation (mild, noisy relationships):",
    "- Churn dates are spread randomly over 2025; subscription start = churn month - tenure.",
    "  Active customers end at the snapshot date.",
    "- Invoices: one per month of tenure; amounts sum EXACTLY to the customer's total_charges.",
    "- Late-payment probability is higher for electronic check, month-to-month contracts and",
    "  churned customers, lower for autopay; each customer has a personal 'propensity' factor.",
    "- The last invoice of a churned customer is more likely to stay unpaid.",
    "- Support ticket rate is higher for churned, month-to-month and fiber customers and lower",
    "  for customers with tech support; resolution is somewhat slower and CSAT lower for churned.",
    "- Usage: fiber and streaming customers use more data; churned customers show a mild",
    "  usage decline (x0.85) in their last 3 months.",
    "- Cancellation reasons are weighted by plan type (price / network quality).",
    "",
    "ML WARNING: churn-related simulated fields (churn_records, ticket/payment patterns built",
    "from churn) must not be used as leaky shortcuts; build ML features only from information",
    "available BEFORE the churn event, and never use churn_records as a feature.",
]


def log(msg=""):
    print(msg)


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------
def month_start(ordinals):
    """Monthly period ordinals -> Timestamp of first day of month."""
    return pd.PeriodIndex.from_ordinals(ordinals, freq="M").to_timestamp()


def weighted_choice(weights, labels):
    """weights: (m, k) array of non-negative weights per row -> array of labels."""
    w = weights / weights.sum(axis=1, keepdims=True)
    u = rng.random(len(w))
    idx = (w.cumsum(axis=1) < u[:, None]).sum(axis=1)
    idx = np.clip(idx, 0, len(labels) - 1)
    return np.array(labels)[idx]


# ----------------------------------------------------------------------
# 1. lifecycle (start / end / churn dates)
# ----------------------------------------------------------------------
def build_lifecycle(c):
    n = len(c)
    churned = c["churn_flag"].to_numpy() == 1
    span_days = (SNAPSHOT_DATE - CHURN_WINDOW_START).days
    offsets = rng.integers(0, span_days + 1, size=n)
    churn_dates = (CHURN_WINDOW_START + pd.to_timedelta(offsets, unit="D")).to_numpy()
    end_date = pd.DatetimeIndex(
        np.where(churned, churn_dates, np.datetime64(SNAPSHOT_DATE, "ns"))
    )
    end_ord = end_date.to_period("M").asi8
    start_ord = end_ord - c["tenure"].to_numpy()
    life = pd.DataFrame({
        "customer_id": c["customer_id"],
        "subscription_start_date": month_start(start_ord),
        "lifecycle_end_date": end_date,
        "churn_date": pd.DatetimeIndex(np.where(churned, churn_dates, np.datetime64("NaT", "ns"))),
        "churn_flag": c["churn_flag"],
    })
    return life, start_ord


# ----------------------------------------------------------------------
# 2. billing + payments + usage (all share the customer-month grain)
# ----------------------------------------------------------------------
def build_billing_payments_usage(c, start_ord):
    n = len(c)
    tenure = c["tenure"].to_numpy()
    total_inv = int(tenure.sum())

    idx = np.repeat(np.arange(n), tenure)                       # customer index per invoice
    first_pos = np.cumsum(tenure) - tenure
    k = np.arange(total_inv) - np.repeat(first_pos, tenure)    # 0..tenure-1 within customer
    is_last = k == (tenure[idx] - 1)

    inv_ord = start_ord[idx] + k
    invoice_date = month_start(inv_ord)
    due_date = invoice_date + pd.Timedelta(days=15)

    # ---- invoice amounts that reconcile exactly with total_charges ----
    total_charges = c["total_charges"].to_numpy()
    amt = (total_charges[idx] / tenure[idx]) * np.clip(rng.normal(1, 0.03, total_inv), 0.9, 1.1)
    factor = total_charges / np.bincount(idx, weights=amt, minlength=n).clip(min=1e-9)
    amt = np.round(amt * factor[idx], 2)
    diff = total_charges - np.bincount(idx, weights=amt, minlength=n)
    amt[is_last] = np.round(amt[is_last] + diff[tenure > 0], 2)

    # ---- payment behaviour ----
    pm = c["payment_method"].to_numpy()[idx]
    contract = c["contract"].to_numpy()[idx]
    churned = c["churn_flag"].to_numpy()[idx] == 1
    autopay = c["is_autopay"].to_numpy()[idx] == 1
    propensity = rng.lognormal(0, 0.5, n)[idx]                  # chronic late payers exist

    p_late = (0.05 + 0.07 * (pm == "Electronic check") + 0.04 * (contract == "Month-to-month")
              + 0.08 * churned - 0.03 * autopay) * propensity
    p_late = np.clip(p_late, 0.01, 0.70)
    p_fail = 0.008 + 0.02 * churned
    p_fail = np.where(churned & is_last, 0.25, p_fail)

    u = rng.random(total_inv)
    intended_fail = u < p_fail
    intended_late = (~intended_fail) & (u < p_fail + p_late)

    early = np.where(autopay, rng.integers(0, 3, total_inv), rng.integers(0, 11, total_inv))
    late_days = rng.integers(1, 26, total_inv)
    offset_days = np.where(intended_late, late_days, np.where(intended_fail, 0, -early))
    pay_date = due_date + pd.to_timedelta(offset_days, unit="D")
    pay_date = pd.DatetimeIndex(np.minimum(pay_date.to_numpy(), np.datetime64(SNAPSHOT_DATE, "ns")))

    days_late = np.clip((pay_date - due_date).days, 0, None)
    status = np.where(intended_fail, "Failed", np.where(days_late > 0, "Late", "On-time"))
    amount_paid = np.where(intended_fail, 0.0, amt)

    inv_ids = np.array([f"INV{i:07d}" for i in range(1, total_inv + 1)])
    cust_ids = c["customer_id"].to_numpy()[idx]

    billing = pd.DataFrame({
        "invoice_id": inv_ids, "customer_id": cust_ids,
        "invoice_date": invoice_date, "due_date": due_date,
        "amount": amt,
        "outstanding_balance": np.where(intended_fail, amt, 0.0),
    })
    payments = pd.DataFrame({
        "payment_id": [f"PAY{i:07d}" for i in range(1, total_inv + 1)],
        "invoice_id": inv_ids, "customer_id": cust_ids,
        "payment_date": pay_date, "payment_method": pm,
        "amount_paid": amount_paid, "days_late": days_late,
        "payment_status": status,
    })

    # ---- network usage (same customer-month grain as billing) ----
    internet = c["internet_service"].to_numpy()[idx]
    stream = (c["streaming_tv_flag"].to_numpy() + c["streaming_movies_flag"].to_numpy())[idx]
    phone = c["phone_service_flag"].to_numpy()[idx] == 1
    multi = c["multiple_lines_flag"].to_numpy()[idx] == 1

    data_base = np.where(internet == "Fiber optic", 90.0, np.where(internet == "DSL", 35.0, 0.0))
    data_base = data_base + 25.0 * stream * (internet != "No")
    data_gb = data_base * rng.lognormal(0, 0.4, n)[idx] * rng.lognormal(0, 0.2, total_inv)
    minutes = np.where(phone, 220.0 * np.where(multi, 1.6, 1.0), 0.0)
    minutes = minutes * rng.lognormal(0, 0.4, n)[idx] * rng.lognormal(0, 0.2, total_inv)
    sms = rng.poisson(45 * rng.gamma(2.0, 0.5, n)[idx])

    decline = np.where(churned & (k >= tenure[idx] - 3), 0.85, 1.0)   # mild pre-churn decline
    usage = pd.DataFrame({
        "usage_id": [f"USG{i:07d}" for i in range(1, total_inv + 1)],
        "customer_id": cust_ids,
        "usage_month": invoice_date,
        "data_gb": np.round(data_gb * decline, 2),
        "call_minutes": np.round(minutes * decline, 0).astype(int),
        "sms_count": np.round(sms * decline, 0).astype(int),
    })
    return billing, payments, usage


# ----------------------------------------------------------------------
# 3. support tickets
# ----------------------------------------------------------------------
def build_support(c, life):
    n = len(c)
    tenure = c["tenure"].to_numpy()
    churned = c["churn_flag"].to_numpy() == 1

    rate = (1.0 * np.where(churned, 1.8, 1.0)
            * np.where(c["contract"].to_numpy() == "Month-to-month", 1.25, 1.0)
            * np.where(c["internet_service"].to_numpy() == "Fiber optic", 1.3, 1.0)
            * np.where(c["tech_support_flag"].to_numpy() == 1, 0.7, 1.0)
            * rng.gamma(2.0, 0.5, n))
    n_tickets = rng.poisson(rate * tenure / 12.0)
    m = int(n_tickets.sum())
    idx = np.repeat(np.arange(n), n_tickets)

    start = life["subscription_start_date"].to_numpy()[idx]
    end = life["lifecycle_end_date"].to_numpy()[idx]
    span = (end - start).astype("timedelta64[D]").astype(int)
    ticket_date = pd.DatetimeIndex(start + (rng.random(m) * span).astype(int).astype("timedelta64[D]"))

    categories = ["Billing Dispute", "Internet Connectivity", "Slow Internet Speed",
                  "Phone / Call Quality", "Plan or Service Change", "Device / Equipment",
                  "Network Outage", "General Inquiry"]
    base_w = np.array([0.18, 0.16, 0.12, 0.10, 0.12, 0.08, 0.08, 0.16])
    needs_internet = np.array([0, 1, 1, 0, 0, 0, 1, 0], dtype=float)
    needs_phone = np.array([0, 0, 0, 1, 0, 0, 0, 0], dtype=float)
    has_net = (c["has_internet"].to_numpy() == 1)[idx][:, None]
    has_phone = (c["phone_service_flag"].to_numpy() == 1)[idx][:, None]
    W = base_w * (1 - (~has_net) * needs_internet) * (1 - (~has_phone) * needs_phone)
    category = weighted_choice(W, categories)

    priority = rng.choice(["Low", "Medium", "High"], size=m, p=[0.5, 0.35, 0.15])
    median_h = np.select(
        [category == "Network Outage", np.isin(category, ["Internet Connectivity", "Slow Internet Speed",
                                                          "Phone / Call Quality", "Device / Equipment"]),
         category == "Billing Dispute"], [12, 24, 48], default=36).astype(float)
    ch = churned[idx]
    resolution = median_h * rng.lognormal(0, 0.7, m) * np.where(ch, 1.25, 1.0)
    csat = np.clip(np.round(rng.normal(4.0 - 0.012 * np.minimum(resolution, 100) - 0.4 * ch, 0.9)), 1, 5)

    return pd.DataFrame({
        "ticket_id": [f"TKT{i:06d}" for i in range(1, m + 1)],
        "customer_id": c["customer_id"].to_numpy()[idx],
        "ticket_date": ticket_date,
        "category": category,
        "priority": priority,
        "resolution_hours": np.round(resolution, 1),
        "satisfaction_score": csat.astype(int),
    }).sort_values(["ticket_date", "ticket_id"]).reset_index(drop=True)


# ----------------------------------------------------------------------
# 4. churn records
# ----------------------------------------------------------------------
def build_churn_records(c, life):
    mask = c["churn_flag"].to_numpy() == 1
    ch = c[mask].reset_index(drop=True)
    ldf = life[mask].reset_index(drop=True)
    m = len(ch)

    reasons = ["Competitor offer", "Price too high", "Network / service quality",
               "Poor customer service", "Relocation", "Other"]
    base = np.array([0.30, 0.22, 0.18, 0.10, 0.08, 0.12])
    W = np.tile(base, (m, 1))
    W[:, 1] *= np.where(ch["monthly_charges"].to_numpy() > 70, 1.5, 1.0)
    W[:, 2] *= np.where(ch["internet_service"].to_numpy() == "Fiber optic", 1.5, 1.0)
    reason = weighted_choice(W, reasons)
    channel = rng.choice(["Call center", "Online", "Retail store", "Port-out to competitor"],
                         size=m, p=[0.40, 0.25, 0.15, 0.20])
    return pd.DataFrame({
        "churn_id": [f"CHN{i:06d}" for i in range(1, m + 1)],
        "customer_id": ch["customer_id"],
        "churn_date": ldf["churn_date"],
        "tenure_at_churn_months": ch["tenure"],
        "cancellation_reason": reason,
        "cancellation_channel": channel,
    })


# ----------------------------------------------------------------------
# 5. validation + save
# ----------------------------------------------------------------------
def validate(c, life, billing, payments, support, usage, churn):
    log("\n[VALIDATE]")
    ids = set(c["customer_id"])
    for name, df in [("billing", billing), ("payments", payments), ("support", support),
                     ("usage", usage), ("churn", churn)]:
        assert set(df["customer_id"]).issubset(ids), f"{name}: unknown customer_id"
    log("  - every customer_id in every source exists in customers_clean")

    inv_sum = billing.groupby("customer_id")["amount"].sum()
    ref = c.set_index("customer_id")["total_charges"].loc[inv_sum.index]
    assert np.allclose(inv_sum, ref, atol=0.01), "invoice totals do not match total_charges"
    log("  - sum of invoices == total_charges for every billed customer")

    assert len(payments) == len(billing) == len(usage), "grain mismatch"
    assert billing["invoice_id"].is_unique and payments["invoice_id"].is_unique
    assert (billing["amount"] > 0).all(), "non-positive invoice"
    assert len(churn) == int(c["churn_flag"].sum()), "churn record count mismatch"
    assert churn["churn_date"].notna().all()
    log("  - 1 payment + 1 usage row per invoice, positive amounts, churn records match churn_flag")

    log(f"\n  billing rows: {len(billing):,} | payments: {len(payments):,} | usage: {len(usage):,}")
    log(f"  support tickets: {len(support):,} | churn records: {len(churn):,}")
    log("  payment status mix: " + payments["payment_status"].value_counts(normalize=True)
        .round(3).to_dict().__str__())
    log(f"  date range: {billing['invoice_date'].min().date()} to "
        f"{max(payments['payment_date'].max(), support['ticket_date'].max()).date()}")


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    c = pd.read_csv(IN_FILE)
    log(f"[EXTRACT] Loaded {len(c):,} customers from {IN_FILE.name}")

    life, start_ord = build_lifecycle(c)
    billing, payments, usage = build_billing_payments_usage(c, start_ord)
    support = build_support(c, life)
    churn = build_churn_records(c, life)

    validate(c, life, billing, payments, support, usage, churn)

    for name, df in [("customer_lifecycle", life), ("billing", billing), ("payments", payments),
                     ("support_tickets", support), ("network_usage", usage),
                     ("churn_records", churn)]:
        df.to_csv(OUT_DIR / f"{name}.csv", index=False)
    (OUT_DIR / "simulation_notes.txt").write_text("\n".join(NOTES), encoding="utf-8")
    log(f"\n[LOAD] Saved 6 CSV files + simulation_notes.txt to {OUT_DIR}")


if __name__ == "__main__":
    main()
