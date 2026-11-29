from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator
import hashlib
import json
import re

# source/user_ref 是条目主键的成分：控制字符会碰撞不同的键，检索互相串扰（F5）。
# 入库侧只拦新事件，存量数据不受影响。
_KEY_UNSAFE_CHARS = re.compile(r"[\x00-\x1f\x7f]")


class _Base(BaseModel):
    source: str = Field(min_length=1, max_length=128)
    user_ref: str = Field(min_length=1, max_length=128)
    event_id: str | None = Field(default=None, max_length=256)
    ts: str

    @field_validator("source", "user_ref", mode="before")
    @classmethod
    def _normalize_key(cls, value):
        """上报键统一 strip：' u1 ' 与 'u1' 必须是同一用户，否则可绕过墓碑预检（审查 #1）。"""
        return value.strip() if isinstance(value, str) else value

    @field_validator("source", "user_ref")
    @classmethod
    def _validate_key_safe(cls, value: str) -> str:
        if _KEY_UNSAFE_CHARS.search(value):
            raise ValueError("must not contain control characters")
        return value

    @field_validator("event_id")
    @classmethod
    def _normalize_event_id(cls, value: str | None) -> str | None:
        """幂等键统一 strip：' x' 与 'x' 必须是同一事件，否则可绕过 events_seen。"""
        if value is None:
            return None
        value = value.strip()
        if _KEY_UNSAFE_CHARS.search(value):
            raise ValueError("must not contain control characters")
        return value

    @field_validator("ts")
    @classmethod
    def _validate_ts(cls, value: str) -> str:
        """ts 必须是带时区的 ISO 8601，否则 julianday 归一会得到 NULL，降级/归档静默失效。"""
        try:
            parsed = datetime.fromisoformat(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("ts must be ISO 8601") from exc
        if parsed.tzinfo is None:
            raise ValueError("ts must include timezone offset")
        return value


def canonical_hash(ev: dict) -> str:
    """缺 event_id 时的内容哈希：只取该事件类型实际消费的字段。

    conversation 带 content（或 text 带 messages）不应改变幂等键，也不受
    对方字段的体积上限约束。
    """
    keys = ["source", "user_ref", "ts"]
    if (ev.get("event_type") or "text") == "conversation":
        keys.append("messages")
    else:
        keys.append("content")
    payload = json.dumps({k: ev.get(k) for k in keys},
                         ensure_ascii=False, sort_keys=True)
    return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()


class ConversationEvent(_Base):
    event_type: Literal["conversation"] = "conversation"
    session_id: str = Field(min_length=1, max_length=256)
    # 轮次只用于排序/展示：负数或超大值会污染提示词与统计，入库侧限幅。
    turn: int = Field(ge=0, le=1_000_000)
    messages: list[dict] = Field(min_length=1)  # [{"role": "user"|"assistant", "text": str}]
    # 上报方判定本轮值得抽取；None 等同 false
    force_extract: bool | None = None

    @field_validator("messages")
    @classmethod
    def _validate_messages(cls, value: list[dict]) -> list[dict]:
        has_user = False
        for message in value:
            if not isinstance(message, dict):
                raise ValueError("message must be an object")
            role = message.get("role")
            text = message.get("text")
            if role not in ("user", "assistant"):
                raise ValueError("message.role must be user|assistant")
            if not isinstance(text, str) or not text.strip():
                raise ValueError("message.text must be a non-empty string")
            has_user = has_user or role == "user"
        if not has_user:
            raise ValueError("messages must contain at least one user message")
        return value


class TextEvent(_Base):
    event_type: Literal["text"] = "text"
    content: str = Field(min_length=1)  # 上限 max_length 由 intake 按 settings.intake 校验

    @field_validator("content")
    @classmethod
    def _validate_content(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("content must be non-empty")
        return value
    title: str | None = Field(default=None, max_length=200)
    # origin_ref 会写入 sources 并参与证据链展示：无上限时单事件可写入任意长文本。
    origin_ref: str | None = Field(default=None, max_length=512)


EventIn = ConversationEvent | TextEvent

def resolve_event_id(ev: dict) -> str:
    return ev.get("event_id") or canonical_hash(ev)
