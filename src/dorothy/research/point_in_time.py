"""Point-in-time research records and content-addressed evidence."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
import json
from typing import Literal

import polars as pl
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..core import atomic_bytes, digest, lock
from ..factors.store import canonical, require_sha
from ..storage import bronze
from .market import publish_record

ROOT = 'gold/research/pit'
KINDS = ('TRADE', 'MARK', 'INDEX', 'FUNDING', 'OI', 'RULES', 'MACRO', 'BID_ASK')
BAR_SECONDS = {'1m': 60, '5m': 300, '15m': 900, '1h': 3600, '4h': 14400, '1d': 86400}


def utc(value):
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('timestamp requires explicit timezone')
    return value.astimezone(timezone.utc)


class Record(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    venue: str = Field(pattern=r'^[A-Z0-9_-]{2,24}$')
    instrument: str = Field(pattern=r'^[A-Za-z0-9:_-]{2,80}$')
    field: Literal['TRADE', 'MARK', 'INDEX', 'FUNDING', 'OI', 'RULES', 'MACRO', 'BID_ASK']
    frequency: Literal['1m','5m','15m','1h','4h','1d','event']
    event_time: datetime
    received_at: datetime
    known_at: datetime | None = None
    estimated_at: datetime | None = None
    availability_proof: str | None = None
    revision: str = Field(min_length=1,max_length=80)
    values: dict[str, Decimal | None]

    _utc = field_validator('event_time','received_at','known_at','estimated_at')(
        lambda value: utc(value) if value is not None else None)

    @model_validator(mode='after')
    def chronology(self):
        if self.event_time > self.received_at:
            raise ValueError('future provider event')
        if self.known_at is not None and (
            not self.availability_proof or not self.event_time <= self.known_at <= self.received_at
        ):
            raise ValueError('verified visibility needs timestamped evidence')
        if self.estimated_at is not None and self.estimated_at < self.event_time:
            raise ValueError('estimated visibility precedes event')
        if self.instrument.split(':')[0] != self.venue:
            raise ValueError('record venue and instrument mismatch')
        if not self.values or any(value is not None and not value.is_finite() for value in self.values.values()):
            raise ValueError('invalid value')
        return self

    @property
    def stream(self):
        return self.venue,self.instrument,self.field,self.frequency

    @property
    def identity(self):
        return (*self.stream,self.event_time,self.revision)

    def visibility(self, mode):
        if mode == 'strict':
            return self.known_at
        if mode != 'estimate':
            raise ValueError('unknown point-in-time mode')
        return self.known_at or self.estimated_at


def as_of(records, decision, *, mode='strict'):
    """Pick the latest visible revision for each observation, independent of input order."""
    decision = utc(decision)
    output = {}
    seen = set()
    for row in records:
        if row.identity in seen:
            raise ValueError('duplicate observation revision')
        seen.add(row.identity)
        visible = row.visibility(mode)
        if visible is None or visible > decision:
            continue
        key = row.identity[:-1]
        previous = output.get(key)
        if previous is None or visible > previous.visibility(mode):
            output[key] = row
        elif visible == previous.visibility(mode):
            raise ValueError('ambiguous same-time revision')
    return [output[key] for key in sorted(output)]


def aggregate_minutes(rows, interval, *, decision, mode='strict'):
    count = BAR_SECONDS[interval]//60
    if count <= 1:
        raise ValueError('aggregate to a wider interval')
    groups = {}
    for row in as_of(rows,decision,mode=mode):
        if row.frequency != '1m' or row.field not in ('TRADE','MARK','INDEX'):
            raise ValueError('aggregation requires same-kind minute bars')
        opening = int((row.event_time-timedelta(minutes=1)).timestamp())
        boundary = opening//(count*60)*(count*60)
        groups.setdefault((row.stream,boundary),[]).append(row)
    output = []
    for (stream,start), group in sorted(groups.items()):
        first = datetime.fromtimestamp(start,timezone.utc)
        actual = [row.event_time for row in group]
        expected = [first+timedelta(minutes=i) for i in range(1,count+1)]
        if actual != expected:
            output.append({'instrument':stream[1], 'field':stream[2], 'start':first, 'status':'PARTIAL',
                           'missing':len(set(expected)-set(actual))})
            continue
        volumes = [r.values.get('volume') for r in group]
        output.append({'instrument':stream[1], 'field':stream[2], 'start':first,
                       'available':max(row.visibility(mode) for row in group), 'status':'COMPLETE',
                       'open':group[0].values['open'],'high':max(row.values['high'] for row in group),
                       'low':min(row.values['low'] for row in group),'close':group[-1].values['close'],
                       'volume':sum(volumes) if all(value is not None for value in volumes) else None})
    return output


def snapshot(settings, records, *, raw, sha, source, license_ref, code_sha):
    if digest(raw) != require_sha(sha):
        raise ValueError('raw input failed SHA256 check')
    records = tuple(records)
    if not records or len(records) > 50000 or len({row.stream for row in records}) != 1:
        raise ValueError('snapshot requires one bounded, nonempty stream')
    if len({row.identity for row in records}) != len(records):
        raise ValueError('duplicate observation revision')
    if (len(code_sha) != 40 or any(c not in 'abcdef0123456789' for c in code_sha)
            or not source.startswith('https://') or not license_ref.startswith('https://')):
        raise ValueError('snapshot provenance is incomplete')
    rows = sorted(records,key=lambda r:(r.event_time,r.revision))
    encoded = [canonical(row.model_dump(mode='json')).decode() for row in rows]
    frame = pl.DataFrame({'event_time': [row.event_time for row in rows], 'record': encoded})
    objects = BytesIO()
    frame.write_parquet(objects,compression='zstd')
    payload = objects.getvalue()
    if not pl.read_parquet(BytesIO(payload)).equals(frame):
        raise ValueError('snapshot parquet verification failed')
    venue,ident,field,frequency = rows[0].stream
    times = sorted({row.event_time for row in rows})
    manifest = dict(venue=venue,instrument=ident,field=field,frequency=frequency,rows=len(rows),unique_events=len(times),
                    first=times[0].isoformat(),last=times[-1].isoformat(),raw_sha256=sha,source=source,
                    license=license_ref,code_sha=code_sha,strict_rows=sum(row.known_at is not None for row in rows),
                    received_at=max(row.received_at for row in rows).isoformat(),
                    gap_intervals=sum(max(0,int((b-a).total_seconds())//BAR_SECONDS[frequency]-1)
                                      for a,b in zip(times,times[1:])) if frequency in BAR_SECONDS else None,
                    parquet_sha256=digest(payload))
    snapshot_id = digest(canonical(manifest))
    manifest['id'] = snapshot_id
    root=settings.storage/ROOT
    folder = root/'snapshots'/snapshot_id
    with lock(settings):
        bronze(settings,venue.lower(),raw,source)
        parquet=folder/'observations.parquet'
        if not parquet.exists():
            atomic_bytes(parquet,payload)
        elif digest(parquet.read_bytes()) != manifest['parquet_sha256']:
            raise ValueError('existing snapshot parquet is corrupt')
        publish_record(folder/'manifest.json',manifest)
        path=root/'index.json'
        index=json.loads(path.read_bytes()) if path.exists() else {}
        if snapshot_id not in index:
            if len(index)>=25000:
                raise ValueError('research index exceeds its documented limit')
            index[snapshot_id]=manifest
            atomic_bytes(path,canonical(index))
    return manifest


def read_snapshot(settings, ident):
    ident=require_sha(ident)
    folder=settings.storage/ROOT/'snapshots'/ident
    manifest=json.loads((folder/'manifest.json').read_bytes())
    actual=manifest.pop('id')
    material=(folder/'observations.parquet').read_bytes()
    if actual!=ident or digest(canonical(manifest))!=ident or digest(material)!=manifest['parquet_sha256']:
        raise ValueError('snapshot integrity failure')
    frame=pl.read_parquet(BytesIO(material))
    records=[Record.model_validate_json(value) for value in frame['record']]
    if len(records)!=manifest['rows']:
        raise ValueError('snapshot row count mismatch')
    return manifest | {'id':ident},records


def readiness(settings):
    requirements=json.loads((settings.home/'config'/'research_data_requirements.json').read_bytes())
    index_path=settings.storage/ROOT/'index.json'
    index=json.loads(index_path.read_bytes()).values() if index_path.exists() else ()
    output=[]
    for requirement in requirements:
        candidates=[row for row in index if all(row[field]==requirement[field]
                    for field in ('venue','instrument','field','frequency'))]
        output.append(requirement | {'status':'PARTIAL' if candidates else 'BLOCKED',
                                     'strict_rows':sum(row['strict_rows'] for row in candidates),
                                     'snapshots':len(candidates), 'sample_rows':sum(row['rows'] for row in candidates),
                                     'first':min((row['first'] for row in candidates),default=None),
                                     'last':max((row['last'] for row in candidates),default=None)})
    return output


def window_coverage(records, start, end, *, decision, mode='strict'):
    """Count a half-open window of candle closes. Unscheduled events have no denominator."""
    start,end=utc(start),utc(end)
    if start>=end:
        raise ValueError('empty coverage window')
    rows=tuple(records)
    if len({row.stream for row in rows})>1:
        raise ValueError('coverage requires one source stream')
    visible=as_of(rows,decision,mode=mode)
    acquired={row.event_time for row in visible if start<=row.event_time<end}
    if not rows or rows[0].frequency=='event':
        return {'status':'OBSERVED' if acquired else 'BLOCKED','rows':len(acquired),'expected':None}
    seconds=BAR_SECONDS[rows[0].frequency]
    duration=(end-start).total_seconds()
    if duration%seconds or int(start.timestamp())%seconds or start.microsecond:
        raise ValueError('coverage window must align to the candle interval')
    expected=int(duration//seconds)
    if expected>1_000_000:
        raise ValueError('coverage window exceeds reporting budget')
    aligned={stamp for stamp in acquired if not (stamp-start).total_seconds()%seconds}
    count=len(aligned)
    return {'status':'PASS' if count==expected else 'PARTIAL' if count else 'BLOCKED',
            'rows':count,'expected':expected,'missing':expected-count,'misaligned':len(acquired)-count}
