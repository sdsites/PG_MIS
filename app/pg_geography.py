"""Backward-compatible PG geography helpers; never modify master data."""
import re


def clean_names(values):
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple)):
        raise ValueError('Village/Para must be a list of names.')
    out, seen = [], set()
    for value in values:
        if not isinstance(value, str):
            raise ValueError('Invalid Village/Para name.')
        value = value.strip()
        if value and value.casefold() not in seen:
            out.append(value)
            seen.add(value.casefold())
    return out


def pg_villages(pg):
    values = pg.get('villages')
    if isinstance(values, list) and values:
        return clean_names(values)
    return clean_names([str(pg.get('Village') or pg.get('village') or pg.get('village_name') or pg.get('Village Name') or '')])


def village_display(pg):
    return ', '.join(pg_villages(pg))


def exact_name(value):
    return re.compile(r'^' + re.escape(str(value).strip()) + r'$', re.IGNORECASE)


def block_scope(pg):
    scope = {}
    for field in ('State', 'District', 'Block'):
        value = str(pg.get(field) or '').strip()
        if not value:
            raise ValueError('PG State, District and Block must be assigned first.')
        scope[field] = exact_name(value)
    return scope


def canonical_name(options, name, label):
    value = str(name or '').strip()
    choices = [x for x in options if isinstance(x, str) and x.strip().casefold() == value.casefold()]
    if not choices:
        raise ValueError(f'{label} is not available within the assigned geography.')
    return value if value in choices else sorted(choices)[0]


def gp_options(db, pg):
    return sorted({x for x in db.shg_master.distinct('Gram Panchayat', block_scope(pg)) if isinstance(x, str) and x.strip()}, key=str.casefold)


def village_options(db, pg, gp):
    gp = canonical_name(gp_options(db, pg), gp, 'Gram Panchayat')
    scope = {**block_scope(pg), 'Gram Panchayat': exact_name(gp)}
    return gp, sorted({x for x in db.shg_master.distinct('Village', scope) if isinstance(x, str) and x.strip()}, key=str.casefold)


def resolve_geography(db, pg, gp, villages):
    gp, choices = village_options(db, pg, gp)
    villages = clean_names(villages)
    if not villages:
        raise ValueError('Select at least one Village/Para.')
    return gp, [canonical_name(choices, v, 'Village/Para') for v in villages]


def member_scope(pg, gp=None, villages=None):
    gp = gp if gp is not None else pg.get('Gram Panchayat')
    villages = pg_villages(pg) if villages is None else villages
    if not gp or not villages:
        raise ValueError('Select Gram Panchayat and at least one Village/Para.')
    return {**block_scope(pg), 'Gram Panchayat': exact_name(gp), 'Village': {'$in': [exact_name(v) for v in villages]}}


def add_village_filter(match, value):
    if value:
        match.setdefault('$and', []).append({'$or': [
            {'villages': value},
            {'villages': {'$exists': False}, 'Village': value},
            {'villages': {'$size': 0}, 'Village': value},
            {'villages': None, 'Village': value},
        ]})
    return match
