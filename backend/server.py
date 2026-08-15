import logging
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import bcrypt
import jwt
import requests
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, Query, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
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

STORAGE_BASE = (os.environ.get("INTEGRATION_PROXY_URL") or "").strip() or "https://integrations.emergentagent.com"
STORAGE_URL = STORAGE_BASE.rstrip("/") + "/objstore/api/v1/storage"
EMERGENT_KEY = os.environ.get("EMERGENT_LLM_KEY")
APP_NAME = "campus-sync"
_storage_key: Optional[str] = None


def init_storage() -> str:
    global _storage_key
    if _storage_key:
        return _storage_key
    resp = requests.post(f"{STORAGE_URL}/init", json={"emergent_key": EMERGENT_KEY}, timeout=30)
    resp.raise_for_status()
    _storage_key = resp.json()["storage_key"]
    return _storage_key


def put_object(path: str, data: bytes, content_type: str) -> dict[str, Any]:
    key = init_storage()
    resp = requests.put(f"{STORAGE_URL}/objects/{path}", headers={"X-Storage-Key": key, "Content-Type": content_type}, data=data, timeout=120)
    resp.raise_for_status()
    return resp.json()


def get_object(path: str) -> tuple[bytes, str]:
    global _storage_key
    key = init_storage()
    resp = requests.get(f"{STORAGE_URL}/objects/{path}", headers={"X-Storage-Key": key}, timeout=60)
    if resp.status_code == 503:
        _storage_key = None
        key = init_storage()
        resp = requests.get(f"{STORAGE_URL}/objects/{path}", headers={"X-Storage-Key": key}, timeout=60)
    resp.raise_for_status()
    return resp.content, resp.headers.get("Content-Type", "application/octet-stream")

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
    course_id: str
    classroom_id: str
    class_date: str
    start_time: str
    end_time: str
    description: str = ""
    status: str = "scheduled"


class CourseBody(BaseModel):
    subject_id: str
    department_id: str
    section_id: str
    classroom_id: Optional[str] = None
    description: str = ""


class MaterialBody(BaseModel):
    title: str = Field(min_length=1, max_length=140)
    kind: str = "note"
    url: str = ""
    description: str = ""
    storage_path: str = ""
    file_name: str = ""
    content_type: str = ""


class StreamPostBody(BaseModel):
    title: str = Field(min_length=2, max_length=120)
    message: str = Field(min_length=1, max_length=1000)
    priority: str = "normal"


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


async def enrich_course(course: dict[str, Any]) -> dict[str, Any]:
    course = {k: v for k, v in course.items() if k != "_id"}
    subject = await db.subjects.find_one({"id": course["subject_id"]}, {"_id": 0})
    department = await db.departments.find_one({"id": course["department_id"]}, {"_id": 0})
    section = await db.sections.find_one({"id": course["section_id"]}, {"_id": 0})
    room = await db.classrooms.find_one({"id": course.get("classroom_id")}, {"_id": 0}) if course.get("classroom_id") else None
    teacher = await db.users.find_one({"id": course["teacher_id"]}, {"_id": 0, "name": 1, "email": 1})
    student_count = await db.users.count_documents({"section_id": course["section_id"], "role": "student"})
    today = date.today().isoformat()
    nxt = await db.timetable.find_one({"course_id": course["id"], "status": "scheduled", "class_date": {"$gte": today}}, {"_id": 0}, sort=[("class_date", 1), ("start_time", 1)])
    next_class = await related_class(nxt) if nxt else None
    return {**course, "name": subject["name"] if subject else course.get("name", "Course"), "subject": subject, "department": department, "section": section, "classroom": room, "teacher": teacher, "student_count": student_count, "next_class": next_class}


async def can_access_course(user: dict[str, Any], course: dict[str, Any]) -> bool:
    if user["role"] == "teacher":
        return course["teacher_id"] == user["id"]
    return course["section_id"] == user.get("section_id")


async def get_course_or_403(course_id: str, user: dict[str, Any]) -> dict[str, Any]:
    course = await db.courses.find_one({"id": course_id}, {"_id": 0})
    if not course:
        raise HTTPException(404, "Course not found")
    if not await can_access_course(user, course):
        raise HTTPException(403, "You don't have access to this course")
    return course


async def ensure_no_conflict(body: "ClassBody", teacher_id: str, course: dict[str, Any], exclude_id: Optional[str] = None) -> None:
    if body.start_time >= body.end_time:
        raise HTTPException(409, "End time must be after the start time.")
    same_day = await db.timetable.find({"class_date": body.class_date, "status": {"$ne": "cancelled"}}, {"_id": 0}).to_list(500)
    for row in same_day:
        if exclude_id and row["id"] == exclude_id:
            continue
        if not (body.start_time < row["end_time"] and row["start_time"] < body.end_time):
            continue
        window = f"{row['start_time']}–{row['end_time']}"
        if row["teacher_id"] == teacher_id:
            raise HTTPException(409, f"You already have a class scheduled {window} that day.")
        if row["classroom_id"] == body.classroom_id:
            raise HTTPException(409, f"That classroom is already booked {window} that day.")
        if row["section_id"] == course["section_id"]:
            raise HTTPException(409, f"This class/section already has a class {window} that day.")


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
    scope = {"teacher_id": user["id"]} if user["role"] == "teacher" else {"section_id": user["section_id"]}
    query = {"class_date": {"$gte": today}, "status": {"$ne": "cancelled"}, **scope}
    rows = await db.timetable.find(query, {"_id": 0}).sort([("class_date", 1), ("start_time", 1)]).to_list(5)
    notifications = await db.notifications.find({"user_id": user["id"]}, {"_id": 0}).sort("created_at", -1).to_list(3)
    announcement_query = {"$or": [{"section_id": user.get("section_id")}, {"section_id": "all"}]} if user["role"] == "student" else {"teacher_id": user["id"]}
    announcements = await db.announcements.find(announcement_query, {"_id": 0}).sort("created_at", -1).to_list(3)
    courses = await db.courses.find(scope, {"_id": 0}).sort("created_at", 1).to_list(4)
    return {"upcoming": [await related_class(row) for row in rows], "notifications": notifications, "announcements": announcements, "courses": [await enrich_course(course) for course in courses]}


@api.post("/classes")
async def create_class(body: ClassBody, teacher: dict[str, Any] = Depends(teacher_only)) -> dict[str, Any]:
    course = await db.courses.find_one({"id": body.course_id, "teacher_id": teacher["id"]}, {"_id": 0})
    if not course:
        raise HTTPException(403, "You can only schedule classes for your own courses")
    await ensure_no_conflict(body, teacher["id"], course)
    row = {"id": uid("cls"), "course_id": course["id"], "subject_id": course["subject_id"], "department_id": course["department_id"], "section_id": course["section_id"], "classroom_id": body.classroom_id, "class_date": body.class_date, "start_time": body.start_time, "end_time": body.end_time, "description": body.description, "status": body.status, "teacher_id": teacher["id"], "created_at": now_iso(), "updated_at": now_iso()}
    await db.timetable.insert_one(row)
    subject = await db.subjects.find_one({"id": course["subject_id"]}, {"_id": 0, "name": 1})
    label = subject["name"] if subject else "Class"
    await notify_section(course["section_id"], "New class scheduled", f"{label} · {body.class_date} · {body.start_time} · {teacher['name']}", "new_class", row["id"])
    return await related_class(row)


@api.put("/classes/{class_id}")
async def update_class(class_id: str, body: ClassBody, teacher: dict[str, Any] = Depends(teacher_only)) -> dict[str, Any]:
    existing = await db.timetable.find_one({"id": class_id}, {"_id": 0})
    if not existing or existing["teacher_id"] != teacher["id"]:
        raise HTTPException(403, "You can only edit your own classes")
    course = await db.courses.find_one({"id": body.course_id, "teacher_id": teacher["id"]}, {"_id": 0})
    if not course:
        raise HTTPException(403, "You can only schedule classes for your own courses")
    if body.status != "cancelled":
        await ensure_no_conflict(body, teacher["id"], course, exclude_id=class_id)
    updated = {"course_id": course["id"], "subject_id": course["subject_id"], "department_id": course["department_id"], "section_id": course["section_id"], "classroom_id": body.classroom_id, "class_date": body.class_date, "start_time": body.start_time, "end_time": body.end_time, "description": body.description, "status": body.status, "updated_at": now_iso()}
    await db.timetable.update_one({"id": class_id}, {"$set": updated})
    kind = "cancelled" if body.status == "cancelled" else "rescheduled"
    subject = await db.subjects.find_one({"id": course["subject_id"]}, {"_id": 0, "name": 1})
    room = await db.classrooms.find_one({"id": body.classroom_id}, {"_id": 0, "name": 1})
    label = subject["name"] if subject else "Class"
    room_name = room["name"] if room else body.classroom_id
    change_message = f"{label} · {body.class_date} · {body.start_time}–{body.end_time} · {room_name}"
    await notify_section(course["section_id"], "Class cancelled" if kind == "cancelled" else "Class rescheduled", change_message, kind, class_id)
    saved = {**existing, **updated}
    return await related_class(saved)


@api.get("/courses")
async def list_courses(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    query = {"teacher_id": user["id"]} if user["role"] == "teacher" else {"section_id": user.get("section_id")}
    rows = await db.courses.find(query, {"_id": 0}).sort("created_at", 1).to_list(200)
    return [await enrich_course(row) for row in rows]


@api.post("/courses")
async def create_course(body: CourseBody, teacher: dict[str, Any] = Depends(teacher_only)) -> dict[str, Any]:
    assignment = await db.teacher_assignments.find_one({"teacher_id": teacher["id"], "department_id": body.department_id, "section_id": body.section_id, "subject_id": body.subject_id}, {"_id": 0})
    if not assignment:
        raise HTTPException(403, "You are not assigned to this department, section, and subject")
    if await db.courses.find_one({"teacher_id": teacher["id"], "subject_id": body.subject_id, "section_id": body.section_id}, {"_id": 0}):
        raise HTTPException(409, "You already run this course for this class/section")
    subject = await db.subjects.find_one({"id": body.subject_id}, {"_id": 0})
    course = {"id": uid("crs"), "name": subject["name"] if subject else "Course", "subject_id": body.subject_id, "department_id": body.department_id, "section_id": body.section_id, "classroom_id": body.classroom_id or None, "description": body.description, "teacher_id": teacher["id"], "created_at": now_iso()}
    await db.courses.insert_one(course)
    await notify_section(body.section_id, "New course added", f"{course['name']} is now on your dashboard.", "new_course")
    return await enrich_course(course)


@api.get("/courses/{course_id}")
async def get_course(course_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    course = await get_course_or_403(course_id, user)
    return await enrich_course(course)


@api.get("/courses/{course_id}/schedule")
async def course_schedule(course_id: str, user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    await get_course_or_403(course_id, user)
    rows = await db.timetable.find({"course_id": course_id}, {"_id": 0}).sort([("class_date", 1), ("start_time", 1)]).to_list(300)
    return [await related_class(row) for row in rows]


@api.get("/courses/{course_id}/students")
async def course_students(course_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    course = await get_course_or_403(course_id, user)
    students = await db.users.find({"section_id": course["section_id"], "role": "student"}, {"_id": 0, "id": 1, "name": 1, "email": 1}).sort("name", 1).to_list(500)
    section = await db.sections.find_one({"id": course["section_id"]}, {"_id": 0})
    return {"section": section, "count": len(students), "students": students}


@api.get("/courses/{course_id}/stream")
async def course_stream(course_id: str, user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    await get_course_or_403(course_id, user)
    return await db.announcements.find({"course_id": course_id}, {"_id": 0}).sort("created_at", -1).to_list(200)


@api.post("/courses/{course_id}/stream")
async def create_stream_post(course_id: str, body: StreamPostBody, teacher: dict[str, Any] = Depends(teacher_only)) -> dict[str, Any]:
    course = await db.courses.find_one({"id": course_id, "teacher_id": teacher["id"]}, {"_id": 0})
    if not course:
        raise HTTPException(403, "You can only post to your own courses")
    post = {"id": uid("ann"), "title": body.title, "message": body.message, "section_id": course["section_id"], "course_id": course_id, "priority": body.priority, "teacher_id": teacher["id"], "teacher_name": teacher["name"], "created_at": now_iso()}
    await db.announcements.insert_one(post)
    await notify_section(course["section_id"], body.title, body.message, "announcement")
    return {k: v for k, v in post.items() if k != "_id"}


@api.get("/courses/{course_id}/materials")
async def list_materials(course_id: str, user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    await get_course_or_403(course_id, user)
    return await db.materials.find({"course_id": course_id}, {"_id": 0}).sort("created_at", -1).to_list(200)


@api.post("/courses/{course_id}/materials")
async def add_material(course_id: str, body: MaterialBody, teacher: dict[str, Any] = Depends(teacher_only)) -> dict[str, Any]:
    course = await db.courses.find_one({"id": course_id, "teacher_id": teacher["id"]}, {"_id": 0})
    if not course:
        raise HTTPException(403, "You can only add materials to your own courses")
    material = {"id": uid("mat"), "course_id": course_id, "title": body.title, "kind": body.kind, "url": body.url, "description": body.description, "storage_path": body.storage_path, "file_name": body.file_name, "content_type": body.content_type, "teacher_id": teacher["id"], "teacher_name": teacher["name"], "created_at": now_iso()}
    await db.materials.insert_one(material)
    await notify_section(course["section_id"], "New material added", f"{body.title} in {course['name']}", "material")
    return {k: v for k, v in material.items() if k != "_id"}


@api.delete("/materials/{material_id}")
async def delete_material(material_id: str, teacher: dict[str, Any] = Depends(teacher_only)) -> dict[str, bool]:
    material = await db.materials.find_one({"id": material_id}, {"_id": 0})
    if not material or material["teacher_id"] != teacher["id"]:
        raise HTTPException(403, "You can only delete your own materials")
    await db.materials.delete_one({"id": material_id})
    return {"ok": True}


@api.delete("/announcements/{announcement_id}")
async def delete_announcement(announcement_id: str, teacher: dict[str, Any] = Depends(teacher_only)) -> dict[str, bool]:
    announcement = await db.announcements.find_one({"id": announcement_id}, {"_id": 0})
    if not announcement or announcement.get("teacher_id") != teacher["id"]:
        raise HTTPException(403, "You can only delete your own posts")
    await db.announcements.delete_one({"id": announcement_id})
    return {"ok": True}


@api.post("/upload")
async def upload_file(file: UploadFile = File(...), teacher: dict[str, Any] = Depends(teacher_only)) -> dict[str, Any]:
    data = await file.read()
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(413, "Files must be 15MB or smaller")
    ext = (file.filename or "file").rsplit(".", 1)[-1].lower() if "." in (file.filename or "") else "bin"
    path = f"{APP_NAME}/uploads/{teacher['id']}/{uuid.uuid4().hex}.{ext}"
    content_type = file.content_type or "application/octet-stream"
    try:
        result = await run_in_threadpool(put_object, path, data, content_type)
    except requests.HTTPError as exc:
        code = exc.response.status_code if exc.response is not None else 500
        if code == 402:
            raise HTTPException(402, "Storage quota reached. Please add balance to continue uploading.")
        raise HTTPException(502, "Upload failed. Please try again.")
    return {"storage_path": result["path"], "file_name": file.filename or "file", "content_type": content_type, "size": len(data)}


@api.get("/files/{path:path}")
async def download_file(path: str, token: Optional[str] = Query(None)) -> Response:
    user = None
    if token:
        try:
            payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
            user = await db.users.find_one({"id": payload["sub"]}, {"_id": 0})
        except (jwt.PyJWTError, KeyError):
            user = None
    if not user:
        raise HTTPException(401, "Authentication required")
    material = await db.materials.find_one({"storage_path": path}, {"_id": 0})
    if not material:
        raise HTTPException(404, "File not found")
    course = await db.courses.find_one({"id": material["course_id"]}, {"_id": 0})
    if not course or not await can_access_course(user, course):
        raise HTTPException(403, "You don't have access to this file")
    try:
        content, content_type = await run_in_threadpool(get_object, path)
    except requests.HTTPError:
        raise HTTPException(404, "File not found")
    return Response(content=content, media_type=content_type, headers={"Content-Disposition": f'inline; filename="{material.get("file_name", "file")}"'})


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


async def migrate_courses() -> None:
    assignments = await db.teacher_assignments.find({}, {"_id": 0}).to_list(1000)
    for assignment in assignments:
        if await db.courses.find_one({"teacher_id": assignment["teacher_id"], "subject_id": assignment["subject_id"], "section_id": assignment["section_id"]}, {"_id": 0}):
            continue
        subject = await db.subjects.find_one({"id": assignment["subject_id"]}, {"_id": 0})
        default_room = {"sub_ml": "room_lab2", "sub_nlp": "room_b204"}.get(assignment["subject_id"])
        await db.courses.insert_one({"id": uid("crs"), "name": subject["name"] if subject else "Course", "subject_id": assignment["subject_id"], "department_id": assignment["department_id"], "section_id": assignment["section_id"], "classroom_id": default_room, "description": "", "teacher_id": assignment["teacher_id"], "created_at": now_iso()})
    orphans = await db.timetable.find({"course_id": {"$exists": False}}, {"_id": 0}).to_list(1000)
    for row in orphans:
        course = await db.courses.find_one({"teacher_id": row["teacher_id"], "subject_id": row["subject_id"], "section_id": row["section_id"]}, {"_id": 0})
        if course:
            await db.timetable.update_one({"id": row["id"]}, {"$set": {"course_id": course["id"]}})
    if await db.materials.count_documents({}) == 0:
        ml = await db.courses.find_one({"subject_id": "sub_ml"}, {"_id": 0})
        if ml:
            teacher = await db.users.find_one({"id": ml["teacher_id"]}, {"_id": 0})
            teacher_name = teacher["name"] if teacher else "Campus Sync"
            await db.materials.insert_one({"id": "mat_ml_syllabus", "course_id": ml["id"], "title": "Course Syllabus & Reading List", "kind": "link", "url": "https://scikit-learn.org/stable/user_guide.html", "description": "Reference guide for the semester.", "storage_path": "", "file_name": "", "content_type": "", "teacher_id": ml["teacher_id"], "teacher_name": teacher_name, "created_at": now_iso()})
            if not await db.announcements.find_one({"id": "ann_ml_welcome"}, {"_id": 0}):
                await db.announcements.insert_one({"id": "ann_ml_welcome", "title": "Welcome to Machine Learning", "message": "Check the Schedule and Materials tabs. Our first lab covers model evaluation.", "section_id": ml["section_id"], "course_id": ml["id"], "priority": "important", "teacher_id": ml["teacher_id"], "teacher_name": teacher_name, "created_at": now_iso()})


app.include_router(api)
app.add_middleware(CORSMiddleware, allow_credentials=True, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


@app.on_event("startup")
async def startup() -> None:
    await seed()
    await seed_extra_students()
    await migrate_courses()
    try:
        await run_in_threadpool(init_storage)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Object storage init deferred: %s", exc)


@app.on_event("shutdown")
async def shutdown() -> None:
    client.close()