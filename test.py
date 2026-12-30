from fastapi import HTTPException
from database.playground import SessionLocal, Company
from app.services.company_service import (
    resolve_company, search_companies, refresh_if_stale
)

db = SessionLocal()
try:
    queries = ["TCS.NS", "M&M", "Apple", "Shell", "zzzznotacompany"]

    for q in queries:
        try:
            c = resolve_company(db, q)
            print(f"{q!r:18} -> {c.symbol:14} {c.name:38} {c.exchange:18} {c.currency}")
        except HTTPException as e:
            print(f"{q!r:18} -> HTTP {e.status_code}: {e.detail}")

    print("\nLocal search 'Tata':")
    for c in search_companies(db, "Tata"):
        print(" ", c.symbol, "|", c.name, "|", c.exchange)

    print("\nRows now in companies table:")
    for c in db.query(Company).order_by(Company.symbol).all():
        print(f"  {c.symbol:14} {c.name:38} {c.exchange:18} {c.sector} | {c.currency} | {c.source} | {c.fetched_at}")
finally:
    db.close()
