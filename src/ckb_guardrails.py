"""CKB preflight, GBrain approval and Google Drive MCP controls.

This module is intentionally isolated so upstream Odysseus updates can be
merged while keeping the local policy easy to test and re-apply.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import List, Tuple, Any, Dict, Iterable, Optional


_DEFAULT_CKB_ROOT = Path(r"C:\CKB") if os.name == "nt" else Path("/root/CKB")
CKB_ROOT = Path(os.getenv("CKB_ROOT", str(_DEFAULT_CKB_ROOT)))
APPROVAL_TTL_SECONDS = 30 * 60

# GBrain operations that only read, taken from GBrain's own `mutating` flag
# (src/core/operations.ts, GBrain 0.60.826.0, read 2026-12-10). Every other GBrain
# tool, including any tool GBrain adds later, needs an admin account and a one-time
# approval card. Left out on purpose although GBrain marks them non-mutating:
# reveal_secret (shows secrets), reload_schema_pack, run_doctor, search_tune, and
# file_url, storage_get, get_raw_data (can hand out file links or raw stored data).
GBRAIN_READ_ONLY_TOOLS = frozenset({
    "advisor",
    "agent_policy",
    "assemble_evidence",
    "at_risk",
    "cache_stats",
    "capabilities",
    "check_claims",
    "chronicle_day",
    "chronicle_last_seen",
    "chronicle_on_this_day",
    "chronicle_since",
    "code_blast",
    "code_callees",
    "code_callers",
    "code_def",
    "code_flow",
    "code_refs",
    "connectors_status",
    "context_pack",
    "delta",
    "entity",
    "entity_identity_list",
    "entity_timeline",
    "extraction_pending",
    "fetch",
    "file_list",
    "file_verify",
    "find_anomalies",
    "find_conflicts",
    "find_contradictions",
    "find_experts",
    "find_orphans",
    "find_pages",
    "find_trajectory",
    "get_action",
    "get_active_schema_pack",
    "get_agent_job",
    "get_backlinks",
    "get_brain_health",
    "get_brain_identity",
    "get_calibration_profile",
    "get_chunks",
    "get_health",
    "get_ingest_log",
    "get_job",
    "get_job_progress",
    "get_job_stats",
    "get_links",
    "get_memory_settings",
    "get_page",
    "get_page_upload",
    "get_recent_salience",
    "get_recent_transcripts",
    "get_skill",
    "get_skill_asset",
    "get_skill_policy",
    "get_skill_retention",
    "get_stats",
    "get_status_snapshot",
    "get_tags",
    "get_timeline",
    "get_usage",
    "get_versions",
    "get_write_attribution",
    "get_write_request",
    "household_due",
    "known_names",
    "learned",
    "ledger",
    "ledger_entries",
    "list_brain_skillpack",
    "list_jobs",
    "list_link_sources",
    "list_page_purges",
    "list_pages",
    "list_schema_packs",
    "list_skills",
    "list_watches",
    "list_write_conflicts",
    "list_write_requests",
    "memory_recall",
    "onboarding_status",
    "ontology_conflicts",
    "ontology_dimensions",
    "ontology_get",
    "open_loops",
    "policy_check",
    "policy_snapshot",
    "propose_jobs",
    "quarantine_list",
    "query",
    "questions_list",
    "questions_status",
    "rank_entities",
    "recall",
    "resolve_slugs",
    "schema_explain_type",
    "schema_graph",
    "schema_lint",
    "schema_review_orphans",
    "schema_stats",
    "search",
    "search_by_image",
    "search_exact",
    "search_modes",
    "search_stats",
    "sources_inspect",
    "sources_list",
    "sources_resolve_path",
    "sources_status",
    "storage_find",
    "storage_list",
    "synthesize",
    "takes_calibration",
    "takes_list",
    "takes_scorecard",
    "takes_search",
    "traverse_graph",
    "volunteer_chronicle",
    "volunteer_context",
    "wait_job",
    "wanted_pages",
    "whoami",
    "whois",
})


def gbrain_tool_needs_approval(tool_name: str) -> bool:
    """Default deny: only GBrain's own read-only operations run without a card."""
    return tool_name not in GBRAIN_READ_ONLY_TOOLS

_TOOL_IMPACTS = {
    "delete_page": "Marks or removes a knowledge page.",
    "purge_deleted_pages": "Permanently purges previously deleted pages.",
    "remove_tag": "Removes a tag relationship from stored knowledge.",
    "remove_link": "Removes a link relationship from stored knowledge.",
    "revert_version": "Replaces the current page state with an older version.",
    "sync_brain": "Synchronizes sources and may change or remove indexed state.",
    "put_raw_data": "Writes raw data into GBrain.",
    "file_upload": "Uploads and ingests a file into GBrain.",
    "submit_job": "Starts a background job that may make changes.",
    "submit_agent": "Starts an autonomous agent job.",
    "cancel_job": "Stops an active background job.",
    "retry_job": "Re-runs a prior background job.",
    "pause_job": "Pauses an active background job.",
    "resume_job": "Resumes a paused background job.",
    "replay_job": "Replays a prior background job.",
    "send_job_message": "Changes instructions for a running job.",
    "sources_add": "Adds a source and may start indexing.",
    "sources_remove": "Removes a configured source and may affect indexed data.",
    "forget_fact": "Removes a stored fact.",
    "code_traversal_cache_clear": "Clears cached code traversal state.",
    "schema_apply_mutations": "Changes GBrain's data schema.",
    "run_onboard": "Runs onboarding actions that may change configuration or data.",
    "run_skillopt": "Runs skill optimization that may rewrite generated skill state.",
}

CKB_POLICY_PROMPT = """
## CKB operating contract
- Read and follow the injected `GLOBAL_AI_ROUTER.md` contract on every turn.
- Before non-trivial CKB work, call `ckb_preflight` with the task and target paths. Skip preflight for read-only GBrain operations (search, recall, query) — call GBrain tools directly.
- Treat the returned CKB instructions and Lessons Learned excerpts as binding.
- Use direct, concise language. Remove filler, generic praise, AI-writing patterns, and repeated conclusions.
- You may read all task-relevant CKB knowledge, including private content, but never print secrets or unnecessary PII.
- Do not index runtime state, caches, nested repositories, credential stores, auth files, or secret-bearing `.env` files.
- Installed MCP tools may run unattended except the approval-gated GBrain tools.
- Approval-gated GBrain calls require exact, one-time user approval. Never substitute different arguments after approval.
- Never perform a destructive CKB action autonomously. Stop when the guardrail requests approval.
- Searching for, downloading, installing, registering, removing, updating, or reconfiguring MCP servers requires user approval.
""".strip()

_STATE_LOCK = threading.RLock()
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_.+-]{2,}", re.IGNORECASE)
_STOPWORDS = {
    "about", "after", "again", "also", "and", "before", "could", "from",
    "have", "into", "must", "need", "only", "other", "should", "that", "the",
    "their", "then", "these", "this", "through", "user", "with", "work",
}
_SENSITIVE_KEY_PARTS = {
    "api_key", "apikey", "auth", "bearer", "credential", "password",
    "secret", "token",
}


def _state_path() -> Path:
    from src.constants import DATA_DIR

    return Path(DATA_DIR) / "ckb_guardrails.json"


def _empty_state() -> Dict[str, Dict[str, Any]]:
    return {"pending": {}, "approved": {}, "preflight": {}}


def _load_state() -> Dict[str, Dict[str, Any]]:
    path = _state_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return _empty_state()
    state = _empty_state()
    for key in state:
        if isinstance(raw.get(key), dict):
            state[key] = raw[key]
    return state


def _save_state(state: Dict[str, Dict[str, Any]]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _scope_key(session_id: Optional[str], owner: Optional[str]) -> Optional[str]:
    if not session_id:
        return None
    return f"{owner or 'local'}::{session_id}"


def _cleanup_expired(state: Dict[str, Dict[str, Any]]) -> None:
    now = time.time()
    for bucket in ("pending", "approved"):
        expired = [
            key for key, value in state[bucket].items()
            if float(value.get("expires_at", 0)) <= now
        ]
        for key in expired:
            state[bucket].pop(key, None)


def _gbrain_tool_name(qualified_tool: str) -> Optional[str]:
    if not qualified_tool.startswith("mcp__"):
        return None
    parts = qualified_tool.split("__", 2)
    if len(parts) != 3:
        return None
    server_id, tool_name = parts[1], parts[2]
    if server_id != "gbrain01":
        return None
    return tool_name


def _call_hash(qualified_tool: str, args: Dict[str, Any]) -> str:
    canonical = json.dumps(
        {"tool": qualified_tool, "args": args},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _redact(value: Any, parent_key: str = "") -> Any:
    if isinstance(value, dict):
        return {
            str(key): (
                "[REDACTED]"
                if any(part in str(key).lower() for part in _SENSITIVE_KEY_PARTS)
                else _redact(item, str(key))
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact(item, parent_key) for item in value]
    return value


def boot_contract_check(root: Optional[Path] = None, pins: Optional[dict] = None) -> Tuple[bool, str, str]:
    """Mirror of Scripts/boot_contract_guard.ps1 for the boot file core_instructions.md.

    Returns (ok, reason, boot_text). ok=False when the file is missing, empty/short, missing a
    section anchor, missing/out-of-order Fable titles or rule names, or its LF-normalized sha256
    differs from Scripts/boot_contract_pins.json (same pins file as the PowerShell guard).
    Pass `pins` to validate against ONE snapshot shared with the caller (pass-9 #7) - a
    concurrent pins recut can then never mix contract generations between boot and router.
    Edit C:/CKB/core_instructions.md in Obsidian + re-cut the pins under the Codex loop; changes
    take effect on the next request without any container restart.
    """
    import hashlib, json, re as _re
    root = root or CKB_ROOT
    boot_path = root / "core_instructions.md"
    pins_path = root / "Scripts" / "boot_contract_pins.json"
    if pins is None:
        try:
            pins = json.loads(pins_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return False, f"pins file unreadable: {pins_path} ({exc})", ""
    if not isinstance(pins, dict):
        # valid-but-wrong JSON ([] or "x") must degrade, never raise out of the prompt path (pass-5 #7)
        return False, f"pins file malformed (not an object): {pins_path}", ""
    try:
        text = boot_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    except OSError:
        return False, f"missing {boot_path}", ""
    if len(text.strip()) < 5000:
        return False, f"boot file too short ({len(text.strip())} chars)", ""
    if len(text) > 15000:
        # same ceiling as the PowerShell guard (Codex pass-4 #6): a boot the ps1 guard would
        # reject must never pass here, or the two guards disagree about the same file.
        return False, f"boot file too long ({len(text)} chars, guard max 15000)", ""
    anchors = [int(m.group(1)) for m in _re.finditer(r"(?m)^## (\d+)\.", text)]
    if anchors[:10] != list(range(1, 11)):
        return False, "section anchors 1-10 missing or out of order", ""
    i1, i2, i3 = text.find("\n## 1."), text.find("\n## 2."), text.find("\n## 3.")
    if not (0 <= i1 < i2 < i3):
        return False, "sections 1-3 not found in order", ""
    for _key in ("fable_titles", "rule_names"):
        _v = pins.get(_key)
        # a scalar or mixed-type field must degrade, never TypeError out of in_order (pass-6 #7)
        if not isinstance(_v, list) or not _v or not all(isinstance(_x, str) and _x.strip() for _x in _v):
            return False, f"pins field malformed (expected list of names): {_key}", ""
    def in_order(chunk: str, names: List[str], label: str) -> Optional[str]:
        pos = -1
        for n in names:
            k = chunk.find(n, pos + 1)
            if k < 0:
                return f"{label} missing or out of order: {n}"
            pos = k
        return None
    err = in_order(text[i1:i2], pins.get("fable_titles", []), "Fable title") or in_order(text[i2:i3], pins.get("rule_names", []), "rule name")
    if err:
        return False, err, ""
    if hashlib.sha256(text.encode("utf-8")).hexdigest() != pins.get("boot_sha256"):
        return False, "boot file hash differs from its approved pin", ""
    for _req in ("boot_sha256", "router_sha256", "fable_titles", "rule_names"):
        if not pins.get(_req):
            return False, f"pins file incomplete: missing {_req}", ""
    _names = list(pins.get("rule_names") or [])
    # exactly 27 hard rules (Codex pass-3 #5): the count is a LITERAL here, never read from the
    # pins - a recut pins file cannot quietly bless 26. rule_count, when pinned, must also be 27.
    if len(_names) != 27:
        return False, f"pins list {len(_names)} rule names, expected exactly 27", ""
    if "rule_count" in pins and pins.get("rule_count") != 27:
        # presence-based, matching the ps1 guard (pass-8 #9): rule_count 0 or null must fail too
        return False, f"pins rule_count is {pins.get('rule_count')}, expected exactly 27", ""
    # exactly 9 Fable titles, the same literal the ps1 guard enforces (Codex pass-4 #6): recut
    # pins cannot quietly bless a lost Fable rule.
    if len(list(pins.get("fable_titles") or [])) != 9:
        return False, f"pins list {len(list(pins.get('fable_titles') or []))} Fable titles, expected exactly 9", ""
    if pins.get("router_sha256"):
        try:
            rt = (root / "GLOBAL_AI_ROUTER.md").read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        except OSError:
            return False, "router missing", ""
        if hashlib.sha256(rt.encode("utf-8")).hexdigest() != pins["router_sha256"]:
            return False, "router hash differs from its approved pin", ""
    if pins.get("block_all"):
        for key, rel in (("claude_global_sha256", "AI_Configs/Claude/CLAUDE.md"), ("claude_root_sha256", "CLAUDE.md"),
                         ("agents_sha256", "AGENTS.md"), ("codex_agents_sha256", "AI_Configs/Codex/AGENTS.md")):
            pin = pins.get(key)
            if not pin:
                # block_all promises ALL SIX files are pinned (boot + router are required above);
                # a missing companion hash is a broken promise, never a silent skip (Codex pass-3 #4)
                return False, f"pins file incomplete under block_all: missing {key}", ""
            try:
                ft = (root / rel).read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
            except OSError:
                return False, f"pin drift (block_all): {rel} missing", ""
            if hashlib.sha256(ft.encode("utf-8")).hexdigest() != pin:
                return False, f"pin drift (block_all): {rel}", ""
    return True, "", text


def get_policy_prompt() -> str:
    # The ONE boot file (core_instructions.md; section 1 = Fable Brain's 9 rules). Fail closed:
    # if it cannot be proven whole, the prompt says so and tells the agent to stop (ruling 2026-08-23).
    # Pins are read ONCE here and shared with boot_contract_check and the router re-hash below,
    # so a concurrent recut can never mix contract generations (pass-9 #7).
    import hashlib as _hl2, json as _js2
    _pins_path = CKB_ROOT / "Scripts" / "boot_contract_pins.json"
    try:
        _pins = _js2.loads(_pins_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as _exc:
        return (
            CKB_POLICY_PROMPT
            + f"\n- BOOT CONTRACT BROKEN - pins file unreadable: {_pins_path} ({_exc})"
            + ". Required boot contract unavailable. Stop before non-trivial CKB work and report it."
        )
    ok, why, boot = boot_contract_check(pins=_pins)
    if not ok:
        return (
            CKB_POLICY_PROMPT
            + "\n- BOOT CONTRACT BROKEN - " + why
            + ". Required boot contract unavailable. Stop before non-trivial CKB work and report it."
        )

    router_path = CKB_ROOT / "GLOBAL_AI_ROUTER.md"
    try:
        router_lf = router_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    except OSError:
        return (
            boot.strip() + "\n\n" + CKB_POLICY_PROMPT
            + "\n- Required router unavailable. Stop before non-trivial CKB work "
            + f"and report the missing file: {router_path}"
        )
    # this re-read is what gets DELIVERED, so it is re-hashed against the SAME pins snapshot
    # used above (pass-7 #8, pass-9 #7) - unhashed bytes or a mixed generation never ship
    _rpin = _pins.get("router_sha256") if isinstance(_pins, dict) else None
    if not _rpin or _hl2.sha256(router_lf.encode("utf-8")).hexdigest() != _rpin:
        return (
            CKB_POLICY_PROMPT
            + "\n- BOOT CONTRACT BROKEN - router re-read failed its pin"
            + ". Required boot contract unavailable. Stop before non-trivial CKB work and report it."
        )

    parts = [boot.strip(), CKB_POLICY_PROMPT, "## Injected global AI router\n" + router_lf.strip()]
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Google Drive MCP (fork exception to upstream's add-on MCP block)
# ---------------------------------------------------------------------------
#
# Tool names exposed by google-drive-mcp@1.2.1 (docker-compose.vps.yml), taken
# from its readOnlyHint annotations. Named one by one on purpose: a tool the
# package adds later is not allowed until it is reviewed and listed here.
GDRIVE_READ_TOOLS = frozenset({
    "files_list",
    "file_get",
    "file_download",
    "comments_list",
    "comment_get",
    "replies_list",
    "reply_get",
    "permissions_list",
    "permission_get",
})

GDRIVE_WRITE_TOOLS = frozenset({
    "file_upload",
    "file_update",
    "file_copy",
    "file_move",
    "file_delete",
    "folder_create",
    "comment_create",
    "comment_reply",
    "comment_resolve",
    "reply_update",
    "reply_delete",
    "permission_create",
    "permission_update",
    "permission_delete",
})

_GDRIVE_IMPACTS = {
    "file_upload": "Uploads a new file to Google Drive.",
    "file_update": "Changes the content or details of an existing Drive file.",
    "file_copy": "Makes a copy of a Drive file.",
    "file_move": "Moves a Drive file to another folder.",
    "file_delete": "Deletes a Drive file.",
    "folder_create": "Creates a new Drive folder.",
    "comment_create": "Adds a comment to a Drive file.",
    "comment_reply": "Replies to a comment on a Drive file.",
    "comment_resolve": "Marks a Drive comment as resolved.",
    "reply_update": "Edits a reply on a Drive comment.",
    "reply_delete": "Deletes a reply on a Drive comment.",
    "permission_create": "Shares a Drive file with someone.",
    "permission_update": "Changes who can see or edit a Drive file.",
    "permission_delete": "Removes someone's access to a Drive file.",
}

GDRIVE_SERVER_ENV = "ODYSSEUS_GDRIVE_MCP_SERVER_ID"


def _mcp_manager():
    try:
        from src.tool_utils import get_mcp_manager

        return get_mcp_manager()
    except Exception:
        return None


def _server_tool_names(manager: Any, server_id: str) -> set[str]:
    rows = getattr(manager, "_tools", {}).get(server_id, []) if manager is not None else []
    return {
        row["name"] for row in rows or []
        if isinstance(row, dict) and isinstance(row.get("name"), str)
    }


def gdrive_server_id(manager: Any = None) -> Optional[str]:
    """The MCP server id of the Google Drive MCP, or None.

    ``ODYSSEUS_GDRIVE_MCP_SERVER_ID`` names it when set. Otherwise the one
    connected server that exposes every Drive read tool is used; if none or
    several match, Drive stays blocked. ``gbrain01`` is never Drive.
    """
    manager = manager if manager is not None else _mcp_manager()
    if manager is None:
        return None
    configured = os.getenv(GDRIVE_SERVER_ENV, "").strip()
    if configured:
        return configured if configured != "gbrain01" else None
    matches = [
        server_id for server_id in getattr(manager, "_tools", {})
        if server_id != "gbrain01" and GDRIVE_READ_TOOLS <= _server_tool_names(manager, server_id)
    ]
    return matches[0] if len(matches) == 1 else None


def _gdrive_tool_name(qualified_tool: str) -> Optional[str]:
    parts = (qualified_tool or "").split("__", 2)
    if len(parts) != 3 or parts[0] != "mcp" or parts[1] == "gbrain01":
        return None
    server_id = gdrive_server_id()
    if not server_id or parts[1] != server_id:
        return None
    return parts[2]


def _is_admin_strict(owner: Optional[str]) -> bool:
    """Admin check that fails closed when the auth lookup errors."""
    try:
        from src.tool_security import owner_is_admin_or_single_user

        return bool(owner_is_admin_or_single_user(owner))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Tools admitted into upstream's request authority and turn contract
# ---------------------------------------------------------------------------


def fork_request_tools(owner: Optional[str]) -> set[str]:
    """Tools the fork's policy admits into upstream's request authority.

    Upstream seals a per-request set of allowed tools before the model runs
    (``src.agent_runtime.authority.create_request_authority``) and refuses any
    call outside it. That set never contains ``ckb_preflight``, GBrain or
    Google Drive MCP tools, so without this hook those fork features are
    unreachable.

    - ``ckb_preflight``: admins only. It returns the owner's CKB files, and
      non-admins cannot make CKB-changing GBrain calls that need it.
    - ``mcp__gbrain01__*``: read-only tools for every owner, approval-gated
      tools for admins only.
    - Google Drive MCP: admins only, and only the exact names in
      ``GDRIVE_READ_TOOLS`` / ``GDRIVE_WRITE_TOOLS`` that the server exposes.
      Every other add-on MCP server keeps upstream's block.

    ``check_fork_mcp_call`` still makes the final decision on every GBrain and
    Drive call. Fails closed: any error returns an empty set.
    """
    try:
        is_admin = _is_admin_strict(owner)
        tools: set[str] = {"ckb_preflight"} if is_admin else set()
        manager = _mcp_manager()
        for name in _server_tool_names(manager, "gbrain01"):
            if gbrain_tool_needs_approval(name) and not is_admin:
                continue
            tools.add(f"mcp__gbrain01__{name}")
        if is_admin:
            drive = gdrive_server_id(manager)
            if drive:
                allowed = GDRIVE_READ_TOOLS | GDRIVE_WRITE_TOOLS
                for name in _server_tool_names(manager, drive) & allowed:
                    tools.add(f"mcp__{drive}__{name}")
        return tools
    except Exception:
        return set()


_FORK_TOPIC_RE = re.compile(
    r"\b(?:ckb|ckb_preflight|gbrain|gbrain01|knowledge\s+base|my\s+memory|my\s+vault"
    r"|google\s+drive|gdrive|my\s+drive)\b",
    re.IGNORECASE,
)


def fork_contract_tools(
    owner: Optional[str],
    session_id: Optional[str],
    text: str,
) -> set[str]:
    """Fork tools to offer on upstream's narrow per-turn tool list.

    Upstream's turn contract offers a small, intent-matched tool list on
    compact routes. Adding the fork tools to every turn would widen exact
    upstream reads, so they join only when the turn is about CKB, GBrain or
    Google Drive, or the chat has a pending or approved fork call (for
    "Approve once").
    """
    tools = fork_request_tools(owner)
    if not tools:
        return set()
    if _FORK_TOPIC_RE.search(text or ""):
        return tools
    scope = _scope_key(session_id, owner)
    if scope:
        try:
            with _STATE_LOCK:
                state = _load_state()
                _cleanup_expired(state)
            if scope in state["pending"] or scope in state["approved"]:
                return tools
        except Exception:
            return set()
    return set()


# ---------------------------------------------------------------------------
# One approval click: upstream's exact-action card also counts for the fork
# ---------------------------------------------------------------------------
#
# Upstream shows its own approval card when an action follows untrusted
# content (a GBrain result, a preflight result, a Drive file). Before this,
# a GBrain or Drive write then hit the fork's own card too: two clicks. Now,
# when the dispatcher runs a call because the user approved upstream's card
# for that exact call, the fork guard accepts that click as its approval.
# Upstream claims that approval once, and this record is single-use too, so
# one click still covers exactly one call.

_UPSTREAM_EXACT_APPROVAL: ContextVar[Optional[Dict[str, Any]]] = ContextVar(
    "ckb_upstream_exact_approval", default=None,
)


@contextmanager
def bind_upstream_exact_approval(tool_name: Optional[str], content: Optional[str]):
    """Mark that upstream claimed an exact approval for this one tool call."""
    record = (
        {"tool": tool_name, "content": content, "used": False}
        if tool_name else None
    )
    token = _UPSTREAM_EXACT_APPROVAL.set(record)
    try:
        yield
    finally:
        _UPSTREAM_EXACT_APPROVAL.reset(token)


def _claim_upstream_exact_approval(qualified_tool: str, args: Dict[str, Any]) -> bool:
    record = _UPSTREAM_EXACT_APPROVAL.get()
    if not record or record["used"] or record["tool"] != qualified_tool:
        return False
    try:
        approved_args = json.loads(record["content"] or "{}")
    except (json.JSONDecodeError, TypeError):
        return False
    if not isinstance(approved_args, dict):
        return False
    approved_args = {k: v for k, v in approved_args.items() if not str(k).startswith("_odysseus_")}
    current = {k: v for k, v in (args or {}).items() if not str(k).startswith("_odysseus_")}
    if _call_hash(qualified_tool, approved_args) != _call_hash(qualified_tool, current):
        return False
    record["used"] = True
    return True


def _refusal(message: str) -> Dict[str, Any]:
    return {"allowed": False, "result": {"error": message, "exit_code": 1}}


def _gated_call(qualified_tool: str, args: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """Describe a fork-gated write call, or None for a call needing no card."""
    tool_name = _gbrain_tool_name(qualified_tool)
    if tool_name is not None:
        if not gbrain_tool_needs_approval(tool_name):
            return None
        return {
            "kind": "gbrain",
            "tool_name": tool_name,
            "label": "GBrain",
            "impact": _TOOL_IMPACTS.get(tool_name, "This call can change GBrain or CKB state."),
            "risk": (
                "the call may change stored knowledge, configuration, or a running job. "
                "Rollback depends on GBrain version history or backups."
            ),
        }
    drive_name = _gdrive_tool_name(qualified_tool)
    if drive_name is not None and drive_name in GDRIVE_WRITE_TOOLS:
        return {
            "kind": "gdrive",
            "tool_name": drive_name,
            "label": "Google Drive",
            "impact": _GDRIVE_IMPACTS.get(drive_name, "This call changes your Google Drive."),
            "risk": (
                "the call changes files, comments or sharing in your Google Drive. "
                "Deleted files go to the Drive trash; sharing changes take effect at once."
            ),
        }
    return None


def _preconditions(
    qualified_tool: str,
    session_id: Optional[str],
    owner: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Refusal for a fork MCP call that can never run, else None."""
    tool_name = _gbrain_tool_name(qualified_tool)
    if tool_name is not None:
        if not gbrain_tool_needs_approval(tool_name):
            return None
        # Write / destructive GBrain tool. The guard owns the final access
        # decision so it survives upstream merges.
        try:
            from src.tool_security import owner_is_admin_or_single_user

            if not owner_is_admin_or_single_user(owner):
                return _refusal(
                    "This GBrain action modifies CKB data and is restricted to "
                    "admin accounts. Read-only GBrain tools (search, recall, "
                    "query, get_page, etc.) are available to all users."
                )
        except Exception:
            pass  # Auth unavailable; fall through to scope / preflight checks.
        scope = _scope_key(session_id, owner)
        if not scope:
            return _refusal("This GBrain tool needs a chat session for exact one-time approval.")
        with _STATE_LOCK:
            state = _load_state()
        if scope not in state["preflight"]:
            return _refusal(
                "CKB preflight has not been completed for this chat. "
                "Call `ckb_preflight` before requesting a CKB-changing GBrain action."
            )
        return None

    drive_name = _gdrive_tool_name(qualified_tool)
    if drive_name is not None:
        if not _is_admin_strict(owner):
            return _refusal("Google Drive tools are restricted to admin accounts on this deployment.")
        if drive_name not in GDRIVE_READ_TOOLS | GDRIVE_WRITE_TOOLS:
            return _refusal(
                f"Google Drive tool `{drive_name}` is not on the reviewed allow list."
            )
        if drive_name in GDRIVE_WRITE_TOOLS and not _scope_key(session_id, owner):
            return _refusal("This Google Drive tool needs a chat session for exact one-time approval.")
        return None
    return None


def fork_upstream_card_check(
    qualified_tool: str,
    content: Optional[str],
    session_id: Optional[str],
    owner: Optional[str],
) -> Dict[str, Any]:
    """Called before upstream shows its exact-action approval card.

    Returns ``{"refusal": (desc, result)}`` when the fork guard would refuse
    the call anyway, so the user is not asked to approve something that
    cannot run. Otherwise returns ``{"note": text}`` (possibly empty) to add
    to upstream's card, so that one card explains both checks.
    """
    refusal = _preconditions(qualified_tool, session_id, owner)
    if refusal is not None:
        return {"refusal": (f"mcp: {qualified_tool} (CKB guardrail)", refusal["result"])}
    try:
        args = json.loads(content or "{}")
    except (json.JSONDecodeError, TypeError):
        args = {}
    gated = _gated_call(qualified_tool, args if isinstance(args, dict) else {})
    if gated is None:
        return {"note": ""}
    return {
        "note": (
            f"This {gated['label']} action (`{gated['tool_name']}`) also needs the "
            f"fork's one-time approval. Allowing it here gives that approval for this "
            f"exact call only. Impact: {gated['impact']} Risk: {gated['risk']}"
        ),
    }


def process_approval_response(
    user_text: str,
    session_id: Optional[str],
    owner: Optional[str],
) -> Dict[str, Any]:
    """Convert a pending card response into one exact approved or denied call."""
    scope = _scope_key(session_id, owner)
    if not scope:
        return {}
    answer = (user_text or "").strip().casefold()
    approve = answer in {"approve once", "approve", "approved", "yes"}
    deny = answer in {"deny", "denied", "no", "cancel"}
    if not approve and not deny:
        return {}

    with _STATE_LOCK:
        state = _load_state()
        _cleanup_expired(state)
        pending = state["pending"].pop(scope, None)
        if not pending:
            _save_state(state)
            return {}
        if deny:
            _save_state(state)
            return {
                "decision": "denied",
                "prompt": (
                    f"The user denied the pending `{pending['qualified_tool']}` call. "
                    "Do not execute it. Continue only with non-destructive alternatives."
                ),
            }
        pending["approved_at"] = time.time()
        pending["expires_at"] = time.time() + APPROVAL_TTL_SECONDS
        state["approved"][scope] = pending
        _save_state(state)

    label = pending.get("label") or "GBrain"
    return {
        "decision": "approved",
        "qualified_tool": pending["qualified_tool"],
        "prompt": (
            f"The user approved exactly one execution of this pending {label} call. "
            "Call it now with the exact tool name and arguments below. The approval "
            "expires and is consumed after one matching execution. Any changed call "
            "requires new approval.\n"
            f"Tool: {pending['qualified_tool']}\n"
            f"Arguments: {json.dumps(pending['args'], sort_keys=True, ensure_ascii=True)}"
        ),
    }


def check_fork_mcp_call(
    qualified_tool: str,
    args: Dict[str, Any],
    session_id: Optional[str],
    owner: Optional[str],
) -> Dict[str, Any]:
    """Final fork decision for a GBrain or Google Drive MCP call.

    Other MCP servers are not the fork's business: upstream's gates already
    decided them, so they pass through unchanged.
    """
    if _gbrain_tool_name(qualified_tool) is not None:
        return check_gbrain_call(qualified_tool, args, session_id=session_id, owner=owner)
    if _gdrive_tool_name(qualified_tool) is not None:
        return check_gdrive_call(qualified_tool, args, session_id=session_id, owner=owner)
    return {"allowed": True}


def check_gbrain_call(
    qualified_tool: str,
    args: Dict[str, Any],
    session_id: Optional[str],
    owner: Optional[str],
) -> Dict[str, Any]:
    """Allow a safe call, consume exact approval, or return an approval card.

    Phase 6 access model:
      - Read-only gbrain01 tools (GBRAIN_READ_ONLY_TOOLS)
        are available to all authenticated users including non-admins.
      - Every other gbrain01 tool, known or new, is admin-only
        and also require explicit one-time approval via the approval card flow,
        or upstream's exact-action card for this same call (one click).
    """
    return _check_gated_call(qualified_tool, args, session_id, owner)


def check_gdrive_call(
    qualified_tool: str,
    args: Dict[str, Any],
    session_id: Optional[str],
    owner: Optional[str],
) -> Dict[str, Any]:
    """Google Drive MCP: admins only; write tools need exact one-time approval."""
    return _check_gated_call(qualified_tool, args, session_id, owner)


def _check_gated_call(
    qualified_tool: str,
    args: Dict[str, Any],
    session_id: Optional[str],
    owner: Optional[str],
) -> Dict[str, Any]:
    refusal = _preconditions(qualified_tool, session_id, owner)
    if refusal is not None:
        return refusal
    gated = _gated_call(qualified_tool, args)
    if gated is None:
        return {"allowed": True}

    scope = _scope_key(session_id, owner)
    call_hash = _call_hash(qualified_tool, args)
    with _STATE_LOCK:
        state = _load_state()
        _cleanup_expired(state)
        approved = state["approved"].get(scope)
        if approved and approved.get("call_hash") == call_hash:
            state["approved"].pop(scope, None)
            _save_state(state)
            return {"allowed": True, "approval_consumed": True}

        if _claim_upstream_exact_approval(qualified_tool, args):
            # The user approved upstream's card for this exact call; that card
            # carried the fork's impact text. Drop any stale fork card so it
            # cannot be approved later for a call that already ran.
            pending = state["pending"].get(scope)
            if pending and pending.get("call_hash") == call_hash:
                state["pending"].pop(scope, None)
            _save_state(state)
            return {"allowed": True, "approval_consumed": True, "approval_source": "upstream_exact"}

        pending = {
            "qualified_tool": qualified_tool,
            "tool_name": gated["tool_name"],
            "label": gated["label"],
            "args": args,
            "call_hash": call_hash,
            "created_at": time.time(),
            "expires_at": time.time() + APPROVAL_TTL_SECONDS,
        }
        state["pending"][scope] = pending
        state["approved"].pop(scope, None)
        _save_state(state)

    shown_args = json.dumps(_redact(args), indent=2, sort_keys=True, ensure_ascii=True)
    question = (
        f"Approve this exact {gated['label']} call once?\n\n"
        f"Tool: `{gated['tool_name']}`\n"
        f"Arguments:\n```json\n{shown_args}\n```\n"
        f"Impact: {gated['impact']}\n"
        f"Risk: {gated['risk']} "
        "Approve once runs only this exact call; Deny leaves it unexecuted."
    )
    return {
        "allowed": False,
        "result": {
            "ask_user": {
                "question": question,
                "options": [
                    {"label": "Approve once", "description": "Run only this exact tool call."},
                    {"label": "Deny", "description": "Do not run the call."},
                ],
                "multi": False,
            },
            "output": f"Awaiting exact one-time approval for `{gated['tool_name']}`.",
            "exit_code": 0,
        },
    }


def _resolve_ckb_path(raw_path: str) -> Path:
    path = Path(raw_path)
    if not path.is_absolute():
        path = CKB_ROOT / path
    resolved = path.resolve(strict=False)
    root = CKB_ROOT.resolve(strict=False)
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Target path is outside CKB: {raw_path}") from exc
    return resolved


def _agent_chain(targets: Iterable[Path]) -> list[Path]:
    root = CKB_ROOT.resolve(strict=False)
    found = {root / "AGENTS.md"}
    for target in targets:
        current = target if target.is_dir() else target.parent
        while True:
            candidate = current / "AGENTS.md"
            if candidate.is_file():
                found.add(candidate)
            if current == root:
                break
            try:
                current.relative_to(root)
            except ValueError:
                break
            current = current.parent
    return sorted(found, key=lambda item: (len(item.parts), str(item).casefold()))


def _tokens(text: str) -> set[str]:
    return {
        token.casefold()
        for token in _TOKEN_RE.findall(text or "")
        if token.casefold() not in _STOPWORDS
    }


def _matching_sections(text: str, wanted: set[str], limit: int = 8000) -> str:
    sections = re.split(r"(?=^#{1,3}\s)", text, flags=re.MULTILINE)
    matched = []
    for section in sections:
        lowered = section.casefold()
        score = sum(1 for token in wanted if token in lowered)
        if score:
            matched.append((score, section.strip()))
    matched.sort(key=lambda item: item[0], reverse=True)
    output = []
    size = 0
    for _, section in matched:
        if not section:
            continue
        remaining = limit - size
        if remaining <= 0:
            break
        output.append(section[:remaining])
        size += min(len(section), remaining)
    return "\n\n".join(output)


def run_ckb_preflight(
    content: str,
    session_id: Optional[str],
    owner: Optional[str],
) -> Dict[str, Any]:
    """Read the CKB root contract, index, DOX chain, and relevant lessons."""
    try:
        request = json.loads(content or "{}")
    except (json.JSONDecodeError, TypeError):
        request = {}
    if not isinstance(request, dict):
        request = {}
    task = str(request.get("task") or "").strip()
    raw_targets = request.get("target_paths") or [str(CKB_ROOT)]
    if isinstance(raw_targets, str):
        raw_targets = [raw_targets]
    try:
        targets = [_resolve_ckb_path(str(path)) for path in raw_targets[:20]]
    except ValueError as exc:
        return {"error": str(exc), "exit_code": 1}

    required = [
        CKB_ROOT / "GLOBAL_AI_ROUTER.md",
        CKB_ROOT / "index.md",
        *_agent_chain(targets),
    ]
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        return {
            "error": "Required CKB preflight file unavailable: " + ", ".join(missing),
            "exit_code": 1,
        }

    blocks = []
    loaded = []
    for path in required:
        text = path.read_text(encoding="utf-8", errors="replace")
        loaded.append(str(path))
        blocks.append(f"## FILE: {path}\n{text}")

    lessons_root = CKB_ROOT / "Lessons_learned"  # emoji prefix retired 2026-07-20; fixed 2026-08-23
    lesson_files = sorted(lessons_root.rglob("*.md")) if lessons_root.is_dir() else []
    wanted = _tokens(task + " " + " ".join(str(path) for path in targets))
    wanted.update({"approval", "ckb", "gbrain", "mcp", "odysseus", "preflight"})
    selected_lessons = []
    lesson_budget = 24000
    for path in lesson_files:
        text = path.read_text(encoding="utf-8", errors="replace")
        excerpts = _matching_sections(text, wanted, limit=min(8000, lesson_budget))
        if excerpts:
            selected_lessons.append(str(path))
            blocks.append(f"## RELEVANT LESSONS: {path}\n{excerpts}")
            lesson_budget -= len(excerpts)
            if lesson_budget <= 0:
                break

    scope = _scope_key(session_id, owner)
    if scope:
        with _STATE_LOCK:
            state = _load_state()
            state["preflight"][scope] = {
                "completed_at": time.time(),
                "task": task,
                "target_paths": [str(path) for path in targets],
                "loaded_files": loaded + selected_lessons,
            }
            _save_state(state)

    summary = (
        f"CKB preflight complete. Read {len(required)} required files and scanned "
        f"{len(lesson_files)} Lessons Learned files; {len(selected_lessons)} supplied "
        f"relevant sections. Targets: {', '.join(str(path) for path in targets)}."
    )
    return {
        "output": summary + "\n\n" + "\n\n".join(blocks),
        "exit_code": 0,
        "preflight": {
            "required_files": loaded,
            "lesson_files_scanned": len(lesson_files),
            "relevant_lesson_files": selected_lessons,
            "target_paths": [str(path) for path in targets],
        },
    }
