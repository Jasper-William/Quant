from datetime import date
import json

import polars as pl

from ..core import digest
from ..storage import coverage, query
from .importer import LEGACY, SOURCE, available_sources, import_history


def gold_coverage(settings):
    return [row for row in coverage(settings) if row['source'] in ('dukascopy', SOURCE)]


def audit_gold(settings):
    result = []
    cache = set()
    with settings.read_db() as db:
        parts = db.execute("SELECT * FROM partitions WHERE source IN ('dukascopy','gold_manual') ORDER BY day").fetchall()
    for part in parts:
        path = settings.storage / part['path']
        status, rows = 'FAIL', 0
        try:
            if not path.is_file() or digest(path.read_bytes()) != part['sha256']:
                raise ValueError('Silver checksum')
            frame = pl.read_parquet(path)
            quotes = frame['quote_type'].unique().sort().to_list()
            rows = frame.height
            if rows != part['rows'] or frame.unique(subset=['open_time_utc','quote_type']).height != rows:
                raise ValueError('Gold row keys')
            for sha in set(frame['raw_reference'].to_list()) - cache:
                blob = settings.storage/'bronze'/part['source']/(sha+'.raw')
                if not blob.is_file() or digest(blob.read_bytes()) != sha:
                    raise ValueError('Bronze checksum')
                cache.add(sha)
            status = 'WARNING' if frame.filter(pl.col('quality_status') != 'validated').height else 'PASS'
        except (ValueError,OSError,KeyError,pl.exceptions.PolarsError):
            quotes = []
        result.append(dict(source=part['source'],instrument=part['instrument'],day=part['day'],
                           interval=part['interval'],rows=rows,quote_types=quotes,status=status))
    return dict(status='FAIL' if any(r['status']=='FAIL' for r in result) else 'NO_DATA' if not result else
                'WARNING' if any(r['status']=='WARNING' for r in result) else 'PASS', partitions=result)


def add_gold_parser(sub):
    gold = sub.add_parser('gold',help='黄金历史导入、查询和研究示例')
    actions = gold.add_subparsers(dest='gold_action')
    for name in ('sources','coverage','validate'):
        actions.add_parser(name)
    importer = actions.add_parser('import')
    importer.add_argument('file')
    importer.add_argument('--profile',required=True)
    for name in ('latest','inspect'):
        command = actions.add_parser(name)
        command.add_argument('--instrument',default=LEGACY)
        command.add_argument('--interval',default='1h',choices=('1m','1h','1d'))
        command.add_argument('--quote-type',default='bid',choices=('bid','ask','mid','trade'))
        command.add_argument('--start',type=date.fromisoformat)
        command.add_argument('--end',type=date.fromisoformat)
        command.add_argument('--limit',type=int,default=1 if name=='latest' else 100)
        command.add_argument('--offset',type=int,default=0)


def run_gold(s, args):
    action = args.gold_action
    if action is None:
        from ..storage import gold_example
        return gold_example(s)
    if action == 'sources':
        return available_sources(s)
    if action == 'coverage':
        return gold_coverage(s)
    if action == 'validate':
        return audit_gold(s)
    if action == 'import':
        outcome = import_history(s,args.file,args.profile)
        outcome.pop('profile',None)
        return outcome
    return query(s,args.instrument,args.interval,args.start,args.end,args.limit,args.offset,
                 latest=action=='latest',quote_type=args.quote_type)
