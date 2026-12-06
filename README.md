# 智能客服系统

## 项目介绍

这是一个面向电商咨询和售后的智能客服系统。顾客可以用文字、商品截图或实时语音提问，人工顾问可以在独立工作台查看上下文并接入同一段对话。

- **顾客端**支持文字聊天、图片咨询和实时语音通话。文字与语音共享会话上下文，可以从历史记录里继续咨询。
- **知识检索**为商品、物流、退换货等问题查找相关资料。仓库自带演示知识库，可用 SQLite 在本地体验，也支持用 PostgreSQL 和 pgvector 管理知识及向量。
- **人工工作台**支持查看待接入会话、接单回复和使用 AI 拟稿。配置微信通知后，可在收到转人工请求时打开链接接单。

## 使用方法

### 1. 启动后端

准备 Python 3.13 或更新版本、`uv`、Node.js 和 npm。在仓库根目录打开 PowerShell。

```powershell
cd rag_llm_server
Copy-Item .env.example .env
```

打开 `rag_llm_server/.env`，将 `ARK_API_KEY` 和 `ARK_ENDPOINT_ID` 改为可用的方舟 API Key 与模型 ID。设置 `CHAT_KNOWLEDGE_SOURCE=local` 以使用内置演示知识库，保留 `CHAT_STORE_BACKEND=sqlite` 以在本地保存会话。使用人工工作台时，在同一个文件里给 `AGENT_ACCESS_KEY` 设置自定义登录口令。

```powershell
uv sync --locked
uv run python main.py
```

后端启动后，可打开 [API 文档](http://localhost:3001/docs) 检查服务。

### 2. 启动前端

另外打开一个终端，在仓库根目录运行以下命令。

```powershell
npm ci
npm start
```

### 3. 体验客服流程

1. 打开 [顾客端](http://localhost:3000)，新建对话并发送「买后能七天无理由退货吗？」之类的问题。
2. 打开 [人工工作台](http://localhost:3000/agent)，输入配置好的口令，并将坐席设为在线。
3. 在顾客端点击「转人工顾问」，然后在工作台的「待接入」列表里接入对话并发送回复。

### 4. 开启实时语音

在 `.env` 里按模板填写火山引擎访问密钥、RTC 应用和语音识别、语音合成配置。将 `SERVER_URL` 设为云端可访问的 HTTPS 后端地址，确保 `SERVER_URL` 加上 `/api/chat_callback` 后能转发到本项目后端。重启后端后，在顾客端点击「语音通话」并允许浏览器使用麦克风。
