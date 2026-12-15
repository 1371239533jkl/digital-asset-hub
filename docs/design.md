# 企业素材管理系统 · 设计对照与重构方案

> 依据：《开题报告》《毕设选题说明》。本文件是后续编码的唯一设计基线，论文第 3、4 章（需求分析、系统设计）可直接据此展开。

## 1. 总体架构

```
┌──────────────── 浏览器（Vue 3 + TypeScript + Vite SPA）────────────────┐
│  系统管理员端        素材管理员端              门店员工端               │
└───────────────▲────────────────────────────────────────────────────────┘
                │ REST / JSON（Cookie 或 Bearer）
┌───────────────┴──────────────── FastAPI ───────────────────────────────┐
│ routers（接口层） → services（业务层） → repositories / db（数据层）    │
│ 横切：鉴权与权限依赖、审计中间件、统一错误、请求追踪 X-Request-ID      │
│ 算法组件：fingerprint（pHash/dHash） · indexing（提取/切片/倒排）       │
│          compliance（归一化 + AC 自动机 + 变体库） · llm（模型网关）     │
└──────┬───────────────────────────────┬─────────────────────────┬──────┘
       │ 结构化数据                     │ 文件本体                │ 出网（已脱敏）
   MySQL 8（开发/测试可用 SQLite）   对象存储接口（本地目录 / S3 兼容）  OpenAI 兼容大模型
```

- 数据库：生产口径为 MySQL（`utf8mb4`），SQLite 仅用于零配置开发与自动化测试；两者共用一套 DDL 生成逻辑，避免现在两份 schema 手工同步。
- 对象存储：定义 `ObjectStorage` 接口（`put / open / delete / exists / presign`），默认 `LocalStorage`（`backend/data/objects`），预留 `S3Storage`（MinIO/OSS/COS 均兼容 S3 协议）。库里只存 `storage_key`、大小、MIME、SHA-256。

## 2. 去公司化清单（已确认“彻底独立”）

| 现状 | 处理 |
| --- | --- |
| 审核账号 `zssj`、`review-login`、`review_user()` | 删除 |
| 素材编号 `ZSSJ` + 13 位随机数 | 改为自有规则 `AS{yyMMdd}{4 位日内序号}{1 位校验}`，如 `AS26121500017` |
| `docs/openapi.json`（公司 v3.1.0 契约）、`scripts/contract-check.mjs` | 删除；接口文档由 FastAPI 自动生成（`/docs`），需要时导出到 `docs/api.json` |
| 品牌 Logo、标语、“钻石世家 / SHINING HOUSE”、ICP 备案号 | 换成中性“企业素材管理系统”文字标识与自绘图标 |
| 固定分类（含 CAMPAIGN / COMPANY） | 分类改为可维护的数据表 |
| `storage_provider='OSS'`、`fileLocator.bucket` 等公司字段 | 由对象存储接口取代 |
| 前端 `src/mock`、`VITE_PREVIEW` 演示模式 | 删除，统一连本地后端；后端首启自动生成演示数据 |
| “员工手机号 + 工号两遍”的公司 ERP 登录口径 | 统一为“账号 + 密码”，员工可用手机号作为登录名 |

## 3. 角色与权限（M1）

三级角色 + 一个外部参与者：

| 角色码 | 名称 | 默认权限 |
| --- | --- | --- |
| `SYS_ADMIN` | 系统管理员 | `user:manage` `role:manage` `audit:read` `stats:read` |
| `ASSET_ADMIN` | 素材管理员 | `asset:write` `asset:publish` `asset:delete` `category:manage` `task:manage` `term:manage` `detection:review` `stats:read` |
| `STAFF` | 门店员工 | `asset:read` `asset:download` `task:claim` `assistant:use` |
| — | 大模型服务 | 外部系统，只经网关访问，不持有账号 |

- RBAC：`roles`、`permissions`、`role_permissions` 三张表，权限可由系统管理员在界面勾选调整（满足“配置权限”）。接口用 `Depends(require_perm("asset:write"))` 声明，角色变更即时生效。
- 会话：服务端会话表（token 哈希存储），HttpOnly Cookie + Bearer 两种携带方式；支持“查看我的在线会话 / 下线其他设备”；改密、停用账号时吊销全部会话与下载票据。
- 首次登录强制改密、登录失败 5 次锁定 15 分钟、密码 PBKDF2-SHA256。
- 门店：`stores` 表，员工归属门店，用于下载与领取统计按门店汇总（“总部—门店”两级）。

## 4. 模块设计

### M2 素材入库

流程：`创建上传会话 → 分片上传（可断点续传）→ 合并与完整性校验 → 入库预检 → 确认入库`。

- 会话：`POST /api/uploads`（文件名、大小、SHA-256、分片大小，默认 5 MiB）→ 返回 `uploadId`、`totalChunks`。
- 分片：`PUT /api/uploads/{id}/chunks/{index}`，每片带 `Content-MD5` 校验；`GET /api/uploads/{id}` 返回已收到的分片序号，前端据此跳过已传分片（断点续传，刷新页面后可凭本地记录续传）。
- 秒传：会话创建时若库内已有相同 SHA-256 的素材，直接提示“完全重复”。
- 格式校验：按文件头魔数识别真实类型（沿用现有压缩包识别并扩展到 JPEG/PNG/GIF/WebP/MP4/MOV/PDF/DOCX/PPTX），扩展名与真实类型不符拒绝。
- 预检：`POST /api/uploads/{id}/precheck` 返回 `{ duplicates: [...], compliance: {score, level, hits} }`；高风险或完全重复时前端要求管理员二次确认，确认结果与预检快照一起写入审计，作为 M8“拦截量”的数据来源。
- 确认：`POST /api/uploads/{id}/commit`（名称、分类、标签、描述）生成素材（状态 `DRAFT`），异步触发索引与检测。

### M3 素材管理

- 列表：关键词、分类、类型、状态、标签、上传人、时间范围、风险等级多条件筛选，**数据库侧分页**（现在是取全量再切片，需修正）。
- 详情：元数据、预览、版本信息、重复提示、合规检测结果、下载与任务引用。
- 状态机：`DRAFT → PUBLISHED ⇄ OFFLINE`，任意状态可软删除；被未结束任务引用的素材禁止删除。
- 单个 / 批量（≤100）上下架与删除，批量结果逐条返回。
- 分类：`categories` 表（名称、编码、排序、启用），素材管理员维护，有素材的分类只能停用不能删除。

### M4 相似与重复检测

- 指纹：
  - 完全相同：文件 SHA-256。
  - 相似：**pHash**（32×32 灰度 → 二维 DCT → 取左上 8×8 低频 → 与中值比较，64 bit）+ **dHash**（9×8 相邻差分，64 bit）。两者汉明距离同时低于阈值才判为相似，降低单一算法误报。
  - 现有实现只有一个名为 aHash 实为 dHash 的指纹，替换。
- 阈值：`backend/experiments/hash_eval.py` 对样本集（原图 + 缩放/压缩/裁剪/调色/加字变换 + 不相关图片）统计两种哈希的汉明距离分布，给出 ROC 与推荐阈值，写入配置；论文“实验对比方法”直接用其输出（对应参考文献 [12]）。
- 检索加速：多索引哈希（Multi-Index Hashing）。64 bit 指纹拆为 4 段 16 bit 分别建索引；由鸽巢原理，汉明距离 ≤ r 的两个指纹至少有一段距离 ≤ ⌊r/4⌋，于是对每段枚举半径 ⌊r/4⌋ 内的取值（r=10 时每段 137 个）用索引召回候选，再精确计算全长距离，无漏检且避免全库两两比较。
- 重复组：`duplicate_groups` / `duplicate_members`，组内推荐保留项（分辨率高 → 文件大 → 入库早），给出合并建议：保留项继承标签与任务引用，其余下架。
- 人工确认：素材管理员对每组选择“确认重复并合并 / 不是重复 / 忽略”，“不是重复”的成对关系记入白名单不再提示；素材详情页显示所在重复组。

### M5 内容索引与检索

- 提取：图片 OCR（Tesseract `chi_sim+eng`，未安装时降级为只索引标题/描述/标签并在界面标注）；文档 TXT/MD/CSV/HTML/DOCX/PPTX/PDF 正文。
- 切片：按段落合并到 ~300 字，相邻切片重叠 50 字，`asset_chunks` 保存原文、序号、起止偏移。
- 索引：中文用**字符二元组（bigram）+ 英文单词**分词，自建倒排表 `index_terms(term, chunk_id, tf)`，BM25 打分，标题/标签字段加权；MySQL 与 SQLite 行为一致，不依赖各自全文引擎差异。
- 检索：
  - 关键词检索：返回素材 + 命中切片高亮片段；
  - 内容相似检索：给定素材，按切片 bigram 向量余弦找相似文本素材；
  - 以图搜图：上传图片或选定素材，按 pHash 距离排序；
  - 与 M3 筛选条件组合、分页。

### M6 内容合规检测

- 归一化（同时保留到原文的偏移映射，用于标注命中位置）：全角→半角、大写→小写、繁→简（内置常用字表）、去零宽字符与插入的空格/符号、常见形近字与数字替换（如 `0→o`、`①→1`）。
- 匹配：违禁词与已确认变体构建 **Aho-Corasick 自动机**（Trie + 失败指针，对应参考文献 [7]），一次扫描标题、描述、标签、文件名、OCR/正文，输出 `{term, variant, field, start, end, severity}`。
- 变体库：`forbidden_terms`（词、类别、严重度 1–5、启用）+ `term_variants`（变体、来源 `RULE/LLM/MANUAL`、状态 `CANDIDATE/APPROVED/REJECTED`）。规则生成（拼音首字母、谐音、拆字、插符号）与大模型生成候选，**人工确认后才入库参与匹配**。
- 风险分值：`score = min(100, Σ severity × 字段权重 × 命中次数衰减)`；`≥60 高`、`30–59 中`、`<30 低`。
- 人工确认：每条命中由素材管理员标“确认违规 / 误判”，误判可一键把变体降级为 `REJECTED`；结果用于 M8 误判率。
- 评估：`backend/experiments/term_eval.py` 用构造的变体测试集统计召回率与误判率（归一化前后对比）。

### M7 任务与下载

- 任务（活动包）：标题、说明、**多个素材**、面向门店范围（全部 / 指定门店）、发布时间、截止时间；状态 `DRAFT/PUBLISHED/ENDED`。现在一个任务只能挂一个素材，改为 `task_assets` 多对多。
- 领取：员工领取后可打包下载（服务端流式生成 ZIP）；管理员查看领取明细、按门店统计领取率。
- 下载：申请短时票据（默认 5 分钟、一次性、绑定用户），`GET /api/files/{ticket}` 代理下载；每次下载写 `download_logs`（用户、门店、素材、任务、IP、UA、时间）。

### M8 审计与统计

- 操作日志：审计中间件统一记录写操作（操作人、动作、对象、前后状态、结果、请求号、IP），系统管理员查看全量。
- 下载记录：管理员全量查询；员工查看本人记录。
- 检测统计：预检拦截量（按日）、命中条数、确认违规数、误判数、**误判率 = 误判 / 已复核命中**；重复检测的确认率与节省存储量。
- 总览大屏：素材总量与类型分布、近 30 天入库/下载趋势、门店下载排行、任务领取率、检测统计、AI 助手用量。

### M9 AI 助手（员工端）

- 模型网关 `llm/gateway.py`：OpenAI 兼容 `/chat/completions`，`LLM_BASE_URL / LLM_API_KEY / LLM_MODEL` 配置；超时、重试 1 次、熔断（连续失败 N 次后冷却期内直接降级）。
- 出网脱敏：手机号、身份证号、邮箱、银行卡、URL、员工姓名/门店名（来自库内字典）替换为占位符，返回后再还原；脱敏前后对照只记长度不记原文。
- 一句话找素材：模型把“夏天 户外 饮料”转成结构化条件 `{keywords, category, assetType, tags, timeRange}`（JSON Schema 约束 + 校验），交给 M5 检索返回候选；**降级**：本地规则分词 + 同义词表直接检索。
- 生成文案：基于选中素材的标题/标签/OCR 文本生成朋友圈文案（可选风格、长度），生成结果再过 M6 合规检测后再展示；**降级**：模板文案。
- 用量统计：`llm_usage`（用户、功能、模型、输入/输出 token、耗时、是否降级、错误码），管理端按日/按人汇总。

## 5. 数据模型（核心表）

| 表 | 说明 |
| --- | --- |
| `users` `roles` `permissions` `role_permissions` `stores` `sessions` | M1 |
| `upload_sessions` `upload_chunks` | M2 |
| `assets` `asset_tags` `categories` | M3（`assets.sha256`、`storage_key`、`width/height/duration`、`risk_level`） |
| `asset_fingerprints` `duplicate_groups` `duplicate_members` `duplicate_whitelist` | M4 |
| `asset_chunks` `index_terms` | M5 |
| `forbidden_terms` `term_variants` `compliance_results` `compliance_hits` `precheck_records` | M6 |
| `tasks` `task_assets` `task_stores` `claims` `download_tickets` `download_logs` | M7 |
| `operation_logs` | M8 |
| `llm_usage` `assistant_sessions` | M9 |

完整字段与 ER 图在实现后从 DDL 导出到 `docs/schema.md`。

## 6. 接口分组（前缀 `/api`）

| 分组 | 主要接口 |
| --- | --- |
| 认证 | `POST /auth/login` `POST /auth/logout` `GET /auth/me` `PUT /auth/password` `GET/DELETE /auth/sessions` |
| 系统管理 | `/admin/users`（CRUD、启停、重置密码）`/admin/roles`（权限配置）`/admin/stores` `/admin/audit-logs` |
| 入库 | `/uploads`（会话、分片、预检、提交） |
| 素材 | `/assets`（列表、详情、编辑、上下架、删除、批量）`/categories` |
| 检测 | `/duplicates`（组、确认、合并）`/compliance`（结果、复核）`/terms`、`/terms/{id}/variants`（含生成候选） |
| 检索 | `/search`（关键词）`/search/similar`（内容/图片相似） |
| 任务与下载 | `/tasks`（管理端）`/my/tasks`（员工端领取）`/assets/{id}/download-ticket` `/files/{ticket}` `/my/downloads` |
| 统计 | `/stats/overview` `/stats/detection` `/stats/assistant` `/download-logs` |
| AI 助手 | `/assistant/search` `/assistant/copywriting` |

## 7. 前端页面

| 角色 | 页面 |
| --- | --- |
| 系统管理员 | 总览、账号管理、角色与权限、门店、审计日志、下载记录 |
| 素材管理员 | 总览、素材入库、素材管理、素材详情、重复素材、合规复核、违禁词与变体、分类管理、任务与活动包 |
| 门店员工 | 素材广场（检索 + 筛选）、素材详情、我的任务、我的下载、AI 助手 |

## 8. 现有代码的主要问题与改法

1. 路由层直接拼 SQL、业务逻辑散在 router 与 `services.py`：拆分为 `repositories/`（SQL）与 `services/`（业务），router 只做参数与权限。
2. 列表分页在 Python 里切片：改为 SQL `LIMIT/OFFSET + COUNT(*)`。
3. 两份手写 schema：改为一份表定义，按方言生成 DDL；增加版本号迁移（`meta.schema_version`）。
4. 索引与检测在请求里同步执行：改为入库后台任务（FastAPI `BackgroundTasks` + 状态字段），前端轮询状态。
5. 权限按角色硬编码（`require_admin` / `require_super_admin`）：改为权限点依赖。
6. 测试只有一个冒烟脚本：增加 `pytest` 单元测试（指纹、归一化、AC 自动机、脱敏、分片续传）与接口测试（多角色场景）。

## 9. 实施顺序

1. 后端底座：配置、数据层（单一 schema）、对象存储接口、RBAC、审计、去公司化、演示数据。
2. M2/M3：分片续传上传、预检、素材管理与分类。
3. M4/M5/M6：指纹与重复组、提取切片与倒排检索、合规检测与变体库。
4. M7/M8/M9：活动包任务、统计看板、模型网关与 AI 助手。
5. 前端：去 mock 去品牌，按三类角色重组路由与菜单，逐模块对接。
6. 测试与实验脚本：pytest、冒烟、`hash_eval.py`、`term_eval.py`；`npm run build` 与类型检查。
