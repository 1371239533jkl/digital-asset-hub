# 素材中心 · 前端（Asset Hub Web）

独立于 `Media-hub` 的新数据中台前端，对接「图片视频素材中台 API」v3.1.0。
以总部管理端为主；登录页支持管理员与员工/审核账号两种入口，员工进入 `/staff` 素材中心，另外保留管理端的「员工视角」预览页（`/assets/:id`）。
生产后端不在本仓库；`backend/` 是按同一份 OpenAPI 规范实现的 **本地 FastAPI 联调服务**（见下文）。

- 接口规范：`docs/openapi.json`（v3.1.0，来源 `https://dssczt.shininghouse.vip/go/sczt/v1/api-docs`）
- 设计令牌：源自 Ardot 文件 734820516311557 导出的 `tokens.json`，已落到 `tailwind.config.js`（颜色/间距/阴影）与 `src/style.css`（组件类）；`tokens.json` 与设计说明文档不在本仓库

## 当前状态：预览模式（开发环境默认开启）

登录由 `src/mock/accounts.ts` 的本地账号目录校验，会真实区分管理员与非管理员：

| 账号 | 密码 | 身份 | 结果 |
| --- | --- | --- | --- |
| `admin` | `admin123` | 林静怡 · 总部素材组 | 进入管理后台 |
| `ops` | `ops123` | 陈昊 · 总部素材组 | 进入管理后台 |
| `staff` | `staff123` | 陈晓雯 · 门店员工 | 预览模式仍**拦截**；员工登录请切真实后端 |

密码错误会提示「密码不正确」。

- 登录态保存在 `localStorage`（键 `assethub_preview_user`），刷新保持；点退出登录回到登录页
- 管理端用到的接口全部由 `src/mock/` 的内存演示数据驱动（含分页、筛选、上下架、上传/下载模拟）
- 顶栏右上角有「演示数据」标识
- 上传会模拟进度并落库到内存；下载会生成一个占位文本文件，用于验证交互链路
- 登录页的「员工登录」在预览模式不可用（缺少员工端 mock 数据），连接真实后端后可用

**接口上线后切回真实后端**：`npm run build` 的生产包默认就是真实后端（`VITE_PREVIEW` 只在开发环境默认开启），
避免漏配环境变量把演示后台发上线。想在开发环境也用真实接口，在项目根目录新建 `.env.local`：

```
VITE_PREVIEW=false
```

重启 `npm run dev` 即恢复真实登录与真实接口。

## 本地 FastAPI 后端（backend/）

远程 Go 后端不可用时，可用仓库内的 FastAPI 实现跑通全部接口：

```cmd
cd backend
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m uvicorn app.main:app --reload --port 8000
```

- 接口文档：http://127.0.0.1:8000/docs
- 演示账号：`admin / admin123`、`ops / ops123`、审核 `zssj / review123`
- 员工登录：手机号 `13711112222` + `300465300465`（陈晓雯）
- 数据与文件保存在 `backend/data/`（已忽略提交），首次启动自动生成演示数据
- 数据库默认 SQLite，也支持 MySQL：复制 `backend/.env.example` 为 `.env`，把 `ASSETHUB_DB_DRIVER` 改为 `mysql` 并填连接信息，然后运行 `backend/setup_db.py`
- 仓库根目录 `.env.local` 已配置 `VITE_PREVIEW=false` 与 `VITE_PROXY_TARGET=http://127.0.0.1:8000`，直接 `npm run dev` 即可联调

实现细节、能力边界与环境变量见 `backend/README.md`。

## 技术栈

Vite 8 · Vue 3.5 · TypeScript · Vue Router 4 · Tailwind CSS 3（令牌化主题，无 UI 组件库）

## 快速开始

```cmd
cd /d "d:\Program Files\Projects\asset-hub-web"
npm install
npm run dev
```

- 开发地址：**http://127.0.0.1:5273**
- 生产构建：`npm run build`（`vue-tsc` 类型检查 + Vite 打包到 `dist/`）
- 预览构建：`npm run preview`（4173）

> 端口固定为 **5273**：本机 5173 常被其他 Vite 项目占用，被占用时 Vite 会静默换端口，
> 导致 `/api` 代理打到别的服务上（表现为接口莫名 404）。

## 登录与角色

| 入口 | 账号 | 落地页 | 能力 |
| --- | --- | --- | --- |
| 管理员登录 | `admin / admin123`、`ops / ops123` | `/portal` | 全部管理端页面 |
| 员工登录 | 手机号 + 密码，如 `13711112222 / 300465300465` | `/staff/tasks` | 任务、素材、下载三个页面，可领取任务、预览与下载 |
| 员工登录（审核账号） | `zssj / review123` | `/staff/tasks` | 只读空列表，不能领取/预览/下载 |

- 员工端三个页面：`/staff/tasks`、`/staff/assets`、`/staff/downloads`，顶部导航切换
- 员工首次登录若 `mustChangePassword=true`，会强制弹出改密窗口，改密后自动加载业务数据
- 员工只能看已上架素材；活动包/包内素材下载前需先领取对应任务（过期任务仍可下载）
- 下载页调用本地扩展接口 `GET /api/downloads`，从服务端 `download_logs` 返回本人记录，支持分页、关键词搜索与重新下载；管理端「下载记录」仍是全量审计
- 非管理员访问 `/portal/**` 会被送回 `/staff/tasks`，管理员访问 `/staff/**` 会被送回 `/portal`

## 后端与代理

开发环境由 Vite 把 `/api` 代理到后端，避免跨域与 Cookie `SameSite` 问题：

| 配置 | 默认值 | 说明 |
| --- | --- | --- |
| `VITE_PROXY_TARGET` | `http://192.168.30.239:20011` | 代理目标，改后端地址时设置 |
| `VITE_API_BASE` | 空（即相对路径 `/api`） | 直连模式可设为 `http://192.168.30.239:20011/api` |

在项目根目录新建 `.env.local` 即可覆盖，例如：

```
VITE_PROXY_TARGET=http://192.168.30.239:20011
```

后端约定（已在 `src/api/client.ts` 统一处理）：

- 鉴权：Cookie `assethub_session`（`credentials: include`），同时兼容 `Authorization: Bearer`
- 错误体：`{ "error": { "code": "...", "message": "..." } }`
- 业务时间为北京时间 `YYYY-MM-DD HH:mm:ss`
- **ID 约定（v3.0.0）**：素材用 `assetId`（`ZSSJ` + 13 位数字），用户/员工/子账号用 `userId`（11 位大写字母+数字，虚拟预览身份为 `REVIEW`）；任务、上传会话、日志等内部对象仍是数字 `id`。请求路径里的 `{id}` 按对象类型分别传上述值
- 文件走 OSS，未配置时文件类接口返回 503

## 页面与接口映射（管理端 + 员工端）

| 页面 / 能力 | 接口 |
| --- | --- |
| 登录页 · 管理员登录 | `POST /api/auth/admin-login` |
| 登录页 · 员工/审核登录 | `POST /api/auth/employee-login` |
| 员工素材中心 · 任务列表 | `GET /api/tasks` |
| 员工素材中心 · 任务详情 | `GET /api/tasks/{id}` |
| 员工素材中心 · 领取任务 | `POST /api/tasks/{id}/claim` |
| 员工素材中心 · 已上架素材列表 | `GET /api/assets` |
| 员工素材中心 · 已上架素材详情 | `GET /api/assets/{id}` |
| 员工素材中心 · 单项预览 | `POST /api/assets/{id}/preview` |
| 员工素材中心 · 批量预览 | `POST /api/assets/previews` |
| 员工素材中心 · 下载记录 | `GET /api/downloads`（本地 FastAPI 扩展） |
| 全局 · 退出登录 | `POST /api/auth/logout` |
| 全局 · 当前身份 | `GET /api/account/me` |
| 分类 · 固定分类 | `GET /api/asset-categories` |
| 活动包内容 · 下载包内素材 | `POST /api/assets/{id}/download` |
| 素材管理 · 全部状态列表 | `GET /api/admin/assets` |
| 素材入库 · 创建素材草稿 | `POST /api/admin/assets` |
| 素材详情（管理） | `GET /api/admin/assets/{id}` |
| 素材管理 · 上架 | `POST /api/admin/assets/{id}/publish` |
| 素材管理 · 下架 | `POST /api/admin/assets/{id}/offline` |
| 素材入库 · 创建/复用上传会话 | `POST /api/admin/upload-sessions` |
| 上传 · 查询阶段 | `GET /api/admin/upload-sessions/{id}` |
| 上传 · 传输文件（二进制） | `PUT /api/admin/upload-sessions/{id}/content` |
| 上传 · 提交校验 | `POST /api/admin/upload-sessions/{id}/complete` |
| 上传 · 断点恢复 | `POST /api/admin/upload-sessions/{id}/retry` |
| 任务管理 · 管理列表 | `GET /api/admin/tasks` |
| 任务管理 · 发布任务+活动包 | `POST /api/admin/tasks` |
| 任务详情（管理） | `GET /api/admin/tasks/{id}` |
| 任务详情 · 领取明细 | `GET /api/admin/tasks/{id}/claims` |
| 文件下载 · 票据代理下载 | `GET /api/files/{ticket}` |
| 数据总览 · 大屏汇总 | `GET /api/admin/dashboard` |
| 下载记录 | `GET /api/admin/download-logs` |
| 操作日志 | `GET /api/admin/operation-logs` |
| 账号 · 修改密码（含首次强制改密） | `PUT /api/account/password` |
| 账号管理 · 子账号列表 / 创建 | `GET /api/admin/accounts`、`POST /api/admin/accounts` |
| 账号管理 · 启用 / 停用 | `PUT /api/admin/accounts/{id}/status` |
| 员工账号 · 列表（分页 / 搜索 / 状态筛选） | `GET /api/admin/employees` |
| 员工账号 · 详情 | `GET /api/admin/employees/{id}` |
| 员工账号 · 启用 / 停用 | `PUT /api/admin/employees/{id}/status` |
| 素材预览 · 单项票据 | `POST /api/admin/assets/{id}/preview` |
| 素材预览 · 列表批量票据 | `POST /api/admin/assets/previews` |
| 素材预览 · 票据内容 | `GET /api/previews/{ticket}`、`HEAD /api/previews/{ticket}` |
| 素材管理 · 删除素材与 OSS 文件 | `DELETE /api/admin/assets/{id}` |
| 素材管理 · 批量删除 | `POST /api/admin/assets/batch-delete` |

## 目录结构

```
src/
  api/
    client.ts        请求封装（Cookie/Bearer、统一错误、二进制上传、票据下载）
    types.ts         对接接口的 TypeScript 类型（对应 v2.11.0 规范）
    index.ts         按模块分组的接口方法
  composables/
    useToast.ts      全局轻提示
    useUpload.ts     上传编排：建会话 → 传文件 → 校验
    useAssetPreview.ts / useBatchPreviews.ts  预览票据申请
  stores/session.ts  登录态与角色
  router/index.ts    路由与登录守卫
  components/
    layout/AppShell.vue   顶栏 64 + 侧栏 240 骨架
    ui/                   图标、徽章、分页、空状态、弹窗、抽屉、Toast
  views/
    LoginView.vue     管理员 / 员工（含审核账号）双入口登录
    admin/            数据总览、素材管理、素材详情、素材入库、任务管理、任务详情、下载记录、操作日志、账号管理（含员工账号 / 管理子账号两个 tab）
    employee/
      StaffHomeView.vue    员工素材中心：任务 / 素材 / 下载三页（任务领取、浏览预览、下载记录）
      AssetDetailView.vue  管理端只读「员工视角」预览
  utils/format.ts
scripts/
  contract-check.mjs  前后端契约静态检查（读 docs/openapi.json 对账）
```

## 交互与约定

- **上传**：创建会话 → 以二进制流 PUT（XHR 进度条）→ 查询阶段 → 提交校验 → 创建素材草稿 / 发布任务
- **下载**：先申请短时票据，再跳转 `/api/files/{ticket}` 由浏览器保存；每次申请都会记录
- **幂等**：上传会话、发布任务、下载申请都使用 `requestId` 去重
- **状态**：素材 `DRAFT / PUBLISHED / OFFLINE`；任务包固定为 `CAMPAIGN + ARCHIVE`
- **压缩包（v3.1.0）**：ZIP / RAR / 7Z / TAR / GZ（`.tar.gz`、`.tgz`、单文件 `.gz`）；上传前按文件头识别真实类型，浏览器给的 `application/x-rar-compressed` 等别名会归一成规范 MIME
- **四态**：所有数据页均覆盖 Loading（骨架）/ Empty / Error（可重试）/ 权限受限
- **契约检查**：`node scripts/contract-check.mjs`，对账 `docs/openapi.json` 与前端调用点（路径/方法、query 参数、请求体字段、页面枚举值），发现问题退出码为 1
