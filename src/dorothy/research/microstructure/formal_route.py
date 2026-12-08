"""Verify the formal runner's live route using a read-only local proxy controller."""
import asyncio
from contextlib import asynccontextmanager
from ipaddress import ip_address
import os
import subprocess
from urllib.parse import urlsplit

import httpx

from ...quant.micro.network import Network

NODE = '台湾 IEPL 03'
VERIFIED_ROUTE = 'VERIFIED_TAIWAN_IEPL_03_GLOBAL'


class RouteBlocked(ValueError):
    pass


def loopback_port(url, *, controller=False):
    parts = urlsplit(url or '')
    if (parts.scheme != 'http' or parts.hostname not in ('127.0.0.1','::1','localhost')
            or parts.port is None or parts.path not in ('','/') or parts.query or parts.fragment
            or (controller and (parts.username is not None or parts.password is not None))):
        raise RouteBlocked('MM03_LOOPBACK_ENDPOINT_REQUIRED')
    return parts.port


def listener_pid(port):
    try:
        result = subprocess.run(['/usr/sbin/lsof','-nP','-t',f'-iTCP:{port}','-sTCP:LISTEN'],
                                capture_output=True, text=True, timeout=5, check=True)
        pids = {int(line) for line in result.stdout.splitlines()}
        if len(pids) == 1:
            return pids.pop()
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    raise RouteBlocked('MM03_PROXY_LISTENER_NOT_VERIFIED')


class RouteVerifier:
    def __init__(self, controller, expected_exit_ip):
        if not controller or not expected_exit_ip:
            raise RouteBlocked('MM03_ROUTE_EVIDENCE_REQUIRED')
        try:
            self.controller_port = loopback_port(controller, controller=True)
            self.exit_ip = ip_address(expected_exit_ip)
            if not self.exit_ip.is_global:
                raise ValueError
        except ValueError:
            raise RouteBlocked('MM03_ROUTE_CONFIGURATION_INVALID') from None
        self.controller = controller
        self.pid = listener_pid(self.controller_port)
        try:
            configured = Network(proxy_mode='system')
            rest, ws = (configured.route(service) for service in ('rest','websocket'))
            self.proxy_port = loopback_port(rest)
            if self.proxy_port != loopback_port(ws) or self.pid != listener_pid(self.proxy_port):
                raise RouteBlocked('MM03_PROXY_OWNER_MISMATCH')
            self.network = Network(proxy_mode='explicit', http_proxy=rest, websocket_proxy=ws)
        except RouteBlocked:
            raise
        except ValueError:
            raise RouteBlocked('MM03_SYSTEM_PROXY_NOT_VERIFIED') from None

    def query(self, path):
        token = os.environ.get('ALETHEIA_PROXY_CONTROLLER_TOKEN')
        headers = {'Authorization':f'Bearer {token}'} if token else {}
        try:
            with httpx.Client(base_url=self.controller,headers=headers,trust_env=False,timeout=4) as client:
                response = client.get(path,follow_redirects=False)
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload,dict):
                    raise ValueError
                return payload
        except (ValueError,httpx.HTTPError):
            raise RouteBlocked('MM03_PROXY_CONTROLLER_UNAVAILABLE') from None

    def current_selection(self):
        if listener_pid(self.controller_port) != self.pid or listener_pid(self.proxy_port) != self.pid:
            raise RouteBlocked('MM03_PROXY_OWNER_CHANGED')
        if str(self.query('/configs').get('mode','')).lower() != 'global':
            raise RouteBlocked('MM03_PROXY_MODE_MISMATCH')
        nodes = self.query('/proxies').get('proxies',{})
        if not isinstance(nodes,dict):
            raise RouteBlocked('MM03_PROXY_CONTROLLER_UNAVAILABLE')
        if nodes.get('GLOBAL',{}).get('now') != NODE:
            raise RouteBlocked('MM03_PROXY_NODE_MISMATCH')

    def preflight(self):
        self.current_selection()
        try:
            with httpx.Client(proxy=self.network.route('rest'),trust_env=False,timeout=8) as client:
                response = client.get('https://www.cloudflare.com/cdn-cgi/trace',follow_redirects=False)
                response.raise_for_status()
            items = dict(line.split('=',1) for line in response.text.splitlines() if '=' in line)
            if ip_address(items['ip']) != self.exit_ip or items.get('loc') != 'TW':
                raise RouteBlocked('MM03_PROXY_EXIT_MISMATCH')
        except RouteBlocked:
            raise
        except (ValueError,KeyError,httpx.HTTPError):
            raise RouteBlocked('MM03_PROXY_EXIT_NOT_VERIFIED') from None
        return {'provider':'local Clash-compatible controller', 'node':NODE, 'mode':'Global Mode',
                'outbound_region':'TW','egress_matches_pinned_provider_ip':True,
                'loopback_owner_pid':self.pid,'controller_and_rest_and_websocket_share_owner':True}

    def verify_socket(self, url, address):
        self.current_selection()
        connections = self.query('/connections').get('connections') or []
        for item in connections:
            metadata = item.get('metadata',{})
            if (address and metadata.get('host') == urlsplit(url).hostname
                    and str(metadata.get('sourcePort')) == str(address[1])
                    and NODE in item.get('chains',())):
                return
        raise RouteBlocked('MM03_OKX_CONNECTION_ROUTE_UNPROVEN')

    @asynccontextmanager
    async def connect(self, connector, url):
        async with connector(url) as socket:
            await asyncio.to_thread(self.verify_socket,url,socket.local_address)
            yield socket
