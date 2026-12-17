"""Tuya House — Natural Language Smart Home Control API.

FastAPI server that accepts natural language commands (any language),
uses an LLM to parse intent, and controls Tuya devices via the cloud API.

Also serves as an Alexa Custom Skill endpoint.
"""

import base64
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

import tinytuya
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
TUYA_API_KEY = os.getenv("TUYA_API_KEY", "")
TUYA_API_SECRET = os.getenv("TUYA_API_SECRET", "")
TUYA_REGION = os.environ.get("TUYA_REGION", "us")
DEVICES_JSON = os.environ.get("DEVICES_JSON", os.path.join(os.path.dirname(__file__), "..", "tuya_devices.json"))
LLM_MODEL = os.environ.get("LLM_MODEL", "gpt-5.4-mini")
LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "openai-codex")
if LLM_PROVIDER == "hermes":
    LLM_PROVIDER = os.environ.get("LLM_HERMES_PROVIDER", "openai-codex")
HERMES_BIN = os.environ.get(
    "HERMES_BIN",
    "/path/to/project/.hermes/hermes-agent/.hermes/bin/hermes",
)

# Alexa skill application ID — set this when you create the skill
ALEXA_SKILL_ID = os.environ.get("ALEXA_SKILL_ID", "")

# Shared secret required on device-control endpoints (X-API-Key header).
# Generate with: openssl rand -hex 32
# Fail closed: if unset, /command, /devices and /status reject every request.
# (A localhost exemption would be unsafe: tunnels such as ngrok make remote
# requests appear to come from 127.0.0.1.)
TUYA_HOUSE_API_KEY = os.environ.get("TUYA_HOUSE_API_KEY", "")

# Browser origins allowed by CORS (comma-separated). The bundled UI is
# same-origin and does not need CORS; this only matters for other web clients.
ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get(
        "ALLOWED_ORIGINS", "http://localhost:8321,http://127.0.0.1:8321"
    ).split(",")
    if o.strip()
]

# ---------------------------------------------------------------------------
# Tuya Cloud connection
# ---------------------------------------------------------------------------
cloud = tinytuya.Cloud(
    apiRegion=TUYA_REGION,
    apiKey=TUYA_API_KEY,
    apiSecret=TUYA_API_SECRET,
    apiDeviceId="",
)

# Load device map
with open(DEVICES_JSON) as f:
    DEVICES = json.load(f)

DEVICE_MAP = {d["id"]: d for d in DEVICES}
NAME_MAP = {}
for d in DEVICES:
    key = d["name"].lower()
    NAME_MAP[key] = d
    # Also map by ID
    NAME_MAP[d["id"]] = d

# Category → human type
CATEGORY_MAP = {
    "kg": "switch",
    "dd": "light",
    "fs": "fan",
    "kt": "ac",
    "cz": "thermostat",
}

# Named colors → Tuya HSV
COLOR_MAP = {
    "red": {"h": 0, "s": 1000, "v": 1000},
    "orange": {"h": 30, "s": 1000, "v": 1000},
    "yellow": {"h": 60, "s": 1000, "v": 1000},
    "green": {"h": 120, "s": 1000, "v": 1000},
    "cyan": {"h": 180, "s": 1000, "v": 1000},
    "blue": {"h": 240, "s": 1000, "v": 1000},
    "purple": {"h": 270, "s": 1000, "v": 1000},
    "pink": {"h": 300, "s": 1000, "v": 1000},
    "magenta": {"h": 330, "s": 1000, "v": 1000},
    "white": None,  # special: set work_mode to white
    # Vietnamese color names
    "đỏ": {"h": 0, "s": 1000, "v": 1000},
    "cam": {"h": 30, "s": 1000, "v": 1000},
    "vàng": {"h": 60, "s": 1000, "v": 1000},
    "xanh lá": {"h": 120, "s": 1000, "v": 1000},
    "xanh dương": {"h": 240, "s": 1000, "v": 1000},
    "xanh": {"h": 240, "s": 1000, "v": 1000},
    "tím": {"h": 270, "s": 1000, "v": 1000},
    "hồng": {"h": 300, "s": 1000, "v": 1000},
    "trắng": None,
}

# ---------------------------------------------------------------------------
# LLM intent parser
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = """You are a smart home intent parser. Given a natural language command in ANY language, extract the intent as JSON.

Available devices:
{devices}

Respond with ONLY a JSON object (no markdown, no explanation):
{{
  "device": "<exact device name from the list>",
  "action": "<on|off|set_color|set_brightness|set_temperature|set_mode|set_fan_speed|get_status>",
  "params": {{
    // action-specific parameters
  }}
}}

Actions and their params:
- on/off: no params needed
- set_color: {{"color": "<color name or h,s,v>"}}
- set_brightness: {{"brightness": <1-100>}}  (maps to bright_value 10-1000)
- set_temperature: {{"temperature": <celsius>}}
- set_mode: {{"mode": "<auto|cold|hot|wet|wind>"}}  (AC modes)
- set_fan_speed: {{"speed": <1-5>}}
- get_status: no params

If the command is ambiguous, pick the most likely device. If you truly can't parse it, return:
{{"error": "Could not understand command"}}

Examples:
- "bật đèn Room 2" → {{"device": "Room 2", "action": "on"}}
- "đổi màu xanh" → {{"device": "Room 2", "action": "set_color", "params": {{"color": "blue"}}}}
- "make the living room cooler" → {{"device": "Living Room AC", "action": "set_temperature", "params": {{"temperature": 22}}}}
- "turn off everything in the master" → {{"device": "Master Room AC", "action": "off"}}
"""


def build_device_list() -> str:
    lines = []
    for d in DEVICES:
        cat = CATEGORY_MAP.get(d["category"], d["category"])
        lines.append(f"- {d['name']} ({cat})")
    return "\n".join(lines)


def parse_intent_llm(text: str) -> dict:
    """Use LLM to parse natural language command into structured intent."""
    prompt = SYSTEM_PROMPT.format(devices=build_device_list())
    prompt += f"\n\nUser command: {text}\n\nReturn only valid JSON."

    hermes_bin = HERMES_BIN if os.path.exists(HERMES_BIN) else (shutil.which("hermes") or HERMES_BIN)

    try:
        result = subprocess.run(
            [
                hermes_bin,
                "chat",
                "-Q",
                "--ignore-rules",
                "-t",
                "safe",
                "-q",
                prompt,
                "-m",
                LLM_MODEL,
                "--provider",
                LLM_PROVIDER,
                "--reasoning",
                "none",
                "--max-turns",
                "1",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "provider process failed").strip()
            return {"error": f"LLM parse failed: Hermes provider exited {result.returncode}: {detail[:200]}"}
        content = (result.stdout or "").strip()
        if "\nsession_id:" in content:
            content = content.split("\nsession_id:", 1)[0].rstrip()
        # Strip markdown code fences if present
        content = re.sub(r"^```(?:json)?\s*", "", content)
        content = re.sub(r"\s*```$", "", content)
        return json.loads(content)
    except Exception as e:
        return {"error": f"LLM parse failed: {e}"}


def parse_intent_simple(text: str) -> dict:
    """Simple rule-based intent parser as fallback."""
    text_lower = text.lower().strip()

    # Find device
    device = None
    for d in DEVICES:
        if d["name"].lower() in text_lower:
            device = d
            break

    if not device:
        return {"error": f"Could not find device in: {text}"}

    name = device["name"].lower()
    action = None
    params = {}

    # On/off patterns (English + Vietnamese)
    on_words = ["on", "turn on", "bật", "mở"]
    off_words = ["off", "turn off", "tắt", "đóng"]

    for w in on_words:
        if w in text_lower:
            action = "on"
            break
    for w in off_words:
        if w in text_lower:
            action = "off"
            break

    # Color patterns
    for color_name, hsv in COLOR_MAP.items():
        if color_name in text_lower:
            action = "set_color"
            params["color"] = color_name
            break

    # Temperature patterns
    temp_match = re.search(r"(\d+)\s*°?[fc]?", text_lower)
    if temp_match and ("ac" in name or "air" in name or "nhiệt" in text_lower):
        action = "set_temperature"
        params["temperature"] = int(temp_match.group(1))

    if not action:
        return {"error": f"Could not determine action in: {text}"}

    return {"device": device["name"], "action": action, "params": params}


# ---------------------------------------------------------------------------
# Device control
# ---------------------------------------------------------------------------

ALLOWED_ACTIONS = {
    "on", "off", "set_color", "set_brightness", "set_temperature",
    "set_mode", "set_fan_speed", "get_status",
}
ALLOWED_MODES = {"auto", "cold", "hot", "wet", "wind", "dry", "fan"}


def validate_intent(intent: dict) -> str | None:
    """Allowlist-check a parsed intent (incl. LLM output) before execution.

    Returns an error string, or None if the intent is safe to execute.
    Device existence is checked in execute_command against NAME_MAP.
    """
    if not isinstance(intent, dict):
        return "Invalid intent"
    if "error" in intent:
        return str(intent["error"])
    action = intent.get("action", "")
    if action not in ALLOWED_ACTIONS:
        return f"Action not allowed: {action!r}"
    if not isinstance(intent.get("device", ""), str) or not intent.get("device"):
        return "Missing device"
    params = intent.get("params", {})
    if params is None:
        params = {}
        intent["params"] = params
    if not isinstance(params, dict):
        return "Invalid params"
    try:
        if action == "set_brightness":
            params["brightness"] = max(1, min(100, int(params.get("brightness", 50))))
        elif action == "set_temperature":
            temp = float(params.get("temperature", 72))
            if not 5 <= temp <= 95:  # covers Celsius and Fahrenheit setpoints
                return "Temperature out of range"
            params["temperature"] = int(temp)
        elif action == "set_fan_speed":
            params["speed"] = max(1, min(100, int(params.get("speed", 3))))
        elif action == "set_mode":
            if str(params.get("mode", "auto")).lower() not in ALLOWED_MODES:
                return f"Mode not allowed: {params.get('mode')!r}"
            params["mode"] = str(params["mode"]).lower()
        elif action == "set_color":
            if str(params.get("color", "")).lower() not in COLOR_MAP:
                return f"Color not allowed: {params.get('color')!r}"
    except (TypeError, ValueError):
        return "Invalid parameter value"
    return None

def execute_command(intent: dict) -> dict:
    """Execute a parsed intent against Tuya Cloud API."""
    error = validate_intent(intent)
    if error:
        return {"success": False, "error": error}

    device_name = intent.get("device", "")
    action = intent.get("action", "")
    params = intent.get("params", {})

    # Find device
    device = NAME_MAP.get(device_name.lower())
    if not device:
        # Fuzzy match
        for d in DEVICES:
            if device_name.lower() in d["name"].lower():
                device = d
                break
    if not device:
        return {"success": False, "error": f"Device '{device_name}' not found"}

    device_id = device["id"]
    category = device.get("category", "")
    cat_type = CATEGORY_MAP.get(category, "unknown")

    try:
        if action == "on":
            code = "switch_led" if category == "dd" else "switch"
            result = cloud.sendcommand(device_id, {"commands": [{"code": code, "value": True}]})
            return {"success": True, "device": device["name"], "action": "turned on"}

        elif action == "off":
            code = "switch_led" if category == "dd" else "switch"
            result = cloud.sendcommand(device_id, {"commands": [{"code": code, "value": False}]})
            return {"success": True, "device": device["name"], "action": "turned off"}

        elif action == "set_color":
            color_name = params.get("color", "")
            hsv = COLOR_MAP.get(color_name.lower())
            if hsv is None and color_name.lower() == "white":
                # White mode
                result = cloud.sendcommand(device_id, {
                    "commands": [
                        {"code": "work_mode", "value": "white"},
                        {"code": "bright_value", "value": 1000},
                    ]
                })
                return {"success": True, "device": device["name"], "action": f"set to white"}
            elif hsv:
                color_json = json.dumps(hsv)
                result = cloud.sendcommand(device_id, {
                    "commands": [
                        {"code": "work_mode", "value": "colour"},
                        {"code": "colour_data", "value": color_json},
                    ]
                })
                return {"success": True, "device": device["name"], "action": f"set to {color_name}"}
            else:
                # Try parsing as h,s,v
                return {"success": False, "error": f"Unknown color: {color_name}"}

        elif action == "set_brightness":
            brightness = params.get("brightness", 50)
            value = int(brightness * 10)  # 1-100 → 10-1000
            result = cloud.sendcommand(device_id, {
                "commands": [
                    {"code": "work_mode", "value": "white"},
                    {"code": "bright_value", "value": value},
                ]
            })
            return {"success": True, "device": device["name"], "action": f"brightness set to {brightness}%"}

        elif action == "set_temperature":
            temp = params.get("temperature", 72)
            result = cloud.sendcommand(device_id, {
                "commands": [{"code": "temp_set", "value": temp}]
            })
            return {"success": True, "device": device["name"], "action": f"temperature set to {temp}°"}

        elif action == "set_mode":
            mode = params.get("mode", "auto")
            result = cloud.sendcommand(device_id, {
                "commands": [{"code": "mode", "value": mode}]
            })
            return {"success": True, "device": device["name"], "action": f"mode set to {mode}"}

        elif action == "set_fan_speed":
            speed = params.get("speed", 3)
            result = cloud.sendcommand(device_id, {
                "commands": [{"code": "fan_speed_percent", "value": speed}]
            })
            return {"success": True, "device": device["name"], "action": f"fan speed set to {speed}"}

        elif action == "get_status":
            status = cloud.getstatus(device_id)
            return {"success": True, "device": device["name"], "status": status}

        else:
            return {"success": False, "error": f"Unknown action: {action}"}

    except Exception as e:
        return {"success": False, "error": str(e)}


# ---------------------------------------------------------------------------
# Alexa response helpers
# ---------------------------------------------------------------------------
def alexa_speech(text: str, end_session: bool = True) -> dict:
    return {
        "version": "1.0",
        "response": {
            "outputSpeech": {
                "type": "PlainText",
                "text": text,
            },
            "shouldEndSession": end_session,
        },
    }


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------
app = FastAPI(title="Tuya House", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-API-Key", "Authorization"],
)

if not TUYA_HOUSE_API_KEY:
    print("WARNING: TUYA_HOUSE_API_KEY not set — /command, /devices and "
          "/status will reject all requests (fail closed).")
if not ALEXA_SKILL_ID:
    print("WARNING: ALEXA_SKILL_ID not set — /alexa will reject all requests "
          "(fail closed).")


def require_api_key(
    x_api_key: str = Header(default=""),
    authorization: str = Header(default=""),
) -> None:
    """Require the shared secret on device-control endpoints."""
    if not TUYA_HOUSE_API_KEY:
        raise HTTPException(status_code=503,
                            detail="Server auth not configured (TUYA_HOUSE_API_KEY unset)")
    provided = x_api_key
    if not provided and authorization.lower().startswith("bearer "):
        provided = authorization[7:].strip()
    if not provided or not hmac.compare_digest(provided, TUYA_HOUSE_API_KEY):
        raise HTTPException(status_code=401, detail="Missing or invalid API key")


# Serve web UI
from fastapi.staticfiles import StaticFiles
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

@app.get("/ui")
async def ui():
    from fastapi.responses import FileResponse
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/")
def root():
    return {
        "service": "Tuya House",
        "devices": len(DEVICES),
        "endpoints": ["/command", "/status", "/alexa", "/devices"],
    }


@app.get("/devices", dependencies=[Depends(require_api_key)])
def list_devices():
    return [
        {
            "name": d["name"],
            "id": d["id"],
            "type": CATEGORY_MAP.get(d["category"], d["category"]),
            "product": d.get("product_name", ""),
        }
        for d in DEVICES
    ]


@app.get("/status/{device_name:path}", dependencies=[Depends(require_api_key)])
def get_status(device_name: str):
    device = NAME_MAP.get(device_name.lower())
    if not device:
        for d in DEVICES:
            if device_name.lower() in d["name"].lower():
                device = d
                break
    if not device:
        return {"error": f"Device '{device_name}' not found"}
    try:
        status = cloud.getstatus(device["id"])
        return {"device": device["name"], "status": status}
    except Exception as e:
        return {"error": str(e)}


@app.post("/command", dependencies=[Depends(require_api_key)])
async def command(request: Request):
    """Natural language command endpoint.

    Body: {"text": "bật đèn Room 2"} or {"text": "make the living room cooler"}
    Query: ?use_llm=true to force LLM parsing
    """
    body = await request.json()
    text = body.get("text", "").strip()
    use_llm = body.get("use_llm", False) or request.query_params.get("use_llm", "").lower() == "true"

    if not text:
        return {"error": "Missing 'text' field"}

    # Try simple parser first, fall back to LLM
    intent = parse_intent_simple(text)
    if "error" in intent or use_llm:
        intent = parse_intent_llm(text)

    result = execute_command(intent)
    return {"intent": intent, "result": result}



# ---------------------------------------------------------------------------
# Alexa request verification
# https://developer.amazon.com/en-US/docs/alexa/custom-skills/host-a-custom-skill-as-a-web-service.html
# ---------------------------------------------------------------------------
_cert_cache: dict[str, list] = {}


def _load_alexa_certs(cert_url: str) -> list:
    """Fetch and validate Amazon's signing certificate chain."""
    parsed = urllib.parse.urlparse(cert_url)
    # Amazon requires: https, host s3.amazonaws.com, path starting /echo.api/
    if (parsed.scheme != "https" or parsed.hostname != "s3.amazonaws.com"
            or not parsed.path.startswith("/echo.api/")
            or parsed.port not in (None, 443)):
        raise ValueError("Invalid SignatureCertChainUrl")
    if cert_url in _cert_cache:
        return _cert_cache[cert_url]
    from cryptography import x509
    with urllib.request.urlopen(cert_url, timeout=10) as resp:  # noqa: S310 (URL validated above)
        pem = resp.read()
    certs = []
    for block in pem.split(b"-----END CERTIFICATE-----"):
        if b"-----BEGIN CERTIFICATE-----" in block:
            certs.append(x509.load_pem_x509_certificate(
                block + b"-----END CERTIFICATE-----"))
    if not certs:
        raise ValueError("No certificates in chain")
    now = datetime.now(timezone.utc)
    for cert in certs:
        if not (cert.not_valid_before_utc <= now <= cert.not_valid_after_utc):
            raise ValueError("Certificate expired or not yet valid")
    # Leaf must be issued for echo-api.amazon.com
    from cryptography.x509.oid import NameOID
    try:
        san = certs[0].extensions.get_extension_for_class(
            x509.SubjectAlternativeName).value
        dns_names = san.get_values_for_type(x509.DNSName)
    except x509.ExtensionNotFound:
        dns_names = []
    if "echo-api.amazon.com" not in dns_names:
        raise ValueError("Certificate not issued for echo-api.amazon.com")
    # Each certificate must be signed by the next one in the chain.
    from cryptography.hazmat.primitives.asymmetric import padding
    for cert, issuer in zip(certs, certs[1:]):
        issuer.public_key().verify(
            cert.signature, cert.tbs_certificate_bytes,
            padding.PKCS1v15(), cert.signature_hash_algorithm)
    _cert_cache[cert_url] = certs
    return certs


def verify_alexa_request(request: Request, raw_body: bytes, body: dict) -> str | None:
    """Return an error string if the Alexa request is not authentic."""
    if not ALEXA_SKILL_ID:
        return "Alexa endpoint not configured (ALEXA_SKILL_ID unset)"
    app_id = (body.get("context", {}).get("System", {})
              .get("application", {}).get("applicationId", "")
              or body.get("session", {}).get("application", {})
              .get("applicationId", ""))
    if app_id != ALEXA_SKILL_ID:
        return "Invalid application ID"
    # Timestamp must be within 150 seconds (replay protection).
    ts = body.get("request", {}).get("timestamp", "")
    try:
        sent = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if sent.tzinfo is None:
            sent = sent.replace(tzinfo=timezone.utc)
    except ValueError:
        return "Invalid request timestamp"
    if abs((datetime.now(timezone.utc) - sent).total_seconds()) > 150:
        return "Request timestamp too old"
    # Signature over the raw request body, preferring SHA-256.
    cert_url = request.headers.get("signaturecertchainurl", "")
    signature_b64 = request.headers.get("signature-256", "")
    hash_name = "sha256"
    if not signature_b64:
        signature_b64 = request.headers.get("signature", "")
        hash_name = "sha1"
    if not cert_url or not signature_b64:
        return "Missing Alexa signature headers"
    try:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        certs = _load_alexa_certs(cert_url)
        certs[0].public_key().verify(
            base64.b64decode(signature_b64), raw_body,
            padding.PKCS1v15(),
            hashes.SHA256() if hash_name == "sha256" else hashes.SHA1())
    except Exception:
        return "Alexa signature verification failed"
    return None


@app.post("/alexa")
async def alexa_endpoint(request: Request):
    """Alexa Custom Skill endpoint.

    Handles LaunchRequest, IntentRequest, and SessionEndedRequest.
    The custom skill uses AMAZON.SearchQuery slot to capture raw utterances.
    """
    raw_body = await request.body()
    try:
        body = json.loads(raw_body)
    except (ValueError, UnicodeDecodeError):
        return JSONResponse(status_code=400, content={"error": "Invalid JSON"})

    # Verify skill ID, timestamp, and Amazon's request signature.
    # Fails closed when ALEXA_SKILL_ID is unset.
    error = verify_alexa_request(request, raw_body, body)
    if error:
        status = 503 if "not configured" in error else 403
        return JSONResponse(status_code=status, content={"error": error})

    request_type = body.get("request", {}).get("type", "")

    # LaunchRequest — user said "Alexa, open <skill name>"
    if request_type == "LaunchRequest":
        return alexa_speech(
            "Tuya House is ready. What would you like to do?",
            end_session=False,
        )

    # IntentRequest
    if request_type == "IntentRequest":
        intent_obj = body["request"]["intent"]
        intent_name = intent_obj.get("name", "")
        slots = intent_obj.get("slots", {})

        # Handle AMAZON.StopIntent / CancelIntent
        if intent_name in ("AMAZON.StopIntent", "AMAZON.CancelIntent"):
            return alexa_speech("Goodbye!")

        # Handle HelpIntent
        if intent_name == "AMAZON.HelpIntent":
            return alexa_speech(
                "You can say things like: turn on Room 2, or set the living room AC to 72 degrees. "
                "I understand English, Vietnamese, and other languages.",
                end_session=False,
            )

        # Our custom intent: ControlHouse with a SearchQuery slot
        utterance = slots.get("Command", {}).get("value", "")
        if not utterance:
            return alexa_speech("I didn't catch that. Try saying a command like turn on Room 2.")

        # Parse and execute
        intent = parse_intent_simple(utterance)
        if "error" in intent:
            intent = parse_intent_llm(utterance)

        result = execute_command(intent)

        if result.get("success"):
            response_text = result.get("action", "Done!")
            # Make it more conversational
            device = result.get("device", "")
            if device:
                response_text = f"{device} {response_text}"
        else:
            response_text = f"Sorry, I couldn't do that. {result.get('error', 'Unknown error')}"

        return alexa_speech(response_text)

    # SessionEndedRequest
    return alexa_speech("")


@app.post("/alexa/skill")
async def alexa_skill_alias(request: Request):
    """Alias for /alexa — some Alexa configs use this path."""
    return await alexa_endpoint(request)


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8321))
    uvicorn.run(app, host="0.0.0.0", port=port)
