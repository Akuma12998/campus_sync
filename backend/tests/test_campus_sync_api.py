import os, uuid, requests, pytest
BASE=os.environ.get("EXPO_PUBLIC_BACKEND_URL") or os.environ.get("EXPO_BACKEND_URL")

@pytest.fixture(scope="session")
def client(): return requests.Session()

def login(c,email,password,role):
 r=c.post(BASE+"/api/auth/login",json={"email":email,"password":password,"role":role}); assert r.status_code==200; d=r.json(); assert d["user"]["role"]==role; return d["token"]

def test_seeded_logins_and_timetable(client):
 t=login(client,"teacher@campussync.app","Teacher123!","teacher"); s=login(client,"student@campussync.app","Student123!","student")
 for tok in (t,s):
  r=client.get(BASE+"/api/timetable?view=week",headers={"Authorization":"Bearer "+tok}); assert r.status_code==200; assert isinstance(r.json(),list)

def test_student_cannot_create_class(client):
 tok=login(client,"student@campussync.app","Student123!","student")
 body={"subject_id":"sub_ml","department_id":"dep_ai","section_id":"sec_s3a","classroom_id":"room_lab2","class_date":"2099-01-01","start_time":"10:00","end_time":"11:00"}
 r=client.post(BASE+"/api/classes",json=body,headers={"Authorization":"Bearer "+tok}); assert r.status_code==403

def test_teacher_create_update_persist_and_student_notification(client):
 tt=login(client,"teacher@campussync.app","Teacher123!","teacher"); st=login(client,"student@campussync.app","Student123!","student")
 h={"Authorization":"Bearer "+tt}; body={"subject_id":"sub_ml","department_id":"dep_ai","section_id":"sec_s3a","classroom_id":"room_lab2","class_date":"2099-01-01","start_time":"10:00","end_time":"11:00","description":"TEST_"+uuid.uuid4().hex,"status":"scheduled"}
 r=client.post(BASE+"/api/classes",json=body,headers=h); assert r.status_code==200; cid=r.json()["id"]
 r=client.put(BASE+f"/api/classes/{cid}",json={**body,"status":"cancelled"},headers=h); assert r.status_code==200 and r.json()["status"]=="cancelled"
 r=client.get(BASE+"/api/timetable?view=week&start=2099-01-01",headers={"Authorization":"Bearer "+st}); assert r.status_code==200
 r=client.get(BASE+"/api/notifications",headers={"Authorization":"Bearer "+st}); assert r.status_code==200; assert any(n.get("class_id")==cid for n in r.json())
 n=next(n for n in r.json() if n.get("class_id")==cid); r=client.post(BASE+f"/api/notifications/{n['id']}/read",headers={"Authorization":"Bearer "+st}); assert r.status_code==200
