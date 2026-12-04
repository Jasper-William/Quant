from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from ..core import UTC


def utc_timestamp(value, zone):
    stamp = datetime.fromisoformat(str(value))
    if stamp.tzinfo is not None:
        return stamp.astimezone(UTC)
    versions = {candidate.astimezone(UTC) for candidate in (stamp.replace(tzinfo=zone,fold=n) for n in (0,1))
                if candidate.astimezone(UTC).astimezone(zone).replace(tzinfo=None) == stamp}
    if len(versions) != 1:
        raise ValueError('黄金本地时间重复或不存在，需要显式 UTC 偏移')
    return versions.pop()


class Calendar:
    def __init__(self, timezone, config=None):
        self.zone = ZoneInfo(timezone)
        self.config = config or {}
        self.week = self.config.get('week', {})
        self.overrides = self.config.get('overrides', {})
        self.evidence = self.config.get('evidence')
        if self.week and not self.evidence:
            raise ValueError('已验证黄金交易时段需要供应商日历证据')

    def classify(self, start, end):
        if not self.week:
            return 'UNKNOWN'
        local_start = start.astimezone(self.zone).date()
        local_end = end.astimezone(self.zone).date()
        day = local_start - timedelta(days=1)
        while day <= local_end:
            weekday = ('mon','tue','wed','thu','fri','sat','sun')[day.weekday()]
            hours = self.overrides.get(day.isoformat(), self.week.get(weekday, []))
            for interval in hours:
                left, right = (time.fromisoformat(value) for value in interval.split('-',1))
                overnight = right <= left
                begin = utc_timestamp(datetime.combine(day,left),self.zone)
                finish = utc_timestamp(datetime.combine(day+timedelta(days=overnight),right),self.zone)
                if start < finish and end > begin:
                    return 'OPEN'
            day += timedelta(days=1)
        return 'CLOSED'
