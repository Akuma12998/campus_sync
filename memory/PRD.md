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
- Fixed the Add/Edit Class bottom sheet clipping (undefined `styles.modalContent`); wrapped ScrollView in the `modal` card with `modalScrollContent` padding so description + Publish are reachable.
- Feature: Class Reminders — dashboard `ReminderCard` computes the next scheduled class from `dashboard.upcoming`, showing a live "Starts in X" countdown (amber highlight when <=30 min) for both teachers and students.
- Feature: Date Picker — custom cross-platform `CalendarPicker` modal (month grid, prev/next nav, past days disabled) replaces manual date typing in the class form.
- Feature: Announcement Targeting — `AnnouncementForm` now fetches `metadata.my_sections`, lets teachers pick the exact target section, and adds a normal/important priority toggle; publishing fans out only to that section.
- Feature: Attendance Peek — class form calls `GET /api/sections/{id}/students` and shows student avatar chips ("N students affected") for the selected section.
- Backend: `/metadata` returns `my_sections`/`my_subjects` for teachers; new `GET /api/sections/{id}/students` (teacher-only, assignment-checked); seeded 4 extra students into sec_s3a (idempotent); fixed ObjectId leak in `POST /api/announcements`.
- UX: dashboard greeting skips honorifics (shows "Maya", not "Dr.").
- Verified: 19/19 backend pytest pass, all 4 features validated by testing agent + screenshots, lint clean.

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