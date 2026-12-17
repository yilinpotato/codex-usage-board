"""Estimate relative subscription-quota consumption from observed account changes."""
from collections import Counter, deque
from itertools import groupby
from statistics import median


def interval_samples(db, minutes, as_of):
    """Disjoint intervals ending before the report, each within one upstream window."""
    since = as_of - 28 * 86400
    observations = db.execute("""
        SELECT ts, reset, used FROM scoped_snapshots WHERE minutes=? AND ts>=? AND ts<?
        ORDER BY ts,(source='live') DESC,reset DESC,used DESC""", (minutes,since,as_of))
    usage = iter(db.execute("""
        SELECT ts,model,input+output AS n FROM attributable_usage WHERE ts>=? AND ts<?
        ORDER BY ts""", (since,as_of)))
    event = next(usage,None)
    result = deque(maxlen=1200)
    start = previous = None
    tokens = Counter()
    for ts, readings in groupby(observations, key=lambda row: row['ts']):
        snap = next(readings)
        # An old device can replay a stale window seconds after a real rollover.
        if previous and snap['reset'] < previous['reset']-120:
            continue
        while event is not None and event['ts'] <= ts:
            tokens[event['model']] += event['n']
            event = next(usage,None)
        gap = 90*60
        broken = (previous is None or ts-previous['ts']>gap
                  or abs(snap['reset']-previous['reset'])>120
                  or snap['used']<previous['used'] or ts>previous['reset'])
        if broken or ts-start['ts']>4*3600:
            start = snap
            tokens.clear()
        previous = snap
        delta = snap['used']-start['used']
        # Pool flat observations until a meaningful change; otherwise tokens just
        # before a rounded 1-point increment can disappear from calibration.
        if delta < 1 or (delta < 2 and ts-start['ts']<300):
            continue
        total = sum(tokens.values())
        if total and tokens[None] <= 0.05*total:
            mix = {name:n/total for name,n in tokens.items() if name and n}
            result.append((ts,mix,delta/total))
        start = snap
        tokens.clear()
    return result


def model_weights(samples, as_of):
    """Fit relative quota per raw token, shrinking uncertain coefficients to 1."""
    # Distinct, model-dominated intervals are needed to disentangle mixtures.
    support = Counter(name for _,mix,_ in samples for name,share in mix.items() if share>=0.60)
    names = [name for name,n in support.most_common(24) if n>=3]
    while len(names)>=2:
        eligible = [(ts,mix,rate) for ts,mix,rate in samples
                    if sum(mix.get(name,0) for name in names)>=0.9]
        supported = [name for name in names if sum(mix.get(name,0)>=0.60 for _,mix,_ in eligible)>=3]
        if names==supported:
            break
        names = supported
    else:
        return {}
    reference = median(rate for _,_,rate in eligible)
    # Rows are relative rates (percentage points per token). Clip extreme ratios
    # and decay evidence with a seven-day half-life as model behavior changes.
    rows = []
    for ts,mix,rate in eligible:
        value = min(8,max(0.125,rate/reference))
        rows.append(([mix.get(name,0) for name in names], value-1, 2**((ts-as_of)/(7*86400))))
    # Ridge coordinate descent around a neutral rate, with a bounded influence
    # for outliers (unobserved devices, delayed or quantized upstream updates).
    weights = [1.0]*len(names)
    residuals = [target for _,target,_ in rows]
    for _ in range(20):
        robust = [age / max(1,abs(err)/0.75) for (_,_,age),err in zip(rows,residuals)]
        move = 0.0
        for j,w in enumerate(weights):
            gradient = -(w-1)*0.8
            curvature = 0.8
            for (x,_,_),err,importance in zip(rows,residuals,robust):
                gradient += importance*x[j]*err
                curvature += importance*x[j]*x[j]
            new = min(5.0,max(0.2,w+gradient/curvature))
            change = new-w
            weights[j] = new
            if change:
                for i,(x,_,_) in enumerate(rows):
                    residuals[i] -= x[j]*change
                move = max(move,abs(change))
        if move<0.0001:
            break
    return dict(zip(names,weights))


def history_shares(db, points, weights):
    """Add each change's member mix in one chronological sweep, then show newest first."""
    if not points:
        return []
    # Keep a predecessor for the first visible point when history is truncated.
    limit = 30*24*4 if 'slot' in points[0] else 200
    visible = points[-limit:]
    previous = points[-limit-1] if len(points)>limit else None
    spans = []
    for point in visible:
        cutoff = point['reset'] - point['window_minutes']*60
        same = previous and abs(point['reset']-previous['reset'])<=120
        if 'slot' in point:
            lower = point['slot']
            if not same and cutoff<=point['ts']:
                lower=max(lower,cutoff)
        elif same:
            lower = previous['ts']+1
        else:
            # Include requests at the reset second but never revisit a previous column.
            if previous and abs(previous['reset']-cutoff)<=120 and previous['reset']<=point['ts']:
                cutoff = previous['reset']
            lower = max(cutoff,previous['ts']+1 if previous else 0)
        point['share_start'] = previous['ts'] if same and 'slot' not in point else (lower if lower<=point['ts'] else None)
        point['shares'] = []
        spans.append(lower)
        previous = point
    stream = iter(db.execute("""
        SELECT a.ts,d.user_id,u.name,a.model,a.input+a.output AS tokens,a.estimate_minutes
        FROM attributable_usage a JOIN devices d ON d.id=a.device_id JOIN users u ON u.id=d.user_id
        WHERE a.ts BETWEEN ? AND ? ORDER BY a.ts""",(min(spans),visible[-1]['ts'])))
    event = next(stream,None)
    for point,lower in zip(visible,spans):
        members = {}
        estimated = 0
        end = point.get('share_end',point['ts']+1)
        while event is not None and event['ts']<end:
            if event['ts']>=lower and event['tokens']>0:
                member = members.setdefault(event['user_id'],dict(id=event['user_id'],name=event['name'],
                                                                  tokens=0,share=0.0))
                member['tokens'] += event['tokens']
                member['share'] += weights.get(event['model'],1.0)*event['tokens']
                if event['estimate_minutes'] is not None:
                    estimated += event['tokens']
            event = next(stream,None)
        total = sum(m['share'] for m in members.values())
        if total:
            if 'slot' in point:
                point['weight_total'] = total
            for member in members.values():
                member['share'] /= total
            point['shares'] = sorted(members.values(),key=lambda m:(-m['share'],m['id']))
            point['estimated_tokens'] = estimated
    return visible[::-1]


def allocate(db, minutes, covered, observed, start, end, distributable):
    totals = list(db.execute("""
        SELECT device_id,model,SUM(input+output) tokens,
               SUM(CASE WHEN ts>=? AND ts<=? THEN input+output ELSE 0 END) covered,
               SUM(CASE WHEN estimate_minutes IS NOT NULL THEN input+output ELSE 0 END) estimated
        FROM attributable_usage WHERE ts>=? AND ts<? GROUP BY device_id,model""",
        (covered,observed,start,end)))
    samples = interval_samples(db,minutes,observed) if any(r['model'] for r in totals) else ()
    weights = model_weights(samples,observed)
    score_total = sum(weights.get(row['model'],1.0)*row['covered'] for row in totals)
    points_per_score = distributable/score_total if score_total else 0.0
    stats = {}
    models = {}
    learned_tokens = total_covered = 0
    for row in totals:
        device, name, tokens, counted, estimated = row
        weight = weights.get(name,1.0)
        points = points_per_score*weight*counted
        item = stats.setdefault(device,{'tokens':0,'pct':0.0,'models':[]})
        item['tokens'] += tokens
        if estimated:
            item['estimated_tokens'] = item.get('estimated_tokens',0)+estimated
        item['pct'] += points
        item['models'].append({'model':name,'tokens':tokens,'pct':points})
        detail = models.setdefault(name,{'model':name,'tokens':0,'weight':weight,'pct':0.0})
        detail['tokens'] += tokens
        detail['pct'] += points
        total_covered += counted
        if name in weights:
            learned_tokens += counted
    info = dict(method='historical' if learned_tokens else 'tokens', samples=len(samples),
                coverage=learned_tokens/total_covered if total_covered else 0, weights=weights,
                models=sorted(models.values(),key=lambda row:-row['tokens']))
    return stats,total_covered,info
