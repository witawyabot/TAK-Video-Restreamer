"""
Re-label KLV in an MPEG-TS byte stream from "synchronous" back to "asynchronous"
(MISB ST 1402), the way UAS senders produce it.

MediaMTX re-muxes incoming async KLV (stream_type 0x06, PES stream_id 0xBD,
"KLVA" registration descriptor) as *synchronous* metadata: stream_type 0x15,
stream_id 0xFC and a 5-byte Metadata AU cell header in front of every KLV packet.
The timestamps are not tied to video frames, so receivers that check (e.g.
"Sync KLV Mislabeled") complain or take longer to settle.

KlvAsyncFixer.feed(bytes) -> bytes rewrites, packet by packet:
  * PMT: KLV entries with stream_type 0x15 -> 0x06, a KLVA registration
    descriptor added in front of the existing metadata descriptors, CRC redone.
  * KLV PES: stream_id 0xFC -> 0xBD, the 5-byte AU cell header removed
    (made up with adaptation-field stuffing so packet counts and continuity
    counters stay the same), PES_packet_length adjusted.
Everything else passes through untouched. Anything unexpected is passed
through unchanged rather than guessed at.
"""
import struct

TS = 188
_REG_KLVA = b'\x05\x04KLVA'


def _crc32_mpeg(data):
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if crc & 0x80000000 else (crc << 1) & 0xFFFFFFFF
    return crc


class KlvAsyncFixer:
    def __init__(self):
        self._rest = b''
        self._pmt_pids = set()
        self._klv_pids = set()
        self._pmt_cache = {}   # original packet bytes (minus CC) -> rewritten section payload

    # -- public ---------------------------------------------------------------
    def feed(self, data):
        data = self._rest + data
        out = bytearray()
        i = 0
        n = len(data)
        while i + TS <= n:
            if data[i] != 0x47:
                # lost sync: resync on the next 0x47 that starts a packet chain
                j = data.find(b'\x47', i + 1)
                if j < 0:
                    i = n
                    break
                out += data[i:j]
                i = j
                continue
            out += self._packet(data[i:i + TS])
            i += TS
        self._rest = data[i:]
        return bytes(out)

    # -- internals ------------------------------------------------------------
    def _packet(self, p):
        pid = ((p[1] & 0x1F) << 8) | p[2]
        if pid == 0:
            self._read_pat(p)
            return p
        if pid in self._pmt_pids:
            return self._fix_pmt(p)
        if pid in self._klv_pids and (p[1] & 0x40):
            return self._fix_klv_start(p)
        return p

    @staticmethod
    def _payload_offset(p):
        afc = (p[3] >> 4) & 3
        if afc in (0, 2):
            return None
        return 4 + (1 + p[4] if afc == 3 else 0)

    def _read_pat(self, p):
        off = self._payload_offset(p)
        if off is None or not (p[1] & 0x40):
            return
        off += 1 + p[off]                      # pointer_field
        if off + 8 > TS or p[off] != 0x00:
            return
        sec_len = ((p[off + 1] & 0x0F) << 8) | p[off + 2]
        end = min(off + 3 + sec_len - 4, TS)
        j = off + 8
        pids = set()
        while j + 4 <= end:
            prog = (p[j] << 8) | p[j + 1]
            if prog != 0:
                pids.add(((p[j + 2] & 0x1F) << 8) | p[j + 3])
            j += 4
        if pids:
            self._pmt_pids = pids

    def _fix_pmt(self, p):
        if not (p[1] & 0x40):
            return p
        off = self._payload_offset(p)
        if off is None:
            return p
        sec = off + 1 + p[off]
        if sec + 12 > TS or p[sec] != 0x02:
            return p
        sec_len = ((p[sec + 1] & 0x0F) << 8) | p[sec + 2]
        if sec + 3 + sec_len > TS:
            return p                           # spans packets: leave alone
        body = bytearray(p[sec:sec + 3 + sec_len - 4])
        prog_info_len = ((body[10] & 0x0F) << 8) | body[11]
        j = 12 + prog_info_len
        changed = False
        klv = set()
        while j + 5 <= len(body):
            st = body[j]
            epid = ((body[j + 1] & 0x1F) << 8) | body[j + 2]
            es_len = ((body[j + 3] & 0x0F) << 8) | body[j + 4]
            desc = bytes(body[j + 5:j + 5 + es_len])
            if st == 0x15 and b'KLVA' in desc:
                klv.add(epid)
                if not desc.startswith(_REG_KLVA):
                    desc = _REG_KLVA + desc
                body[j] = 0x06
                new_len = len(desc)
                body[j + 3] = (body[j + 3] & 0xF0) | (new_len >> 8)
                body[j + 4] = new_len & 0xFF
                body[j + 5:j + 5 + es_len] = desc
                es_len = new_len
                changed = True
            elif st == 0x06 and b'KLVA' in desc:
                klv.add(epid)
            j += 5 + es_len
        self._klv_pids = klv
        if not changed:
            return p
        new_sec_len = len(body) - 3 + 4
        body[1] = (body[1] & 0xF0) | (new_sec_len >> 8)
        body[2] = new_sec_len & 0xFF
        section = bytes(body) + struct.pack('>I', _crc32_mpeg(body))
        head = p[:sec]
        pkt = head + section
        if len(pkt) > TS:
            return p
        return pkt + b'\xFF' * (TS - len(pkt))

    def _fix_klv_start(self, p):
        off = self._payload_offset(p)
        if off is None or off + 9 > TS:
            return p
        if p[off:off + 3] != b'\x00\x00\x01' or p[off + 3] != 0xFC:
            return p
        hdr_len = p[off + 8]
        cell = off + 9 + hdr_len               # start of the AU cell header
        if cell + 5 > TS:
            return p
        # Metadata AU cell: service_id, sequence, flags(fragment bits = 11 when complete), length(16)
        flags = p[cell + 2]
        if (flags & 0xC0) != 0xC0:
            return p                           # fragmented cells: don't touch
        pkt = bytearray(p)
        pkt[off + 3] = 0xBD
        pes_len = (pkt[off + 4] << 8) | pkt[off + 5]
        if pes_len >= 5:
            pes_len -= 5
            pkt[off + 4] = pes_len >> 8
            pkt[off + 5] = pes_len & 0xFF
        # Drop the 5 cell-header bytes and make room with adaptation-field stuffing
        payload = bytes(pkt[off:cell]) + bytes(pkt[cell + 5:])
        afc = (pkt[3] >> 4) & 3
        if afc == 3:
            af_len = pkt[4]
            # an empty adaptation field has no flags byte yet; give it one
            af = (bytes(pkt[5:5 + af_len]) + b'\xFF' * 5) if af_len else (b'\x00' + b'\xFF' * 4)
            new = bytes(pkt[:4]) + bytes([af_len + 5]) + af + payload
        else:
            pkt[3] = (pkt[3] & 0xCF) | 0x30
            new = bytes(pkt[:4]) + bytes([4, 0x00, 0xFF, 0xFF, 0xFF]) + payload
        return new if len(new) == TS else p
