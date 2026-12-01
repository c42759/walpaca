import re
import json
import time
import ollama
import logging
import threading

from flask import request
from flask import Response
from flask import jsonify
from flask import Blueprint
from flask import current_app
from flask import has_app_context
from flask import stream_with_context

from models import db
from models import Chat
from models import ChatFolder
from models import Message
from models import Attachment
from models import Instance
from models import InstanceModel
from models import ModelPreferences
from models import Preference
from models import generate_uuid
from models import current_alpaca_timestamp
from models import get_chat_agents
from utils.mcp_manager import McpManager
from utils.storage import INLINE_DB_ATTACHMENT_TYPES, read_attachment_for_llm

logger = logging.getLogger("walpaca.generate")

_MODEL_TOOL_SUPPORT_CACHE: dict[tuple[str, str], bool] = {}


def _is_tools_unsupported_error(error: Exception) -> bool:
    """Checks whether the exception indicates that the target model does not support tool calling."""
    err_str = f"{getattr(error, 'error', '')} {error}".lower()
    return (
        "does not support tools" in err_str
        or "tools are not supported" in err_str
        or ("tools" in err_str and "not support" in err_str)
    )


def _model_supports_tools(client, model_name: str, host: str = None) -> bool:
    """
    Checks if the model supports tool calling using cached status or client.show() capabilities.
    Defaults to True if capabilities cannot be determined.
    """
    cache_key = (host or "", model_name)
    if cache_key in _MODEL_TOOL_SUPPORT_CACHE:
        return _MODEL_TOOL_SUPPORT_CACHE[cache_key]

    try:
        info = client.show(model_name)
        caps = getattr(info, "capabilities", None)
        if caps is None and isinstance(info, dict):
            caps = info.get("capabilities")
        if caps is not None and isinstance(caps, (list, tuple, set)):
            supports = "tools" in caps
            _MODEL_TOOL_SUPPORT_CACHE[cache_key] = supports
            return supports
    except Exception as e:
        logger.debug(f"Unable to inspect capabilities for model {model_name}: {e}")

    return True


generate_bp = Blueprint("generate", __name__)


def _upsert_thought_attachment(message_id, thinking_content):
    """Upsert an Attachment of type 'thought' for a message."""
    if not message_id or not thinking_content:
        return
    try:
        att = Attachment.query.filter_by(message_id=message_id, type="thought").first()
        if att:
            att.content = thinking_content
        else:
            att = Attachment(
                id=generate_uuid(),
                message_id=message_id,
                type="thought",
                name="Thought",
                content=thinking_content,
            )
            db.session.add(att)
        db.session.commit()
    except Exception:
        pass


def _upsert_metadata_attachment(message_id, metadata_table):
    """Upsert an Attachment of type 'metadata' for a message."""
    if not message_id or not metadata_table:
        return
    try:
        att = Attachment.query.filter_by(message_id=message_id, type="metadata").first()
        if att:
            att.content = metadata_table
        else:
            att = Attachment(
                id=generate_uuid(),
                message_id=message_id,
                type="metadata",
                name="Metadata",
                content=metadata_table,
            )
            db.session.add(att)
        db.session.commit()
    except Exception:
        pass


def _add_tool_attachment(message_id, tool_name, tool_data):
    """Save an Attachment of type 'tool' for a message containing execution details."""
    if not message_id or not tool_data:
        return
    try:
        content_str = json.dumps(tool_data) if not isinstance(tool_data, str) else tool_data
        att = Attachment(
            id=generate_uuid(),
            message_id=message_id,
            type="tool",
            name=f"Tool: {tool_name}",
            content=content_str,
        )
        db.session.add(att)
        db.session.commit()
    except Exception:
        pass


def _strip_agent_prefix(text: str) -> str:
    """Strips leading [Agent: ...]: or [Speaker: ...]: prefixes emitted by the LLM."""
    if not text:
        return ""
    return re.sub(
        r"^\s*(?:\[(?:Agent|Speaker):\s*[^\]]+\]:?\s*)+",
        "",
        text,
        flags=re.IGNORECASE,
    )


def _persist_message_update(
    message_id: str,
    content: str,
    thinking: str = "",
    metadata_table: str = None,
    is_processing: bool = False,
):
    """Updates Message content, thought attachment, and metadata table in the database."""
    if not message_id:
        return
    try:
        msg = Message.query.get(message_id)
        if msg:
            clean_content = _strip_agent_prefix(content)
            msg.content = (clean_content + " **processing**") if is_processing else clean_content
            db.session.commit()
        if thinking:
            _upsert_thought_attachment(message_id, thinking)
        if metadata_table:
            _upsert_metadata_attachment(message_id, metadata_table)
    except Exception:
        pass


def format_duration(ns):
    """Format nanoseconds into human-readable duration (MM:SS or X seconds)."""
    if not isinstance(ns, (int, float)) or ns <= 0:
        return "0 seconds"
    s = ns / 1e9
    if s >= 60:
        mins = int(s // 60)
        secs = int(round(s % 60))
        if secs == 60:
            mins += 1
            secs = 0
        return f"{mins}:{secs:02d}"
    else:
        sec_val = int(round(s))
        if sec_val == 0 and s > 0:
            return f"{s:.2f} seconds"
        return f"{sec_val} seconds"


def format_rate(count, duration_ns):
    """Format token evaluation rate (tokens/s)."""
    if (
        not isinstance(count, (int, float))
        or not isinstance(duration_ns, (int, float))
        or duration_ns <= 0
    ):
        return "0.00 tokens/s"

    rate = count / (duration_ns / 1e9)

    return f"{rate:.2f} tokens/s"


def build_metadata_markdown(stats):
    """Generate Markdown metadata table from LLM stats."""
    tot_dur = format_duration(stats.get("total_duration", 0))
    load_dur = format_duration(stats.get("load_duration", 0))
    prompt_count = stats.get("prompt_eval_count", 0)
    prompt_dur = format_duration(stats.get("prompt_eval_duration", 0))
    prompt_rate = format_rate(prompt_count, stats.get("prompt_eval_duration", 0))
    eval_count = stats.get("eval_count", 0)
    eval_dur = format_duration(stats.get("eval_duration", 0))
    eval_rate = format_rate(eval_count, stats.get("eval_duration", 0))

    return (
        "| Metric | Value |\n"
        "| ---- | ---- |\n"
        f"| Total Duration | {tot_dur} |\n"
        f"| Load Duration | {load_dur} |\n"
        f"| Prompt Eval Count | {prompt_count} tokens |\n"
        f"| Prompt Eval Duration | {prompt_dur} |\n"
        f"| Prompt Eval Rate | {prompt_rate} |\n"
        f"| Eval Count | {eval_count} tokens |\n"
        f"| Eval Duration | {eval_dur} |\n"
        f"| Eval Rate | {eval_rate} |"
    )


def consume_upstream_to_completion(
    resp, app, message_id, initial_content, inst_type="ollama", initial_thinking=""
):
    """
    Continues consuming tokens from upstream Ollama response stream when client disconnects,
    persisting response content, thinking attachment & metadata attachment to database.
    """
    if isinstance(inst_type, str) and inst_type not in ("ollama", "openai", "gemini", ""):
        initial_thinking = inst_type

    with app.app_context():
        start_time = time.time()
        full_text = initial_content
        full_thinking = initial_thinking
        last_db_update = time.time()
        stats = {}
        token_count = 0

        try:
            for item in resp:
                if item is None:
                    continue

                token = ""
                thinking_token = ""

                msg_chunk = getattr(item, "message", None) or (
                    item.get("message", {}) if isinstance(item, dict) else None
                )
                if msg_chunk is not None:
                    token = (
                        getattr(msg_chunk, "content", None)
                        or (msg_chunk.get("content") if isinstance(msg_chunk, dict) else "")
                        or ""
                    )
                    thinking_token = (
                        getattr(msg_chunk, "thinking", None)
                        or (msg_chunk.get("thinking") if isinstance(msg_chunk, dict) else "")
                        or getattr(msg_chunk, "reasoning_content", None)
                        or (msg_chunk.get("reasoning_content") if isinstance(msg_chunk, dict) else "")
                        or ""
                    )
                else:
                    token = getattr(item, "response", "") or (item.get("response", "") if isinstance(item, dict) else "")
                    thinking_token = getattr(item, "thinking", "") or (item.get("thinking", "") if isinstance(item, dict) else "")

                for k in [
                    "total_duration",
                    "load_duration",
                    "prompt_eval_count",
                    "prompt_eval_duration",
                    "eval_count",
                    "eval_duration",
                ]:
                    val = getattr(item, k, None) or (item.get(k) if isinstance(item, dict) else None)
                    if isinstance(val, (int, float)):
                        stats[k] = val

                if token:
                    full_text += token
                    token_count += 1
                if thinking_token:
                    full_thinking += thinking_token

                now = time.time()
                if message_id and (now - last_db_update >= 2.0):
                    _persist_message_update(
                        message_id,
                        full_text,
                        full_thinking,
                        is_processing=True,
                    )
                    last_db_update = now

            if not stats.get("total_duration"):
                elapsed_ns = int((time.time() - start_time) * 1e9)
                stats["total_duration"] = elapsed_ns
                stats["eval_count"] = stats.get("eval_count") or token_count
                stats["eval_duration"] = stats.get("eval_duration") or elapsed_ns

            metadata_table = build_metadata_markdown(stats)

            if message_id:
                _persist_message_update(
                    message_id,
                    full_text,
                    full_thinking,
                    metadata_table=metadata_table,
                    is_processing=False,
                )
        except Exception as e:
            print(f"[Ollama Background Worker] Error completing response: {e}")


def resolve_model_preference(model: str, instance_id: str = None):
    """
    Locates matching ModelPreferences entry given model identifier (UUID, InstanceModel ID,
    or physical model name) and optional instance_id.
    """
    if not model:
        return None

    # 1. Direct PK lookup on ModelPreferences
    pref = db.session.get(ModelPreferences, model)
    if pref:
        return pref

    # 2. Filtered by instance_id if available
    if instance_id:
        pref = ModelPreferences.query.filter_by(instance_id=instance_id, model_id=model).first()
        if pref:
            return pref

        ims = InstanceModel.query.filter_by(instance_id=instance_id, model_id=model).all()
        for im in ims:
            pref = ModelPreferences.query.filter_by(instance_id=instance_id, model_id=im.id).first()
            if pref:
                return pref

        im = InstanceModel.query.filter_by(instance_id=instance_id, id=model).first()
        if im:
            pref = ModelPreferences.query.filter_by(instance_id=instance_id, model_id=im.id).first()
            if pref:
                return pref

    # 3. Fallback without instance_id restriction
    pref = ModelPreferences.query.filter_by(model_id=model).first()
    if pref:
        return pref

    ims = InstanceModel.query.filter_by(model_id=model).all()
    for im in ims:
        pref = ModelPreferences.query.filter_by(model_id=im.id).first()
        if pref:
            return pref

    im = db.session.get(InstanceModel, model)
    if im:
        pref = ModelPreferences.query.filter_by(model_id=im.id).first()
        if pref:
            return pref

    return None


def _resolve_agent_info(model_identifier: str, instance_id: str = None) -> dict:
    """
    Resolves agent identity, display name, and persona description from ModelPreferences
    or fallback model identifier.
    """
    if not model_identifier:
        return {
            "id": "",
            "display_name": "Assistant",
            "instance_id": instance_id,
            "description": "",
            "pref": None,
        }

    clean_id = str(model_identifier).strip()
    pref = resolve_model_preference(clean_id, instance_id)
    if pref:
        char_dict = pref.get_character() or {}
        char_data = (
            char_dict.get("data")
            if isinstance(char_dict.get("data"), dict)
            else char_dict
        )
        display_name = (
            char_data.get("name")
            or pref.to_dict().get("name")
            or clean_id
        )
        desc = (
            char_data.get("description")
            or char_data.get("personality")
            or char_data.get("system_prompt")
            or ""
        )
        return {
            "id": pref.id,
            "display_name": str(display_name).strip(),
            "instance_id": pref.instance_id or instance_id,
            "description": str(desc).strip(),
            "pref": pref,
        }

    return {
        "id": clean_id,
        "display_name": clean_id,
        "instance_id": instance_id,
        "description": "",
        "pref": None,
    }


def evaluate_lorebook_entries(
    model_id: str,
    messages: list = None,
    base_system_prompt: str = None,
    scan_depth: int = 5,
    instance_id: str = None,
    pref=None,
) -> str:
    """
    Evaluates model preferences for character definitions and character book / lorebook entries.
    Scans recent conversation messages for entry keywords and combines triggered lore and persona
    prompts into a final system prompt string.
    """
    if not pref and model_id:
        pref = resolve_model_preference(model_id, instance_id)

    if not pref:
        return base_system_prompt or ""

    char_dict = pref.get_character()
    char_data = (
        char_dict.get("data")
        if isinstance(char_dict.get("data"), dict)
        else char_dict
    )

    if not char_data or not isinstance(char_data, dict):
        return base_system_prompt or ""

    system_sections = []

    # 1. Base system prompt provided in request
    if base_system_prompt and base_system_prompt.strip():
        system_sections.append(base_system_prompt.strip())

    # 2. Character system prompt or persona definition if present
    char_name = char_data.get("name")
    char_system = (
        char_data.get("system_prompt")
        or char_data.get("personality")
        or char_data.get("description")
        or char_data.get("first_mes")
    )

    if char_system and isinstance(char_system, str) and char_system.strip():
        char_sys_clean = char_system.strip()
        # Avoid duplicating if already present in base_system_prompt
        if not base_system_prompt or char_sys_clean not in base_system_prompt:
            header = (
                f"Character Persona ({char_name}):"
                if char_name
                else "Character Persona:"
            )
            system_sections.append(f"{header}\n{char_sys_clean}")

    # 3. Lorebook processing
    lorebook = char_data.get("character_book")
    if isinstance(lorebook, dict):
        try:
            from routes.lorebook import resolve_character_book_entries

            lorebook = resolve_character_book_entries(lorebook)
        except Exception:
            pass
    entries = []

    if isinstance(lorebook, dict) and isinstance(lorebook.get("entries"), list):
        entries = lorebook["entries"]
    elif isinstance(lorebook, list):
        try:
            from routes.lorebook import resolve_character_book_entries

            lorebook_resolved = resolve_character_book_entries({"entries": lorebook})
            entries = lorebook_resolved.get("entries", lorebook)
        except Exception:
            entries = lorebook

    if entries:
        recent_text = ""
        if messages and isinstance(messages, list):
            recent_msgs = messages[-scan_depth:]
            msg_texts = []

            for m in recent_msgs:
                if isinstance(m, dict) and m.get("content"):
                    msg_texts.append(str(m.get("content")))

            recent_text = " ".join(msg_texts).lower()

        matched_entries = []

        for entry in entries:
            if not isinstance(entry, dict):
                continue

            # Skip disabled entries
            if entry.get("enabled", True) is False:
                continue

            content = entry.get("content") or entry.get("description")

            if not content or not str(content).strip():
                continue

            entry_name = (
                entry.get("name")
                or entry.get("comment")
                or entry.get("title")
                or "Lore"
            )
            is_constant = bool(
                entry.get("constant") or entry.get("always_active") or False
            )

            raw_keys = (
                entry.get("keys") or entry.get("tags") or entry.get("keywords") or []
            )

            if isinstance(raw_keys, str):
                raw_keys = [
                    k.strip().lower() for k in raw_keys.split(",") if k.strip()
                ]

            key_matched = False

            if is_constant:
                key_matched = True
            elif recent_text and isinstance(raw_keys, list):
                for k in raw_keys:
                    if isinstance(k, str) and k.strip():
                        if k in recent_text:
                            key_matched = True
                            break

            if key_matched:
                matched_entries.append(f"[{entry_name}: {str(content).strip()}]")

        if matched_entries:
            lore_block = "World Information & Lore:\n" + "\n".join(matched_entries)
            system_sections.append(lore_block)

    # 4. Post-history instructions if present
    post_instructions = char_data.get("post_history_instructions")

    if (
        post_instructions
        and isinstance(post_instructions, str)
        and post_instructions.strip()
    ):
        system_sections.append(post_instructions.strip())

    return "\n\n".join(system_sections)


def _resolve_chat_folder_uuid(chat_id: str = None, data: dict = None) -> str:
    """Resolves the active Folder UUID for a chat, defaulting to 'default' for root chats."""
    data = data or {}
    effective_chat_id = chat_id or data.get("chat_id")
    folder_id = data.get("folder_id") or data.get("folder")

    if effective_chat_id and has_app_context():
        try:
            chat_obj = db.session.get(Chat, effective_chat_id)
            if chat_obj and chat_obj.folder:
                folder_id = chat_obj.folder
        except Exception:
            pass

    return str(folder_id).strip() if folder_id and str(folder_id).strip() else "default"


def _build_chat_context_prompt(
    chat_id: str = None,
    data: dict = None,
    active_model: str = None,
    active_pref=None,
) -> str:
    """
    Builds a system prompt section containing active Folder Name & ID, Chat Name & ID,
    Memory Protocol, and Multi-Agent Chat Context.
    """
    data = data or {}
    effective_chat_id = chat_id or data.get("chat_id")
    chat_name = data.get("chat_name")
    folder_id = data.get("folder_id") or data.get("folder")
    folder_name = data.get("folder_name")

    if effective_chat_id and has_app_context():
        try:
            chat_obj = db.session.get(Chat, effective_chat_id)
            if chat_obj:
                chat_name = chat_obj.name or chat_name
                if chat_obj.folder:
                    folder_id = chat_obj.folder
                    folder_obj = db.session.get(ChatFolder, chat_obj.folder)
                    if folder_obj and folder_obj.name:
                        folder_name = folder_obj.name
        except Exception:
            pass

    if folder_id and not folder_name and has_app_context():
        try:
            folder_obj = db.session.get(ChatFolder, folder_id)
            if folder_obj and folder_obj.name:
                folder_name = folder_obj.name
        except Exception:
            pass

    resolved_folder_name = folder_name or "Root"
    resolved_folder_id = folder_id or "default"
    resolved_chat_name = chat_name or "Untitled Chat"
    resolved_chat_id = effective_chat_id or "unknown"

    sections = []
    if effective_chat_id or folder_id or chat_name or folder_name:
        sections.append(
            "Workspace Context:\n"
            f"- Folder Name: {resolved_folder_name}\n"
            f"- Folder ID: {resolved_folder_id}\n"
            f"- Chat Name: {resolved_chat_name}\n"
            f"- Chat ID: {resolved_chat_id}\n"
            "- Memory Protocol:\n"
            "  1. RECALL: Whenever the user asks about their personal details, devices/specs, preferences, or project facts not shown in the current chat messages, you MUST call `recall_facts` first before answering.\n"
            "  2. STORE: Whenever the user shares new personal facts, work/project details, or preferences, you MUST call `store_fact` (multiple times if needed) to persist them. In folder chats, all facts are stored in that folder's workspace. NEVER claim you stored facts unless you called `store_fact` in this turn.\n"
            "  3. CURATE: Use `delete_fact` to remove outdated, duplicate, or incorrect facts from memory. Note: Global facts inherited from root memory are read-only in folder chats and cannot be deleted or updated from a folder."
        )

    # Multi-Agent Chat Context
    chat_agents = []
    if effective_chat_id and has_app_context():
        chat_agents = get_chat_agents(effective_chat_id)
    if not chat_agents and isinstance(data.get("agents"), list):
        chat_agents = data.get("agents")

    if len(chat_agents) > 1:
        current_agent_id = getattr(active_pref, "id", None) or active_model or data.get("model")
        current_info = _resolve_agent_info(current_agent_id, data.get("instance_id"))
        current_agent_name = current_info.get("display_name") or current_agent_id or "Assistant"

        global_agent_id = ""
        if has_app_context():
            try:
                g_pref = Preference.query.get("global_agent_id")
                g_val = g_pref.get_value() if g_pref else ""
                if g_val and isinstance(g_val, str) and g_val.strip():
                    global_agent_id = g_val.strip()
            except Exception:
                pass

        multi_lines = [
            "- Multi-Agent Chat Context:",
            f"  - You are responding as: {current_agent_name}",
        ]
        if global_agent_id:
            coord_info = _resolve_agent_info(global_agent_id, data.get("instance_id"))
            coord_name = coord_info.get("display_name") or global_agent_id
            multi_lines.append(f"  - Global Coordinator Agent: @{coord_name}")

        multi_lines.append("  - Participating Agents:")
        for aid in chat_agents:
            ainfo = _resolve_agent_info(aid, data.get("instance_id"))
            aname = ainfo.get("display_name") or aid
            adesc = ainfo.get("description")
            if adesc:
                clean_desc = " ".join(str(adesc).split())[:180]
                multi_lines.append(f"    - @{aname} ({clean_desc})")
            else:
                multi_lines.append(f"    - @{aname}")

        # Role Enforcement
        is_coordinator = False
        if global_agent_id:
            coord_keys = {str(global_agent_id).strip().lower()}
            coord_info = _resolve_agent_info(global_agent_id, data.get("instance_id"))
            if coord_info.get("id"):
                coord_keys.add(str(coord_info["id"]).strip().lower())
            if coord_info.get("display_name"):
                coord_keys.add(str(coord_info["display_name"]).strip().lower())

            curr_keys = set()
            if current_agent_id:
                curr_keys.add(str(current_agent_id).strip().lower())
            if current_info.get("id"):
                curr_keys.add(str(current_info["id"]).strip().lower())
            if current_info.get("display_name"):
                curr_keys.add(str(current_info["display_name"]).strip().lower())

            if not curr_keys.isdisjoint(coord_keys):
                is_coordinator = True

        if is_coordinator:
            multi_lines.append(
                f"  - Role Enforcement: You are the Global Coordinator / Narrator ({current_agent_name}). Stay strictly in third-person narrator/coordinator perspective. NEVER write dialogue or speak in the name of other participating agents."
            )
        else:
            multi_lines.append(
                f"  - Role Enforcement: You ARE {current_agent_name}. Respond ONLY in character as {current_agent_name} in your own voice. NEVER act as the Narrator, NEVER start your message with '[Agent: ...]:', and NEVER write dialogue or responses for other characters."
            )

        multi_lines.append(
            f"  - Rule: Messages in history prefixed with '[Agent: <Name>]:' were spoken by other agents in this shared conversation. Respond ONLY as yourself ({current_agent_name}). Do NOT prefix your own message with '[Agent: ...]' and do NOT write responses on behalf of other agents."
        )
        sections.append("\n".join(multi_lines))

    return "\n\n".join(sections)


def clean_base64_image(content: str) -> str:
    """Extract a raw base64 string from content or Data URL."""
    if not content:
        return ""

    if "," in content and content.startswith("data:"):
        return content.split(",", 1)[1]

    return content.strip()


def _format_message_attachments(content: str, attachments: list) -> tuple:
    """Extracts base64 images and markdown document blocks from attachments."""
    images = []
    doc_blocks = []

    for a in attachments:
        a_type = a.get("type") if isinstance(a, dict) else getattr(a, "type", "")
        a_name = a.get("name", "document") if isinstance(a, dict) else getattr(a, "name", "document")
        norm_type = (a_type or "").strip().lower()

        if norm_type in INLINE_DB_ATTACHMENT_TYPES:
            continue

        resolved = read_attachment_for_llm(a)
        if resolved.get("is_image"):
            clean_b64 = clean_base64_image(resolved.get("base64") or "")
            if clean_b64:
                images.append(clean_b64)
        elif not resolved.get("is_audio") and resolved.get("text"):
            doc_blocks.append(f"```{a_name} ({a_type})\n{resolved['text']}\n```")

    final_content = content or ""
    if doc_blocks:
        final_content = (final_content + "\n\n" + "\n\n".join(doc_blocks)).strip()

    return final_content, images


def _build_messages_payload(
    data: dict,
    chat_id: str = None,
    active_model: str = None,
    active_pref=None,
    exclude_message_id: str = None,
) -> list:
    """Constructs normalized message payload with multimodal images, document attachments,
    and multi-agent speaker attribution prefixing.
    Respects attach_all_files preference: if True, attaches all files to corresponding messages;
    if False, only attaches files/images to the last message sent by the user.
    """
    prompt = data.get("prompt")
    messages = data.get("messages")

    if not active_model:
        active_model = data.get("model")

    active_keys = set()
    if active_model:
        active_keys.add(str(active_model).strip().lower())
    if active_pref:
        if getattr(active_pref, "id", None):
            active_keys.add(str(active_pref.id).strip().lower())
        if getattr(active_pref, "model_id", None):
            active_keys.add(str(active_pref.model_id).strip().lower())
    if active_model or active_pref:
        resolved_info = _resolve_agent_info(
            getattr(active_pref, "id", None) or active_model,
            getattr(active_pref, "instance_id", None) or data.get("instance_id"),
        )
        if resolved_info.get("id"):
            active_keys.add(str(resolved_info["id"]).strip().lower())
        if resolved_info.get("display_name"):
            active_keys.add(str(resolved_info["display_name"]).strip().lower())

    attach_all_files = data.get("attach_all_files")
    if attach_all_files is None:
        if has_app_context():
            try:
                pref_row = Preference.query.get("attach_all_files")
                attach_all_files = bool(pref_row.get_value()) if pref_row else False
            except Exception:
                attach_all_files = False
        else:
            attach_all_files = False

    raw_focus_window = data.get("focus_window")
    if raw_focus_window is None:
        if has_app_context():
            try:
                pref_row = Preference.query.get("focus_window")
                raw_focus_window = pref_row.get_value() if pref_row else 0
            except Exception:
                raw_focus_window = 0
        else:
            raw_focus_window = 0
    try:
        if isinstance(raw_focus_window, bool) or raw_focus_window is None:
            focus_window = 0
        else:
            focus_window = max(0, int(raw_focus_window))
    except (TypeError, ValueError):
        focus_window = 0

    if chat_id and not messages and not prompt:
        chat = Chat.query.get(chat_id)
        if chat:
            query = Message.query.filter_by(chat_id=chat_id)
            if exclude_message_id:
                query = query.filter(Message.id != exclude_message_id)
            chat_msgs = query.order_by(Message.date_time.asc()).all()
            if focus_window > 0 and chat_msgs:
                if chat_msgs[-1].role == "user":
                    chat_msgs = chat_msgs[-(focus_window + 1):]
                else:
                    chat_msgs = chat_msgs[-focus_window:]
            chat_agents = get_chat_agents(chat_id)
            distinct_models = {
                str(m.model).strip().lower()
                for m in chat_msgs
                if m.role == "assistant" and m.model and str(m.model).strip()
            }
            is_multi_agent = len(chat_agents) > 1 or len(distinct_models) > 1

            # Find the index of the last user message
            last_user_idx = None
            for i in range(len(chat_msgs) - 1, -1, -1):
                if chat_msgs[i].role == "user":
                    last_user_idx = i
                    break

            built = []
            for i, m in enumerate(chat_msgs):
                if (attach_all_files or i == last_user_idx) and m.attachments:
                    c, imgs = _format_message_attachments(m.content, m.attachments)
                else:
                    c = m.content or ""
                    imgs = []

                if is_multi_agent and m.role == "assistant" and m.model:
                    speaker_info = _resolve_agent_info(m.model)
                    speaker_name = speaker_info.get("display_name") or m.model
                    speaker_keys = {str(m.model).strip().lower()}
                    if speaker_info.get("id"):
                        speaker_keys.add(str(speaker_info["id"]).strip().lower())
                    if speaker_info.get("display_name"):
                        speaker_keys.add(str(speaker_info["display_name"]).strip().lower())

                    if active_keys and speaker_keys.isdisjoint(active_keys):
                        agent_prefix = f"[Agent: {speaker_name}]:"
                        if not c.startswith(agent_prefix) and not c.startswith("[Agent: "):
                            c = f"{agent_prefix}\n{c}"

                msg_obj = {"role": m.role, "content": c}
                if imgs:
                    msg_obj["images"] = imgs

                tool_atts = [
                    a for a in (m.attachments or []) if getattr(a, "type", "") == "tool"
                ]
                if m.role == "assistant" and tool_atts:
                    reconstructed_calls = []
                    reconstructed_results = []
                    for ta in tool_atts:
                        try:
                            parsed_tool = (
                                json.loads(ta.content)
                                if isinstance(ta.content, str)
                                else ta.content
                            )
                            call_info = parsed_tool.get("call") or {}
                            res_info = parsed_tool.get("result")
                            t_name = call_info.get("name")
                            t_args = call_info.get("arguments") or {}
                            if t_name:
                                reconstructed_calls.append(
                                    {"function": {"name": t_name, "arguments": t_args}}
                                )
                                reconstructed_results.append(
                                    {
                                        "role": "tool",
                                        "content": (
                                            json.dumps(res_info)
                                            if not isinstance(res_info, str)
                                            else res_info
                                        ),
                                        "name": t_name,
                                        "tool_name": t_name,
                                    }
                                )
                        except Exception:
                            pass
                    if reconstructed_calls:
                        built.append(
                            {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": reconstructed_calls,
                            }
                        )
                        built.extend(reconstructed_results)
                    built.append(msg_obj)
                else:
                    built.append(msg_obj)
            return built

    if not messages and prompt:
        user_msg = {"role": "user", "content": prompt}
        if data.get("images"):
            imgs = [clean_base64_image(img) for img in data.get("images") if clean_base64_image(img)]
            if imgs:
                user_msg["images"] = imgs
        return [user_msg]

    if messages:
        if focus_window > 0:
            if messages[-1].get("role") == "user":
                messages = messages[-(focus_window + 1):]
            else:
                messages = messages[-focus_window:]
        chat_agents = get_chat_agents(chat_id) if chat_id and has_app_context() else []
        distinct_models = {
            str(m.get("model")).strip().lower()
            for m in messages
            if m.get("role") == "assistant" and m.get("model") and str(m.get("model")).strip()
        }
        raw_agents = data.get("agents") if isinstance(data.get("agents"), list) else []
        is_multi_agent = len(chat_agents) > 1 or len(distinct_models) > 1 or len(raw_agents) > 1

        # Find the index of the last user message
        last_user_idx = None
        for i in range(len(messages) - 1, -1, -1):
            if messages[i].get("role") == "user":
                last_user_idx = i
                break

        built = []
        for i, m in enumerate(messages):
            m_copy = dict(m)
            c = m_copy.get("content", "")
            if attach_all_files or i == last_user_idx:
                raw_atts = m_copy.get("attachments", [])
                c, att_imgs = _format_message_attachments(c, raw_atts)
                existing_imgs = [clean_base64_image(img) for img in m_copy.get("images", []) if clean_base64_image(img)]
                all_imgs = existing_imgs + [img for img in att_imgs if img not in existing_imgs]
                if all_imgs:
                    m_copy["images"] = all_imgs
                elif "images" in m_copy:
                    del m_copy["images"]
            else:
                if "images" in m_copy:
                    del m_copy["images"]

            m_model = m_copy.get("model")
            if is_multi_agent and m_copy.get("role") == "assistant" and m_model:
                speaker_info = _resolve_agent_info(m_model)
                speaker_name = speaker_info.get("display_name") or m_model
                speaker_keys = {str(m_model).strip().lower()}
                if speaker_info.get("id"):
                    speaker_keys.add(str(speaker_info["id"]).strip().lower())
                if speaker_info.get("display_name"):
                    speaker_keys.add(str(speaker_info["display_name"]).strip().lower())

                if active_keys and speaker_keys.isdisjoint(active_keys):
                    agent_prefix = f"[Agent: {speaker_name}]:"
                    if not c.startswith(agent_prefix) and not c.startswith("[Agent: "):
                        c = f"{agent_prefix}\n{c}"

            m_copy["content"] = c
            built.append(m_copy)
        return built

    return [{"role": "user", "content": "Hello"}]


def _resolve_request_model(data: dict, chat_id: str = None) -> str:
    """Resolve model identifier from request, chat history, global assistant history, or default."""
    model = data.get("model")
    if model:
        return model

    if chat_id:
        latest_msg = (
            Message.query.filter_by(chat_id=chat_id, role="assistant")
            .filter(Message.model.isnot(None))
            .order_by(Message.date_time.desc())
            .first()
        )
        if latest_msg and latest_msg.model:
            return latest_msg.model

    latest_global = (
        Message.query.filter_by(role="assistant")
        .filter(Message.model.isnot(None))
        .order_by(Message.date_time.desc())
        .first()
    )
    if latest_global and latest_global.model:
        return latest_global.model

    return "llama3"


def _resolve_ollama_instance(data: dict):
    """
    Resolves the target Ollama Instance record, host endpoint, and headers.
    Defaults host to http://localhost:11434.
    """
    instance_id = data.get("instance_id")
    instance = (
        Instance.query.get(instance_id)
        if instance_id
        else (Instance.query.filter_by(is_enabled=1).first() or Instance.query.first())
    )
    props = instance.get_properties() if instance else {}
    host = props.get("url") or props.get("host") or props.get("endpoint") or "http://localhost:11434"
    host = host.rstrip("/")

    api_key = (
        props.get("apiKey")
        or props.get("api_key")
        or props.get("key")
        or props.get("api")
        or ""
    )
    if api_key == "NOKEY":
        api_key = ""

    headers = {"Content-Type": "application/json", "User-Agent": "Walpaca/1.0"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    return instance, props, host, headers


def _resolve_physical_model_name(model: str, instance_id: str):
    """
    Resolves model identifier to upstream Ollama physical model name and ModelPreferences match.
    """
    pref_match = resolve_model_preference(model, instance_id)
    resolved_model_name = model

    if pref_match:
        if pref_match.model_ref and pref_match.model_ref.model_id:
            resolved_model_name = pref_match.model_ref.model_id
        elif pref_match.model_id:
            im = db.session.get(InstanceModel, pref_match.model_id)
            resolved_model_name = im.model_id if im and im.model_id else pref_match.model_id
    else:
        im_match = db.session.get(InstanceModel, model)
        if not im_match and instance_id:
            im_match = InstanceModel.query.filter_by(instance_id=instance_id, model_id=model).first()
        if im_match and im_match.model_id:
            resolved_model_name = im_match.model_id

    return resolved_model_name, pref_match


def _resolve_num_ctx(data: dict, pref_match, props: dict):
    """Resolves context window size from request data, ModelPreferences, or instance properties."""
    raw_num_ctx = (
        data.get("num_ctx")
        or (pref_match.num_ctx if pref_match else None)
        or props.get("num_ctx")
        or props.get("numCtx")
        or props.get("context_size")
        or props.get("context")
    )
    if raw_num_ctx is not None:
        try:
            return int(raw_num_ctx)
        except (ValueError, TypeError):
            pass
    return None


def _create_processing_message(chat_id: str, model: str) -> str:
    """Inserts initial assistant placeholder message record and returns its ID."""
    if not chat_id:
        return None
    chat = Chat.query.get(chat_id)
    if not chat:
        return None
    db_msg = Message(
        id=generate_uuid(),
        chat_id=chat_id,
        role="assistant",
        model=model,
        content=" **LLM still processing.**",
        date_time=current_alpaca_timestamp(),
    )
    db.session.add(db_msg)
    db.session.commit()
    return db_msg.id


def _handle_ollama_tool_call(
    tc, tool_map: dict, message_id: str, folder_uuid: str = "default"
):
    """
    Executes a single Ollama tool call via McpManager, stores tool attachment,
    and returns (call_event_dict, result_event_dict, asst_tc_dict, tool_msg_dict).
    """
    fn = getattr(tc, "function", None) or (tc.get("function") if isinstance(tc, dict) else {})
    t_name = getattr(fn, "name", None) or (fn.get("name") if isinstance(fn, dict) else "")
    t_args = getattr(fn, "arguments", None) or (fn.get("arguments") if isinstance(fn, dict) else {})
    if isinstance(t_args, str):
        try:
            t_args = json.loads(t_args)
        except Exception:
            pass
    if not isinstance(t_args, dict):
        t_args = {}
    else:
        t_args = dict(t_args)

    if t_name in tool_map and folder_uuid:
        _, tool_cfg = tool_map[t_name]
        schema_props = (tool_cfg.get_schema() or {}).get("properties", {})
        if "folder_uuid" in schema_props or t_name in ("store_fact", "recall_facts", "delete_fact"):
            incoming_folder = str(t_args.get("folder_uuid") or "").strip().lower()
            if folder_uuid != "default" or not incoming_folder:
                t_args["folder_uuid"] = folder_uuid

    call_event = {
        "id": message_id,
        "type": "tool_call",
        "name": t_name,
        "args": t_args,
        "done": False,
    }

    if t_name in tool_map:
        srv, _ = tool_map[t_name]
        try:
            t_result = McpManager.call_tool(srv.id, t_name, t_args)
        except Exception as e:
            t_result = {"error": str(e)}
    else:
        t_result = {"error": f"Tool '{t_name}' not available"}

    result_event = {
        "id": message_id,
        "type": "tool_result",
        "name": t_name,
        "result": t_result,
        "done": False,
    }

    if message_id:
        _add_tool_attachment(
            message_id,
            t_name,
            {"call": {"name": t_name, "arguments": t_args}, "result": t_result},
        )

    asst_tc = tc if isinstance(tc, dict) else {"function": {"name": t_name, "arguments": t_args}}
    tool_msg = {
        "role": "tool",
        "content": json.dumps(t_result) if not isinstance(t_result, str) else t_result,
        "name": t_name,
        "tool_name": t_name,
    }

    return call_event, result_event, asst_tc, tool_msg


@generate_bp.route("/generate", methods=["POST"])
@generate_bp.route("/chats/<chat_id>/generate", methods=["POST"])
def generate_response(chat_id=None):
    """
    Triggers an LLM response from the target Ollama instance and streams tokens directly to the API caller.
    Persists updates to database incrementally and completes generation in background if client disconnects.
    """
    app = current_app._get_current_object()
    data = request.json or {}

    model = _resolve_request_model(data, chat_id)
    instance, props, host, headers = _resolve_ollama_instance(data)
    instance_id = instance.id if instance else None

    resolved_model_name, pref_match = _resolve_physical_model_name(model, instance_id)
    message_id = _create_processing_message(chat_id, model)
    messages_payload = _build_messages_payload(
        data,
        chat_id,
        active_model=model,
        active_pref=pref_match,
        exclude_message_id=message_id,
    )
    active_folder_uuid = _resolve_chat_folder_uuid(chat_id, data)

    effective_system = evaluate_lorebook_entries(
        model,
        messages_payload,
        data.get("system"),
        instance_id=instance_id,
        pref=pref_match,
    )
    chat_context_prompt = _build_chat_context_prompt(
        chat_id, data, active_model=model, active_pref=pref_match
    )
    if chat_context_prompt:
        effective_system = (
            f"{effective_system}\n\n{chat_context_prompt}"
            if effective_system
            else chat_context_prompt
        )
    if effective_system:
        messages_payload.insert(0, {"role": "system", "content": effective_system})

    think = data.get("think")
    if think is None:
        think = data.get("thinking", False)

    num_ctx_val = _resolve_num_ctx(data, pref_match, props)

    active_mcp_tuples = (
        McpManager.get_enabled_tools()
        if data.get("mcp_enabled", True)
        else []
    )
    tool_map = {tool.name: (server, tool) for server, tool in active_mcp_tuples}
    ollama_tools = McpManager.to_ollama_tools(active_mcp_tuples) if active_mcp_tuples else None

    def generate_stream():
        options = {"think": bool(think)}
        if num_ctx_val is not None:
            options["num_ctx"] = num_ctx_val

        start_time = time.time()
        accumulated_content = ""
        accumulated_thinking = ""
        chunk_count = 0
        last_db_update = time.time()
        stream_stats = {}
        max_tool_turns = 5
        tool_turns = 0
        prefix_stripped = False
        prefix_buffer = ""

        try:
            client_kwargs = {"host": host}
            if headers:
                client_kwargs["headers"] = headers
            client = ollama.Client(**client_kwargs)

            chat_tools = ollama_tools
            if chat_tools and not _model_supports_tools(client, resolved_model_name, host=host):
                chat_tools = None

            chat_kwargs = {
                "model": resolved_model_name,
                "messages": messages_payload,
                "stream": True,
            }
            if options:
                chat_kwargs["options"] = options
            if think is not None:
                chat_kwargs["think"] = bool(think)
            if chat_tools:
                chat_kwargs["tools"] = chat_tools

            while True:
                try:
                    stream = client.chat(**chat_kwargs)
                    has_tool_call = False

                    for chunk in stream:
                        msg_chunk = getattr(chunk, "message", None) or (
                            chunk.get("message", {}) if isinstance(chunk, dict) else {}
                        )

                        raw_tool_calls = getattr(msg_chunk, "tool_calls", None) or (
                            msg_chunk.get("tool_calls") if isinstance(msg_chunk, dict) else None
                        )
                        if raw_tool_calls and tool_turns < max_tool_turns:
                            has_tool_call = True
                            tool_turns += 1

                            assistant_tool_calls = []
                            tool_results = []

                            for tc in raw_tool_calls:
                                call_event, result_event, asst_tc, tool_msg = _handle_ollama_tool_call(
                                    tc, tool_map, message_id, folder_uuid=active_folder_uuid
                                )
                                yield f"data: {json.dumps(call_event, ensure_ascii=False)}\n\n"
                                yield f"data: {json.dumps(result_event, ensure_ascii=False)}\n\n"
                                assistant_tool_calls.append(asst_tc)
                                tool_results.append(tool_msg)

                            messages_payload.append({
                                "role": "assistant",
                                "content": (
                                    getattr(msg_chunk, "content", None)
                                    or (msg_chunk.get("content") if isinstance(msg_chunk, dict) else "")
                                    or ""
                                ),
                                "tool_calls": assistant_tool_calls,
                            })
                            for tm in tool_results:
                                messages_payload.append(tm)

                            chat_kwargs["messages"] = messages_payload
                            if tool_turns >= max_tool_turns:
                                chat_kwargs.pop("tools", None)

                            # Break inner stream loop to re-issue client.chat() with tool results
                            break

                        raw_content = (
                            getattr(msg_chunk, "content", None)
                            or (msg_chunk.get("content") if isinstance(msg_chunk, dict) else "")
                            or getattr(chunk, "response", "")
                            or (chunk.get("response", "") if isinstance(chunk, dict) else "")
                            or ""
                        )
                        content_delta = raw_content if isinstance(raw_content, str) else ""

                        raw_thinking = (
                            getattr(msg_chunk, "thinking", None)
                            or (msg_chunk.get("thinking") if isinstance(msg_chunk, dict) else "")
                            or getattr(msg_chunk, "reasoning_content", None)
                            or (msg_chunk.get("reasoning_content") if isinstance(msg_chunk, dict) else "")
                            or getattr(chunk, "thinking", None)
                            or (chunk.get("thinking") if isinstance(chunk, dict) else "")
                            or getattr(chunk, "reasoning_content", None)
                            or (chunk.get("reasoning_content") if isinstance(chunk, dict) else "")
                            or ""
                        )
                        thinking_delta = raw_thinking if isinstance(raw_thinking, str) else ""

                        is_done = bool(getattr(chunk, "done", False))

                        for k in [
                            "total_duration",
                            "load_duration",
                            "prompt_eval_count",
                            "prompt_eval_duration",
                            "eval_count",
                            "eval_duration",
                        ]:
                            val = getattr(chunk, k, None) or (
                                chunk.get(k) if isinstance(chunk, dict) else None
                            )
                            if isinstance(val, (int, float)):
                                stream_stats[k] = val

                        if content_delta:
                            if not prefix_stripped:
                                prefix_buffer += content_delta
                                stripped_buffer = prefix_buffer.lstrip()
                                if stripped_buffer.startswith("["):
                                    if "]" in stripped_buffer or "\n" in stripped_buffer or len(prefix_buffer) > 80:
                                        cleaned = _strip_agent_prefix(prefix_buffer)
                                        prefix_stripped = True
                                        content_delta = cleaned
                                        if cleaned:
                                            accumulated_content += cleaned
                                            chunk_count += 1
                                    else:
                                        content_delta = ""
                                else:
                                    prefix_stripped = True
                                    content_delta = prefix_buffer
                                    accumulated_content += prefix_buffer
                                    chunk_count += 1
                                    prefix_buffer = ""
                            else:
                                accumulated_content += content_delta
                                chunk_count += 1

                        if is_done and not prefix_stripped and prefix_buffer:
                            content_delta = _strip_agent_prefix(prefix_buffer)
                            if content_delta:
                                accumulated_content += content_delta
                                chunk_count += 1
                            prefix_stripped = True
                            prefix_buffer = ""

                        if thinking_delta:
                            accumulated_thinking += thinking_delta

                        metadata_table = None
                        now = time.time()
                        if message_id:
                            if is_done:
                                if not stream_stats.get("total_duration"):
                                    elapsed_ns = int((time.time() - start_time) * 1e9)
                                    stream_stats["total_duration"] = elapsed_ns
                                    stream_stats["eval_count"] = (
                                        stream_stats.get("eval_count") or chunk_count
                                    )
                                    stream_stats["eval_duration"] = (
                                        stream_stats.get("eval_duration") or elapsed_ns
                                    )
                                metadata_table = build_metadata_markdown(stream_stats)
                                _persist_message_update(
                                    message_id,
                                    accumulated_content,
                                    accumulated_thinking,
                                    metadata_table=metadata_table,
                                    is_processing=False,
                                )
                            elif now - last_db_update >= 2.0:
                                _persist_message_update(
                                    message_id,
                                    accumulated_content,
                                    accumulated_thinking,
                                    is_processing=True,
                                )
                                last_db_update = now

                        out_payload = {
                            "id": message_id,
                            "model": model,
                            "content": content_delta,
                            "thinking": thinking_delta,
                            "metadata": metadata_table,
                            "done": is_done,
                        }
                        yield f"data: {json.dumps(out_payload, ensure_ascii=False)}\n\n"

                    if has_tool_call:
                        continue

                    return

                except GeneratorExit:
                    threading.Thread(
                        target=consume_upstream_to_completion,
                        args=(
                            stream,
                            app,
                            message_id,
                            accumulated_content,
                            "ollama",
                            accumulated_thinking,
                        ),
                        daemon=True,
                    ).start()
                    return
                except Exception as e:
                    if chat_kwargs.get("tools") and _is_tools_unsupported_error(e) and chunk_count == 0:
                        logger.warning(
                            "Model '%s' does not support tools. Retrying request without tools. Error: %s",
                            resolved_model_name,
                            e,
                        )
                        _MODEL_TOOL_SUPPORT_CACHE[(host or "", resolved_model_name)] = False
                        chat_kwargs.pop("tools", None)
                        continue
                    raise
        except Exception as e:
            err_msg = str(e)
            if hasattr(e, "error"):
                err_msg = str(getattr(e, "error"))
            err_payload = {
                "error": f"Failed streaming from Ollama instance: {err_msg}",
                "done": True,
            }
            yield f"data: {json.dumps(err_payload, ensure_ascii=False)}\n\n"

    response = Response(
        stream_with_context(generate_stream()), mimetype="text/event-stream"
    )
    response.headers["Cache-Control"] = "no-cache"
    response.headers["X-Accel-Buffering"] = "no"

    return response


@generate_bp.route("/route", methods=["POST"])
@generate_bp.route("/chats/<chat_id>/route", methods=["POST"])
def route_multi_agent_chat(chat_id=None):
    """
    Evaluates conversation context using instance-wide Global Coordinator Agent
    (or fallback request model) and returns an ordered list of participating agent IDs
    that should respond to the user's prompt, plus an optional coordinator message.
    """
    data = request.json or {}
    effective_chat_id = chat_id or data.get("chat_id")

    # 1. Resolve global coordinator agent identifier
    global_agent_id = data.get("global_agent_id")
    if not global_agent_id:
        pref_row = Preference.query.get("global_agent_id")
        pref_val = pref_row.get_value() if pref_row else ""
        if pref_val and isinstance(pref_val, str) and pref_val.strip():
            global_agent_id = pref_val.strip()
    if not global_agent_id:
        global_agent_id = _resolve_request_model(data, effective_chat_id)

    # 2. Resolve candidate agents in this chat
    raw_agents = data.get("agents")
    if not raw_agents or not isinstance(raw_agents, list):
        raw_agents = get_chat_agents(effective_chat_id) if effective_chat_id else []

    roster_infos = []
    for aid in raw_agents:
        info = _resolve_agent_info(aid, data.get("instance_id"))
        roster_infos.append(info)

    if not raw_agents:
        return jsonify({
            "global_agent_id": global_agent_id,
            "coordinator_message": "",
            "coordinator_message_obj": None,
            "agents": [global_agent_id],
        })

    # 3. Resolve Global Agent physical model and Ollama instance
    resolved_global_model_name, global_pref = _resolve_physical_model_name(
        global_agent_id, data.get("instance_id")
    )
    target_instance_id = (
        global_pref.instance_id
        if global_pref and global_pref.instance_id
        else data.get("instance_id")
    )
    instance, props, host, headers = _resolve_ollama_instance(
        {"instance_id": target_instance_id}
    )

    # 4. Construct routing system prompt and message history
    global_info = _resolve_agent_info(global_agent_id, target_instance_id)
    global_name = global_info.get("display_name") or global_agent_id
    coord_keys = {str(global_agent_id).strip().lower()}
    if global_info.get("id"):
        coord_keys.add(str(global_info["id"]).strip().lower())
    if global_info.get("display_name"):
        coord_keys.add(str(global_info["display_name"]).strip().lower())

    candidate_roster = [
        r for r in roster_infos
        if r["id"].lower() not in coord_keys and r["display_name"].lower() not in coord_keys
    ]
    effective_roster = candidate_roster if candidate_roster else roster_infos

    roster_descriptions = []
    for r in effective_roster:
        aid = r["id"]
        aname = r["display_name"]
        raw_desc = (r["description"] or "Participating character agent").strip()
        clean_desc = " ".join(raw_desc.split())[:240]
        roster_descriptions.append(f'- id: "{aid}", name: "{aname}", description: "{clean_desc}"')

    routing_system = (
        f"You are the Global Coordinator ({global_name}) for this multi-agent conversation.\n"
        "The user sent a message without an explicit @agent mention.\n"
        "Your job is to decide which character agent(s) from the roster should respond next, and in what exact order.\n\n"
        "CRITICAL RULES:\n"
        '1. NEVER answer or write spoken dialogue on behalf of any character in "coordinator_message". The selected character agent(s) in "agents" will generate their own reply in their own voice immediately after your routing decision.\n'
        '2. Leave "coordinator_message" as "" unless brief third-person scene-setting narration (without speaking for the addressed character) is strictly necessary.\n'
        '3. If the user addresses or asks a question to a specific character by name (e.g. "Rute, estás bem?"), you MUST include that character in "agents" (e.g. ["Rute"]).\n\n'
        '4. If a character asks a question or makes a request, you should decide if it is a question or request that should be answered or fulfilled by other agents.  If yes, include those agents in "agents" (e.g. ["Agent1", "Agent2"]).. If no, include only the character that asked the question or made the request in "agents" (e.g. ["Rute"]).\n\n'
        '5. You can also choose to include yourself in "agents" to provide additional context or information, but you should not include yourself unless it is strictly necessary.  If you include yourself, you should include yourself only once.  You should not include yourself more than once.'
        '6. Keep the same language as the user message to respond.'
        "Available Agents in this chat:\n"
        + "\n".join(roster_descriptions)
        + "\n\n"
        "Respond ONLY with valid JSON:\n"
        '{"coordinator_message": "", "agents": ["<agent_name_or_id>"]}'
    )

    routing_messages = _build_messages_payload(
        data,
        effective_chat_id,
        active_model=global_agent_id,
        active_pref=global_pref,
    )
    routing_messages.insert(0, {"role": "system", "content": routing_system})

    # 5. Call Ollama Client
    coordinator_message = ""
    selected_agents = []

    try:
        client_kwargs = {"host": host}
        if headers:
            client_kwargs["headers"] = headers
        client = ollama.Client(**client_kwargs)

        chat_res = client.chat(
            model=resolved_global_model_name,
            messages=routing_messages,
            stream=False,
            format="json",
            think=False,
            options={"think": False, "temperature": 0.2},
        )
        raw_response = ""
        if hasattr(chat_res, "message"):
            raw_response = getattr(chat_res.message, "content", "") or ""
        elif isinstance(chat_res, dict):
            raw_response = chat_res.get("message", {}).get("content", "")

        parsed_data = {}
        if raw_response:
            try:
                parsed_data = json.loads(raw_response.strip())
            except Exception:
                json_match = re.search(r"\{.*\}", raw_response, re.DOTALL)
                if json_match:
                    try:
                        parsed_data = json.loads(json_match.group(0))
                    except Exception:
                        pass

        coordinator_message = str(parsed_data.get("coordinator_message") or "").strip()
        raw_selected = parsed_data.get("agents")
        if isinstance(raw_selected, list):
            selected_agents = raw_selected
        elif isinstance(raw_selected, str) and raw_selected:
            selected_agents = [raw_selected]
    except Exception as e:
        logger.warning("Global Coordinator routing failed: %s", e)

    # 6. Map selected agents back to canonical agent IDs
    matched_agent_ids = []
    seen_matched = set()

    for sel in selected_agents:
        if not sel or not isinstance(sel, str):
            continue
        clean_sel = sel.strip().lstrip("@").lower()
        clean_sel_norm = clean_sel.replace(" ", "_").replace("-", "_")
        for r in roster_infos:
            r_id = r["id"].lower()
            r_name = r["display_name"].lower()
            r_name_norm = r_name.replace(" ", "_").replace("-", "_")
            if (
                clean_sel == r_id
                or clean_sel == r_name
                or clean_sel_norm == r_name_norm
            ) and r["id"].lower() not in seen_matched:
                matched_agent_ids.append(r["id"])
                seen_matched.add(r["id"].lower())
                break

    # 7. Fallback if no valid agents matched: inspect last user message for character names
    if not matched_agent_ids:
        non_global = [
            r
            for r in roster_infos
            if r["id"].lower() not in coord_keys
            and r["display_name"].lower() not in coord_keys
        ]

        last_user_content = ""
        for m in reversed(routing_messages):
            if m.get("role") == "user" and m.get("content"):
                last_user_content = str(m.get("content"))
                break

        if last_user_content and non_global:
            mentioned_agents = []
            for r in non_global:
                d_name = r["display_name"].strip()
                if not d_name:
                    continue
                pattern = r"\b" + re.escape(d_name) + r"\b"
                match = re.search(pattern, last_user_content, re.IGNORECASE)
                if match:
                    mentioned_agents.append((match.start(), r["id"]))
                elif d_name.lower() in last_user_content.lower():
                    idx = last_user_content.lower().find(d_name.lower())
                    mentioned_agents.append((idx, r["id"]))

            if mentioned_agents:
                mentioned_agents.sort(key=lambda x: x[0])
                for _, aid in mentioned_agents:
                    if aid.lower() not in seen_matched:
                        matched_agent_ids.append(aid)
                        seen_matched.add(aid.lower())

        if not matched_agent_ids and not coordinator_message:
            if non_global:
                matched_agent_ids = [non_global[0]["id"]]
            elif raw_agents:
                matched_agent_ids = [raw_agents[0]]
            else:
                matched_agent_ids = [global_agent_id]

    # 8. Persist coordinator message if present
    coord_msg = None
    if coordinator_message and data.get("persist_message", True) and effective_chat_id:
        try:
            coord_msg = Message(
                id=generate_uuid(),
                chat_id=effective_chat_id,
                role="assistant",
                model=global_agent_id,
                content=coordinator_message,
                date_time=current_alpaca_timestamp(),
            )
            db.session.add(coord_msg)
            db.session.commit()
        except Exception as e:
            logger.error("Failed persisting coordinator message: %s", e)

    return jsonify({
        "global_agent_id": global_agent_id,
        "coordinator_message": coordinator_message,
        "coordinator_message_obj": coord_msg.to_dict(include_attachments=True) if coord_msg else None,
        "agents": matched_agent_ids,
    })
