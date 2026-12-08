"""Complete the normal WebSocket teardown if a transport resets before attachment."""
from websockets.asyncio.client import ClientConnection
from websockets.asyncio.messages import Assembler


class ResetSafeClientConnection(ClientConnection):
    def connection_made(self, transport):
        if self.connection_lost_waiter.done():
            transport.abort()
            return
        super().connection_made(transport)

    def connection_lost(self, exc):
        if self.connection_lost_waiter.done():
            return
        if not hasattr(self, 'recv_messages'):
            # No transport callbacks or buffered data exist before connection_made.
            self.recv_messages = Assembler(self.max_queue_high, self.max_queue_low)
        super().connection_lost(exc)
