from fastapi import APIRouter, HTTPException, Depends
from sqlalchemy.exc import IntegrityError
from starlette.types import HTTPExceptionHandler
from Models.market import MarketRequest
from Models.user_model import User, UserResponse, UpdatedUser, LoginUser
from database.playground import SessionLocal, testdb, Company, StockPrice, FinancialStatement, NewsArticle, Analysis, MarketWatchSnapshot
from app.security import hash_password, verify_password, create_access_token, get_current_user, get_admin_user
from app.services.market_service import build_market_dashboard

market = APIRouter(tags= ["market"])

@market.post("/market")
async def market_data(payload: MarketRequest, current_user: str = Depends(get_current_user)):
    db = SessionLocal()
    try:
        return build_market_dashboard(db, payload)
    finally:
        db.close()
