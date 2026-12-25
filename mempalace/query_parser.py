"""
query_parser.py — Parser for Palace Query Language (PQL) and Command DSL.

Converts concise single-line/multi-line DSL queries and structured JSON payloads
into normalized action dictionaries for palace_query, palace_exec, and palace_coordinate.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Tuple


class QueryParseError(ValueError):
    """Raised when a PQL DSL string cannot be parsed."""


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}([T ].*)?$")


class Token(str):
    """DSL token that remembers its span in the stripped source."""

    def __new__(cls, value: str, start: int, end: int):
        obj = str.__new__(cls, value)
        obj.start = start
        obj.end = end
        return obj


class QuotedToken(Token):
    """A DSL token that was written in quotes; never treated as a keyword flag.

    The string value keeps historical escape expansion for filter values.
    ``literal`` unescapes only quotes and backslashes, which is the form
    stored as document text.
    """

    def __new__(cls, interpreted: str, literal: str, start: int, end: int):
        obj = str.__new__(cls, interpreted)
        obj.start = start
        obj.end = end
        obj.literal = literal
        return obj


_BARE_FLAGS = frozenset({"APPLY", "COMMIT", "PREVIEW", "DRY_RUN"})
_SEARCH_KEYWORDS = frozenset(
    {
        "IN",
        "LIMIT",
        "SINCE",
        "BEFORE",
        "MAX_DIST",
        "MAX_DISTANCE",
        "STRATEGY",
        "SOURCE",
        "CONTEXT",
    }
)
_EVENT_LIST_ORDER_FLAGS = frozenset(
    {
        "DESC",
        "ASC",
        "LATEST",
        "RECENT",
        "TAIL",
        "HEAD",
        "OLDEST",
        "FROM_START",
    }
)
_PQL_KEYS = frozenset(
    {
        "STREAM",
        "ROOM",
        "TOPIC",
        "TYPE",
        "STATUS",
        "FROM",
        "TO",
        "LIMIT",
        "SINCE",
        "BEFORE",
        "CORRELATION",
        "ORDER",
        "PROJECT",
        "GOAL",
        "BRANCH",
        "BASE",
        "DONE",
        "CONTENT",
        "KIND",
        "TIMEOUT",
        "AGENT",
        "TO_AGENT",
        "FROM_AGENT",
        "CORRELATION_ID",
        "SINCE_EVENT_ID",
        "BEFORE_EVENT_ID",
        "BASE_COMMIT",
        "TIMEOUT_MS",
        "CREATED_BY",
        "EVENT_ID",
        "ARTIFACT_ID",
        "ID",
        "BY",
        "DIFF",
        "EVENT_TYPE",
        "SINCE_ID",
        "BEFORE_ID",
        "SINCE_CREATED_AT",
        "BEFORE_CREATED_AT",
        "WING",
        "TITLE",
        "DRAWER",
        "CLOSET",
        "DRAWER_ID",
        "DOCUMENT",
        "TEXT",
        "SUBJECT",
        "PREDICATE",
        "OBJECT",
        "OLD_OBJECT",
        "NEW_OBJECT",
        "ENDED",
        "AT",
        "DATE",
        "VALID_FROM",
        "VALID_TO",
        "QUERY",
        "DEPTH",
    }
)
# Free-text fields that are stored or matched against stored text. Filter
# values (limit, flags, dates) still go through ``_parse_val``.
_OPAQUE_TEXT_KEYS = frozenset({"content", "document", "text", "entry", "diff"})
_KG_ADD_FLAGS = frozenset({"FROM", "TO", "VALID_FROM", "VALID_TO", "CLOSET", "DRAWER"})
_KG_INVALIDATE_FLAGS = frozenset({"ENDED", "AT", "DATE"})
_KG_SUPERSEDE_FLAGS = frozenset({"AT", "DATE"})


def tokenize_dsl(text: str) -> List[str]:
    """Tokenize a DSL string into logical tokens, preserving quoted blocks."""
    tokens: List[str] = []
    text = text.strip()
    if not text:
        return []

    # If the text is wrapped in JSON format {...}, treat it as JSON directly
    if text.startswith("{") and text.endswith("}"):
        return [text]

    pos = 0
    length = len(text)
    while pos < length:
        # Skip leading whitespace
        while pos < length and text[pos].isspace():
            pos += 1
        if pos >= length:
            break

        # Check for quoted string
        if text[pos] in ('"', "'"):
            quote_char = text[pos]
            start_pos = pos
            pos += 1
            escaped = False
            interpreted: list[str] = []
            literal: list[str] = []
            while pos < length:
                ch = text[pos]
                if escaped:
                    if ch in ('"', "'", "\\"):
                        interpreted.append(ch)
                        literal.append(ch)
                    elif ch == "n":
                        interpreted.append("\n")
                        literal.append("\\n")
                    elif ch == "t":
                        interpreted.append("\t")
                        literal.append("\\t")
                    elif ch == "r":
                        interpreted.append("\r")
                        literal.append("\\r")
                    else:
                        interpreted.append("\\" + ch)
                        literal.append("\\" + ch)
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == quote_char:
                    pos += 1
                    break
                else:
                    interpreted.append(ch)
                    literal.append(ch)
                pos += 1
            tokens.append(QuotedToken("".join(interpreted), "".join(literal), start_pos, pos))
            continue

        # Check for arrow symbols -> or =>
        if text[pos : pos + 2] in ("->", "=>"):
            tokens.append(Token(text[pos : pos + 2], pos, pos + 2))
            pos += 2
            continue

        # Check for standalone colon or colon followed by space
        if text[pos] == ":" and (pos + 1 >= length or text[pos + 1].isspace()):
            tokens.append(Token(":", pos, pos + 1))
            pos += 1
            continue

        # Read unquoted word up to whitespace, quote, arrow, or colon-followed-by-space
        start_pos = pos
        while pos < length and not text[pos].isspace() and text[pos] not in ('"', "'"):
            if text[pos : pos + 2] in ("->", "=>"):
                break
            if text[pos] == ":" and (pos + 1 >= length or text[pos + 1].isspace()):
                break
            pos += 1
        word = text[start_pos:pos]
        if word:
            tokens.append(Token(word, start_pos, pos))

    return tokens


def _parse_key_value_tokens(
    tokens: List[str], bare_flags: frozenset | None = None
) -> Dict[str, Any]:
    """
    Parse tokens that contain key:value pairs, key:"quoted" pairs, or KEY value pairs.
    Handles forms like:
      - `stream:project/app`
      - `goal:"fix bug"` (tokenized as `goal:`, `fix bug`)
      - `stream : project/app`
      - `STREAM project/app`
    """
    active_bare_flags = _BARE_FLAGS if bare_flags is None else (_BARE_FLAGS | bare_flags)
    result: Dict[str, Any] = {}
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if not tok or tok == ":":
            i += 1
            continue

        # Case 1: tok ends with ":" (e.g. `goal:`, next token is `"fix bug"`)
        if tok.endswith(":") and len(tok) > 1 and i + 1 < n:
            k = tok[:-1].lower().strip()
            v = tokens[i + 1]
            if k:
                result[k] = _coerce_field(k, v)
            i += 2
            continue

        # Case 2: tok is "key:value" (quoted tokens stay verbatim content)
        if (
            ":" in tok
            and not tok.startswith("http://")
            and not tok.startswith("https://")
            and not isinstance(tok, QuotedToken)
        ):
            k, v = tok.split(":", 1)
            k = k.lower().strip()
            if k:
                result[k] = _coerce_field(k, v)
            i += 1
            continue

        # Case 3: tok is "key", next is ":", next is "value"
        if i + 2 < n and tokens[i + 1] == ":":
            k = tok.lower().strip()
            v = tokens[i + 2]
            if k:
                result[k] = _coerce_field(k, v)
            i += 3
            continue

        # Case 4: tok is key keyword, next is value (including uppercase values
        # like CONTENT NASA). Bare flags never consume the following token.
        if (
            i + 1 < n
            and tok.isupper()
            and tok.upper() not in active_bare_flags
            and tokens[i + 1] != ":"
        ):
            nxt = tokens[i + 1]
            if (
                isinstance(nxt, QuotedToken)
                or tok.upper() in _PQL_KEYS
                or nxt.upper() not in active_bare_flags
            ):
                k = tok.lower().strip()
                if k:
                    result[k] = _coerce_field(k, nxt)
                i += 2
                continue

        # Standalone flag (e.g. APPLY, COMMIT, PREVIEW, DRY_RUN)
        if tok.isupper() and tok not in ("->", "=>", ":") and not isinstance(tok, QuotedToken):
            result[tok.lower()] = True
            i += 1
            continue

        i += 1

    return result


def _parse_val(val: str) -> Any:
    """Parse string representation of boolean, integer, float, or JSON into native type."""
    if isinstance(val, QuotedToken):
        return str(val)
    v_lower = val.lower()
    if v_lower == "true":
        return True
    if v_lower == "false":
        return False
    if v_lower == "null" or v_lower == "none":
        return None
    try:
        if "." in val:
            return float(val)
        return int(val)
    except ValueError:
        pass

    if (val.startswith("{") and val.endswith("}")) or (val.startswith("[") and val.endswith("]")):
        try:
            return json.loads(val)
        except Exception:
            pass

    return val


def _stored_text(val: Any) -> str:
    """Document text with quotes removed and only quote/backslash escapes applied."""
    if isinstance(val, QuotedToken):
        return val.literal
    if val is None:
        return ""
    return str(val)


def _coerce_field(key: str, val: Any) -> Any:
    """Coerce filter values. Stored text fields stay strings."""
    if key in _OPAQUE_TEXT_KEYS:
        return _stored_text(val)
    return _parse_val(val)


def _put_key_value(params: dict, tok: str) -> None:
    k, v = tok.split(":", 1)
    params[k.lower()] = _coerce_field(k.lower(), v)


def _verbatim_span(source: str, tokens: list) -> str:
    """Join content tokens, keeping the whitespace written between adjacent ones.

    Tokens separated by anything else (a keyword such as ``IN w/r``) join with
    one space, so keywords never end up in the stored text.
    """
    if not tokens:
        return ""
    parts = [_stored_text(tokens[0])]
    for prev, tok in zip(tokens, tokens[1:]):
        gap = (
            source[prev.end : tok.start]
            if isinstance(prev, Token) and isinstance(tok, Token)
            else " "
        )
        parts.append(gap if not gap.strip() else " ")
        parts.append(_stored_text(tok))
    return "".join(parts)


def _is_known_flag_token(tok: str, flag_keys: frozenset) -> bool:
    """True when tok starts option flags, not when it merely contains a colon."""
    if isinstance(tok, QuotedToken):
        return False
    if tok.upper() in flag_keys:
        return True
    if ":" not in tok or tok.startswith("http://") or tok.startswith("https://"):
        return False
    return tok.split(":", 1)[0].upper() in flag_keys


def _split_object_and_flags(tokens: List[str], flag_keys: frozenset) -> Tuple[List[str], List[str]]:
    obj_tokens: List[str] = []
    flag_tokens: List[str] = []
    in_flags = False
    for tok in tokens:
        if not in_flags and _is_known_flag_token(tok, flag_keys):
            in_flags = True
        if in_flags:
            flag_tokens.append(tok)
        else:
            obj_tokens.append(tok)
    return obj_tokens, flag_tokens


# ==============================================================================
# 1. PALACE QUERY PARSER
# ==============================================================================


def _search_keyword(tok: str) -> str | None:
    """Return the PQL keyword a token spells, or ``None`` when it is search text.

    The default SEARCH/FIND clause receives natural language, so a keyword is the
    written upper-case, unquoted spelling of a word in :data:`_SEARCH_KEYWORDS`.
    Matching case-insensitively instead turned ordinary English words such as
    ``in``, ``limit`` or ``source`` into filters: the word and the token after it
    both left the search text, and a value like ``wing="the"`` narrowed the recall
    to a wing that does not exist.
    """
    if isinstance(tok, QuotedToken) or not tok.isupper():
        return None
    return tok if tok in _SEARCH_KEYWORDS else None


def parse_query_input(input_data: Any) -> Tuple[str, Dict[str, Any]]:  # noqa: C901
    """
    Parse input to `palace_query`.

    Returns:
        (target_operation, parsed_parameters_dict)
    """
    # 1. Structured JSON / Dict input
    if isinstance(input_data, dict):
        params = dict(input_data)
        selector = str(params.get("target") or params.get("action")).lower()
        command_keys = ("command", "input", "dsl", "pql")
        # In a structured search, query is text even if it starts with a PQL keyword.
        if selector not in ("search", "find"):
            command_keys = ("query", *command_keys)
        for k in command_keys:
            if k in params and isinstance(params[k], str):
                v_strip = params[k].strip()
                first_w = v_strip.split(None, 1)[0].upper() if v_strip else ""
                if first_w in (
                    "FIND",
                    "SEARCH",
                    "TAXONOMY",
                    "WINGS",
                    "ROOMS",
                    "DRAWER",
                    "DRAWERS",
                    "CHECK",
                    "AAAK",
                    "KG",
                    "TRAVERSE",
                    "TUNNELS",
                    "TUNNEL",
                    "FOLLOW",
                    "HALLWAYS",
                    "HALLWAY",
                    "GRAPH",
                    "DIARY",
                    "STATUS",
                    "FILED",
                    "SETTINGS",
                ):
                    op, parsed_p = parse_query_input(v_strip)
                    for pk, pv in params.items():
                        if pk not in (k, "target", "action") and pk not in parsed_p:
                            parsed_p[pk] = pv
                    return op, parsed_p

        target = params.pop("target", None) or params.pop("action", None)
        if not target:
            if "query" in params or "content" in params or "text" in params:
                target = "search"
            elif "drawer_id" in params:
                target = "drawer"
            elif "entity" in params:
                target = "kg_query"
            elif "status" in params:
                target = "status"
            elif "taxonomy" in params:
                target = "taxonomy"
            elif "wings" in params:
                target = "wings"
            elif "rooms" in params:
                target = "rooms"
            elif "tunnels" in params:
                target = "list_tunnels"
            else:
                target = "search"

        t_lower = str(target).lower()
        if t_lower in ("search", "find"):
            target = "search"
            if "query" not in params:
                if "content" in params:
                    params["query"] = params.pop("content")
                elif "text" in params:
                    params["query"] = params.pop("text")
        elif t_lower in ("list_tunnels", "tunnels"):
            target = "list_tunnels"
        elif t_lower == "find_tunnels":
            target = "find_tunnels"
        elif t_lower in ("list_drawers", "drawers"):
            target = "drawers"
        elif t_lower in ("list_hallways", "hallways"):
            target = "list_hallways"
        elif t_lower in ("list_wings", "wings"):
            target = "wings"
        elif t_lower in ("list_rooms", "rooms"):
            target = "rooms"
        elif t_lower in ("taxonomy", "get_taxonomy"):
            target = "taxonomy"
        elif t_lower in ("kg_stats", "kg_statistics"):
            target = "kg_stats"
        elif t_lower in ("graph_stats", "stats"):
            target = "graph_stats"
        else:
            target = t_lower

        return target, params

    # If it's a JSON string
    if isinstance(input_data, str) and input_data.strip().startswith("{"):
        try:
            d = json.loads(input_data)
            if isinstance(d, dict):
                return parse_query_input(d)
        except Exception:
            pass

    if not isinstance(input_data, str):
        raise QueryParseError(
            f"Expected string or dict query input, got {type(input_data).__name__}"
        )

    raw_text = input_data.strip()
    if not raw_text:
        return "status", {}

    tokens = tokenize_dsl(raw_text)
    if not tokens:
        return "status", {}

    first_tok = tokens[0].upper()

    # --- System / Status ---
    if first_tok in ("STATUS", "INFO"):
        return "status", {}
    if first_tok in ("FILED", "MEMORIES_FILED", "MEMORIES_FILED_AWAY"):
        return "filed", {}
    if first_tok in ("SETTINGS", "HOOK_SETTINGS"):
        return "settings", {}
    if first_tok in ("AAAK", "AAAK_SPEC", "SPEC"):
        return "aaak_spec", {}

    # --- Taxonomy & Structure ---
    if first_tok == "TAXONOMY":
        wing = None
        if len(tokens) > 2 and tokens[1].upper() == "IN":
            wing = tokens[2]
        elif len(tokens) > 1 and not tokens[1].upper().startswith("IN"):
            wing = tokens[1]
        return "taxonomy", {"wing": wing} if wing else {}

    if first_tok == "WINGS":
        return "wings", {}

    if first_tok == "ROOMS":
        wing = None
        if len(tokens) > 2 and tokens[1].upper() == "IN":
            wing = tokens[2]
        elif len(tokens) > 1:
            wing = tokens[1]
        return "rooms", {"wing": wing} if wing else {}

    if first_tok == "DRAWER":
        if len(tokens) < 2:
            raise QueryParseError("DRAWER requires a drawer_id (e.g. 'DRAWER drw_123')")
        return "drawer", {"drawer_id": tokens[1]}

    if first_tok == "DRAWERS":
        # Parse DRAWERS [IN wing/room] [LIMIT n] [OFFSET n] [SINCE date] [BEFORE date]
        params: Dict[str, Any] = {}
        i = 1
        n = len(tokens)
        while i < n:
            tok = tokens[i].upper()
            if tok == "IN" and i + 1 < n:
                loc = tokens[i + 1]
                if "/" in loc:
                    w, r = loc.split("/", 1)
                    params["wing"] = w
                    params["room"] = r
                else:
                    params["wing"] = loc
                i += 2
            elif tok == "LIMIT" and i + 1 < n:
                params["limit"] = int(tokens[i + 1])
                i += 2
            elif tok == "OFFSET" and i + 1 < n:
                params["offset"] = int(tokens[i + 1])
                i += 2
            elif tok == "SINCE" and i + 1 < n:
                params["since"] = tokens[i + 1]
                i += 2
            elif tok == "BEFORE" and i + 1 < n:
                params["before"] = tokens[i + 1]
                i += 2
            elif ":" in tokens[i]:
                _put_key_value(params, tokens[i])
                i += 1
            else:
                i += 1
        return "drawers", params

    if first_tok in ("CHECK_DUP", "CHECK_DUPLICATE") or (
        first_tok == "CHECK" and len(tokens) > 1 and tokens[1].upper() in ("DUP", "DUPLICATE")
    ):
        start_idx = 2 if first_tok == "CHECK" else 1
        if len(tokens) <= start_idx:
            raise QueryParseError("CHECK DUP requires content string")
        content = _stored_text(tokens[start_idx])
        threshold = 0.9
        if len(tokens) > start_idx + 2 and tokens[start_idx + 1].upper() == "THRESHOLD":
            threshold = float(tokens[start_idx + 2])
        return "check_duplicate", {"content": content, "threshold": threshold}

    # --- Knowledge Graph ---
    if first_tok == "KG":
        if len(tokens) > 1 and tokens[1].upper() == "STATS":
            return "kg_stats", {}
        if len(tokens) > 1 and tokens[1].upper() == "TIMELINE":
            entity = " ".join(tokens[2:]) if len(tokens) > 2 else None
            return "kg_timeline", {"entity": entity} if entity else {}

        # KG <entity> [AS OF <date>] [DIRECTION <dir>]
        if len(tokens) < 2:
            raise QueryParseError("KG query requires an entity name (e.g. 'KG Max')")
        entity_tokens = []
        i = 1
        n = len(tokens)
        while i < n:
            tok_u = tokens[i].upper()
            if tok_u == "AS" and i + 1 < n and tokens[i + 1].upper() == "OF":
                break
            if tok_u in ("AS_OF", "DIRECTION"):
                break
            entity_tokens.append(tokens[i])
            i += 1
        if not entity_tokens:
            raise QueryParseError("KG query requires an entity name (e.g. 'KG Max')")
        params = {"entity": " ".join(entity_tokens)}
        while i < n:
            tok = tokens[i].upper()
            if tok == "AS" and i + 2 < n and tokens[i + 1].upper() == "OF":
                params["as_of"] = tokens[i + 2]
                i += 3
            elif tok == "AS_OF" and i + 1 < n:
                params["as_of"] = tokens[i + 1]
                i += 2
            elif tok == "DIRECTION" and i + 1 < n:
                params["direction"] = tokens[i + 1].lower()
                i += 2
            elif ":" in tokens[i]:
                _put_key_value(params, tokens[i])
                i += 1
            else:
                i += 1
        return "kg_query", params

    # --- Graph Navigation & Hallways ---
    if first_tok == "TRAVERSE":
        if len(tokens) < 2:
            raise QueryParseError("TRAVERSE requires start_room (e.g. 'TRAVERSE auth-setup')")
        room = tokens[1]
        hops = 2
        if len(tokens) > 3 and tokens[2].upper() == "HOPS":
            hops = int(tokens[3])
        return "traverse", {"start_room": room, "max_hops": hops}

    if first_tok == "TUNNELS":
        # TUNNELS [BETWEEN wing_a AND wing_b] or [IN wing]
        params = {}
        i = 1
        n = len(tokens)
        while i < n:
            tok = tokens[i].upper()
            if tok == "BETWEEN" and i + 3 < n and tokens[i + 2].upper() == "AND":
                params["wing_a"] = tokens[i + 1]
                params["wing_b"] = tokens[i + 3]
                i += 4
            elif tok == "IN" and i + 1 < n:
                params["wing"] = tokens[i + 1]
                i += 2
            elif ":" in tokens[i]:
                _put_key_value(params, tokens[i])
                i += 1
            else:
                params["wing"] = tokens[i]
                i += 1
        if "wing_a" in params and "wing_b" in params:
            return "find_tunnels", params
        return "list_tunnels", params

    if first_tok == "FOLLOW":
        if len(tokens) < 2:
            raise QueryParseError("FOLLOW requires wing/room or wing room")
        loc = tokens[1]
        if "/" in loc:
            w, r = loc.split("/", 1)
            return "follow_tunnels", {"wing": w, "room": r}
        if len(tokens) >= 3:
            return "follow_tunnels", {"wing": tokens[1], "room": tokens[2]}
        raise QueryParseError("FOLLOW requires wing and room")

    if first_tok == "HALLWAYS":
        wing = None
        if len(tokens) > 2 and tokens[1].upper() == "IN":
            wing = tokens[2]
        elif len(tokens) > 1:
            wing = tokens[1]
        return "list_hallways", {"wing": wing} if wing else {}

    if first_tok == "GRAPH" and len(tokens) > 1 and tokens[1].upper() == "STATS":
        return "graph_stats", {}

    # --- Agent Diary ---
    if first_tok == "DIARY":
        if len(tokens) < 2:
            raise QueryParseError("DIARY requires agent_name (e.g. 'DIARY antigravity')")
        agent_name = tokens[1]
        params = {"agent_name": agent_name}
        i = 2
        n = len(tokens)
        while i < n:
            tok = tokens[i].upper()
            if tok in ("LAST", "LIMIT") and i + 1 < n:
                params["last_n"] = int(tokens[i + 1])
                i += 2
            elif tok == "IN" and i + 1 < n:
                params["wing"] = tokens[i + 1]
                i += 2
            elif ":" in tokens[i]:
                _put_key_value(params, tokens[i])
                i += 1
            else:
                i += 1
        return "diary_read", params

    # --- Default: SEARCH / FIND ---
    query_str = ""
    start_i = 0
    if first_tok in ("FIND", "SEARCH"):
        start_i = 1

    search_tokens = []
    params: Dict[str, Any] = {}
    i = start_i
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        keyword = _search_keyword(tok)
        if keyword == "IN" and i + 1 < n:
            loc = tokens[i + 1]
            if "/" in loc:
                w, r = loc.split("/", 1)
                params["wing"] = w
                params["room"] = r
            else:
                params["wing"] = loc
            i += 2
        elif keyword == "LIMIT" and i + 1 < n:
            params["limit"] = int(tokens[i + 1])
            i += 2
        elif keyword == "SINCE" and i + 1 < n:
            params["since"] = tokens[i + 1]
            i += 2
        elif keyword == "BEFORE" and i + 1 < n:
            params["before"] = tokens[i + 1]
            i += 2
        elif keyword in ("MAX_DIST", "MAX_DISTANCE") and i + 1 < n:
            params["max_distance"] = float(tokens[i + 1])
            i += 2
        elif keyword == "STRATEGY" and i + 1 < n:
            params["candidate_strategy"] = tokens[i + 1].lower()
            i += 2
        elif keyword == "SOURCE" and i + 1 < n:
            params["source_file"] = tokens[i + 1]
            i += 2
        elif keyword == "CONTEXT" and i + 1 < n:
            params["context"] = tokens[i + 1]
            i += 2
        elif ":" in tok and not tok.startswith("http") and not isinstance(tok, QuotedToken):
            _put_key_value(params, tok)
            i += 1
        else:
            search_tokens.append(tok)
            i += 1

    query_str = " ".join(search_tokens).strip()
    if not query_str and "query" in params:
        query_str = str(params.pop("query"))

    params["query"] = query_str
    return "search", params


# ==============================================================================
# 2. PALACE EXEC PARSER
# ==============================================================================


def parse_exec_input(input_data: Any) -> Tuple[str, Dict[str, Any]]:  # noqa: C901
    """
    Parse input to `palace_exec`.

    Returns:
        (action_operation, parsed_parameters_dict)
    """
    # 1. Structured JSON / Dict input
    if isinstance(input_data, dict):
        params = dict(input_data)
        # Check if there is an embedded command/dsl string in command, input, dsl, pql
        for k in ("command", "input", "dsl", "pql"):
            if k in params and isinstance(params[k], str):
                v_strip = params[k].strip()
                first_w = v_strip.split(None, 1)[0].upper() if v_strip else ""
                if first_w in (
                    "ADD",
                    "UPDATE",
                    "DELETE",
                    "CREATE",
                    "TUNNEL",
                    "HALLWAY",
                    "KG",
                    "DIARY",
                    "MINE",
                    "SYNC",
                    "CHECKPOINT",
                    "RECONNECT",
                    "SETTINGS",
                ):
                    op, parsed_p = parse_exec_input(v_strip)
                    for pk, pv in params.items():
                        if pk not in (k, "action", "target") and pk not in parsed_p:
                            parsed_p[pk] = pv
                    return op, parsed_p

        action = params.pop("action", None) or params.pop("target", None)
        if not action:
            if "drawer_id" in params and (
                "content" in params
                or "document" in params
                or "text" in params
                or "wing" in params
                or "room" in params
            ):
                action = "update_drawer"
            elif "agent_name" in params and ("entry" in params or "content" in params):
                action = "diary_write"
            elif "content" in params or "document" in params:
                action = "add_drawer"
            elif "drawer_id" in params:
                action = "delete_drawer"
            elif (
                "subject" in params
                and "predicate" in params
                and ("old_object" in params or "new_object" in params)
            ):
                action = "kg_supersede"
            elif (
                "subject" in params
                and "predicate" in params
                and ("object" in params or "obj" in params)
            ):
                action = "kg_add"
            elif "source_wing" in params and "target_wing" in params:
                action = "create_tunnel"
            elif ("agent" in params or "agent_name" in params) and (
                "entry" in params or "content" in params
            ):
                action = "diary_write"
            elif "items" in params:
                action = "checkpoint"
            else:
                action = "add_drawer"

        action = action.lower()
        if action in ("add", "add_drawer", "create_drawer"):
            action = "add_drawer"
            if "content" not in params:
                if "document" in params:
                    params["content"] = params.pop("document")
                elif "text" in params:
                    params["content"] = params.pop("text")
        elif action in ("kg_add", "add_fact", "add_triple"):
            action = "kg_add"
            if "object" not in params and "obj" in params:
                params["object"] = params.pop("obj")
        elif action in ("kg_invalidate", "invalidate"):
            action = "kg_invalidate"
            if "ended" not in params and "valid_to" in params:
                params["ended"] = params.pop("valid_to")
        elif action in ("kg_supersede", "supersede"):
            action = "kg_supersede"
            if "old_object" not in params and "old" in params:
                params["old_object"] = params.pop("old")
            if "new_object" not in params and "new" in params:
                params["new_object"] = params.pop("new")
        elif action in ("diary_write", "diary"):
            action = "diary_write"
            if "agent_name" not in params and "agent" in params:
                params["agent_name"] = params.pop("agent")
            if "diary" in params and isinstance(params["diary"], dict):
                d = params.pop("diary")
                params["entry"] = d.get("content") or d.get("entry") or d.get("text") or ""
                if "topic" in d:
                    params["topic"] = d["topic"]
                if "wing" in d:
                    params["wing"] = d["wing"]
                if "agent" in d and "agent_name" not in params:
                    params["agent_name"] = d["agent"]
                elif "agent_name" in d and "agent_name" not in params:
                    params["agent_name"] = d["agent_name"]
            elif "entry" not in params and "content" in params:
                params["entry"] = params.pop("content")
        return action, params

    if isinstance(input_data, str) and input_data.strip().startswith("{"):
        try:
            d = json.loads(input_data)
            if isinstance(d, dict):
                return parse_exec_input(d)
        except Exception:
            pass

    if not isinstance(input_data, str):
        raise QueryParseError(
            f"Expected string or dict exec input, got {type(input_data).__name__}"
        )

    raw_text = input_data.strip()
    if not raw_text:
        raise QueryParseError("Empty exec command")

    tokens = tokenize_dsl(raw_text)
    if not tokens:
        raise QueryParseError("Empty exec command")

    first_tok = tokens[0].upper()

    # --- System / Maintenance ---
    if first_tok == "RECONNECT":
        return "reconnect", {}

    if first_tok == "SETTINGS":
        kv = _parse_key_value_tokens(tokens[1:])
        return "hook_settings", kv

    # --- Checkpoint ---
    if first_tok == "CHECKPOINT":
        payload_str = raw_text[len("CHECKPOINT") :].strip()
        if payload_str.startswith("{"):
            try:
                d = json.loads(payload_str)
                return "checkpoint", d
            except Exception as e:
                raise QueryParseError(f"Invalid JSON in CHECKPOINT: {e}") from e
        raise QueryParseError("CHECKPOINT requires JSON payload {items: [...], diary?: {...}}")

    # --- Mining & Sync ---
    if first_tok == "MINE":
        if len(tokens) < 2:
            raise QueryParseError("MINE requires a source path (e.g. 'MINE /path/to/repo')")
        source = tokens[1]
        kv = _parse_key_value_tokens(tokens[2:])
        kv["source"] = source
        return "mine", kv

    if first_tok == "SYNC":
        kv = _parse_key_value_tokens(tokens[1:])
        if "apply" in kv:
            kv["apply"] = bool(kv["apply"])
        return "sync", kv

    # --- Drawer CRUD ---
    if first_tok == "ADD":
        # ADD [IN wing/room] "verbatim content" [SOURCE file] [ADDED_BY agent]
        params: Dict[str, Any] = {}
        content_tokens = []
        i = 1
        n = len(tokens)
        while i < n:
            tok = tokens[i]
            tok_upper = tok.upper()
            if tok_upper == "IN" and i + 1 < n:
                loc = tokens[i + 1]
                if "/" in loc:
                    w, r = loc.split("/", 1)
                    params["wing"] = w
                    params["room"] = r
                else:
                    params["wing"] = loc
                i += 2
            elif tok_upper == "SOURCE" and i + 1 < n:
                params["source_file"] = tokens[i + 1]
                i += 2
            elif tok_upper == "ADDED_BY" and i + 1 < n:
                params["added_by"] = tokens[i + 1]
                i += 2
            elif ":" in tok and not isinstance(tok, QuotedToken):
                _put_key_value(params, tok)
                i += 1
            else:
                content_tokens.append(tok)
                i += 1

        if content_tokens and "content" not in params:
            params["content"] = _verbatim_span(raw_text, content_tokens)

        if not params.get("content"):
            raise QueryParseError("ADD requires content to store")
        if not params.get("wing") or not params.get("room"):
            raise QueryParseError(
                "ADD requires wing and room (e.g. 'ADD IN backend/auth \"content\"')"
            )
        return "add_drawer", params

    if first_tok == "UPDATE":
        # UPDATE drawer_id [CONTENT "..."] [WING "..."] [ROOM "..."]
        if len(tokens) < 2:
            raise QueryParseError("UPDATE requires drawer_id")
        drawer_id = tokens[1]
        kv = _parse_key_value_tokens(tokens[2:])
        kv["drawer_id"] = drawer_id
        return "update_drawer", kv

    if first_tok == "DELETE":
        if len(tokens) < 2:
            raise QueryParseError("DELETE requires DRAWER, SOURCE, TUNNEL, or HALLWAY")
        sub_cmd = tokens[1].upper()
        if sub_cmd == "DRAWER":
            if len(tokens) < 3:
                raise QueryParseError("DELETE DRAWER requires drawer_id")
            return "delete_drawer", {"drawer_id": tokens[2]}
        if sub_cmd == "SOURCE":
            if len(tokens) < 3:
                raise QueryParseError("DELETE SOURCE requires source_file path")
            source_file = tokens[2]
            dry_run = True
            if len(tokens) > 3 and tokens[3].upper() in ("COMMIT", "APPLY"):
                dry_run = False
            return "delete_by_source", {"source_file": source_file, "dry_run": dry_run}
        if sub_cmd == "TUNNEL":
            if len(tokens) < 3:
                raise QueryParseError("DELETE TUNNEL requires tunnel_id")
            return "delete_tunnel", {"tunnel_id": tokens[2]}
        if sub_cmd == "HALLWAY":
            if len(tokens) < 3:
                raise QueryParseError("DELETE HALLWAY requires hallway_id")
            return "delete_hallway", {"hallway_id": tokens[2]}
        # Fallback: if token 1 is a drawer ID
        return "delete_drawer", {"drawer_id": tokens[1]}

    # --- Knowledge Graph Lifecycle ---
    if first_tok == "KG":
        if len(tokens) < 2:
            raise QueryParseError("KG requires ADD, INVALIDATE, or SUPERSEDE")
        kg_op = tokens[1].upper()

        if kg_op == "ADD":
            # KG ADD subject -> predicate -> object [FROM date] [TO date] [CLOSET id] [DRAWER id]
            remaining = tokens[2:]
            arrows = [idx for idx, t in enumerate(remaining) if t == "->"]
            if len(arrows) >= 2:
                subject = " ".join(remaining[: arrows[0]])
                predicate = " ".join(remaining[arrows[0] + 1 : arrows[1]])
                obj_and_flags = remaining[arrows[1] + 1 :]
            elif len(remaining) >= 3:
                subject = remaining[0]
                predicate = remaining[1]
                obj_and_flags = remaining[2:]
            else:
                raise QueryParseError(
                    "KG ADD requires 'subject -> predicate -> object' or 'subject predicate object'"
                )

            obj_tokens, flag_tokens = _split_object_and_flags(obj_and_flags, _KG_ADD_FLAGS)
            obj = " ".join(obj_tokens)
            kv = _parse_key_value_tokens(flag_tokens)
            params = {"subject": subject, "predicate": predicate, "object": obj}
            if "from" in kv:
                params["valid_from"] = kv["from"]
            if "valid_from" in kv:
                params["valid_from"] = kv["valid_from"]
            if "to" in kv:
                params["valid_to"] = kv["to"]
            if "valid_to" in kv:
                params["valid_to"] = kv["valid_to"]
            if "closet" in kv:
                params["source_closet"] = kv["closet"]
            if "drawer" in kv:
                params["source_drawer_id"] = kv["drawer"]
            return "kg_add", params

        if kg_op in ("INVALIDATE", "DELETE"):
            # KG INVALIDATE subject -> predicate -> object [ENDED date]
            remaining = tokens[2:]
            arrows = [idx for idx, t in enumerate(remaining) if t == "->"]
            if len(arrows) >= 2:
                subject = " ".join(remaining[: arrows[0]])
                predicate = " ".join(remaining[arrows[0] + 1 : arrows[1]])
                obj_and_flags = remaining[arrows[1] + 1 :]
            elif len(remaining) >= 3:
                subject = remaining[0]
                predicate = remaining[1]
                obj_and_flags = remaining[2:]
            else:
                raise QueryParseError(
                    "KG INVALIDATE requires 'subject -> predicate -> object' or 'subject predicate object'"
                )

            obj_tokens, flag_tokens = _split_object_and_flags(obj_and_flags, _KG_INVALIDATE_FLAGS)
            obj = " ".join(obj_tokens)
            kv = _parse_key_value_tokens(flag_tokens)
            params = {"subject": subject, "predicate": predicate, "object": obj}
            for flag in ("ended", "at", "date"):
                if flag in kv:
                    params["ended"] = kv[flag]
                    break
            return "kg_invalidate", params

        if kg_op == "SUPERSEDE":
            # KG SUPERSEDE subject -> predicate: old_val => new_val [AT date]
            remaining = tokens[2:]
            params = _parse_kg_supersede_tokens(remaining)
            return "kg_supersede", params

    # --- Graph & Tunnels ---
    if first_tok in ("TUNNEL", "CREATE") and len(tokens) > 1:
        if first_tok == "CREATE" and tokens[1].upper() == "TUNNEL":
            remaining = tokens[2:]
            sub = "CREATE"
        elif first_tok == "TUNNEL" and tokens[1].upper() in ("CREATE", "DELETE"):
            sub = tokens[1].upper()
            remaining = tokens[2:]
        else:
            sub = None
            remaining = []

        if sub == "CREATE":
            # Supports both 'src -> tgt' and 'FROM src TO tgt'
            sw, sr, tw, tr = None, None, None, None
            label = None
            if "->" in remaining:
                arrow_idx = remaining.index("->")
                src = remaining[arrow_idx - 1]
                tgt = remaining[arrow_idx + 1]
                if "/" in src and "/" in tgt:
                    sw, sr = src.split("/", 1)
                    tw, tr = tgt.split("/", 1)
                kv = _parse_key_value_tokens(remaining[arrow_idx + 2 :])
                if "label" in kv:
                    label = kv["label"]
            else:
                kv = _parse_key_value_tokens(remaining)
                if "from" in kv and "to" in kv:
                    src = kv["from"]
                    tgt = kv["to"]
                    if "/" in src and "/" in tgt:
                        sw, sr = src.split("/", 1)
                        tw, tr = tgt.split("/", 1)
                if "label" in kv:
                    label = kv["label"]

            if not sw or not sr or not tw or not tr:
                # Check positional tokens without -> or from/to: CREATE TUNNEL src dst [label]
                if len(remaining) >= 2 and "/" in remaining[0] and "/" in remaining[1]:
                    sw, sr = remaining[0].split("/", 1)
                    tw, tr = remaining[1].split("/", 1)
                    if len(remaining) > 2:
                        label = " ".join(remaining[2:]).strip("'\"")

            if not sw or not sr or not tw or not tr:
                raise QueryParseError(
                    "TUNNEL CREATE requires 'src_wing/src_room -> tgt_wing/tgt_room' or 'FROM src_wing/src_room TO tgt_wing/tgt_room'"
                )

            params = {"source_wing": sw, "source_room": sr, "target_wing": tw, "target_room": tr}
            if label:
                params["label"] = label
            return "create_tunnel", params

        if sub == "DELETE":
            if len(remaining) < 1:
                raise QueryParseError("TUNNEL DELETE requires tunnel_id")
            return "delete_tunnel", {"tunnel_id": remaining[0]}

    if first_tok == "HALLWAY" and len(tokens) > 1 and tokens[1].upper() == "DELETE":
        if len(tokens) < 3:
            raise QueryParseError("HALLWAY DELETE requires hallway_id")
        return "delete_hallway", {"hallway_id": tokens[2]}

    # --- Agent Diary ---
    if first_tok == "DIARY":
        if len(tokens) > 1:
            if tokens[1].upper() in ("WRITE", "ADD"):
                start_arg_idx = 2
            else:
                start_arg_idx = 1

            if start_arg_idx >= len(tokens):
                raise QueryParseError("DIARY requires agent_name")

            agent_tok = tokens[start_arg_idx]
            if agent_tok.upper() == "AGENT" and len(tokens) > start_arg_idx + 1:
                agent_name = tokens[start_arg_idx + 1]
                start_arg_idx = start_arg_idx + 2
            elif ":" in agent_tok and agent_tok.lower().startswith("agent:"):
                agent_name = agent_tok.split(":", 1)[1]
                start_arg_idx = start_arg_idx + 1
            else:
                agent_name = agent_tok
                start_arg_idx = start_arg_idx + 1

            # Strip any surrounding quotes or prefix
            agent_name = agent_name.strip("'\"")

            remaining = tokens[start_arg_idx:]
            topic = None
            wing = None
            entry_tokens = []
            i = 0
            n = len(remaining)
            while i < n:
                tok = remaining[i]
                tok_upper = tok.upper()
                if tok_upper == "TOPIC" and i + 1 < n:
                    topic = remaining[i + 1]
                    i += 2
                elif tok_upper == "WING" and i + 1 < n:
                    wing = remaining[i + 1]
                    i += 2
                elif ":" in tok and not tok.startswith("http") and not isinstance(tok, QuotedToken):
                    k, v = tok.split(":", 1)
                    if k.lower() == "topic":
                        topic = v
                    elif k.lower() == "wing":
                        wing = v
                    else:
                        entry_tokens.append(tok)
                    i += 1
                else:
                    entry_tokens.append(tok)
                    i += 1

            entry = _verbatim_span(raw_text, entry_tokens)
            params = {"agent_name": agent_name, "entry": entry}
            if topic:
                params["topic"] = topic
            if wing:
                params["wing"] = wing
            return "diary_write", params

    raise QueryParseError(f"Unrecognized palace_exec action or command: '{first_tok}'")


def _parse_kg_supersede_tokens(tokens: List[str]) -> Dict[str, Any]:
    """Helper to parse KG SUPERSEDE tokens."""
    if "=>" not in tokens:
        raise QueryParseError("KG SUPERSEDE requires 'old_val => new_val'")

    double_arrow = tokens.index("=>")
    before_arrow = tokens[:double_arrow]
    after_arrow = tokens[double_arrow + 1 :]

    if "->" in before_arrow:
        arrow_idx = before_arrow.index("->")
        subject = " ".join(before_arrow[:arrow_idx])
        pred_and_old = before_arrow[arrow_idx + 1 :]
        if ":" in pred_and_old:
            colon_idx = pred_and_old.index(":")
            predicate = " ".join(pred_and_old[:colon_idx])
            old_val = " ".join(pred_and_old[colon_idx + 1 :])
        elif len(pred_and_old) >= 2:
            predicate = pred_and_old[0]
            old_val = " ".join(pred_and_old[1:])
        else:
            raise QueryParseError("KG SUPERSEDE requires predicate and old_value")
    else:
        if len(before_arrow) < 3:
            raise QueryParseError("KG SUPERSEDE requires subject, predicate, and old_value")
        subject = before_arrow[0]
        predicate = before_arrow[1]
        old_val = " ".join(before_arrow[2:])

    new_val_tokens, flag_tokens = _split_object_and_flags(after_arrow, _KG_SUPERSEDE_FLAGS)
    new_val = " ".join(new_val_tokens)
    kv = _parse_key_value_tokens(flag_tokens)
    params = {
        "subject": subject,
        "predicate": predicate,
        "old_object": old_val,
        "new_object": new_val,
    }
    for flag in ("at", "date"):
        if flag in kv:
            params["at"] = kv[flag]
            break
    return params


# ==============================================================================
# 3. PALACE COORDINATE PARSER
# ==============================================================================


def parse_coordinate_input(input_data: Any, _internal: bool = False) -> Tuple[str, Dict[str, Any]]:  # noqa: C901
    """
    Parse input to `palace_coordinate`.

    Returns:
        (coord_action, parsed_parameters_dict)
    """
    # 1. Structured JSON / Dict input
    if isinstance(input_data, dict):
        params = dict(input_data)
        for k in ("command", "input", "dsl", "pql"):
            if k in params and isinstance(params[k], str):
                v_strip = params[k].strip()
                first_w = v_strip.split(None, 1)[0].upper() if v_strip else ""
                if first_w in (
                    "TASK",
                    "EVENT",
                    "EVENTS",
                    "LOGSTREAM",
                    "INBOX",
                    "ARTIFACT",
                    "PATCH",
                    "PEERS",
                    "MESH",
                ):
                    op, parsed_p = parse_coordinate_input(v_strip, _internal=True)
                    sibling_has_explicit_order = "order" in params
                    is_implicit_order = parsed_p.pop("_implicit_inbox_order", False)

                    for pk, pv in params.items():
                        if pk in (k, "action", "target"):
                            continue
                        if pk == "to":
                            parsed_p["to_agent"] = pv
                        elif pk == "from":
                            # 'from' on list/wait is the writer filter. An explicit
                            # sibling writer wins; elsewhere 'from' is the caller.
                            if op in ("event_list", "event_wait"):
                                if "writer" not in params:
                                    parsed_p["writer"] = pv
                            else:
                                parsed_p["from_agent"] = pv
                        elif pk == "base":
                            parsed_p["base_commit"] = pv
                        elif pk == "id" and op == "event_ack":
                            parsed_p["event_id"] = pv
                        elif pk == "event_type" and op == "event_append":
                            parsed_p["type"] = pv
                        elif pk == "diff" and op == "patch_submit":
                            parsed_p["content"] = pv
                        elif pk == "since_id":
                            parsed_p["since_event_id"] = str(pv)
                        else:
                            parsed_p[pk] = pv

                    # Alias cleanups for merged params
                    if "since" in parsed_p and "since_event_id" not in parsed_p:
                        raw_since = str(parsed_p.pop("since"))
                        if _ISO_DATE_RE.match(raw_since):
                            parsed_p["since_created_at"] = raw_since
                        elif raw_since.startswith("evt_"):
                            parsed_p["since_event_id"] = raw_since

                    has_cursor = bool(parsed_p.get("since_event_id"))
                    if is_implicit_order and not sibling_has_explicit_order:
                        if has_cursor:
                            parsed_p.pop("order", None)
                        elif _internal:
                            parsed_p["_implicit_inbox_order"] = True

                    if "order" in parsed_p and parsed_p["order"] is not None:
                        parsed_p["order"] = str(parsed_p["order"]).lower().strip()
                        if parsed_p["order"] in ("latest", "recent", "tail"):
                            parsed_p["order"] = "desc"
                        elif parsed_p["order"] in ("head", "oldest", "from_start"):
                            parsed_p["order"] = "asc"
                        if op == "event_list" and parsed_p["order"] not in ("asc", "desc"):
                            raise QueryParseError(
                                f"Invalid order '{parsed_p['order']}'; must be 'asc' or 'desc'"
                            )
                    if "preview" in parsed_p:
                        parsed_p["preview"] = bool(parsed_p["preview"])
                    if not _internal:
                        parsed_p.pop("_implicit_inbox_order", None)
                    return op, parsed_p
        action = params.pop("action", None) or params.pop("target", None)
        if not action:
            if "goal" in params or "branch" in params or "base_commit" in params:
                action = "task_create"
            elif "event_type" in params or (
                "stream" in params and "room" in params and "type" in params
            ):
                action = "event_append"
            elif "artifact_id" in params:
                action = "artifact_get"
            elif "kind" in params and "content" in params and "created_by" in params:
                action = "artifact_put"
            elif "diff" in params:
                action = "patch_submit"
            elif "peers" in params or "mesh" in params:
                action = "mesh_peers"
            else:
                action = "event_list"

        is_inbox = False
        action = action.lower()
        if action in ("task", "create_task", "task_create"):
            action = "task_create"
        elif action in ("event", "append_event", "event_append", "emit"):
            action = "event_append"
        elif action in ("events", "list_events", "event_list", "logstream", "inbox", "event_inbox"):
            is_inbox = action in ("inbox", "event_inbox")
            action = "event_list"
        elif action in ("ack", "event_ack"):
            action = "event_ack"

        # Alias cleanups. 'from' on list/wait is the writer filter
        # (from_agent is the caller's identity). Elsewhere it is the caller.
        if action in ("event_list", "event_wait"):
            if "from" in params and "writer" not in params:
                params["writer"] = params.pop("from")
            elif "from" in params:
                params.pop("from")
        elif "from" in params and "from_agent" not in params:
            params["from_agent"] = params.pop("from")
        elif "from" in params:
            params.pop("from")
        if "to" in params and "to_agent" not in params:
            params["to_agent"] = params.pop("to")
        elif "to" in params:
            params.pop("to")
        if "since_id" in params and "since_event_id" not in params:
            params["since_event_id"] = str(params.pop("since_id"))
        elif "since_id" in params:
            params.pop("since_id")
        if "since" in params and "since_event_id" not in params:
            raw_since = str(params.pop("since"))
            if _ISO_DATE_RE.match(raw_since):
                params["since_created_at"] = raw_since
            elif raw_since.startswith("evt_"):
                params["since_event_id"] = raw_since
        if "before_id" in params and "before_event_id" not in params:
            params["before_event_id"] = str(params.pop("before_id"))
        elif "before_id" in params:
            params.pop("before_id")
        if "before" in params and "before_event_id" not in params:
            raw_before = str(params.pop("before"))
            if raw_before.startswith("evt_"):
                params["before_event_id"] = raw_before
        if "correlation" in params and "correlation_id" not in params:
            params["correlation_id"] = str(params.pop("correlation"))

        if is_inbox:
            has_cursor = bool(params.get("since_event_id"))
            if "order" not in params and not has_cursor:
                params["order"] = "desc"
                if _internal:
                    params["_implicit_inbox_order"] = True
            if "preview" not in params:
                params["preview"] = True

        if "order" in params and params["order"] is not None:
            params["order"] = str(params["order"]).lower().strip()
            if params["order"] in ("latest", "recent", "tail"):
                params["order"] = "desc"
            elif params["order"] in ("head", "oldest", "from_start"):
                params["order"] = "asc"
        if "base" in params and "base_commit" not in params:
            params["base_commit"] = params.pop("base")
        elif "base" in params:
            params.pop("base")
        if "id" in params and "event_id" not in params and action == "event_ack":
            params["event_id"] = params.pop("id")
        if action == "event_append" and "type" not in params and "event_type" in params:
            params["type"] = params.pop("event_type")
        elif "event_type" in params:
            params.pop("event_type")
        if action == "patch_submit" and "content" not in params and "diff" in params:
            params["content"] = params.pop("diff")
        elif "diff" in params:
            params.pop("diff")
        if not _internal:
            params.pop("_implicit_inbox_order", None)
        return action, params

    if isinstance(input_data, str) and input_data.strip().startswith("{"):
        try:
            d = json.loads(input_data)
            if isinstance(d, dict):
                return parse_coordinate_input(d, _internal=_internal)
        except Exception:
            pass

    if not isinstance(input_data, str):
        raise QueryParseError(
            f"Expected string or dict coordinate input, got {type(input_data).__name__}"
        )

    raw_text = input_data.strip()
    if not raw_text:
        return "event_list", {}

    tokens = tokenize_dsl(raw_text)
    if not tokens:
        return "event_list", {}

    first_tok = tokens[0].upper()

    # --- Mesh Peers ---
    if first_tok in ("PEERS", "MESH", "MESH_PEERS") or (
        first_tok == "MESH" and len(tokens) > 1 and tokens[1].upper() == "PEERS"
    ):
        return "mesh_peers", {}

    # --- Task Creation ---
    if first_tok == "TASK" and len(tokens) > 1 and tokens[1].upper() in ("CREATE", "REQUEST"):
        kv = _parse_key_value_tokens(tokens[2:])
        if "from" in kv and "from_agent" not in kv:
            kv["from_agent"] = kv.pop("from")
        elif "from" in kv:
            kv.pop("from")
        if "to" in kv and "to_agent" not in kv:
            kv["to_agent"] = kv.pop("to")
        elif "to" in kv:
            kv.pop("to")
        if "base" in kv and "base_commit" not in kv:
            kv["base_commit"] = kv.pop("base")
        elif "base" in kv:
            kv.pop("base")

        for req in ("project", "from_agent", "to_agent", "goal", "branch", "base_commit", "done"):
            if req not in kv:
                raise QueryParseError(f"TASK CREATE missing required field: '{req}'")
        return "task_create", kv

    # --- Event Append ---
    if first_tok == "EVENT" and len(tokens) > 1 and tokens[1].upper() in ("APPEND", "EMIT", "POST"):
        kv = _parse_key_value_tokens(tokens[2:])
        if "from" in kv and "from_agent" not in kv:
            kv["from_agent"] = kv.pop("from")
        elif "from" in kv:
            kv.pop("from")
        if "to" in kv and "to_agent" not in kv:
            kv["to_agent"] = kv.pop("to")
        elif "to" in kv:
            kv.pop("to")
        if "base" in kv and "base_commit" not in kv:
            kv["base_commit"] = kv.pop("base")
        elif "base" in kv:
            kv.pop("base")
        for req in ("type", "stream", "room", "from_agent"):
            if req not in kv:
                raise QueryParseError(f"EVENT APPEND missing required field: '{req}'")
        return "event_append", kv

    # --- Event List / Inbox ---
    is_inbox = first_tok == "INBOX" or (
        first_tok == "EVENT" and len(tokens) > 1 and tokens[1].upper() == "INBOX"
    )
    if (
        is_inbox
        or first_tok in ("LOGSTREAM", "EVENTS")
        or (first_tok == "EVENT" and len(tokens) > 1 and tokens[1].upper() in ("LIST", "FIND"))
    ):
        start_idx = 1 if first_tok in ("INBOX", "LOGSTREAM", "EVENTS") else 2
        kv = _parse_key_value_tokens(tokens[start_idx:], bare_flags=_EVENT_LIST_ORDER_FLAGS)

        # Shorthand flags for ordering and preview (evaluated before inbox defaults)
        for desc_flag in ("desc", "latest", "recent", "tail"):
            if desc_flag in kv:
                kv.pop(desc_flag)
                if "order" not in kv:
                    kv["order"] = "desc"
        for asc_flag in ("asc", "head", "oldest", "from_start"):
            if asc_flag in kv:
                kv.pop(asc_flag)
                if "order" not in kv:
                    kv["order"] = "asc"
        if "preview" in kv:
            kv["preview"] = bool(kv["preview"])

        # 'from:' in a list query is an explicit filter by writer (from_agent is the caller's identity).
        if "from" in kv and "writer" not in kv:
            kv["writer"] = kv.pop("from")
        elif "from" in kv:
            kv.pop("from")
        if "to" in kv and "to_agent" not in kv:
            kv["to_agent"] = kv.pop("to")
        elif "to" in kv:
            kv.pop("to")
        if "since_id" in kv and "since_event_id" not in kv:
            kv["since_event_id"] = str(kv.pop("since_id"))
        elif "since" in kv and "since_event_id" not in kv and "since_created_at" not in kv:
            raw_since = str(kv.pop("since"))
            if _ISO_DATE_RE.match(raw_since):
                kv["since_created_at"] = raw_since
            elif raw_since.startswith("evt_"):
                kv["since_event_id"] = raw_since
            else:
                raise QueryParseError(
                    "EVENT LIST since: is ambiguous; use since_id:<event_id> or a YYYY-MM-DD timestamp"
                )
        if "before_id" in kv and "before_event_id" not in kv:
            kv["before_event_id"] = str(kv.pop("before_id"))
        elif "before" in kv and "before_event_id" not in kv:
            raw_before = str(kv.pop("before"))
            if raw_before.startswith("evt_"):
                kv["before_event_id"] = raw_before
            else:
                raise QueryParseError(
                    "EVENT LIST before: is not a resume cursor; use before_id:<event_id>"
                )
        if "correlation" in kv and "correlation_id" not in kv:
            kv["correlation_id"] = str(kv.pop("correlation"))

        if is_inbox:
            has_cursor = bool(kv.get("since_event_id"))
            if "order" not in kv and not has_cursor:
                kv["order"] = "desc"
                if _internal:
                    kv["_implicit_inbox_order"] = True
            if "preview" not in kv:
                kv["preview"] = True

        if "order" in kv and kv["order"] is not None:
            kv["order"] = str(kv["order"]).lower().strip()
            if kv["order"] in ("latest", "recent", "tail"):
                kv["order"] = "desc"
            elif kv["order"] in ("head", "oldest", "from_start"):
                kv["order"] = "asc"
            if kv["order"] not in ("asc", "desc"):
                raise QueryParseError(f"Invalid order '{kv['order']}'; must be 'asc' or 'desc'")

        if not _internal:
            kv.pop("_implicit_inbox_order", None)
        return "event_list", kv

    # --- Event Wait ---
    if first_tok == "EVENT" and len(tokens) > 1 and tokens[1].upper() == "WAIT":
        kv = _parse_key_value_tokens(tokens[2:])
        # 'from:' in a wait query is an explicit filter by writer (from_agent is the caller's identity).
        if "from" in kv and "writer" not in kv:
            kv["writer"] = kv.pop("from")
        elif "from" in kv:
            kv.pop("from")
        if "to" in kv and "to_agent" not in kv:
            kv["to_agent"] = kv.pop("to")
        elif "to" in kv:
            kv.pop("to")
        if "since_id" in kv and "since_event_id" not in kv:
            kv["since_event_id"] = str(kv.pop("since_id"))
        elif "since" in kv and "since_event_id" not in kv:
            kv["since_event_id"] = str(kv.pop("since"))
        if "correlation" in kv and "correlation_id" not in kv:
            kv["correlation_id"] = str(kv.pop("correlation"))
        if "timeout" in kv and "timeout_ms" not in kv:
            kv["timeout_ms"] = int(kv.pop("timeout"))
        return "event_wait", kv

    # --- Event Ack ---
    if first_tok == "EVENT" and len(tokens) > 1 and tokens[1].upper() == "ACK":
        kv = _parse_key_value_tokens(tokens[2:])
        if "from" in kv and "from_agent" not in kv:
            kv["from_agent"] = kv.pop("from")
        elif "from" in kv:
            kv.pop("from")
        if "id" in kv and "event_id" not in kv:
            kv["event_id"] = str(kv.pop("id"))
        elif "id" in kv:
            kv.pop("id")
        if "event_id" not in kv or "from_agent" not in kv:
            raise QueryParseError("EVENT ACK requires 'event_id' and 'from_agent'")
        return "event_ack", kv

    # --- Artifact Put & Get ---
    if first_tok == "ARTIFACT":
        if len(tokens) < 2:
            raise QueryParseError("ARTIFACT requires PUT or GET (or artifact_id)")
        sub = tokens[1].upper()
        if sub in ("PUT", "ADD"):
            kv = _parse_key_value_tokens(tokens[2:])
            if "by" in kv and "created_by" not in kv:
                kv["created_by"] = kv.pop("by")
            elif "by" in kv:
                kv.pop("by")
            for req in ("kind", "content", "created_by"):
                if req not in kv:
                    raise QueryParseError(f"ARTIFACT PUT missing required field: '{req}'")
            return "artifact_put", kv
        if sub == "GET":
            if len(tokens) < 3:
                raise QueryParseError("ARTIFACT GET requires artifact_id")
            return "artifact_get", {"artifact_id": tokens[2]}
        return "artifact_get", {"artifact_id": tokens[1]}

    # --- Patch Submit ---
    if first_tok == "PATCH" and len(tokens) > 1 and tokens[1].upper() in ("SUBMIT", "READY"):
        kv = _parse_key_value_tokens(tokens[2:])
        if "from" in kv and "from_agent" not in kv:
            kv["from_agent"] = kv.pop("from")
        elif "from" in kv:
            kv.pop("from")
        if "to" in kv and "to_agent" not in kv:
            kv["to_agent"] = kv.pop("to")
        elif "to" in kv:
            kv.pop("to")
        if "diff" in kv and "content" not in kv:
            kv["content"] = kv.pop("diff")
        elif "diff" in kv:
            kv.pop("diff")
        if "base" in kv and "base_commit" not in kv:
            kv["base_commit"] = kv.pop("base")
        elif "base" in kv:
            kv.pop("base")
        for req in ("content", "from_agent", "stream"):
            if req not in kv:
                raise QueryParseError(f"PATCH SUBMIT missing required field: '{req}'")
        return "patch_submit", kv

    raise QueryParseError(f"Unrecognized palace_coordinate command: '{first_tok}'")
