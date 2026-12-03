import json
import logging
import os

import requests

from config import ROUTE_INDUSTRY_VERTICALS, TAM_US_STATES, TAM_CA_PROVINCES

logger = logging.getLogger(__name__)

# In-memory L1 cache (within process lifetime)
_memory_cache: dict = {}


# ---------------------------------------------------------------------------
# Serper.dev — broad Google search for company firmographics
# ---------------------------------------------------------------------------

def _serper_search(company_name: str) -> str:
    """
    Search Google via Serper for company revenue, employees, and website.
    Returns concatenated snippets from top 10 results + Knowledge Graph.
    """
    api_key = os.environ.get("SERPER_API_KEY", "")
    if not api_key:
        logger.warning("SERPER_API_KEY not set — skipping enrichment")
        return ""

    try:
        resp = requests.post(
            "https://google.serper.dev/search",
            json={"q": f'"{company_name}" company revenue employees website', "num": 10},
            headers={
                "X-API-KEY": api_key,
                "Content-Type": "application/json",
            },
            timeout=10,
        )
        if resp.status_code != 200:
            return ""

        data = resp.json()
        parts = []

        # Knowledge Graph — best structured data when Google recognizes the company
        kg = data.get("knowledgeGraph", {})
        if kg:
            parts.append(f"{kg.get('title', '')} — {kg.get('description', '')}")
            for attr, val in kg.get("attributes", {}).items():
                parts.append(f"{attr}: {val}")

        # Top 10 organic result snippets
        for r in data.get("organic", []):
            title = r.get("title", "")
            snippet = r.get("snippet", "")
            if snippet:
                parts.append(f"{title}: {snippet}")

        return "\n".join(parts)

    except Exception:
        logger.debug(f"Serper search failed for: {company_name}")
    return ""


# ---------------------------------------------------------------------------
# GPT extraction
# ---------------------------------------------------------------------------

_ESTIMATE_FROM_ARTICLE_PROMPT = """Extract what you can about "{company_name}" from this press release.

Article:
{article_content}

Pull location from datelines (e.g. "SEATTLE, WA —"), HQ mentions, or where the company operates.
Estimate revenue and headcount from funding size, facility scale, growth language, and industry norms.
Prefix estimates with "est.". You MUST give a best-guess estimate for employees and revenue even with little to go on (use company stage, funding, store/retail footprint, product category, and industry norms). Never write null, "unknown", or "string" for those fields.

Reply ONLY with this JSON:
{{
  "hq_city": "string or null",
  "hq_state_or_province": "2-letter code or null",
  "hq_country": "US or Canada or other or null",
  "employee_count": e.g. "42", "50-200", "est. 20-50", or null if no basis,
  "employee_count_est": integer best estimate, or null if no basis,
  "estimated_revenue": e.g. "$8M", "est. $3M-$5M", or null if no basis,
  "revenue_millions_est": number in millions, or null if no basis,
  "website": "https://..." or null,
  "industry": one-line description or null
}}"""


_EXTRACT_PROMPT = """You are extracting firmographic data about "{company_name}" from these Google search results.

Search results:
{snippet}

Rules:
- employee_count: exact figure if found e.g. "42", "50-200". If not found, estimate from revenue, funding, or company stage and prefix with "est.". null only if there is no basis at all.
- employee_count_est: integer best estimate (midpoint if range), or null with employee_count.
- estimated_revenue: exact figure if found e.g. "$8M". If not found, estimate from headcount or funding and prefix with "est.". null only if there is no basis at all.
- revenue_millions_est: number in millions, or null with estimated_revenue.
- Never write "unknown", "not disclosed", or "string" — use null.
- website: the company's official homepage URL (not LinkedIn, not news articles). Extract from search results.
- hq_city, hq_state_or_province (2-letter code), hq_country ("US", "Canada", or "other")
- industry: one-line description

Reply ONLY with this JSON:
{{
  "hq_city": "string or null",
  "hq_state_or_province": "2-letter code or null",
  "hq_country": "US or Canada or other or null",
  "employee_count": e.g. "42", "50-200", "est. 20-50", or null if no basis,
  "employee_count_est": integer best estimate, or null if no basis,
  "estimated_revenue": e.g. "$8M", "est. $3M-$5M", or null if no basis,
  "revenue_millions_est": number in millions, or null if no basis,
  "website": "https://..." or null,
  "industry": one-line description or null
}}"""


_JUNK_VALUES = {"", "string", "unknown", "not disclosed", "undisclosed", "n/a", "na", "null", "none", "-", "—"}


def _clean_enrichment(result: dict) -> dict:
    """
    Normalize GPT junk ("unknown", "string", "not disclosed") to None. A numeric
    estimate without a supporting figure is dropped too — older prompts made GPT
    fill in defaults (25 employees / $3M) that scored as a perfect size fit.
    """
    result = dict(result)
    for key in ("employee_count", "estimated_revenue", "website", "industry",
                "hq_city", "hq_state_or_province", "hq_country"):
        val = result.get(key)
        if val is not None and str(val).strip().lower() in _JUNK_VALUES:
            result[key] = None
    for text_key in ("employee_count", "estimated_revenue"):
        val = result.get(text_key)
        if val is not None and not any(ch.isdigit() for ch in str(val)):
            result[text_key] = None
    for text_key, num_key in (("employee_count", "employee_count_est"), ("estimated_revenue", "revenue_millions_est")):
        try:
            num = float(result.get(num_key)) if result.get(num_key) is not None else None
        except (TypeError, ValueError):
            num = None
        if result.get(text_key) is None or num is None or num <= 0:
            num = None
        result[num_key] = num
    return result


def _estimate_from_article(company_name: str, article_content: str) -> dict | None:
    """Estimate firmographics from article text when Serper returns nothing."""
    try:
        from openai import OpenAI
        client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
        resp = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": _ESTIMATE_FROM_ARTICLE_PROMPT.format(
                company_name=company_name,
                article_content=article_content[:3000],
            )}],
            response_format={"type": "json_object"},
            temperature=0,
            max_tokens=200,
        )
        return json.loads(resp.choices[0].message.content)
    except Exception:
        logger.debug(f"Article-based estimation failed for: {company_name}")
        return None


def _extract_with_gpt(company_name: str, snippet: str) -> dict | None:
    try:
        from openai import OpenAI
        client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
        resp = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": _EXTRACT_PROMPT.format(
                company_name=company_name,
                snippet=snippet,
            )}],
            response_format={"type": "json_object"},
            temperature=0,
            max_tokens=200,
        )
        return json.loads(resp.choices[0].message.content)
    except Exception:
        logger.exception(f"GPT extraction failed for: {company_name}")
        return None


# ---------------------------------------------------------------------------
# Firmographics scoring
# ---------------------------------------------------------------------------

_ROUTE_THRESHOLD = 7   # erp_likelihood must be >= this to route
_MAX_EMPLOYEES   = 150
_MAX_REVENUE_M   = 50.0


def _firmographics_score(enrichment: dict) -> tuple[float, str | None]:
    """
    Score 0.0–10.0 based on how well the company fits the target profile.
    Returns (score, exclusion_reason).

    Employee component (0–5 pts):
      10–50   → 5.0  sweet spot
      51–100  → 4.5
      101–150 → 3.5
      <10     → 3.0
      unknown → 3.5
      >150    → EXCLUDED

    Revenue component (0–5 pts):
      $1M–$15M  → 5.0
      $15M–$30M → 4.0
      $30M–$50M → 3.0
      >$50M est → 2.0  (unconfirmed revenue is never excluded)
      <$1M      → 2.5
      unknown   → 3.5
      >$50M     → EXCLUDED (confirmed figures only)
    """
    emp = enrichment.get("employee_count_est")
    rev = enrichment.get("revenue_millions_est")
    rev_confirmed = not str(enrichment.get("estimated_revenue") or "est.").strip().lower().startswith("est")

    if emp is not None and emp > _MAX_EMPLOYEES:
        return 0.0, f"employee count too high (~{emp:.0f})"
    if rev is not None and rev > _MAX_REVENUE_M and rev_confirmed:
        return 0.0, f"revenue too high (~${rev:.0f}M)"

    if emp is None:
        emp_score = 3.5
    elif emp <= 9:
        emp_score = 3.0
    elif emp <= 50:
        emp_score = 5.0
    elif emp <= 100:
        emp_score = 4.5
    else:
        emp_score = 3.5

    if rev is None:
        rev_score = 3.5
    elif rev < 1:
        rev_score = 2.5
    elif rev <= 15:
        rev_score = 5.0
    elif rev <= 30:
        rev_score = 4.0
    elif rev <= 50:
        rev_score = 3.0
    else:
        rev_score = 2.0

    return emp_score + rev_score, None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _fill_missing_size(result: dict, company_name: str, article_content: str) -> dict:
    """
    Guarantee an estimate for employees and revenue so a lead never shows "Unknown".
    Order: article-based GPT estimate -> derive one from the other -> labeled fallback range.
    Fallback ranges carry no numeric estimate, so they score neutral rather than as a perfect fit.
    """
    def missing():
        return result.get("employee_count") is None or result.get("estimated_revenue") is None

    if missing() and article_content:
        estimate = _estimate_from_article(company_name, article_content)
        if estimate:
            estimate = _clean_enrichment(estimate)
            for text_key, num_key in (("employee_count", "employee_count_est"), ("estimated_revenue", "revenue_millions_est")):
                if result.get(text_key) is None and estimate.get(text_key) is not None:
                    result[text_key], result[num_key] = estimate.get(text_key), estimate.get(num_key)
            for key in ("hq_city", "hq_state_or_province", "hq_country", "website", "industry"):
                if not result.get(key) and estimate.get(key):
                    result[key] = estimate[key]

    # ~ $200K revenue per employee is typical for small product companies
    emp, rev = result.get("employee_count_est"), result.get("revenue_millions_est")
    if result.get("estimated_revenue") is None and emp:
        result["revenue_millions_est"] = round(emp * 0.2, 1)
        result["estimated_revenue"] = f"est. ${result['revenue_millions_est']:g}M"
    if result.get("employee_count") is None and rev:
        result["employee_count_est"] = max(1, round(rev / 0.2))
        result["employee_count"] = f"est. {result['employee_count_est']}"

    if result.get("employee_count") is None:
        result["employee_count"], result["employee_count_est"] = "est. 10-50 (no public data)", None
    if result.get("estimated_revenue") is None:
        result["estimated_revenue"], result["revenue_millions_est"] = "est. $2M-$10M (no public data)", None
    return result


def enrich_company(company_name: str, article_content: str = "") -> dict | None:
    """
    Look up company firmographics via Serper + GPT, then fill any missing size
    fields with estimates (see _fill_missing_size).
    L1: in-memory cache (process lifetime).
    L2: Postgres company_cache table (persists across deploys).
    """
    if not company_name:
        return None

    cache_key = company_name.strip().lower()
    result = None

    # L1: in-memory
    if cache_key in _memory_cache:
        logger.info(f"Cache hit (memory) for '{company_name}'")
        result = _clean_enrichment(_memory_cache[cache_key])

    # L2: database
    if result is None:
        try:
            from db import get_cached_company
            cached = get_cached_company(cache_key)
            if cached:
                logger.info(f"Cache hit (DB) for '{company_name}'")
                result = _clean_enrichment(cached)
        except Exception:
            logger.debug("DB cache lookup failed", exc_info=True)

    if result is None:
        snippet = _serper_search(company_name)
        if snippet:
            logger.info(f"Serper data for '{company_name}': {snippet[:120]}")
            result = _extract_with_gpt(company_name, snippet)
        elif article_content:
            logger.info(f"No Serper data for '{company_name}' — estimating from article content")
            result = _estimate_from_article(company_name, article_content)
        else:
            logger.info(f"No Serper data for '{company_name}' and no article content — skipping enrichment")
            return None
        if result is None:
            return None
        result = _clean_enrichment(result)

    before = (result.get("employee_count"), result.get("estimated_revenue"))
    result = _fill_missing_size(result, company_name, article_content)

    if cache_key not in _memory_cache or before != (result.get("employee_count"), result.get("estimated_revenue")):
        _memory_cache[cache_key] = result
        try:
            from db import set_cached_company as _set
            _set(cache_key, result)
        except Exception:
            logger.debug("DB cache write failed", exc_info=True)

    logger.info(
        f"Enriched '{company_name}': "
        f"{result.get('hq_city')}, {result.get('hq_state_or_province')}, {result.get('hq_country')} | "
        f"employees={result.get('employee_count')} | rev={result.get('estimated_revenue')}"
    )
    return result


def is_target_vertical(classification: dict) -> bool:
    vertical = (classification.get("industry_vertical") or "").strip().lower()
    return vertical in ROUTE_INDUSTRY_VERTICALS


def apply_enrichment(classification: dict, enrichment: dict) -> dict:
    """
    Merge enrichment into classification, run dual-score routing decision.

    Routing requires ALL of:
      - industry_vertical is in ROUTE_INDUSTRY_VERTICALS
      - in_tam_geography is True
      - at least one ERP signal
      - not hard-excluded (employees <= 150 AND confirmed revenue <= $50M)
      - erp_likelihood >= _ROUTE_THRESHOLD and firmographics_score >= 5.0
    """
    updated = classification.copy()
    updated["enrichment"] = enrichment

    # Location merge — only fill gaps, never override Stage 1 classifier
    hq_state   = enrichment.get("hq_state_or_province")
    hq_country = enrichment.get("hq_country")

    original_location = classification.get("location") or {}
    original_state    = original_location.get("state_or_province")
    original_country  = original_location.get("country")

    if not original_state or not original_country:
        merged_state   = original_state or hq_state
        merged_country = original_country or hq_country
        merged_city    = original_location.get("city") or enrichment.get("hq_city")

        if merged_state or merged_country:
            updated["location"] = {
                "city": merged_city,
                "state_or_province": merged_state,
                "country": merged_country,
            }
            if merged_state and merged_country:
                in_us_tam = merged_country == "US" and merged_state in TAM_US_STATES
                in_ca_tam = merged_country == "Canada" and merged_state in TAM_CA_PROVINCES
                updated["in_tam_geography"] = in_us_tam or in_ca_tam

    rev = enrichment.get("estimated_revenue")
    if rev and updated.get("revenue_estimate") in (None, "unknown", ""):
        updated["revenue_estimate"] = rev

    firmographics_score, exclusion_reason = _firmographics_score(enrichment)

    if exclusion_reason:
        updated["should_route"]        = False
        updated["exclusion_reason"]    = exclusion_reason
        updated["firmographics_score"] = 0.0
        logger.info(f"Hard excluded '{classification.get('company_name')}': {exclusion_reason}")
        return updated

    erp_likelihood      = int(classification.get("erp_likelihood") or 0)
    updated["firmographics_score"] = round(firmographics_score, 1)
    updated["erp_likelihood"]      = erp_likelihood

    geo_ok  = updated.get("in_tam_geography")
    signals = updated.get("erp_signals") or []

    if not is_target_vertical(classification):
        updated["exclusion_reason"] = f"industry not targeted ({classification.get('industry_vertical')})"

    updated["should_route"] = bool(
        is_target_vertical(classification)
        and geo_ok is True
        and len(signals) > 0
        and erp_likelihood >= _ROUTE_THRESHOLD
        and firmographics_score >= 5.0
    )

    logger.info(
        f"Scored '{classification.get('company_name')}': "
        f"erp_likelihood={erp_likelihood}/10 | firmographics={firmographics_score:.1f} "
        f"| geo={geo_ok} | route={'YES' if updated['should_route'] else 'NO'}"
    )
    return updated
