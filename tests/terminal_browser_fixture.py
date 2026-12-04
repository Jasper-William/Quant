"""Create synthetic browser smoke-test data under an explicit disposable home."""
from datetime import datetime, timedelta
from pathlib import Path
import secrets
import shutil
import sys

from dorothy.collectors import base
from dorothy.core import Settings, UTC
from dorothy.storage import write_candles

root = Path(sys.argv[1]).resolve()
root.mkdir(mode=0o700)
shutil.copytree(Path(__file__).resolve().parents[1] / 'config', root/'config')
system = root/'config/system.toml'
system.write_text(system.read_text().replace('port = 8765', 'port = 18765'))
settings = Settings(root, load_secrets=False)
settings.init()
with (root/'.env').open('a') as stream:
    stream.write('DOROTHY_TERMINAL_PASSWORD='+secrets.token_urlsafe(24)+'\n')
now = datetime.now(UTC).replace(hour=0,minute=0,second=0,microsecond=0)
write_candles(settings,[base('binance','1d',now-timedelta(days=day),'synthetic-browser') |
                        dict(open=100+day,high=103+day,low=99+day,close=101+day,volume=float(day))
                        for day in range(1,16)])
