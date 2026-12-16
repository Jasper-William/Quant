"""Clock evidence for a formal capture. UTC anchors never follow wall-clock steps."""
from dataclasses import asdict, dataclass
from hashlib import sha256
from statistics import median
import json
import sys
import time

import httpx

NS_MS = 1_000_000
NS_SECONDS = 1_000_000_000
VERSION = 'ALETHEIA_CLOCK_1'
UNTRUSTED = frozenset({'LOCAL_WALL_CLOCK_STEP', 'LOCAL_CLOCK_OFFSET', 'EXCHANGE_TIME_OFFSET',
                       'MONOTONIC_CLOCK_DISCONTINUITY', 'CLOCK_CALIBRATION_UNAVAILABLE'})


@dataclass(frozen=True)
class ClockPolicy:
    max_error_ms: int = 500
    probe_count: int = 5
    recalibrate_seconds: int = 60
    poll_gap_seconds: int = 3

    def __post_init__(self):
        if (type(self.max_error_ms) is not int or not 1 <= self.max_error_ms <= 500
                or type(self.probe_count) is not int or not 5 <= self.probe_count <= 15
                or not 5 <= self.recalibrate_seconds <= 90 or not 1 <= self.poll_gap_seconds <= 5):
            raise ValueError('invalid clock guard policy')


def continuous_clock():
    if sys.platform == 'darwin':
        import ctypes

        class Timebase(ctypes.Structure):
            _fields_ = [('numerator', ctypes.c_uint32), ('denominator', ctypes.c_uint32)]

        system = ctypes.CDLL(None)
        system.mach_timebase_info.argtypes = [ctypes.POINTER(Timebase)]
        system.mach_timebase_info.restype = ctypes.c_int
        system.mach_continuous_time.argtypes = []
        system.mach_continuous_time.restype = ctypes.c_uint64
        base = Timebase()
        if system.mach_timebase_info(ctypes.byref(base)) != 0 or not base.denominator:
            raise RuntimeError('continuous clock unavailable')
        return lambda: system.mach_continuous_time() * base.numerator // base.denominator
    if hasattr(time, 'CLOCK_BOOTTIME'):
        return lambda: time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    raise RuntimeError('continuous clock unavailable')


@dataclass(frozen=True)
class Reading:
    wall_ns: int
    monotonic_ns: int
    continuous_ns: int


class ClockSource:
    def __init__(self, wall=time.time_ns, monotonic=time.monotonic_ns, continuous=None):
        self.wall = wall
        self.monotonic = monotonic
        self.continuous = continuous or continuous_clock()

    def read(self):
        before = self.monotonic()
        wall = self.wall()
        continuous = self.continuous()
        return Reading(wall, (before+self.monotonic())//2, continuous)


def calibrate(rest, source, policy, anchor=None, *, before_sample=None):
    samples = []
    for _ in range(policy.probe_count):
        if before_sample is not None:
            before_sample()
        start = source.read()
        try:
            text = rest.get('time', 'BTC-USDT').rows[0]['ts']
            if not isinstance(text, str) or len(text) != 13 or not text.isascii() or not text.isdigit():
                raise ValueError('invalid exchange clock')
            server = int(text)
        except (ValueError, OSError, httpx.HTTPError, KeyError, IndexError, TypeError) as exc:
            finish = source.read()
            samples.append({'start':asdict(start),'finish':asdict(finish),'error':type(exc).__name__})
            continue
        finish = source.read()
        rtt = (finish.monotonic_ns-start.monotonic_ns)/NS_MS
        wall_ms = (start.wall_ns+finish.wall_ns)/(2*NS_MS)
        base_ms = wall_ms if anchor is None else (anchor.utc_ms(start)+anchor.utc_ms(finish))/2
        error = abs((finish.wall_ns-start.wall_ns)/NS_MS-rtt)
        suspension = abs((finish.continuous_ns-start.continuous_ns)/NS_MS-rtt)
        samples.append({'start':asdict(start),'finish':asdict(finish),'server_ms':server,'rtt_ms':rtt,
                        'wall_offset_ms':server-wall_ms, 'anchor_offset_ms':server-base_ms,
                        'usable':0 <= rtt and max(error,suspension) <= policy.max_error_ms})
    body = {'version':VERSION, 'method':'median of three lowest RTT samples', 'samples':samples,
            'offset_ms':None, 'uncertainty_ms':None, 'status':'CLOCK_CALIBRATION_UNAVAILABLE'}
    usable = [sample for sample in samples if sample.get('usable')]
    if len(usable) >= 5:
        best = sorted(usable,key=lambda sample:sample['rtt_ms'])[:3]
        offsets = [sample['anchor_offset_ms'] for sample in best]
        walls = [sample['wall_offset_ms'] for sample in usable]
        offset = median(offsets)
        uncertainty = max(abs(sample['anchor_offset_ms']-offset)+sample['rtt_ms']/2+1 for sample in best)
        spread = max(walls)-min(walls)
        a, b = Reading(**usable[0]['start']), Reading(**usable[-1]['finish'])
        jumped = abs((b.wall_ns-a.wall_ns)-(b.monotonic_ns-a.monotonic_ns))/NS_MS
        suspended = abs((b.continuous_ns-a.continuous_ns)-(b.monotonic_ns-a.monotonic_ns))/NS_MS
        status = 'TRUSTED'
        if max(spread,jumped,suspended) > policy.max_error_ms:
            status = 'LOCAL_CLOCK_OFFSET'
        elif abs(median(walls)) > policy.max_error_ms:
            status = 'LOCAL_CLOCK_OFFSET'
        elif uncertainty > policy.max_error_ms:
            status = 'CLOCK_CALIBRATION_UNAVAILABLE'
            body['reason'] = 'UNCERTAINTY_EXCEEDS_POLICY'
        body.update(offset_ms=offset,uncertainty_ms=uncertainty,wall_offset_ms=median(walls),
                    spread_ms=spread,status=status)
    digest = sha256(json.dumps(body,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
    return body | {'calibration_id':digest}


class CaptureClock:
    def __init__(self, source, policy, calibration):
        if calibration['status'] != 'TRUSTED':
            raise ValueError('formal clock calibration is untrusted')
        self.source, self.policy = source, policy
        self.anchor = source.read()
        previous = Reading(**calibration['samples'][-1]['finish'])
        delta = self.anchor.monotonic_ns-previous.monotonic_ns
        if delta < 0 or delta > policy.recalibrate_seconds*NS_SECONDS or any(
                abs(value-delta) > policy.max_error_ms*NS_MS for value in (
                    self.anchor.wall_ns-previous.wall_ns,self.anchor.continuous_ns-previous.continuous_ns)):
            raise ValueError('formal clock calibration is stale or discontinuous')
        self.offset_ns = round(calibration['offset_ms']*NS_MS)
        self.calibration = calibration
        self.initial_uncertainty_ms = calibration['uncertainty_ms']
        self.calibrations = [calibration]
        self.anomalies = []
        self.timeline = []
        self.last_poll = self.anchor
        self.status = 'TRUSTED'
        self.safety_stop = False
        self.last_monotonic = self.anchor.monotonic_ns
        self.started = None

    def utc_ms(self, reading):
        return (self.anchor.wall_ns+self.offset_ns+reading.monotonic_ns-self.anchor.monotonic_ns)//NS_MS

    def start(self):
        self.started = self.sample(poll=True)
        if self.status != 'TRUSTED':
            raise ValueError('formal clock changed before capture start')
        return self.utc_ms(self.started)

    def availability_ms(self):
        return self.utc_ms(self.source.read()) + int(self.initial_uncertainty_ms+1)

    def metadata(self):
        return {'version':VERSION,'anchor':asdict(self.anchor),'clock_policy':asdict(self.policy),
                'anchor_offset_ns':self.offset_ns,'start':asdict(self.started),
                'initial_calibration_id':self.calibrations[0]['calibration_id']}

    def mark(self, code, reading, **evidence):
        if self.status == 'TRUSTED' or (code == 'MONOTONIC_CLOCK_DISCONTINUITY' and not self.safety_stop):
            self.anomalies.append({'status':code,'utc_ms':self.utc_ms(reading),
                                   'last_trusted_poll_ns':self.last_poll.monotonic_ns,
                                   'reading':asdict(reading),**evidence})
            self.status = code
        if code == 'MONOTONIC_CLOCK_DISCONTINUITY':
            self.safety_stop = True

    def sample(self, *, poll=False):
        reading = self.source.read()
        elapsed = reading.monotonic_ns-self.anchor.monotonic_ns
        wall = (reading.wall_ns-self.anchor.wall_ns-elapsed)/NS_MS
        continuous = (reading.continuous_ns-self.anchor.continuous_ns-elapsed)/NS_MS
        limit = self.policy.max_error_ms
        if (reading.monotonic_ns < self.last_monotonic or abs(continuous) > limit or
                (poll and reading.monotonic_ns-self.last_poll.monotonic_ns > self.policy.poll_gap_seconds*NS_SECONDS)):
            self.mark('MONOTONIC_CLOCK_DISCONTINUITY',reading,continuous_divergence_ms=continuous,
                      poll_gap_ms=(reading.monotonic_ns-self.last_poll.monotonic_ns)/NS_MS)
        elif abs(wall)>limit:
            self.mark('LOCAL_WALL_CLOCK_STEP',reading,wall_divergence_ms=wall)
        self.last_monotonic = max(self.last_monotonic,reading.monotonic_ns)
        if poll:
            if not self.timeline or reading.monotonic_ns-self.timeline[-1]['monotonic_ns'] >= 10*NS_SECONDS:
                self.timeline.append(asdict(reading) | {'utc_ms':self.utc_ms(reading),'status':self.status,
                                     'wall_divergence_ms':wall,'continuous_divergence_ms':continuous})
            self.last_poll = reading
        return reading

    def stamp(self, reading):
        return {'version':VERSION,'wall_ns':reading.wall_ns,'monotonic_ns':reading.monotonic_ns,
                'anchored_utc_ms':self.utc_ms(reading),'calibration_id':self.calibration['calibration_id'],
                'exchange_clock_offset_estimate_ms':self.calibration['wall_offset_ms'],
                'exchange_offset_ms':self.calibration['offset_ms'] if self.calibration is not self.calibrations[0] else 0,
                'uncertainty_ms':self.calibration['uncertainty_ms'],'status':self.status}

    def record_calibration_failure(self, error):
        """Latch a recalibration-task failure so trust can never silently persist.

        The anomaly is always appended (even if an earlier anomaly already
        latched the status, preserving the first cause as ``status`` while
        keeping this failure in the evidence trail for the end manifest).
        """
        reading = self.source.read()
        self.anomalies.append({'status':'CLOCK_CALIBRATION_UNAVAILABLE','utc_ms':self.utc_ms(reading),
                               'last_trusted_poll_ns':self.last_poll.monotonic_ns,
                               'reading':asdict(reading),'error_type':type(error).__name__})
        if self.status == 'TRUSTED':
            self.status = 'CLOCK_CALIBRATION_UNAVAILABLE'
        return self.status

    def update(self, calibration):
        self.calibrations.append(calibration)
        if calibration['status'] != 'TRUSTED':
            self.mark(calibration['status'],self.source.read())
        elif abs(calibration['offset_ms']) > self.policy.max_error_ms:
            self.mark('EXCHANGE_TIME_OFFSET',self.source.read(),anchor_offset_ms=calibration['offset_ms'])
        elif self.status == 'TRUSTED':
            self.calibration = calibration

    def duration_ns(self, reading):
        return reading.monotonic_ns-self.started.monotonic_ns

    def report(self, finish):
        return {'clock_integrity_pass':self.status=='TRUSTED', 'status':self.status,
                'anomalies':self.anomalies,'timeline':self.timeline,'calibrations':self.calibrations,
                'wall_seconds':(finish.wall_ns-self.started.wall_ns)/NS_SECONDS,
                'monotonic_seconds':self.duration_ns(finish)/NS_SECONDS}
