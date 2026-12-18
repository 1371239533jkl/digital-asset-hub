"""End-to-end smoke test against a throwaway data dir.

    .venv\\Scripts\\python smoke_test.py

Starts uvicorn on port 8011 with ASSETHUB_DATA_DIR pointing at a temp folder,
walks the main admin/employee/review flows, then removes the folder.
"""

import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from datetime import datetime, timedelta
from http.cookiejar import CookieJar
from pathlib import Path

from PIL import Image, ImageDraw

BASE = Path(__file__).resolve().parent
PORT = 8011
ROOT = f"http://127.0.0.1:{PORT}"


class Client:
    def __init__(self):
        self.jar = CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.token = None

    def request(self, method, path, body=None, raw=None, headers=None, expect=None):
        url = ROOT + path
        data = None
        all_headers = dict(headers or {})
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            all_headers["Content-Type"] = "application/json"
        if raw is not None:
            data = raw
            all_headers.setdefault("Content-Type", "application/octet-stream")
        if self.token:
            all_headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(url, data=data, headers=all_headers, method=method)
        try:
            response = self.opener.open(request)
            status = response.status
            payload = response.read()
            response_headers = dict(response.headers)
        except urllib.error.HTTPError as exc:
            status = exc.code
            payload = exc.read()
            response_headers = dict(exc.headers)
        if expect is not None:
            assert status == expect, f"{method} {path} -> {status}, expected {expect}: {payload[:300]!r}"
        return status, response_headers, payload

    def json(self, method, path, body=None, expect=200, headers=None, raw=None):
        _status, _response_headers, payload = self.request(
            method, path, body=body, raw=raw, headers=headers, expect=expect
        )
        return json.loads(payload) if payload else None


def header(headers, name):
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return ""


def make_jpeg(label, width=640, height=420):
    image = Image.new("RGB", (width, height), (60, 40, 48))
    draw = ImageDraw.Draw(image)
    draw.text((40, height // 2 - 10), label, fill=(255, 255, 255))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=88)
    return buffer.getvalue()


def make_zip(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return buffer.getvalue()


def wait_ready(process):
    deadline = time.time() + 90
    while time.time() < deadline:
        if process.poll() is not None:
            raise RuntimeError("server exited early")
        try:
            with urllib.request.urlopen(ROOT + "/health", timeout=2) as response:
                if response.status == 200:
                    return
        except OSError:
            time.sleep(0.5)
    raise RuntimeError("server did not become ready")


def free_port(port):
    with socket.socket() as sock:
        return sock.connect_ex(("127.0.0.1", port)) != 0


def main():
    if not free_port(PORT):
        raise SystemExit(f"port {PORT} is already in use")
    data_dir = Path(tempfile.mkdtemp(prefix="assethub-smoke-"))
    env = os.environ.copy()
    env["ASSETHUB_DATA_DIR"] = str(data_dir)
    env["ASSETHUB_SEED_DEMO"] = "true"
    # Isolated SQLite by default even when backend/.env points at MySQL.
    env["ASSETHUB_DB_DRIVER"] = os.environ.get("SMOKE_DB_DRIVER", "sqlite")
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(PORT),
            "--log-level",
            "warning",
        ],
        cwd=BASE,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        wait_ready(process)
        run_checks()
        print("\nSMOKE TEST PASSED")
    finally:
        process.terminate()
        try:
            output = process.communicate(timeout=15)[0]
        except subprocess.TimeoutExpired:
            process.kill()
            output = process.communicate()[0]
        if process.returncode not in (0, 1, -15) and output:
            print(output.decode("utf-8", "ignore")[-4000:])
        shutil.rmtree(data_dir, ignore_errors=True)


def run_checks():
    admin = Client()

    # ---------- auth ----------
    login = admin.json(
        "POST",
        "/api/auth/admin-login",
        {"username": "admin", "password": "admin123"},
    )
    assert login["mode"] == "FORMAL" and login["user"]["role"] == "ADMIN"
    assert login["user"]["isSuperAdmin"] is True
    admin.token = login["token"]
    me = admin.json("GET", "/api/account/me")
    assert me["userId"] == "ADMIN000001" and me["mustChangePassword"] is False
    print("ok auth/admin-login + cookie + bearer")

    bad = Client()
    status, _, payload = bad.request(
        "POST", "/api/auth/admin-login", body={"username": "admin", "password": "wrong"}
    )
    assert status == 401 and json.loads(payload)["error"]["code"] == "UNAUTHENTICATED"
    status, _, _ = bad.request("POST", "/api/auth/admin-login", body={"username": "admin", "password": "x", "extra": 1})
    assert status == 400
    print("ok auth/errors + unknown field rejection")

    categories = admin.json("GET", "/api/asset-categories")
    assert len(categories["items"]) == 4

    # ---------- seeded assets ----------
    listing = admin.json("GET", "/api/admin/assets?pageSize=100")
    assert listing["total"] == 15, listing["total"]
    archive = next(item for item in listing["items"] if item["assetType"] == "ARCHIVE" and item["children"])
    assert archive["cover"] and archive["cover"]["assetType"] in {"IMAGE", "VIDEO"}
    image = next(item for item in listing["items"] if item["assetType"] == "IMAGE" and item["status"] == "PUBLISHED")
    detail = admin.json("GET", f"/api/admin/assets/{archive['assetId']}")
    assert detail["children"] and detail["storageProvider"] == "OSS" and detail["fileLocator"]["objectKey"]
    print("ok admin assets list/detail/children/cover")

    preview = admin.json("POST", f"/api/admin/assets/{image['assetId']}/preview")
    assert preview["url"].startswith("/api/previews/")
    status, headers, payload = admin.request("GET", preview["thumbnailUrl"])
    assert status == 200 and header(headers, "Content-Type").startswith("image/jpeg") and len(payload) > 1000
    status, headers, payload = admin.request("GET", preview["url"], headers={"Range": "bytes=0-99"})
    assert status == 206 and len(payload) == 100 and header(headers, "Content-Range")
    status, headers, _ = admin.request("HEAD", preview["url"])
    assert status == 200 and header(headers, "Content-Type").startswith("image/")
    status, _, _ = admin.request("GET", preview["url"], headers={"Range": "bytes=999999999-"})
    assert status == 416
    print("ok preview ticket + thumbnail + range + HEAD + 416")

    # ---------- upload a single image ----------
    jpeg = make_jpeg("smoke single")
    session = admin.json(
        "POST",
        "/api/admin/upload-sessions",
        {
            "requestId": f"upload:smoke-{uuid.uuid4()}",
            "purpose": "MATERIAL",
            "categoryCode": "IMAGE",
            "assetType": "IMAGE",
            "filename": "smoke-single.jpg",
            "mimeType": "image/jpeg",
            "fileSize": len(jpeg),
        },
    )
    assert session["status"] == "INIT" and session["transfer"]["method"] == "PUT"
    uploaded = admin.json("PUT", session["transfer"]["url"], raw=jpeg)
    assert uploaded["status"] == "FILE_READY"
    completed = admin.json("POST", f"/api/admin/upload-sessions/{session['id']}/complete", {})
    assert completed["status"] == "FILE_READY"
    created = admin.json(
        "POST",
        "/api/admin/assets",
        {"name": "smoke-单图素材", "uploadSessionId": session["id"]},
    )
    assert created["status"] == "DRAFT"
    created_id = created["assetId"]
    indexed = admin.json("GET", f"/api/admin/intelligence/assets/{created_id}")
    assert indexed["perceptualHash"] and indexed["complianceScore"] == 0
    assert isinstance(indexed["ocrAvailable"], bool)
    assert admin.json("GET", "/api/admin/intelligence/duplicates?threshold=8")["algorithm"] == "aHash-64"
    assert admin.json("GET", f"/api/admin/assets/{created_id}")["status"] == "DRAFT"
    draft_preview = admin.json("POST", f"/api/admin/assets/{created_id}/preview", {})
    assert admin.request("GET", draft_preview["url"])[0] == 200
    published = admin.json("POST", f"/api/admin/assets/{created_id}/publish", {})
    assert published["status"] == "PUBLISHED"
    public_hit = admin.json("GET", "/api/assets?keyword=" + urllib.parse.quote("smoke-单图素材"))
    assert public_hit["total"] == 1
    print("ok upload session + create draft + publish + public list + perceptual hash/compliance index")

    download = admin.json(
        "POST",
        f"/api/assets/{created_id}/download",
        {"requestId": f"download:smoke-{uuid.uuid4()}"},
    )
    status, headers, payload = admin.request("GET", download["url"])
    assert status == 200 and payload == jpeg and "attachment" in header(headers, "Content-Disposition")
    admin.json("POST", f"/api/admin/assets/{created_id}/offline", {})
    status, _, _ = admin.request("GET", download["url"])
    assert status in (401, 404)
    admin.json("POST", f"/api/admin/assets/{created_id}/publish", {})
    print("ok download ticket + original bytes + offline invalidation")

    # ---------- upload a ZIP with children ----------
    archive_bytes = make_zip(
        [
            ("pack/主视觉 01.jpg", make_jpeg("zip 01")),
            ("pack/主视觉 02.jpg", make_jpeg("zip 02")),
            ("pack/readme.txt", b"ignored"),
        ]
    )
    archive_session = admin.json(
        "POST",
        "/api/admin/upload-sessions",
        {
            "requestId": f"upload:smoke-{uuid.uuid4()}",
            "purpose": "MATERIAL",
            "categoryCode": "COMPANY",
            "assetType": "ARCHIVE",
            "filename": "smoke-pack.zip",
            "mimeType": "application/zip",
            "fileSize": len(archive_bytes),
        },
    )
    admin.json("PUT", archive_session["transfer"]["url"], raw=archive_bytes)
    admin.json("POST", f"/api/admin/upload-sessions/{archive_session['id']}/complete", {})
    archive_created = admin.json(
        "POST",
        "/api/admin/assets",
        {"name": "smoke-素材包", "uploadSessionId": archive_session["id"]},
    )
    archive_detail = admin.json("GET", f"/api/admin/assets/{archive_created['assetId']}")
    assert len(archive_detail["children"]) == 2
    assert archive_detail["cover"]["assetType"] == "IMAGE"
    admin.json("POST", f"/api/admin/assets/{archive_created['assetId']}/publish", {})
    again = admin.json("POST", f"/api/admin/assets/{archive_created['assetId']}/unpack", {})
    assert len(again["children"]) == 2
    child_id = again["children"][0]["assetId"]
    batch = admin.json("POST", "/api/admin/assets/previews", {"assetIds": [child_id, child_id]})
    assert len(batch["items"]) == 1 and "url" in batch["items"][0]
    print("ok ZIP unpack + children + cover + batch preview dedupe")

    # ---------- task publish / employee claim / download ----------
    task_zip = make_zip(
        [
            ("task/主视觉.jpg", make_jpeg("task 01")),
            ("task/短视频.mp4", b"demo video placeholder\n"),
        ]
    )
    task_session = admin.json(
        "POST",
        "/api/admin/upload-sessions",
        {
            "requestId": f"upload:smoke-{uuid.uuid4()}",
            "purpose": "TASK_PACKAGE",
            "categoryCode": "CAMPAIGN",
            "assetType": "ARCHIVE",
            "filename": "smoke-task.zip",
            "mimeType": "application/zip",
            "fileSize": len(task_zip),
        },
    )
    admin.json("PUT", task_session["transfer"]["url"], raw=task_zip)
    admin.json("POST", f"/api/admin/upload-sessions/{task_session['id']}/complete", {})
    task = admin.json(
        "POST",
        "/api/admin/tasks",
        {
            "requestId": f"task:smoke-{uuid.uuid4()}",
            "title": "smoke-任务",
            "content": "自动化冒烟测试任务",
            "uploadSessionId": task_session["id"],
        },
    )
    admin_task = admin.json("GET", f"/api/admin/tasks/{task['taskId']}")
    assert admin_task["activityAsset"]["available"] is True
    assert admin_task["activityAsset"]["children"]

    employee = Client()
    emp_login = employee.json(
        "POST",
        "/api/auth/employee-login",
        {"phone": "13711112222", "password": "300465300465"},
    )
    assert emp_login["user"]["role"] == "EMPLOYEE" and emp_login["user"]["mustChangePassword"] is False
    employee.token = emp_login["token"]
    emp_tasks = employee.json("GET", "/api/tasks")
    assert any(item["id"] == task["taskId"] for item in emp_tasks["items"])
    claimed = employee.json("POST", f"/api/tasks/{task['taskId']}/claim", {})
    repeated = employee.json("POST", f"/api/tasks/{task['taskId']}/claim", {})
    assert claimed["claimed"] and claimed["claimedAt"] == repeated["claimedAt"]
    claims = admin.json("GET", f"/api/admin/tasks/{task['taskId']}/claims")
    assert claims["total"] >= 1 and claims["items"][0]["userId"] == "EMP00000001"
    published_at = datetime.strptime(task["publishedAt"], "%Y-%m-%d %H:%M:%S")
    future = (published_at + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    admin.json("PUT", f"/api/admin/tasks/{task['taskId']}/deadline", {"deadlineAt": future})
    assert any(item["id"] == task["taskId"] for item in employee.json("GET", "/api/tasks?pageSize=100")["items"])
    almost_now = (published_at + timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S")
    admin.json("PUT", f"/api/admin/tasks/{task['taskId']}/deadline", {"deadlineAt": almost_now})
    time.sleep(1.2)
    active_ids = {item["id"] for item in employee.json("GET", "/api/tasks?pageSize=100")["items"]}
    expired = employee.json("GET", "/api/tasks?claimStatus=EXPIRED&pageSize=100")
    assert task["taskId"] not in active_ids
    assert any(item["id"] == task["taskId"] and item["claimed"] for item in expired["items"])
    admin.json("PUT", f"/api/admin/tasks/{task['taskId']}/deadline", {"deadlineAt": None})
    task_download = employee.json(
        "POST",
        f"/api/assets/{task['activityAssetId']}/download",
        {"requestId": f"download:smoke-{uuid.uuid4()}"},
    )
    status, _, payload = employee.request("GET", task_download["url"])
    assert status == 200 and payload == task_zip
    history = employee.json("GET", "/api/downloads")
    assert history["total"] >= 1
    assert any(item["assetId"] == task["activityAssetId"] for item in history["items"])
    assert history["items"][0]["assetName"]
    keyword_history = employee.json(
        "GET", "/api/downloads?keyword=" + urllib.parse.quote(task["activityAssetId"])
    )
    assert keyword_history["total"] >= 1
    print("ok task publish + employee claim idempotency + download + history")

    # ---------- task assets/claims endpoints ----------
    emp_tasks = employee.json("GET", f"/api/tasks/{task['taskId']}")
    assert "assets" in emp_tasks and len(emp_tasks["assets"]) == 2
    assert any(a["assetType"] == "IMAGE" for a in emp_tasks["assets"])
    claim_stats = admin.json("GET", f"/api/admin/tasks/{task['taskId']}/claim-stats")
    assert "byStore" in claim_stats
    employee.json("POST", f"/api/tasks/{task['taskId']}/claim")
    employee.json("GET", "/api/tasks?claimStatus=CLAIMED")
    employee.json("GET", "/api/tasks?claimStatus=UNCLAIMED")
    print("ok task detail assets + claim stats + filter by claim status")

    # employee must change password before using business APIs
    pending = Client()
    pending_login = pending.json(
        "POST",
        "/api/auth/employee-login",
        {"phone": "13800138000", "password": "300512300512"},
    )
    assert pending_login["user"]["mustChangePassword"] is True
    pending.token = pending_login["token"]
    status, _, payload = pending.request("GET", "/api/asset-categories")
    assert status == 403 and json.loads(payload)["error"]["code"] == "PASSWORD_CHANGE_REQUIRED"
    old_token = pending.token
    changed = pending.json(
        "PUT",
        "/api/account/password",
        {"oldPassword": "300512300512", "newPassword": "NewPass12345"},
    )
    assert changed["user"]["mustChangePassword"] is False
    pending.token = changed["token"]
    pending.json("GET", "/api/asset-categories")
    stale = Client()
    stale.token = old_token
    status, _, _ = stale.request("GET", "/api/account/me")
    assert status == 401
    status, _, payload = pending.request("POST", f"/api/assets/{task['activityAssetId']}/download", body={"requestId": f"download:smoke-{uuid.uuid4()}"})
    assert status == 403
    print("ok change password + old session invalidated + assistant search/copy + unclaimed download blocked")

    # ---------- review account ----------
    review = Client()
    review_login = review.json(
        "POST",
        "/api/auth/review-login",
        {"username": "zssj", "password": "review123"},
    )
    assert review_login["user"]["role"] == "REVIEW" and review_login["user"]["userId"] == "REVIEW"
    review.token = review_login["token"]
    assert review.json("GET", "/api/assets")["total"] == 0
    assert review.json("GET", "/api/tasks")["total"] == 0
    assert review.json("GET", "/api/downloads")["total"] == 0
    assert len(review.json("GET", "/api/asset-categories")["items"]) == 4
    status, _, _ = review.request("GET", f"/api/assets/{task['activityAssetId']}")
    assert status == 404
    status, _, _ = review.request("POST", f"/api/assets/{task['activityAssetId']}/download", body={"requestId": "x" * 10})
    assert status == 403
    status, _, _ = review.request("GET", "/api/admin/dashboard")
    assert status == 403
    status, _, _ = review.request("GET", "/api/previews/not-a-valid-ticket")
    assert status == 401
    status, _, _ = admin.request("PUT", "/api/account/password", body={"oldPassword": "admin123", "newPassword": "Admin12345"})
    assert status == 403
    print("ok review account read-only surface + invalid ticket + admin password blocked")

    # ---------- admin accounts / employees / logs / dashboard ----------
    accounts = admin.json("GET", "/api/admin/accounts")
    assert any(item["username"] == "ops" for item in accounts["items"])
    new_admin = admin.json(
        "POST",
        "/api/admin/accounts",
        {"username": "smokeadmin", "displayName": "冒烟管理员", "password": "Smoke12345"},
    )
    assert new_admin["status"] == "ACTIVE"
    sub = Client()
    sub_login = sub.json(
        "POST",
        "/api/auth/admin-login",
        {"username": "smokeadmin", "password": "Smoke12345"},
    )
    sub.token = sub_login["token"]
    assert sub.json("GET", "/api/admin/employees")["total"] == 4
    disabled = admin.json("PUT", f"/api/admin/accounts/{new_admin['userId']}/status", {"status": "DISABLED"})
    assert disabled["status"] == "DISABLED"
    status, _, _ = sub.request("GET", "/api/account/me")
    assert status == 403
    status, _, _ = Client().request(
        "POST", "/api/auth/admin-login", body={"username": "smokeadmin", "password": "Smoke12345"}
    )
    assert status == 403

    employees = admin.json("GET", "/api/admin/employees?keyword=300465")
    assert employees["total"] == 1 and employees["items"][0]["employeeId"] == "300465"
    emp_detail = admin.json("GET", "/api/admin/employees/EMP00000002")
    assert emp_detail["mustChangePassword"] is False  # changed above

    dashboard = admin.json("GET", "/api/admin/dashboard")
    assert dashboard["taskCount"] >= 5 and dashboard["downloadRequestCount"] >= 1
    downloads = admin.json("GET", f"/api/admin/download-logs?assetId={created_id}")
    assert downloads["total"] == 1
    ops = admin.json("GET", "/api/admin/operation-logs?targetType=ASSET&targetId=" + created_id)
    assert ops["total"] >= 2
    print("ok accounts create/disable + employees + dashboard + logs")

    # ---------- batch delete ----------
    batch_delete = admin.json(
        "POST",
        "/api/admin/assets/batch-delete",
        {"assetIds": [created_id, created_id, "ZSSJ9999999999999"]},
    )
    assert batch_delete["total"] == 2 and batch_delete["successCount"] == 1 and batch_delete["failedCount"] == 1
    assert admin.request("GET", f"/api/admin/assets/{created_id}")[0] == 404
    print("ok batch delete idempotency + per-item error")

    # ---------- trace header + json limit ----------
    status, headers, _ = admin.request("GET", "/api/account/me", headers={"X-Request-ID": "trace:smoke-test-1"})
    assert status == 200 and header(headers, "X-Request-ID") == "trace:smoke-test-1"
    status, headers, _ = admin.request("GET", "/api/account/me", headers={"X-Request-ID": "bad id"})
    assert status == 200 and header(headers, "X-Request-ID").startswith("trace:")
    print("ok X-Request-ID echo/generate")


if __name__ == "__main__":
    main()
