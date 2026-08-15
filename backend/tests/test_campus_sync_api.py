"""Campus Sync API regression + Courses/Classes/Materials/Stream tests.

Covers the Google Classroom-style feature bundle (courses tab):
- Auth regression
- /api/courses list & enrichment (student_count, next_class, etc.)
- /api/courses create (403 unassigned, 409 duplicate, 403 student)
- /api/courses/{id} + subresources (schedule / students / stream / materials)
- Stream post create + delete (own only) + student 403
- Materials upload (multipart, teacher only), add material (link + file),
  download via /api/files/{path}?token=..., delete (own only), student 403
- Classes are now course-based (course_id derives subject/dept/section)
- Conflict detection (teacher / classroom / section / bad time range)
- Timetable ↔ course.schedule consistency
- Dashboard.courses top 4 + upcoming excludes cancelled
- Regressions: metadata role gating, section students, announcements,
  push token stub.
"""
import io
import os
import uuid
from datetime import date, timedelta

import pytest
import requests

BASE = (os.environ.get("EXPO_PUBLIC_BACKEND_URL") or os.environ.get("EXPO_BACKEND_URL", "")).rstrip("/")

TEACHER = ("teacher@campussync.app", "Teacher123!", "teacher")
STUDENT = ("student@campussync.app", "Student123!", "student")


def _login(client, email, password, role):
    r = client.post(f"{BASE}/api/auth/login", json={"email": email, "password": password, "role": role})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _h(t):
    return {"Authorization": f"Bearer {t}"}


@pytest.fixture(scope="session")
def client():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


@pytest.fixture(scope="session")
def teacher_token(client):
    return _login(client, *TEACHER)


@pytest.fixture(scope="session")
def student_token(client):
    return _login(client, *STUDENT)


@pytest.fixture(scope="session")
def courses(client, teacher_token):
    """Fetch teacher's 3 seeded courses and index by subject_id."""
    r = client.get(f"{BASE}/api/courses", headers=_h(teacher_token))
    assert r.status_code == 200, r.text
    data = r.json()
    assert len(data) == 3, f"Expected 3 seeded courses, got {len(data)}"
    return {c["subject_id"]: c for c in data}


# ---------- auth regression ----------
class TestAuth:
    def test_teacher_login(self, client, teacher_token):
        r = client.get(f"{BASE}/api/auth/me", headers=_h(teacher_token))
        assert r.status_code == 200 and r.json()["role"] == "teacher"

    def test_student_login(self, client, student_token):
        r = client.get(f"{BASE}/api/auth/me", headers=_h(student_token))
        assert r.status_code == 200 and r.json()["role"] == "student"

    def test_wrong_password(self, client):
        r = client.post(f"{BASE}/api/auth/login", json={"email": TEACHER[0], "password": "nope", "role": "teacher"})
        assert r.status_code == 401


# ---------- metadata regression ----------
class TestMetadata:
    def test_teacher_has_scopes(self, client, teacher_token):
        r = client.get(f"{BASE}/api/metadata", headers=_h(teacher_token))
        assert r.status_code == 200
        d = r.json()
        assert any(s["id"] == "sec_s3a" for s in d["my_sections"])
        assert len(d["my_subjects"]) == 3

    def test_student_no_scopes(self, client, student_token):
        r = client.get(f"{BASE}/api/metadata", headers=_h(student_token))
        assert r.status_code == 200 and "my_sections" not in r.json()


# ---------- courses ----------
class TestCoursesList:
    def test_teacher_sees_three_enriched_courses(self, client, teacher_token, courses):
        # subjects present
        assert set(courses.keys()) == {"sub_ml", "sub_nlp", "sub_ethics"}
        for course in courses.values():
            assert course["student_count"] == 5
            assert course["department"]["id"] == "dep_ai"
            assert course["section"]["id"] == "sec_s3a"
            assert course["teacher"]["name"] == "Dr. Maya Chen"
        # ML has a scheduled next class per seed
        assert courses["sub_ml"]["next_class"] is not None
        assert courses["sub_ml"]["next_class"]["subject"]["id"] == "sub_ml"

    def test_student_sees_section_courses(self, client, student_token):
        r = client.get(f"{BASE}/api/courses", headers=_h(student_token))
        assert r.status_code == 200
        data = r.json()
        assert len(data) == 3
        assert all(c["section_id"] == "sec_s3a" for c in data)


class TestCoursesCreate:
    def test_student_cannot_create(self, client, student_token):
        body = {"subject_id": "sub_ml", "department_id": "dep_ai", "section_id": "sec_s3a"}
        r = client.post(f"{BASE}/api/courses", json=body, headers=_h(student_token))
        assert r.status_code == 403

    def test_teacher_unassigned_403(self, client, teacher_token):
        body = {"subject_id": "sub_ml", "department_id": "dep_ai", "section_id": "sec_does_not_exist"}
        r = client.post(f"{BASE}/api/courses", json=body, headers=_h(teacher_token))
        assert r.status_code == 403

    def test_teacher_duplicate_409(self, client, teacher_token):
        # ML already exists via migrate_courses
        body = {"subject_id": "sub_ml", "department_id": "dep_ai", "section_id": "sec_s3a"}
        r = client.post(f"{BASE}/api/courses", json=body, headers=_h(teacher_token))
        assert r.status_code == 409


class TestCourseDetail:
    def test_teacher_owner_200(self, client, teacher_token, courses):
        cid = courses["sub_ml"]["id"]
        r = client.get(f"{BASE}/api/courses/{cid}", headers=_h(teacher_token))
        assert r.status_code == 200
        assert r.json()["id"] == cid

    def test_student_member_can_access(self, client, student_token, courses):
        cid = courses["sub_ml"]["id"]
        r = client.get(f"{BASE}/api/courses/{cid}", headers=_h(student_token))
        assert r.status_code == 200

    def test_unknown_course_404(self, client, teacher_token):
        r = client.get(f"{BASE}/api/courses/crs_does_not_exist", headers=_h(teacher_token))
        assert r.status_code == 404

    def test_course_students_count(self, client, teacher_token, courses):
        cid = courses["sub_ml"]["id"]
        r = client.get(f"{BASE}/api/courses/{cid}/students", headers=_h(teacher_token))
        assert r.status_code == 200 and r.json()["count"] == 5

    def test_course_schedule_and_timetable_consistency(self, client, teacher_token, courses):
        cid = courses["sub_ml"]["id"]
        r = client.get(f"{BASE}/api/courses/{cid}/schedule", headers=_h(teacher_token))
        assert r.status_code == 200
        schedule_ids = {row["id"] for row in r.json()}
        # timetable for next 4 weeks
        start = (date.today() - timedelta(days=date.today().weekday())).isoformat()
        r2 = client.get(f"{BASE}/api/timetable", params={"view": "week", "start": start}, headers=_h(teacher_token))
        assert r2.status_code == 200
        tt_ids = {row["id"] for row in r2.json() if row.get("course_id") == cid}
        # every timetable ML class should also appear in schedule
        assert tt_ids.issubset(schedule_ids)


# ---------- stream (course announcements) ----------
class TestStream:
    def test_teacher_can_post_and_student_receives(self, client, teacher_token, student_token, courses):
        cid = courses["sub_ml"]["id"]
        title = f"TEST_stream_{uuid.uuid4().hex[:6]}"
        r = client.post(f"{BASE}/api/courses/{cid}/stream", json={"title": title, "message": "TEST_stream body", "priority": "normal"}, headers=_h(teacher_token))
        assert r.status_code == 200, r.text
        post = r.json()
        assert post["course_id"] == cid
        # student sees it in stream
        r2 = client.get(f"{BASE}/api/courses/{cid}/stream", headers=_h(student_token))
        assert r2.status_code == 200 and any(p["id"] == post["id"] for p in r2.json())
        # student receives an in-app notification
        r3 = client.get(f"{BASE}/api/notifications", headers=_h(student_token))
        assert any(n.get("title") == title for n in r3.json())
        # cleanup: teacher can delete own post
        r4 = client.delete(f"{BASE}/api/announcements/{post['id']}", headers=_h(teacher_token))
        assert r4.status_code == 200 and r4.json()["ok"]

    def test_student_cannot_post(self, client, student_token, courses):
        cid = courses["sub_ml"]["id"]
        r = client.post(f"{BASE}/api/courses/{cid}/stream", json={"title": "TEST_nope", "message": "TEST_nope body"}, headers=_h(student_token))
        assert r.status_code == 403

    def test_cannot_delete_others_announcement(self, client, teacher_token, student_token):
        # Seeded ann_welcome belongs to the teacher; a student calling DELETE should be 403 (teacher_only guard)
        r = client.delete(f"{BASE}/api/announcements/ann_welcome", headers=_h(student_token))
        assert r.status_code == 403


# ---------- materials ----------
class TestMaterials:
    def test_student_cannot_upload(self, client, student_token):
        files = {"file": ("t.txt", io.BytesIO(b"TEST"), "text/plain")}
        r = requests.post(f"{BASE}/api/upload", files=files, headers=_h(student_token))
        assert r.status_code == 403

    def test_teacher_upload_and_add_file_material_and_download(self, client, teacher_token, student_token, courses):
        cid = courses["sub_ml"]["id"]
        payload = b"TEST_material_bytes_" + uuid.uuid4().hex.encode()
        files = {"file": ("test_upload.txt", io.BytesIO(payload), "text/plain")}
        # upload
        r = requests.post(f"{BASE}/api/upload", files=files, headers=_h(teacher_token))
        assert r.status_code == 200, r.text
        upload = r.json()
        assert upload["storage_path"].startswith("campus-sync/uploads/")
        # add material with file
        body = {"title": f"TEST_file_{uuid.uuid4().hex[:6]}", "kind": "file", "storage_path": upload["storage_path"], "file_name": upload["file_name"], "content_type": upload["content_type"]}
        r2 = client.post(f"{BASE}/api/courses/{cid}/materials", json=body, headers=_h(teacher_token))
        assert r2.status_code == 200, r2.text
        material = r2.json()
        # add material as link
        link_body = {"title": f"TEST_link_{uuid.uuid4().hex[:6]}", "kind": "link", "url": "https://example.com"}
        r3 = client.post(f"{BASE}/api/courses/{cid}/materials", json=link_body, headers=_h(teacher_token))
        assert r3.status_code == 200
        link_mat = r3.json()
        # student in section can download the file
        r4 = requests.get(f"{BASE}/api/files/{upload['storage_path']}", params={"token": student_token})
        assert r4.status_code == 200, r4.text
        assert r4.content == payload
        # unauthenticated (no token) -> 401
        r5 = requests.get(f"{BASE}/api/files/{upload['storage_path']}")
        assert r5.status_code == 401
        # list contains both materials
        r6 = client.get(f"{BASE}/api/courses/{cid}/materials", headers=_h(student_token))
        ids = {m["id"] for m in r6.json()}
        assert material["id"] in ids and link_mat["id"] in ids
        # cleanup: teacher deletes own
        for mid in (material["id"], link_mat["id"]):
            rd = client.delete(f"{BASE}/api/materials/{mid}", headers=_h(teacher_token))
            assert rd.status_code == 200 and rd.json()["ok"]

    def test_student_cannot_add_or_delete_material(self, client, student_token, courses):
        cid = courses["sub_ml"]["id"]
        r = client.post(f"{BASE}/api/courses/{cid}/materials", json={"title": "TEST_no", "kind": "link", "url": "https://x"}, headers=_h(student_token))
        assert r.status_code == 403
        # deletion of the seeded material must fail with 403 (teacher_only)
        r2 = client.delete(f"{BASE}/api/materials/mat_ml_syllabus", headers=_h(student_token))
        assert r2.status_code == 403


# ---------- classes (course-based) + conflict detection ----------
class TestClasses:
    @pytest.fixture(scope="class")
    def created_class(self, client, teacher_token, courses):
        cid = courses["sub_ethics"]["id"]  # ethics has no seeded classes -> avoid conflicts
        payload = {
            "course_id": cid,
            "classroom_id": "room_b204",
            "class_date": "2099-06-15",
            "start_time": "09:00", "end_time": "10:00",
            "description": f"TEST_{uuid.uuid4().hex[:6]}",
            "status": "scheduled",
        }
        r = client.post(f"{BASE}/api/classes", json=payload, headers=_h(teacher_token))
        assert r.status_code == 200, r.text
        return r.json()

    def test_class_created_derives_from_course(self, created_class, courses):
        assert created_class["subject"]["id"] == "sub_ethics"
        assert created_class["section_id"] == "sec_s3a"
        assert created_class["course_id"] == courses["sub_ethics"]["id"]

    def test_class_visible_in_course_schedule(self, client, teacher_token, courses, created_class):
        cid = courses["sub_ethics"]["id"]
        r = client.get(f"{BASE}/api/courses/{cid}/schedule", headers=_h(teacher_token))
        assert any(row["id"] == created_class["id"] for row in r.json())

    def test_student_cannot_create_class(self, client, student_token, courses):
        payload = {"course_id": courses["sub_ml"]["id"], "classroom_id": "room_b204", "class_date": "2099-06-16", "start_time": "09:00", "end_time": "10:00"}
        r = client.post(f"{BASE}/api/classes", json=payload, headers=_h(student_token))
        assert r.status_code == 403

    def test_unauthorized_course_id_403(self, client, teacher_token):
        payload = {"course_id": "crs_not_mine", "classroom_id": "room_b204", "class_date": "2099-06-16", "start_time": "09:00", "end_time": "10:00"}
        r = client.post(f"{BASE}/api/classes", json=payload, headers=_h(teacher_token))
        assert r.status_code == 403

    def test_conflict_same_teacher(self, client, teacher_token, courses):
        # overlaps created_class 09:00-10:00 on 2099-06-15 (same teacher/section)
        payload = {"course_id": courses["sub_nlp"]["id"], "classroom_id": "room_lab2", "class_date": "2099-06-15", "start_time": "09:30", "end_time": "10:30"}
        r = client.post(f"{BASE}/api/classes", json=payload, headers=_h(teacher_token))
        assert r.status_code == 409
        assert "already" in r.json()["detail"].lower()

    def test_end_before_start_409(self, client, teacher_token, courses):
        payload = {"course_id": courses["sub_nlp"]["id"], "classroom_id": "room_lab2", "class_date": "2099-06-17", "start_time": "11:00", "end_time": "10:00"}
        r = client.post(f"{BASE}/api/classes", json=payload, headers=_h(teacher_token))
        assert r.status_code == 409

    def test_edit_own_and_cancel_keeps_record(self, client, teacher_token, student_token, created_class):
        cid = created_class["id"]
        payload = {"course_id": created_class["course_id"], "classroom_id": created_class["classroom_id"], "class_date": created_class["class_date"], "start_time": created_class["start_time"], "end_time": created_class["end_time"], "description": "TEST_cancelled", "status": "cancelled"}
        r = client.put(f"{BASE}/api/classes/{cid}", json=payload, headers=_h(teacher_token))
        assert r.status_code == 200 and r.json()["status"] == "cancelled"
        # still findable in schedule (not deleted)
        r2 = client.get(f"{BASE}/api/courses/{created_class['course_id']}/schedule", headers=_h(teacher_token))
        assert any(row["id"] == cid and row["status"] == "cancelled" for row in r2.json())
        # student receives 'cancelled' notification
        r3 = client.get(f"{BASE}/api/notifications", headers=_h(student_token))
        assert any(n.get("class_id") == cid and n["kind"] == "cancelled" for n in r3.json())


# ---------- dashboard ----------
class TestDashboard:
    def test_dashboard_includes_courses(self, client, teacher_token):
        r = client.get(f"{BASE}/api/dashboard", headers=_h(teacher_token))
        assert r.status_code == 200
        data = r.json()
        assert "courses" in data and len(data["courses"]) >= 1
        assert len(data["courses"]) <= 4

    def test_dashboard_upcoming_excludes_cancelled(self, client, teacher_token):
        r = client.get(f"{BASE}/api/dashboard", headers=_h(teacher_token))
        assert r.status_code == 200
        for item in r.json()["upcoming"]:
            assert item["status"] != "cancelled"


# ---------- push token stub (regression) ----------
class TestPushToken:
    def test_register_push_returns_pending(self, client, student_token):
        r = client.post(f"{BASE}/api/register-push", json={"platform": "ios", "device_token": "TEST_" + uuid.uuid4().hex}, headers=_h(student_token))
        assert r.status_code == 200 and r.json()["delivery"] == "pending_native_credentials"
