"""Hash-sealed, bounded inventory pages for offline capture exports."""
from pathlib import PurePosixPath
import re

from .capture_policy import STAGE2_SESSION
from .capture_session import seal, verified

INVENTORY_NAME = 'ALETHEIA_V513_DATASET_INVENTORY.json'
PAGE_SIZE = 10_000
LEGACY_INVENTORY_MAX_BYTES = 128 * 1024**2


def validate_files(files):
    if not isinstance(files, list) or len(files) > STAGE2_SESSION.max_files:
        raise ValueError('inventory file count outside its budget')
    previous = ''
    for entry in files:
        path = PurePosixPath(entry['path'])
        if (path.is_absolute() or path.as_posix() != entry['path'] or '..' in path.parts
                or entry['path'] <= previous or path.as_posix() == '.'
                or any(char in entry['path'] for char in '\\\r\n')
                or type(entry['bytes']) is not int or entry['bytes'] < 0
                or not re.fullmatch(r'[0-9a-f]{64}', entry['sha256'])):
            raise ValueError('invalid or duplicate inventory file entry')
        previous = entry['path']


def seal_inventory(directory, body, *, name=INVENTORY_NAME):
    metadata = dict(body)
    files = metadata.pop('files')
    validate_files(files)
    pages = directory/'inventory'
    pages.mkdir(mode=0o700)
    index = []
    for offset in range(0, len(files), PAGE_SIZE):
        rows = files[offset:offset+PAGE_SIZE]
        path = f'inventory/{len(index):05d}.json'
        digest = seal(directory/path, {'offset':offset, 'files':rows})
        index.append({'path':path, 'sha256':digest, 'offset':offset, 'count':len(rows)})
    layout = {'schema':'ALETHEIA_PAGED_INVENTORY_1', 'file_count':len(files),
              'total_bytes':sum(item['bytes'] for item in files), 'pages':index}
    return seal(directory/name, metadata | {'inventory_layout':layout})


def verify_inventory(directory, *, name=INVENTORY_NAME, legacy=False):
    root = verified(directory/name, **({'max_bytes':LEGACY_INVENTORY_MAX_BYTES} if legacy else {}))
    body = root['body']
    if 'files' in body:
        if not legacy or 'inventory_layout' in body:
            raise ValueError('expected a paginated data inventory')
        validate_files(body['files'])
        return root
    # The legacy allowance is only for reading existing monolithic inventories.
    root = verified(directory/name) if legacy else root
    body = root['body']
    layout = body['inventory_layout']
    pages = directory/'inventory'
    if (layout['schema'] != 'ALETHEIA_PAGED_INVENTORY_1' or pages.is_symlink()
            or not 0 <= layout['file_count'] <= STAGE2_SESSION.max_files
            or len(layout['pages']) != (layout['file_count']+PAGE_SIZE-1)//PAGE_SIZE):
        raise ValueError('invalid inventory layout')
    expected = set()
    files = []
    for number, page in enumerate(layout['pages']):
        path = f'inventory/{number:05d}.json'
        if page['path'] != path or page['offset'] != len(files):
            raise ValueError('invalid inventory page order')
        part = verified(directory/path)
        rows = part['body']['files']
        count = min(PAGE_SIZE, layout['file_count']-len(files))
        if (part['sha256'] != page['sha256'] or part['body']['offset'] != len(files)
                or len(rows) != count or page['count'] != count):
            raise ValueError('inventory page does not match its index')
        files.extend(rows)
        expected.add(path)
    validate_files(files)
    if ({f'inventory/{path.name}' for path in pages.iterdir()} != expected
            or len(files) != layout['file_count']
            or sum(entry['bytes'] for entry in files) != layout['total_bytes']):
        raise ValueError('inventory totals or page files do not reconcile')
    return root | {'body':body | {'files':files}}
