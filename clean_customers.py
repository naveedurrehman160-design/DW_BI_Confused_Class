"""
clean_customers.py
------------------
Cleans and transforms the IBM Telco Customer Churn dataset into a
warehouse-ready customer table.

Run from the project root (VS Code terminal):
    python etl/clean_customers.py
or with explicit paths:
    python etl/clean_customers.py --input data/raw/WA_Fn-UseC_-Telco-Customer-Churn.csv

Outputs (in data/processed/):
    customers_clean.csv       cleaned + transformed customer table
    cleaning_report.txt       what was found / fixed (keep for your report)
"""

import argparse
import re
from pathlib import Path

import numpy as np
import pandas as pd

# ----------------------------------------------------------------------
# CONFIG
# ----------------------------------------------------------------------
# The dataset has no dates, only tenure in months. We assume the data was
# captured at this snapshot date and derive subscription start dates from it.
# Document this assumption in your report.
SNAPSHOT_DATE = pd.Timestamp("2025-12-31")

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INPUT = ROOT / "data" / "raw" / "WA_Fn-UseC_-Telco-Customer-Churn.csv"
OUTPUT_DIR = ROOT / "data" / "processed"

report_lines = []


def log(msg: str = "") -> None:
    """Print and store a line for the cleaning report."""
    print(msg)
    report_lines.append(msg)


# ----------------------------------------------------------------------
# 1. EXTRACT
# ----------------------------------------------------------------------
def extract(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path, dtype=str)  # read everything as text first, convert deliberately
    log(f"[EXTRACT] Loaded {len(df):,} rows x {df.shape[1]} columns from {path.name}")
    return df


# ----------------------------------------------------------------------
# 2. CLEAN
# ----------------------------------------------------------------------
def to_snake_case(name: str) -> str:
    """customerID -> customer_id, MonthlyCharges -> monthly_charges"""
    name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
    name = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", "_", name)
    return name.lower().strip()


def clean(df: pd.DataFrame) -> pd.DataFrame:
    log("\n[CLEAN]")

    # 2.1 Standardize column names
    df = df.rename(columns={c: to_snake_case(c) for c in df.columns})
    log(f"  - Standardized column names: {list(df.columns)}")

    # 2.2 Trim whitespace in all text columns
    for col in df.columns:
        df[col] = df[col].str.strip()

    # 2.3 Duplicates (full-row and by customer_id)
    full_dups = df.duplicated().sum()
    id_dups = df.duplicated(subset="customer_id").sum()
    df = df.drop_duplicates(subset="customer_id", keep="first")
    log(f"  - Duplicate rows removed: {full_dups} full-row, {id_dups} by customer_id")

    # 2.4 Validate customer_id format (e.g. 7590-VHVEG)
    valid_id = df["customer_id"].str.fullmatch(r"\d{4}-[A-Z]{5}", na=False)
    invalid_ids = (~valid_id).sum()
    df = df[valid_id].copy()
    log(f"  - Invalid customer_id rows removed: {invalid_ids}")

    # 2.5 Fix numeric columns
    df["tenure"] = pd.to_numeric(df["tenure"], errors="coerce")
    df["monthly_charges"] = pd.to_numeric(df["monthly_charges"], errors="coerce")
    df["senior_citizen"] = pd.to_numeric(df["senior_citizen"], errors="coerce")

    # TotalCharges is text in the raw file; blanks belong to tenure = 0 customers
    # (new customers not billed yet), so total charges = 0 is the logical value.
    total_raw = df["total_charges"].replace("", np.nan)
    df["total_charges"] = pd.to_numeric(total_raw, errors="coerce")
    blank_mask = df["total_charges"].isna()
    log(f"  - total_charges blank/invalid: {blank_mask.sum()} rows "
        f"(all have tenure = 0: {bool((df.loc[blank_mask, 'tenure'] == 0).all())})")
    df.loc[blank_mask & (df["tenure"] == 0), "total_charges"] = 0.0

    # 2.6 Remaining nulls check
    null_counts = df.isna().sum()
    null_counts = null_counts[null_counts > 0]
    if len(null_counts):
        log(f"  - WARNING remaining nulls:\n{null_counts.to_string()}")
        df = df.dropna()
        log(f"    dropped rows with nulls, {len(df):,} rows left")
    else:
        log("  - No remaining null values")

    # 2.7 Standardize categorical values
    # "No internet service" / "No phone service" mean the same as "No" for the
    # add-on columns; the information is kept in has_internet / has_phone below.
    addon_cols = [
        "multiple_lines", "online_security", "online_backup", "device_protection",
        "tech_support", "streaming_tv", "streaming_movies",
    ]
    for col in addon_cols:
        df[col] = df[col].replace({"No internet service": "No", "No phone service": "No"})
    log("  - Replaced 'No internet service' / 'No phone service' with 'No' in add-on columns")

    # Cast numeric columns to proper dtypes
    df["tenure"] = df["tenure"].astype(int)
    df["senior_citizen"] = df["senior_citizen"].astype(int)
    df["monthly_charges"] = df["monthly_charges"].astype(float).round(2)
    df["total_charges"] = df["total_charges"].astype(float).round(2)

    # 2.8 Basic range checks
    assert (df["tenure"] >= 0).all(), "negative tenure found"
    assert (df["monthly_charges"] >= 0).all(), "negative monthly charges found"
    assert (df["total_charges"] >= 0).all(), "negative total charges found"
    log("  - Range checks passed (tenure, monthly_charges, total_charges >= 0)")

    return df.reset_index(drop=True)


# ----------------------------------------------------------------------
# 3. TRANSFORM
# ----------------------------------------------------------------------
def transform(df: pd.DataFrame) -> pd.DataFrame:
    log("\n[TRANSFORM]")

    yes_no_cols = [
        "partner", "dependents", "phone_service", "multiple_lines",
        "online_security", "online_backup", "device_protection", "tech_support",
        "streaming_tv", "streaming_movies", "paperless_billing", "churn",
    ]

    # 3.1 Yes/No -> 1/0 flags (kept alongside original text for readability in Power BI)
    for col in yes_no_cols:
        df[f"{col}_flag"] = (df[col] == "Yes").astype(int)
    log(f"  - Created 0/1 flag columns for: {yes_no_cols}")

    # 3.2 Business flags
    df["has_internet"] = (df["internet_service"] != "No").astype(int)
    df["is_autopay"] = df["payment_method"].str.contains("automatic", case=False).astype(int)
    df["is_senior"] = df["senior_citizen"]
    df["gender"] = df["gender"].str.title()

    # 3.3 Number of add-on services subscribed
    service_flags = [
        "online_security_flag", "online_backup_flag", "device_protection_flag",
        "tech_support_flag", "streaming_tv_flag", "streaming_movies_flag",
    ]
    df["addon_service_count"] = df[service_flags].sum(axis=1)

    # 3.4 Tenure bands (for OLAP roll-up / slicing)
    df["tenure_group"] = pd.cut(
        df["tenure"],
        bins=[-1, 12, 24, 48, 60, 72],
        labels=["0-12 months", "13-24 months", "25-48 months", "49-60 months", "61-72 months"],
    ).astype(str)

    # 3.5 Monthly charge bands
    df["charge_band"] = pd.cut(
        df["monthly_charges"],
        bins=[0, 35, 70, 100, np.inf],
        labels=["Low (<=35)", "Medium (35-70)", "High (70-100)", "Premium (>100)"],
    ).astype(str)

    # 3.6 Derived dates from tenure (ASSUMPTION: snapshot date, see CONFIG)
    snap_period = SNAPSHOT_DATE.to_period("M")
    start_ordinals = snap_period.ordinal - df["tenure"].to_numpy()
    df["subscription_start_date"] = pd.PeriodIndex.from_ordinals(start_ordinals, freq="M").to_timestamp()
    df["subscription_start_year"] = df["subscription_start_date"].dt.year
    df["snapshot_date"] = SNAPSHOT_DATE
    log(f"  - Derived subscription_start_date from tenure, snapshot date = {SNAPSHOT_DATE.date()}")

    # 3.7 Billing consistency check: total ~ monthly * tenure
    expected_total = df["monthly_charges"] * df["tenure"]
    df["total_charges_diff"] = (df["total_charges"] - expected_total).round(2)
    # Customers often changed plans, so a difference is normal; we only report it.
    big_diff = (df["total_charges_diff"].abs() > 0.5 * expected_total.clip(lower=1)).sum()
    log(f"  - total_charges_diff column added (|diff| > 50% of expected on {big_diff:,} rows; "
        f"normal for customers who changed plans)")

    # 3.8 Readable labels for dashboards
    df["churn_status"] = np.where(df["churn_flag"] == 1, "Churned", "Active")
    df["senior_label"] = np.where(df["senior_citizen"] == 1, "Senior", "Non-Senior")

    # 3.9 Final column order
    first = ["customer_id", "gender", "senior_citizen", "senior_label", "partner", "dependents"]
    rest = [c for c in df.columns if c not in first]
    df = df[first + rest]

    log(f"  - Final shape: {df.shape[0]:,} rows x {df.shape[1]} columns")
    return df


# ----------------------------------------------------------------------
# 4. VALIDATE
# ----------------------------------------------------------------------
def validate(df: pd.DataFrame, raw_rows: int) -> None:
    log("\n[VALIDATE]")
    assert df["customer_id"].is_unique, "customer_id not unique"
    assert df.isna().sum().sum() == 0, "nulls present in final table"
    assert df["churn_flag"].isin([0, 1]).all(), "churn_flag has invalid values"
    assert df["tenure_group"].ne("nan").all(), "tenure_group has unmapped values"
    assert df["charge_band"].ne("nan").all(), "charge_band has unmapped values"
    log("  - customer_id unique, no nulls, flags valid, bands fully mapped")

    churn_rate = df["churn_flag"].mean() * 100
    log(f"  - Rows in: {raw_rows:,} | Rows out: {len(df):,} | Rows dropped: {raw_rows - len(df):,}")
    log(f"  - Churned: {df['churn_flag'].sum():,} | Active: {(1 - df['churn_flag']).sum():,.0f} "
        f"| Churn rate: {churn_rate:.2f}%")


# ----------------------------------------------------------------------
# 5. LOAD (to CSV for now; PostgreSQL load comes in the next step)
# ----------------------------------------------------------------------
def save(df: pd.DataFrame) -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out_csv = OUTPUT_DIR / "customers_clean.csv"
    df.to_csv(out_csv, index=False)
    (OUTPUT_DIR / "cleaning_report.txt").write_text("\n".join(report_lines), encoding="utf-8")
    log(f"\n[LOAD] Saved {out_csv}")
    log(f"[LOAD] Saved {OUTPUT_DIR / 'cleaning_report.txt'}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    args = parser.parse_args()

    raw = extract(args.input)
    raw_rows = len(raw)
    cleaned = clean(raw)
    transformed = transform(cleaned)
    validate(transformed, raw_rows)
    save(transformed)


if __name__ == "__main__":
    main()
