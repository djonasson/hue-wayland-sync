"""Philips Hue Entertainment streaming: the bridge's REST calls and the encrypted (DTLS, pre-shared key) colour stream.

The DTLS connection uses the system's OpenSSL library directly, so the streaming secret never appears on a command line.
"""
import ctypes, hashlib, hmac, http.client, json, os, socket, ssl, stat, struct, subprocess, sys, time

CONFIG_DIR = os.path.expanduser('~/.config/hue-wayland-sync')
CREDENTIALS = os.path.join(CONFIG_DIR, 'credentials.json')
PORT = 2100
PAIR_WAIT_SECONDS = 60


def write_private(path, data):
    """Write bytes to a file only the owner can read, in a directory only the owner can enter, replacing it in one step."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path + '.new', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd, data); os.close(fd)
    os.replace(path + '.new', path)


def _connect(host):
    """An open HTTPS connection and the SHA-256 fingerprint of the certificate it presented. Nothing has been sent yet.
    The certificate is NOT verified here (the bridge's is issued for its serial number, not its address): this is the only
    place such a connection is made, and every caller compares the fingerprint before sending anything."""
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    conn = http.client.HTTPSConnection(host, timeout=8, context=ctx); conn.connect()
    return conn, conn.sock.getpeercert(binary_form=True)


def _fingerprint(der):
    return hashlib.sha256(der).hexdigest()


class Bridge:
    """REST calls to the bridge. The bridge's certificate is issued by Philips' own authority for its serial number, not for its
    address, so ordinary verification cannot be used. Instead the certificate is pinned: its SHA-256 fingerprint is recorded in the
    credentials file when the bridge is paired (pair(), confirmed by the press of the bridge's button) or explicitly confirmed by
    the user (trust()), and every connection must present that certificate BEFORE the application key is sent. A missing pin or a
    changed certificate stops the program."""
    def __init__(self, path=CREDENTIALS):
        self._path = path
        with open(path) as f:
            if stat.S_IMODE(os.fstat(f.fileno()).st_mode) & 0o077:
                print(f'warning: {path} is readable by other users; it holds the bridge key. Fix with: chmod 600 {path}', file=sys.stderr)
            c = json.load(f)
        self.host, self._user, self._key, self.pin = c['bridge'], c['username'], bytes.fromhex(c['clientkey']), c.get('cert_sha256')

    def _check_pin(self, der):
        seen = _fingerprint(der)
        if self.pin is None:   # never trust silently: a key must not go to a bridge whose certificate nobody confirmed
            raise ConnectionError(f'no certificate fingerprint is pinned for the bridge in {self._path}; nothing was sent to it. '
                                  f'Run "hue-wayland-sync pair <bridge address>" to pair again, or "hue-wayland-sync trust" to confirm the certificate of the bridge already configured.')
        if not hmac.compare_digest(seen, self.pin):
            raise ConnectionError(f'the device at {self.host} presented a different certificate than the pinned one; nothing was sent to it. '
                                  f'If you replaced or reset the bridge yourself, pair again with "hue-wayland-sync pair {self.host}"; otherwise something else is answering at its address.')

    def _call(self, method, path, body=None):
        """One request over a pinned connection. Returns (response headers, parsed JSON body or None)."""
        conn, der = _connect(self.host)
        try:
            self._check_pin(der)   # before any header leaves
            conn.request(method, path, headers={'hue-application-key': self._user, 'Content-Type': 'application/json'}, body=None if body is None else json.dumps(body))
            r = conn.getresponse(); raw = r.read()
        finally:
            conn.close()
        if r.status >= 400: raise ConnectionError(f'bridge answered {r.status} to {method} {path}')
        return r.headers, (json.loads(raw) if raw.strip().startswith((b'{', b'[')) else None)

    def trust(self, seen):
        with open(self._path) as f: c = json.load(f)
        c['cert_sha256'] = self.pin = seen
        write_private(self._path, json.dumps(c).encode())

    def application_id(self):
        return self._call('GET', '/auth/v1')[0]['hue-application-id']

    def areas(self):
        return self._call('GET', '/clip/v2/resource/entertainment_configuration')[1]['data']

    def area(self, name=None):
        a = [x for x in self.areas() if name is None or x['metadata']['name'] == name]
        if not a: raise LookupError(f'no entertainment area{" named " + name if name else ""} on the bridge')
        return a[0]

    def area_status(self, area_id):
        """'active' while some application streams to the area, else 'inactive'; None if the area no longer exists."""
        return next((x['status'] for x in self.areas() if x['id'] == area_id), None)

    def set_streaming(self, area_id, on):
        self._call('PUT', f'/clip/v2/resource/entertainment_configuration/{area_id}', {'action': 'start' if on else 'stop'})

    def light_states(self, area):
        """What each light of the area shows now, in the form restore_lights() sends back."""
        out = {}
        for ref in area.get('light_services', []):
            l = self._call('GET', f"/clip/v2/resource/light/{ref['rid']}")[1]['data'][0]
            st = {'on': {'on': l['on']['on']}, 'dimming': {'brightness': l['dimming']['brightness']}}
            points = (l.get('gradient') or {}).get('points') or []
            if (l.get('color_temperature') or {}).get('mirek_valid'): st['color_temperature'] = {'mirek': l['color_temperature']['mirek']}
            elif points: st['gradient'] = {'points': [{'color': {'xy': p['color']['xy']}} for p in points]}
            elif 'color' in l: st['color'] = {'xy': l['color']['xy']}
            out[ref['rid']] = st
        return out

    def restore_lights(self, states):
        """The bridge leaves a light on its last streamed colours when a stream ends; this puts back what it showed before."""
        for rid, st in states.items(): self._call('PUT', f'/clip/v2/resource/light/{rid}', st)

    def open_stream(self, area_id):
        return Stream(self.host, self.application_id().encode(), self._key, area_id)


def presented(host):
    """(SHA-256 fingerprint, certificate subject) of what answers at host. Only a TLS handshake is made; nothing is sent."""
    conn, der = _connect(host); conn.close()
    subject = subprocess.run(['openssl', 'x509', '-inform', 'DER', '-noout', '-subject', '-nameopt', 'RFC2253'], input=der, capture_output=True).stdout.decode(errors='replace').strip()
    return _fingerprint(der), subject or 'subject unreadable'


def pair(host, name, confirm, path=CREDENTIALS):
    """Ask the bridge for an application key and streaming secret; it grants them only within 30 s of its button being pressed.
    Before anything is requested, confirm(fingerprint, subject) must return True: the certificate subject carries the bridge ID,
    which the user compares with the label on the device. Every pairing request must then arrive over a connection presenting that
    same certificate, and it is the one pinned. Returns the fingerprint."""
    expected, subject = presented(host)
    if not confirm(expected, subject): raise PermissionError('not confirmed; nothing was requested from the device and nothing was stored')
    for _ in range(PAIR_WAIT_SECONDS // 3):
        conn, der = _connect(host)
        try:
            if not hmac.compare_digest(_fingerprint(der), expected):
                raise ConnectionError('the certificate changed during pairing; stopped, nothing was stored')
            conn.request('POST', '/api', body=json.dumps({'devicetype': name, 'generateclientkey': True}), headers={'Content-Type': 'application/json'})
            r = json.loads(conn.getresponse().read())[0]
        finally:
            conn.close()
        if 'success' in r:
            granted = {'bridge': host, 'username': r['success']['username'], 'clientkey': r['success']['clientkey'], 'cert_sha256': expected}
            write_private(path, json.dumps(granted).encode())
            return expected
        time.sleep(3)
    raise TimeoutError("the bridge's button was not pressed in time; nothing was stored")


def message(area_id, sequence, colours):
    """One HueStream v2 packet. colours: {channel id: (r, g, b)} with each value 0.0-1.0."""
    out = b'HueStream' + bytes([2, 0, sequence & 0xFF, 0, 0, 0, 0]) + area_id.encode('ascii')
    for ch, rgb in sorted(colours.items()):
        out += bytes([ch]) + struct.pack('>HHH', *(max(0, min(65535, round(v * 65535))) for v in rgb))
    return out


_PSK_CB = ctypes.CFUNCTYPE(ctypes.c_uint, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint)
BIO_NOCLOSE, BIO_CTRL_DGRAM_SET_CONNECTED, BIO_CTRL_DGRAM_SET_RECV_TIMEOUT = 0, 32, 33
HANDSHAKE_IN_PROGRESS = (ssl.SSL_ERROR_WANT_READ, ssl.SSL_ERROR_WANT_WRITE)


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
            ctypes.memmove(ident_buf, identity + b'\0', len(identity) + 1); ctypes.memmove(psk_buf, key, len(key))
            return len(key)
        self._cb = _PSK_CB(psk)   # kept so it is not garbage-collected while OpenSSL holds it

        self._ssl = self._ctx = self._sock = None   # so close() works however far set-up got
        try:
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); self._sock.connect((host, PORT))
            address = self._sock.getpeername()[0]   # numeric, also when the bridge is configured by name
            self._ctx = L.SSL_CTX_new(L.DTLS_client_method())
            if not self._ctx: raise OSError('OpenSSL could not create a DTLS context')
            if L.SSL_CTX_set_cipher_list(self._ctx, b'PSK-AES128-GCM-SHA256') != 1: raise OSError('OpenSSL lacks the cipher the bridge requires')
            L.SSL_CTX_set_psk_client_callback(self._ctx, self._cb)
            self._ssl = L.SSL_new(self._ctx)
            bio = C.BIO_new_dgram(self._sock.fileno(), BIO_NOCLOSE)
            addr = C.BIO_ADDR_new(); C.BIO_ADDR_rawmake(addr, socket.AF_INET, socket.inet_aton(address), 4, socket.htons(PORT))
            C.BIO_ctrl(bio, BIO_CTRL_DGRAM_SET_CONNECTED, 0, addr); C.BIO_ADDR_free(addr)
            tv = struct.pack('ll', 1, 0); C.BIO_ctrl(bio, BIO_CTRL_DGRAM_SET_RECV_TIMEOUT, 0, tv)   # so a silent bridge cannot hang the handshake forever
            L.SSL_set_bio(self._ssl, bio, bio)
            for _ in range(8):   # each attempt waits up to a second; DTLS resends its hello itself
                r = L.SSL_connect(self._ssl)
                if r == 1 or L.SSL_get_error(self._ssl, r) not in HANDSHAKE_IN_PROGRESS: break   # done, or failed for good
            if r != 1: raise ConnectionError('the bridge did not accept the encrypted stream (is the area started, are the credentials current?)')
        except BaseException:
            self.close()
            raise

    def send(self, colours):
        m = message(self.area_id, self._seq, colours); self._seq += 1
        if self._lib.SSL_write(self._ssl, m, len(m)) <= 0: raise ConnectionError('stream closed by the bridge')

    def close(self):
        if self._ssl: self._lib.SSL_shutdown(self._ssl); self._lib.SSL_free(self._ssl); self._ssl = None
        if self._ctx: self._lib.SSL_CTX_free(self._ctx); self._ctx = None
        if self._sock: self._sock.close(); self._sock = None
