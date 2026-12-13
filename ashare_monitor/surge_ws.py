"""Minimal RFC6455 client for Ricequant's JSON market-data stream."""
import base64
import hashlib
import json
import os
import socket
import ssl
import struct
import time

from .common import DataError

HOST = 'rqdata.ricequant.com'
PATH = '/live_md'
MAX_MESSAGE = 16 * 1024 * 1024


class WsClosed(ConnectionError):
    def __init__(self, code):
        self.code = code
        super().__init__(f'WebSocket closed ({code})')


class WsQuotaExceeded(WsClosed):
    pass


class RqLiveWsClient:
    def __init__(self, sock=None, *, timeout=5, socket_factory=socket.create_connection):
        self.sock = sock  # An already upgraded socket for tests.
        self.timeout = timeout
        self.socket_factory = socket_factory
        self.buffer = bytearray()
        self.fragments = bytearray()
        self.message_opcode = None
        self.wire_bytes = 0

    def connect(self):
        if self.sock is not None:
            return
        raw = self.socket_factory((HOST, 443), self.timeout)
        try:
            self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=HOST)
            key = base64.b64encode(os.urandom(16)).decode('ascii')
            request = (f'GET {PATH} HTTP/1.1\r\nHost: {HOST}\r\nUpgrade: websocket\r\n'
                       f'Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n')
            self._send(request.encode('ascii'))
            deadline = time.monotonic() + self.timeout
            while (end := self.buffer.find(b'\r\n\r\n')) < 0:
                if len(self.buffer) >= 16384 or time.monotonic() >= deadline:
                    raise DataError('米筐 WebSocket 握手响应超限')
                self._receive()
            lines = self.buffer[:end].decode('latin-1').split('\r\n')
            del self.buffer[:end + 4]
            headers = {k.strip().lower(): v.strip() for line in lines[1:] for k, _, v in [line.partition(':')]}
            expected = base64.b64encode(hashlib.sha1(
                (key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode('ascii')).digest()).decode('ascii')
            if (lines[0].split()[1:2] != ['101'] or headers.get('upgrade', '').lower() != 'websocket'
                    or 'upgrade' not in {v.strip().lower() for v in headers.get('connection', '').split(',')}
                    or headers.get('sec-websocket-accept') != expected or 'sec-websocket-extensions' in headers):
                raise DataError('米筐 WebSocket 握手未通过校验')
        except BaseException:
            raw.close()
            self.close(send_close=False)
            raise

    def _receive(self):
        data = self.sock.recv(65536)
        if not data:
            raise WsClosed(1006)
        self.wire_bytes += len(data)
        self.buffer.extend(data)

    def _send(self, data):
        self.sock.sendall(data)
        self.wire_bytes += len(data)

    def send_frame(self, opcode, data):
        size = len(data)
        length = (bytes([0x80 | size]) if size < 126 else
                  b'\xfe' + struct.pack('!H', size) if size < 65536 else b'\xff' + struct.pack('!Q', size))
        mask = os.urandom(4)
        self._send(bytes([0x80 | opcode]) + length + mask + bytes(v ^ mask[i % 4] for i, v in enumerate(data)))

    def _frame(self):
        # Do not consume a partial frame on a socket timeout.
        while len(self.buffer) < 2:
            self._receive()
        a, b = self.buffer[:2]
        opcode, fin = a & 15, bool(a & 0x80)
        if a & 0x70 or b & 0x80 or opcode not in (0, 1, 2, 8, 9, 10):
            raise DataError('米筐 WebSocket 收到无效帧头')
        size = b & 127
        if opcode >= 8 and (not fin or size > 125):
            raise DataError('米筐 WebSocket 收到无效控制帧')
        start = 2
        if size >= 126:
            start += 2 if size == 126 else 8
            while len(self.buffer) < start:
                self._receive()
            bytes_size = int.from_bytes(self.buffer[2:start], 'big')
            if bytes_size < (126 if size == 126 else 65536):
                raise DataError('米筐 WebSocket 收到无效帧长度')
            size = bytes_size
        if size > MAX_MESSAGE:
            raise DataError('米筐 WebSocket 帧过大')
        while len(self.buffer) < start + size:
            self._receive()
        data = bytes(self.buffer[start:start + size])
        del self.buffer[:start + size]
        return fin, opcode, data

    def recv_json(self):
        while True:
            fin, opcode, data = self._frame()
            if opcode == 9:
                self.send_frame(10, data)
            elif opcode == 8:
                if len(data) == 1:
                    raise DataError('米筐 WebSocket 收到无效关闭码')
                code = int.from_bytes(data[:2], 'big') if len(data) >= 2 else 1005
                try:
                    self.send_frame(8, data)
                except OSError:
                    pass
                raise (WsQuotaExceeded if code == 4003 else WsClosed)(code)
            elif opcode < 8:
                if (opcode == 0) != (self.message_opcode is not None):
                    raise DataError('米筐 WebSocket 分片顺序无效')
                self.message_opcode = opcode or self.message_opcode
                self.fragments.extend(data)
                if len(self.fragments) > MAX_MESSAGE:
                    raise DataError('米筐 WebSocket 消息过大')
                if fin:
                    try:
                        result = json.loads(self.fragments.decode('utf-8'))
                    except (UnicodeError, ValueError):
                        raise DataError('米筐 WebSocket 返回无效 JSON') from None
                    finally:
                        self.message_opcode = None
                        self.fragments.clear()
                    if not isinstance(result, dict):
                        raise DataError('米筐 WebSocket 返回无效消息结构')
                    return result

    def send_json(self, message):
        self.send_frame(1, json.dumps(message, separators=(',', ':')).encode())

    def _reply(self, action):
        deadline = time.monotonic() + self.timeout
        saved_timeout = self.sock.gettimeout()
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                self.sock.settimeout(remaining)
                msg = self.recv_json()
                if msg.get('action') == action:
                    return msg
        finally:
            self.sock.settimeout(saved_timeout)
        raise TimeoutError('米筐 WebSocket 未在限时内确认请求')

    def authenticate(self, token):
        self.send_json({'action': 'auth_by_token', 'token': token})
        return self._reply('auth_reply')

    def subscribe(self, channels):
        self.send_json({'action': 'subscribe', 'channels': list(channels)})
        return self._reply('subscribe_reply')

    def unsubscribe(self, channels):
        self.send_json({'action': 'unsubscribe', 'channels': list(channels)})
        return self._reply('unsubscribe_reply')

    def close(self, *, send_close=True):
        if self.sock is not None:
            try:
                if send_close:
                    self.send_frame(8, struct.pack('!H', 1000))
            except OSError:
                pass
            finally:
                self.sock.close()
                self.sock = None
        self.buffer.clear()
        self.fragments.clear()
        self.message_opcode = None
