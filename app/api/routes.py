import asyncio
import logging
import secrets
import httpx
from contextlib import asynccontextmanager
from typing import Optional
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from langchain_core.messages import SystemMessage
from datetime import datetime, timezone
from app.schemas.models import AnswerResponse, AskRequest
from app.agent.agents import agent
from app.agent.memory import BOOKING_RECORD_MARKER, memory_service
from app.core.config import config
from app.core.session import get_jwt_token
from app.core.request_context import reset_current_contact_id, set_current_contact_id
from app.core import debug_trace
from app.core.version import version_info
from app.services.database import warm_up


logger = logging.getLogger(__name__)

# Sent to the client instead of internal error text.
FALLBACK_ANSWER = "Sorry, I couldn't get that done just now. Please send your message again in a moment."

# LangChain's AgentExecutor returns this text when it runs out of steps.
_AGENT_STOPPED_PREFIX = "Agent stopped due to"


def extract_final_answer(response):
    if isinstance(response, str):
        return response

    if isinstance(response, list):
        for item in reversed(response):
            if (
                isinstance(item, dict)
                and item.get("type") == "text"
                and item.get("phase") == "final_answer"
            ):
                return item.get("text", "")

        # Fallback: collect ordinary text blocks
        return "\n".join(
            item["text"]
            for item in response
            if isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        )

    return str(response) if response is not None else ""

async def require_api_key(x_api_key: Optional[str] = Header(default=None)) -> None:
    """Reject callers without the shared key. Off when API_ACCESS_KEY is not set."""
    expected = config.API_ACCESS_KEY
    if not expected:
        return
    if not x_api_key or not secrets.compare_digest(x_api_key.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Invalid or missing API key.")


async def _warm_project_catalog():
    """Load the project catalogue at startup so the first client question does not time out."""
    try:
        count = await warm_up()
        logger.info("Project catalogue warmed up: %d projects", count)
    except Exception:
        logger.exception("Project catalogue warm-up failed; it will load on first use")


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not config.API_ACCESS_KEY:
        logger.warning(
            "API_ACCESS_KEY is not set: /ask and the memory endpoints accept unauthenticated calls."
        )
    prune_task = asyncio.create_task(memory_service.run_periodic_prune())
    warm_task = asyncio.create_task(_warm_project_catalog())
    yield
    warm_task.cancel()
    prune_task.cancel()
    try:
        await prune_task
    except asyncio.CancelledError:
        pass


app = FastAPI(title="RTD Property LLM RAG API with ChatGroq", lifespan=lifespan)

@app.get('/')
async def from_root():
    return {"message": "Hello from root of RTD"}

@app.get('/chat')
async def from_chat():
    return {"message": " Memory working and Adding Cancel appointment"}

@app.post("/ask", response_model=AnswerResponse, dependencies=[Depends(require_api_key)])
async def ask_question(request: AskRequest):
    if not request.chat_id or not request.chat_id.strip():
        return AnswerResponse(status=False, query=request.query, answer="User ID must not be empty.")

    contact_id = request.chat_id.strip()
    query = request.query
    is_premium = request.is_premium

    # Admin-only debug command. For anyone else "/debug" is an ordinary
    # message, so clients cannot tell the command exists.
    if _is_debug_command(query) and contact_id in config.DEBUG_CHAT_IDS:
        return AnswerResponse(status=True, query=query, answer=_debug_report(contact_id, query))

    # The client is bound here, outside the model's reach. Tools read it from
    # the request context, so the model never sees or chooses the contact id.
    context_token = set_current_contact_id(contact_id)
    trace, trace_token = debug_trace.start_trace(contact_id, query)
    try:
        return await _answer(contact_id, query, is_premium, trace)
    finally:
        debug_trace.finish_trace(trace, trace_token)
        reset_current_contact_id(context_token)


def _normalize_command(query: str) -> str:
    """Collapse "/ debug" (WhatsApp users often add a space) to "/debug"."""
    text = (query or "").strip()
    if text.startswith("/"):
        text = "/" + text[1:].lstrip()
    return text


def _is_debug_command(query: str) -> bool:
    text = _normalize_command(query).lower()
    return text == "/debug" or text.startswith("/debug ")


def _debug_report(admin_chat_id: str, query: str) -> str:
    arg = _normalize_command(query)[len("/debug"):].strip()
    logger.info("Debug report requested by %s: %r", admin_chat_id, arg)
    if arg.lower() in ("help", "?"):
        return debug_trace.DEBUG_HELP
    if arg.lower() in ("errors", "error", "failures"):
        return debug_trace.format_failures(debug_trace.recent_failures())
    raw = arg.lower() == "raw" or arg.lower().startswith("raw ")
    if raw:
        arg = arg[3:].strip()
    target = arg or admin_chat_id
    trace = debug_trace.last_trace(target)
    if trace is None:
        return (
            f"🔍 No messages recorded for {target} since the last restart.\n\n"
            + debug_trace.DEBUG_HELP
        )
    return debug_trace.format_trace_raw(trace) if raw else debug_trace.format_trace(trace)


def _booking_record(trace) -> str:
    """A note for the model's memory listing appointment changes that succeeded."""
    if not trace.confirmed_actions:
        return ""
    return (
        f"{BOOKING_RECORD_MARKER}, Singapore time: "
        + "; ".join(trace.confirmed_actions)
        + ". Confirmed by the booking system.]"
    )


async def _answer(contact_id: str, query: str, is_premium: bool, trace) -> AnswerResponse:
    llm_input = query

    try:
        agent_executor = await agent.get_agent_executor(contact_id, is_premium, query=query)

        result = await agent_executor.ainvoke(
            {"input": llm_input},
            config={"callbacks": [debug_trace.TraceCallbackHandler()]},
        )

        if result is not None:
            answer = extract_final_answer(result.get("output")).strip()
            if not answer or answer.startswith(_AGENT_STOPPED_PREFIX):
                logger.warning("Agent gave no usable answer for %s: %r", contact_id, answer)
                trace.outcome = "fallback"
                trace.error = (
                    f"Agent hit its step limit: {answer!r}" if answer else "Agent returned an empty reply"
                )
                trace.answer = FALLBACK_ANSWER
                await memory_service.record_exchange(contact_id, query, "")
                return AnswerResponse(status=False, query=query, answer=FALLBACK_ANSWER)
            # Persist the client's actual message and the final reply. Memory
            # keeps only text, not tool results, so a confirmed booking is
            # noted next to the reply; otherwise the model cannot tell on a
            # later turn whether "booked" was real.
            trace.answer = answer
            note = _booking_record(trace)
            if note:
                agent_executor.memory.chat_memory.add_message(SystemMessage(content=note))
            await memory_service.record_exchange(
                contact_id, query, f"{answer}\n\n{note}" if note else answer
            )
            return AnswerResponse(
                status=True,
                query=query,
                answer=answer
            )

        trace.outcome = "fallback"
        trace.error = "Agent returned no result"
        trace.answer = FALLBACK_ANSWER
        await memory_service.record_exchange(contact_id, query, "")
        return AnswerResponse(
            status=False,
            query=query,
            answer=FALLBACK_ANSWER
        )
    except Exception as exc:
        logger.exception("ask failed for %s", contact_id)
        trace.outcome = "error"
        trace.error = f"{type(exc).__name__}: {exc}"
        debug_trace.record_exception("request failed", exc)
        trace.answer = FALLBACK_ANSWER
        await memory_service.record_exchange(contact_id, query, "")
        return AnswerResponse(status=False, query=query, answer=FALLBACK_ANSWER)

@app.get("/check-slot/{chat_id}", dependencies=[Depends(require_api_key)])
async def check_slot_availability(chat_id: str):
    token_expiry, token = await get_jwt_token()
    time_now = datetime.now(timezone.utc)

    if time_now > token_expiry:
        token_expiry, token = await get_jwt_token()
    
    headers = {
        "Authorization": f"Bearer {token}"
    }

    contact_id = chat_id
    # contact_id = "jrNeTQ4kB_FeIvbXH3tKkA"
    start_time = "2024-02-03T01:00Z"
    end_time = "2050-02-04T01:30Z"

    params = {
        "contactId": contact_id,
        "startTime": datetime.fromisoformat(start_time),
        "endTime": datetime.fromisoformat(end_time)
    }

    async with httpx.AsyncClient() as client:
        response = await client.get(f"{config.API_BASE_URL}/api/GoogleCalendar/CheckSlotAvailability", params=params, headers=headers)
        response_data = response.json()

        if response_data.get("success") == True:
            return response_data
        
        return response_data

@app.get("/memory/{chat_id}", dependencies=[Depends(require_api_key)])
async def get_user_memory(chat_id: str):
    formatted_memory = memory_service.get_formatted_memory(chat_id)
    if not formatted_memory:
        return JSONResponse(
            content={"status": "False", "message": f"No memory found for chat_id '{chat_id}'."},
            status_code=404
        )

    return {
        "status": "True",
        "chat_id": chat_id,
        "chat_history": formatted_memory
    }

@app.delete("/memory/{chat_id}", dependencies=[Depends(require_api_key)])
async def delete_user_memory(chat_id: str):
    if memory_service.delete_user_memory(chat_id):
        return JSONResponse(content={"status": "True", "message": f"Memory for chat_id '{chat_id}' deleted."})
    else:
        return JSONResponse(
            content={"status": "False", "message": f"No memory found for chat_id '{chat_id}'."},
            status_code=404
        )

@app.get("/users", dependencies=[Depends(require_api_key)])
def get_all_users():
    return {
        "status": "True",
        "chat_ids": memory_service.get_all_chat_ids()
    }

@app.get("/health")
def health_check():
    return {"status": "ok", **version_info()}
