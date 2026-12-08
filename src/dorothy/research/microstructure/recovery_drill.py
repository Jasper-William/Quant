"""Once-per-role recovery drills using the Stage 2 historical schedule."""
from .capture_policy import STAGE2_PRODUCTS


class RecoveryDrill:
    def __init__(self, schedule=(('depth',3600),('trade',3660)), *, recovery_seconds=90):
        self.schedule = schedule
        self.recovery_seconds = recovery_seconds
        self.state = {role:{'status':'NOT_RUN','due_seconds':seconds,'proofs':{}}
                      for role,seconds in schedule}
        self.started = None

    def begin(self, now):
        self.started = now

    def targets(self, generation, now, ready):
        role = generation.rsplit(':',2)[-2]
        for selected, _ in self.schedule:
            state = self.state[selected]
            if state['status']=='PASS':
                continue
            if state['status']=='PENDING' and now-state['trigger_monotonic'] > self.recovery_seconds:
                state['status'] = 'FAIL'
            if (role != selected or state['status'] != 'NOT_RUN' or
                    now-self.started < state['due_seconds'] or {symbol for symbol,_ in ready} != STAGE2_PRODUCTS):
                return False
            state.update(status='PENDING', trigger_monotonic=now, old_generation=generation,
                         before=[{'symbol':symbol,'channel':channel,**data}
                                 for (symbol,channel),data in sorted(ready.items())])
            return True
        return False

    def observe(self, gap):
        role = gap['role']
        state = self.state.get(role)
        if (state is None or state['status'] != 'PENDING' or
                gap['trigger_reason'] != 'CONTROLLED_RECOVERY_DRILL' or gap['old_generation'] != state['old_generation']):
            return
        required = ('ack_ms','evidence_receipt','first_valid_ms','new_generation','reconnect_ms')
        valid = (all(key in gap for key in required)
                 and gap['detected_ms'] <= gap['reconnect_ms'] <= gap['ack_ms'] <= gap['first_valid_ms']
                 and 0 <= gap['recovery_duration_ms'] <= self.recovery_seconds*1000
                 and gap['old_generation'] != gap['new_generation']
                 and gap['validation']=='VERIFIED_DURABLE_MARKET_DATA'
                 and (role != 'depth' or gap['ack_ms'] <= gap.get('snapshot_ms',-1) <= gap['first_valid_ms']))
        state['proofs'][gap['symbol']] = gap
        if not valid:
            state['status'] = 'FAIL'
        elif state['proofs'].keys() == STAGE2_PRODUCTS:
            state['status'] = 'PASS'

    def report(self):
        return {role:state | {'status':'FAIL' if state['status']=='PENDING' else state['status']}
                for role,state in self.state.items()}
