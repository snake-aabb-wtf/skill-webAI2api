"""
DSML — DeepSeek Markup Language tool call format parser.

Format:
  <|DSML|tool_calls>
    <|DSML|invoke name="TOOL_NAME">
      <|DSML|parameter name="ARG_NAME"><![CDATA[VALUE]]></|DSML|parameter>
    </|DSML|invoke>
  </|DSML|tool_calls>
"""
import json
import re
import uuid
from typing import Any, Optional

_CDATA_OPEN = "<![CDATA["
_CDATA_CLOSE = "]]>"

DSML_TAG_OPEN = "<|DSML|"
DSML_TAG_CLOSE = "|>"

DSML_PROMPT_TEMPLATE = """You have access to the following tools. When you need to use a tool, your response MUST follow the DSML (DeepSeek Markup Language) format exactly.

Available tool definitions:
{tool_definitions}

When you decide to call a tool, output ONLY the DSML block with no additional text:
<|DSML|tool_calls>
  <|DSML|invoke name="TOOL_NAME">
    <|DSML|parameter name="PARAM_NAME"><![CDATA[PARAM_VALUE]]></|DSML|parameter>
  </|DSML|invoke>
</|DSML|tool_calls>

Rules:
1. If you don't need to use any tool, respond with normal text — do NOT output DSML.
2. Each <|DSML|invoke> block calls exactly one tool. For multiple parallel calls, put multiple <|DSML|invoke> blocks inside <|DSML|tool_calls>.
3. Parameter values MUST be wrapped in <![CDATA[...]]>.
4. You may combine normal text AND a DSML block in a single response if appropriate."""

DSML_REQUIRED_PROMPT = """You MUST use one of the following tools in your response. Do NOT respond with normal text — output a DSML block.

Available tool definitions:
{tool_definitions}

Output format:
<|DSML|tool_calls>
  <|DSML|invoke name="TOOL_NAME">
    <|DSML|parameter name="PARAM_NAME"><![CDATA[PARAM_VALUE]]></|DSML|parameter>
  </|DSML|invoke>
</|DSML|tool_calls>"""


# ── DSML prefix stripping ───────────────────────────────────────

def strip_dsml_markup(text: str) -> str:
    """Remove DSML |DSML| prefix, keep raw XML structure."""
    if not text:
        return text
    parts = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if text[i:].startswith(_CDATA_OPEN):
            close = text.find(_CDATA_CLOSE, i + len(_CDATA_OPEN))
            if close == -1:
                parts.append(text[i:])
                break
            parts.append(text[i:close + len(_CDATA_CLOSE)])
            i = close + len(_CDATA_CLOSE)
            continue
        if c != '<':
            parts.append(c)
            i += 1
            continue
        end = text.find('>', i)
        if end == -1:
            parts.append(text[i:])
            break
        inner = text[i + 1:end]
        rest = inner[1:] if inner.startswith('/') else inner
        j = 0
        dsml = False
        while j < len(rest):
            ch = rest[j]
            if ch in ('|', ' ', '\t', '\r', '\n'):
                j += 1
                if ch == '|':
                    dsml = True
            elif rest[j:j+4].lower() == 'dsml':
                j += 4
                dsml = True
            else:
                break
        if dsml:
            name_end = j
            while name_end < len(rest) and (rest[name_end].isalnum() or rest[name_end] == '_'):
                name_end += 1
            tag_name = rest[j:name_end].lower()
            if tag_name in ("tool_calls", "invoke", "parameter"):
                prefix = '</' if inner.startswith('/') else '<'
                parts.append(prefix + rest[j:] + '>')
                i = end + 1
                continue
        parts.append(text[i:end + 1])
        i = end + 1
    return ''.join(parts)


# ── Prompt building ─────────────────────────────────────────────

def _format_function_def(name: str, desc: str, params: dict) -> str:
    lines = [f"- {name}: {desc}"]
    if params and "properties" in params:
        props = params["properties"]
        required = set(params.get("required", []))
        for pname, pinfo in props.items():
            req = " (required)" if pname in required else ""
            ptype = pinfo.get("type", "string")
            pdesc = pinfo.get("description", "")
            lines.append(f"    - {pname}: {ptype}{req} — {pdesc}")
    return "\n".join(lines)


def build_dsml_tool_prompt(tools: list, tool_choice: Optional[str] = None) -> str:
    if not tools:
        return ""
    defs = []
    for t in tools:
        if t.get("type") == "function":
            fn = t.get("function", {})
            defs.append(_format_function_def(
                fn.get("name", "unknown"),
                fn.get("description", ""),
                fn.get("parameters", {}),
            ))
    tool_block = "\n\n".join(defs)
    if tool_choice == "required":
        return DSML_REQUIRED_PROMPT.format(tool_definitions=tool_block)
    return DSML_PROMPT_TEMPLATE.format(tool_definitions=tool_block)


# ── Detection ──────────────────────────────────────────────────

def has_dsml_content(text: str) -> bool:
    return DSML_TAG_OPEN in text or "<tool_calls>" in text or "<invoke " in text


# ── Parse DSML → OpenAI tool_calls ──────────────────────────────

def extract_cdata(text: str) -> str:
    text = text.strip()
    if text.startswith(_CDATA_OPEN) and text.endswith(_CDATA_CLOSE):
        return text[len(_CDATA_OPEN):-len(_CDATA_CLOSE)]
    return text


def _auto_type(val: str) -> Any:
    if val.lower() in ("true",): return True
    if val.lower() in ("false",): return False
    if val.lower() in ("null", "none"): return None
    try: return int(val)
    except ValueError: pass
    try: return float(val)
    except ValueError: pass
    return val


def _parse_parameters(inner_text: str) -> dict:
    args = {}
    for m in re.finditer(
        r"<parameter\s+name=[\"']([^\"']+)[\"']>(.*?)</parameter>",
        inner_text, re.DOTALL | re.IGNORECASE
    ):
        key = m.group(1).strip()
        val_raw = m.group(2).strip()
        val_raw = extract_cdata(val_raw)
        try:
            val = json.loads(val_raw)
        except (json.JSONDecodeError, ValueError):
            val = _auto_type(val_raw)
        args[key] = val
    return args


def _format_tool_call(name: str, args: dict) -> Optional[dict]:
    if not name:
        return None
    return {
        "id": f"call_{uuid.uuid4().hex[:24]}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
    }


def parse_dsml_invoke(dsml_text: str) -> list[dict]:
    """Parse DSML XML text into OpenAI-format tool_calls.

    Returns list of tool_call dicts with id, type, function.{name, arguments}
    """
    normalized = strip_dsml_markup(dsml_text)
    tool_calls = []

    # <tool_calls>...</tool_calls> wrapper
    blocks = []
    for pattern in (r"<tool_calls>(.*?)</tool_calls>", r"<tool_call>(.*?)</tool_call>"):
        blocks = re.findall(pattern, normalized, re.DOTALL | re.IGNORECASE)
        if blocks:
            break

    if not blocks:
        # Bare <invoke> without wrapper
        invoke_bare = re.findall(
            r"<invoke\s+name=[\"']([^\"']+)[\"']>(.*?)</invoke>",
            normalized, re.DOTALL | re.IGNORECASE
        )
        for name, inner in invoke_bare:
            tc = _format_tool_call(name.strip(), _parse_parameters(inner))
            if tc:
                tool_calls.append(tc)
        return tool_calls

    for block_text in blocks:
        for name, inner in re.findall(
            r"<invoke\s+name=[\"']([^\"']+)[\"']>(.*?)</invoke>",
            block_text, re.DOTALL | re.IGNORECASE
        ):
            tc = _format_tool_call(name.strip(), _parse_parameters(inner))
            if tc:
                tool_calls.append(tc)

    return tool_calls


# ── Strip DSML tags from text ──────────────────────────────────

def _clean_dsml_text(text: str) -> str:
    """Remove all DSML/XML markup and citation markers from text."""
    text = re.sub(r"<tool_calls?>.*?</tool_calls?>", "", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<invoke[^>]*>.*?</invoke>", "", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<parameter[^>]*>.*?</parameter>", "", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<!\[CDATA\[.*?\]\]>", "", text, flags=re.DOTALL)
    text = re.sub(r"\[citation:\d+\]", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def strip_dsml_tags(text: str) -> str:
    """Remove all DSML tags from text, leaving only non-DSML content."""
    if not has_dsml_content(text):
        return text
    return _clean_dsml_text(text)


# ── Format OpenAI tool_calls → DSML (for history messages) ──────

def format_tool_calls_for_prompt(tool_calls_raw: Any) -> str:
    """Convert OpenAI tool_calls back to DSML format for prompt injection."""
    if isinstance(tool_calls_raw, str):
        try:
            tool_calls_raw = json.loads(tool_calls_raw)
        except (json.JSONDecodeError, ValueError):
            return ""
    if not isinstance(tool_calls_raw, list) or not tool_calls_raw:
        return ""

    blocks = []
    for tc in tool_calls_raw:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function", {})
        name = tc.get("name") or fn.get("name", "")
        if not name:
            continue
        args = tc.get("arguments") or tc.get("input") or fn.get("arguments") or "{}"
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (json.JSONDecodeError, ValueError):
                pass
        params = _format_params_dsml(args)
        block = f'  <|DSML|invoke name="{_escape_xml_attr(name)}">'
        if params.strip():
            block += "\n" + params + "\n  </|DSML|invoke>"
        else:
            block += "</|DSML|invoke>"
        blocks.append(block)

    if not blocks:
        return ""
    return "<|DSML|tool_calls>\n" + "\n".join(blocks) + "\n</|DSML|tool_calls>"


def _format_params_dsml(args: Any, indent: str = "    ") -> str:
    if isinstance(args, dict):
        if not args:
            return ""
        return "\n".join(_format_param_node(k, v, indent) for k, v in sorted(args.items()))
    elif isinstance(args, list):
        return "\n".join(_format_param_node("item", item, indent) for item in args)
    elif isinstance(args, str):
        return f'{indent}<|DSML|parameter name="content">{_cdata(args)}</|DSML|parameter>'
    else:
        return f'{indent}<|DSML|parameter name="value">{str(args)}</|DSML|parameter>'


def _format_param_node(name: str, value: Any, indent: str) -> str:
    open_tag = f'<|DSML|parameter name="{_escape_xml_attr(name)}">'
    close = "</|DSML|parameter>"
    if value is None:
        return f"{indent}{open_tag}{close}"
    if isinstance(value, (dict, list)):
        serialized = json.dumps(value, ensure_ascii=False)
        return f"{indent}{open_tag}{_cdata(serialized)}{close}"
    if isinstance(value, (bool, int, float)):
        return f"{indent}{open_tag}{str(value)}{close}"
    return f"{indent}{open_tag}{_cdata(str(value))}{close}"


def _cdata(text: str) -> str:
    """Wrap text in CDATA, properly escaping nested ]]>."""
    if "]]>" in text:
        text = text.replace("]]>", "]]]]><![CDATA[>")
    return f"<![CDATA[{text}]]>"


def _escape_xml_attr(text: str) -> str:
    return text.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")
