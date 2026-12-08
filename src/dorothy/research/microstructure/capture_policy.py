"""Limits shared by the public capture entry points."""
from dataclasses import dataclass


GIB = 1024**3
MANIFEST_MAX_BYTES = 8 * 1024**2
MAX_READER_BATCHES = 120_000


@dataclass(frozen=True)
class SessionLimits:
    name: str
    seconds: int
    frames: int
    bytes: int
    free_bytes: int
    max_files: int


ORDINARY_SESSION = SessionLimits('ordinary', 1800, 1_800_000, 2 * GIB, GIB, 100_000)
# Two hours at the measured 37.10 files/s peak, plus sealing and at least 20%.
STAGE2_SESSION = SessionLimits('v513-stage2', 7200, 7_200_000, 10_000_000_000, 15 * GIB, 330_000)
STAGE2_PRODUCTS = frozenset({'BTC-USDT-SWAP', 'ETH-USDT-SWAP'})
STAGE2_SEGMENT_SECONDS = 120
CLOCK_REVIEW_FILES = 64
CLOCK_REVIEW_BYTES = 256 * 1024**2


class StorageSafetyStop(ValueError):
    def __init__(self, reason):
        super().__init__(reason)
        self.committed_frames = 0
