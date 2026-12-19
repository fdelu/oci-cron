import base64
import email.utils
import hashlib
import html
import json
import os
import urllib.parse

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from requests.auth import AuthBase

DIR = os.path.dirname(os.path.abspath(__file__))
PAYLOAD_FILE = os.path.join(DIR, "payload.json")

DEFAULT_REGION = "sa-saopaulo-1"
MEMORY_PER_CPU = 6

RESEND_URL = "https://api.resend.com/emails"
DEFAULT_RESEND_FROM = "OCI Cron <onboarding@resend.dev>"

IGNORED_ERROR_CODES = {"LimitExceeded", "TooManyRequests"}
OUT_OF_CAPACITY_SUBSTRING = "out of host capacity"

TELEGRAM_MAX_LEN = 4000
REQUEST_TIMEOUT = 30
NOTIF_TIMEOUT = 15

DEFAULT_SCHEDULE_GROUP = "default"
SCHEDULER_READONLY_KEYS = {"Arn", "CreationDate", "LastModificationDate", "ResponseMetadata"}


def _get_env(*names, default=None, required=False):
    for name in names:
        value = os.environ.get(name)
        if value is not None:
            stripped = value.strip()
            if stripped:
                return stripped
    if required:
        joined = " / ".join(names)
        raise ValueError(f"Missing required environment variable: {joined}")
    return default


def _safe_json(response):
    try:
        return response.json()
    except ValueError:
        return None


def _get_post_url():
    explicit_url = _get_env("POST_URL")
    if explicit_url:
        return explicit_url
    region = _get_env("OCI_REGION", default=DEFAULT_REGION)
    return f"https://iaas.{region}.oraclecloud.com/20160918/instances/"


def fill_payload(cfg):
    cfg["metadata"]["ssh_authorized_keys"] = _get_env("VM_SSH", required=True)
    cfg["compartmentId"] = _get_env("VM_COMPARTMENT", required=True)
    cfg["displayName"] = _get_env("VM_NAME", required=True)
    cfg["availabilityDomain"] = _get_env("VM_DOMAIN", required=True)
    cfg["sourceDetails"]["imageId"] = _get_env("VM_BOOT_IMAGE", required=True)
    cfg["createVnicDetails"]["subnetId"] = _get_env("VM_SUBNET", required=True)

    cpu = int(_get_env("VM_CPU_COUNT", required=True))
    mem_str = _get_env("VM_MEMORY_GB")
    memory_gb = int(mem_str) if mem_str is not None else cpu * MEMORY_PER_CPU
    cfg["shapeConfig"]["ocpus"] = cpu
    cfg["shapeConfig"]["memoryInGBs"] = memory_gb

    boot_vol_size = _get_env("VM_BOOT_VOL_SIZE")
    if boot_vol_size is not None:
        cfg["sourceDetails"]["bootVolumeSizeInGBs"] = int(boot_vol_size)
    else:
        cfg["sourceDetails"].pop("bootVolumeSizeInGBs", None)

    boot_vol_vpus = _get_env("VM_BOOT_VOL_VPUS")
    if boot_vol_vpus is not None:
        cfg["sourceDetails"]["bootVolumeVpusPerGB"] = int(boot_vol_vpus)
    else:
        cfg["sourceDetails"].pop("bootVolumeVpusPerGB", None)

    return cfg


def should_notify(response):
    if 200 <= response.status_code < 300:
        return True

    body = _safe_json(response)
    if isinstance(body, dict):
        code = body.get("code")
        message = str(body.get("message", ""))
        if code in IGNORED_ERROR_CODES:
            return False
        if (
            code == "InternalError"
            and OUT_OF_CAPACITY_SUBSTRING in message.lower()
        ):
            return False

    return True


def build_notification_content(response, schedule_status=None):
    body = _safe_json(response)
    if body is not None:
        formatted_body = json.dumps(body, indent=2)
    else:
        formatted_body = response.text

    if 200 <= response.status_code < 300:
        info = body if isinstance(body, dict) else {}
        display_name = info.get("displayName") or _get_env("VM_NAME", default="unknown")
        shape_cfg = info.get("shapeConfig") if isinstance(info.get("shapeConfig"), dict) else {}
        subject = f"[OCI-Cron] VM created: {display_name}"
        lines = [
            "OCI-Cron successfully launched an instance!",
            "",
            f"Name: {display_name}",
            f"ID: {info.get('id', 'N/A')}",
            f"State: {info.get('lifecycleState', 'N/A')}",
            f"Shape: {info.get('shape', 'N/A')}",
            f"OCPUs: {shape_cfg.get('ocpus', 'N/A')}",
            f"Memory (GB): {shape_cfg.get('memoryInGBs', 'N/A')}",
            f"Availability Domain: {info.get('availabilityDomain', 'N/A')}",
        ]
        if schedule_status:
            lines.append(f"Auto-stop: {schedule_status}")
        lines.extend(["", "Full response:", formatted_body])
        return subject, "\n".join(lines)

    subject = f"[OCI-Cron] Unexpected response (HTTP {response.status_code})"
    lines = [
        f"HTTP Status: {response.status_code}",
    ]
    if isinstance(body, dict):
        if "code" in body:
            lines.append(f"OCI Code: {body.get('code')}")
        if "message" in body:
            lines.append(f"OCI Message: {body.get('message')}")
    lines.extend(["", "Full response:", formatted_body])
    return subject, "\n".join(lines)


def send_resend(subject, text_body):
    api_key = _get_env("RESEND_API_KEY")
    to_raw = _get_env("RESEND_TO")
    if not api_key or not to_raw:
        return None

    recipients = [addr.strip() for addr in to_raw.split(",") if addr.strip()]
    if not recipients:
        return None

    from_addr = _get_env("RESEND_FROM", default=DEFAULT_RESEND_FROM)
    try:
        res = requests.post(
            RESEND_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "from": from_addr,
                "to": recipients,
                "subject": subject,
                "text": text_body,
            },
            timeout=NOTIF_TIMEOUT,
        )
        print(f"Resend notification status={res.status_code} body={res.text}")
        return res
    except requests.RequestException as exc:
        print(f"Resend notification failed: {exc}")
        return None


def send_telegram(subject, text_body):
    token = _get_env("TELEGRAM_TOKEN")
    chat_id = _get_env("TELEGRAM_CHAT")
    if not token or not chat_id:
        return None

    escaped_subject = html.escape(subject)
    escaped_body = html.escape(text_body)
    prefix = f"<b>{escaped_subject}</b>\n<pre>"
    suffix = "</pre>"
    trunc_marker = "\n... (truncated)"
    max_body_len = TELEGRAM_MAX_LEN - len(prefix) - len(suffix)

    if len(escaped_body) > max_body_len:
        cut = max(0, max_body_len - len(trunc_marker))
        escaped_body = escaped_body[:cut]
        # Avoid slicing in the middle of an HTML entity (e.g. &quot; -> &qu)
        last_amp = escaped_body.rfind("&")
        if last_amp != -1 and ";" not in escaped_body[last_amp:]:
            escaped_body = escaped_body[:last_amp]
        escaped_body += trunc_marker

    message = f"{prefix}{escaped_body}{suffix}"
    url = f"https://api.telegram.org/bot{token}/sendMessage"

    try:
        res = requests.post(
            url,
            json={
                "chat_id": chat_id,
                "text": message,
                "parse_mode": "HTML",
            },
            timeout=NOTIF_TIMEOUT,
        )
        print(f"Telegram notification status={res.status_code} body={res.text}")
        return res
    except requests.RequestException as exc:
        print(f"Telegram notification failed: {exc}")
        return None


def stop_schedule():
    schedule_name = _get_env("SCHEDULE_NAME")
    if not schedule_name:
        return None

    schedule_group = _get_env("SCHEDULE_GROUP", default=DEFAULT_SCHEDULE_GROUP)
    action = _get_env("SCHEDULE_ACTION", default="delete").lower()

    try:
        import boto3

        client = boto3.client("scheduler")
        if action == "disable":
            current = client.get_schedule(Name=schedule_name, GroupName=schedule_group)
            params = {k: v for k, v in current.items() if k not in SCHEDULER_READONLY_KEYS}
            params["State"] = "DISABLED"
            client.update_schedule(**params)
            msg = f"Disabled EventBridge schedule '{schedule_name}' (group: {schedule_group})"
        else:
            client.delete_schedule(Name=schedule_name, GroupName=schedule_group)
            msg = f"Deleted EventBridge schedule '{schedule_name}' (group: {schedule_group})"
        print(msg)
        return msg
    except Exception as exc:
        msg = f"Failed to stop schedule '{schedule_name}': {exc}"
        print(msg)
        return msg


def notify(response, schedule_status=None):
    if not should_notify(response):
        return

    print("Got noteworthy response, notifying...")
    subject, text_body = build_notification_content(response, schedule_status=schedule_status)
    send_resend(subject, text_body)
    send_telegram(subject, text_body)


class OCISigner(AuthBase):
    """Minimal OCI HTTP Request Signature (v1) auth for requests."""

    GENERIC_HEADERS = ("date", "(request-target)", "host")
    BODY_HEADERS = ("content-length", "content-type", "x-content-sha256")
    BODY_METHODS = {"put", "post", "patch"}
    VALID_METHODS = {"get", "head", "delete", "put", "post", "patch"}
    SIGNATURE_VERSION = "1"

    def __init__(self, tenancy, user, fingerprint, private_key_content, pass_phrase=None):
        self.api_key = f"{tenancy}/{user}/{fingerprint}"
        key_bytes = (
            private_key_content.encode("utf-8")
            if isinstance(private_key_content, str)
            else private_key_content
        )
        pwd_bytes = (
            pass_phrase.encode("utf-8")
            if isinstance(pass_phrase, str)
            else pass_phrase
        )
        self.private_key = serialization.load_pem_private_key(
            key_bytes, password=pwd_bytes
        )

    def __call__(self, request):
        verb = request.method.lower()
        if verb not in self.VALID_METHODS:
            raise ValueError(f"Unsupported HTTP method for OCI signing: {verb}")

        host = urllib.parse.urlparse(request.url).netloc
        request.headers.setdefault("date", email.utils.formatdate(usegmt=True))
        request.headers.setdefault("host", host)
        request.headers.setdefault("content-type", "application/json")

        sign_body = verb in self.BODY_METHODS
        if sign_body:
            body = request.body or b""
            if isinstance(body, str):
                body = body.encode("utf-8")
            request.headers.setdefault("content-length", str(len(body)))
            if "x-content-sha256" not in request.headers:
                digest = base64.b64encode(hashlib.sha256(body).digest()).decode("utf-8")
                request.headers["x-content-sha256"] = digest
            headers_to_sign = self.GENERIC_HEADERS + self.BODY_HEADERS
        else:
            headers_to_sign = self.GENERIC_HEADERS

        signable_lines = []
        for header in headers_to_sign:
            if header == "(request-target)":
                signable_lines.append(f"(request-target): {verb} {request.path_url}")
            elif header == "host":
                signable_lines.append(f"host: {host}")
            else:
                signable_lines.append(f"{header}: {request.headers[header]}")

        signing_string = "\n".join(signable_lines).encode("ascii")
        signature = base64.b64encode(
            self.private_key.sign(signing_string, padding.PKCS1v15(), hashes.SHA256())
        ).decode("ascii")

        headers_str = " ".join(headers_to_sign)
        request.headers["authorization"] = (
            f'Signature algorithm="rsa-sha256",'
            f'headers="{headers_str}",'
            f'keyId="{self.api_key}",'
            f'signature="{signature}",'
            f'version="{self.SIGNATURE_VERSION}"'
        )
        return request


def handler(event, context):
    print("Starting...")
    key = _get_env("KEY", required=True).replace("\\n", "\n")
    pass_phrase = _get_env("KEY_PASSPHRASE")
    fingerprint = _get_env("KEY_FINGERPRINT", "FINGERPRINT", required=True)
    tenancy = _get_env("TENANCY", "TENACY", required=True)
    user = _get_env("OCI_USER", "USER", required=True)
    post_url = _get_post_url()

    signer = OCISigner(
        tenancy=tenancy,
        user=user,
        fingerprint=fingerprint,
        private_key_content=key,
        pass_phrase=pass_phrase,
    )

    with open(PAYLOAD_FILE, "r", encoding="utf-8") as f:
        payload = json.load(f)

    fill_payload(payload)
    print(f"Sending LaunchInstance request to {post_url}")

    response = requests.post(
        post_url,
        auth=signer,
        json=payload,
        timeout=REQUEST_TIMEOUT,
    )

    body = _safe_json(response)
    print(f"Response status={response.status_code} body={body if body is not None else response.text}")
    schedule_status = None
    if 200 <= response.status_code < 300:
        schedule_status = stop_schedule()
    notify(response, schedule_status=schedule_status)

    return {"statusCode": response.status_code, "body": response.text}
