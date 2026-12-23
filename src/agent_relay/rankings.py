"""Public model names and explicit, all-or-nothing benchmark downloads."""
import json
import math
import os
import re
from urllib import request, parse, error

AA = "https://artificialanalysis.ai/api/v2/language/models/free"
LEGACY = "https://artificialanalysis.ai/api/v2/data/llms/models"
CREDIT = "Artificial Analysis (https://artificialanalysis.ai/)"
GROUPS = (("deepseek-reasoner", "deepseek-r1", "ds"),
          ("deepseek-chat", "deepseek-v3"), ("kimi-k2-thinking", "kimi"))


def key(name):
    name = str(name or "").strip().casefold().rsplit("/", 1)[-1]
    name = re.sub(r"[-_. ]20\d\d[-_.]?\d\d[-_.]?\d\d$", "", name)
    return re.sub(r"[\W_]+", "", name)


def aliases(raw):
    if not isinstance(raw, dict) or not all(isinstance(v, str) and key(k) and key(v)
                                            for k, v in raw.items()):
        raise ValueError("Expected [aliases] mapping names to model IDs")
    return dict(raw)


def lookup(models, custom=None):
    names = {}
    for mid, entry in models.items():
        for alias in [entry.get("display_name"), *entry.get("aliases", [])]:
            if key(alias):
                names.setdefault(key(alias), mid)
    names.update({key(mid): mid for mid in models})
    for group in GROUPS:
        target = next((names[key(n)] for n in group if key(n) in names), None)
        if target:
            for n in group:
                names.setdefault(key(n), target)
    for alias, target in (custom or {}).items():
        if key(target) in names:
            names[key(alias)] = names[key(target)]
    return names


FIELDS = {
    "overall": ("intelligence_index", "overall"),
    "coding": ("coding_index", "coding", "livecodebench"),
    "reasoning": ("math_index", "reasoning", "gpqa", "gpqa_diamond"),
    "long_context": ("long_context_index", "long_context", "longbench"),
    "writing": ("writing_index", "writing", "writingbench"),
    "multimodal": ("multimodal_index", "multimodal", "mmmu"),
}


def scores(row):
    values = {**row, **(row.get("evaluations") or {})}
    result = {}
    for dim, fields in FIELDS.items():
        for field in fields:
            value = values.get(field)
            if value is None:
                value = values.get("artificial_analysis_" + field)
            if value is None:
                continue
            if type(value) not in (float, int) or not math.isfinite(value) or not 0 <= value <= 100:
                raise ValueError("Invalid benchmark score")
            if field in ("livecodebench", "gpqa", "gpqa_diamond", "longbench", "writingbench", "mmmu") and value <= 1:
                value *= 100
            result[dim] = value
            break
    return result


def _fetch(url, api_key):
    models = {}
    base = parse.urlsplit(url)
    if base.scheme not in ("https", "http") or not base.hostname or base.username or base.password:
        raise ValueError("Expected an HTTP(S) benchmark URL without credentials")
    params = dict(parse.parse_qsl(base.query))
    for page in range(1, 101):
        if page > 1:
            params["page"] = str(page)
            url = base._replace(query=parse.urlencode(params)).geturl()
        req = request.Request(url, headers={"Accept": "application/json"})
        if api_key:
            req.add_unredirected_header("x-api-key", api_key)
        with request.urlopen(req, timeout=15) as response:
            raw = response.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("Oversized benchmark page")
        doc = json.loads(raw)
        rows = doc if isinstance(doc, list) else doc.get("data", doc.get("models"))
        if not isinstance(rows, list) or not rows:
            raise ValueError("Expected a nonempty model list")
        for row in rows:
            model = row.get("slug") or row.get("name") or row.get("model") or row.get("id")
            if not isinstance(model, str) or not key(model):
                raise ValueError("Missing model identifier")
            points = scores(row)
            if points:
                models.setdefault(model, {}).update(points)
        paging = doc.get("pagination") or {} if isinstance(doc, dict) else {}
        if int(paging.get("page", page)) != page:
            raise ValueError("Unexpected page")
        if not (paging.get("has_more") or int(paging.get("total_pages", page)) > page):
            if not models:
                raise ValueError("No supported scores")
            return models
    raise ValueError("Too many benchmark pages")


def download(source="aa", url=None):
    if source not in ("aa", "url") or (source == "url" and not url):
        raise ValueError("Specify --url for a custom data source")
    endpoint = url or AA
    official = source == "aa" and endpoint in (AA, LEGACY)
    api_key = os.environ.get("ARTIFICIAL_ANALYSIS_API_KEY") if official else None
    if official and not api_key:
        raise ValueError("Set ARTIFICIAL_ANALYSIS_API_KEY to sync. Local snapshot unchanged.")
    try:
        try:
            data = _fetch(endpoint, api_key)
        except error.HTTPError as exc:
            if not official or endpoint != AA or exc.code not in (404, 410):
                raise
            data = _fetch(LEGACY, api_key)
    except (OSError, ValueError, TypeError, AttributeError, OverflowError) as exc:
        raise ValueError(f"Benchmark sync failed ({type(exc).__name__}). Check network, key and data. Local snapshot unchanged.") from None
    return data, CREDIT if official else "Custom URL"
