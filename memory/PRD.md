# Campus Sync Product Record

## Problem statement
Campus Sync is a secure mobile college timetable and communication app connecting teachers and students through shared schedules, announcements, and relevant notifications. The critical flow is: teacher creates or edits a class → the timetable updates → affected students see the update → in-app notifications are created.

## Architecture
- Expo SDK 54 React Native mobile frontend with Expo Router, AsyncStorage session persistence, Ionicons, LinearGradient, and responsive StyleSheet layouts.
- FastAPI backend on port 8001 with JWT sessions, bcrypt password hashing, Pydantic validation, role and assignment authorization, and MongoDB via Motor.
- MongoDB collections: users, departments, sections, subjects, classrooms, teacher_assignments, timetable, announcements, notifications, and push_tokens.
- Configurable frontend API via `EXPO_PUBLIC_BACKEND_URL` (with Constants extra and `EXPO_BACKEND_URL` compatibility fallback); no production URL hardcoded.

## User personas
- Student: registers or signs in, views the section timetable, sees announcements, and receives schedule-change notifications.
- Teacher: signs in through a seeded account, manages authorized classes, reschedules/cancels their own classes, publishes announcements, and reviews their teaching schedule.

## Core requirements (static)
- Only Student and Teacher roles; no Admin role.
- Secure password storage, token sessions, backend role verification, and teacher assignment checks.
- Daily and weekly timetable views with subject, section, room, date, and time.
- Teacher create/edit/cancel workflow for authorized department/section/subject combinations.
- Student read-only timetable access based on section relationships.
- Announcements targeted to relevant sections and in-app notification center with read state.
- Seeded campus data for immediate testing.

## Implemented 2026-08-15
- Built FastAPI/MongoDB data model, startup seeding, demo users, JWT auth, student registration, and protected role-based endpoints.
- Built teacher and student mobile dashboard experiences with role-aware tabs, timetable daily/week toggle, teacher class creation/edit/cancellation sheets, and student read-only views.
- Added announcement creation and targeted visibility, schedule-change notification fan-out, notification center, mark-read behavior, and future-ready push token registration endpoint.
- Added stable test IDs for core auth, navigation, class, announcement, notification, profile, and form controls.
- Verified with Python/Expo lint, API curl checks, Expo preview smoke tests, and testing-agent regression (backend 3/3, frontend smoke pass).

## Fixed & shipped 2026-08-15 (session 2)
- Fixed Add/Edit Class bottom sheet clipping; added Class Reminders card, custom Date Picker calendar, Announcement Targeting (section + priority), and Attendance Peek. Backend added my_sections/my_subjects + /api/sections/{id}/students, +4 seeded students, fixed ObjectId leak. Greeting skips honorifics. 19/19 backend tests passed.

## Shipped 2026-08-15 (session 3) — Classroom platform (Google Classroom + timetable)
- New Courses layer: teacher creates a course (subject+dept+section); students in that section AUTO-join (membership computed dynamically from section_id, updates if section changes). Classes/timetable entries now carry course_id and derive subject/dept/section from the course — timetable and course schedule share the same data.
- New "Classes" bottom tab + Home "My Classes" preview. Course detail modal has Stream / Schedule / Materials / Students subtabs.
- Stream: teacher posts (course-scoped announcements) + delete own; students view + get notified. Schedule: course's classes with teacher add/edit/cancel (cancelled kept, marked). Materials: real file uploads (Emergent Object Storage) + links, teacher add/delete, student view/open. Students: member list with name/email.
- Conflict detection: create/edit checks teacher, classroom, and section time overlaps on the same date (409 with clear message); end<=start rejected.
- Backend: courses/materials collections; endpoints for courses + subresources, /upload + /files/{path} (token-guarded, owner/section access), stream, materials, delete routes; dashboard returns courses; idempotent migrate_courses creates a course per teacher_assignment and backfills class course_id + seeds a material and stream post. Object storage via EMERGENT_LLM_KEY (backend only).
- Authorization: all teacher actions gated by ownership; students strictly read-only on courses/schedules/membership. Verified: 31/31 backend pytest pass; frontend validated (teacher controls + student read-only) by testing agent.

## Prioritized backlog
- P0: Add native push delivery credentials and Expo notifications integration when the team is ready; keep current in-app notification behavior as the fallback.
- P1: Add richer metadata selectors for department, section, subject, and classroom instead of the current seeded MVP choices.
- P1: Add calendar date navigation and true date-specific daily timetable selection.
- P1: Add teacher assignment management and stronger production secret configuration.
- P2: Add reminder scheduling, read receipts for announcements, profile editing, and analytics.

## Remaining next tasks
1. Configure a 32+ byte production `JWT_SECRET` in the backend environment.
2. Add native push credentials and wire the prepared `/api/register-push` token flow to the managed push service.
3. Expand seed data and add richer form selectors as campus structure grows.