"""Standalone SHA-256 verification for a sealed ALETHEIA evidence copy."""
import argparse
from hashlib import file_digest
import json
from pathlib import Path, PurePosixPath
import re

LEDGER = 'audit/ALETHEIA_V513_SHA256SUMS'


def verify(root):
    root = root.resolve(strict=True)
    ledger = root/LEDGER
    if ledger.is_symlink() or not ledger.is_file():
        raise ValueError('review ledger is missing or unsafe')
    expected = {}
    with ledger.open(encoding='utf-8') as lines:
        for line in lines:
            digest, recorded = line.rstrip('\n').split('  ',1)
            name = 'evidence/'+recorded.removeprefix('../evidence/') if recorded.startswith('../evidence/') else 'audit/'+recorded
            parts = PurePosixPath(name)
            if (not re.fullmatch(r'[0-9a-f]{64}',digest) or '..' in parts.parts
                    or str(parts) != name or name in expected or name == LEDGER):
                raise ValueError('invalid, repeating or unsafe ledger entry')
            expected[name] = digest

    observed = set()
    unsafe = []
    for section in ('audit','evidence'):
        folder = root/section
        if folder.is_symlink():
            raise ValueError('unsafe review directory')
        if folder.is_dir():
            for entry in folder.rglob('*'):
                if entry.is_symlink():
                    unsafe.append(entry.relative_to(root).as_posix())
                elif entry.is_file():
                    observed.add(entry.relative_to(root).as_posix())
    observed.discard(LEDGER)
    failures = []
    for name in observed & expected.keys():
        with (root/name).open('rb') as source:
            if file_digest(source,'sha256').hexdigest() != expected[name]:
                failures.append(name)
    missing = sorted(expected.keys()-observed)
    additional = sorted(observed-expected.keys())
    with ledger.open('rb') as source:
        ledger_digest = file_digest(source,'sha256').hexdigest()
    return {'passed':len(expected)-len(failures)-len(missing),'failed':len(failures),'missing':len(missing),
            'extra':len(additional),'unsafe':len(unsafe),'ledger_sha256':ledger_digest,
            'failure_examples':sorted(failures)[:20],'missing_examples':missing[:20],
            'extra_examples':additional[:20],'unsafe_examples':unsafe[:20]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sealed_run', type=Path)
    result = verify(parser.parse_args().sealed_run)
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return int(any(result[key] for key in ('failed','missing','extra','unsafe')))


if __name__=='__main__':
    raise SystemExit(main())
