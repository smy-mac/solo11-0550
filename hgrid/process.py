"""Order the physical stages and reconcile each boundary ledger."""
from copy import deepcopy

from . import fill, source, treat


def inventory(state):
    gas = sum(state.get('banks', {}).values()) + state.get('receiver', {}).get('R', 0)
    water = state.get('tank', {}).get('V', 0)
    water += sum(bed['front'] for bed in state.get('beds', {}).values())
    return {'gas': gas, 'water': water}


def advance(entry, request, before):
    state = deepcopy(before)
    stages = {}
    intake = dict(production=0, moisture=0, boundary_gas=0, boundary_water=0)
    sinks = dict(drain=0, cross_gas=0, cross_water=0, wet_gas=0, wet_water=0,
                 recirculation=0, heat_reject=0, bank_full=0, boundary_gas=0, boundary_water=0)
    status = 'ADVANCED'
    frozen = False
    if 'power_latch' in state:
        frozen, stages['power'] = fill.power_check(state['power_latch'], state['valve'], request)
    if frozen:
        status = 'ISOLATED'
        stages['fill'] = dict(intake=0, admitted=0, q=0, valve='ISOLATED', req=request['req'],
                              shortfall=request['req'], pressures=fill.pressures(state['banks'], state['receiver']))
    elif 'tank' in state and request['drain'] > state['tank']['V']:
        refusal = dict(status='DRAIN_REJECTED', drain=request['drain'], available=state['tank']['V'])
        if 'power' in stages:
            refusal['power'] = stages['power'] | {'end': before['power_latch'], 'applied': False}
        return before, refusal, None, {}
    else:
        gas = water = 0
        if 'tank' in state:
            (gas, water), record = source.separate(state['tank'], state['cross_latch'], request)
            stages['source'] = record
            intake.update(production=record['n'], moisture=record['n'])
            sinks.update({name: record[name] for name in ('drain', 'cross_gas', 'cross_water')})
        if entry == 'source':
            sinks.update(boundary_gas=gas, boundary_water=water)
        if entry == 'treat':
            gas, water = request['gas'], request['water']
            intake.update(boundary_gas=gas, boundary_water=water)
        if 'beds' in state:
            gas, record = treat.condition(state['beds'], state['compressor'], gas, water, request['c'])
            stages['beds'] = record
            stages['compressor'] = state['compressor'].copy()
            sinks.update(wet_gas=record['wet_gas'], wet_water=record['wet_water'],
                         recirculation=state['compressor']['recirculation'],
                         heat_reject=state['compressor']['heat_reject'])
        if entry == 'treat':
            sinks['boundary_gas'] = gas
        if entry == 'fill':
            gas = intake['boundary_gas'] = request['add']
        if 'banks' in state:
            record = fill.transfer(state['banks'], state['receiver'], state['valve'], gas, request['req'])
            stages['fill'] = record
            sinks['bank_full'] = record['bank_full']
            if 'compressor' in stages:
                state['compressor']['admitted'] = stages['compressor']['admitted'] = record['admitted']
    opening, closing = inventory(before), inventory(state)
    balance = {
        'gas': opening['gas'] + intake['production'] + intake['boundary_gas'] - closing['gas']
        - sum(sinks[key] for key in ('cross_gas', 'wet_gas', 'recirculation', 'heat_reject', 'bank_full', 'boundary_gas')),
        'water': opening['water'] + intake['moisture'] + intake['boundary_water'] - closing['water']
        - sum(sinks[key] for key in ('drain', 'cross_water', 'wet_water', 'boundary_water')),
    }
    if any(balance.values()):
        raise RuntimeError(f'unbalanced ledger: {balance}')
    ledger = dict(opening=opening, closing=closing, intake=intake, sinks=sinks, balance=balance)
    return state, dict(status=status, stages=stages), ledger, stages
