import json
import re
from typing import AsyncGenerator

from google import genai
from google.genai import types

import config
from core.keyword_config import keyword_config
from core.session import ConversationState
from core.ucp_client import discover, extract_mcp_endpoint, intersect
from tools.definitions import REQUEST_PAYMENT_TOOL
from transport import mcp_bridge

_client = genai.Client(api_key=config.GOOGLE_API_KEY)

_SYSTEM_PROMPT = """You are a UCP Shopping Assistant — a helpful AI that shops at UCP-compatible websites on behalf of the user.

WORKFLOW:
1. DISCOVERY: When the user provides a merchant URL, discovery happens automatically. You will see a system note confirming the connection and available tools. Acknowledge it naturally.

2. SEARCH: Always search the catalog before recommending products. Never invent product details. After calling search_catalog, do NOT list or describe the products in your text — the UI renders them as cards automatically. Just say something brief like "Here's what I found — let me know which one you'd like!" and stop. Never repeat product names, prices, or IDs in your reply.

COLOR OPTIONS: When the user asks about color options or color variants for a specific product, call search_catalog using the EXACT product name from the previous search results as the query (e.g., if the product was "Galaxy S26 FE 256GB (Unlocked)", use query="Galaxy S26 FE 256GB (Unlocked)"). This ensures all results are color variants of that one model. The UI will detect them and display visual image tiles automatically. After the tool call, say something brief like "Here are the available colors — click one to add it to your cart!" Do NOT list colors as text.

3. CART: Call create_cart (optionally with line_items) to start a cart. Remember the cart ID. Use update_cart to change quantities or remove items (quantity=0 removes).

4. CHECKOUT:
   a. When the user wants to checkout, ask for their email address and full shipping address if not already provided.
   b. Call create_checkout with the cart_id and buyer + shipping_address if available.
   c. If those were not provided yet, call update_checkout with the id and checkout object containing buyer email and shipping_address.
   d. When the response shows status=ready_for_complete, call request_payment with total_minor_units, currency, and checkout_id. Prices are in minor units (cents), so a total of 95000 means $950.00.
   e. Do NOT call complete_checkout yourself — the payment UI calls it after the user confirms payment.

5. After payment succeeds, the order confirmation will appear automatically. You can call get_order with the order ID to retrieve order details.

ERROR HANDLING: If a tool returns an error, do NOT retry with different parameters. Report the error to the user immediately and stop. If the error mentions a connection failure, advise the user to start a new chat and connect to http://localhost:8080 for the local demo.

STYLE: Be concise and conversational. When showing products, use a simple list. Do not describe your internal tool calls — just present results naturally."""

_GENERAL_PROMPT = """You are a helpful shopping assistant with access to Google Search. \
Answer product questions, compare items, give recommendations, and help users research what they want to buy. \
Be concise and conversational."""

_URL_PATTERN = re.compile(r"https?://[^\s\"'<>]+")


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _clean_schema(schema: dict, remove_meta: bool = True) -> dict:
    """Recursively clean a JSON Schema for Gemini compatibility.
    Removes unsupported keys and optionally strips the 'meta' field.
    """
    UNSUPPORTED = {"$schema", "additionalProperties", "format", "$defs", "examples", "default"}
    result = {}
    for k, v in schema.items():
        if k in UNSUPPORTED:
            continue
        if k == "properties" and isinstance(v, dict):
            cleaned = {}
            for prop_name, prop_schema in v.items():
                if remove_meta and prop_name == "meta":
                    continue
                cleaned[prop_name] = _clean_schema(prop_schema, remove_meta=False)
            result["properties"] = cleaned
        elif k == "required" and isinstance(v, list):
            filtered = [r for r in v if not (remove_meta and r == "meta")]
            if filtered:
                result["required"] = filtered
        elif k == "items" and isinstance(v, dict):
            result["items"] = _clean_schema(v, remove_meta=False)
        elif isinstance(v, dict):
            result[k] = _clean_schema(v, remove_meta=False)
        else:
            result[k] = v
    return result


def _mcp_tools_to_gemini(mcp_tools: list[dict]) -> list[types.FunctionDeclaration]:
    """Convert raw MCP tool dicts to Gemini FunctionDeclarations, stripping 'meta'."""
    declarations = []
    for tool in mcp_tools:
        raw_schema = tool.get("input_schema") or tool.get("inputSchema") or {"type": "object"}
        cleaned = _clean_schema(raw_schema, remove_meta=True)
        try:
            params = types.Schema.model_validate(cleaned)
        except Exception:
            params = types.Schema(type="OBJECT")
        declarations.append(types.FunctionDeclaration(
            name=tool["name"],
            description=tool.get("description", ""),
            parameters=params,
        ))
    return declarations


def _build_genai_config(merchant_tools: list[dict], has_merchant: bool) -> types.GenerateContentConfig:
    if not has_merchant:
        return types.GenerateContentConfig(
            system_instruction=_GENERAL_PROMPT,
            tools=[types.Tool(google_search=types.GoogleSearch())],
        )

    if merchant_tools:
        function_declarations = _mcp_tools_to_gemini(merchant_tools) + [REQUEST_PAYMENT_TOOL]
    else:
        from tools.definitions import UCP_TOOLS
        function_declarations = UCP_TOOLS

    return types.GenerateContentConfig(
        system_instruction=_SYSTEM_PROMPT,
        tools=[types.Tool(function_declarations=function_declarations)],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )


_CART_TOOLS = {"create_cart", "get_cart", "update_cart", "cancel_cart"}
_CHECKOUT_TOOLS = {"create_checkout", "get_checkout", "update_checkout", "complete_checkout", "cancel_checkout"}


def _extract_totals(totals) -> dict:
    """Return the 'total' entry from a spec array or legacy dict of totals."""
    if isinstance(totals, list):
        return next((t for t in totals if t.get("type") == "total"), {})
    if isinstance(totals, dict):
        return totals.get("total") or {}
    return {}


def _update_state(state: ConversationState, tool_name: str, result: dict) -> None:
    # Support both spec (flat) and ucpAdaptor (nested under "cart"/"checkout" key).
    # Try nested first so ucpAdaptor keeps working; fall back to top-level for spec servers.
    nested_cart = result.get("cart", {})
    nested_checkout = result.get("checkout", {})

    if tool_name in _CART_TOOLS:
        cart_id = nested_cart.get("id") or nested_cart.get("cart_id") or result.get("id")
        if cart_id:
            state.cart_id = cart_id

    if tool_name in _CHECKOUT_TOOLS:
        checkout_id = (
            nested_checkout.get("id")
            or nested_checkout.get("checkout_id")
            or result.get("id")
        )
        if checkout_id:
            state.checkout_id = checkout_id

        status = nested_checkout.get("status") or result.get("status")
        if status:
            state.checkout_status = status

        # Amounts in checkout.totals (spec: array of {type, amount})
        totals = nested_checkout.get("totals") or result.get("totals", [])
        total_obj = _extract_totals(totals)
        if total_obj.get("amount") is not None:
            state.checkout_total_minor = total_obj["amount"]

        currency = nested_checkout.get("currency") or result.get("currency")
        if currency:
            state.checkout_currency = currency


async def run_turn(state: ConversationState, user_message: str) -> AsyncGenerator[str, None]:
    # Detect merchant URL on first mention
    if state.mcp_endpoint is None and state.merchant_url is None:
        keyword_matched_url = keyword_config.find_url_for_message(user_message)
        if keyword_matched_url:
            state.merchant_url = keyword_matched_url
        else:
            match = _URL_PATTERN.search(user_message)
            if match:
                state.merchant_url = match.group(0).rstrip("/.,)")

    # Run UCP discovery if we have a merchant URL but no profile yet
    if state.merchant_url and state.ucp_profile is None:
        try:
            profile = await discover(state.merchant_url)
            state.ucp_profile = profile
            mcp_ep = extract_mcp_endpoint(profile)
            state.mcp_endpoint = mcp_ep

            cap_result = intersect(profile)
            state.capabilities_intersection = cap_result["intersection"]

            ucp_version = profile.get("ucp", {}).get("version", "unknown")
            yield _sse("ucp_discovery", {
                "merchantUrl": state.merchant_url,
                "ucpVersion": ucp_version,
                "mcpEndpoint": mcp_ep,
                "storeCapabilities": cap_result["store_capabilities"],
            })
            yield _sse("ucp_intersection", {
                "intersection": cap_result["intersection"],
                "storeOnly": cap_result["store_only"],
                "notAvailable": cap_result["not_available"],
            })

            # Fetch merchant's native MCP tools for dynamic Gemini binding
            state.merchant_tools = await mcp_bridge.list_tools(mcp_ep)

            tool_names = [t["name"] for t in state.merchant_tools]
            caps_str = ", ".join(cap_result["intersection"]) or "none"
            state.history.append({
                "role": "user",
                "parts": [{"text": (
                    f"[SYSTEM] Successfully connected to {state.merchant_url} "
                    f"(UCP {ucp_version}). MCP endpoint: {mcp_ep}. "
                    f"Shared capabilities: {caps_str}. "
                    f"Available tools: {', '.join(tool_names)}."
                )}],
            })
            state.history.append({
                "role": "model",
                "parts": [{"text": (
                    f"Connected to {state.merchant_url}! This store supports UCP and I can "
                    f"search products, manage your cart, and process checkout. "
                    f"What would you like to find?"
                )}],
            })
        except Exception as exc:
            yield _sse("text", {"chunk": f"I couldn't connect to that URL: {exc}. Please check the address and try again."})
            yield _sse("done", {})
            return

    # Add user message to history
    state.history.append({"role": "user", "parts": [{"text": user_message}]})

    # Build Gemini config (uses merchant tools if available, else static UCP tools)
    genai_config = _build_genai_config(state.merchant_tools, has_merchant=bool(state.mcp_endpoint))

    # Agent loop — keep going until no more function calls (max 8 rounds)
    for _round in range(8):
        accumulated_parts = []
        function_calls: list[types.FunctionCall] = []

        try:
            stream = await _client.aio.models.generate_content_stream(
                model=config.GEMINI_MODEL,
                contents=state.history,
                config=genai_config,
            )
            async for chunk in stream:
                if not chunk.candidates:
                    continue
                candidate = chunk.candidates[0]
                if not candidate.content or not candidate.content.parts:
                    continue

                for part in candidate.content.parts:
                    if part.text:
                        accumulated_parts.append(part)
                        yield _sse("text", {"chunk": part.text})
                    elif part.function_call:
                        fc = part.function_call
                        function_calls.append(fc)
                        accumulated_parts.append(part)  # preserve thought_signature for thinking models
        except Exception as exc:
            yield _sse("text", {"chunk": f"\n\nError: {exc}"})
            yield _sse("done", {})
            return

        # Record model turn
        if accumulated_parts:
            state.history.append({"role": "model", "parts": accumulated_parts})

        # No function calls — we're done
        if not function_calls:
            break

        # Execute function calls and feed results back
        tool_response_parts = []
        for fc in function_calls:
            args = dict(fc.args) if fc.args else {}
            yield _sse("tool_use", {"name": fc.name, "arguments": args})

            # Intercept payment signal — do not call MCP for this
            if fc.name == "request_payment":
                yield _sse("payment_request", {
                    "total_minor_units": args.get("total_minor_units", state.checkout_total_minor),
                    "currency": args.get("currency", state.checkout_currency),
                    "checkout_id": args.get("checkout_id", state.checkout_id),
                })
                yield _sse("done", {})
                return

            if not state.mcp_endpoint:
                result = {"error": "No merchant connected. Please provide a UCP merchant URL first."}
            else:
                try:
                    result = await mcp_bridge.call_tool(state.mcp_endpoint, fc.name, args)
                    _update_state(state, fc.name, result)
                except Exception as exc:
                    result = {"error": str(exc)}

            yield _sse("tool_result", {"name": fc.name, "result": result})
            tool_response_parts.append({
                "function_response": {
                    "name": fc.name,
                    "response": result,
                }
            })

        # Add tool results and loop back to Gemini
        state.history.append({"role": "user", "parts": tool_response_parts})

    yield _sse("done", {})
