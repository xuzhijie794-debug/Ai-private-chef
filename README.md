# AI 私厨

AI 私厨是一个可在家用电脑上运行的食谱助手。拍一张冰箱里的食材照片，或输入手头的食材清单，助手会识别食材、搜索菜谱，并给出做法和推荐理由。

## 功能

- **图片与文字输入**。支持常见图片格式，包括手机拍摄的 HEIC 和 HEIF 照片。
- **本地识图与食谱推荐**。通过 Ollama 运行 `qwen3.5:4b`，由 LangChain 和 LangGraph 管理对话，并按需调用 Tavily 搜索。
- **流式回复与历史记录**。回复逐步显示，SQLite 按会话保存在本机的聊天记录。
- **私有图片存储**。浏览器通过临时签名直传阿里云 OSS，FastAPI 负责授权预览和读图。

## 本地运行

需要 Python 3.10 或更新版本、Ollama、Tavily API Key 和阿里云 OSS Bucket。启动 Ollama 后，在项目根目录执行以下 Windows PowerShell 命令。

```powershell
ollama pull qwen3.5:4b
python -m pip install -e .
Copy-Item .env.example .env
```

编辑 `.env`，填写 `TAVILY_API_KEY`、`OSS_ACCESS_KEY_ID`、`OSS_ACCESS_KEY_SECRET`、`OSS_BUCKET` 和 `OSS_REGION`。`OLLAMA_BASE_URL` 默认指向本机的 `11434` 端口。

在 OSS 控制台将 Bucket 设为私有，并给应用使用的 RAM 凭证授予该 Bucket 所需的 `oss:GetObject` 和 `oss:PutObject` 权限。CORS 规则允许网页来源 `http://127.0.0.1:8001`、`PUT` 方法和 `Content-Type` 请求头。通过其他网址访问时，将对应的网页来源加入允许列表。

```powershell
python -m uvicorn app.main:app --host 127.0.0.1 --port 8001
```

启动后打开 [应用首页](http://127.0.0.1:8001/) 或 [API 文档](http://127.0.0.1:8001/docs)。

## 项目结构

| 路径 | 职责 |
| --- | --- |
| `app/main.py` | FastAPI 入口，挂载接口和前端静态资源 |
| `app/agents/personal_chief.py` | 图片处理、模型调用、搜索和会话状态 |
| `app/api/v1/chat.py` | 流式聊天和历史记录接口 |
| `app/api/v1/oss.py` | 上传签名和图片预览 |
| `app/static/` | 已构建的网页资源 |

## 隐私与部署

模型推理在 Ollama 本地运行。图片保存在配置的阿里云 OSS Bucket，联网搜索时的查询词会发送给 Tavily，聊天记录保存在本机 SQLite。请将真实凭证保存在本地 `.env`，仓库只提供 `.env.example` 配置模板。

应用本身没有账号登录。通过内网穿透等方式对外开放前，请在入口为整个站点和 API 配置身份验证。
