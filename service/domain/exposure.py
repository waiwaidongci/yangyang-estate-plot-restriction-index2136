"""Estimate the exposure of signed field releases to current evidence.

A signed release is an observation that was captured as clear
(``field_route_clear``).  The assessment replays every signed release against
the live release version and the live corrective overlay, then reports how
many of those releases no longer reproduce the result that was signed.  The
replay is exhaustive rather than a sample, so the reported rate is the exact
population rate and plots that contributed only one case remain visible.

The one-sided 95% upper bound is the exact Clopper-Pearson bound for the
observed binomial proportion.  It is reported next to the aggregate rate and
next to every plot, because a single-case plot would otherwise disappear into
a pooled number.

Nothing about an assessment survives a head change: the assessment identifier
binds the release version, the incident watermark and the full assessed case
set.  A caller can therefore hand an old identifier back and receive a
structured stale conflict, while a plain rerun under unchanged heads always
recomputes the same identifier and the same answer.
"""
from collections import Counter, defaultdict
import json
import math
import re

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import decisions, journal, semantics, withdrawals

RELEASED = semantics.CONFIRMED
ASSESSMENT_ID = re.compile(r'[0-9a-f]{64}\Z')
ALPHA = 0.05
SMALL_PLOT_RELEASES = 5


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS release_exposure(
        sequence INTEGER PRIMARY KEY, assessment_id TEXT NOT NULL UNIQUE,
        version INTEGER NOT NULL, incident_sequence INTEGER NOT NULL,
        batch_size INTEGER NOT NULL, result TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')


# --- exact binomial upper bound -------------------------------------------

def _beta_continued_fraction(a, b, x):
    """Continued fraction for the incomplete beta function (Lentz)."""
    maximum, epsilon, tiny = 300, 3e-14, 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < tiny:
        d = tiny
    d = 1.0 / d
    result = d
    for m in range(1, maximum + 1):
        m2 = 2 * m
        coefficient = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + coefficient * d
        if abs(d) < tiny:
            d = tiny
        c = 1.0 + coefficient / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        result *= d * c
        coefficient = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + coefficient * d
        if abs(d) < tiny:
            d = tiny
        c = 1.0 + coefficient / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        result *= delta
        if abs(delta - 1.0) < epsilon:
            break
    return result


def regularized_beta(a, b, x):
    """Regularized incomplete beta I_x(a,b) for positive a and b."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    factor = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
        + a * math.log(x) + b * math.log1p(-x)
    )
    if x < (a + 1.0) / (a + b + 2.0):
        return factor * _beta_continued_fraction(a, b, x) / a
    return 1.0 - factor * _beta_continued_fraction(b, a, 1.0 - x) / b


def _beta_quantile(a, b, probability):
    """Invert the regularized beta CDF by bisection (accuracy about 1e-15)."""
    low, high = 0.0, 1.0
    for _ in range(50):
        middle = (low + high) / 2.0
        if regularized_beta(a, b, middle) < probability:
            low = middle
        else:
            high = middle
    return (low + high) / 2.0


def upper_bound(successes, cases, alpha=ALPHA):
    """One-sided ``1-alpha`` Clopper-Pearson upper bound.

    With one exposed release out of one the bound is 1.0; with no exposed
    release in one case it is 0.95.  A one-case plot therefore reports a
    meaningful ceiling instead of vanishing into an aggregate rate.
    """
    if cases <= 0:
        return 0.0
    if successes <= 0:
        return 1.0 - alpha ** (1.0 / cases)
    if successes >= cases:
        return 1.0
    return _beta_quantile(successes + 1, cases - successes, 1.0 - alpha)


# --- exact replay of one plot ---------------------------------------------

class _LiveEvidence:
    """The current release materialized once, with per-plot models cached.

    Every published record carries a ``<plot>/topology`` posting key, so
    grouping the materialized version by the record's plot is equivalent to
    the per-case posting lookup but avoids one database round trip per case.
    """

    def __init__(self, db, version, watermark):
        self.version = version
        self.watermark = watermark
        self.incidents = withdrawals.active(db, watermark)
        self.grouped = defaultdict(list)
        if version:
            from .postings import Hit
            rows = db.execute('''SELECT record,packet,origin,payload FROM published_record
                WHERE version=? ORDER BY record''', (version,))
            for row in rows:
                content = json.loads(row['payload'])
                self.grouped[content['plot']].append(
                    Hit(row['record'], row['packet'], row['origin'], content))
        self.live_cache = {}

    def live(self, prepared):
        key = (prepared['plot'], tuple(prepared['route']))
        cached = self.live_cache.get(key)
        if cached is not None:
            return cached
        hits = self.grouped.get(prepared['plot'], ())
        result = semantics.evaluate_with_overlay(hits, self.incidents, prepared)
        self.live_cache[key] = result
        return result


class _CaseCatalogue:
    """All captured cases, deduplicated by case identifier.

    ``observation`` is keyed by ``case_id``, so a duplicate row cannot exist,
    but the explicit identity check keeps the "one case counts once" rule
    local to the assessment even if the schema ever changes.
    """

    def __init__(self, rows):
        self.cases = []
        self.scope = []
        self.excluded = []
        seen = set()
        for row in rows:
            if row['case_id'] in seen:
                continue
            seen.add(row['case_id'])
            self.scope.append([row['case_id'], row['signature'], row['status'],
                               row['version'], row['incident_sequence']])
            try:
                prepared = semantics.query(json.loads(row['query']))
            except (ValueError, TypeError):
                self.excluded.append(row['case_id'])
                continue
            self.cases.append((row, prepared))


# --- assessment -----------------------------------------------------------

def _assessment_id(value, label='assessment_id'):
    if not isinstance(value, str) or not ASSESSMENT_ID.fullmatch(value):
        raise ValueError(f'{label} must be a lower-case SHA-256 digest')
    return value


def _guard_heads(db, data):
    version = journal.current(db)
    watermark = withdrawals.sequence(db)
    expected = data.get('expected_version')
    if expected is not None:
        expected = journal.integer(expected, 0, journal.MAX_SEQUENCE, 'expected_version')
        if expected != version:
            raise ServiceError(409, 'assessment_stale',
                               'A new release invalidated the requested assessment')
    expected_watermark = data.get('expected_incident_sequence')
    if expected_watermark is not None:
        expected_watermark = journal.integer(expected_watermark, 0, journal.MAX_SEQUENCE,
                                             'expected_incident_sequence')
        if expected_watermark != watermark:
            raise ServiceError(409, 'assessment_stale',
                               'New or late withdrawal evidence invalidated the requested assessment')
    return version, watermark


def _batch_size(data):
    return journal.integer(data.get('batch_size', 25), 1, 500, 'batch_size')


def _scope_digest(db, version, watermark):
    """Digest of the evidence heads plus the full assessed case set."""
    rows = db.execute('''SELECT case_id,signature,status,version,incident_sequence
        FROM observation ORDER BY case_id''').fetchall()
    return payload_hash({'version': version, 'incident_sequence': watermark,
                         'cases': [[row['case_id'], row['signature'], row['status'],
                                    row['version'], row['incident_sequence']] for row in rows]})


def assess(db, data):
    """Replay signed releases and return the exact exposure assessment."""
    if not isinstance(data, dict):
        raise ValueError('release exposure input must be a JSON object')
    version, watermark = _guard_heads(db, data)
    batch_size = _batch_size(data)

    rows = db.execute('''SELECT case_id,query,version,signature,status,incident_sequence
        FROM observation ORDER BY case_id''').fetchall()
    catalogue = _CaseCatalogue(rows)

    assessment_id = payload_hash({'version': version, 'incident_sequence': watermark,
                                  'cases': catalogue.scope})
    requested = data.get('assessment_id')
    if requested is not None:
        requested = _assessment_id(requested)
        if requested != assessment_id:
            raise ServiceError(409, 'assessment_stale',
                               'The release, incident sequence, or assessed case set changed')

    evidence = _LiveEvidence(db, version, watermark)
    plot_cases = defaultdict(list)
    plot_flipped_ids = defaultdict(list)
    plot_released = Counter()
    plot_flipped = Counter()
    plot_outcome = Counter()
    transitions = Counter()
    flipped_details = []
    released_total = 0
    flipped_total = 0
    outcome_total = 0
    for row, prepared in catalogue.cases:
        live = evidence.live(prepared)
        plot = prepared['plot']
        plot_cases[plot].append(row['case_id'])
        changed = decisions.sign(live) != row['signature']
        outcome_flipped = live['outcome'] != row['status']
        if row['status'] != RELEASED:
            continue
        released_total += 1
        plot_released[plot] += 1
        if changed:
            flipped_total += 1
            plot_flipped[plot] += 1
            plot_flipped_ids[plot].append(row['case_id'])
            transitions[f"{row['status']}->{live['outcome']}"] += 1
        if outcome_flipped:
            outcome_total += 1
            plot_outcome[plot] += 1
        if changed or outcome_flipped:
            flipped_details.append({
                'case': row['case_id'], 'plot': plot,
                'signed_version': row['version'],
                'signed_incident_sequence': row['incident_sequence'],
                'signed_outcome': row['status'],
                'live_outcome': live['outcome'],
                'result_changed': changed,
                'outcome_flipped': outcome_flipped,
            })

    plot_rows = []
    for plot in sorted(plot_cases):
        released = plot_released[plot]
        flipped = plot_flipped[plot]
        outcome = plot_outcome[plot]
        plot_rows.append({
            'plot': plot,
            'cases': len(plot_cases[plot]),
            'released_cases': released,
            'flipped_cases': flipped,
            'unchanged_cases': released - flipped,
            'outcome_flipped_cases': outcome,
            'exposure_rate': flipped / released if released else None,
            'outcome_exposure_rate': outcome / released if released else None,
            'upper_bound_95': upper_bound(flipped, released) if released else None,
            'outcome_upper_bound_95': upper_bound(outcome, released) if released else None,
            'small_sample': released > 0 and released <= SMALL_PLOT_RELEASES,
            'field_return_required': flipped > 0,
            'case_ids': sorted(plot_cases[plot]),
            'flipped_case_ids': sorted(plot_flipped_ids.get(plot, ())),
        })

    batches = []
    for plot in sorted(plot_flipped):
        cases = [item for item in flipped_details
                 if item['plot'] == plot and item['result_changed']]
        cases.sort(key=lambda item: item['case'])
        for offset in range(0, len(cases), batch_size):
            chunk = cases[offset:offset + batch_size]
            batches.append({
                'batch': len(batches) + 1,
                'plot': plot,
                'case_count': len(chunk),
                'case_ids': [item['case'] for item in chunk],
                'cases': chunk,
            })

    overall = {
        'cases': len(rows),
        'assessed_cases': len(catalogue.cases),
        'excluded_cases': len(catalogue.excluded),
        'released_cases': released_total,
        'flipped_cases': flipped_total,
        'unchanged_cases': released_total - flipped_total,
        'outcome_flipped_cases': outcome_total,
        'exposure_rate': flipped_total / released_total if released_total else 0.0,
        'outcome_exposure_rate': outcome_total / released_total if released_total else 0.0,
        'upper_bound_95': upper_bound(flipped_total, released_total),
        'outcome_upper_bound_95': upper_bound(outcome_total, released_total),
        'confidence_level': 1.0 - ALPHA,
        'estimator': 'exact_replay',
        'bound_method': 'clopper_pearson_one_sided',
        'plots': len(plot_rows),
    }
    field_returns = {
        'cases': flipped_total,
        'batch_size': batch_size,
        'batch_count': len(batches),
        'batches': batches,
        'transitions': dict(sorted(transitions.items())),
    }
    result = {
        'version': version,
        'incident_sequence': watermark,
        'assessment_id': assessment_id,
        'stale': False,
        'released_cases': released_total,
        'flipped_cases': flipped_total,
        'outcome_flipped_cases': outcome_total,
        'exposure_rate': overall['exposure_rate'],
        'upper_bound_95': overall['upper_bound_95'],
        'overall': overall,
        'plots': plot_rows,
        'field_returns': field_returns,
        'excluded_cases': catalogue.excluded,
    }
    # Retain the first answer for one assessment identity.  The identity binds
    # the release, the incident watermark and the assessed case set, so a row
    # can never be revived under different evidence.
    exists = db.execute('''SELECT 1 FROM release_exposure
        WHERE assessment_id=?''', (assessment_id,)).fetchone()
    if not exists:
        db.execute('''INSERT INTO release_exposure
            (assessment_id,version,incident_sequence,batch_size,result)
            VALUES(?,?,?,?,?)''',
                   (assessment_id, version, watermark, batch_size, encode(result)))
    return result


def read(db, data):
    """Read back a retained assessment and report whether it is still valid."""
    requested = data.get('assessment_id')
    if requested is not None:
        requested = _assessment_id(requested)
        row = db.execute('''SELECT assessment_id,version,incident_sequence,batch_size,result
            FROM release_exposure WHERE assessment_id=?''', (requested,)).fetchone()
        if row is None:
            raise ServiceError(404, 'assessment_unknown',
                               'No retained release exposure assessment has this identifier')
    else:
        row = db.execute('''SELECT assessment_id,version,incident_sequence,batch_size,result
            FROM release_exposure ORDER BY sequence DESC LIMIT 1''').fetchone()
        if row is None:
            raise ServiceError(404, 'assessment_unknown',
                               'No release exposure assessment has been recorded')
    result = json.loads(row['result'])
    current_version = journal.current(db)
    current_watermark = withdrawals.sequence(db)
    live_identity = _scope_digest(db, current_version, current_watermark)
    result['stale'] = live_identity != row['assessment_id']
    result['current_version'] = current_version
    result['current_incident_sequence'] = current_watermark
    return result
