# ========== This File is the Security.py all the Security Code (Auth, hashPass) ==========


# This is used to Hash the password
from pwdlib import PasswordHash

#Import JsonWebToken
import jwt
import os
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv

from fastapi import Depends, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session
from database.playground import SessionLocal, testdb

load_dotenv()

password_hash = PasswordHash.recommended()
SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY:
    raise RuntimeError("SECRET_KEY is not set. Add SECRET_KEY=<value> to your .env file.")

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 30
security = HTTPBearer()
def hash_password(password: str):
    return password_hash.hash(password)


def verify_password(password: str, hashed_password: str):
    return password_hash.verify(password, hashed_password)


def create_access_token(data: dict):
    to_encode = data.copy()

    expire = datetime.now(timezone.utc) + timedelta(
        minutes=ACCESS_TOKEN_EXPIRE_MINUTES
    )

    to_encode.update({"exp": expire})

    token = jwt.encode(
        to_encode,
        SECRET_KEY,
        algorithm=ALGORITHM
    )

    return token


def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security)):
    token = credentials.credentials
    try:
        payload = jwt.decode(
            token,
            SECRET_KEY,
            algorithms=[ALGORITHM]
        )

        user_id = payload.get("sub")

        if user_id is None:
            raise HTTPException(
                status_code=401,
                detail="Invalid token"
            )
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=401, detail="Invalid token")
        db = SessionLocal()
        try:
            #Fix_Here: reject tokens whose user no longer exists
            if not db.query(testdb).filter(testdb.id == uid).first():
                raise HTTPException(status_code=401, detail="User no longer exists")
        finally:
            db.close()
        return user_id
    except jwt.InvalidTokenError:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired token"
        )


def get_admin_user(user_id: str = Depends(get_current_user)):

    db = SessionLocal()

    try:
        user = db.query(testdb).filter(
            testdb.id == int(user_id)
        ).first()

        if not user or not user.is_admin:
            raise HTTPException(
                status_code=403,
                detail="Admin access required"
            )

        return user

    finally:
        db.close()
