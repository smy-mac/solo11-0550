"""Whole-packet adsorption and integer compressor heat gate."""


def condition(beds, compressor, gas, water, cooling):
    active = next(name for name, bed in beds.items() if bed['active'])
    standby = 'B' if active == 'A' else 'A'
    capacities = {name: 4 - bed['front'] for name, bed in beds.items()}
    chosen = active
    if gas and capacities[active] < water <= capacities[standby]:
        chosen = standby
        beds[active]['active'] = False
        beds[standby]['active'] = True
    adsorbed = min(water, capacities[chosen]) if gas else 0
    beds[chosen]['front'] += adsorbed
    residual = water - adsorbed
    bed_record = dict(gas=gas, water=water, active_start=active, active_end=chosen,
                      capacities=capacities, switched=chosen != active, adsorbed=adsorbed,
                      wet_water=residual, wet_gas=gas if residual else 0)
    recirculation = candidate = output = heat_reject = 0
    stage_heat = heat = None
    if not gas:
        state = 'IDLE'
    elif residual:
        state = 'WET_REJECT'
    else:
        recirculation = gas // 3
        candidate = gas - recirculation
        stage_heat = 2 * candidate + 2
        heat = max(0, stage_heat - cooling)
        if heat <= 2:
            output = candidate
            state = 'READY'
        else:
            heat_reject = candidate
            state = 'HOT_REJECT'
    compressor.update(state=state, cooling=cooling, recirculation=recirculation,
                      candidate=candidate, stage_heat=stage_heat, heat=heat,
                      gas_out=output, heat_reject=heat_reject, admitted=0)
    return output, bed_record
