# 素材中台 · 本地 FastAPI 后端

按 `docs/openapi.json`（v3.1.0，42 个接口 + 预览 HEAD）实现的可运行后端，用于替代远程 Go 服务做本地联调。
原后端源码不在本仓库，接口行为以 OpenAPI 规范与前端 `src/mock` 为准。

## 启动

```cmd
cd backend
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m uvicorn app.main:app --reload --port 8000
```

- Swagger UI：http://127.0.0.1:8000/docs
- OpenAPI JSON：http://127.0.0.1:8000/openapi.json
- 健康检查：http://127.0.0.1:8000/health

首次启动会自动建库并生成演示数据与真实占位文件（图片是真实 JPEG，视频用内置 ffmpeg 生成 1 秒 MP4）。
之后修改代码无需重新生成数据。

## 数据库（SQLite / MySQL）

默认使用 SQLite，零配置。改成 MySQL：

```cmd
copy .env.example .env
```

编辑 `backend/.env`：

```env
ASSETHUB_DB_DRIVER=mysql
ASSETHUB_MYSQL_HOST=127.0.0.1
ASSETHUB_MYSQL_PORT=3306
ASSETHUB_MYSQL_USER=assethub
ASSETHUB_MYSQL_PASSWORD=你的密码
ASSETHUB_MYSQL_DATABASE=asset-hub
```

初始化（自动建库/建表/首次写演示数据，可重复执行）：

```cmd
.venv\Scripts\python setup_db.py
.venv\Scripts\python -m uvicorn app.main:app --reload --port 8000
```

如果应用账号没有 `CREATE DATABASE` 权限，先用管理员账号建库和授权：

```sql
CREATE DATABASE `asset-hub` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER 'assethub'@'%' IDENTIFIED BY '你的密码';
GRANT ALL PRIVILEGES ON `asset-hub`.* TO 'assethub'@'%';
FLUSH PRIVILEGES;
```

切换回 SQLite 只需把 `ASSETHUB_DB_DRIVER` 改成 `sqlite`，原来的 SQLite 数据仍在 `backend/data/assethub.db`。
素材文件始终保存在本地目录，不进入 MySQL。

## 与前端联调

仓库根目录的 `.env.local` 已指向本地服务：

```
VITE_PREVIEW=false
VITE_PROXY_TARGET=http://127.0.0.1:8000
```

`npm run dev` 后访问 http://127.0.0.1:5273 ，所有 `/api/**` 会经 Vite 代理到本服务。

## 自检

```cmd
.venv\Scripts\python smoke_test.py
```

脚本会在 8011 端口用临时数据目录启动一个隔离实例，覆盖登录、上传、解包、任务发布/领取、预览/下载票据、改密、审核账号、批量删除等主链路，跑完自动清理，不影响 `data/` 里的演示数据。

## 演示账号

| 身份 | 账号 | 密码 |
| --- | --- | --- |
| 超级管理员 | `admin` | `admin123` |
| 管理子账号 | `ops` | `ops123` |
| 员工（陈晓雯） | 手机号 `13711112222` | 工号重复两次：`300465300465` |
| 员工（李文静，待改密） | 手机号 `13800138000` | `300512300512` |
| 审核预览 | `zssj` | `review123` |

员工登录走 `POST /api/auth/employee-login`（phone + password）；管理员登录走 `POST /api/auth/admin-login`。
审核账号也可用 `POST /api/auth/review-login`。

## 存储与实现说明

- **文件**：保存在 `backend/data/objects/`；元数据默认在 `backend/data/assethub.db`，切到 MySQL 后存 MySQL。整个 `data/` 已加入 `.gitignore`。
- **鉴权**：HttpOnly Cookie `assethub_session`，同时返回 Bearer token（`ASSETHUB_AUTH_MODE=BOTH`）；改密后旧会话与票据全部失效。
- **状态流转**：素材 `DRAFT / PUBLISHED / OFFLINE / DELETED`（删除为软删除），上传会话 `INIT / FILE_READY / COMMITTED`。
- **压缩包**：ZIP / TAR / TAR.GZ / TGZ / 单文件 GZ 使用标准库解包；RAR / 7Z 需额外安装 `rarfile` / `py7zr`（并保证系统有 unrar），未安装时压缩包仍可上传、下载，但不会解出子素材。
- **预览缩略图**：图片用 Pillow；视频用 `imageio-ffmpeg` 自带 ffmpeg 截帧。若环境无法截帧，会返回占位 JPEG 而不是 503，保证列表不出现空白。
- **OSS**：没有接入真实 OSS，`fileLocator.bucket` 为本地配置值；所有文件接口由本服务代理。
- **ERP**：没有接入 ERP。员工必须已在本地库建档；未知手机号按规范返回 `{"mode":"MOCK"}`，不会签发凭证。
- **审核账号**：只允许当前身份、固定分类、空素材/任务列表；详情 404，预览/下载/领取/改密及管理接口 403。
- **审计**：上传、上架、下架、删除、任务发布/改期、账号创建/启停都会写入 `operation-logs`；下载申请写入 `download-logs` 并按 `requestId` 去重。
- **员工下载记录（本地扩展）**：G`ET /api/downloads` 返回当前登录用户自己的 `download_logs`（分页、`keyword` 搜索，关联素材元数据）。上游 v3.1.0 契约没有这个接口，前端契约检查里做了白名单放行。

## 可选环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `ASSETHUB_DB_DRIVER` | `sqlite` | `sqlite` / `mysql` |
| `ASSETHUB_MYSQL_HOST` | `127.0.0.1` | MySQL 地址 |
| `ASSETHUB_MYSQL_PORT` | `3306` | MySQL 端口 |
| `ASSETHUB_MYSQL_USER` | `root` | MySQL 账号 |
| `ASSETHUB_MYSQL_PASSWORD` | 空 | MySQL 密码 |
| `ASSETHUB_MYSQL_DATABASE` | `asset_hub` | 库名，首启动可自动创建 |
| `ASSETHUB_MYSQL_CHARSET` | `utf8mb4` | 连接字符集 |
| `ASSETHUB_DATA_DIR` | `backend/data` | 文件与 SQLite 目录 |
| `ASSETHUB_MAX_UPLOAD_BYTES` | 2 GiB | 单文件上传上限 |
| `ASSETHUB_MAX_ARCHIVE_BYTES` | 512 MiB | 压缩包解压总大小上限 |
| `ASSETHUB_SESSION_TTL_HOURS` | 168 | 登录有效期 |
| `ASSETHUB_PREVIEW_TTL_MINUTES` | 30 | 预览票据有效期 |
| `ASSETHUB_DOWNLOAD_TTL_MINUTES` | 5 | 下载票据有效期 |
| `ASSETHUB_AUTH_MODE` | `BOTH` | `COOKIE` / `TOKEN` / `BOTH` |
| `ASSETHUB_CORS_ORIGINS` | 本机 5273/4173 | 逗号分隔 |
| `ASSETHUB_ADMIN_USERNAME` / `ASSETHUB_ADMIN_PASSWORD` | `admin` / `admin123` | 首次建库时的超级管理员 |
| `ASSETHUB_REVIEW_USERNAME` / `ASSETHUB_REVIEW_PASSWORD` | `zssj` / `review123` | 审核账号 |
| `ASSETHUB_SEED_DEMO` | `true` | 首次启动写入演示数据 |

重置演示数据：SQLite 停止服务后删除 `backend/data/assethub.db`（或整个 `data/`）；MySQL 执行 ``DROP DATABASE `asset-hub`;``，再运行 `setup_db.py`。


## Content indexing, compliance checks, and employee assistant

- Asset ingestion generates a 64-bit aHash fingerprint for images. It extracts text from TXT, Markdown, CSV, JSON, XML, HTML, and DOCX files, then checks the content against the local demonstration term list.
- Administrators can review visually similar images by Hamming distance and inspect each asset's index and compliance results. Similarity results are review leads; the system does not merge or delete files automatically.
- Image OCR requires Tesseract and its `chi_sim` language data on the server. The API reports whether the Tesseract executable exists through `ocrAvailable`. Without OCR installed, image fingerprinting still works but image text is not extracted.
- The employee assistant searches published asset names, filenames, and extracted text with local keyword rules, then generates promotional copy from a template. It does not call an external language model. Usage is recorded in `assistant_usage` and summarized by `GET /api/admin/intelligence/metrics`.
- Demonstration compliance terms are seeded into `forbidden_terms` during database initialization. There is no administration screen for maintaining this dictionary yet; replace the sample terms with organization-approved rules before real use.

Validation commands: `npm run contract-check`, `npm run build`, and `backend/.venv/Scripts/python.exe backend/smoke_test.py`.
