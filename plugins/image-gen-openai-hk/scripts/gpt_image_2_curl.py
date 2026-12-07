#!/usr/bin/env python
"""Curl-compatible image wrapper for the local Codex plugin.

Text-to-image:
  python gpt_image_2_curl.py "a white siamese cat"

Image edit:
  python gpt_image_2_curl.py "make a product poster" --image ref1.png --image ref2.png

Gemini / nano-banana:
  python gpt_image_2_curl.py "gemini nano-banana, a white siamese cat" --ratio 9:16

Requires OPENAI_HK_IMAGE_KEY, openai-hk_image_key, or a local .env file on each device.
"""
from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
import re
import shlex
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Iterable

DEFAULT_API_BASE = "https://api.openai-hk.com"
PLUGIN_NAME = "image-gen-openai-hk"
ENV_KEYS = ("OPENAI_HK_IMAGE_KEY", "openai-hk_image_key")
REPLICATE_TOKEN = "REPLICATE_API_TOKEN"
REPLICATE_API = "https://api.replicate.com/v1"
REPLICATE_MODEL = "google/nano-banana-2.1"
REPLICATE_RATIOS = {
    "1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9",
    "21:9", "4:1", "1:4", "8:1", "1:8",
}
DEFAULT_GPT_MODEL = "gpt-image-2.5"
DEFAULT_GPT_SIZE = "1024x1024"
DEFAULT_GPT_QUALITY = "medium"
DEFAULT_NANO_MODEL = "nano-banana-2"
DEFAULT_NANO_SIZE = "16x9"
DEFAULT_NANO_QUALITY = "low"
NANO_BANANA_MODELS = {
    "nano-banana",
    "nano-banana-2",
    "nano-banana-2-2k",
    "nano-banana-2-4k",
}
NANO_BANANA_SIZES = {"4x3", "3x4", "16x9", "9x16", "2x3", "3x2"}


def plugin_root() -> Path:
    return Path(__file__).resolve().parents[1]


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip().lstrip("\ufeff")
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def load_env_files() -> None:
    load_env_file(plugin_root() / ".env")
    load_env_file(Path.home() / ".image-gen-openai-hk.env")


def load_api_key() -> str:
    load_env_files()
    for key_name in ENV_KEYS:
        value = os.getenv(key_name)
        if value:
            return value
    raise RuntimeError(
        "No image API key is set. Add openai-hk_image_key=your_key to "
        f"{plugin_root() / '.env'}, add it to {Path.home() / '.image-gen-openai-hk.env'}, "
        "or set OPENAI_HK_IMAGE_KEY."
    )


def load_replicate_token() -> str:
    for path in (plugin_root() / ".env", Path.home() / ".image-gen-openai-hk.env"):
        if os.getenv(REPLICATE_TOKEN):
            break
        load_env_file(path)
        if os.getenv(REPLICATE_TOKEN) == "":
            os.environ.pop(REPLICATE_TOKEN)
    token = os.getenv(REPLICATE_TOKEN)
    if not token:
        raise RuntimeError(f"Add {REPLICATE_TOKEN}=your_token to {plugin_root() / '.env'}.")
    return token


def default_output_dir() -> Path:
    project_name = safe_path_segment(Path.cwd().name or "workspace")
    return Path.home() / "Pictures" / "codex-generated" / PLUGIN_NAME / project_name


def safe_path_segment(text: str) -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", text).strip(" .-")
    return text[:80] or "workspace"


def safe_name(text: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_.-]+", "-", text).strip("-")
    return text[:80] or "image"


def request_json(url: str, api_key: str, payload: dict) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=240) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"OpenAI-HK API error HTTP {exc.code}: {body}") from exc


def multipart_body(fields: dict[str, str], files: Iterable[tuple[str, Path]]) -> tuple[bytes, str]:
    boundary = "----CodexOpenAIHK" + uuid.uuid4().hex
    chunks: list[bytes] = []

    def add(data: str | bytes) -> None:
        chunks.append(data.encode("utf-8") if isinstance(data, str) else data)

    for name, value in fields.items():
        add(f"--{boundary}\r\n")
        add(f'Content-Disposition: form-data; name="{name}"\r\n\r\n')
        add(str(value))
        add("\r\n")

    for field_name, path in files:
        content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        add(f"--{boundary}\r\n")
        add(
            f'Content-Disposition: form-data; name="{field_name}"; filename="{path.name}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        )
        chunks.append(path.read_bytes())
        add("\r\n")

    add(f"--{boundary}--\r\n")
    return b"".join(chunks), boundary


def request_multipart(url: str, api_key: str, fields: dict[str, str], image_paths: list[Path]) -> dict:
    files = [("image[]", path) for path in image_paths]
    body, boundary = multipart_body(fields, files)
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=240) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body_text = exc.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"OpenAI-HK API error HTTP {exc.code}: {body_text}") from exc


def save_b64_image(b64_text: str, output_dir: Path, model: str, index: int) -> Path:
    if "," in b64_text and b64_text.lower().startswith("data:image"):
        b64_text = b64_text.split(",", 1)[1]
    output_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    out = output_dir / f"openai-hk_{safe_name(model)}_{ts}_{index}.png"
    out.write_bytes(base64.b64decode(b64_text))
    return out


def download_url_image(url: str, output_dir: Path, model: str, index: int, provider: str = "openai-hk") -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    suffix = Path(urllib.parse.urlparse(url).path).suffix or ".png"
    out = output_dir / f"{provider}_{safe_name(model)}_{ts}_{index}{suffix}"
    headers = {"Accept": "image/*"} if provider == "replicate" else {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
        "Referer": "https://api.openai-hk.com/",
    }
    req = urllib.request.Request(
        url,
        headers=headers,
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=240) as resp:
        out.write_bytes(resp.read())
    return out


def save_response_images(result: dict, output_dir: Path, model: str, download_url: bool) -> list[Path]:
    saved: list[Path] = []
    for index, item in enumerate(result.get("data") or [], start=1):
        if item.get("b64_json"):
            saved.append(save_b64_image(item["b64_json"], output_dir, model, index))
        elif item.get("url") and download_url:
            saved.append(download_url_image(item["url"], output_dir, model, index))
    return saved


SIZE_BY_RATIO_AND_K = {
    ("1:1", "1k"): "1024x1024",
    ("1:1", "2k"): "2048x2048",
    ("1:1", "4k"): "2880x2880",
    ("16:9", "1k"): "1280x720",
    ("16:9", "2k"): "2048x1152",
    ("16:9", "4k"): "3840x2160",
    ("9:16", "1k"): "720x1280",
    ("9:16", "2k"): "1152x2048",
    ("9:16", "4k"): "2160x3840",
    ("5:4", "1k"): "1040x832",
    ("5:4", "2k"): "2080x1664",
    ("5:4", "4k"): "3200x2560",
    ("4:5", "1k"): "832x1040",
    ("4:5", "2k"): "1664x2080",
    ("4:5", "4k"): "2560x3200",
    ("4:3", "1k"): "1024x768",
    ("4:3", "2k"): "2048x1536",
    ("4:3", "4k"): "3264x2448",
    ("3:4", "1k"): "768x1024",
    ("3:4", "2k"): "1536x2048",
    ("3:4", "4k"): "2448x3264",
    ("3:2", "1k"): "1008x672",
    ("3:2", "2k"): "2064x1376",
    ("3:2", "4k"): "3504x2336",
    ("2:3", "1k"): "672x1008",
    ("2:3", "2k"): "1376x2064",
    ("2:3", "4k"): "2336x3504",
    ("21:9", "1k"): "1344x576",
    ("21:9", "2k"): "2016x864",
    ("21:9", "4k"): "3808x1632",
}

RATIO_ALIASES = {
    "square": "1:1",
    "widescreen": "16:9",
    "story": "9:16",
    "print": "5:4",
    "feed": "4:5",
    "classic": "4:3",
    "vertical": "3:4",
    "photo": "3:2",
    "portrait": "2:3",
    "exclusive": "21:9",
}


def normalize_ratio(value: str) -> str:
    value = value.strip().lower().replace("：", ":").replace("×", "x")
    value = RATIO_ALIASES.get(value, value)
    if re.fullmatch(r"\d+\s*[:x/]\s*\d+", value):
        left, right = re.split(r"[:x/]", value)
        return f"{int(left)}:{int(right)}"
    return value


def normalize_k(value: str) -> str:
    value = value.strip().lower().replace(" ", "")
    if value in {"1", "2", "4"}:
        return value + "k"
    return value


def ratio_to_nano_size(value: str) -> str:
    return normalize_ratio(value).replace(":", "x")


def is_nano_model(model: str | None) -> bool:
    return bool(model and model.strip().lower() in NANO_BANANA_MODELS)


def mentions_nano_banana(text: str) -> bool:
    return bool(re.search(r"\b(?:nano[-\s]?banana|nanobanana|gemini)\b", text, re.IGNORECASE))


def mentions_k_tier(text: str, tier: str) -> bool:
    number = tier.lower().removesuffix("k")
    return bool(re.search(rf"(?<!\w){number}\s*k(?!\w)", text, re.IGNORECASE))


def size_from_ratio_k(ratio: str | None, k: str | None) -> str | None:
    if not ratio and not k:
        return None
    if not ratio or not k:
        raise ValueError("Both --ratio and --k are required when using ratio/K auto sizing.")
    key = (normalize_ratio(ratio), normalize_k(k))
    if key not in SIZE_BY_RATIO_AND_K:
        supported = ", ".join(f"{r} {kk}" for r, kk in sorted(SIZE_BY_RATIO_AND_K))
        raise ValueError(f"Unsupported ratio/K combination: {ratio} {k}. Supported: {supported}")
    return SIZE_BY_RATIO_AND_K[key]


def resolve_provider(args: argparse.Namespace) -> str:
    if args.provider == "replicate" or (args.model or "").strip().lower() == REPLICATE_MODEL:
        if args.nano_banana or args.provider not in {"auto", "replicate"}:
            raise ValueError("Conflicting provider options for Replicate.")
        return "replicate"
    if args.nano_banana:
        return "nano-banana"
    if args.provider != "auto":
        return args.provider
    if is_nano_model(args.model) or mentions_nano_banana(args.prompt):
        return "nano-banana"
    return "gpt-image"


def resolve_model(args: argparse.Namespace, provider: str) -> str:
    requested = args.model.strip().lower() if args.model else None
    if provider == "gpt-image":
        if is_nano_model(requested):
            raise ValueError("A nano-banana model requires --provider nano-banana or --nano-banana.")
        return args.model or DEFAULT_GPT_MODEL

    if requested:
        if requested == "nano-banana":
            return DEFAULT_NANO_MODEL
        if requested in NANO_BANANA_MODELS:
            return requested
        raise ValueError(f"Unsupported nano-banana model: {args.model}")

    k = normalize_k(args.k) if args.k else None
    if k == "4k" or mentions_k_tier(args.prompt, "4k"):
        return "nano-banana-2-4k"
    if k == "2k" or mentions_k_tier(args.prompt, "2k"):
        return "nano-banana-2-2k"
    return DEFAULT_NANO_MODEL


def resolve_quality(args: argparse.Namespace, provider: str) -> str:
    if args.quality:
        return args.quality
    return DEFAULT_NANO_QUALITY if provider == "nano-banana" else DEFAULT_GPT_QUALITY


def resolve_size(args: argparse.Namespace, provider: str) -> str:
    if provider == "nano-banana":
        if args.ratio:
            size = ratio_to_nano_size(args.ratio)
        elif args.size:
            size = ratio_to_nano_size(args.size)
        else:
            size = DEFAULT_NANO_SIZE
        if size not in NANO_BANANA_SIZES:
            supported = ", ".join(sorted(NANO_BANANA_SIZES))
            raise ValueError(f"Unsupported nano-banana size: {size}. Supported: {supported}")
        return size

    resolved = size_from_ratio_k(args.ratio, args.k)
    return resolved or args.size or DEFAULT_GPT_SIZE


def generation_payload(
    provider: str,
    prompt: str,
    model: str,
    size: str,
    quality: str,
    n: int,
    response_format: str,
) -> dict:
    payload = {
        "model": model,
        "prompt": prompt,
        "n": n,
        "size": size,
        "quality": quality,
    }
    if provider == "gpt-image":
        payload["response_format"] = response_format
    return payload


def edit_fields(
    args: argparse.Namespace,
    provider: str,
    model: str,
    size: str,
    quality: str,
    response_format: str,
) -> dict[str, str]:
    fields = {
        "model": model,
        "prompt": args.prompt,
    }
    if provider == "gpt-image":
        fields.update({
            "n": str(args.n),
            "size": size,
            "quality": quality,
            "response_format": response_format,
        })
        return fields

    if args.n != 1:
        fields["n"] = str(args.n)
    if args.size or args.ratio:
        fields["size"] = size
    if args.quality:
        fields["quality"] = quality
    return fields


def quote_for_curl(value: str) -> str:
    if os.name == "nt":
        return '"' + value.replace('"', '\\"') + '"'
    return shlex.quote(value)


class NoReplicateRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def replicate_request(path: str, token: str, body: bytes | None = None, content_type: str = "application/json") -> dict:
    request = urllib.request.Request(
        REPLICATE_API + path,
        data=body,
        headers={"Authorization": f"Bearer {token}", "Content-Type": content_type},
    )
    try:
        with urllib.request.build_opener(NoReplicateRedirect()).open(request, timeout=30) as response:
            value = json.load(response)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Replicate {request.get_method()} failed with HTTP {exc.code}.") from exc
    if not isinstance(value, dict):
        raise RuntimeError("Replicate returned an invalid response.")
    return value


def replicate_https_url(value: object) -> str:
    if isinstance(value, str):
        url = urllib.parse.urlsplit(value)
        if url.scheme == "https" and url.hostname and not url.username and not url.password:
            return value
    raise RuntimeError("Replicate did not return a valid HTTPS image URL.")


def replicate_prediction(input_data: dict, token: str) -> str:
    endpoint = f"/models/{REPLICATE_MODEL}/predictions"
    prediction = replicate_request(endpoint, token, json.dumps({"input": input_data}).encode("utf-8"))
    task_id = prediction.get("id")
    if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", task_id):
        raise RuntimeError("Replicate did not return a valid prediction ID.")

    deadline = time.monotonic() + 600
    while True:
        if prediction.get("id") != task_id:
            raise RuntimeError(f"Replicate returned a different prediction ID while checking {task_id}.")
        status = prediction.get("status")
        if status == "succeeded":
            output = prediction.get("output")
            if isinstance(output, list) and len(output) == 1:
                output = output[0]
            return replicate_https_url(output)
        if status in ("failed", "canceled"):
            raise RuntimeError(f"Replicate prediction {task_id} {status}.")
        if status not in ("starting", "processing"):
            raise RuntimeError(f"Replicate returned an unknown status for prediction {task_id}.")
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Timed out waiting for Replicate prediction {task_id}.")
        time.sleep(5)
        prediction = replicate_request(f"/predictions/{task_id}", token)


def run_replicate(args: argparse.Namespace, output_dir: Path, image_paths: list[Path]) -> int:
    if args.model and args.model.strip().lower() != REPLICATE_MODEL:
        raise ValueError(f"Replicate only supports {REPLICATE_MODEL} in this plugin.")
    if args.quality or args.n != 1 or args.response_format != "url":
        raise ValueError("Replicate produces one URL and does not accept --quality or --response-format b64_json.")
    if args.api_base != DEFAULT_API_BASE:
        raise ValueError("--api-base only applies to OpenAI-HK.")
    if args.ratio and args.size:
        raise ValueError("Use either --ratio or --size for the Replicate aspect ratio.")
    ratio = normalize_ratio(args.ratio or args.size or "16:9")
    resolution = normalize_k(args.k or "2K").upper()
    if ratio not in REPLICATE_RATIOS or resolution not in {"1K", "2K", "4K"}:
        raise ValueError("Replicate requires a supported aspect ratio and a 1K, 2K or 4K resolution.")
    if len(image_paths) > 14 or any(
        mimetypes.guess_type(path.name)[0] not in {"image/png", "image/jpeg", "image/webp"}
        for path in image_paths
    ):
        raise ValueError("Replicate accepts up to 14 PNG, JPEG or WebP reference images.")

    input_data = {"prompt": args.prompt, "aspect_ratio": ratio, "resolution": resolution}
    if args.show_curl:
        if image_paths:
            print("# Upload reference files to /v1/files and use their urls.get values for image_input.")
            input_data["image_input"] = [f"<uploaded-reference-{i}-url>" for i in range(1, len(image_paths) + 1)]
        print(" `\n".join([
            f'curl.exe -X POST "{REPLICATE_API}/models/{REPLICATE_MODEL}/predictions"',
            '  -H "Authorization: Bearer ${env:REPLICATE_API_TOKEN}"',
            '  -H "Content-Type: application/json"',
            "  -d " + quote_for_curl(json.dumps({"input": input_data}, ensure_ascii=False)),
        ]))
        return 0

    token = load_replicate_token()
    if image_paths:
        urls = []
        for path in image_paths:
            body, boundary = multipart_body({}, [("content", path)])
            upload = replicate_request("/files", token, body, f"multipart/form-data; boundary={boundary}")
            urls.append(replicate_https_url(upload.get("urls", {}).get("get")))
        input_data["image_input"] = urls

    url = replicate_prediction(input_data, token)
    paths = [] if args.no_download_url else [str(download_url_image(url, output_dir, REPLICATE_MODEL, 1, "replicate"))]
    print(json.dumps({
        "success": True, "mode": "edit" if image_paths else "generation",
        "provider": "replicate", "model": REPLICATE_MODEL,
        "ratio": ratio, "resolution": resolution, "paths": paths, "urls": [url],
    }, ensure_ascii=False))
    return 0


def redacted_curl(
    args: argparse.Namespace,
    provider: str,
    resolved_model: str,
    resolved_size: str,
    resolved_quality: str,
    image_paths: list[Path],
) -> str:
    api_base = args.api_base.rstrip("/")
    auth_header = "Authorization: Bearer ${env:OPENAI_HK_IMAGE_KEY}"
    if image_paths:
        fields = edit_fields(args, provider, resolved_model, resolved_size, resolved_quality, args.response_format)
        parts = [
            "curl.exe -X POST " + quote_for_curl(f"{api_base}/v1/images/edits"),
            "  -H " + quote_for_curl(auth_header),
        ]
        parts.extend("  -F " + quote_for_curl(f"{key}={value}") for key, value in fields.items())
        parts.extend("  -F " + quote_for_curl(f"image[]=@{path}") for path in image_paths)
    else:
        payload = generation_payload(
            provider,
            args.prompt,
            resolved_model,
            resolved_size,
            resolved_quality,
            args.n,
            args.response_format,
        )
        parts = [
            "curl.exe -X POST " + quote_for_curl(f"{api_base}/v1/images/generations"),
            "  -H " + quote_for_curl(auth_header),
            "  -H " + quote_for_curl("Content-Type: application/json"),
            "  -d " + quote_for_curl(json.dumps(payload, ensure_ascii=False, separators=(",", ":"))),
        ]
    return " `\n".join(parts)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate/edit images using OpenAI-HK or Replicate.")
    parser.add_argument("prompt", help="Image prompt")
    parser.add_argument("--provider", default="auto", choices=["auto", "gpt-image", "nano-banana", "replicate"], help="Provider preset")
    parser.add_argument("--nano-banana", action="store_true", help="Use the Gemini/nano-banana preset")
    parser.add_argument("--model", help="Model, e.g. gpt-image-2.5, nano-banana-2, nano-banana-2-2k, nano-banana-2-4k")
    parser.add_argument("--api-base", default=DEFAULT_API_BASE, help="API base URL")
    parser.add_argument("--size", help="Image size, e.g. 1024x1024 for gpt-image or 9x16 for nano-banana")
    parser.add_argument("--ratio", help="Optional aspect ratio for auto size lookup, e.g. 16:9, 9:16, 1:1")
    parser.add_argument("--k", help="Optional resolution tier for auto size lookup: 1K, 2K, or 4K")
    parser.add_argument("--quality", help="Quality: low, medium, high, auto")
    parser.add_argument("--n", type=int, default=1, help="Number of images")
    parser.add_argument("--response-format", default="url", choices=["url", "b64_json"], help="API response format")
    parser.add_argument("--output", default=str(default_output_dir()), help="Output directory")
    parser.add_argument("--image", action="append", default=[], help="Reference image path. Repeatable.")
    parser.add_argument("--no-download-url", action="store_true", help="Do not download returned image URLs; only print them.")
    parser.add_argument("--show-curl", action="store_true", help="Print a redacted curl command and exit without calling the API.")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    try:
        output_dir = Path(args.output).expanduser()
        provider = resolve_provider(args)
        image_paths = [Path(path).expanduser() for path in args.image]
        for path in image_paths:
            if not path.is_file():
                raise RuntimeError(f"Reference image not found: {path}")

        if provider == "replicate":
            return run_replicate(args, output_dir, image_paths)

        resolved_model = resolve_model(args, provider)
        resolved_size = resolve_size(args, provider)
        resolved_quality = resolve_quality(args, provider)
        if args.show_curl:
            print(redacted_curl(args, provider, resolved_model, resolved_size, resolved_quality, image_paths))
            return 0

        api_key = load_api_key()
        api_base = args.api_base.rstrip("/")

        if image_paths:
            fields = edit_fields(args, provider, resolved_model, resolved_size, resolved_quality, args.response_format)
            result = request_multipart(f"{api_base}/v1/images/edits", api_key, fields, image_paths)
            mode = "edit"
        else:
            payload = generation_payload(
                provider,
                args.prompt,
                resolved_model,
                resolved_size,
                resolved_quality,
                args.n,
                args.response_format,
            )
            result = request_json(f"{api_base}/v1/images/generations", api_key, payload)
            mode = "generation"

        saved = save_response_images(result, output_dir, resolved_model, download_url=not args.no_download_url)
        urls = [item.get("url") for item in (result.get("data") or []) if item.get("url")]
        print(json.dumps({
            "success": True,
            "mode": mode,
            "provider": provider,
            "model": resolved_model,
            "size": resolved_size,
            "quality": resolved_quality,
            "paths": [str(path) for path in saved],
            "urls": urls,
            "usage": result.get("usage"),
        }, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
