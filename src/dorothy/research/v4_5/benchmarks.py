from datetime import timedelta
from decimal import Decimal

B0, B1, B2, B3, DTS, DTS_DCA = 'Cash','BuyHold','WeeklyDCA','ExposureMatched','DTS-001','DTS-001-MatchedFlows'
B0_DCA = 'Cash-MatchedFlows'


def weekly_cashflow(day, previous_day):
    week=day-timedelta(days=day.weekday())
    if previous_day is None:
        return Decimal(int(day.weekday()==0))
    previous_week=previous_day-timedelta(days=previous_day.weekday())
    return Decimal(int(week>previous_week))


def mean_exposure(history):
    if not history:
        raise ValueError('development exposure must be calculated before testing')
    return sum((point['exposure'] for point in history), Decimal(0))/len(history)
