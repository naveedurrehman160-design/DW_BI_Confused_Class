"""
load_predictions.py
-------------------
Loads the churn predictions made in the Colab notebook into the warehouse table
dw.FactChurnPrediction, so Power BI can show churn risk next to everything else.

Input : data/processed/churn_predictions.csv   (downloaded from the notebook)
        columns: customer_key, scored_date_key, model_name, churn_probability, risk_category

Run from the project root:
    python etl\\load_predictions.py --dry-run     # only checks the CSV, no database
    python etl\\load_predictions.py               # loads into SQL Server

Prerequisites: pip install pandas sqlalchemy pyodbc
"""

import argparse
import urllib.parse
from pathlib import Path

import pandas as pd

SERVER = r"localhost\SQLEXPRESS"
DATABASE = "Telecom_Churn_DW"

ROOT = Path(__file__).resolve().parents[1]
CSV_FILE = ROOT / "data" / "processed" / "churn_predictions.csv"
COLUMNS = ["customer_key", "scored_date_key", "model_name", "churn_probability", "risk_category"]


def log(msg=""):
    print(msg, flush=True)


def read_and_check(path):
    if not path.exists():
        raise SystemExit(f"File not found: {path}\nDownload churn_predictions.csv from the notebook "
                         "and put it in data\\processed\\")
    df = pd.read_csv(path)
    log(f"[EXTRACT] {len(df):,} rows read from {path.name}")

    missing = [c for c in COLUMNS if c not in df.columns]
    if missing:
        raise SystemExit(f"Missing columns in the CSV: {missing}")
    df = df[COLUMNS]

    assert df["customer_key"].is_unique, "duplicate customer_key values"
    assert df.notna().all().all(), "empty values found"
    assert df["churn_probability"].between(0, 1).all(), "probability outside 0-1"
    assert df["risk_category"].isin(["Low", "Medium", "High"]).all(), "unknown risk_category"
    assert (df["model_name"].str.len() <= 40).all(), "model_name longer than 40 characters"
    log("[CHECK] keys unique, no empty values, probabilities in 0-1, risk categories valid")
    log(df["risk_category"].value_counts().reindex(["Low", "Medium", "High"]).to_string())
    return df


def make_engine():
    import pyodbc
    from sqlalchemy import create_engine
    available = pyodbc.drivers()
    driver = next((d for d in ["ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server",
                               "ODBC Driver 13 for SQL Server", "SQL Server Native Client 11.0",
                               "SQL Server"] if d in available), None)
    if driver is None:
        raise SystemExit(f"No SQL Server ODBC driver found. Installed: {available}")
    odbc = (f"DRIVER={{{driver}}};SERVER={SERVER};DATABASE={DATABASE};"
            "Trusted_Connection=yes;TrustServerCertificate=yes;")
    log(f"[CONNECT] {SERVER} / {DATABASE} using driver '{driver}'")
    return create_engine("mssql+pyodbc:///?odbc_connect=" + urllib.parse.quote_plus(odbc),
                         fast_executemany=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="only check the CSV, no database")
    args = ap.parse_args()

    df = read_and_check(CSV_FILE)
    if args.dry_run:
        log("\nDry run finished: the file looks fine.")
        return

    from sqlalchemy import text
    engine = make_engine()

    # every customer_key must exist in DimCustomer and the date key in DimDate
    known = set(pd.read_sql("SELECT customer_key FROM dw.DimCustomer", engine)["customer_key"])
    unknown = set(df["customer_key"]) - known
    if unknown:
        raise SystemExit(f"{len(unknown)} customer_key values are not in dw.DimCustomer "
                         f"(example: {sorted(unknown)[:5]}). Was the notebook data exported from this warehouse?")
    date_keys = set(pd.read_sql("SELECT date_key FROM dw.DimDate", engine)["date_key"])
    if not set(df["scored_date_key"]) <= date_keys:
        raise SystemExit("scored_date_key is not in dw.DimDate")

    with engine.begin() as conn:
        conn.execute(text("DELETE FROM dw.FactChurnPrediction"))
    df.to_sql("FactChurnPrediction", engine, schema="dw", if_exists="append",
              index=False, chunksize=5000)

    check = pd.read_sql(
        "SELECT risk_category, COUNT(*) AS customers, "
        "CAST(AVG(churn_probability) AS DECIMAL(5,3)) AS avg_probability "
        "FROM dw.FactChurnPrediction GROUP BY risk_category", engine)
    log("\n[VERIFY] rows now in dw.FactChurnPrediction:")
    log(check.to_string(index=False))
    log("\nDone.")


if __name__ == "__main__":
    main()
