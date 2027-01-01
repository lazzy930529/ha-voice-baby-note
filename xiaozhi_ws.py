#!/usr/bin/env python3
"""极简 WebSocket（RFC 6455），纯标准库。

只为一个目的：让「小智 MCP 服务」和本地联调用的假接入点共用一个实现，
不引入 websockets 依赖，保持仓库零依赖的约定。

不支持：permessage-deflate（我们不请求，服务端就不会启用）、子协议、多路复用。
"""
import base64
import hashlib
import os
import socket
import ssl
import struct
import time
import urllib.parse

WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


def _accept_key(key):
    return base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()


class WS:
    """一个已建立的 WebSocket 连接。线程不安全，单线程收发即可。"""

    def __init__(self, sock, log=None):
        self.sock = sock
        self._log = log or (lambda *a: None)
        self.pongs = 0        # 收到几个 pong：判断连接是不是"看着活着其实死了"
        self.pings = 0        # 云端主动发来的 ping（会被 recv 内部消化掉）
        self.last_rx = time.time()   # 最近一次收到任何帧（含 ping/pong）的时间：判断连接死活看它

    # ---------- 建连 ----------

    @classmethod
    def connect(cls, url, timeout=15, log=None):
        """主动连出去（ws/wss）。"""
        u = urllib.parse.urlsplit(url)
        if u.scheme not in ('ws', 'wss'):
            raise ValueError('地址必须是 ws:// 或 wss://')
        host = u.hostname
        port = u.port or (443 if u.scheme == 'wss' else 80)
        path = u.path or '/'
        if u.query:
            path += '?' + u.query
        raw = socket.create_connection((host, port), timeout=timeout)
        if u.scheme == 'wss':
            raw = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode()
        req = ('GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
               'Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n' % (path, u.netloc, key))
        raw.sendall(req.encode())
        head = b''
        while b'\r\n\r\n' not in head:
            c = raw.recv(1)
            if not c:
                raise ConnectionError('握手阶段连接被关闭')
            head += c
        first = head.split(b'\r\n', 1)[0].decode('latin1')
        if ' 101 ' not in first:
            raise ConnectionError('握手失败：' + head[:200].decode('latin1', 'replace'))
        return cls(raw, log)

    @classmethod
    def accept(cls, conn, log=None):
        """在已 accept 的 TCP 连接上完成服务端握手。"""
        head = b''
        while b'\r\n\r\n' not in head:
            c = conn.recv(1)
            if not c:
                raise ConnectionError('对方在握手阶段断开')
            head += c
        key = ''
        for line in head.decode('latin1').split('\r\n')[1:]:
            if line.lower().startswith('sec-websocket-key:'):
                key = line.split(':', 1)[1].strip()
        if not key:
            raise ConnectionError('请求里没有 Sec-WebSocket-Key')
        conn.sendall(('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n'
                      'Connection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n'
                      % _accept_key(key)).encode())
        return cls(conn, log)

    # ---------- 收发 ----------

    def send(self, text):
        data = text.encode()
        n = len(data)
        head = bytearray([0x81])                      # FIN + text
        mask = os.urandom(4)
        if n < 126:
            head.append(0x80 | n)
        elif n < 65536:
            head.append(0x80 | 126)
            head += struct.pack('>H', n)
        else:
            head.append(0x80 | 127)
            head += struct.pack('>Q', n)
        head += mask
        self.sock.sendall(bytes(head) + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def ping(self):
        self._control(0x9)

    def close(self):
        try:
            self._control(0x8)
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass

    def _control(self, op, data=b''):
        head = bytearray([0x80 | op])
        head.append(0x80 | len(data))
        mask = os.urandom(4)
        head += mask
        self.sock.sendall(bytes(head) + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self):
        """返回一条文本消息；收到 close 返回 None；控制帧内部消化掉。"""
        chunks = []
        while True:
            fin, op, data = self._frame()
            self.last_rx = time.time()
            if op == 0x8:
                return None
            if op == 0x9:
                self.pings += 1
                if self.pings == 1:
                    self._log('收到云端 WebSocket ping（连接活跃，巡检靠它）')
                self._control(0xA, data)
                continue
            if op == 0xA:
                self.pongs += 1
                continue
            if op in (0x1, 0x0):
                chunks.append(data)
                if fin:
                    return b''.join(chunks).decode('utf-8', 'replace')
                continue
            if op == 0x2:                              # 二进制帧：本项目不会用到
                return b''.join([data]).decode('utf-8', 'replace')

    def _read_exact(self, n):
        buf = b''
        while len(buf) < n:
            part = self.sock.recv(n - len(buf))
            if not part:
                raise ConnectionError('连接已关闭')
            buf += part
        return buf

    def _frame(self):
        b1, b2 = self._read_exact(2)
        fin = bool(b1 & 0x80)
        op = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack('>H', self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack('>Q', self._read_exact(8))[0]
        mask = self._read_exact(4) if masked else None
        data = self._read_exact(length) if length else b''
        if mask:
            data = bytes(c ^ mask[i % 4] for i, c in enumerate(data))
        return fin, op, data
