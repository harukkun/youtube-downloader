"""Offline sample benchmark & calibration CLI for recipe_compressor.

Explicit-run script (intentionally NOT named test_*.py so `unittest discover`
never makes network or LLM calls).

Usage:
    .venv/bin/python tests/recipe_compressor_benchmark.py [--sheet-url URL] [--limit 18] [--audio]
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
import sys
import time

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

DEFAULT_CACHE_DIR = Path.home() / '.youtube-downloader' / 'recipe-compressor' / 'benchmark'
DEFAULT_CONFIG_PATH = Path.home() / '.youtube-downloader' / 'config.json'

HOOK_BASELINE = 0.75
RECIPE_BASELINE = 0.80
OVERLAP_THRESHOLD = 0.35
PARTIAL_SUBTITLE_THRESHOLD = 0.15
DEFAULT_HOOK_WINDOW_MS = 7000

_NOISE_TAG_RE = re.compile(r'\[[^\]]*\]|\([^)]*\)')
_KEEP_CHARS_RE = re.compile(r'[^0-9a-z가-힣\s]+')
_POLITE_SUFFIX_RE = re.compile(
    r'(?:주시면|주세요|합니다|입니다|됩니다|있어요|없어요|거든요|잖아요|는데요|하세요|드세요|보세요|할게요|볼게요|해볼게요|어주세요|아주세요|해주세요|이에요|예요|어요|아요|네요|군요|에요|죠|요)$'
)
_OUTRO_CTA_RE = re.compile(
    r'(?:구독|좋아요|알림\s*설정|고정\s*댓글|설명란|더보기|감사합니다|다음\s*영상|팔로우|프로필\s*링크|저장해\s*두)'
)
_YT_ID_RE = re.compile(r'(?:v=|/shorts/|youtu\.be/|/embed/|/live/)([A-Za-z0-9_-]{11})')


def extract_youtube_id(url: str) -> str:
    match = _YT_ID_RE.search(str(url or ''))
    return match.group(1) if match else ''


def normalize_text(text: str) -> str:
    """Normalize Korean/ASCII caption text for lexical matching."""
    cleaned = _NOISE_TAG_RE.sub(' ', str(text or '')).lower()
    cleaned = _KEEP_CHARS_RE.sub(' ', cleaned)
    return ' '.join(cleaned.split())


def _strip_polite_endings(normalized: str) -> str:
    """Strip boilerplate Korean polite sentence endings so unrelated lines don't collide."""
    tokens = []
    for tok in normalized.split():
        stripped = tok
        if len(tok) >= 3:
            cand = _POLITE_SUFFIX_RE.sub('', tok)
            if len(cand) >= 2:
                stripped = cand
        tokens.append(stripped)
    return ' '.join(tokens)


def _char_ngrams(compact: str, n: int) -> list[str]:
    if not compact:
        return []
    if len(compact) < n:
        return [compact]
    return [compact[i:i + n] for i in range(len(compact) - n + 1)]


def text_overlap_score(text_a: str, text_b: str) -> float:
    """Compute normalized Korean n-gram + token overlap in [0.0, 1.0].

    Uses polite-ending stripping + character bigram/trigram & content-token containment
    (guarded against tiny fragments) to handle Korean spacing and verb-ending variation
    while rejecting unrelated sentences that merely share polite endings.
    """
    norm_a = normalize_text(text_a)
    norm_b = normalize_text(text_b)
    if not norm_a or not norm_b:
        return 0.0
    if norm_a == norm_b:
        return 1.0

    stem_a = _strip_polite_endings(norm_a)
    stem_b = _strip_polite_endings(norm_b)
    compact_a = stem_a.replace(' ', '')
    compact_b = stem_b.replace(' ', '')
    if not compact_a or not compact_b:
        return 0.0
    if compact_a == compact_b:
        return 1.0

    min_chars = min(len(compact_a), len(compact_b))

    bi_a = Counter(_char_ngrams(compact_a, 2))
    bi_b = Counter(_char_ngrams(compact_b, 2))
    bi_inter = sum((bi_a & bi_b).values())
    bi_total_a = sum(bi_a.values())
    bi_total_b = sum(bi_b.values())

    tri_a = Counter(_char_ngrams(compact_a, 3))
    tri_b = Counter(_char_ngrams(compact_b, 3))
    tri_inter = sum((tri_a & tri_b).values())
    tri_total_a = sum(tri_a.values())
    tri_total_b = sum(tri_b.values())

    tok_a = Counter(t for t in stem_a.split() if len(t) >= 2)
    tok_b = Counter(t for t in stem_b.split() if len(t) >= 2)
    tok_inter = sum((tok_a & tok_b).values())
    tok_total_a = sum(tok_a.values())
    tok_total_b = sum(tok_b.values())

    if min_chars < 4:
        # Guard against single-syllable or tiny fragments matching long sentences
        bi_score = (2.0 * bi_inter) / (bi_total_a + bi_total_b) if (bi_total_a + bi_total_b) else 0.0
        tok_score = (2.0 * tok_inter) / (tok_total_a + tok_total_b) if (tok_total_a + tok_total_b) else 0.0
        return round(min(1.0, max(bi_score, tok_score)), 4)

    bi_denom = min(bi_total_a, bi_total_b)
    bi_score = (bi_inter / bi_denom) if bi_denom else 0.0

    tri_denom = min(tri_total_a, tri_total_b)
    tri_score = (tri_inter / tri_denom) if tri_denom else 0.0

    ngram_score = 0.6 * bi_score + 0.4 * tri_score

    tok_denom = min(tok_total_a, tok_total_b)
    tok_score = (tok_inter / tok_denom) if tok_denom >= 2 else 0.0

    return round(min(1.0, max(ngram_score, tok_score)), 4)


def _segment_index_map(segments: list[dict]) -> dict[int, int]:
    return {int(seg['id']): i for i, seg in enumerate(segments)}


def _candidate_slice(candidate: dict, segments: list[dict], id_to_index: dict[int, int]) -> list[dict]:
    start_id = int(candidate['start_id'])
    end_id = int(candidate['end_id'])
    if start_id not in id_to_index or end_id not in id_to_index:
        return []
    s_idx = id_to_index[start_id]
    e_idx = id_to_index[end_id]
    if s_idx > e_idx:
        return []
    return segments[s_idx:e_idx + 1]


def _candidate_time_range(candidate: dict, segments: list[dict], id_to_index: dict[int, int]) -> tuple[float, float] | None:
    if 'start' in candidate and 'end' in candidate:
        return float(candidate['start']), float(candidate['end'])
    part = _candidate_slice(candidate, segments, id_to_index)
    if not part:
        return None
    return min(int(s['start_ms']) for s in part) / 1000.0, max(int(s['end_ms']) for s in part) / 1000.0


def _candidate_text(candidate: dict, segments: list[dict], id_to_index: dict[int, int]) -> str:
    if candidate.get('text'):
        return str(candidate['text'])
    part = _candidate_slice(candidate, segments, id_to_index)
    return ' '.join(str(seg.get('text') or '').strip() for seg in part if str(seg.get('text') or '').strip())


def _time_ranges_overlap(a_start: float, a_end: float, b_start: float, b_end: float, min_overlap_s: float = 0.25) -> bool:
    overlap = min(a_end, b_end) - max(a_start, b_start)
    if overlap <= 0.0:
        return False
    min_dur = min(max(0.0, a_end - a_start), max(0.0, b_end - b_start))
    required = min(min_overlap_s, min_dur * 0.5) if min_dur > 0.0 else 0.0
    return overlap >= required and overlap > 0.0


def map_cue_to_original(
    text: str,
    original_segments: list[dict],
    threshold: float = OVERLAP_THRESHOLD,
) -> dict:
    """Find best-matching single segment (or 2-adjacent window when strictly better) in original_segments."""
    best = {'score': 0.0, 'start_s': 0.0, 'end_s': 0.0, 'ids': [], 'matched': False}
    if not text or not original_segments:
        return best

    n = len(original_segments)
    for seg in original_segments:
        score = text_overlap_score(text, str(seg.get('text') or ''))
        if score > best['score']:
            best = {
                'score': score,
                'start_s': int(seg['start_ms']) / 1000.0,
                'end_s': int(seg['end_ms']) / 1000.0,
                'ids': [int(seg['id'])],
                'matched': score >= threshold,
            }

    # Only widen to a 2-segment window if it meaningfully improves over the best single segment
    min_improve_score = best['score'] + 0.08
    for i in range(n - 1):
        seg = original_segments[i]
        nxt = original_segments[i + 1]
        combined = f"{seg.get('text') or ''} {nxt.get('text') or ''}".strip()
        score2 = text_overlap_score(text, combined)
        if score2 > min_improve_score and score2 > best['score']:
            best = {
                'score': score2,
                'start_s': int(seg['start_ms']) / 1000.0,
                'end_s': int(nxt['end_ms']) / 1000.0,
                'ids': [int(seg['id']), int(nxt['id'])],
                'matched': score2 >= threshold,
            }
    return best


def _matches_candidate(
    query_texts: list[str],
    mapped_orig: dict | None,
    candidate: dict,
    original_segments: list[dict],
    id_to_index: dict[int, int],
    overlap_threshold: float,
) -> tuple[bool, float]:
    """Check whether query_texts or mapped original interval match a predicted candidate."""
    part = _candidate_slice(candidate, original_segments, id_to_index)
    cand_text = _candidate_text(candidate, original_segments, id_to_index)

    best_score = 0.0
    # Compare against candidate text and individual/adjacent segments inside candidate
    compare_targets = []
    if cand_text:
        compare_targets.append(cand_text)
    for i, seg in enumerate(part):
        compare_targets.append(str(seg.get('text') or ''))
        if i + 1 < len(part):
            compare_targets.append(f"{seg.get('text') or ''} {part[i + 1].get('text') or ''}".strip())

    for q in query_texts:
        for target in compare_targets:
            sc = text_overlap_score(q, target)
            if sc > best_score:
                best_score = sc
                if best_score >= 0.999:
                    break

    if best_score >= overlap_threshold:
        return True, best_score

    if mapped_orig and mapped_orig.get('matched'):
        cand_ids = {int(seg['id']) for seg in part}
        if cand_ids and cand_ids.intersection(mapped_orig.get('ids') or ()):
            return True, max(best_score, float(mapped_orig.get('score') or 0.0))
        rng = _candidate_time_range(candidate, original_segments, id_to_index)
        if rng and _time_ranges_overlap(
            rng[0], rng[1], float(mapped_orig['start_s']), float(mapped_orig['end_s'])
        ):
            return True, max(best_score, float(mapped_orig.get('score') or 0.0))

    return False, best_score


def evaluate_hook_hit(
    short_cues: list[dict],
    original_segments: list[dict],
    predicted_hooks: list[dict],
    raw_hooks: list[dict] | None = None,
    overlap_threshold: float = OVERLAP_THRESHOLD,
    hook_window_ms: int = DEFAULT_HOOK_WINDOW_MS,
) -> dict:
    """Evaluate whether Short's opening 0-7s hook matches Top-10 / Top-3 predicted hooks."""
    hook_cues = [
        cue for cue in (short_cues or [])
        if int(cue.get('start_ms', 0)) < hook_window_ms and normalize_text(cue.get('text', ''))
    ]
    if not hook_cues:
        return {
            'hit_top10': False,
            'hit_top3': False,
            'best_rank': None,
            'best_overlap': 0.0,
            'mapped_original': None,
            'failure_category': 'visual_only_or_unspoken',
        }

    cue_texts = [str(c.get('text') or '').strip() for c in hook_cues]
    joined_hook_text = ' '.join(cue_texts).strip()
    query_texts = [joined_hook_text] + [t for t in cue_texts if t != joined_hook_text]

    # Best mapping of any Short opening cue (or combined opening) to original transcript
    best_mapped = map_cue_to_original(joined_hook_text, original_segments, threshold=overlap_threshold)
    for t in cue_texts:
        cand_map = map_cue_to_original(t, original_segments, threshold=overlap_threshold)
        if cand_map['score'] > best_mapped['score']:
            best_mapped = cand_map

    id_to_index = _segment_index_map(original_segments)
    top10 = list(predicted_hooks or [])[:10]

    best_rank = None
    best_overlap = 0.0
    for rank, hook in enumerate(top10, 1):
        matched, sc = _matches_candidate(
            query_texts=query_texts,
            mapped_orig=best_mapped,
            candidate=hook,
            original_segments=original_segments,
            id_to_index=id_to_index,
            overlap_threshold=overlap_threshold,
        )
        if sc > best_overlap:
            best_overlap = sc
        if matched and best_rank is None:
            best_rank = rank

    hit_top10 = best_rank is not None
    hit_top3 = best_rank is not None and best_rank <= 3

    failure_category = None
    if not hit_top10:
        if best_mapped['matched']:
            in_raw = False
            for hook in (raw_hooks or []):
                raw_matched, _ = _matches_candidate(
                    query_texts=query_texts,
                    mapped_orig=best_mapped,
                    candidate=hook,
                    original_segments=original_segments,
                    id_to_index=id_to_index,
                    overlap_threshold=overlap_threshold,
                )
                if raw_matched:
                    in_raw = True
                    break
            failure_category = 'over_compression' if in_raw else 'llm_miss'
        elif best_mapped['score'] >= PARTIAL_SUBTITLE_THRESHOLD:
            failure_category = 'subtitle_miss'
        else:
            failure_category = 'visual_only_or_unspoken'

    return {
        'hit_top10': hit_top10,
        'hit_top3': hit_top3,
        'best_rank': best_rank,
        'best_overlap': round(best_overlap, 4),
        'mapped_original': best_mapped,
        'failure_category': failure_category,
    }


def _extract_short_recipe_body_cues(
    short_cues: list[dict],
    hook_window_ms: int = DEFAULT_HOOK_WINDOW_MS,
) -> list[dict]:
    """Select Short recipe body cues, excluding 0-7s opening hook and trailing CTA outro."""
    valid = [c for c in (short_cues or []) if normalize_text(c.get('text', ''))]
    if not valid:
        return []
    total_ms = max(int(c.get('end_ms', 0)) for c in valid)
    effective_hook_ms = hook_window_ms if total_ms > hook_window_ms + 3000 else int(total_ms * 0.2)
    outro_start_ms = max(effective_hook_ms, int(total_ms * 0.85))

    body = []
    for cue in valid:
        start_ms = int(cue.get('start_ms', 0))
        end_ms = int(cue.get('end_ms', start_ms))
        mid_ms = (start_ms + end_ms) / 2.0
        if mid_ms < effective_hook_ms:
            continue
        text = str(cue.get('text') or '')
        if start_ms >= outro_start_ms and _OUTRO_CTA_RE.search(text):
            continue
        body.append(cue)
    return body


def evaluate_recipe_recall(
    short_cues: list[dict],
    original_segments: list[dict],
    predicted_recipes: list[dict],
    raw_recipes: list[dict] | None = None,
    overlap_threshold: float = OVERLAP_THRESHOLD,
    hook_window_ms: int = DEFAULT_HOOK_WINDOW_MS,
) -> dict:
    """Evaluate fraction of Short's recipe body sentences covered by <=180s predicted recipes."""
    body_cues = _extract_short_recipe_body_cues(short_cues, hook_window_ms=hook_window_ms)
    failures = {
        'subtitle_miss': 0,
        'over_compression': 0,
        'visual_only_or_unspoken': 0,
        'llm_miss': 0,
    }
    if not body_cues:
        return {
            'total_body_cues': 0,
            'covered_body_cues': 0,
            'recall': 0.0,
            'spoken_body_cues': 0,
            'covered_spoken_cues': 0,
            'spoken_recall': 0.0,
            'failures': failures,
        }

    id_to_index = _segment_index_map(original_segments)
    covered_body = 0
    spoken_body = 0
    covered_spoken = 0

    for cue in body_cues:
        text = str(cue.get('text') or '').strip()
        mapped = map_cue_to_original(text, original_segments, threshold=overlap_threshold)
        if mapped['matched']:
            spoken_body += 1

        covered = False
        for cand in (predicted_recipes or []):
            matched, _ = _matches_candidate(
                query_texts=[text],
                mapped_orig=mapped,
                candidate=cand,
                original_segments=original_segments,
                id_to_index=id_to_index,
                overlap_threshold=overlap_threshold,
            )
            if matched:
                covered = True
                break

        if covered:
            covered_body += 1
            if mapped['matched']:
                covered_spoken += 1
            continue

        if mapped['matched']:
            in_raw = False
            for cand in (raw_recipes or []):
                raw_matched, _ = _matches_candidate(
                    query_texts=[text],
                    mapped_orig=mapped,
                    candidate=cand,
                    original_segments=original_segments,
                    id_to_index=id_to_index,
                    overlap_threshold=overlap_threshold,
                )
                if raw_matched:
                    in_raw = True
                    break
            failures['over_compression' if in_raw else 'llm_miss'] += 1
        elif mapped['score'] >= PARTIAL_SUBTITLE_THRESHOLD:
            failures['subtitle_miss'] += 1
        else:
            failures['visual_only_or_unspoken'] += 1

    total = len(body_cues)
    recall = round(covered_body / total, 4) if total else 0.0
    spoken_recall = round(covered_spoken / spoken_body, 4) if spoken_body else 0.0
    return {
        'total_body_cues': total,
        'covered_body_cues': covered_body,
        'recall': recall,
        'spoken_body_cues': spoken_body,
        'covered_spoken_cues': covered_spoken,
        'spoken_recall': spoken_recall,
        'failures': failures,
    }


def order_diverse_candidates(sheet_items: list[dict]) -> list[dict]:
    """Filter uploaded rows with both YouTube links and round-robin across channels."""
    by_channel: dict[str, list[dict]] = defaultdict(list)
    seen_pairs: set[tuple[str, str]] = set()

    for item in sheet_items or []:
        if item.get('status') != 'uploaded':
            continue
        source = item.get('source') or {}
        platforms = item.get('platforms') or {}
        yt_platform = platforms.get('youtube') or {}
        orig_url = str(source.get('url') or '').strip()
        short_url = str(yt_platform.get('url') or '').strip()
        orig_id = extract_youtube_id(orig_url)
        short_id = extract_youtube_id(short_url)
        if not orig_id or not short_id or orig_id == short_id:
            continue
        pair_key = (orig_id, short_id)
        if pair_key in seen_pairs:
            continue
        seen_pairs.add(pair_key)

        channel = str(source.get('channel') or 'unknown').strip() or 'unknown'
        ref_parts = [
            str(source.get('description') or '').strip(),
            str(source.get('pinned_comment') or '').strip(),
        ]
        by_channel[channel].append(
            {
                'dish_title': str(item.get('dish_title') or '').strip(),
                'channel': channel,
                'orig_id': orig_id,
                'orig_url': f'https://www.youtube.com/watch?v={orig_id}',
                'short_id': short_id,
                'short_url': f'https://www.youtube.com/watch?v={short_id}',
                'sheet_reference': '\n\n'.join(p for p in ref_parts if p),
            }
        )

    ordered: list[dict] = []
    channels = sorted(by_channel.keys())
    round_idx = 0
    while True:
        added_in_round = False
        for ch in channels:
            bucket = by_channel[ch]
            if round_idx < len(bucket):
                ordered.append(bucket[round_idx])
                added_in_round = True
        if not added_in_round:
            break
        round_idx += 1
    return ordered


def aggregate_benchmark_results(results: list[dict]) -> dict:
    """Compute aggregate benchmark metrics and baseline comparison flags."""
    n = len(results or [])
    hook_failures = {
        'subtitle_miss': 0,
        'over_compression': 0,
        'visual_only_or_unspoken': 0,
        'llm_miss': 0,
    }
    recipe_failures = {
        'subtitle_miss': 0,
        'over_compression': 0,
        'visual_only_or_unspoken': 0,
        'llm_miss': 0,
    }
    if n == 0:
        return {
            'sample_count': 0,
            'hook_top10_rate': 0.0,
            'hook_top3_rate': 0.0,
            'recipe_recall_mean': 0.0,
            'recipe_recall_micro': 0.0,
            'spoken_recipe_recall_mean': 0.0,
            'spoken_recipe_recall_micro': 0.0,
            'avg_recipe_duration_s': 0.0,
            'hook_failures': hook_failures,
            'recipe_failures': recipe_failures,
            'meets_hook_baseline': False,
            'meets_recipe_baseline': False,
        }

    top10_hits = 0
    top3_hits = 0
    recall_sum = 0.0
    spoken_recall_sum = 0.0
    spoken_valid_count = 0
    total_body = 0
    covered_body = 0
    total_spoken = 0
    covered_spoken = 0
    dur_sum = 0.0

    for item in results:
        h = item['hook']
        r = item['recipe']
        if h.get('hit_top10'):
            top10_hits += 1
        elif h.get('failure_category') in hook_failures:
            hook_failures[h['failure_category']] += 1
        if h.get('hit_top3'):
            top3_hits += 1

        recall_sum += float(r.get('recall', 0.0))
        total_body += int(r.get('total_body_cues', 0))
        covered_body += int(r.get('covered_body_cues', 0))

        sp_body = int(r.get('spoken_body_cues', 0))
        sp_cov = int(r.get('covered_spoken_cues', 0))
        total_spoken += sp_body
        covered_spoken += sp_cov
        if sp_body > 0:
            spoken_recall_sum += float(r.get('spoken_recall', 0.0))
            spoken_valid_count += 1

        for key in recipe_failures:
            recipe_failures[key] += int((r.get('failures') or {}).get(key, 0))

        dur_sum += float(item.get('recipe_duration_s', 0.0))

    hook_top10_rate = round(top10_hits / n, 4)
    hook_top3_rate = round(top3_hits / n, 4)
    recipe_recall_mean = round(recall_sum / n, 4)
    recipe_recall_micro = round(covered_body / total_body, 4) if total_body else 0.0
    spoken_recall_mean = round(spoken_recall_sum / spoken_valid_count, 4) if spoken_valid_count else 0.0
    spoken_recall_micro = round(covered_spoken / total_spoken, 4) if total_spoken else 0.0
    avg_recipe_duration_s = round(dur_sum / n, 2)

    return {
        'sample_count': n,
        'hook_top10_rate': hook_top10_rate,
        'hook_top3_rate': hook_top3_rate,
        'recipe_recall_mean': recipe_recall_mean,
        'recipe_recall_micro': recipe_recall_micro,
        'spoken_recipe_recall_mean': spoken_recall_mean,
        'spoken_recipe_recall_micro': spoken_recall_micro,
        'avg_recipe_duration_s': avg_recipe_duration_s,
        'hook_failures': hook_failures,
        'recipe_failures': recipe_failures,
        'meets_hook_baseline': hook_top10_rate >= HOOK_BASELINE,
        'meets_recipe_baseline': recipe_recall_mean >= RECIPE_BASELINE,
    }


def _load_sheet_url(cli_sheet_url: str | None) -> str:
    if cli_sheet_url and cli_sheet_url.strip():
        return cli_sheet_url.strip()
    if DEFAULT_CONFIG_PATH.is_file():
        try:
            cfg = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding='utf-8'))
            url = str(cfg.get('shorts_sheet_url') or '').strip()
            if url:
                return url
        except (OSError, json.JSONDecodeError):
            pass
    raise RuntimeError(
        '스프레드시트 URL을 찾을 수 없습니다. --sheet-url 인자를 주거나 ~/.youtube-downloader/config.json의 shorts_sheet_url을 설정하세요.'
    )


def _fetch_cached_video_captions(video_id: str, url: str, cache_dir: Path) -> dict:
    """Fetch and cache YouTube metadata + Korean captions for one video under cache_dir."""
    videos_dir = cache_dir / 'videos'
    videos_dir.mkdir(parents=True, exist_ok=True)
    cache_path = videos_dir / f'{video_id}.json'
    if cache_path.is_file():
        try:
            return json.loads(cache_path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            pass

    from hooks import media
    from recipe_compressor import subtitles

    payload = {
        'video_id': video_id,
        'url': url,
        'title': '',
        'duration': 0.0,
        'description': '',
        'has_korean_captions': False,
        'subtitle_source': None,
        'segments': [],
        'error': '',
    }
    try:
        info = media.remote_info(url) or {}
        payload['title'] = str(info.get('title') or '')
        payload['duration'] = float(info.get('duration') or 0.0)
        payload['description'] = str(info.get('description') or '')[:12000]
        sub_res = subtitles.fetch_remote_subtitle(info)
        if sub_res is not None:
            segments, source_label = sub_res
            payload['has_korean_captions'] = True
            payload['subtitle_source'] = source_label
            payload['segments'] = segments
    except Exception as exc:
        payload['error'] = str(exc)[:300]

    cache_path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    return payload


def _annotate_audio_cached(video_id: str, url: str, segments: list[dict], cache_dir: Path) -> tuple[list[dict], list[tuple[float, float]]]:
    """Download lightweight audio and compute/cache silence & RMS energy annotations."""
    from recipe_compressor import audio

    audio_dir = cache_dir / 'audio' / video_id
    audio_dir.mkdir(parents=True, exist_ok=True)
    feat_path = audio_dir / 'features.json'
    seg_sig = hashlib.sha256(
        json.dumps([(s['id'], s['start_ms'], s['end_ms']) for s in segments]).encode('utf-8')
    ).hexdigest()[:16]

    if feat_path.is_file():
        try:
            cached = json.loads(feat_path.read_text(encoding='utf-8'))
            if cached.get('seg_sig') == seg_sig and isinstance(cached.get('segments'), list):
                silences = [(float(a), float(b)) for a, b in (cached.get('silences') or [])]
                return cached['segments'], silences
        except (OSError, json.JSONDecodeError, ValueError):
            pass

    audio_path = audio.download_light_audio(url, audio_dir, lambda _p: None)
    silences = audio.detect_silences(audio_path)
    annotated = audio.annotate_energy(audio_path, segments, silences)
    feat_path.write_text(
        json.dumps(
            {
                'seg_sig': seg_sig,
                'silences': [[s, e] for s, e in silences],
                'segments': annotated,
            },
            ensure_ascii=False,
        ),
        encoding='utf-8',
    )
    return annotated, silences


def _load_raw_chunk_extractions(
    segments: list[dict],
    settings: dict,
    reference_text: str,
    analysis_cache_dir: Path,
) -> tuple[list[dict], list[dict]]:
    """Read Pass-1 cached chunk extractions to diagnose over-compression accurately."""
    from hooks.subtitles import chunks, fingerprint
    from recipe_compressor import analysis

    ref_hash = hashlib.sha256((reference_text or '').strip().encode('utf-8')).hexdigest()
    raw_hooks: list[dict] = []
    raw_recipes: list[dict] = []
    for part in chunks(segments):
        cache_key = fingerprint(
            part,
            {
                **settings,
                'feature': 'recipe-compressor-extract',
                'reference_hash': ref_hash,
                'analysis_version': analysis.VERSION,
            },
        )
        cache_path = analysis_cache_dir / f'{cache_key}.json'
        if not cache_path.is_file():
            continue
        try:
            data = json.loads(cache_path.read_text(encoding='utf-8'))
            raw_hooks.extend(data.get('hooks') or [])
            raw_recipes.extend(data.get('recipes') or [])
        except (OSError, json.JSONDecodeError):
            continue
    return raw_hooks, raw_recipes


def _recipe_total_duration_s(recipes: list[dict], segments: list[dict]) -> float:
    id_to_index = _segment_index_map(segments)
    total = 0.0
    for r in recipes or []:
        part = _candidate_slice(r, segments, id_to_index)
        if not part:
            continue
        start_ms = min(int(s['start_ms']) for s in part)
        end_ms = max(int(s['end_ms']) for s in part)
        total += max(0.0, (end_ms - start_ms) / 1000.0)
    return round(total, 2)


def run_benchmark(
    sheet_url: str | None = None,
    limit: int = 18,
    use_audio: bool = False,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    backend_override: str | None = None,
    model_override: str | None = None,
    max_scan: int = 93,
    min_orig_duration: float = 180.0,
) -> dict:
    """Execute the offline sample benchmark and return structured diagnostic metrics."""
    import app
    from recipe_compressor import analysis

    cache_root = Path(cache_dir)
    cache_root.mkdir(parents=True, exist_ok=True)
    analysis_cache_dir = cache_root / 'analysis_cache'
    analysis_cache_dir.mkdir(parents=True, exist_ok=True)

    resolved_url = _load_sheet_url(sheet_url)
    sheet_id, gid = app.parse_sheet_url(resolved_url)
    csv_text = app.fetch_sheet_csv(app.sheet_csv_url(sheet_id, gid))
    sheet_items = app.parse_sheet_items(csv_text)
    candidates = order_diverse_candidates(sheet_items)

    recipe_cfg = app.get_recipe_settings()
    settings = {
        'backend': backend_override or recipe_cfg['backend'],
        'model': model_override or recipe_cfg['model'],
    }
    print(
        f"[benchmark] analysis.VERSION={analysis.VERSION} backend={settings['backend']} "
        f"model={settings['model']} audio={use_audio} target_limit={limit} "
        f"candidates={len(candidates)}",
        flush=True,
    )

    selected_pairs: list[dict] = []
    skipped_stats = Counter()

    for idx, cand in enumerate(candidates[:max_scan], 1):
        if len(selected_pairs) >= limit:
            break
        orig_data = _fetch_cached_video_captions(cand['orig_id'], cand['orig_url'], cache_root)
        if not orig_data.get('has_korean_captions') or not orig_data.get('segments'):
            skipped_stats['orig_no_ko_captions'] += 1
            continue
        if float(orig_data.get('duration') or 0.0) < min_orig_duration:
            skipped_stats['orig_too_short'] += 1
            continue

        short_data = _fetch_cached_video_captions(cand['short_id'], cand['short_url'], cache_root)
        if not short_data.get('has_korean_captions') or not short_data.get('segments'):
            skipped_stats['short_no_ko_captions'] += 1
            continue

        selected_pairs.append(
            {
                'cand': cand,
                'orig': orig_data,
                'short': short_data,
            }
        )
        print(
            f"[scan {idx}/{min(len(candidates), max_scan)}] selected {len(selected_pairs)}/{limit}: "
            f"orig={cand['orig_id']} ({orig_data['duration']:.0f}s, {orig_data['subtitle_source']}, "
            f"{len(orig_data['segments'])} segs) <-> short={cand['short_id']} "
            f"({short_data['duration']:.0f}s, {short_data['subtitle_source']}, "
            f"{len(short_data['segments'])} segs)",
            flush=True,
        )

    print(
        f"[benchmark] Selected {len(selected_pairs)} pairs across "
        f"{len({p['cand']['channel'] for p in selected_pairs})} unique channels "
        f"(skipped: {dict(skipped_stats)})",
        flush=True,
    )

    per_video_results: list[dict] = []
    failed_videos: list[dict] = []
    total_llm_calls = 0
    total_cache_hits = 0

    for i, pair in enumerate(selected_pairs, 1):
        cand = pair['cand']
        orig = pair['orig']
        short = pair['short']
        segments = orig['segments']

        if use_audio:
            segments, _silences = _annotate_audio_cached(cand['orig_id'], cand['orig_url'], segments, cache_root)

        reference_text = cand['sheet_reference'] or orig.get('description') or ''
        t0 = time.time()
        try:
            analyzed = analysis.analyze_video(
                segments=segments,
                settings=settings,
                reference_text=reference_text,
                cache_dir=analysis_cache_dir,
                llm=app.llm_structured,
                notify=lambda _msg, _usage: None,
            )
        except Exception as exc:
            elapsed = round(time.time() - t0, 1)
            err_msg = f'{type(exc).__name__}: {exc}'
            failed_videos.append(
                {
                    'index': i,
                    'orig_id': cand['orig_id'],
                    'short_id': cand['short_id'],
                    'orig_duration_s': round(float(orig.get('duration') or 0.0), 1),
                    'segment_count': len(segments),
                    'error': err_msg,
                    'elapsed_s': elapsed,
                }
            )
            print(
                f"  [{i:02d}/{len(selected_pairs):02d}] orig={cand['orig_id']} "
                f"({orig.get('duration', 0):.0f}s, {len(segments)} segs) -> ERROR: {err_msg} | {elapsed}s",
                flush=True,
            )
            continue
        elapsed = round(time.time() - t0, 1)

        raw_hooks, raw_recipes = _load_raw_chunk_extractions(
            segments=segments,
            settings=settings,
            reference_text=reference_text,
            analysis_cache_dir=analysis_cache_dir,
        )

        hook_eval = evaluate_hook_hit(
            short_cues=short['segments'],
            original_segments=segments,
            predicted_hooks=analyzed['hooks'],
            raw_hooks=raw_hooks,
        )
        recipe_eval = evaluate_recipe_recall(
            short_cues=short['segments'],
            original_segments=segments,
            predicted_recipes=analyzed['recipes'],
            raw_recipes=raw_recipes,
        )
        recipe_dur_s = _recipe_total_duration_s(analyzed['recipes'], segments)
        usage = analyzed.get('usage') or {}
        total_llm_calls += int(usage.get('calls', 0))
        total_cache_hits += int(usage.get('cache_hits', 0))

        row = {
            'index': i,
            'orig_id': cand['orig_id'],
            'short_id': cand['short_id'],
            'orig_duration_s': round(float(orig.get('duration') or 0.0), 1),
            'short_duration_s': round(float(short.get('duration') or 0.0), 1),
            'orig_sub_source': orig.get('subtitle_source'),
            'short_sub_source': short.get('subtitle_source'),
            'hook_count': len(analyzed['hooks']),
            'recipe_count': len(analyzed['recipes']),
            'recipe_duration_s': recipe_dur_s,
            'missing_items_count': len(analyzed.get('missing_items') or []),
            'elapsed_s': elapsed,
            'hook': hook_eval,
            'recipe': recipe_eval,
        }
        per_video_results.append(row)

        hook_tag = (
            f"HIT@#{hook_eval['best_rank']}" if hook_eval['hit_top10']
            else f"MISS({hook_eval['failure_category']})"
        )
        print(
            f"  [{i:02d}/{len(selected_pairs):02d}] orig={cand['orig_id']} ({row['orig_duration_s']:.0f}s) -> "
            f"Hook: {hook_tag} (ov={hook_eval['best_overlap']:.2f}) | "
            f"Recipe: {recipe_eval['recall']*100:5.1f}% "
            f"(spoken {recipe_eval['spoken_recall']*100:5.1f}%, {recipe_eval['covered_body_cues']}/{recipe_eval['total_body_cues']}) | "
            f"dur={recipe_dur_s:5.1f}s | fail={recipe_eval['failures']} | {elapsed}s",
            flush=True,
        )

    summary = aggregate_benchmark_results(per_video_results)
    summary['analysis_version'] = analysis.VERSION
    summary['use_audio'] = use_audio
    summary['backend'] = settings['backend']
    summary['model'] = settings['model']
    summary['unique_channels'] = len({p['cand']['channel'] for p in selected_pairs})
    summary['llm_calls'] = total_llm_calls
    summary['llm_cache_hits'] = total_cache_hits
    summary['failed_count'] = len(failed_videos)

    report = {
        'summary': summary,
        'per_video': per_video_results,
        'failed_videos': failed_videos,
    }
    reports_dir = cache_root / 'reports'
    reports_dir.mkdir(parents=True, exist_ok=True)
    mode_tag = 'audio' if use_audio else 'subonly'
    report_path = reports_dir / f'benchmark_v{analysis.VERSION}_{mode_tag}.json'
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')

    print('\n=== Benchmark Summary ===')
    print(f"Samples:              {summary['sample_count']} ({summary['unique_channels']} unique channels, {len(failed_videos)} errors)")
    print(f"Analysis Version:     v{summary['analysis_version']} (audio={use_audio}, {settings['backend']}/{settings['model']})")
    print(
        f"Hook Hit Rate Top-10: {summary['hook_top10_rate']*100:.1f}% "
        f"(baseline >= {HOOK_BASELINE*100:.0f}% -> {'PASS' if summary['meets_hook_baseline'] else 'BELOW'})"
    )
    print(f"Hook Hit Rate Top-3:  {summary['hook_top3_rate']*100:.1f}%")
    print(
        f"Recipe Recall (mean): {summary['recipe_recall_mean']*100:.1f}% "
        f"(micro: {summary['recipe_recall_micro']*100:.1f}%, "
        f"baseline >= {RECIPE_BASELINE*100:.0f}% -> {'PASS' if summary['meets_recipe_baseline'] else 'BELOW'})"
    )
    print(
        f"Spoken Recipe Recall: {summary['spoken_recipe_recall_mean']*100:.1f}% "
        f"(micro: {summary['spoken_recipe_recall_micro']*100:.1f}%)"
    )
    print(f"Avg Recipe Duration:  {summary['avg_recipe_duration_s']:.1f}s (budget <= 180.0s)")
    print(f"Hook Failure Breakdown:   {summary['hook_failures']}")
    print(f"Recipe Failure Breakdown: {summary['recipe_failures']}")
    print(f"LLM calls / cache hits:   {total_llm_calls} / {total_cache_hits}")
    print(f"Local report saved:       {report_path}")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Offline sample benchmark for recipe_compressor.')
    parser.add_argument('--sheet-url', default=None, help='Google Sheet URL (defaults to config.json shorts_sheet_url)')
    parser.add_argument('--limit', type=int, default=18, help='Number of diverse caption pairs to benchmark (default: 18)')
    parser.add_argument('--audio', action='store_true', help='Enable FFmpeg lightweight audio silence/energy analysis')
    parser.add_argument('--cache-dir', default=str(DEFAULT_CACHE_DIR), help='Local cache directory outside git repo')
    parser.add_argument('--backend', default=None, help='Override LLM backend')
    parser.add_argument('--model', default=None, help='Override LLM model')
    parser.add_argument('--max-scan', type=int, default=93, help='Maximum sheet candidates to scan for Korean captions')
    parser.add_argument('--min-orig-duration', type=float, default=180.0, help='Minimum original video duration in seconds')
    args = parser.parse_args(argv)

    run_benchmark(
        sheet_url=args.sheet_url,
        limit=max(1, args.limit),
        use_audio=bool(args.audio),
        cache_dir=Path(args.cache_dir),
        backend_override=args.backend,
        model_override=args.model,
        max_scan=max(1, args.max_scan),
        min_orig_duration=max(0.0, args.min_orig_duration),
    )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
