"""Approval, question and action decision routes."""

from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import ValidationError
from starlette.responses import JSONResponse

from chainlit.approval import (
    ApprovalError,
    ApprovalInvalidArguments,
    ApprovalNotPending,
    transition,
)
from chainlit.config import ChainlitConfig
from chainlit.origin_guard import _is_json_same_origin
from chainlit.route_helpers import (
    _APPROVAL_STATUS_BY_DECISION,
    UserParam,
    _require_session_principal,
    get_data_layer,
)
from chainlit.types import (
    ApprovalDecisionRequest,
    ApprovalDecisionResponse,
    CallActionRequest,
    QuestionAnswerRequest,
    QuestionAnswerResponse,
)


def _websocket_session_cls():
    import chainlit.server as server_mod

    return server_mod.WebsocketSession


def _get_ws_session(session_id: str):
    import chainlit.server as server_mod

    return server_mod._get_ws_session(session_id)


def _cfg():
    import chainlit.server as server_mod

    return server_mod.config


def _approval_response(record: dict, *, error: Optional[str] = None) -> dict:
    return ApprovalDecisionResponse(
        approvalId=record["id"],
        status=record["status"],
        decision=record.get("decision"),
        decidedBy=record.get("decidedBy"),
        decidedAt=record.get("decidedAt") or record.get("terminalAt"),
        terminalReason=record.get("terminalReason"),
        reason=record.get("reason"),
        revision=int(record.get("revision", 1)),
        error=error,
    ).model_dump()


def _question_response(record: dict, *, error: Optional[str] = None) -> dict:
    status = record["status"]
    return QuestionAnswerResponse(
        questionId=record["id"],
        status=status,
        answer=record.get("answer") if status == "answered" else None,
        answeredBy=record.get("decidedBy"),
        answeredAt=record.get("decidedAt") or record.get("terminalAt"),
        revision=int(record.get("revision", 1)),
        durable=get_data_layer() is not None and status == "answered",
        error=error,
    ).model_dump()


async def call_action(
    payload: CallActionRequest,
    current_user: UserParam,
):
    """Run an action."""

    from chainlit.action import Action
    from chainlit.approval import ApprovalPending
    from chainlit.context import init_ws_context
    from chainlit.thread_execution import (
        ThreadBusy,
        ThreadExecutionLost,
        ThreadExecutionUnavailable,
        thread_execution,
    )

    session = _get_ws_session(payload.sessionId)
    context = init_ws_context(session)
    config: ChainlitConfig = session.get_config()

    _require_session_principal(
        session,
        current_user,
        detail="You are not authorized to upload files for this session",
    )

    if getattr(session, "thread_deleted", False):
        raise HTTPException(status_code=409, detail="Thread not found")

    if session.unavailable_chat_profile:
        raise HTTPException(
            status_code=409,
            detail="This conversation is read-only because its chat profile is unavailable.",
        )

    try:
        action = Action(**payload.action)
    except (TypeError, ValidationError) as exc:
        raise HTTPException(status_code=422, detail="Invalid action payload") from exc

    callback = config.code.action_callbacks.get(action.name)
    if callback:
        try:
            async with thread_execution(session.thread_id):
                if not context.session.has_first_interaction:
                    context.session.has_first_interaction = True
                    await context.emitter.init_thread(action.name)
                response = await callback(action)
        except (ApprovalPending, ThreadBusy, ThreadExecutionLost) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ThreadExecutionUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
    else:
        raise HTTPException(
            status_code=404,
            detail=f"No callback found for action {action.name}",
        )

    return JSONResponse(content={"success": True, "response": response})


def register(router: APIRouter) -> None:
    """Mount approval/question/action routes on the private router."""

    @router.post("/project/approval")
    async def decide_approval(
        request: Request,
        payload: ApprovalDecisionRequest,
        current_user: UserParam,
    ):
        """Decide a pending approval. The server owns the arguments."""
        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")
        if not _is_json_same_origin(request):
            raise HTTPException(status_code=403, detail="Invalid request origin")

        session = _websocket_session_cls().get_by_id(payload.sessionId)
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        _require_session_principal(
            session,
            current_user,
            status_code=403,
            detail="Approval author required",
        )
        if session.unavailable_chat_profile:
            raise HTTPException(
                status_code=409,
                detail="This conversation is read-only because its chat profile is unavailable.",
            )

        try:
            if payload.decision != "edit" and payload.editedArguments is not None:
                raise ApprovalInvalidArguments(
                    "editedArguments requires decision=edit",
                    field="editedArguments",
                    error_type="not_allowed",
                )
            record = await transition(
                payload.approvalId,
                _APPROVAL_STATUS_BY_DECISION[payload.decision],
                actor=session.user,
                thread_id=session.thread_id,
                session_generation=session.generation,
                reason=payload.reason,
                decision_request_id=payload.decisionRequestId,
                edited_arguments=payload.editedArguments,
                expected_kind="approval",
            )
        except ApprovalNotPending as exc:
            if exc.record is None:
                raise HTTPException(status_code=exc.status_code, detail=exc.code)
            return JSONResponse(
                status_code=exc.status_code,
                content=_approval_response(exc.record, error=exc.code),
            )
        except ApprovalInvalidArguments as exc:
            # Field path and error type only; never the offending value.
            return JSONResponse(
                status_code=exc.status_code,
                content={
                    "detail": {
                        "error": exc.code,
                        "field": exc.field,
                        "type": exc.error_type,
                    }
                },
            )
        except ApprovalError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.code)

        return JSONResponse(content=_approval_response(record))

    @router.post("/project/question")
    async def answer_question(
        request: Request,
        payload: QuestionAnswerRequest,
        current_user: UserParam,
    ):
        """Answer a pending question through the shared transition engine."""
        if not current_user:
            raise HTTPException(status_code=401, detail="Unauthorized")
        if not _is_json_same_origin(request):
            raise HTTPException(status_code=403, detail="Invalid request origin")

        session = _websocket_session_cls().get_by_id(payload.sessionId)
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        _require_session_principal(
            session,
            current_user,
            status_code=403,
            detail="Question author required",
        )
        if session.unavailable_chat_profile:
            raise HTTPException(
                status_code=409,
                detail="This conversation is read-only because its chat profile is unavailable.",
            )

        answer: Dict[str, Any]
        if payload.answers is not None:
            answer = {
                "answers": [
                    item.model_dump(exclude_none=True) for item in payload.answers
                ]
            }
        elif payload.optionId is not None:
            answer = {"optionId": payload.optionId}
        else:
            answer = {"text": payload.text}
        try:
            record = await transition(
                payload.questionId,
                "answered",
                actor=session.user,
                thread_id=session.thread_id,
                session_generation=session.generation,
                decision_request_id=payload.decisionRequestId,
                expected_kind="question",
                answer=answer,
            )
        except ApprovalNotPending as exc:
            if exc.record is None:
                raise HTTPException(status_code=exc.status_code, detail=exc.code)
            return JSONResponse(
                status_code=exc.status_code,
                content=_question_response(exc.record, error="QuestionNotPending"),
            )
        except ApprovalError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.code)

        return JSONResponse(content=_question_response(record))

    router.post("/project/action")(call_action)
