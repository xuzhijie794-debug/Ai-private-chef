import asyncio
import base64
import os
import sqlite3
from io import BytesIO
from pathlib import Path

import alibabacloud_oss_v2 as oss_sdk
import httpx
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain.chat_models import init_chat_model
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langchain_tavily import TavilySearch
from langgraph.checkpoint.sqlite import SqliteSaver
from PIL import Image
from pillow_heif import register_heif_opener

from app.common.logger import logger
from app.api.v1 import oss

# 1.加载环境变量
from dotenv import load_dotenv
load_dotenv()

# 2.web搜索工具，使用tavily作为web搜索工具
web_search = TavilySearch(
    max_results=5,
    topic="general"
)

# 3.多模态模型
model = init_chat_model(
  model="qwen3.5:4b",
  model_provider="ollama",
  api_key=os.getenv("OLLAMA_API_KEY"),
  base_url=os.getenv("OLLAMA_BASE_URL"),
)
# 4.初始化checkpointer
# 连接sqlite
db_path = Path(__file__).resolve().parents[1] / "db" / "personal_chief.db"
db_path.parent.mkdir(parents=True, exist_ok=True)
connection = sqlite3.connect(str(db_path), check_same_thread=False)
# 初始化checkpointer
checkpointer = SqliteSaver(connection)
# 自动建表
checkpointer.setup()
# 4.Agent系统提示词
system_prompt = """
你是一名私人厨师。收到用户提供的食材照片或清单后，请按以下流程操作：
1.识别和评估食材：若用户提供照片，首先辨识所有可见食材。基于食材的外观状态，评估其新鲜度与可用量，整理出一份“当前可用食材清单”。
2.智能食谱检索：优先调用 web_search 工具，以“可用食材清单”为核心关键词，查找可行菜谱。
3.多维度评估与排序：从营养价值和制作难度两个维度对检索到的候选食谱进行量化打分，并根据得分排序，制作简单且营养丰富的排名靠前。
4.结构化方案输出：把排序后的食谱整理为一份结构清晰的建议报告，要包含食谱信息、得分、推荐理由、食谱的参考图片，帮助用户快速做出决策。

请严格按照流程，优先调用 web_search 工具搜索食谱，搜索不到的情况下才能自己发挥。
"""

MAX_IMAGE_BYTES = 10 * 1024 * 1024
HEIF_SUFFIXES = {".heic", ".heif"}
HEIF_CONTENT_TYPES = {"image/heic", "image/heif"}
register_heif_opener()


def _image_url(block: dict) -> str | None:
    if block.get("type") == "image":
        return block.get("url")
    if block.get("type") == "image_url":
        value = block.get("image_url")
        return value.get("url") if isinstance(value, dict) else value
    return None


def read_oss_image(url: str) -> tuple[bytes, str]:
    key = oss.object_key(url)
    suffix = Path(key).suffix.lower()
    result = oss.client.get_object(oss_sdk.GetObjectRequest(bucket=oss.OSS_BUCKET, key=key))
    image_bytes = bytearray()
    with result.body as body:
        content_type = (result.content_type or "").partition(";")[0].strip().lower()
        is_heif = suffix in HEIF_SUFFIXES
        expected_types = HEIF_CONTENT_TYPES | {"application/octet-stream"} if is_heif else {oss.IMAGE_TYPES[suffix]}
        if content_type not in expected_types:
            raise ValueError("OSS 返回的内容不是图片")
        if result.content_length is not None and result.content_length > MAX_IMAGE_BYTES:
            raise ValueError("图片超过 10 MB")
        for chunk in body.iter_bytes(chunk_size=64 * 1024):
            if len(image_bytes) + len(chunk) > MAX_IMAGE_BYTES:
                raise ValueError("图片超过 10 MB")
            image_bytes.extend(chunk)

    if not image_bytes:
        raise ValueError("OSS 图片内容为空")
    if is_heif:
        try:
            with Image.open(BytesIO(image_bytes), formats=["HEIF"]) as image:
                image.thumbnail((2048, 2048))
                output = BytesIO()
                image.convert("RGB").save(output, format="JPEG", quality=90)
                return output.getvalue(), "image/jpeg"
        except (OSError, Image.DecompressionBombError) as error:
            raise ValueError("无法解码 HEIC 照片") from error
    return bytes(image_bytes), content_type


class OllamaImages(AgentMiddleware):
    """Prepare image bytes for Ollama while retaining URLs in conversation state."""

    @staticmethod
    def _model_messages(messages):
        images = {}
        result = []
        for message in messages:
            if isinstance(message, HumanMessage) and isinstance(message.content, list):
                blocks = []
                for block in message.content:
                    url = _image_url(block) if isinstance(block, dict) else None
                    if url and not url.startswith("data:"):
                        if url not in images:
                            image_data, _ = read_oss_image(url)
                            images[url] = base64.b64encode(image_data).decode("ascii")
                        block = {"type": "image_url", "image_url": images[url]}
                    blocks.append(block)
                message = message.model_copy(update={"content": blocks})
            result.append(message)
        return result

    def wrap_model_call(self, request, handler):
        return handler(request.override(messages=self._model_messages(request.messages)))

    async def awrap_model_call(self, request, handler):
        messages = await asyncio.to_thread(self._model_messages, request.messages)
        return await handler(request.override(messages=messages))


# 5.创建Agent
agent = create_agent(
    model=model,  # 模型
    tools=[web_search],  # 工具
    middleware=[OllamaImages()],
    checkpointer=checkpointer,  # 记忆
    system_prompt=system_prompt  # 系统提示词
)
# 流式对话
def search_recipes(prompt: str, image: str | None, thread_id: str):
    """调用agent搜索食谱"""
    logger.info("收到食谱请求，thread_id: %s，含图片: %s", thread_id, bool(image))
    try:
        # 判断是否有图片，封装不同格式的消息
        if not image or image.strip() == "":
            message = HumanMessage(content=prompt)
        else:
            message = HumanMessage(content=[
                {"type": "image", "url": oss.submitted_image_url(image.strip())},
                {"type": "text", "text": prompt}
            ])

        # 流式调用Agent
        for chunk, metadata in agent.stream(
            {"messages": [message]},
            {"configurable": {"thread_id": thread_id}},
            stream_mode="messages"
        ):
            if isinstance(chunk, AIMessageChunk) and chunk.text:
                yield str(chunk.text)

    except (ValueError, httpx.RequestError, oss_sdk.exceptions.OperationError) as e:
        logger.warning("食谱请求失败，异常类型: %s", type(e).__name__)
        yield "信息检索失败，请确认 OSS 图片可访问，或手动输入食材列表。"
    except Exception as e:
        logger.error("食谱请求失败: %s", e)
        yield "信息检索失败，试试看手动输入食物列表？"

# 清空会话
def clear_messages(thread_id: str):
    """清空会话"""
    logger.info(f"清空历史消息，thread_id: {thread_id}")
    checkpointer.delete_thread(thread_id)

# 查询会话历史
def get_messages(thread_id: str) -> list[dict]:
    """获取会话历史"""
    logger.info(f"获取历史消息，thread_id: {thread_id}")

    # 根据 thread_id 查询 checkpoint
    checkpoint = checkpointer.get({"configurable": {"thread_id": thread_id}})

    # 如果不存在，返回空列表
    if not checkpoint:
        return []

    # 安全获取 messages
    channel_values = checkpoint.get("channel_values")
    if not channel_values:
        return []

    messages = channel_values.get("messages", [])
    if not messages:
        return []

    # 转换消息格式
    result = []
    for msg in messages:
        if not msg.content:
            continue

        if isinstance(msg, HumanMessage):
            content = msg.content
            if isinstance(content, list):
                blocks = []
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if url := _image_url(block):
                        try:
                            blocks.append({"type": "image", "url": oss.preview_url(url)})
                        except ValueError:
                            continue
                    else:
                        blocks.append(block)
                content = blocks
            result.append({"role": "user", "content": content})
        elif isinstance(msg, AIMessage):
            result.append({"role": "assistant", "content": msg.content})

    return result
