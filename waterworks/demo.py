"""Self-contained demonstration network and a three-crew outage exercise."""

from .network import Customer, Network, Pipe, Source
from .operations import Operations, RetentionPolicy
from .temporary import BackupStock


def build_demo(retention=None):
    network = Network(
        pipes=[
            Pipe('north-feed', 'plant', 'north', 10, 'V1', 'north'),
            Pipe('clinic-line', 'north', 'clinic', 8, 'V2', 'north'),
            Pipe('south-feed', 'plant', 'south', 6, 'V3', 'south'),
            Pipe('intertie', 'south', 'north', 2, 'V4', 'south'),
        ],
        sources=[Source('plant', 'plant', 16), Source('reserve', 'depot', 12)],
        customers=[
            Customer('clinic', 'clinic', 5, frozenset({'plant', 'reserve'}), critical=True),
            Customer('north-homes', 'north', 3, frozenset({'plant'})),
            Customer('south-homes', 'south', 4, frozenset({'plant'})),
        ],
    )
    return Operations(network, network.state(dict.fromkeys(network.valves, True)),
                      [BackupStock('reserve', 12)], retention=retention)


def run_demo():
    ops = build_demo()
    ops.submit('WO-1', valves=['V1'], segments=['clinic-line'])
    ops.approve('WO-1', 'duty officer')
    ops.handoff('WO-1', 'isolation crew')
    ops.reserve('WO-1', 'R-1', 'clinic', 'reserve', 4)
    ops.confirm('R-1')
    ops.isolate('WO-1', 'isolation crew')
    ops.dispatch('R-1', 'temporary supply crew')
    ops.deliver('R-1', 'temporary supply crew', 2)
    ops.return_water('R-1', 'reserve', 2)
    ops.reopen_valve('WO-1', 'V1', 'restoration crew')
    for segment in ('north-feed', 'clinic-line'):
        ops.verify_valve('WO-1', segment, 'restoration crew')
        ops.flush('WO-1', segment, 'restoration crew')
        ops.report_lab('WO-1', segment, 'laboratory', True)
    ops.complete('WO-1')
    return ops.settle_event()


def handoff_drill(retention=None):
    """Shift-handover exercise with bounded flip retention.

    V1 stays closed while clinic-line is fed through the V4 intertie. V4's
    telemetry loss and reconfirmation drive the first withdrawal/recovery;
    a laboratory fail/pass revision drives the second. Returns the operations
    instance together with the action sequence numbers of the four flips and
    of the later repeated observations.
    """
    ops = build_demo(retention)
    ops.submit('WO-1', valves=['V1'], segments=['clinic-line'])
    ops.approve('WO-1', 'duty officer')
    ops.handoff('WO-1', 'isolation crew')
    ops.reserve('WO-1', 'R-1', 'clinic', 'reserve', 4)
    ops.confirm('R-1')
    ops.isolate('WO-1', 'isolation crew')
    # V1 remains closed; the intertie (V4 open) keeps the clinic branch live,
    # so clinic-line is accepted while north-feed stays withdrawn.
    ops.verify_valve('WO-1', 'clinic-line', 'restoration crew')
    ops.flush('WO-1', 'clinic-line', 'restoration crew')
    ops.report_lab('WO-1', 'clinic-line', 'laboratory', True)
    accepted = ops.acceptance('WO-1', 'clinic-line')
    assert accepted.restored
    # Intertie telemetry lost: the clinic inlet loses its only source even
    # though the segment's own valve position and three evidences are unchanged.
    ops.observe_valve('V4', None, 'monitor')
    first_withdrawal = ops.action_sequence
    assert not ops.acceptance('WO-1', 'clinic-line').restored
    # Reconfirmed open: the still-valid evidence restores acceptance directly.
    ops.observe_valve('V4', True, 'monitor')
    first_recovery = ops.action_sequence
    assert ops.acceptance('WO-1', 'clinic-line').restored
    # Laboratory revision within one acceptance revision: fail then pass.
    ops.report_lab('WO-1', 'clinic-line', 'lab-b', False)
    second_withdrawal = ops.action_sequence
    assert not ops.acceptance('WO-1', 'clinic-line').restored
    ops.report_lab('WO-1', 'clinic-line', 'lab-b', True)
    second_recovery = ops.action_sequence
    assert ops.acceptance('WO-1', 'clinic-line').restored
    flip_sequences = (first_withdrawal, first_recovery,
                      second_withdrawal, second_recovery)
    # Repeated identical reports after the second rewatering must not grow
    # retention or disturb the stored credentials.
    repeats_before = ops.action_sequence
    for _ in range(200):
        ops.observe_valve('V4', True, 'monitor')
    repeats_after = ops.action_sequence
    ops.reopen_valve('WO-1', 'V1', 'restoration crew')
    ops.verify_valve('WO-1', 'north-feed', 'restoration crew')
    ops.flush('WO-1', 'north-feed', 'restoration crew')
    ops.report_lab('WO-1', 'north-feed', 'laboratory', True)
    ops.complete('WO-1')
    return {
        'ops': ops,
        'flip_sequences': flip_sequences,
        'repeats_before': repeats_before,
        'repeats_after': repeats_after,
    }


def default_handoff_drill():
    return handoff_drill(RetentionPolicy(limit=2))


if __name__ == '__main__':
    print(run_demo())
