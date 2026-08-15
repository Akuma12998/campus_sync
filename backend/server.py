import logging
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import bcrypt
import jwt
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, Field

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")
MONGO_URL = os.environ["MONGO_URL"]
DB_NAME = os.environ.get("DB_NAME", "campus_sync")
JWT_SECRET = os.environ.get("JWT_SECRET", "campus-sync-development-secret-change-me-2026")
client = AsyncIOMotorClient(MONGO_URL)
db = client[DB_NAME]
security = HTTPBearer(auto_error=False)
logger = logging.getLogger("campus_sync")

app = FastAPI(title="Campus Sync API")
api = APIRouter(prefix="/api")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def uid(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, hashed: str) -> bool:
    return bcrypt.checkpw(password.encode(), hashed.encode())


def token_for(user: dict[str, Any]) -> str:
    return jwt.encode({"sub": user["id"], "role": user["role"], "exp": datetime.now(timezone.utc) + timedelta(days=7)}, JWT_SECRET, algorithm="HS256")


async def current_user(credentials: HTTPAuthorizationCredentials = Depends(security)) -> dict[str, Any]:
    if not credentials:
        raise HTTPException(status_code=401, detail="Authentication required")
    try:
        payload = jwt.decode(credentials.credentials, JWT_SECRET, algorithms=["HS256"])
        user = await db.users.find_one({"id": payload["sub"]}, {"_id": 0})
    except (jwt.PyJWTError, KeyError):
        user = None
    if not user:
        raise HTTPException(status_code=401, detail="Invalid or expired session")
    return user


async def teacher_only(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if user["role"] != "teacher":
        raise HTTPException(status_code=403, detail="Teacher access required")
    return user


class LoginBody(BaseModel):
    email: str
    password: str
    role: str


class RegisterBody(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    email: str
    password: str = Field(min_length=6)
    department: str
    section: str


class ClassBody(BaseModel):
    subject_id: str
    department_id: str
    section_id: str
    classroom_id: str
    class_date: str
    start_time: str
    end_time: str
    description: str = ""
    status: str = "scheduled"


class AnnouncementBody(BaseModel):
    title: str = Field(min_length=2, max_length=100)
    message: str = Field(min_length=2, max_length=1000)
    section_id: str
    priority: str = "normal"


class PushTokenBody(BaseModel):
    platform: str
    device_token: str


async def public_user(user: dict[str, Any]) -> dict[str, Any]:
    return {k: user.get(k) for k in ("id", "name", "email", "role", "department_id", "section_id")}


async def notify_section(section_id: str, title: str, message: str, kind: str, class_id: Optional[str] = None) -> None:
    users = await db.users.find({"section_id": section_id, "role": "student"}, {"_id": 0, "id": 1}).to_list(500)
    recipients = [u["id"] for u in users]
    if not recipients:
        return
    docs = [{"id": uid("not"), "user_id": user_id, "title": title, "message": message, "kind": kind, "class_id": class_id, "read": False, "created_at": now_iso()} for user_id in recipients]
    await db.notifications.insert_many(docs)


async def related_class(class_doc: dict[str, Any]) -> dict[str, Any]:
    class_doc = {k: v for k, v in class_doc.items() if k != "_id"}
    subject = await db.subjects.find_one({"id": class_doc["subject_id"]}, {"_id": 0})
    department = await db.departments.find_one({"id": class_doc["department_id"]}, {"_id": 0})
    section = await db.sections.find_one({"id": class_doc["section_id"]}, {"_id": 0})
    room = await db.classrooms.find_one({"id": class_doc["classroom_id"]}, {"_id": 0})
    teacher = await db.users.find_one({"id": class_doc["teacher_id"]}, {"_id": 0, "name": 1})
    return {**class_doc, "subject": subject, "department": department, "section": section, "classroom": room, "teacher": teacher}


@api.get("/")
async def root() -> dict[str, str]:
    return {"message": "Campus Sync API"}


@api.post("/auth/register")
async def register(body: RegisterBody) -> dict[str, Any]:
    email = body.email.lower().strip()
    if await db.users.find_one({"email": email}, {"_id": 0}):
        raise HTTPException(409, "An account with this email already exists")
    department = await db.departments.find_one({"name": body.department}, {"_id": 0})
    section = await db.sections.find_one({"name": body.section, "department_id": department["id"] if department else ""}, {"_id": 0}) if department else None
    if not department or not section:
        raise HTTPException(400, "Choose a valid department and section")
    user = {"id": uid("usr"), "name": body.name.strip(), "email": email, "password_hash": hash_password(body.password), "role": "student", "department_id": department["id"], "section_id": section["id"], "created_at": now_iso()}
    await db.users.insert_one(user)
    return {"token": token_for(user), "user": await public_user(user)}


@api.post("/auth/login")
async def login(body: LoginBody) -> dict[str, Any]:
    user = await db.users.find_one({"email": body.email.lower().strip()}, {"_id": 0})
    if not user or user["role"] != body.role or not verify_password(body.password, user["password_hash"]):
        raise HTTPException(401, "Invalid email, password, or role")
    return {"token": token_for(user), "user": await public_user(user)}


@api.get("/auth/me")
async def me(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return await public_user(user)


@api.get("/metadata")
async def metadata(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    departments = await db.departments.find({}, {"_id": 0}).to_list(100)
    sections = await db.sections.find({}, {"_id": 0}).to_list(100)
    subjects = await db.subjects.find({}, {"_id": 0}).to_list(100)
    classrooms = await db.classrooms.find({}, {"_id": 0}).to_list(100)
    result: dict[str, Any] = {"departments": departments, "sections": sections, "subjects": subjects, "classrooms": classrooms}
    if user["role"] == "teacher":
        assignments = await db.teacher_assignments.find({"teacher_id": user["id"]}, {"_id": 0}).to_list(200)
        section_ids = {a["section_id"] for a in assignments}
        subject_ids = {a["subject_id"] for a in assignments}
        result["my_sections"] = [s for s in sections if s["id"] in section_ids]
        result["my_subjects"] = [s for s in subjects if s["id"] in subject_ids]
    return result


@api.get("/sections/{section_id}/students")
async def section_students(section_id: str, teacher: dict[str, Any] = Depends(teacher_only)) -> dict[str, Any]:
    assigned = await db.teacher_assignments.find_one({"teacher_id": teacher["id"], "section_id": section_id}, {"_id": 0})
    if not assigned:
        raise HTTPException(403, "You are not assigned to this section")
    students = await db.users.find({"section_id": section_id, "role": "student"}, {"_id": 0, "id": 1, "name": 1, "email": 1}).sort("name", 1).to_list(500)
    section = await db.sections.find_one({"id": section_id}, {"_id": 0})
    return {"section": section, "count": len(students), "students": students}


@api.get("/timetable")
async def timetable(view: str = "week", start: Optional[str] = None, user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    start_date = date.fromisoformat(start) if start else date.today() - timedelta(days=date.today().weekday())
    end_date = start_date + timedelta(days=6 if view == "week" else 0)
    query: dict[str, Any] = {"class_date": {"$gte": start_date.isoformat(), "$lte": end_date.isoformat()}}
    query["teacher_id" if user["role"] == "teacher" else "section_id"] = user["id"] if user["role"] == "teacher" else user["section_id"]
    rows = await db.timetable.find(query, {"_id": 0}).sort([("class_date", 1), ("start_time", 1)]).to_list(200)
    return [await related_class(row) for row in rows]


@api.get("/dashboard")
async def dashboard(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    today = date.today().isoformat()
    query = {"class_date": {"$gte": today}, "teacher_id" if user["role"] == "teacher" else "section_id": user["id"] if user["role"] == "teacher" else user["section_id"]}
    rows = await db.timetable.find(query, {"_id": 0}).sort([("class_date", 1), ("start_time", 1)]).to_list(5)
    notifications = await db.notifications.find({"user_id": user["id"]}, {"_id": 0}).sort("created_at", -1).to_list(3)
    announcement_query = {"$or": [{"section_id": user.get("section_id")}, {"section_id": "all"}]} if user["role"] == "student" else {"teacher_id": user["id"]}
    announcements = await db.announcements.find(announcement_query, {"_id": 0}).sort("created_at", -1).to_list(3)
    return {"upcoming": [await related_class(row) for row in rows], "notifications": notifications, "announcements": announcements}


@api.post("/classes")
async def create_class(body: ClassBody, teacher: dict[str, Any] = Depends(teacher_only)) -> dict[str, Any]:
    assignment = await db.teacher_assignments.find_one({"teacher_id": teacher["id"], "department_id": body.department_id, "section_id": body.section_id, "subject_id": body.subject_id}, {"_id": 0})
    if not assignment:
        raise HTTPException(403, "You are not assigned to this department, section, and subject")
    row = {"id": uid("cls"), **body.model_dump(), "teacher_id": teacher["id"], "created_at": now_iso(), "updated_at": now_iso()}
    await db.timetable.insert_one(row)
    await notify_section(body.section_id, "New class scheduled", f"{body.class_date} · {body.start_time} · {teacher['name']}", "new_class", row["id"])
    return await related_class(row)


@api.put("/classes/{class_id}")
async def update_class(class_id: str, body: ClassBody, teacher: dict[str, Any] = Depends(teacher_only)) -> dict[str, Any]:
    existing = await db.timetable.find_one({"id": class_id}, {"_id": 0})
    if not existing or existing["teacher_id"] != teacher["id"]:
        raise HTTPException(403, "You can only edit your own classes")
    assignment = await db.teacher_assignments.find_one({"teacher_id": teacher["id"], "department_id": body.department_id, "section_id": body.section_id, "subject_id": body.subject_id}, {"_id": 0})
    if not assignment:
        raise HTTPException(403, "You are not assigned to this department, section, and subject")
    updated = {**body.model_dump(), "updated_at": now_iso()}
    await db.timetable.update_one({"id": class_id}, {"$set": updated})
    kind = "cancelled" if body.status == "cancelled" else "rescheduled"
    subject = await db.subjects.find_one({"id": body.subject_id}, {"_id": 0, "name": 1})
    room = await db.classrooms.find_one({"id": body.classroom_id}, {"_id": 0, "name": 1})
    label = subject["name"] if subject else "Class"
    room_name = room["name"] if room else body.classroom_id
    change_message = f"{label} · {body.class_date} · {body.start_time}–{body.end_time} · {room_name}"
    await notify_section(body.section_id, "Class cancelled" if kind == "cancelled" else "Class rescheduled", change_message, kind, class_id)
    if existing["section_id"] != body.section_id:
        await notify_section(existing["section_id"], "Class moved to another section", f"{label} is no longer scheduled for your section.", "rescheduled", class_id)
    saved = {**existing, **updated}
    return await related_class(saved)


@api.get("/announcements")
async def announcements(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    query = {"$or": [{"section_id": user.get("section_id")}, {"section_id": "all"}]} if user["role"] == "student" else {"teacher_id": user["id"]}
    return await db.announcements.find(query, {"_id": 0}).sort("created_at", -1).to_list(100)


@api.post("/announcements")
async def create_announcement(body: AnnouncementBody, teacher: dict[str, Any] = Depends(teacher_only)) -> dict[str, Any]:
    assigned = await db.teacher_assignments.find_one({"teacher_id": teacher["id"], "section_id": body.section_id}, {"_id": 0})
    if not assigned:
        raise HTTPException(403, "You are not assigned to this section")
    announcement = {"id": uid("ann"), **body.model_dump(), "teacher_id": teacher["id"], "teacher_name": teacher["name"], "created_at": now_iso()}
    await db.announcements.insert_one(announcement)
    await notify_section(body.section_id, body.title, body.message, "announcement")
    return {k: v for k, v in announcement.items() if k != "_id"}


@api.get("/notifications")
async def notifications(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    return await db.notifications.find({"user_id": user["id"]}, {"_id": 0}).sort("created_at", -1).to_list(100)


@api.post("/notifications/{notification_id}/read")
async def mark_read(notification_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, bool]:
    await db.notifications.update_one({"id": notification_id, "user_id": user["id"]}, {"$set": {"read": True}})
    return {"ok": True}


@api.post("/register-push")
async def register_push(body: PushTokenBody, user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    # Future-ready token registration. Delivery is intentionally disabled until native push credentials are configured.
    await db.push_tokens.update_one({"user_id": user["id"], "device_token": body.device_token}, {"$set": {"user_id": user["id"], **body.model_dump(), "updated_at": now_iso()}}, upsert=True)
    return {"status": "registered", "delivery": "pending_native_credentials"}


async def seed() -> None:
    if await db.users.count_documents({}) > 0:
        return
    department = {"id": "dep_ai", "name": "Artificial Intelligence", "short_name": "AI"}
    section = {"id": "sec_s3a", "name": "S3 AI A", "department_id": department["id"], "year": "3rd Year"}
    subjects = [{"id": "sub_ml", "name": "Machine Learning", "code": "AI301"}, {"id": "sub_nlp", "name": "Natural Language Processing", "code": "AI305"}, {"id": "sub_ethics", "name": "AI Ethics", "code": "AI309"}]
    rooms = [{"id": "room_lab2", "name": "Lab 2", "building": "Innovation Block"}, {"id": "room_b204", "name": "B-204", "building": "Science Block"}]
    teacher = {"id": "usr_teacher", "name": "Dr. Maya Chen", "email": "teacher@campussync.app", "password_hash": hash_password("Teacher123!"), "role": "teacher", "department_id": department["id"], "created_at": now_iso()}
    student = {"id": "usr_student", "name": "Alex Morgan", "email": "student@campussync.app", "password_hash": hash_password("Student123!"), "role": "student", "department_id": department["id"], "section_id": section["id"], "created_at": now_iso()}
    await db.departments.insert_one(department)
    await db.sections.insert_one(section)
    await db.subjects.insert_many(subjects)
    await db.classrooms.insert_many(rooms)
    await db.users.insert_many([teacher, student])
    await db.teacher_assignments.insert_many([{"id": uid("asg"), "teacher_id": teacher["id"], "department_id": department["id"], "section_id": section["id"], "subject_id": s["id"]} for s in subjects])
    base = date.today()
    classes = [
        {"id": "cls_ml", "subject_id": "sub_ml", "department_id": department["id"], "section_id": section["id"], "classroom_id": "room_lab2", "class_date": (base + timedelta(days=1)).isoformat(), "start_time": "10:00", "end_time": "11:00", "description": "Hands-on model evaluation", "status": "scheduled", "teacher_id": teacher["id"], "created_at": now_iso(), "updated_at": now_iso()},
        {"id": "cls_nlp", "subject_id": "sub_nlp", "department_id": department["id"], "section_id": section["id"], "classroom_id": "room_b204", "class_date": (base + timedelta(days=3)).isoformat(), "start_time": "14:00", "end_time": "15:00", "description": "Sequence models", "status": "scheduled", "teacher_id": teacher["id"], "created_at": now_iso(), "updated_at": now_iso()},
    ]
    await db.timetable.insert_many(classes)
    await db.announcements.insert_one({"id": "ann_welcome", "title": "Welcome to Campus Sync", "message": "Your timetable and class updates will appear here automatically.", "section_id": section["id"], "priority": "important", "teacher_id": teacher["id"], "teacher_name": teacher["name"], "created_at": now_iso()})


async def seed_extra_students() -> None:
    extras = [
        {"id": "usr_s_priya", "name": "Priya Nair"},
        {"id": "usr_s_diego", "name": "Diego Alvarez"},
        {"id": "usr_s_sara", "name": "Sara Khan"},
        {"id": "usr_s_liam", "name": "Liam O'Brien"},
    ]
    for index, extra in enumerate(extras):
        if await db.users.find_one({"id": extra["id"]}, {"_id": 0}):
            continue
        await db.users.insert_one({
            "id": extra["id"],
            "name": extra["name"],
            "email": f"{extra['id'].replace('usr_s_', '')}@campussync.app",
            "password_hash": hash_password("Student123!"),
            "role": "student",
            "department_id": "dep_ai",
            "section_id": "sec_s3a",
            "created_at": now_iso(),
        })


app.include_router(api)
app.add_middleware(CORSMiddleware, allow_credentials=True, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


@app.on_event("startup")
async def startup() -> None:
    await seed()
    await seed_extra_students()


@app.on_event("shutdown")
async def shutdown() -> None:
    client.close()