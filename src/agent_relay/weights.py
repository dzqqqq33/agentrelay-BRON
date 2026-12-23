"""Benchmark-driven capability weighting (6 dimensions, temperature Softmax, bounded simplex, dynamic Lead)."""
from datetime import date, datetime, timezone
import os
import json
import math
from pathlib import Path

from . import config, rankings, roles, store

BENCHMARK_CATEGORIES: tuple[str, ...] = (
    "overall",
    "coding",
    "reasoning",
    "long_context",
    "writing",
    "multimodal",
)

DEFAULT_CATEGORY_DESCRIPTIONS: dict[str, str] = {
    "overall": "Balanced general capability across coding, reasoning, long-context, writing, and multimodal tasks (zero-click default)",
    "coding": "Repository-level coding, debugging, refactoring, and software engineering (e.g. SWE-bench Verified, LiveCodeBench)",
    "reasoning": "Formal logic, mathematics, proofs, and multi-step algorithmic analysis (e.g. AIME, GPQA Diamond)",
    "long_context": "Large-codebase synthesis, cross-file recall, and long-document comprehension (e.g. MRCR, RULER)",
    "writing": "Technical specifications, documentation quality, and structured communication (e.g. Chatbot Arena prose)",
    "multimodal": "Diagrams, screenshots, plots, UI inspection, and vision-language understanding (e.g. MMMU, MathVista)",
}

DEFAULT_TEMPERATURE = 10.0
DEFAULT_MIN_WEIGHT = 0.15
DEFAULT_MAX_WEIGHT = 0.80
UNRANKED_FALLBACK_PENALTY = 5.0

# Built-in fallback snapshot (pure public models) used only when neither user nor repo benchmarks.toml is found.
BUILTIN_BENCHMARKS: dict = {
    "meta": {
        "snapshot_date": "2026-12-01",
        "description": "Built-in public model benchmark reference snapshot for relative Softmax weighting.",
        "sources": [
            "SWE-bench Verified",
            "LiveCodeBench",
            "GPQA Diamond",
            "Chatbot Arena",
            "MMMU",
            "Long-Context Suites",
        ],
        "notes": "Refresh anytime via `relay weights update --from-json <path> --output ~/.agent-relay/benchmarks.toml`.",
    },
    "defaults": {
        "focus": "overall",
        "temperature": DEFAULT_TEMPERATURE,
        "min_weight": DEFAULT_MIN_WEIGHT,
        "max_weight": DEFAULT_MAX_WEIGHT,
    },
    "categories": dict(DEFAULT_CATEGORY_DESCRIPTIONS),
    "models": {
        "gpt-5-codex": {
            "provider": "codex",
            "overall": 90.0,
            "coding": 94.0,
            "reasoning": 91.0,
            "long_context": 86.0,
            "writing": 85.0,
            "multimodal": 84.0,
        },
        "gpt-5": {
            "provider": "codex",
            "overall": 90.5,
            "coding": 91.5,
            "reasoning": 90.5,
            "long_context": 87.5,
            "writing": 89.0,
            "multimodal": 90.0,
        },
        "o3": {
            "provider": "codex",
            "overall": 89.0,
            "coding": 91.0,
            "reasoning": 95.0,
            "long_context": 85.0,
            "writing": 84.0,
            "multimodal": 86.0,
        },
        "claude-opus-4-5": {
            "provider": "claude",
            "overall": 91.0,
            "coding": 92.0,
            "reasoning": 90.0,
            "long_context": 89.0,
            "writing": 94.0,
            "multimodal": 88.0,
        },
        "claude-sonnet-4-5": {
            "provider": "claude",
            "overall": 88.5,
            "coding": 90.0,
            "reasoning": 87.5,
            "long_context": 88.0,
            "writing": 92.0,
            "multimodal": 86.0,
        },
        "gemini-2.5-pro": {
            "provider": "gemini",
            "overall": 89.5,
            "coding": 87.0,
            "reasoning": 89.0,
            "long_context": 95.0,
            "writing": 87.0,
            "multimodal": 94.0,
        },
        "deepseek-reasoner": {
            "provider": "deepseek",
            "overall": 86.5,
            "coding": 86.0,
            "reasoning": 92.0,
            "long_context": 83.0,
            "writing": 82.0,
            "multimodal": 76.0,
        },
        "deepseek-chat": {
            "provider": "deepseek",
            "overall": 83.0,
            "coding": 84.5,
            "reasoning": 82.0,
            "long_context": 82.0,
            "writing": 84.0,
            "multimodal": 74.0,
        },
        "glm-4.7": {
            "provider": "glm",
            "overall": 84.0,
            "coding": 85.0,
            "reasoning": 84.0,
            "long_context": 84.0,
            "writing": 85.0,
            "multimodal": 82.0,
        },
        "kimi-k2-thinking": {
            "provider": "kimi",
            "overall": 85.0,
            "coding": 85.5,
            "reasoning": 88.0,
            "long_context": 87.0,
            "writing": 83.5,
            "multimodal": 79.0,
        },
    },
}


def parse_focus(focus: str | None) -> list[str]:
    """Parse a focus string (e.g. 'coding' or 'writing,long_context') into validated category names."""
    raw = (focus or "overall").strip().lower()
    if not raw:
        return ["overall"]
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        return ["overall"]
    deduped: list[str] = []
    for p in parts:
        if p not in BENCHMARK_CATEGORIES:
            raise ValueError(
                f"Unknown benchmark focus category {p!r}. Valid categories: {', '.join(BENCHMARK_CATEGORIES)}"
            )
        if p not in deduped:
            deduped.append(p)
    return deduped


def _validate_benchmark_doc(raw: dict, *, source_label: str) -> dict:
    if not isinstance(raw, dict):
        raise ValueError(f"Benchmark config ({source_label}) must be a mapping")
    meta = dict(raw.get("meta") or {})
    if not meta.get("snapshot_date") and meta.get("as_of"):
        meta["snapshot_date"] = meta["as_of"]
    defaults_in = raw.get("defaults") or {}
    defaults = {
        "focus": str(defaults_in.get("focus") or "overall").strip().lower(),
        "temperature": float(defaults_in.get("temperature", DEFAULT_TEMPERATURE)),
        "min_weight": float(defaults_in.get("min_weight", DEFAULT_MIN_WEIGHT)),
        "max_weight": float(defaults_in.get("max_weight", DEFAULT_MAX_WEIGHT)),
    }
    parse_focus(defaults["focus"])
    if not math.isfinite(defaults["temperature"]) or defaults["temperature"] <= 0.0:
        raise ValueError(f"Benchmark defaults.temperature must be > 0 ({source_label})")
    if not (0.0 <= defaults["min_weight"] <= defaults["max_weight"] <= 1.0):
        raise ValueError(f"Benchmark defaults min_weight/max_weight out of bounds ({source_label})")

    categories = dict(DEFAULT_CATEGORY_DESCRIPTIONS)
    if isinstance(raw.get("categories"), dict):
        for k, v in raw["categories"].items():
            if k in BENCHMARK_CATEGORIES and isinstance(v, str) and v.strip():
                categories[k] = v.strip()

    models_raw = raw.get("models")
    if not isinstance(models_raw, dict) or not models_raw:
        raise ValueError(f"Benchmark config ({source_label}) requires a non-empty [models] table")

    models_clean: dict[str, dict] = {}
    for model_name, entry in models_raw.items():
        mname = str(model_name).strip()
        if not mname or not isinstance(entry, dict):
            raise ValueError(f"Invalid model entry {model_name!r} in {source_label}")
        clean_entry: dict = {}
        if entry.get("provider"):
            clean_entry["provider"] = str(entry["provider"]).strip().lower()
        if entry.get("notes"):
            clean_entry["notes"] = str(entry["notes"]).strip()
        has_score = False
        for cat in BENCHMARK_CATEGORIES:
            if cat in entry and entry[cat] is not None:
                val = entry[cat]
                if isinstance(val, bool) or not isinstance(val, (int, float)):
                    raise ValueError(f"Score {mname}.{cat} must be numeric in {source_label}")
                fval = float(val)
                if not math.isfinite(fval) or not (0.0 <= fval <= 100.0):
                    raise ValueError(f"Score {mname}.{cat}={fval} must be in [0, 100] ({source_label})")
                clean_entry[cat] = fval
                has_score = True
        if not has_score:
            raise ValueError(f"Model {mname!r} has no valid category scores in {source_label}")
        models_clean[mname] = clean_entry

    return {
        "source": source_label,
        "meta": meta,
        "defaults": defaults,
        "categories": categories,
        "models": models_clean,
        "aliases": rankings.aliases(raw.get("aliases", {})),
    }


def _stamp_file(override) -> Path:
    configured = override or os.environ.get("RELAY_FRESHNESS_STAMP") or os.environ.get("RELAY_MOD_FRESHNESS_STAMP")
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    stamp = Path(configured).expanduser() if configured else cache / "agent-relay/weights_freshness.json"

    # Check the resolved parent before creating either directories or a lock.
    stamp = stamp.parent.resolve() / stamp.name
    for parent in stamp.parents:
        if (parent.name == ".git" or os.path.lexists(parent / ".git")
                or ((parent / "HEAD").is_file() and (parent / "objects").is_dir())):
            raise ValueError("Stamp inside a Git repository")
    if stamp.is_symlink() or (stamp.exists() and not stamp.is_file()):
        raise ValueError("Unsafe freshness stamp")
    return stamp


def _first_check(key: str, day: str, stamp_path, mark_checked: bool) -> bool:
    """A missing or unavailable cache must never suppress a stale snapshot warning."""
    try:
        stamp = _stamp_file(stamp_path)
        if str(stamp) == key:
            return True

        def read_entries():
            try:
                entries = json.loads(stamp.read_text(encoding="utf-8"))
            except (FileNotFoundError, ValueError):
                return {}
            return entries if isinstance(entries, dict) else {}

        def checked(entries):
            item = entries.get(key)
            return isinstance(item, dict) and item.get("last_checked_date") == day

        if checked(read_entries()):
            return False
        if mark_checked:
            lock = stamp.with_name(stamp.name + ".lock")
            if lock.is_symlink() or (lock.exists() and not lock.is_file()):
                return True
            with store.locked(stamp.parent, name=lock.name, nonblocking=True):
                entries = read_entries()
                if checked(entries):
                    return False
                entries[key] = {"last_checked_date": day}
                store.atomic_write(stamp, json.dumps(entries, ensure_ascii=False) + "\n")
    except (OSError, ValueError, RuntimeError, TypeError):
        pass
    return True


def check_benchmarks_freshness(bench_or_meta, *, benchmarks_path=None, today=None,
                               stamp_path=None, mark_checked=True, force=False) -> dict:
    """Compare the local snapshot date with the local calendar day, without network I/O."""
    meta = bench_or_meta.get("meta", bench_or_meta)
    as_of = str(meta.get("snapshot_date") or meta.get("as_of") or "unknown").strip() or "unknown"
    day = today if today is not None else date.today()
    if isinstance(day, datetime):
        day = day.date()
    if isinstance(day, str):
        day = date.fromisoformat(day)
    try:
        snapshot = date.fromisoformat(as_of)
        if snapshot.isoformat() != as_of:
            raise ValueError("Expected YYYY-MM-DD")
        age = (day - snapshot).days
    except ValueError:
        age = None
    stale = age is None or age > 0
    reason = "invalid_or_unknown_as_of" if age is None else ("outdated" if stale else "fresh")
    path = benchmarks_path or bench_or_meta.get("path") or bench_or_meta.get("benchmarks_source") or bench_or_meta.get("source")
    key = str(Path(path).expanduser().resolve()) if path and path != "builtin" else str(path or "<metadata>")
    first = _first_check(key, day.isoformat(), stamp_path, mark_checked) or force
    remind = stale and first
    message = ""
    if remind:
        status = "unknown date" if age is None else f"as_of={as_of}, {age} days old"
        message = (f"Offline fallback: using local benchmark snapshot ({status}). "
                   "Refresh with relay weights update --from-json <patch.json> --output <path>")
    return dict(as_of=as_of, today=day.isoformat(), age_days=age, stale=stale, reason=reason,
                first_run_today=first, should_remind=remind, offline_fallback=stale, message=message)


def _with_reminder(lines, freshness):
    if freshness and freshness["should_remind"]:
        lines.append(freshness["message"])
    return "\n".join(lines)


def load_benchmarks(path: Path | str | None = None) -> dict:
    """Load benchmarks from explicit path, RELAY_BENCHMARKS_FILE, ~/.agent-relay/benchmarks.toml, repo example, or built-in."""
    target: Path | None = None
    if path is not None:
        target = Path(path).expanduser().resolve()
        if not target.is_file():
            raise FileNotFoundError(f"Benchmarks file not found: {target}")
    else:
        target = config.benchmarks_config_path()

    if target is None:
        return _validate_benchmark_doc(json.loads(json.dumps(BUILTIN_BENCHMARKS)), source_label="builtin")

    text = target.read_text(encoding="utf-8")
    if target.suffix.lower() == ".json":
        raw = json.loads(text)
    else:
        raw = config.loads_toml(text)
    return _validate_benchmark_doc(raw, source_label=str(target))


def _lookup_model_entry(models_table: dict[str, dict], model_name: str | None, aliases=None) -> tuple[str | None, dict | None]:
    if not model_name or not isinstance(model_name, str):
        return None, None
    cleaned = model_name.strip()
    if not cleaned:
        return None, None
    if cleaned in models_table:
        return cleaned, models_table[cleaned]
    match = rankings.lookup(models_table, aliases).get(rankings.key(cleaned))
    return match, models_table.get(match)


def _softmax_bounded_simplex(
    scores: list[float],
    *,
    temperature: float,
    min_weight: float,
    max_weight: float,
) -> tuple[list[float], float, float]:
    """Compute temperature Softmax projected onto the bounded simplex {w: sum(w)=1, lo<=w_i<=hi}."""
    n = len(scores)
    if n == 0:
        return [], min_weight, max_weight
    if n == 1:
        return [1.0], min_weight, max_weight

    if not math.isfinite(temperature) or temperature <= 0.0:
        raise ValueError(f"temperature must be finite and > 0, got {temperature!r}")

    eff_min = min_weight if (n * min_weight <= 1.0 + 1e-12) else (1.0 / n)
    eff_max = max_weight if (n * max_weight >= 1.0 - 1e-12) else (1.0 / n)
    if eff_min > eff_max:
        eff_min = eff_max = 1.0 / n

    s_max = max(scores)
    raw = [math.exp((s - s_max) / temperature) for s in scores]
    total = sum(raw)
    probs = [x / total for x in raw] if total > 0 else [1.0 / n] * n

    fixed: dict[int, float] = {}
    free = set(range(n))
    for _ in range(n + 2):
        if not free:
            break
        rem = 1.0 - sum(fixed.values())
        if rem <= 1e-12:
            for idx in list(free):
                fixed[idx] = 0.0
            free.clear()
            break
        free_mass = sum(probs[i] for i in free)
        if free_mass <= 0.0:
            cand = {i: rem / len(free) for i in free}
        else:
            cand = {i: rem * (probs[i] / free_mass) for i in free}
        over = [i for i, v in cand.items() if v > eff_max + 1e-12]
        under = [i for i, v in cand.items() if v < eff_min - 1e-12]
        if not over and not under:
            for i, v in cand.items():
                fixed[i] = v
            free.clear()
            break
        for i in over:
            fixed[i] = eff_max
            free.discard(i)
        for i in under:
            fixed[i] = eff_min
            free.discard(i)

    weights = [fixed.get(i, 1.0 / n) for i in range(n)]
    # Exact 4-decimal rounding preserving sum == 1.0 within bounds
    rounded = [round(w, 4) for w in weights]
    diff = round(1.0 - sum(rounded), 4)
    if abs(diff) > 0:
        # Adjust the largest feasible index (preferring highest weight)
        order = sorted(range(n), key=lambda i: (-weights[i], i))
        for idx in order:
            cand_val = round(rounded[idx] + diff, 4)
            if eff_min - 1e-4 <= cand_val <= eff_max + 1e-4:
                rounded[idx] = cand_val
                break
        else:
            rounded[order[0]] = round(rounded[order[0]] + diff, 4)
    return rounded, eff_min, eff_max


def _composite_score(entry: dict, categories: list[str]) -> float | None:
    vals = [entry[c] for c in categories if c in entry and entry[c] is not None]
    if vals:
        return sum(vals) / len(vals)
    if "overall" in entry and entry["overall"] is not None:
        return float(entry["overall"])
    return None


def recommend_weights(
    analysts: list[roles.RoleSpec],
    *,
    focus: str = "overall",
    benchmarks_path: Path | str | None = None,
    temperature: float | None = None,
    min_weight: float | None = None,
    max_weight: float | None = None,
    mark_checked: bool = False,
) -> dict:
    """Compute Softmax benchmark weights, dynamic Lead assignment, and ready-to-use CLI overrides."""
    if not analysts:
        raise ValueError("recommend_weights requires at least one analyst")
    cats = parse_focus(focus)
    doc = load_benchmarks(benchmarks_path)
    defaults = doc["defaults"]
    eff_t = float(temperature if temperature is not None else defaults["temperature"])
    eff_min = float(min_weight if min_weight is not None else defaults["min_weight"])
    eff_max = float(max_weight if max_weight is not None else defaults["max_weight"])
    if not (0.0 <= eff_min <= eff_max <= 1.0):
        raise ValueError(f"Invalid weight bounds: min_weight={eff_min}, max_weight={eff_max}")

    models_table = doc["models"]
    raw_items: list[dict] = []
    ranked_scores: list[float] = []
    for a in analysts:
        matched_key, entry = _lookup_model_entry(models_table, a.model, doc.get("aliases"))
        score = _composite_score(entry, cats) if entry is not None else None
        if score is not None:
            ranked_scores.append(score)
        raw_items.append({
            "role_id": a.role_id,
            "provider": a.provider,
            "model": a.model,
            "matched_benchmark_model": matched_key,
            "ranked": score is not None,
            "status": "ranked" if score is not None else "unranked",
            "raw_score": round(score, 4) if score is not None else None,
            "category_scores": {c: entry.get(c) for c in cats} if entry is not None else {},
        })

    if ranked_scores:
        fallback_score = max(0.0, min(ranked_scores) - UNRANKED_FALLBACK_PENALTY)
    else:
        fallback_score = 50.0

    effective_scores = [
        item["raw_score"] if item["ranked"] else fallback_score
        for item in raw_items
    ]
    final_weights, applied_min, applied_max = _softmax_bounded_simplex(
        effective_scores,
        temperature=eff_t,
        min_weight=eff_min,
        max_weight=eff_max,
    )

    # Dynamic Lead election: highest score (ranked preferred on tie, then final weight, then declaration order)
    lead_idx = max(
        range(len(raw_items)),
        key=lambda i: (
            round(effective_scores[i], 6),
            1 if raw_items[i]["ranked"] else 0,
            round(final_weights[i], 6),
            -i,
        ),
    )

    recommendations: list[dict] = []
    overrides: list[str] = []
    for idx, item in enumerate(raw_items):
        auth = "lead" if idx == lead_idx else "co_analyst"
        w = final_weights[idx]
        rec_item = {
            **item,
            "effective_score": round(effective_scores[idx], 4),
            "weight": w,
            "authority": auth,
            "is_lead": idx == lead_idx,
        }
        recommendations.append(rec_item)
        overrides.append(f"{item['role_id']}=:::{w:.4f}")
        overrides.append(f"{item['role_id']}.authority={auth}")

    unranked_roles = [r["role_id"] for r in recommendations if not r["ranked"]]
    return {
        "focus": ",".join(cats),
        "categories": cats,
        "snapshot_date": doc["meta"].get("snapshot_date"),
        "benchmarks_source": doc["source"],
        "benchmark_sources": doc["meta"].get("sources", []),
        "freshness": check_benchmarks_freshness(doc, mark_checked=mark_checked),
        "temperature": eff_t,
        "min_weight": applied_min,
        "max_weight": applied_max,
        "lead_role_id": recommendations[lead_idx]["role_id"],
        "lead_model": recommendations[lead_idx]["model"],
        "unranked_roles": unranked_roles,
        "weight_sum": round(sum(final_weights), 6),
        "analysts": recommendations,
        "overrides": overrides,
    }


def recommend_for_models(
    model_names: list[str],
    *,
    focus: str = "overall",
    benchmarks_path: Path | str | None = None,
    temperature: float | None = None,
    min_weight: float | None = None,
    max_weight: float | None = None,
    mark_checked: bool = False,
) -> dict:
    """Convenience helper to compute recommendations directly from a list of model names."""
    specs = []
    for idx, name in enumerate(model_names):
        m = str(name).strip()
        if not m:
            continue
        specs.append(
            roles.RoleSpec(
                role_id=f"model.{idx + 1}",
                stage="analysis",
                provider="generic",
                model=m,
                weight=1.0,
                authority="co_analyst",
            )
        )
    if not specs:
        raise ValueError("At least one model name is required")
    return recommend_weights(
        specs,
        focus=focus,
        benchmarks_path=benchmarks_path,
        temperature=temperature,
        min_weight=min_weight,
        max_weight=max_weight, mark_checked=mark_checked,
    )


def apply_focus_weights(
    profile: roles.WorkflowProfile,
    *,
    focus: str | None = None,
    benchmarks_path: Path | str | None = None,
    temperature: float | None = None,
    min_weight: float | None = None,
    max_weight: float | None = None,
    mark_checked: bool = False,
) -> tuple[roles.WorkflowProfile, dict]:
    """Compute benchmark weights for profile.analysts and return (updated_profile, recommendation)."""
    eff_focus = focus or profile.benchmarks.default_focus or "overall"
    eff_bpath = benchmarks_path or profile.benchmarks.file
    eff_t = temperature if temperature is not None else profile.benchmarks.temperature
    eff_lo = min_weight if min_weight is not None else profile.benchmarks.min_weight
    eff_hi = max_weight if max_weight is not None else profile.benchmarks.max_weight

    rec = recommend_weights(
        profile.analysts,
        focus=eff_focus,
        benchmarks_path=eff_bpath,
        temperature=eff_t,
        min_weight=eff_lo,
        max_weight=eff_hi, mark_checked=mark_checked,
    )
    updated = profile.apply_overrides(rec["overrides"])
    return updated, rec


def _toml_quote(val: str) -> str:
    return json.dumps(val, ensure_ascii=False)


def _render_benchmarks_toml(doc: dict) -> str:
    meta = doc.get("meta") or {}
    defaults = doc.get("defaults") or {}
    categories = doc.get("categories") or DEFAULT_CATEGORY_DESCRIPTIONS
    models = doc.get("models") or {}

    lines = [
        "# Benchmark score snapshot for `relay weights` dynamic analyst weighting.",
        "# Refresh anytime with: `relay weights update --from-json <scores.json> --output ~/.agent-relay/benchmarks.toml`",
        "",
        "[meta]",
        f"snapshot_date = {_toml_quote(str(meta.get('snapshot_date') or datetime.now(timezone.utc).strftime('%Y-%m-%d')))}",
        f"description = {_toml_quote(str(meta.get('description') or 'Public model benchmark reference snapshot.'))}",
    ]
    sources = meta.get("sources") or []
    if sources:
        src_arr = ", ".join(_toml_quote(str(s)) for s in sources)
        lines.append(f"sources = [{src_arr}]")
    if meta.get("notes"):
        lines.append(f"notes = {_toml_quote(str(meta['notes']))}")

    lines.extend([
        "",
        "[defaults]",
        f"focus = {_toml_quote(str(defaults.get('focus', 'overall')))}",
        f"temperature = {float(defaults.get('temperature', DEFAULT_TEMPERATURE)):.4g}",
        f"min_weight = {float(defaults.get('min_weight', DEFAULT_MIN_WEIGHT)):.4g}",
        f"max_weight = {float(defaults.get('max_weight', DEFAULT_MAX_WEIGHT)):.4g}",
        "",
        "[categories]",
    ])
    for cat in BENCHMARK_CATEGORIES:
        desc = categories.get(cat, DEFAULT_CATEGORY_DESCRIPTIONS[cat])
        lines.append(f"{cat} = {_toml_quote(str(desc))}")

    if doc.get("aliases"):
        lines.extend(["", "[aliases]"])
        for alias, target in sorted(doc["aliases"].items()):
            lines.append(f"{_toml_quote(alias)} = {_toml_quote(target)}")

    for mname in sorted(models.keys()):
        entry = models[mname]
        lines.append("")
        lines.append(f"[models.{_toml_quote(mname)}]")
        if entry.get("provider"):
            lines.append(f"provider = {_toml_quote(str(entry['provider']))}")
        for cat in BENCHMARK_CATEGORIES:
            if cat in entry and entry[cat] is not None:
                lines.append(f"{cat} = {float(entry[cat]):.2f}")
        if entry.get("notes"):
            lines.append(f"notes = {_toml_quote(str(entry['notes']))}")

    return "\n".join(lines) + "\n"


def update_benchmarks(
    *,
    from_json: Path | str,
    output: Path | str,
    base_path: Path | str | None = None,
) -> dict:
    """Validate and merge a JSON benchmark update into the base table, writing clean TOML to output."""
    src_path = Path(from_json).expanduser().resolve()
    if not src_path.is_file():
        raise FileNotFoundError(f"Update JSON file not found: {src_path}")
    raw_update = json.loads(src_path.read_text(encoding="utf-8"))
    target = Path(output).expanduser()
    base = load_benchmarks(base_path or (target if target.is_file() else None))
    return _merge_benchmarks(raw_update, base, output, src_path)


def sync_benchmarks(*, source="aa", url=None, output=None):
    target = Path(output).expanduser() if output else config.relay_home() / "benchmarks.toml"
    base = load_benchmarks(target) if target.exists() else {
        "meta": {}, "models": {}, "categories": {}, "defaults": {},
    }
    data, credit = rankings.download(source, url)
    names = rankings.lookup(base["models"], base.get("aliases"))
    models = {}
    for name, entry in data.items():
        model = name if name in base["models"] else names.get(rankings.key(name), name)
        models.setdefault(model, {}).update(entry)
    patch = {"meta": {"snapshot_date": date.today().isoformat(), "sources": [credit]}, "models": models}
    result = _merge_benchmarks(patch, base, target, credit)
    return dict(result, synced=len(models), source=credit)


def _merge_benchmarks(raw_update, base, output, src_path):
    if not isinstance(raw_update, dict):
        raise ValueError("Update JSON root must be an object")

    merged_meta = dict(base["meta"])
    if isinstance(raw_update.get("meta"), dict):
        merged_meta.update(raw_update["meta"])
    elif "snapshot_date" in raw_update:
        merged_meta["snapshot_date"] = str(raw_update["snapshot_date"])
    if not merged_meta.get("snapshot_date"):
        merged_meta["snapshot_date"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    merged_defaults = dict(base["defaults"])
    if isinstance(raw_update.get("defaults"), dict):
        merged_defaults.update(raw_update["defaults"])

    merged_categories = dict(base["categories"])
    if isinstance(raw_update.get("categories"), dict):
        for k, v in raw_update["categories"].items():
            if k not in BENCHMARK_CATEGORIES:
                raise ValueError(f"Invalid category key in update JSON: {k!r}")
            merged_categories[k] = str(v)

    update_models = raw_update.get("models")
    if not isinstance(update_models, dict) or not update_models:
        raise ValueError("Update JSON must contain a non-empty 'models' mapping")

    merged_models = json.loads(json.dumps(base["models"]))
    updated_names: list[str] = []
    added_names: list[str] = []
    for mname, entry in update_models.items():
        clean_name = str(mname).strip()
        if not clean_name or not isinstance(entry, dict):
            raise ValueError(f"Invalid model update entry: {mname!r}")
        for k, v in entry.items():
            if k in ("provider", "notes"):
                continue
            if k not in BENCHMARK_CATEGORIES:
                raise ValueError(
                    f"Unknown category {k!r} for model {clean_name!r} (expected one of {BENCHMARK_CATEGORIES})"
                )
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ValueError(f"Score {clean_name}.{k} must be numeric")
            if not math.isfinite(float(v)) or not (0.0 <= float(v) <= 100.0):
                raise ValueError(f"Score {clean_name}.{k}={v} out of [0, 100] range")
        if clean_name in merged_models:
            merged_models[clean_name].update(entry)
            updated_names.append(clean_name)
        else:
            merged_models[clean_name] = dict(entry)
            added_names.append(clean_name)

    candidate = _validate_benchmark_doc(
        {
            "meta": merged_meta,
            "defaults": merged_defaults,
            "categories": merged_categories,
            "models": merged_models,
            "aliases": {**base.get("aliases", {}), **rankings.aliases(raw_update.get("aliases", {}))},
        },
        source_label=str(src_path),
    )

    out_path = Path(output).expanduser().resolve()
    toml_text = _render_benchmarks_toml(candidate)
    # Round-trip parse verification before atomic write
    _validate_benchmark_doc(config.loads_toml(toml_text), source_label=str(out_path))
    store.atomic_write(out_path, toml_text)

    return {
        "output": str(out_path),
        "snapshot_date": candidate["meta"].get("snapshot_date"),
        "total_models": len(candidate["models"]),
        "updated_models": sorted(updated_names),
        "added_models": sorted(added_names),
    }


def format_categories_table(doc: dict, *, previews: dict[str, dict] | None = None) -> str:
    lines = [
        f"Benchmark Focus Categories (snapshot={doc['meta'].get('snapshot_date') or '-'})",
    ]
    if previews:
        lines.append(f"{'CATEGORY':<14} {'MODEL SCORES & WEIGHTS (*=Lead)':<48} DESCRIPTION")
        lines.append("-" * 124)
        for cat in BENCHMARK_CATEGORIES:
            desc = (doc.get("categories") or {}).get(cat, DEFAULT_CATEGORY_DESCRIPTIONS[cat])
            rec = previews.get(cat) or {}
            parts = []
            for a in rec.get("analysts") or []:
                star = "*" if (a.get("authority") == "lead" or a.get("is_lead")) else ""
                sc_val = a.get("raw_score") if a.get("raw_score") is not None else a.get("effective_score")
                sc = f"{sc_val:.1f}" if sc_val is not None else "unranked"
                parts.append(f"{a['model']} {sc} ({a['weight']:.2f}{star})")
            preview_s = " | ".join(parts) if parts else "-"
            lines.append(f"{cat:<14} {preview_s:<48} {desc}")
    else:
        lines.append(f"{'CATEGORY':<14} DESCRIPTION")
        lines.append("-" * 96)
        for cat in BENCHMARK_CATEGORIES:
            desc = (doc.get("categories") or {}).get(cat, DEFAULT_CATEGORY_DESCRIPTIONS[cat])
            lines.append(f"{cat:<14} {desc}")
    lines.append("")
    lines.append("Combine categories with commas, e.g. `--focus writing,long_context`.")
    return _with_reminder(lines, doc.get("freshness") or check_benchmarks_freshness(doc, mark_checked=False))


def format_benchmarks_table(doc: dict, *, focus: str | None = None, model: str | None = None) -> str:
    cats = parse_focus(focus) if focus else list(BENCHMARK_CATEGORIES)
    models = doc["models"]
    if model:
        mk, entry = _lookup_model_entry(models, model, doc.get("aliases"))
        if not mk or entry is None:
            raise ValueError(f"Model {model!r} not found in benchmarks ({doc['source']})")
        rows = [(mk, entry)]
    else:
        rows = sorted(
            models.items(),
            key=lambda kv: (-float(_composite_score(kv[1], cats) or 0.0), kv[0]),
        )
    header_cats = " ".join(f"{c[:9]:>9}" for c in cats)
    lines = [
        f"Benchmarks: {doc['source']} (snapshot={doc['meta'].get('snapshot_date') or '-'})",
        f"{'MODEL':<22} {'PROVIDER':<10} {header_cats}",
        "-" * (34 + 10 * len(cats)),
    ]
    for mname, entry in rows:
        scores_s = " ".join(
            f"{entry[c]:>9.1f}" if (c in entry and entry[c] is not None) else f"{'-':>9}"
            for c in cats
        )
        lines.append(f"{mname:<22} {str(entry.get('provider') or '-'):<10} {scores_s}")
    return _with_reminder(lines, doc.get("freshness") or check_benchmarks_freshness(doc, mark_checked=False))


def format_recommendation_table(rec: dict) -> str:
    lines = [
        f"Focus: {rec['focus']} | Snapshot: {rec.get('snapshot_date') or '-'} | "
        f"T={rec['temperature']} | Bounds=[{rec['min_weight']:.2f}, {rec['max_weight']:.2f}]",
        f"Dynamic Lead: {rec['lead_role_id']} ({rec.get('lead_model') or '-'})",
        "",
        f"{'ROLE_ID':<20} {'MODEL':<20} {'STATUS':<10} {'SCORE':>7} {'WEIGHT':>8} {'AUTHORITY':<12}",
        "-" * 82,
    ]
    for item in rec["analysts"]:
        sc_str = f"{item['raw_score']:.1f}" if item["ranked"] else f"~{item['effective_score']:.1f}"
        tag = "*" if item["is_lead"] else ""
        lines.append(
            f"{item['role_id']:<20} {(item['model'] or '-'):<20} {item['status']:<10} "
            f"{sc_str:>7} {item['weight']:>7.4f}{tag} {item['authority']:<12}"
        )
    if rec.get("unranked_roles"):
        lines.append("")
        lines.append(
            f"Note: unranked model(s) ({', '.join(rec['unranked_roles'])}) used conservative fallback score."
        )
    lines.append("")
    lines.append("CLI overrides:")
    lines.append("  " + " ".join(f"--override {ov}" for ov in rec["overrides"]))
    return _with_reminder(lines, rec.get("freshness"))
