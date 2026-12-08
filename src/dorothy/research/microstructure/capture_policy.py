"""Limits shared by the public capture entry points."""
from dataclasses import dataclass


GIB = 1024**3
MANIFEST_MAX_BYTES = 8 * 1024**2


@dataclass(frozen=True)
class SessionLimits:
    name: str
    seconds: int
    frames: int
    bytes: int
    free_bytes: int
    max_files: int


ORDINARY_SESSION = SessionLimits('ordinary', 1800, 1_800_000, 2 * GIB, GIB, 100_000)
# Measured p95 of 34.55 files/s for full two-minute segments, plus 15% and rounding.
STAGE2_SESSION = SessionLimits('v513-stage2', 7200, 7_200_000, 10_000_000_000, 15 * GIB, 290_000)
STAGE2_PRODUCTS = frozenset({'BTC-USDT-SWAP', 'ETH-USDT-SWAP'})
STAGE2_SEGMENT_SECONDS = 120


class StorageSafetyStop(ValueError):
    def __init__(self, reason):
        super().__init__(reason)
        self.committed_frames = 0
