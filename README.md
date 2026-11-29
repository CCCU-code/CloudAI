# 校园知识服务 Agent 智能体平台

基于 **Python / FastAPI / SQLAlchemy / Ollama / Qwen3** 搭建的校园知识服务应用，围绕公开通知、竞赛、学籍及办事资料，实现从资料采集、附件解析到检索问答、证据溯源与人工审核的完整业务链路。

项目采用 **RAG（Retrieval-Augmented Generation，检索增强生成）** 和证据约束工作流：先限定事项、年度及可见范围，再检索原文、组织回答并返回来源。这里的 Agent 指知识服务工作流；当前实现以检索、规则校验和模型调用协作为主。

**在线演示：** [zlyb.cloud](https://zlyb.cloud)（私人测试入口，需登录，依赖本机服务在线）。

## 业务问题与解决方案

| 业务问题 | 实现方案 | 主要代码 |
|---|---|---|
| 官网通知分散、附件格式不一致 | 公开站点归档、附件关联、PDF / Word / 表格解析与本地 OCR | [`school_archive.py`](app/school_archive.py)、[`ingest.py`](app/ingest.py) |
| 相似政策跨年度混用 | 年份、学期、版本及文档身份约束；区分发布日与适用年度 | [`semester.py`](app/semester.py)、[`source_versions.py`](app/source_versions.py) |
| 模型回答缺少可复核依据 | 原文证据窗口、选证核验、出处定位与版本提示 | [`evidence_windows.py`](app/evidence_windows.py)、[`model_evidence.py`](app/model_evidence.py) |
| 同义表达、简称导致召回下降 | 规则召回、BM25 关键词召回、向量语义召回并行，RRF 融合后由模型重排打分 | [`campus_search.py`](app/campus_search.py)、[`bm25_index.py`](app/bm25_index.py)、[`reranker.py`](app/reranker.py) |
| 追问丢失事项或条件 | 有界多轮语境、话题切换、年份与条件继承 | [`conversation.py`](app/conversation.py)、[`campus_qa.py`](app/campus_qa.py) |
| 候选字段被误当正式政策 | Human-in-the-loop：字段核对、待核实状态、审核发布与撤回 | [`main.py`](app/main.py)、[`model.py`](app/model.py) |
| 重复通知与中断处理 | 重复通知归并、来源关系保留、解析诊断与恢复工具 | [`duplicate_notices.py`](app/duplicate_notices.py)、[`parse_diagnostics.py`](app/parse_diagnostics.py) |

## 系统架构

```mermaid
flowchart LR
    A[官网公开页面与附件] --> B[采集归档与格式解析]
    B --> C[文档 / 切片 / 版本 / 来源关系]
    C --> D[范围过滤与混合召回]
    Q[用户问题与多轮语境] --> D
    D --> E[RRF 融合、模型重排与规则校验]
    E --> F[回答 / 原文片段 / 来源链接]
    C --> G[教师字段审核与发布]
    G --> D
```

- **API 与应用层：** FastAPI 提供问答、资料筛选、解析和管理入口；SQLAlchemy 管理文档、切片、赛事与审核状态。展示副本默认 SQLite，开发环境也实际使用过 PostgreSQL。
- **知识处理层：** 保留页面与附件的父子关系、内容位置、日期及版本；PDF 表格与 OCR 采用专门解析逻辑，避免只以扁平文本解释结构化资料。
- **检索与生成层：** 规则检索、BM25/FTS5 关键词检索和向量语义检索并行召回，经 RRF 融合后由重排模型按“直接回答程度”重新打分。BM25 索引只保存分词派生数据，正式证据仍从业务库重新读取并校验正文哈希；向量索引通过 `CAMPUS_SEMANTIC_SEARCH` 启用。任一路径不可用时独立降级，不会让整次检索失效。
- **证据治理层：** 通过 Evidence Grounding（证据约束）、Provenance（来源追踪）与 Temporal Scoping（时间范围限定），处理无依据补全、旧政策误用和来源失效问题。多轮历史只帮助理解问题，不作为政策证据。
- **联网补充：** 公开搜索与官方目录发现并行处理，读取匹配事项的官方正文；有界 TTL 缓存与同键并发合并减少重复访问，返回前仍检查资料公开状态和来源关系。

## 技术栈与工程设计

| 层次 | 技术与职责 |
|---|---|
| 服务端 | Python、FastAPI、Uvicorn、SQLAlchemy、HTTPX |
| 文档处理 | pypdf、pdfplumber、python-docx、OpenPyXL、RapidOCR |
| 模型运行 | Ollama、Qwen3、本地生成及嵌入接口 |
| 数据持久化 | SQLite 默认演示库；PostgreSQL 开发与恢复验证 |
| 交互层 | 原生 HTML / CSS / JavaScript，学生问答与教师管理页面 |
| 运维实践 | 解析恢复、来源核验、备份恢复；私人测试采用 Nginx / HTTPS 与受限 SSH 隧道 |

Dify / Docker 属于原开发环境已有集成实践；本仓库不打包 Dify 全栈、生产数据或个人网关配置。公网入口连接本机应用，模型和业务库仍依赖电脑在线。

## 学校身份与公众号接入配置

学校名称、简称、AI 辅导员名称和官网域名不再写死在业务代码中，可通过环境变量替换：

| 环境变量 | 默认值 | 作用 |
|---|---|---|
| `CAMPUS_SCHOOL_NAME` | `广东金融学院` | 页面、提示词和来源说明中的学校全称 |
| `CAMPUS_SCHOOL_SHORT_NAME` | `广金` | 页面品牌和简称 |
| `CAMPUS_ASSISTANT_NAME` | `广金 AI 辅导员` | AI 辅导员展示名称 |
| `CAMPUS_OFFICIAL_DOMAIN` | `gduf.edu.cn` | 允许导入和联网核验的主域名 |
| `CAMPUS_OFFICIAL_HOME` | `https://www.gduf.edu.cn/` | 官网采集入口 |
| `CAMPUS_ALLOWED_HOSTS` | `127.0.0.1,localhost,host.docker.internal,testserver` | Web 服务允许的 Host，公众号域名上线时必须加入 |
| `CAMPUS_ALLOWED_ORIGINS` | `http://127.0.0.1:8008,http://localhost:8008` | 允许写入请求的浏览器来源 |

例如，公众号后端域名是 `ai.example.edu.cn` 时，部署环境至少应配置：

```text
CAMPUS_ALLOWED_HOSTS=ai.example.edu.cn,127.0.0.1,localhost
CAMPUS_ALLOWED_ORIGINS=https://ai.example.edu.cn
```

注意：公众号网页或服务端调用 API 只解决接入层问题，不等于已经具备公众号消息验签、用户身份绑定、会话隔离和审计能力。正式上线前仍需完成这些能力。

## 本地运行

PDF 解析、切片、索引和问答的统一流程见 [`docs/PDF_PIPELINE.md`](docs/PDF_PIPELINE.md)。新增或重新解析 PDF 时必须按该规范执行。

以下命令为 **Windows PowerShell**，在项目根目录执行。开发环境使用 Python 3.12；需可用的 Ollama 及相应模型资源。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
ollama pull qwen3:1.7b
python scripts/index_bm25.py
ollama pull qwen3-embedding:0.6b
python scripts/index_school_knowledge.py --limit 2000 --batch-size 4
python -m uvicorn app.main:app --host 127.0.0.1 --port 8008
```

打开 `http://127.0.0.1:8008`。教师资料管理位于 `/admin`，首次中文随机口令生成于 `.secrets/admin-password.txt`；登录后可自行设置新密码。管理台支持拖放上传、查询、重新解析、下载和删除资料。微信公众平台可将学生端 HTTPS 地址配置为自定义菜单网页；服务器文字消息回调地址为 `/api/wechat/callback`，部署时设置环境变量 `WECHAT_TOKEN` 并在公众号后台配置同一 Token。微信接入部署说明见 [`docs/WECHAT_DEPLOYMENT.md`](docs/WECHAT_DEPLOYMENT.md)。导入资料后应执行 `python scripts/index_bm25.py` 重建 BM25 索引。向量语义检索需准备 `qwen3-embedding:0.6b` 并反复运行 `index_school_knowledge.py`，直到报告显示全部任务完成；未完成的部分会明确提示覆盖范围，不能宣称全库已完成向量化。

| 环境变量 | 作用 |
|---|---|
| `CAMPUS_DATA` | 独立数据目录 |
| `DATABASE_URL` | SQLAlchemy 数据库连接，未配置时使用本地 SQLite |
| `OLLAMA_URL` | Ollama 服务地址，默认本机 11434 |
| `CHAT_MODEL` / `EMBED_MODEL` | 生成模型与嵌入模型名称 |
| `CAMPUS_BM25_SEARCH` | BM25 关键词召回开关，默认 `1`；索引未构建时回退规则检索 |
| `CAMPUS_SEMANTIC_SEARCH` | 向量语义召回开关，默认 `1`；索引未完成时回退 BM25/规则检索 |
| `CAMPUS_RERANK_ENABLED` | 模型重排开关，默认 `1`；模型不可用时自动回退 RRF 排序 |
| `CAMPUS_RERANK_API_BASE` / `CAMPUS_RERANK_MODEL` | 可选独立重排服务；不配置时使用当前对话模型做有界打分 |
| `CAMPUS_RERANK_WEIGHT` | 重排分数融合权重，默认 `0.7` |
| `CAMPUS_RERANK_MIN_SCORE` | 相关性最低阈值，默认 `0.1`；全低分时返回资料不足 |

## 无 GPU 服务器模式

如果部署到没有 GPU、内存约 8GB 的 Linux 服务器，使用本目录新增的云端启动流程：服务器运行网站、数据库、PDF 解析、BM25 和 Ollama 向量检索，DeepSeek 云端只负责最终回答，不要求下载本地 8B 聊天模型。

```bash
bash scripts/install-cloud.sh
bash scripts/configure-cloud-model.sh --model deepseek-chat
ollama pull qwen3-embedding:0.6b
export CAMPUS_ALLOWED_HOSTS="你的正式域名,127.0.0.1,localhost"
export CAMPUS_ALLOWED_ORIGINS="https://你的正式域名"
bash scripts/start-cloud.sh
```

完整步骤见 [`docs/CLOUD_SERVER_DEPLOYMENT.md`](docs/CLOUD_SERVER_DEPLOYMENT.md)。原有 PDF 解析、切片、检索、证据校验和数据库处理逻辑不变。

资料上传完成后，仍按原流程发布派生索引：

```bash
.venv/bin/python scripts/index_bm25.py
.venv/bin/python scripts/index_school_knowledge.py --limit 2000 --batch-size 8 --dimensions 1024 --keep-alive 10m --retry-failed
```

## 验证、数据范围与项目状态

2026-10-15 核对时，本仓库发布范围内的应用、测试与工具代码已与当前主工作目录一致。源码同步清单见 [`SOURCE_INVENTORY.json`](SOURCE_INVENTORY.json)，检查说明见 [`VALIDATION.md`](VALIDATION.md)。

证据逻辑可在独立数据库与临时目录中运行：

```powershell
python -m pytest tests/test_model_evidence.py tests/test_evidence_windows.py -q
```

历史检索与数据库恢复记录保留在 [`validation/historical-summary.json`](validation/historical-summary.json)，标明日期、统计口径与原报告哈希。开发回归、检索召回和有限来源核对不等于总体回答准确率。

当前仓库可用于代码审阅和独立部署验证。公开待审核资料不等于教师认定的正式政策；项目不是学校官方服务，未接入学校统一身份认证。数据库、官网原件归档、模型权重、账号口令和个人服务器配置不随源码发布。
