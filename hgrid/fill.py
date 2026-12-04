"""Power interlock, whole-packet admission and cascade transfer."""
from math import gcd


def power_check(latch, valve, request):
    old_latch = latch.copy()
    reset = request['power_reset']
    if not request['power']:
        if latch['state'] == 'ON':
            latch.update(state='ISOLATED', generation=latch['generation'] + 1)
        reason = 'POWER_OFF'
    elif latch['state'] == 'ISOLATED':
        if reset == latch['generation']:
            latch['state'] = 'ON'
            reason = 'RESET_ACCEPTED'
        else:
            reason = 'RESET_REQUIRED' if reset is None else 'RESET_GENERATION_MISMATCH'
    else:
        reason = 'ON' if reset is None else 'RESET_NOT_APPLICABLE'
    frozen = latch['state'] == 'ISOLATED'
    if frozen:
        valve['state'] = 'ISOLATED'
    return frozen, dict(start=old_latch, end=latch.copy(), reset=reset, reason=reason)


def pressures(banks, receiver):
    numerator = receiver['R'] * (4 + receiver['T'])
    divisor = gcd(numerator, 4)
    exact = numerator // 4 if divisor == 4 else f'{numerator // divisor}/{4 // divisor}'
    return banks | {'R': exact}


def transfer(banks, receiver, valve, intake, demand):
    admitted = intake if banks['L'] + intake <= 16 else 0
    rejected = intake - admitted
    banks['L'] += admitted
    cooled = max(0, receiver['T'] - 1)
    inventory = receiver['R']
    selected = 'SHUT'
    amount = 0
    candidates = []
    for name, state in (('L', 'LOW'), ('H', 'HIGH')):
        supply = banks[name]
        maximum = min(demand, supply, 16 - inventory)
        attempts = []
        for q in range(maximum, 0, -1):
            thermal_ok = cooled + q <= 3
            left = 4 * (supply - q)
            right = (inventory + q) * (4 + cooled + q)
            attempts.append(dict(q=q, thermal_ok=thermal_ok, pressure_ok=left >= right,
                                 left=left, right=right))
            if thermal_ok and left >= right:
                selected, amount = state, q
                banks[name] -= q
                break
        candidates.append(dict(bank=name, supply=supply, maximum=maximum, attempts=attempts))
        if amount:
            break
    receiver.update(R=inventory + amount, T=cooled + amount)
    valve['state'] = selected
    reason = 'TRANSFER' if amount else ('ZERO_DEMAND' if not demand else 'NO_SOLUTION')
    return dict(intake=intake, admitted=admitted, bank_full=rejected,
                admission='BANK_FULL' if rejected else ('ACCEPTED' if admitted else 'NO_INTAKE'),
                cooled=cooled, candidates=candidates, valve=selected, q=amount,
                req=demand, shortfall=demand - amount, reason=reason,
                pressures=pressures(banks, receiver))
