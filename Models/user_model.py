from pydantic import BaseModel, EmailStr, Field

class User(BaseModel):
    name: str = Field(min_length=3, max_length= 20)
    email: EmailStr
    password: str = Field(min_length=4)
    is_student: bool = True

class UserResponse(BaseModel):
    id: int
    name: str
    email: EmailStr
    is_student: bool

    #tells Pydantic to read data from object attributes, instead of expecting a dictionary.
    model_config = {"from_attributes": True}

class UpdatedUser(BaseModel):
    name: str
    password: str

class LoginUser(BaseModel):
    email: EmailStr
    password: str
