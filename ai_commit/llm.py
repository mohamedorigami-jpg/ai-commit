"""Provider-agnostic LLM interface for commit message generation."""

import json
import httpx
from . import config

# ── System prompt ──────────────────────────────────────────────────

SYSTEM_PROMPT = """You are a git commit message writer. Your job is to analyse diffs and write clear, structured commit messages.

Rules:
1. Keep the subject line under 72 characters
2. Use the imperative mood ("Add feature" not "Added feature")
3. Explain what changed and why, not how
4. For conventional commits: type(scope): description
   Types: feat, fix, docs, style, refactor, perf, test, ci, chore, revert
5. If the diff is empty, say "No changes detected"
6. Output ONLY the commit message, nothing else
7. If the diff has multiple logical changes, use a subject line + bullet points"""


def build_prompt(diff: str, style: str, branch: str = "", recent_commits: list[str] = None) -> str:
    """Build the user prompt from the diff + context."""
    lines = []

    if branch:
        lines.append(f"Branch: {branch}")

    if recent_commits:
        lines.append("Recent commit style (match this tone):")
        for c in recent_commits[-3:]:
            lines.append(f"  - {c}")

    lines.append(f"\nStyle: {style}")
    lines.append("\nDiff:")
    lines.append(diff)

    return "\n".join(lines)


# ── Provider implementations ──────────────────────────────────────


def _call_openai(cfg: dict, prompt: str, temperature: float = 0.3) -> str:
    """Call an OpenAI-compatible API."""
    base_url = cfg.get("base_url") or "https://api.openai.com/v1"
    api_key = cfg.get("api_key") or ""
    model = cfg.get("model", "gpt-4o-mini")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "temperature": temperature,
        "max_tokens": 600,
    }

    with httpx.Client(timeout=30) as client:
        resp = client.post(f"{base_url}/chat/completions", headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
        content = data["choices"][0]["message"].get("content")
        return (content or "").strip()


def _call_anthropic(cfg: dict, prompt: str, temperature: float = 0.3) -> str:
    """Call Anthropic API."""
    api_key = cfg.get("api_key") or ""
    model = cfg.get("model", "claude-sonnet-4-20250514")

    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "max_tokens": 600,
        "system": SYSTEM_PROMPT,
        "messages": [
            {"role": "user", "content": prompt},
        ],
        "temperature": temperature,
    }

    with httpx.Client(timeout=30) as client:
        resp = client.post("https://api.anthropic.com/v1/messages", headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
        content = data["content"][0].get("text")
        return (content or "").strip()


def _call_ollama(cfg: dict, prompt: str, temperature: float = 0.3) -> str:
    """Call a local Ollama instance."""
    base_url = cfg.get("base_url") or "http://localhost:11434"
    model = cfg.get("model", "llama3.2")

    payload = {
        "model": model,
        "system": SYSTEM_PROMPT,
        "prompt": prompt,
        "stream": False,
        "options": {"temperature": temperature},
    }

    with httpx.Client(timeout=60) as client:
        resp = client.post(f"{base_url}/api/generate", json=payload)
        resp.raise_for_status()
        data = resp.json()
        return data["response"].strip()


# ── Main dispatch ─────────────────────────────────────────────────


def generate_commit_message(diff: str, style: str = "conventional") -> str:
    """Generate a commit message from a diff using configured provider."""
    return generate_commit_messages(diff, style=style, n=1)[0]


def generate_commit_messages(diff: str, style: str = "conventional", n: int = 1) -> list[str]:
    """Generate n distinct commit message candidates.

    Higher-index suggestions use a higher temperature and a variation hint so
    the candidates actually differ instead of being near-duplicates.
    """
    if not diff.strip():
        return ["No changes detected"]

    cfg = config.load()
    branch = ""
    recent: list[str] = []
    try:
        from .git import get_branch_name, get_recent_commits
        branch = get_branch_name()
        recent = get_recent_commits()
    except Exception:
        pass

    provider = cfg.get("provider", "openai")
    base_temp = 0.3
    messages: list[str] = []
    seen: set[str] = set()

    for i in range(n):
        prompt = build_prompt(diff, style, branch=branch, recent_commits=recent)
        if i > 0:
            prompt += (
                f"\n\nNote: this is candidate {i + 1} of {n} for the same diff. "
                "Provide a DIFFERENT commit message with a different angle, "
                "wording, or scope. Do not repeat any previously suggested candidate."
            )
        temperature = min(base_temp + i * 0.35, 1.2)

        try:
            if provider == "anthropic":
                msg = _call_anthropic(cfg, prompt, temperature=temperature)
            elif provider == "ollama":
                msg = _call_ollama(cfg, prompt, temperature=temperature)
            else:
                # Default: treat as OpenAI-compatible
                msg = _call_openai(cfg, prompt, temperature=temperature)
        except httpx.HTTPStatusError as e:
            raise RuntimeError(f"API error ({provider}): {e.response.status_code} {e.response.text[:200]}")
        except httpx.RequestError as e:
            raise RuntimeError(f"Connection error ({provider}): {e}")

        if msg and msg not in seen:
            seen.add(msg)
            messages.append(msg)
        if len(messages) >= n:
            break

    # Dedup may leave us short; top up rather than return fewer than asked.
    if not messages:
        raise RuntimeError(f"Provider returned empty response ({provider}). Check your model name and API key.")
    while len(messages) < n:
        messages.append(messages[-1])
    return messages
