from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from typing import List, Optional, Literal
from slowapi.util import get_remote_address

from services.assistant import answer_assistant_query
from utils.validators import is_valid_uuid4

router = APIRouter(prefix="/api/assistant", tags=["assistant"])


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"] = "user"
    content: str


class AssistantRequest(BaseModel):
    job_id: Optional[str] = None
    page: Literal["landing", "results", "live-checker"] = "landing"
    messages: List[ChatMessage]


class AssistantResponse(BaseModel):
    answer: str
    mode: Literal["llm", "guide"]
    used_tools: List[str] = []


@router.post("", response_model=AssistantResponse)
async def handle_assistant_query(req: AssistantRequest, request: Request):
    if req.job_id is not None and req.job_id.strip() != "":
        if not is_valid_uuid4(req.job_id):
            raise HTTPException(status_code=400, detail="Invalid job_id format; valid UUID4 required.")
        normalized_job_id = req.job_id.strip().lower()
    else:
        normalized_job_id = None

    client_ip = get_remote_address(request) or "127.0.0.1"
    dict_messages = [{"role": m.role, "content": m.content} for m in req.messages]

    result = await answer_assistant_query(
        job_id=normalized_job_id,
        page=req.page,
        messages=dict_messages,
        client_ip=client_ip
    )

    if result.get("rate_limited"):
        return JSONResponse(
            status_code=429,
            content={
                "detail": result.get("detail", "Rate limit exceeded. Falling back to Guide Mode."),
                "answer": result["answer"],
                "mode": "guide",
                "used_tools": []
            }
        )

    return {
        "answer": result["answer"],
        "mode": result["mode"],
        "used_tools": result.get("used_tools", [])
    }
