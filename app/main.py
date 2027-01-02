from pickletools import int4

from fastapi import FastAPI, HTTPException, Depends
from sqlalchemy.exc import IntegrityError
from starlette.types import HTTPExceptionHandler
from Models.user_model import User, UserResponse, UpdatedUser, LoginUser
from database.playground import SessionLocal, testdb
from app.security import hash_password, verify_password, create_access_token, get_current_user, get_admin_user
from app.market_app import market
from app.company_app import companies

app = FastAPI()

@app.get("/")
def server():
    return "Server is UP..."

# create a user using pydantic model and store in database
@app.post("/create_user")
def create_user(user: User):
    db = SessionLocal()
    try:
        new_user = testdb(
            name=user.name,
            email=user.email,
            password=hash_password(user.password)
        )
        # db.add(new_user) – Adds the object to the session.
        db.add(new_user)
        try:
            # db.commit() – Saves the data permanently in the database.
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(status_code=400, detail="Email already registered")
        # 3. db.refresh(new_user) – Fetches the latest data from the database and updates the Python object.
        db.refresh(new_user)

        return {
            "message": "User Created Succesfully",
            "id": new_user.id
        }
    finally:
        db.close()


@app.get("/users", response_model=list[UserResponse])
def get_users(admin = Depends(get_admin_user)):
    db = SessionLocal()
    try:
        users = db.query(testdb).all()
        if not users:
            raise HTTPException(
            status_code=404,
            detail="No users found"
        )
        return users
    finally:
        db.close()

@app.get("/user/{user_id}", response_model = UserResponse)
def get_user(user_id: int, current_user: str = Depends(get_current_user)):
    db = SessionLocal()
    try:
        user = db.query(testdb).filter(testdb.id == user_id).first()
        if not user:
            raise HTTPException(
                status_code = 404,
                detail = "No user found"
            )
        return user
    finally:
        db.close()

#Fix_Here: only the account owner or an admin may update/delete a user
def is_self_or_admin(db, current_user: str, user_id: int) -> bool:
    if str(user_id) == str(current_user):
        return True
    current = db.query(testdb).filter(testdb.id == int(current_user)).first()
    return bool(current and current.is_admin)


@app.put("/update_user/{user_id}")
def update_user(updateduser: UpdatedUser, user_id: int, current_user: str = Depends(get_current_user)):
    db = SessionLocal()
    try:
        user = db.query(testdb).filter(testdb.id == user_id).first()
        if not user:
            raise HTTPException(
                status_code=404, detail= "User Not Found"
            )
        #Fix_Here: block updates when the token user is neither the owner nor an admin
        if not is_self_or_admin(db, current_user, user_id):
            raise HTTPException(
                status_code=403, detail="Not authorized to update this user"
            )
        user.name = updateduser.name
        user.password = hash_password(updateduser.password)
        db.commit()
        db.refresh(user)

        return {
            "message": "User Updated Successfully",
            "id": user.id
        }
    finally:
         db.close()


@app.delete("/delete_user/{user_id}")
def delete_user(user_id: int, current_user: str = Depends(get_current_user)):
    db = SessionLocal()

    try:
        user = db.query(testdb).filter(testdb.id == user_id).first()
        if not user:
            raise HTTPException(
                status_code=404, detail= "User Not Found"
            )
        #Fix_Here: block deletes when the token user is neither the owner nor an admin
        if not is_self_or_admin(db, current_user, user_id):
            raise HTTPException(
                status_code=403, detail="Not authorized to delete this user"
            )

        db.delete(user)
        db.commit()
        return {
            "message": "User Deleted Successfully",
            "id": user_id
        }
    finally:
        db.close()

@app.post("/login")
def login_user(user: LoginUser):
    db = SessionLocal()

    try:
        db_user = db.query(testdb).filter(testdb.email == user.email).first()
        if not db_user:
            raise HTTPException(
                status_code=401,
                detail="Invalid email or password"
            )
        if not verify_password(user.password, db_user.password):
            raise HTTPException(
                status_code = 401,
                detail="Invalid email or password"
            )

        access_token = create_access_token(
            data={"sub": str(db_user.id)}
        )

        return {
            "message": "Login Successful",
            "user_id": db_user.id,
            "name": db_user.name,
            "access_token": access_token,
            "token_type": "bearer"
            }

    finally:
        db.close()


app.include_router(market)
app.include_router(companies)
