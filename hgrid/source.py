"""Polarization, differential latch and liquid separation."""


def separate(tank, latch, request):
    current = request['i']
    loss = current // 4
    gas = current - loss
    difference = abs(request['a'] - request['b'])
    reset = request['cross_reset']
    old_latch = latch.copy()
    if difference > 2:
        if latch['state'] == 'OPEN':
            latch.update(state='LOCKED', generation=latch['generation'] + 1)
        reason = 'DIFFERENCE_HIGH'
    elif latch['state'] == 'LOCKED':
        if reset == latch['generation']:
            latch['state'] = 'OPEN'
            reason = 'RESET_ACCEPTED'
        else:
            reason = 'RESET_REQUIRED' if reset is None else 'RESET_GENERATION_MISMATCH'
    else:
        reason = 'OPEN' if reset is None else 'RESET_NOT_APPLICABLE'
    start = tank['V']
    drain = request['drain']
    locked = latch['state'] == 'LOCKED'
    captured = 0 if locked else min(gas, 4, 4 - (start - drain))
    tank['V'] = start - drain + captured
    output = (0, 0) if locked else (gas, gas - captured)
    sink = gas if locked else 0
    evidence = dict(i=current, e=loss, n=gas, d=difference, drain=drain, captured=captured,
                    V_start=start, V_end=tank['V'], latch_start=old_latch, latch_end=latch.copy(),
                    reset=reset, reason=reason, gas_out=output[0], water_out=output[1],
                    cross_gas=sink, cross_water=sink)
    return output, evidence
