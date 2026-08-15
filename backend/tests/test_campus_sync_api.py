"""Campus Sync API regression + new-feature tests.

Covers: auth, metadata role gating, section students authorization,
announcement targeting + priority + fan-out, class create/update
authorization, dashboard upcoming for reminder card, push token stub.
"""
import os
import uuid
from datetime import date, timedelta

import pytest
import requests

BASE = (os.environ.get("EXPO_PUBLIC_BACKEND_URL") or os.environ.get("EXPO_BACKEND_URL", "")).rstrip("/")

TEACHER = ("teacher@campussync.app", "Teacher123!", "teacher")
STUDENT = ("student@campussync.app", "Student123!", "student")


# ---------- fixtures ----------
@pytest.fixture(scope="session")
def client():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


def _login(client, email, password, role):
    r = client.post(f"{BASE}/api/auth/login", json={"email": email, "password": password, "role": role})
    assert r.status_code == 200, r.text
    return r.json()["token"]


@pytest.fixture(scope="session")
def teacher_token(client):
    return _login(client, *TEACHER)


@pytest.fixture(scope="session")
def student_token(client):
    return _login(client, *STUDENT)


def _h(t):
    return {"Authorization": f"Bearer {t}"}


# ---------- auth ----------
class TestAuth:
    def test_teacher_login(self, client, teacher_token):
        r = client.get(f"{BASE}/api/auth/me", headers=_h(teacher_token))
        assert r.status_code == 200
        assert r.json()["role"] == "teacher"

    def test_student_login(self, client, student_token):
        r = client.get(f"{BASE}/api/auth/me", headers=_h(student_token))
        assert r.status_code == 200
        assert r.json()["role"] == "student"

    def test_wrong_password_rejected(self, client):
        r = client.post(f"{BASE}/api/auth/login", json={"email": TEACHER[0], "password": "nope", "role": "teacher"})
        assert r.status_code == 401

    def test_wrong_role_rejected(self, client):
        # teacher creds but role=student -> 401
        r = client.post(f"{BASE}/api/auth/login", json={"email": TEACHER[0], "password": TEACHER[1], "role": "student"})
        assert r.status_code == 401


# ---------- metadata role gating ----------
class TestMetadata:
    def test_teacher_metadata_has_my_scopes(self, client, teacher_token):
        r = client.get(f"{BASE}/api/metadata", headers=_h(teacher_token))
        assert r.status_code == 200
        data = r.json()
        assert "my_sections" in data and "my_subjects" in data
        assert any(s["id"] == "sec_s3a" for s in data["my_sections"])
        assert len(data["my_subjects"]) == 3

    def test_student_metadata_no_my_scopes(self, client, student_token):
        r = client.get(f"{BASE}/api/metadata", headers=_h(student_token))
        assert r.status_code == 200
        data = r.json()
        assert "my_sections" not in data
        assert "my_subjects" not in data


# ---------- section students ----------
class TestSectionStudents:
    def test_teacher_assigned_section_returns_students(self, client, teacher_token):
        r = client.get(f"{BASE}/api/sections/sec_s3a/students", headers=_h(teacher_token))
        assert r.status_code == 200
        data = r.json()
        assert data["count"] == 5
        assert len(data["students"]) == 5
        assert all("id" in s and "name" in s for s in data["students"])

    def test_teacher_unassigned_section_403(self, client, teacher_token):
        r = client.get(f"{BASE}/api/sections/sec_does_not_exist/students", headers=_h(teacher_token))
        assert r.status_code == 403

    def test_student_forbidden(self, client, student_token):
        r = client.get(f"{BASE}/api/sections/sec_s3a/students", headers=_h(student_token))
        assert r.status_code == 403


# ---------- announcements targeting + priority + fan-out ----------
class TestAnnouncements:
    def test_teacher_creates_important_announcement_and_notifies_section(self, client, teacher_token, student_token):
        title = f"TEST_ann_{uuid.uuid4().hex[:6]}"
        body = {"title": title, "message": "TEST important message", "section_id": "sec_s3a", "priority": "important"}
        r = client.post(f"{BASE}/api/announcements", json=body, headers=_h(teacher_token))
        assert r.status_code == 200, r.text
        ann = r.json()
        assert ann["priority"] == "important"
        assert ann["section_id"] == "sec_s3a"

        # student in that section receives the notification
        r2 = client.get(f"{BASE}/api/notifications", headers=_h(student_token))
        assert r2.status_code == 200
        assert any(n["title"] == title and n["kind"] == "announcement" for n in r2.json())

        # student sees it in announcements list
        r3 = client.get(f"{BASE}/api/announcements", headers=_h(student_token))
        assert r3.status_code == 200
        assert any(a["id"] == ann["id"] for a in r3.json())

    def test_teacher_unassigned_section_403(self, client, teacher_token):
        body = {"title": "TEST_x", "message": "TEST_x", "section_id": "sec_not_mine", "priority": "normal"}
        r = client.post(f"{BASE}/api/announcements", json=body, headers=_h(teacher_token))
        assert r.status_code == 403

    def test_student_cannot_post_announcement(self, client, student_token):
        body = {"title": "TEST_x", "message": "TEST_x", "section_id": "sec_s3a", "priority": "normal"}
        r = client.post(f"{BASE}/api/announcements", json=body, headers=_h(student_token))
        assert r.status_code == 403


# ---------- classes create/update ----------
class TestClasses:
    def _class_payload(self, **overrides):
        base = {
            "subject_id": "sub_ml", "department_id": "dep_ai", "section_id": "sec_s3a",
            "classroom_id": "room_lab2", "class_date": "2099-01-15",
            "start_time": "10:00", "end_time": "11:00",
            "description": f"TEST_{uuid.uuid4().hex[:6]}", "status": "scheduled",
        }
        base.update(overrides)
        return base

    def test_teacher_create_and_persist_notifies(self, client, teacher_token, student_token):
        payload = self._class_payload()
        r = client.post(f"{BASE}/api/classes", json=payload, headers=_h(teacher_token))
        assert r.status_code == 200, r.text
        cls = r.json()
        cid = cls["id"]
        assert cls["subject"]["id"] == "sub_ml"

        # student receives new_class notification
        r2 = client.get(f"{BASE}/api/notifications", headers=_h(student_token))
        assert any(n.get("class_id") == cid and n["kind"] == "new_class" for n in r2.json())

        # update to cancelled
        payload["status"] = "cancelled"
        r3 = client.put(f"{BASE}/api/classes/{cid}", json=payload, headers=_h(teacher_token))
        assert r3.status_code == 200
        assert r3.json()["status"] == "cancelled"

        # student receives cancelled notification
        r4 = client.get(f"{BASE}/api/notifications", headers=_h(student_token))
        assert any(n.get("class_id") == cid and n["kind"] == "cancelled" for n in r4.json())

    def test_teacher_wrong_assignment_403(self, client, teacher_token):
        p = self._class_payload(subject_id="sub_none", section_id="sec_nope", department_id="dep_ai")
        r = client.post(f"{BASE}/api/classes", json=p, headers=_h(teacher_token))
        assert r.status_code == 403

    def test_student_cannot_create_class(self, client, student_token):
        r = client.post(f"{BASE}/api/classes", json=self._class_payload(), headers=_h(student_token))
        assert r.status_code == 403

    def test_update_nonexistent_class_403(self, client, teacher_token):
        r = client.put(f"{BASE}/api/classes/does_not_exist", json=self._class_payload(), headers=_h(teacher_token))
        assert r.status_code == 403


# ---------- dashboard (reminder card source) ----------
class TestDashboard:
    def test_teacher_dashboard_upcoming(self, client, teacher_token):
        r = client.get(f"{BASE}/api/dashboard", headers=_h(teacher_token))
        assert r.status_code == 200
        data = r.json()
        assert "upcoming" in data
        # dates must be today or future
        today = date.today().isoformat()
        for item in data["upcoming"]:
            assert item["class_date"] >= today

    def test_student_dashboard_upcoming(self, client, student_token):
        r = client.get(f"{BASE}/api/dashboard", headers=_h(student_token))
        assert r.status_code == 200
        assert "upcoming" in r.json()


# ---------- push token stub ----------
class TestPushToken:
    def test_register_push_returns_pending(self, client, student_token):
        r = client.post(f"{BASE}/api/register-push", json={"platform": "ios", "device_token": "TEST_" + uuid.uuid4().hex}, headers=_h(student_token))
        assert r.status_code == 200
        assert r.json()["delivery"] == "pending_native_credentials"
