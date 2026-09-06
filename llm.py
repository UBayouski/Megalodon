"""One classification call per document. Backends: `claude -p` (subscription) or the Anthropic SDK (API key)."""
from __future__ import annotations

import json
import shutil
import subprocess

from common import Category

SCHEMA = {
    "type": "object",
    "properties": {
        "doc_date": {
            "type": ["string", "null"],
            "description": "Main date of the document as YYYY-MM-DD; YYYY-MM or YYYY if only partly known; null if none.",
        },
        "doc_type": {
            "type": "string",
            "description": "One or two lowercase words: invoice, receipt, contract, letter, statement, report, form, certificate, policy, manual, notice, other.",
        },
        "title": {"type": "string",
                  "description": "What the document is, at most 6 words, no dates and no party names (those are stored separately). E.g. 'oil change invoice', 'dental filling bill'."},
        "parties": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Organisations or people the document is from or to, most important first. Empty if none.",
        },
        "summary": {
            "type": "string",
            "description": "Two to four sentences. Use plain everyday vocabulary a person would type when searching for this document, even if the document itself uses formal or technical terms.",
        },
        "keywords": {
            "type": "array",
            "items": {"type": "string"},
            "description": "8 to 15 search terms and synonyms, including everyday names for things the document calls formally (e.g. 'oil change' for 'lubrication service'), identifiers, model names, amounts.",
        },
        "language": {"type": "string", "description": "ISO 639-1 code of the document's main language."},
        "category": {
            "type": "string",
            "description": "Exact name of the best matching existing category, or the proposed new category name.",
        },
        "category_is_new": {
            "type": "boolean",
            "description": "True only if no existing category fits reasonably. Prefer an existing category.",
        },
        "new_category_description": {
            "type": ["string", "null"],
            "description": "If category_is_new: one line describing what belongs in it. Else null.",
        },
        "confidence": {"type": "number", "description": "0 to 1: how sure you are about the category."},
    },
    "required": [
        "doc_date", "doc_type", "title", "parties", "summary", "keywords", "language",
        "category", "category_is_new", "new_category_description", "confidence",
    ],
    "additionalProperties": False,
}


def build_prompt(text: str, original_name: str, categories: list[Category], max_chars: int) -> str:
    cat_lines = "\n".join(f"- {c.name}: {c.description}" for c in categories) or "- (none yet)"
    body = text if len(text) <= max_chars else text[:max_chars] + "\n\n[... truncated ...]"
    return (
        "You are filing a scanned document into a personal archive. Read the OCR text below and return JSON "
        "matching the schema.\n\n"
        "Existing categories (pick one of these unless nothing fits):\n"
        f"{cat_lines}\n\n"
        "Rules:\n"
        "- Match an existing category whenever it fits reasonably. Only propose a new category when the document "
        "clearly belongs to a kind of thing the list does not cover, and then give it a short general name "
        "(not specific to this one document). Do not stretch a category to cover a clearly different domain: a "
        "pet's vet record is not Medical, a boat's paperwork is not Vehicle. Propose a new category in such cases "
        "and set confidence accordingly.\n"
        "- The summary and keywords are used for keyword search later. Write them in the words a person would "
        "naturally use to look for this document, and include synonyms for any formal or technical terms.\n"
        "- OCR text may contain errors. Infer the intended words where obvious.\n\n"
        f"Original filename: {original_name}\n\n"
        f"Document text:\n{body}\n"
    )


def classify(text: str, original_name: str, categories: list[Category], llm_cfg: dict) -> dict:
    prompt = build_prompt(text, original_name, categories, int(llm_cfg.get("max_chars", 40000)))
    backend = llm_cfg.get("backend", "claude-cli")
    if backend == "anthropic":
        data = _via_anthropic(prompt, llm_cfg)
    elif backend == "claude-cli":
        data = _via_claude_cli(prompt, llm_cfg)
    else:
        raise ValueError(f"unknown llm backend: {backend}")
    return _normalise(data)


def _via_claude_cli(prompt: str, llm_cfg: dict) -> dict:
    exe = shutil.which("claude")
    if not exe:
        raise RuntimeError("claude CLI not found on PATH")
    # No --bare: it skips the credential store and reports "not logged in". Instead strip everything that
    # would bloat the context: MCP servers, settings, CLAUDE.md, built-in tools.
    cmd = [
        exe, "-p", "--output-format", "json", "--tools", "", "--no-session-persistence",
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "",
        "--model", llm_cfg.get("model", "sonnet"), "--json-schema", json.dumps(SCHEMA),
    ]
    last_err = None
    for _ in range(2):
        proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8", timeout=600)
        if proc.returncode != 0:
            last_err = f"claude exited {proc.returncode}: {proc.stderr.strip()[:500]}"
            continue
        try:
            envelope = json.loads(proc.stdout)
        except json.JSONDecodeError as e:
            last_err = f"bad envelope: {e}: {proc.stdout[:300]}"
            continue
        if not isinstance(envelope, dict):
            last_err = f"unexpected envelope: {proc.stdout[:300]}"
            continue
        if envelope.get("is_error"):
            last_err = f"claude error: {str(envelope.get('result'))[:500]}"
            continue
        payload = envelope.get("structured_output")
        if payload is None:
            payload = _extract_json(str(envelope.get("result", "")))
        if isinstance(payload, dict):
            return payload
        last_err = f"no JSON in result: {str(envelope)[:300]}"
    raise RuntimeError(last_err or "classification failed")


def _via_anthropic(prompt: str, llm_cfg: dict) -> dict:
    from anthropic import Anthropic

    client = Anthropic()
    resp = client.messages.create(
        model=llm_cfg.get("anthropic_model", "claude-opus-5"),
        max_tokens=4096,
        messages=[{"role": "user", "content": prompt}],
        output_config={"format": {"type": "json_schema", "schema": SCHEMA}},
    )
    if resp.stop_reason == "refusal":
        raise RuntimeError("model refused to classify this document")
    text = next(b.text for b in resp.content if b.type == "text")
    return json.loads(text)


def _extract_json(s: str) -> dict | None:
    start, end = s.find("{"), s.rfind("}")
    if start == -1 or end == -1:
        return None
    try:
        return json.loads(s[start:end + 1])
    except json.JSONDecodeError:
        return None


def _normalise(d: dict) -> dict:
    d = dict(d)
    d["parties"] = [str(p).strip() for p in (d.get("parties") or []) if str(p).strip()]
    d["keywords"] = [str(k).strip() for k in (d.get("keywords") or []) if str(k).strip()]
    d["category"] = (d.get("category") or "").strip()
    d["confidence"] = float(d.get("confidence") or 0.0)
    d["doc_date"] = d.get("doc_date") or None
    d["doc_type"] = (d.get("doc_type") or "document").strip().lower()
    d["title"] = (d.get("title") or "").strip()
    return d
