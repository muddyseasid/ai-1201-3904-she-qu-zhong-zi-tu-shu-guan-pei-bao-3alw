from dataclasses import dataclass
from statistics import median

from ..model import ContractError, integer, mapping, number, sequence
from .contracts import ItemAssessment


@dataclass(frozen=True)
class Cultivation:
    baseline: float
    days: int
    maximum_share: float
    max_storage_days: int
    max_packs: int


def settings(raw):
    return Cultivation(number(raw.get('base_temp',8),'base temperature',-10,45),
                       integer(raw.get('window_days',10),'sowing days',3,30),
                       number(raw.get('max_drawdown',.45),'available inventory share',.05,1),
                       integer(raw.get('max_storage_days',120),'seed storage days',1,1000),
                       integer(raw.get('max_packs',500),'max packs per loan',1,5000))


def daily_temperatures(values, start, horizon):
    observed = {}
    for raw in sequence(values,'soil forecast',75):
        data = mapping(raw,'day forecast')
        when = integer(data.get('day'),'day')
        if not start <= when < start+horizon:
            continue
        low = number(data.get('min'),'daily low',-50,60)
        high = number(data.get('max'),'daily high',low,65)
        observed.setdefault(when,[]).append((low+high)/2)
    return {when:median(samples) for when,samples in observed.items()}


def thermal_budget(readings, floor, assume, horizon):
    enough = 0.0
    for temperature in readings.values():
        enough += max(0,temperature-floor)
    coverage = len(readings)/horizon
    if coverage < .5:
        return enough, 'soil_observations_incomplete'
    warm_days = sum(day>=assume for day in readings.values())
    return enough, 'steady_soil' if warm_days*2>=len(readings) else 'variable_soil'


def seed_sample(record):
    """Resolve a reported germination check.

    Returns (rate, problem). A missing report yields (None, '') so the caller
    keeps the requested packs: without a reported check no high default rate may
    be assumed and no compensation is granted.
    """
    measure = record.get('germination')
    if measure is None:
        return None, ''
    result = mapping(measure,'seedling observation')
    tests = integer(result.get('tested'),'number tested',1,500)
    emerged = integer(result.get('sprouted'),'sprouted',0,tests)
    boundary = number(result.get('target',.65),'germination target',0,1)
    # Add two neutral seed observations to avoid a tiny sample scoring as certain.
    fraction = (emerged+1)/(tests+2)
    if fraction<boundary:
        return fraction,'GERMINATION_TEST_BELOW_LIMIT'
    return fraction,''


def draw_plan(record, demand, rule):
    """Packs that must leave the library so the requested seedlings can emerge.

    With a reported germination rate the draw is rounded up to whole packs;
    without a report only the originally requested packs are drawn and no
    default germination quota is assumed. The actual occupation (compensation
    included) must stay within both the group share quota and the per-loan pack
    ceiling, otherwise the basket is refused.
    """
    quality, problem = seed_sample(record)
    if problem:
        return None, problem
    packs = demand if quality is None else int((demand+quality-1e-9)//quality)
    if packs > rule.max_packs:
        return None, 'LOAN_PACK_LIMIT'
    return {'rate': quality, 'packs': packs, 'base_packs': demand,
            'compensation_packs': packs-demand}, ''


def rotation(record, requested):
    if not requested:
        return True
    terms = sequence(record.get('rest_periods',[]),'rotation rules',35)
    for item in terms:
        declaration = mapping(item,'rotation category')
        category = declaration.get('after')
        if category!=requested:
            continue
        fallow = integer(declaration.get('days'),'fallow days',0,365)
        elapsed = integer(record.get('site_rest_days',0),'elapsed rest',0,1000)
        if fallow>elapsed:
            return False
    return True


def packet_receipt(row, plan, available):
    inventory = {'lot': row['key'], 'allowed_draw': available,
                 'requested_packs': plan['base_packs'], 'issued_packs': plan['packs'],
                 'compensation_packs': plan['compensation_packs']}
    if plan['rate'] is not None:
        inventory['germination_rate'] = round(plan['rate'], 4)
    else:
        inventory['germination'] = 'unreported'
    return inventory


def received_aslot(raw, at):
    if not raw:
        return []
    accepted = set()
    for value in sequence(raw,'open seed collection',24):
        forecast = mapping(value,'seed-library opening')
        day = integer(forecast.get('day'),'collection day')
        if day<at or forecast.get('disabled') is True:
            continue
        accepted.add(day)
    return sorted(accepted)[:5]


def check(row, request, rule, route):
    record = row['attributes']
    when = request.at//86400
    asked = request.facets.get('qty','1')
    if not asked.isdecimal() or len(asked)>4 or int(asked)<1:
        return ItemAssessment.refuse('INVALID_LOAN_QUANTITY')
    demand = int(asked)
    lots = integer(record.get('sampler_stock',100),'sample stock',0,50000)
    allowed = int(lots*rule.maximum_share)
    plan, problem = draw_plan(record, demand, rule)
    if problem:
        return ItemAssessment.refuse(problem)
    # Compensation packs occupy the shared seed library just like requested packs.
    if plan['packs']>allowed:
        return ItemAssessment.refuse('GARDEN_GROUP_SHARE_LIMIT')
    if not rotation(record,request.facets.get('prior_crop')):
        return ItemAssessment.refuse('CROP_ROTATION_WAIT')
    issued = packet_receipt(row,plan,allowed)
    issued['pickup_days'] = received_aslot(record.get('pickup_calendar',[]),when)
    packed = integer(record.get('packed_day',when),'packed day',0,when)
    if when-packed>rule.max_storage_days:
        return ItemAssessment.refuse('LOT_REQUIRES_FRESH_TEST')
    if 'soil' not in record:
        return ItemAssessment(.95,{'sowing':'unverified_soil','packs_allowed':allowed,'inventory':issued})
    reads = daily_temperatures(record['soil'],when,rule.days)
    threshold = number(record.get('degree_day_target',12),'degree-day target',1,500)
    budget, interpretation = thermal_budget(reads,rule.baseline,rule.baseline+2,rule.days)
    if interpretation=='steady_soil' and budget<threshold:
        return ItemAssessment.refuse('INSUFFICIENT_SOIL_HEAT')
    return ItemAssessment(.8+min(.35,budget/threshold*.25),{'sowing':interpretation,'degree_days':round(budget,2),'inventory':issued})
