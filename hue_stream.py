"""Philips Hue Entertainment streaming: the bridge's REST calls and the encrypted (DTLS, pre-shared key) colour stream.

The DTLS connection uses the system's OpenSSL library directly, so the streaming secret never appears on a command line.
"""
import ctypes, hashlib, hmac, http.client, json, os, socket, ssl, struct, subprocess, sys

CREDENTIALS = os.path.expanduser('~/.config/hue-wayland-sync/credentials.json')
PORT = 2100


class Bridge:
    """REST calls to the bridge. The bridge's certificate is issued by Philips' own authority for its serial number, not for its
    address, so ordinary verification cannot be used. Instead the certificate is pinned: its SHA-256 fingerprint is recorded in the
    credentials file when the bridge is paired (pair(), confirmed by the press of the bridge's button) or explicitly confirmed by
    the user (trust()), and every connection must present that certificate BEFORE the application key is sent. A missing pin or a
    changed certificate stops the program."""
    def __init__(self, path=CREDENTIALS):
        self._path = path; c = json.load(open(path))
        self.host, self._user, self._key, self._pin = c['bridge'], c['username'], bytes.fromhex(c['clientkey']), c.get('cert_sha256')
        self._ctx = ssl.create_default_context(); self._ctx.check_hostname = False; self._ctx.verify_mode = ssl.CERT_NONE   # verified by the pin in _call instead

    def _check_pin(self, der):
        seen = hashlib.sha256(der).hexdigest()
        if self._pin is None:   # never trust silently: a key must not go to a bridge whose certificate nobody confirmed
            raise ConnectionError(f'no certificate fingerprint is pinned for the bridge in {self._path}; nothing was sent to it. '
                                  f'Run "hue-wayland-sync pair <bridge address>" to pair again, or "hue-wayland-sync trust" to confirm the certificate of the bridge already configured.')
        if not hmac.compare_digest(seen, self._pin):
            raise ConnectionError(f'the device at {self.host} presented a different certificate than the pinned one; nothing was sent to it. '
                                  f'If you replaced or reset the bridge yourself, pair again with "hue-wayland-sync pair {self.host}"; otherwise something else is answering at its address.')

    def _call(self, method, path, body=None):
        conn = http.client.HTTPSConnection(self.host, timeout=8, context=self._ctx)
        conn.connect(); self._check_pin(conn.sock.getpeercert(binary_form=True))   # before any header leaves
        conn.request(method, path, headers={'hue-application-key': self._user, 'Content-Type': 'application/json'}, body=None if body is None else json.dumps(body))
        r = conn.getresponse()
        if r.status >= 400: raise ConnectionError(f'bridge answered {r.status} to {method} {path}')
        return r

    def presented(self):
        """(fingerprint, subject) of the certificate the configured address presents now. Sends nothing but the TLS handshake."""
        return presented(self.host)

    @property
    def pin(self): return self._pin

    def trust(self, seen):
        c = json.load(open(self._path)); c['cert_sha256'] = self._pin = seen; _write_private(self._path, c)

    def application_id(self):
        return self._call('GET', '/auth/v1').headers['hue-application-id']

    def areas(self):
        return json.loads(self._call('GET', '/clip/v2/resource/entertainment_configuration').read())['data']

    def area(self, name=None):
        a = [x for x in self.areas() if name is None or x['metadata']['name'] == name]
        if not a: raise SystemExit(f'no entertainment area{" named " + name if name else ""} on the bridge')
        return a[0]

    def set_streaming(self, area_id, on):
        self._call('PUT', f'/clip/v2/resource/entertainment_configuration/{area_id}', {'action': 'start' if on else 'stop'}).read()

    def light_states(self, area):
        """What each light of the area shows now, in the form restore_lights() sends back."""
        out = {}
        for ref in area.get('light_services', []):
            l = json.loads(self._call('GET', f"/clip/v2/resource/light/{ref['rid']}").read())['data'][0]
            st = {'on': {'on': l['on']['on']}, 'dimming': {'brightness': l['dimming']['brightness']}}
            points = (l.get('gradient') or {}).get('points') or []
            if (l.get('color_temperature') or {}).get('mirek_valid'): st['color_temperature'] = {'mirek': l['color_temperature']['mirek']}
            elif points: st['gradient'] = {'points': [{'color': {'xy': p['color']['xy']}} for p in points]}
            elif 'color' in l: st['color'] = {'xy': l['color']['xy']}
            out[ref['rid']] = st
        return out

    def restore_lights(self, states):
        """The bridge leaves a light on its last streamed colours when a stream ends; this puts back what it showed before."""
        for rid, st in states.items(): self._call('PUT', f'/clip/v2/resource/light/{rid}', st).read()

    def open_stream(self, area_id):
        return Stream(self.host, self.application_id().encode(), self._key, area_id)


def _write_private(path, obj):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path + '.new', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600); os.write(fd, json.dumps(obj).encode()); os.close(fd); os.replace(path + '.new', path)


def _unverified():
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE; return ctx


def presented(host):
    """(SHA-256 fingerprint, certificate subject) of what answers at host. Only a TLS handshake is made; nothing is sent."""
    conn = http.client.HTTPSConnection(host, timeout=8, context=_unverified()); conn.connect()
    try: der = conn.sock.getpeercert(binary_form=True)
    finally: conn.close()
    subject = subprocess.run(['openssl', 'x509', '-inform', 'DER', '-noout', '-subject', '-nameopt', 'RFC2253'], input=der, capture_output=True).stdout.decode(errors='replace').strip()
    return hashlib.sha256(der).hexdigest(), subject or 'subject unreadable'


def fingerprint(host, ctx=None):
    return presented(host)[0]


def pair(host, name, confirm, path=CREDENTIALS, wait=60, sleep=None):
    """Ask the bridge for an application key and streaming secret; it grants them only within 30 s of its button being pressed.
    Before anything is requested, confirm(fingerprint, subject) must return True: the certificate subject carries the bridge ID,
    which the user compares with the label on the device. Every pairing request must then arrive over a connection presenting that
    same certificate, and it is the one pinned. Returns the fingerprint."""
    import time
    expected, subject = presented(host)
    if not confirm(expected, subject): raise PermissionError('not confirmed; nothing was requested from the device and nothing was stored')
    for _ in range(max(1, wait // 3)):
        conn = http.client.HTTPSConnection(host, timeout=8, context=_unverified()); conn.connect()
        seen = hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
        if not hmac.compare_digest(seen, expected): conn.close(); raise ConnectionError('the certificate changed during pairing; stopped, nothing was stored')
        conn.request('POST', '/api', body=json.dumps({'devicetype': name, 'generateclientkey': True}), headers={'Content-Type': 'application/json'})
        r = json.loads(conn.getresponse().read())[0]; conn.close()
        if 'success' in r:
            _write_private(path, {'bridge': host, 'username': r['success']['username'], 'clientkey': r['success']['clientkey'], 'cert_sha256': expected}); return expected
        (sleep or time.sleep)(3)
    raise TimeoutError("the bridge's button was not pressed in time; nothing was stored")


def message(area_id, sequence, colours):
    """One HueStream v2 packet. colours: {channel id: (r, g, b)} with each value 0.0-1.0."""
    out = b'HueStream' + bytes([2, 0, sequence & 0xFF, 0, 0, 0, 0]) + area_id.encode('ascii')
    for ch, rgb in sorted(colours.items()):
        out += bytes([ch]) + struct.pack('>HHH', *(max(0, min(65535, round(v * 65535))) for v in rgb))
    return out


_PSK_CB = ctypes.CFUNCTYPE(ctypes.c_uint, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint)
BIO_NOCLOSE, BIO_CTRL_DGRAM_SET_CONNECTED, BIO_CTRL_DGRAM_SET_RECV_TIMEOUT = 0, 32, 33


class Stream:
    def __init__(self, host, identity, key, area_id):
        self.area_id, self._seq = area_id, 0
        L = self._lib = ctypes.CDLL('libssl.so.3'); C = ctypes.CDLL('libcrypto.so.3')
        for f in (L.DTLS_client_method, L.SSL_CTX_new, L.SSL_new, C.BIO_new_dgram, C.BIO_ADDR_new): f.restype = ctypes.c_void_p
        L.SSL_CTX_new.argtypes = [ctypes.c_void_p]; L.SSL_new.argtypes = [ctypes.c_void_p]
        L.SSL_CTX_set_cipher_list.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        L.SSL_CTX_set_psk_client_callback.argtypes = [ctypes.c_void_p, _PSK_CB]
        L.SSL_set_bio.argtypes = [ctypes.c_void_p] * 3
        for f in (L.SSL_connect, L.SSL_shutdown, L.SSL_free, L.SSL_CTX_free): f.argtypes = [ctypes.c_void_p]
        L.SSL_write.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        L.SSL_get_error.argtypes = [ctypes.c_void_p, ctypes.c_int]
        C.BIO_new_dgram.argtypes = [ctypes.c_int, ctypes.c_int]
        C.BIO_ADDR_rawmake.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_ushort]
        C.BIO_ctrl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long, ctypes.c_void_p]; C.BIO_ADDR_free.argtypes = [ctypes.c_void_p]

        def psk(_ssl, _hint, ident_buf, max_ident, psk_buf, max_psk):
            if len(identity) + 1 > max_ident or len(key) > max_psk: return 0
            ctypes.memmove(ident_buf, identity + b'\0', len(identity) + 1); ctypes.memmove(psk_buf, key, len(key)); return len(key)
        self._cb = _PSK_CB(psk)   # kept so it is not garbage-collected while OpenSSL holds it

        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); self._sock.connect((host, PORT))
        self._ctx = L.SSL_CTX_new(L.DTLS_client_method())
        if L.SSL_CTX_set_cipher_list(self._ctx, b'PSK-AES128-GCM-SHA256') != 1: raise OSError('OpenSSL lacks the cipher the bridge requires')
        L.SSL_CTX_set_psk_client_callback(self._ctx, self._cb)
        self._ssl = L.SSL_new(self._ctx)
        bio = C.BIO_new_dgram(self._sock.fileno(), BIO_NOCLOSE)
        addr = C.BIO_ADDR_new(); C.BIO_ADDR_rawmake(addr, socket.AF_INET, socket.inet_aton(host), 4, socket.htons(PORT))
        C.BIO_ctrl(bio, BIO_CTRL_DGRAM_SET_CONNECTED, 0, addr); C.BIO_ADDR_free(addr)
        tv = struct.pack('ll', 1, 0); C.BIO_ctrl(bio, BIO_CTRL_DGRAM_SET_RECV_TIMEOUT, 0, tv)   # so a silent bridge cannot hang the handshake forever
        L.SSL_set_bio(self._ssl, bio, bio)
        for _ in range(8):   # each attempt waits up to a second; DTLS resends its hello itself
            r = L.SSL_connect(self._ssl)
            if r == 1: break
            if L.SSL_get_error(self._ssl, r) not in (2, 3): break   # anything but want-read/want-write is final
        if r != 1:
            self.close(); raise ConnectionError('the bridge did not accept the encrypted stream (is the area started, are the credentials current?)')

    def send(self, colours):
        m = message(self.area_id, self._seq, colours); self._seq += 1
        if self._lib.SSL_write(self._ssl, m, len(m)) <= 0: raise ConnectionError('stream closed by the bridge')

    def close(self):
        if getattr(self, '_ssl', None): self._lib.SSL_shutdown(self._ssl); self._lib.SSL_free(self._ssl); self._ssl = None
        if getattr(self, '_ctx', None): self._lib.SSL_CTX_free(self._ctx); self._ctx = None
        if getattr(self, '_sock', None): self._sock.close(); self._sock = None
