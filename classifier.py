import json
import logging
import os
import re

from openai import OpenAI

from config import CLASSIFICATION_SYSTEM_PROMPT, CLASSIFICATION_USER_PROMPT, ERP_SIGNALS

logger = logging.getLogger(__name__)

_NULL_NAMES = {"", "null", "none", "unknown", "n/a", "na"}
_VALID_SIGNALS = {s.lower(): s for s in ERP_SIGNALS}

# Routine public-company disclosures — never leads, skipped before GPT to save cost
_ROUTINE_TITLE_RE = re.compile(
    r"(first|second|third|fourth)[- ]quarter.*(results|earnings)"
    r"|\bQ[1-4]\b.*(results|earnings)"
    r"|(full[- ]year|annual|fiscal).*(results|earnings)"
    r"|earnings (call|release|date)"
    r"|(quarterly|cash|special) dividend|declares.*dividend|distributions? for"
    r"|investor (conference|day)|to (participate|present) (in|at) .*conference"
    r"|trading volume|share repurchase|buyback"
    r"|(nasdaq|nyse|tsx).*(notification|notice|deficiency|compliance)"
    r"|investigation reminder|class action|shareholder (alert|rights)|investors? (should|know)",
    re.IGNORECASE,
)

# Hard rules GPT doesn't reliably follow from the prompt alone
_C_SUITE_RE = re.compile(
    r"\b(CEO|CFO|COO|chief (executive|financial|operating) officer)\b", re.IGNORECASE
)
_GROWTH_RANKING_RE = re.compile(r"\binc\.? ?5000\b|fastest[- ]growing", re.IGNORECASE)

# Backstop for industry tagging: GPT often calls software/biotech "products"
# because the article announces a "product launch". Matched against sub_industry.
_EXCLUDED_INDUSTRY_RE = re.compile(
    r"pharma|biotech|biopharm|drug (discovery|development)|therapeutic|clinical|life sciences"
    r"|medical|medtech|diagnostic|orthodont|dental|healthcare|health care|hospital|surgical"
    r"|\bmining\b|mineral (exploration|processing|extraction)|minerals (production|processing)|rare earth|uranium|oil (and|&) gas|petroleum",
    re.IGNORECASE,
)
_SERVICES_INDUSTRY_RE = re.compile(
    r"software|saas|\bapps?\b|\bAI\b|artificial intelligence|machine learning"
    r"|video gam|mobile gam|online gam|interactive entertainment"
    r"|data analytics|cloud|cybersecurity|fintech|comparison|edtech",
    re.IGNORECASE,
)


def is_routine_disclosure(title: str) -> bool:
    return bool(_ROUTINE_TITLE_RE.search(title or ""))


def _apply_hard_rules(result: dict, article: dict) -> None:
    sub_industry = result.get("sub_industry") or ""
    if result.get("industry_vertical") == "products":
        if _EXCLUDED_INDUSTRY_RE.search(sub_industry):
            result["industry_vertical"] = "excluded"
        elif _SERVICES_INDUSTRY_RE.search(sub_industry):
            result["industry_vertical"] = "services"

    if result.get("industry_vertical") == "excluded":
        return
    text = f"{article.get('title', '')} {article.get('content', '')}"
    signals = result.get("erp_signals") or []
    likelihood = int(result.get("erp_likelihood") or 0)

    if "Leadership Change" in signals:
        if _C_SUITE_RE.search(text):
            result["erp_likelihood"] = 10
        else:
            # Leadership Change is CEO/CFO/COO only
            result["erp_signals"] = [s for s in signals if s != "Leadership Change"]
    elif _GROWTH_RANKING_RE.search(text) and likelihood < 7:
        result["erp_likelihood"] = 7

_client: OpenAI | None = None


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        _client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    return _client


def classify_article(article: dict) -> dict | None:
    """
    Send the article to GPT-4o-mini for ERP signal classification.
    Returns parsed JSON dict, or None on failure.
    Geography and size checks happen downstream in enrichment.
    """
    prompt = CLASSIFICATION_USER_PROMPT.format(
        title=article["title"],
        source=article["source"],
        content=article["content"],
    )

    try:
        response = _get_client().chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": CLASSIFICATION_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            response_format={"type": "json_object"},
            temperature=0,
            max_tokens=600,
        )

        raw = response.choices[0].message.content
        result = json.loads(raw)

        # GPT sometimes returns the string "null" instead of JSON null
        name = str(result.get("company_name") or "").strip()
        result["company_name"] = None if name.lower() in _NULL_NAMES else name

        # Drop signal names GPT invented that aren't in ERP_SIGNALS
        raw_signals = result.get("erp_signals") or []
        result["erp_signals"] = [
            _VALID_SIGNALS[str(s).strip().lower()]
            for s in raw_signals
            if str(s).strip().lower() in _VALID_SIGNALS
        ]
        dropped = [s for s in raw_signals if str(s).strip().lower() not in _VALID_SIGNALS]
        if dropped:
            logger.info(f"Dropped unknown signals {dropped} for: {article['title'][:60]}")

        _apply_hard_rules(result, article)

        likelihood = result.get("erp_likelihood", 0)
        company = result.get("company_name", "?")
        signals = result.get("erp_signals", [])
        reasoning = result.get("likelihood_reasoning", "")

        logger.info(
            f"Classified '{article['title'][:55]}...' "
            f"→ {company} | {result.get('industry_vertical')} | {result.get('signal_stage')} "
            f"| likelihood={likelihood}/10 "
            f"| signals={signals} | {reasoning[:80]}"
        )

        return result

    except json.JSONDecodeError:
        logger.error(f"Bad JSON from classifier for: {article['title'][:60]}")
        return None
    except Exception:
        logger.exception(f"Classifier error for: {article['title'][:60]}")
        return None
