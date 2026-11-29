# 无 GPU 云端部署

这个目录用于 4 核 8GB、没有 GPU 的服务器。服务器本机运行 FastAPI、SQLite、PDF 解析、结构切片、BM25 和 Ollama 向量检索；DeepSeek 云端 API 只负责根据检索到的资料生成最终回答。现有 PDF 解析、切片、检索、证据校验和问答业务逻辑保持不变。

## 服务器准备

建议使用 Ubuntu 24.04 LTS：

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip build-essential
curl -fsSL https://ollama.com/install.sh | sh
ollama pull qwen3-embedding:0.6b
```

把这个目录上传到服务器，例如：

```bash
cd /srv
git clone <你的代码仓库地址> campus-knowledge-agent-cloud
cd /srv/campus-knowledge-agent-cloud
```

不需要把开发机的 `data/`、`.secrets/`、`reports/`、`.venv/` 或 PDF 原始文件复制到服务器。新服务器会创建空目录，资料通过管理页面重新上传。

在 Windows 开发机上进行云端模式预验收，可先运行 `scripts/setup.ps1` 安装依赖，再运行 `scripts/configure-cloud-model.ps1` 设置 API Key，最后运行 `scripts/start-cloud.ps1`。该 Windows 启动脚本同样不会启动 Ollama。

## 安装和配置

```bash
bash scripts/install-cloud.sh
bash scripts/configure-cloud-model.sh --model deepseek-chat
```

脚本会在终端隐藏读取 API Key，并保存到 `.secrets/runtime.json`。该文件已被 Git 忽略，不能上传到代码仓库。

如果账号仍要求使用其他模型名，可以显式指定：

```bash
bash scripts/configure-cloud-model.sh --api-base https://api.deepseek.com --model deepseek-chat
```

## 启动

先在服务器上设置正式域名：

```bash
export CAMPUS_ALLOWED_HOSTS="ai.example.com,127.0.0.1,localhost"
export CAMPUS_ALLOWED_ORIGINS="https://ai.example.com"
export PORT=8008
bash scripts/start-cloud.sh
```

启动脚本不加载本地 8B 聊天模型，只使用原来的 `qwen3-embedding:0.6b` 生成向量。默认同时启用 BM25 和 Ollama 向量检索，DeepSeek 只负责生成回答。学生页面在 `/`，教师管理页在 `/admin`。

## 导入资料和建立检索

1. 打开 `https://ai.example.com/admin`，登录后拖入 PDF。
2. 等待解析状态变为可用，检查页面显示的页码和切片信息。
3. 在服务器项目目录执行：

```bash
.venv/bin/python scripts/index_bm25.py
.venv/bin/python scripts/index_school_knowledge.py \
  --limit 2000 \
  --batch-size 8 \
  --dimensions 1024 \
  --keep-alive 10m \
  --retry-failed
```

这两步分别发布关键词索引和原 `qwen3-embedding:0.6b` 语义索引。每次新增或重新解析资料后都按同一顺序执行，再通过 `/api/health` 和学生页面做一轮问答验收。

如果暂时只想验证 BM25，可以启动前设置：

```bash
export CAMPUS_SEMANTIC_SEARCH=0
```

Ollama 只承担嵌入计算，不承担回答生成；无 GPU 时生成向量会较慢，但不会加载 8B 聊天模型。

## 反向代理和微信

生产环境应让 Nginx、Caddy 或云平台负责 HTTPS，再把请求转发到 `127.0.0.1:8008`。不要直接把 Uvicorn 暴露到公网。

上传长 PDF 时，反向代理必须允许较长的响应时间；Nginx 至少设置：

```nginx
location /api/admin/upload {
    proxy_pass http://127.0.0.1:8008;
    proxy_read_timeout 30m;
    proxy_send_timeout 30m;
}
```

浏览器管理页会显示已等待时间。解析和向量生成完成前请保持页面打开。

公众号网页菜单指向学生 H5：

```text
https://ai.example.com/
```

公众号服务器回调地址：

```text
https://ai.example.com/api/wechat/callback
```

公众号 Token 通过环境变量配置：

```bash
export WECHAT_TOKEN="在公众号后台设置的同一个 Token"
```

详细验签和功能限制见 [`WECHAT_DEPLOYMENT.md`](WECHAT_DEPLOYMENT.md)。

## 常用检查

```bash
curl -fsS https://ai.example.com/api/health
curl -fsS https://ai.example.com/api/coverage
```

健康检查应能看到 `chat_backend` 为 `deepseek`。如果启动脚本提示没有 API Key，先重新执行 `scripts/configure-cloud-model.sh`，不要改动问答代码来绕过检查。
