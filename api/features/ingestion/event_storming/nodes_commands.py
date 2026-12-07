"""
Event Storming Nodes: command extraction
"""

from __future__ import annotations
import logging

import time
from typing import Any, Dict

from langchain_core.messages import AIMessage, HumanMessage
from api.platform.llm_messages import build_system_message

from api.platform.env import (
    AI_AUDIT_LOG_ENABLED,
    AI_AUDIT_LOG_FULL_OUTPUT,
    AI_AUDIT_LOG_FULL_PROMPT,
    get_llm_provider_model,
)
from api.platform.observability.request_logging import summarize_for_log
from api.platform.observability.smart_logger import SmartLogger

from api.platform.keys import slugify

from .node_runtime import dump_model, get_llm
from .prompts import EXTRACT_COMMANDS_PROMPT, SYSTEM_PROMPT
from .state import EventStormingState, WorkflowPhase
from .structured_outputs import CommandList


def extract_commands_node(state: EventStormingState) -> Dict[str, Any]:
    """Extract Commands for each Aggregate."""
    llm = get_llm()
    command_candidates = dict(state.command_candidates)

    for bc_id, aggregates in state.approved_aggregates.items():
        bc = next((bc for bc in state.approved_bcs if bc.id == bc_id), None)
        if not bc:
            continue

        # Legacy prompt helper (no longer derived from prefixed ids)
        bc_id_short = slugify(bc.name).upper()

        for agg in aggregates:
            # Get user stories that this aggregate implements
            agg_story_ids = agg.user_story_ids if agg.user_story_ids else bc.user_story_ids
            agg_stories = [us for us in state.user_stories if us["id"] in agg_story_ids]
            stories_context = "\n".join(
                [f"[{us['id']}] As a {us.get('role', 'user')}, I want to {us.get('action', '?')}" for us in agg_stories]
            )

            prompt = EXTRACT_COMMANDS_PROMPT.format(
                aggregate_name=agg.name,
                aggregate_id=agg.id,
                bc_name=bc.name,
                bc_short=bc_id_short,
                user_story_context=stories_context,
            )

            structured_llm = llm.with_structured_output(CommandList)

            provider, model = get_llm_provider_model()
            if AI_AUDIT_LOG_ENABLED:
                SmartLogger.log(
                    "INFO",
                    "EventStorming: extract commands - LLM invoke starting.",
                    category="agent.nodes.extract_commands.llm.start",
                    params={
                        "llm": {"provider": provider, "model": model},
                        "bc": {"id": bc.id, "name": bc.name},
                        "aggregate": {"id": agg.id, "name": agg.name},
                        "prompt": prompt if AI_AUDIT_LOG_FULL_PROMPT else summarize_for_log(prompt),
                        "system_prompt": SYSTEM_PROMPT,
                    }
                )

            t_llm0 = time.perf_counter()
            response = structured_llm.invoke([build_system_message(SYSTEM_PROMPT), HumanMessage(content=prompt)])
            llm_ms = int((time.perf_counter() - t_llm0) * 1000)

            if AI_AUDIT_LOG_ENABLED:
                cmds = getattr(response, "commands", []) or []
                SmartLogger.log(
                    "INFO",
                    "EventStorming: extract commands - LLM invoke completed.",
                    category="agent.nodes.extract_commands.llm.done",
                    params={
                        "llm": {"provider": provider, "model": model},
                        "bc": {"id": bc.id, "name": bc.name},
                        "aggregate": {"id": agg.id, "name": agg.name},
                        "llm_ms": llm_ms,
                        "result": {
                            "commands": summarize_for_log(
                                [{"id": getattr(c, "id", None), "name": getattr(c, "name", None)} for c in cmds]
                            ),
                            "response": dump_model(response) if AI_AUDIT_LOG_FULL_OUTPUT else summarize_for_log(dump_model(response)),
                        },
                    }
                )
            cmds = response.commands or []
            # Fill missing ids/keys deterministically (in-memory only).
            agg_key_value = getattr(agg, "key", None) or f"{slugify(bc.name)}.{slugify(agg.name)}"
            for c in cmds:
                if not getattr(c, "key", None):
                    try:
                        c.key = f"{agg_key_value}.{slugify(c.name)}"
                    except Exception:
                        logging.getLogger(__name__).debug("예외를 넘김", exc_info=True)
                if not getattr(c, "id", None):
                    try:
                        c.id = getattr(c, "key", None) or f"{agg_key_value}.{slugify(c.name)}"
                    except Exception:
                        logging.getLogger(__name__).debug("예외를 넘김", exc_info=True)
                
                # GWT will be generated in generate_gwt_node after all commands/events are created
            command_candidates[agg.id] = cmds

    return {
        "command_candidates": command_candidates,
        "phase": WorkflowPhase.EXTRACT_EVENTS,
        "messages": [AIMessage(content="Extracted commands for all aggregates. Moving to event extraction...")],
    }


