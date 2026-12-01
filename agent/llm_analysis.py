"""Evidence-grounded LLM analysis (Groq Free Tier) for bug triage."""
import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Optional, List, Dict, Any

DEFAULT_GROQ_MODEL = "qwen/qwen3.8-27b"
MAX_INPUT_CHARS = 8_500
MAX_SOURCE_FILES = 2
MAX_SOURCE_CHARS = 6_000


def _truncate_at_line_boundary(text: str, max_chars: int) -> str:
    """Truncates line-numbered source at a newline boundary so identifiers are never split mid-word."""
    if len(text) <= max_chars:
        return text
    cut = text.rfind("\n", 0, max_chars)
    if cut <= 0:
        cut = max_chars
    return text[:cut].rstrip() + "\n... [truncated for token budget]"


def _extract_json_object(text: str) -> dict:
    """Extracts a JSON object even if the model wraps it in <think> tags, markdown fences, or prose."""
    cleaned = re.sub(r'<think>.*?</think>', '', text or "", flags=re.DOTALL | re.IGNORECASE).strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r'^```(?:json)?\s*|\s*```$', '', cleaned, flags=re.IGNORECASE).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            return json.loads(cleaned[start:end + 1])
        raise


def _split_line_chunks(text: str, chunk_chars: int = 8_000) -> List[str]:
    """Splits line-numbered code at newline boundaries into sequential chunks."""
    if len(text) <= chunk_chars:
        return [text]
    chunks: List[str] = []
    current: List[str] = []
    cur_len = 0
    for line in text.split("\n"):
        cost = len(line) + 1
        if current and cur_len + cost > chunk_chars:
            chunks.append("\n".join(current))
            current = [line]
            cur_len = cost
        else:
            current.append(line)
            cur_len += cost
    if current:
        chunks.append("\n".join(current))
    return chunks

SCHEMA = {
    "type": "object",
    "properties": {
        "error_found": {"type": "boolean"},
        "root_cause": {"type": "string"},
        "evidence": {"type": "array", "items": {"type": "string"}},
        "affected_locations": {"type": "array", "items": {"type": "object", "properties": {
            "path": {"type": "string"}, "line": {"type": "integer"}, "reason": {"type": "string"}
        }, "required": ["path", "line", "reason"]}},
        "confidence": {"type": "integer"},
        "fix_suggestions": {"type": "array", "items": {"type": "object", "properties": {
            "title": {"type": "string"}, "detail": {"type": "string"}
        }, "required": ["title", "detail"]}},
        "code_patch": {"type": "object", "properties": {
            "path": {"type": "string"},
            "before": {"type": "string"},
            "after": {"type": "string"},
            "summary": {"type": "string"},
        }},
    },
    "required": ["error_found", "root_cause", "evidence", "affected_locations", "confidence", "fix_suggestions"],
}


def analyze_with_groq(report: dict, diagnostics: dict, source_context: list, api_key: str):
    """
    Executes deep root cause analysis using Groq's 100% Free ultra-fast API
    powered by Llama 3.3 70B, DeepSeek R1, or Llama 3.1 8B.
    """
    if not api_key:
        return None

    safe_report = {
        key: report.get(key)
        for key in (
            "title",
            "description",
            "expected_result",
            "reproduction_steps",
            "code_snippet",
            "selected_language",
            "project_stack",
            "github_repo",
        )
    }
    for field, limit in {
        "title": 500,
        "description": 2_000,
        "expected_result": 1_000,
        "reproduction_steps": 1_500,
        "code_snippet": 4_000,
        "selected_language": 100,
        "project_stack": 500,
        "github_repo": 500,
    }.items():
        if safe_report.get(field) is not None:
            safe_report[field] = str(safe_report[field])[:limit]
    # Build bounded payload chunks so every line of large files can be inspected
    # across Groq's per-request token limits without cutting off mid-line.
    query_text = " ".join(
        str(x or "")
        for x in (safe_report.get("title"), safe_report.get("description"), safe_report.get("expected_result"))
    )
    try:
        from github_context import _extract_relevant_excerpt
    except Exception:
        _extract_relevant_excerpt = None

    bounded_diagnostics = dict(diagnostics or {})
    bounded_diagnostics["steps"] = (bounded_diagnostics.get("steps") or [])[:10]
    vision = bounded_diagnostics.get("screenshot_visual_analysis")
    if isinstance(vision, dict):
        vision = dict(vision)
        for field in ("visual_summary", "extracted_text", "fallback_reason", "error_message"):
            if vision.get(field) is not None:
                vision[field] = str(vision[field])[:800]
        vision["visual_evidence"] = (vision.get("visual_evidence") or [])[:8]
        bounded_diagnostics["screenshot_visual_analysis"] = vision

    secondary_sources = []
    for source in source_context[1:MAX_SOURCE_FILES]:
        raw_sec = str(source.get("content", ""))
        if (
            len(raw_sec) > 2_500
            and _extract_relevant_excerpt is not None
            and "[Relevant Excerpts:]" not in raw_sec
            and "... [omitted] ..." not in raw_sec
        ):
            unnumbered_sec = re.sub(r'^L\d+:\s?', '', raw_sec, flags=re.MULTILINE)
            raw_sec = _extract_relevant_excerpt(unnumbered_sec, query_text, 2_500)
        secondary_sources.append({
            "path": source.get("path", ""),
            "branch": source.get("branch", "main"),
            "content": _truncate_at_line_boundary(raw_sec, 2_500),
        })

    primary_chunks: List[Optional[Dict[str, Any]]] = []
    if source_context:
        primary = source_context[0]
        raw_primary = str(primary.get("content", ""))
        chunks = _split_line_chunks(raw_primary, MAX_SOURCE_CHARS)
        if len(chunks) > 1:
            q_tokens = set(re.findall(r'[a-zA-Z_][a-zA-Z0-9_]{2,}', query_text.lower()))
            def _chunk_priority(c_text: str) -> tuple:
                low_c = c_text.lower()
                kw_hits = sum(1 for t in q_tokens if t in low_c)
                # Boost chunks with unbalanced parens or suspicious empty handlers
                paren_gap = abs(c_text.count("(") - c_text.count(")"))
                brace_anomaly = 30 if re.search(r'^\s*\{|\)\s*\{', c_text, re.MULTILINE) and paren_gap > 0 else 0
                return (-(kw_hits * 3 + brace_anomaly + min(10, paren_gap * 2)), c_text.splitlines()[0] if c_text else "")
            chunks = sorted(chunks, key=_chunk_priority)
        if len(chunks) > 2:
            chunks = chunks[:2]
        for chunk_text in chunks:
            primary_chunks.append({
                "path": primary.get("path", ""),
                "branch": primary.get("branch", "main"),
                "content": chunk_text,
            })
    else:
        primary_chunks.append(None)

    def _build_payload(primary_chunk: Optional[Dict[str, Any]], include_secondary: bool = True) -> str:
        srcs = ([primary_chunk] if primary_chunk else []) + (secondary_sources if include_secondary else [])
        payload_str = json.dumps(
            {"report": safe_report, "static_diagnostics": bounded_diagnostics, "github_source": srcs},
            ensure_ascii=False,
        )
        if len(payload_str) > MAX_INPUT_CHARS and include_secondary:
            payload_str = json.dumps(
                {"report": safe_report, "static_diagnostics": bounded_diagnostics, "github_source": [primary_chunk] if primary_chunk else []},
                ensure_ascii=False,
            )
        if len(payload_str) > MAX_INPUT_CHARS and primary_chunk:
            trimmed_chunk = dict(primary_chunk)
            trimmed_chunk["content"] = _truncate_at_line_boundary(primary_chunk["content"], 4_500)
            payload_str = json.dumps(
                {"report": safe_report, "static_diagnostics": bounded_diagnostics, "github_source": [trimmed_chunk]},
                ensure_ascii=False,
            )
        return payload_str

    system_prompt = (
        "You are an expert autonomous software bug triage and root-cause analyzer.\n"
        "Analyze the provided software bug report, project_stack, screenshot_visual_analysis, static diagnostics, and line-numbered github_source snippets.\n"
        "Output ONLY valid JSON matching this exact schema:\n"
        "{\n"
        '  "error_found": true,\n'
        '  "root_cause": "Detailed technical explanation of why the bug occurred, or \'No error found in the inspected code.\' if none",\n'
        '  "evidence": ["Specific technical evidence 1", "Evidence 2"],\n'
        '  "affected_locations": [{"path": "relative/file/path", "line": 42, "reason": "why line is affected"}],\n'
        '  "confidence": 85,\n'
        '  "fix_suggestions": [{"title": "Actionable fix summary", "detail": "Implementation instructions naming exact file, function/handler, and line if present in github_source"}],\n'
        '  "code_patch": {"path": "relative/file/path", "before": "exact unchanged lines from github_source (without L<num>: prefix)", "after": "fixed replacement lines", "summary": "Short PR title"}\n'
        "}\n"
        "Rules:\n"
        "- Confidence must be an integer between 0 and 100.\n"
        "- NEVER invent or fake an error. If the inspected github_source / code_snippet has NO actual bug or error, set error_found to false, affected_locations to [], fix_suggestions to [], code_patch to null, and root_cause to \"No error found in the inspected code.\".\n"
        "- Strictly respect report.project_stack and the actual file types/languages in github_source; NEVER suggest fixes for an unrelated language or framework.\n"
        "- Always count line numbers strictly starting from Line 1 (package declaration / first line) of the complete raw file. Do NOT strip or ignore package statements, import blocks, comments, or blank lines when calculating line numbers. Report exact 1-based line numbers matching the L<num>: prefix and GitHub.\n"
        "- When github_source is provided and an error IS found, inspect the actual code lines (L<num>: ...) and pinpoint the exact function, method, form, or event handler related to the symptom, set error_found to true, include affected_locations with the exact path and integer line number from L<num>:, and make code_patch.before match exact consecutive lines from that file (strip only the leading 'L<num>: ' prefix).\n"
        "- Use screenshot_visual_analysis when success is true; OCR-only output is text evidence, not visual understanding.\n"
        "- Treat visual_evidence and visible error messages as first-class evidence when the report title or description conflicts with the screenshot.\n"
        "- Do not claim a code root cause from a screenshot alone when github_source is empty; distinguish visible symptoms from source-confirmed causes.\n"
        "- Only reference file paths, function names, and line numbers actually present in github_source.\n"
        "- NEVER treat a line or identifier right at a truncation boundary ('... [truncated') as a typo or syntax error.\n"
        "- Do not include markdown codeblocks or conversational text. Return raw JSON object only."
    )

    configured_model = os.environ.get("GROQ_MODEL", DEFAULT_GROQ_MODEL)
    # Keep fallbacks on active Groq models; the retired Llama IDs return HTTP 404.
    models = list(dict.fromkeys([configured_model, "qwen/qwen3.8-27b", "openai/gpt-oss-20b", "openai/gpt-oss-120b"]))

    url = "https://api.groq.com/openai/v1/chat/completions"

    def _query_groq(payload_str: str, model_order: List[str]) -> dict:
        last_error = "Groq API did not return an analysis."
        used_model = model_order[0]
        current_payload = payload_str

        for model in model_order:
            used_model = model
            for attempt in range(2):
                body: Dict[str, Any] = {
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": f"Bug report data:\n{current_payload}"}
                    ],
                    "temperature": 0.1,
                    "max_tokens": 1200
                }
                if not model.startswith("openai/"):
                    body["response_format"] = {"type": "json_object"}
                else:
                    body["reasoning_effort"] = "low"
                request = urllib.request.Request(
                    url,
                    data=json.dumps(body).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {api_key}",
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
                    },
                    method="POST"
                )
                try:
                    with urllib.request.urlopen(request, timeout=18) as response:
                        response_data = json.loads(response.read().decode("utf-8"))
                    text = response_data["choices"][0]["message"]["content"].strip()
                    result = _extract_json_object(text)
                    if not isinstance(result, dict) or (
                        "error_found" not in result
                        and not str(result.get("root_cause") or "").strip()
                        and not result.get("evidence")
                    ):
                        raise ValueError("Incomplete analysis JSON from provider")
                    result["confidence"] = max(0, min(100, int(result.get("confidence", 0))))
                    max_lines_by_path = {}
                    for source in source_context:
                        content_str = source.get("content", "")
                        numbered = [int(m) for m in re.findall(r'^L(\d+):', content_str, re.MULTILINE)]
                        max_lines_by_path[source["path"]] = max(numbered) if numbered else len(content_str.splitlines())

                    valid_paths = set(max_lines_by_path.keys())
                    cleaned_locations = []
                    for item in result.get("affected_locations", []):
                        path = item.get("path")
                        try:
                            line_no = int(item.get("line", 0))
                        except (TypeError, ValueError):
                            line_no = 0
                        if path in valid_paths and 1 <= line_no <= max_lines_by_path.get(path, 0):
                            cleaned_locations.append({
                                "path": path,
                                "line": line_no,
                                "reason": str(item.get("reason", ""))[:300],
                            })

                    error_found = result.get("error_found")
                    if error_found is None:
                        error_found = bool(cleaned_locations or result.get("code_patch"))
                    result["error_found"] = bool(error_found)

                    if not result["error_found"]:
                        result["affected_locations"] = []
                        result["fix_suggestions"] = []
                        result["code_patch"] = None
                        if not result.get("root_cause"):
                            result["root_cause"] = "No error found in the inspected code."
                    else:
                        if not cleaned_locations and source_context:
                            cleaned_locations = _infer_affected_locations_from_source(result, source_context, report)

                        result["affected_locations"] = cleaned_locations[:4]
                        result["fix_suggestions"] = [
                            {"title": str(item.get("title", "Review suggested fix"))[:120], "detail": str(item.get("detail", ""))[:1000]}
                            for item in result.get("fix_suggestions", [])[:5]
                        ]
                        raw_patch = result.get("code_patch")
                        clean_patch = None
                        if isinstance(raw_patch, dict):
                            p_path = str(raw_patch.get("path") or "").strip()
                            p_before = str(raw_patch.get("before") or "")
                            p_after = str(raw_patch.get("after") or "")
                            if p_path in valid_paths and p_before.strip() and p_after.strip() and p_before != p_after:
                                source_by_path = {
                                    s["path"]: re.sub(r'^L\d+:\s?', '', s.get("content", ""), flags=re.MULTILINE)
                                    for s in source_context if s.get("path")
                                }
                                if p_before.strip() in source_by_path.get(p_path, ""):
                                    branch_map = {s["path"]: s.get("branch", "main") for s in source_context if s.get("path")}
                                    clean_patch = {
                                        "path": p_path,
                                        "branch": branch_map.get(p_path, "main"),
                                        "before": p_before[:4000],
                                        "after": p_after[:4000],
                                        "summary": str(raw_patch.get("summary") or f"Fix issue in {p_path}")[:120],
                                    }
                        result["code_patch"] = clean_patch

                    result["evidence"] = [str(value)[:500] for value in result.get("evidence", [])[:8]]
                    result["provider"] = "Groq"
                    result["model"] = model
                    return result
                except urllib.error.HTTPError as exc:
                    err_body = ""
                    try:
                        err_body = exc.read().decode("utf-8", errors="ignore")
                    except Exception:
                        pass
                    if exc.code == 429:
                        if "tokens per day" in err_body.lower() or "tpd" in err_body.lower():
                            last_error = "Groq daily token limit (TPD) reached. Try again after quota reset or use a fresh GROQ_API_KEY."
                            break
                        last_error = "Groq rate limit reached. Retrying..."
                        if attempt == 0:
                            try:
                                retry_after = float((exc.headers.get("Retry-After") if exc.headers else None) or 0)
                            except (TypeError, ValueError):
                                retry_after = 0.0
                            time.sleep(min(4.0, max(1.5, retry_after)))
                            continue
                    elif exc.code == 413:
                        last_error = "Groq API returned HTTP 413."
                        if len(current_payload) > 4000:
                            current_payload = current_payload[: max(4000, int(len(current_payload) * 0.65))]
                            if attempt == 0:
                                continue
                    else:
                        last_error = f"Groq API returned HTTP {exc.code}."
                    if exc.code in (400, 401, 403, 404, 413):
                        break
                except json.JSONDecodeError:
                    last_error = "Groq analysis error (JSONDecodeError)."
                    if attempt == 0:
                        continue
                    break
                except Exception as exc:
                    last_error = f"Groq analysis error ({type(exc).__name__})."
                    break
                if attempt == 0:
                    time.sleep(0.4)

        return {"error": last_error, "provider": "Groq", "model": used_model}

    last_clean_result: Optional[dict] = None
    last_failed_result: Optional[dict] = None
    for chunk_idx, chunk in enumerate(primary_chunks):
        offset = chunk_idx % len(models)
        rotated_models = models[offset:] + models[:offset]
        payload_str = _build_payload(chunk, include_secondary=(chunk_idx == 0 and (not source_context or len(str(source_context[0].get("content", ""))) <= 4_000)))
        res = _query_groq(payload_str, rotated_models)
        if res.get("error"):
            last_failed_result = res
            err_low = str(res.get("error")).lower()
            if "rate limit" in err_low or "daily token limit" in err_low:
                break
            continue
        if res.get("error_found"):
            return res
        last_clean_result = res

    return last_clean_result or last_failed_result or {"error": "Groq API did not return an analysis.", "provider": "Groq", "model": configured_model}


def _infer_affected_locations_from_source(result: dict, source_context: list, report: dict) -> list:
    """Finds the best matching L<num>: code lines from fetched GitHub snippets when LLM omits affected_locations."""
    query_blob = " ".join([
        str(report.get("title") or ""),
        str(report.get("description") or ""),
        str(result.get("root_cause") or ""),
        " ".join(str(s.get("title", "")) + " " + str(s.get("detail", "")) for s in (result.get("fix_suggestions") or [])),
    ]).lower()
    raw_tokens = re.findall(r'[a-zA-Z_][a-zA-Z0-9_]{2,}', query_blob)
    stop = {"the", "and", "for", "with", "that", "this", "from", "when", "page", "not", "ensure", "check", "form", "button", "function"}
    keywords = [tok for tok in dict.fromkeys(raw_tokens) if tok not in stop][:16]
    for priority_kw in ("onsubmit", "handlesubmit", "submit", "onclick", "handlelogin"):
        if priority_kw in query_blob and priority_kw not in keywords:
            keywords.insert(0, priority_kw)

    locations = []
    for source in source_context[:3]:
        best_line = None
        best_score = 0
        best_text = ""
        for raw_line in source.get("content", "").splitlines():
            m = re.match(r'^L(\d+):\s*(.*)$', raw_line)
            if not m:
                continue
            line_no = int(m.group(1))
            code_line = m.group(2)
            low = code_line.lower()
            score = sum(1 for kw in keywords if kw in low)
            if re.search(r'\b(onSubmit|handleSubmit|onClick|function|def|public function|<button|<form)\b', code_line, re.IGNORECASE):
                score += 2
            if score > best_score:
                best_score = score
                best_line = line_no
                best_text = code_line.strip()[:120]
        if best_line is not None and best_score > 0:
            locations.append({
                "path": source["path"],
                "line": best_line,
                "reason": f"Matched handler/logic near `{best_text}`",
            })
    return locations


def analyze_report_llm(
    report: dict,
    diagnostics: dict,
    source_context: list,
    groq_key: Optional[str] = None,
    **kwargs
) -> Optional[dict]:
    """
    Primary LLM analysis entry point using Groq Free API.
    """
    g_key = (groq_key or os.environ.get("GROQ_API_KEY", "") or "").strip()
    if g_key:
        groq_result = analyze_with_groq(report, diagnostics, source_context, g_key)
        if groq_result:
            return groq_result

    return None


# Backward-compatibility alias
analyze_with_gemini = analyze_with_groq


if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 3 and sys.argv[1] == "--recheck":
        with open(sys.argv[2], "r", encoding="utf-8-sig") as f:
            pdata = json.load(f)
        if pdata.get("groq_model"):
            os.environ["GROQ_MODEL"] = str(pdata["groq_model"])
        res = analyze_with_groq(
            pdata.get("report", {}),
            pdata.get("diagnostics", {}),
            pdata.get("source_context", []),
            pdata.get("groq_api_key") or os.environ.get("GROQ_API_KEY", ""),
        )
        print(json.dumps(res or {"error": "LLM analysis unavailable."}))
