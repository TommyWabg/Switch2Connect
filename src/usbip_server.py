# Switch2Connect - A Python and ESP32-S3 bridge utility for Switch 2 controller inputs.
# Copyright (C) 2026 TommyWabg
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
# Contact Information:
# Electronic Mail: tommyw9318@gmail.com

import socket
import struct
import threading
import logging
import time
import queue
import select

logger = logging.getLogger(__name__)

SOCKET_DISCONNECT_ERRNOS = {32, 10038, 10053, 10054, 10058}


def is_socket_disconnect(exc):
    if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError)):
        return True
    return (
        isinstance(exc, OSError) and
        (getattr(exc, "winerror", None) in SOCKET_DISCONNECT_ERRNOS or
         getattr(exc, "errno", None) in SOCKET_DISCONNECT_ERRNOS)
    )



# Switch 2 Pro Controller - HID Report Descriptor (31 Bytes)
SWITCH_PRO_REPORT_DESCRIPTOR = bytes([
    0x06, 0x00, 0xff, 0x09, 0x01, 0xa1, 0x01, 0x15, 0x00, 0x26, 0xff, 0x00,
    0x75, 0x08, 0x85, 0x05, 0x95, 0x3f, 0x09, 0x01, 0x81, 0x02,
    0x85, 0x02, 0x95, 0x3f, 0x09, 0x01, 0x91, 0x02, 0xc0
])

# USBIP Protocol Constants
USBIP_VERSION = 0x0111
OP_REQ_DEVLIST = 0x8005
OP_REP_DEVLIST = 0x0005
OP_REQ_IMPORT = 0x8003
OP_REP_IMPORT = 0x0003

USBIP_CMD_SUBMIT = 0x00000001
USBIP_RET_SUBMIT = 0x00000003
USBIP_CMD_UNLINK = 0x00000002
USBIP_RET_UNLINK = 0x00000004

class USBIPServer:
    def __init__(self, host="127.0.0.1", port=3240, on_rumble_callback=None, bus_id="1-1", mac_address=None, on_audio_data_callback=None, on_disconnect_callback=None):
        self.host = host
        self.port = port
        self.on_rumble_callback = on_rumble_callback
        self.on_audio_data_callback = on_audio_data_callback
        self.on_disconnect_callback = on_disconnect_callback
        self.bus_id = bus_id
        
        # Extract devnum from bus_id
        try:
            self.devnum = int(self.bus_id.split("-")[-1])
        except Exception:
            self.devnum = 1
        
        self.mac_bytes = None
        if mac_address:
            try:
                cleaned = mac_address.replace(":", "").replace("-", "").strip()
                if len(cleaned) == 12:
                    val_bytes = bytes.fromhex(cleaned)
                    self.mac_bytes = val_bytes[::-1] # LSB-first
            except Exception as e:
                logger.error(f"Error parsing MAC address {mac_address}: {e}")
        
        if self.mac_bytes is None:
            # Fallback unique MAC based on devnum: 38:C6:CE:27:FC:2D -> 2d fc 27 ce c6 38
            mac_array = bytearray(b"\x2d\xfc\x27\xce\xc6\x38")
            mac_array[0] = (mac_array[0] + self.devnum) & 0xff
            self.mac_bytes = bytes(mac_array)
            
        self.server_socket = None
        self.running = False
        self.server_thread = None
        self.client_thread = None
        
        # State queue for inputs and bulk responses
        self.input_queue = queue.Queue(maxsize=16)
        self.subcmd_reply_queue = queue.Queue(maxsize=4)
        self.bulk_response_queue = queue.Queue()
        self.pending_in_urbs = queue.Queue()
        self.last_state = bytearray(64)
        self.last_state[0] = 0x05 # Report ID
        self.last_state[2] = 0x12 # Switch 2 status byte
        self.seq_num = 0

        # Optional EP1 IN hook (Switch 2 Pro / Switch 2 Emu Mode): called as
        # finalizer(bytearray(report)) -> bytes-like right before each EP1 IN
        # reply is sent (immediate and deferred paths).
        self.in_report_finalizer = None
        
        # Lock for thread safety
        self.lock = threading.Lock()
        self.send_lock = threading.Lock()

        # Unlink / cancellation tracking.  Deferred URBs (HID IN, audio IN/OUT) are
        # completed on background threads.  If the host UNLINKs one before we complete
        # it, sending a late RET_SUBMIT is a protocol hazard, so every deferred path
        # must claim its seqnum before replying and skip it if it was unlinked.  The
        # UNLINK handler and the completion paths both go through _urb_lock so the
        # decision is race-free, and the RET_UNLINK status reflects whether the URB was
        # still pending (genuinely cancelled) or already gone.
        self._pending_seqnums = set()
        self._unlinked_seqnums = set()
        self._urb_lock = threading.Lock()

    def start(self):
        self.running = True
        self.server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server_socket.bind((self.host, self.port))
        self.server_socket.listen(1)
        
        self.server_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self.in_thread = threading.Thread(target=self._in_urb_loop, daemon=True)
        self.server_thread.start()
        self.in_thread.start()
        logger.info(f"USBIP Server started on {self.host}:{self.port}")

    def stop(self):
        self.running = False
        if self.server_socket:
            try:
                # Force close to wake up accept()
                self.server_socket.close()
            except Exception:
                pass
        
        # Wake up any blocked queues
        self.update_state(self.last_state)
        self.pending_in_urbs.put(None)
        
        if self.server_thread:
            self.server_thread.join(timeout=2.0)
        logger.info("USBIP Server stopped.")

    def update_state(self, state_bytes):
        with self.lock:
            self.last_state = bytearray(state_bytes)
            self.last_state[1] = self.seq_num & 0xff
            self.seq_num += 1
            
        # Push to queue to wake up any pending read
        try:
            # Clear old if not consumed
            if self.input_queue.full():
                self.input_queue.get_nowait()
            self.input_queue.put_nowait(bytes(self.last_state))
        except Exception:
            pass

    # --- Deferred EP1 IN pacing (Native Rumble only) -------------------------
    # Enabled by the owner via `in_pacing_defer_predicate` (a callable returning
    # True while Native Rumble is active).  Everything runs on the recv thread:
    # no extra Python thread, so no GIL hand-off on the USBIP hot path.
    def _in_pacing_deferred(self):
        predicate = getattr(self, 'in_pacing_defer_predicate', None)
        if predicate is None:
            return False
        try:
            return bool(predicate())
        except Exception:
            return False

    def _record_ep1_in(self, reply_data):
        """EP1 IN diagnostics, one INFO line per 5 s: replies/s, interval, how
        many carried a new IMU timestamp (bytes 43-46) and deferred-list depth."""
        try:
            now = time.perf_counter()
            st = getattr(self, '_ep1_in_stats', None)
            if st is None:
                st = self._ep1_in_stats = {'since': now, 'n': 0, 'new_ts': 0, 'last': 0.0,
                                           'int_max': 0.0, 'last_ts': None, 'defer_max': 0}
            st['n'] += 1
            if st['last']:
                st['int_max'] = max(st['int_max'], now - st['last'])
            st['last'] = now
            ts = bytes(reply_data[43:47]) if len(reply_data) >= 47 else None
            if ts != st['last_ts']:
                st['new_ts'] += 1
                st['last_ts'] = ts
            st['defer_max'] = max(st['defer_max'], len(getattr(self, '_deferred_in', None) or ()))
            elapsed = now - st['since']
            if elapsed >= 5.0:
                n = st['n']
                logger.info("EP1 IN stats: %d replies/%.1fs (%.1f/s, avg %.2fms, max %.1fms), "
                            "%d with a new IMU timestamp (%.1f/s), deferred max %d",
                            n, elapsed, n / elapsed, elapsed / max(1, n) * 1000.0,
                            st['int_max'] * 1000.0, st['new_ts'], st['new_ts'] / elapsed,
                            st['defer_max'])
                st.update(since=now, n=0, new_ts=0, int_max=0.0, defer_max=0)
        except Exception:
            pass

    def _finalize_ep1_in(self, reply_data):
        """Apply the optional per-server EP1 IN finalizer to a report."""
        finalizer = getattr(self, 'in_report_finalizer', None)
        if finalizer is None:
            return reply_data
        try:
            return bytes(finalizer(bytearray(reply_data)))
        except Exception as e:
            logger.debug(f"EP1 IN finalizer error: {e}")
            return reply_data

    def _latest_input_report(self):
        """Newest queued EP1 IN state (older queued states are dropped), or the
        held last_state when nothing new arrived since the previous reply."""
        reply_data = None
        while True:
            try:
                reply_data = self.input_queue.get_nowait()
            except queue.Empty:
                break
        if reply_data is None:
            with self.lock:
                reply_data = bytes(self.last_state)
        return reply_data

    def _send_ep1_in_reply(self, sock, seqnum, devid, ep):
        self.last_ep_in_time = time.perf_counter()
        reply_data = self._latest_input_report()
        reply_data = self._finalize_ep1_in(reply_data)
        self._record_ep1_in(reply_data)
        ret_header = struct.pack(
            "!IIIII i IiiI 8s",
            USBIP_RET_SUBMIT, seqnum, devid, 1, ep, 0, len(reply_data),
            0, 0, 0, b"\x00" * 8
        )
        with self.send_lock:
            sock.sendall(ret_header + reply_data)

    def _service_deferred_in(self, sock):
        """Send deferred EP1 IN replies as they fall due (4 ms apart); return as
        soon as the socket has a new request to read, or nothing is deferred.

        The wait polls the socket (zero timeout) and sleeps in <= 1 ms slices.
        A select() timeout is rounded to the Windows timer tick (15.6 ms when
        the 1 ms timer request is not honoured, e.g. app window hidden), which
        cut the paced IN rate to ~65/s; time.sleep uses a high-resolution
        waitable timer (Python >= 3.11) and keeps the 4 ms pacing."""
        deferred = self._deferred_in
        while deferred:
            readable, _, _ = select.select([sock], [], [], 0)
            if readable:
                return
            wait = getattr(self, 'last_ep_in_time', 0) + 0.004 - time.perf_counter()
            if wait > 0:
                time.sleep(min(wait, 0.001))
                continue
            seqnum, devid, ep = deferred.pop(0)
            self._send_ep1_in_reply(sock, seqnum, devid, ep)

    def _cancel_deferred_in(self, seqnum):
        deferred = getattr(self, '_deferred_in', None)
        if not deferred:
            return False
        for i, item in enumerate(deferred):
            if item[0] == seqnum:
                del deferred[i]
                return True
        return False

    def _record_rumble_out_timing(self, t0, t1):
        """Rumble OUT diagnostics, logged at most every 5 s while rumble flows.

        interval = time between consecutive rumble OUT reports (SDL3 queues one
        every 12 ms; a steady interval above ~12 ms means SDL3's rumble queue is
        backing up).  handler = time spent in the rumble callback.
        """
        st = getattr(self, '_rumble_out_stats', None)
        if st is None:
            st = self._rumble_out_stats = {'last': 0.0, 'n': 0, 'int_sum': 0.0,
                                           'int_max': 0.0, 'cb_sum': 0.0,
                                           'cb_max': 0.0, 'since': t0}
        last = st['last']
        st['last'] = t0
        cb = t1 - t0
        st['n'] += 1
        st['cb_sum'] += cb
        st['cb_max'] = max(st['cb_max'], cb)
        if last and t0 - last < 0.5:
            iv = t0 - last
            st['int_sum'] += iv
            st['int_max'] = max(st['int_max'], iv)
        if t1 - st['since'] >= 5.0:
            n = st['n']
            if n > 1:
                logger.info(
                    "Rumble OUT stats: %d pkts/%.1fs, interval avg %.1fms max %.1fms, "
                    "handler avg %.2fms max %.2fms",
                    n, t1 - st['since'], st['int_sum'] / max(1, n - 1) * 1000.0,
                    st['int_max'] * 1000.0, st['cb_sum'] / n * 1000.0, st['cb_max'] * 1000.0)
            st.update(n=0, int_sum=0.0, int_max=0.0, cb_sum=0.0, cb_max=0.0, since=t1)

    def _recvexact(self, sock, n):
        """Read exactly n bytes from socket. Raises ConnectionError on disconnect."""
        buf = b""
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError(f"Connection closed while reading {n} bytes (got {len(buf)})")
            buf += chunk
        return buf

    def _reset_urb_tracking(self):
        """Clear per-connection unlink state when a new client attaches."""
        with self._urb_lock:
            self._pending_seqnums.clear()
            self._unlinked_seqnums.clear()
        self._deferred_in = []

    def _mark_urb_pending(self, seqnum):
        """Record that a URB was deferred to a background completion thread."""
        with self._urb_lock:
            self._pending_seqnums.add(seqnum)
            # Guard against leaks (e.g. a URB dropped when its socket died before the
            # loop completed it).  seqnums are monotonic within a connection, so
            # discarding the smallest entries is safe.
            if len(self._pending_seqnums) > 4096:
                for old in sorted(self._pending_seqnums)[:2048]:
                    self._pending_seqnums.discard(old)

    def _claim_urb_completion(self, seqnum):
        """Called by a completion path just before it sends RET_SUBMIT.

        Returns True if the reply should be sent, or False if the URB was UNLINKed
        and the reply must be suppressed.  Either way the seqnum leaves both sets.
        """
        with self._urb_lock:
            self._pending_seqnums.discard(seqnum)
            if seqnum in self._unlinked_seqnums:
                self._unlinked_seqnums.discard(seqnum)
                return False
            return True

    def _mark_urb_unlinked(self, seqnum):
        """Record an UNLINK request.

        Returns True if the URB was still pending on a background thread (a genuine
        cancellation -> RET_UNLINK status -ECONNRESET), or False if it had already
        completed or was never deferred (-> status 0).
        """
        with self._urb_lock:
            if seqnum in self._pending_seqnums:
                self._unlinked_seqnums.add(seqnum)
                if len(self._unlinked_seqnums) > 4096:
                    for old in sorted(self._unlinked_seqnums)[:2048]:
                        self._unlinked_seqnums.discard(old)
                return True
            return False

    def _accept_loop(self):
        while self.running:
            try:
                client_sock, client_addr = self.server_socket.accept()
                # Expand socket buffers to 1MB to prevent blocking on bursts of peak data
                try:
                    import socket
                    client_sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024 * 1024)
                    client_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
                except Exception as ex:
                    import logging
                    logging.getLogger(__name__).debug(f"Failed to expand socket buffer size: {ex}")
                import logging
                logging.getLogger(__name__).info(f"USBIP connection accepted from {client_addr}")
                self._handle_client(client_sock)
            except Exception as e:
                if self.running:
                    import logging
                    logging.getLogger(__name__).debug(f"Accept loop error: {e}")
                import time
                time.sleep(0.5)

    def _handle_client(self, sock):
        if hasattr(self, '_mark_socket_alive'):
            try:
                self._mark_socket_alive(sock)
            except Exception:
                pass
        try:
            # 1. Handle handshakes (OP_REQ_DEVLIST or OP_REQ_IMPORT)
            while self.running:
                header = sock.recv(8)
                if not header or len(header) < 8:
                    break
                
                version, code, status = struct.unpack("!HHI", header)
                if version != USBIP_VERSION:
                    logger.warning(f"Unsupported USBIP version: {version:#x}")
                    break
                
                if code == OP_REQ_DEVLIST:
                    logger.info("Handling OP_REQ_DEVLIST request")
                    self._send_devlist(sock)
                elif code == OP_REQ_IMPORT:
                    busid = sock.recv(32).decode('ascii').strip('\x00')
                    logger.info(f"Handling OP_REQ_IMPORT request for busid {busid}")
                    self._send_import_reply(sock)
                    # Enter Data Phase
                    self._data_phase_loop(sock)
                    break
                else:
                    logger.warning(f"Unknown OP_REQ code: {code:#x}")
                    break
        except Exception as e:
            if is_socket_disconnect(e):
                logger.info(f"USBIP client disconnected: {e}")
            else:
                logger.exception("Error in client handler")
        finally:
            should_notify_disconnect = self.running
            if hasattr(self, '_mark_socket_dead'):
                try:
                    self._mark_socket_dead(sock)
                except Exception:
                    pass
            if self.on_rumble_callback:
                try:
                    self.on_rumble_callback(bytearray(64))
                except Exception:
                    pass
            try:
                sock.close()
            except Exception:
                pass
            if should_notify_disconnect and self.on_disconnect_callback:
                try:
                    self.on_disconnect_callback()
                except Exception:
                    logger.debug("USBIP disconnect callback failed", exc_info=True)
            logger.info("USBIP connection closed.")

    def _get_device_desc(self):
        # 312 bytes USBIP device description block for OP_REP_DEVLIST / OP_REP_IMPORT
        # USBIP speed codes: 1=Low(1.5Mbps), 2=Full(12Mbps), 3=High(480Mbps)
        # CRITICAL: Must match our bulk endpoint wMaxPacketSize=512.
        #   - Full Speed bulk max = 64 bytes -> 512 is INVALID -> Windows marks device Unknown!
        #   - High Speed bulk max = 512 bytes -> VALID
        path = f"/sys/devices/virtual/usbip/{self.bus_id}".encode('ascii')
        busid_bytes = self.bus_id.encode('ascii')
        devnum = self.devnum
        return struct.pack(
            "!256s32sIIIHHHBBBBBB",
            path,
            busid_bytes,
            1,      # busnum
            devnum, # devnum
            3,      # speed = High Speed (480Mbps) -- was 2 (Full Speed) which is WRONG
            0x057e, # idVendor = Nintendo
            0x2069, # idProduct = Switch 2 Pro Controller
            0x0104, # bcdDevice = 1.04
            0x00,   # bDeviceClass (Defined at interface level)
            0x00,   # bDeviceSubClass
            0x00,   # bDeviceProtocol
            0x01,   # bConfigurationValue
            0x01,   # bNumConfigurations
            0x02    # bNumInterfaces (HID + WinUSB bulk)
        )

    def _send_devlist(self, sock):
        # Reply header: version, code (OP_REP_DEVLIST), status, device count (1)
        reply_header = struct.pack("!HHI I", USBIP_VERSION, OP_REP_DEVLIST, 0, 1)
        dev_desc = self._get_device_desc()
        
        # 2 Interfaces for the device
        iface0 = struct.pack("!BBBB", 0x03, 0x00, 0x00, 0x00) # Interface 0: HID
        iface1 = struct.pack("!BBBB", 0xFF, 0x00, 0x00, 0x00) # Interface 1: Vendor Specific (WinUSB)
        
        sock.sendall(reply_header + dev_desc + iface0 + iface1)

    def _send_import_reply(self, sock):
        reply_header = struct.pack("!HHI", USBIP_VERSION, OP_REP_IMPORT, 0)
        dev_desc = self._get_device_desc()
        sock.sendall(reply_header + dev_desc)

    def _data_phase_loop(self, sock):
        logger.info("Entered Data Phase loop")
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._reset_urb_tracking()

        while self.running:
            # 1. Read common header: EXACTLY 20 bytes
            # CRITICAL: TCP is a stream protocol; recv() may return fewer bytes than requested.
            # We must loop until we have exactly 20 bytes or the connection closes.
            try:
                # Native Rumble: answer any paced (deferred) EP1 IN reads that are
                # due, and return as soon as the host sends something else.
                if getattr(self, '_deferred_in', None):
                    self._service_deferred_in(sock)
                common_header = self._recvexact(sock, 20)
            except ConnectionError as e:
                logger.info(f"Data loop exit: {e}")
                break
            
            command, seqnum, devid, direction, ep = struct.unpack("!IIIII", common_header)
            logger.debug(f"CMD: {command:#010x}, seq={seqnum}, devid={devid:#010x}, dir={direction}, ep={ep}")
            
            if command == USBIP_CMD_SUBMIT:
                # Read SUBMIT specific payload: EXACTLY 28 bytes
                try:
                    submit_payload = self._recvexact(sock, 28)
                except ConnectionError as e:
                    logger.info(f"Data loop exit reading SUBMIT payload: {e}")
                    break
                
                transfer_flags, transfer_length, start_frame, num_packets, interval, setup = struct.unpack(
                    "!Iiiii 8s", submit_payload
                )
                
                # usbip-win2 CMD_SUBMIT payload layout is:
                #   OUT: transfer_buffer, then iso_packet_descriptor[]
                #   IN:  iso_packet_descriptor[] only
                # Reading descriptors before OUT data consumes PCM as descriptor bytes
                # and makes Windows clear the audio endpoint.
                out_data = b""
                if direction == 0 and transfer_length > 0: # OUT transfer (host -> device)
                    # Read transfer data with exact byte count guarantee
                    try:
                        out_data = self._recvexact(sock, transfer_length)
                    except ConnectionError as e:
                        logger.info(f"Data loop exit reading OUT data: {e}")
                        break

                iso_descriptors = b""
                if num_packets > 0:
                    try:
                        iso_descriptors = self._recvexact(sock, num_packets * 16)
                    except ConnectionError as e:
                        logger.info(f"Data loop exit reading ISO descriptors: {e}")
                        break
                
                # Handle the USB Request.  Time only the processing (not the blocking
                # recvs above, which idle-wait for the next packet) so a stall here — the
                # recv thread being frozen mid-handler, e.g. by a blocked console write —
                # is surfaced.  A stalled recv thread stops reading ISO OUT submits and the
                # audio endpoint halt-storms, so this is the direct diagnostic for it.
                _handle_t0 = time.perf_counter()
                try:
                    self._handle_submit(sock, seqnum, devid, direction, ep, transfer_length, setup, out_data, start_frame, num_packets, iso_descriptors)
                except Exception as e:
                    if is_socket_disconnect(e):
                        logger.info(f"Data loop exit while sending submit reply: {e}")
                        break
                    raise
                _handle_dt = time.perf_counter() - _handle_t0
                if _handle_dt > 0.025 and time.perf_counter() - getattr(self, '_last_recv_stall_log', 0) > 1.0:
                    self._last_recv_stall_log = time.perf_counter()
                    logger.warning("USBIP recv loop stalled %.0fms (ep=%d dir=%d)", _handle_dt * 1000.0, ep, direction)
                
            elif command == USBIP_CMD_UNLINK:
                # Read UNLINK specific payload: EXACTLY 28 bytes
                try:
                    unlink_payload = self._recvexact(sock, 28)
                except ConnectionError as e:
                    logger.info(f"Data loop exit reading UNLINK: {e}")
                    break
                
                seqnum_to_unlink = struct.unpack("!I", unlink_payload[:4])[0]
                logger.debug(f"Unlink requested for seqnum {seqnum_to_unlink}")

                # If the victim URB is still queued on a background thread, mark it so
                # its completion path suppresses the (now stale) RET_SUBMIT, and report
                # -ECONNRESET.  If it already completed, report 0.
                was_pending = (self._cancel_deferred_in(seqnum_to_unlink) or
                               self._mark_urb_unlinked(seqnum_to_unlink))
                unlink_status = -104 if was_pending else 0  # -ECONNRESET
                if hasattr(self, '_on_urb_unlink'):
                    try:
                        self._on_urb_unlink(seqnum_to_unlink, was_pending)
                    except Exception:
                        logger.debug("URB unlink hook failed", exc_info=True)

                # Prefer a subclass TX writer when available so RET_UNLINK is ordered
                # with deferred RET_SUBMIT/control replies on one serialized path.
                ret_header = struct.pack("!IIIII i 24s", USBIP_RET_UNLINK, seqnum, devid, direction, ep, unlink_status, b"\x00" * 24)
                if len(ret_header) != 48:
                    logger.error("Invalid RET_UNLINK header length: %d", len(ret_header))
                if hasattr(self, "_enqueue_tx"):
                    self._enqueue_tx(sock, ret_header, 0)
                else:
                    with self.send_lock:
                        sock.sendall(ret_header)
            else:
                logger.warning(f"Unknown USBIP Command: {command:#010x}")
                break

    def _handle_submit(self, sock, seqnum, devid, direction, ep, transfer_length, setup, out_data, start_frame=0, num_packets=0, iso_descriptors=b""):
        status = 0
        actual_length = 0
        reply_data = b""
        
        if ep == 0: # Control Endpoint
            reply_data = self._handle_control_request(setup, transfer_length, out_data)
            actual_length = len(reply_data)
            if direction == 0 and len(out_data) > 0:
                actual_length = len(out_data)
        elif ep == 1: # HID Interface Endpoint
            if direction == 1: # IN (Read input state)
                now = time.perf_counter()
                elapsed = now - getattr(self, 'last_ep_in_time', 0)
                deferred = getattr(self, '_deferred_in', None)
                if (deferred or elapsed < 0.004) and self._in_pacing_deferred():
                    # Native Rumble: keep the 4 ms IN pacing without sleeping on
                    # the recv thread, so a rumble OUT queued behind this read is
                    # completed at once (SDL3 holds its device lock for the whole
                    # blocking hid_write and skips input reads meanwhile).
                    if deferred is None:
                        deferred = self._deferred_in = []
                    deferred.append((seqnum, devid, ep))
                    return
                if elapsed < 0.004:
                    time.sleep(0.004 - elapsed)
                self.last_ep_in_time = time.perf_counter()

                reply_data = self._latest_input_report()
                reply_data = self._finalize_ep1_in(reply_data)
                self._record_ep1_in(reply_data)
                actual_length = len(reply_data)
            else: # OUT (Rumble output report)
                if len(out_data) > 0:
                    _cb_t0 = time.perf_counter()
                    if self.on_rumble_callback:
                        self.on_rumble_callback(out_data)
                    actual_length = len(out_data)
                    self._record_rumble_out_timing(_cb_t0, time.perf_counter())
        elif ep == 2: # Switch 2 vendor bulk interface
            if direction == 1: # IN
                try:
                    reply_data = self.bulk_response_queue.get_nowait()
                except queue.Empty:
                    reply_data = b""
                actual_length = len(reply_data)
            else: # OUT
                if len(out_data) > 0:
                    self._handle_bulk_command(out_data)
                    actual_length = len(out_data)
        else:
            logger.warning(f"Submit request to unknown endpoint: {ep}")
            status = -1
            
        ret_header = struct.pack(
            "!IIIII i IiiI 8s",
            USBIP_RET_SUBMIT, seqnum, devid, direction, ep, status, actual_length,
            start_frame, num_packets, 0, b"\x00" * 8
        )
        
        reply_iso_descriptors = b""
        if num_packets > 0 and len(iso_descriptors) == num_packets * 16:
            # Reconstruct iso_descriptors with actual_length = length for OUT transfers
            for i in range(num_packets):
                chunk = iso_descriptors[i*16:(i+1)*16]
                offset, length, act_len, pkt_status = struct.unpack("!IIII", chunk)
                if direction == 0 or direction == 1: # OUT or IN
                    act_len = length
                reply_iso_descriptors += struct.pack("!IIII", offset, length, act_len, pkt_status)
        
        with self.send_lock:
            payload = ret_header
            if num_packets > 0:
                payload += reply_iso_descriptors
            if direction == 1 and actual_length > 0:
                payload += reply_data
            sock.sendall(payload)

    def _in_urb_loop(self):
        """專門處理 IN URB 的背景執行緒，以智慧限速消除 Burst (防止 dt=0)，同時避免延遲堆疊"""
        last_send_time = time.perf_counter()
        while self.running:
            try:
                urb = self.pending_in_urbs.get()
                if urb is None:
                    break
                sock, seqnum, devid, direction, ep = urb
                if not self._claim_urb_completion(seqnum):
                    continue  # UNLINKed before we got to it

                now = time.perf_counter()
                elapsed = now - last_send_time
                if elapsed < 0.001:
                    time.sleep(0.001 - elapsed)
                
                self._process_deferred_in_urb(sock, seqnum, devid, direction, ep)
                last_send_time = time.perf_counter()
            except Exception as e:
                if self.running:
                    logger.debug(f"IN URB worker error: {e}")

    def _process_deferred_in_urb(self, sock, seqnum, devid, direction, ep):
        status = 0
        reply_data = b""
        
        if ep == 1:
            try:
                reply_data = self.subcmd_reply_queue.get_nowait()
            except queue.Empty:
                try:
                    reply_data = self.input_queue.get_nowait()
                except queue.Empty:
                    with self.lock:
                        reply_data = bytes(self.last_state)
        else:
            status = -1
            
        actual_length = len(reply_data)
        ret_header = struct.pack(
            "!IIIII i IIII 8s",
            USBIP_RET_SUBMIT, seqnum, devid, direction, ep, status, actual_length,
            0, 0, 0, b"\x00" * 8
        )
        
        try:
            with self.send_lock:
                sock.sendall(ret_header + reply_data)
        except Exception:
            pass


    def _handle_control_request(self, setup, transfer_length, out_data=b""):
        req_type, request, value, index, length = struct.unpack("<BBHHH", setup)
        logger.info(f"Control Request: req_type={req_type:#04x}, req={request:#04x}, value={value:#06x}, index={index:#06x}, len={length}, out_data_len={len(out_data)}")
        
        # Standard Device-to-Host Get Descriptor
        if req_type == 0x80 and request == 0x06:
            desc_type = value >> 8
            desc_idx = value & 0xff
            
            if desc_type == 0x01: # Device Descriptor
                desc = struct.pack(
                    "<BBHBBBBHHHBBBB",
                    18,     # bLength
                    1,      # bDescriptorType = Device
                    0x0200, # bcdUSB = USB 2.0
                    0x00,   # bDeviceClass = Defined at interface level
                    0x00,   # bDeviceSubClass
                    0x00,   # bDeviceProtocol
                    0x40,   # bMaxPacketSize0 = 64 bytes
                    0x057e, # idVendor = Nintendo
                    0x2069, # idProduct = Switch 2 Pro Controller
                    0x0104, # bcdDevice = 1.04
                    1,      # iManufacturer
                    2,      # iProduct
                    3,      # iSerialNumber
                    1       # bNumConfigurations
                )
                logger.info(f"  -> Device Descriptor ({len(desc)} bytes)")
                return desc[:length]
                
            elif desc_type == 0x02: # Configuration Descriptor (HID + Bulk)
                # Interface 0: HID (class 0x03, subclass 0x00, protocol 0x00)
                iface0 = struct.pack("<BBBBBBBBB",
                    9, 4,       # bLength, bDescriptorType=Interface
                    0,          # bInterfaceNumber
                    0,          # bAlternateSetting
                    2,          # bNumEndpoints
                    0x03,       # bInterfaceClass = HID
                    0x00,       # bInterfaceSubClass (0=no boot)
                    0x00,       # bInterfaceProtocol (0=none)
                    0           # iInterface
                )
                # HID class descriptor
                hid = struct.pack("<BBHBBBH",
                    9,      # bLength
                    0x21,   # bDescriptorType = HID
                    0x0111, # bcdHID = 1.11
                    0x00,   # bCountryCode
                    1,      # bNumDescriptors
                    0x22,   # bDescriptorType = Report
                    len(SWITCH_PRO_REPORT_DESCRIPTOR)      # wDescriptorLength (must match report_desc below)
                )
                # Endpoint Descriptor format: bLength(7) bDescType(5) bEndpointAddress bmAttributes wMaxPacketSize bInterval
                # Correct struct: <BBBBHB = 1+1+1+1+2+1 = 7 bytes total
                ep1_in  = struct.pack("<BBBBHB", 7, 5, 0x81, 0x03, 64, 8)  # Interrupt IN
                ep1_out = struct.pack("<BBBBHB", 7, 5, 0x01, 0x03, 64, 8)  # Interrupt OUT
                
                # Interface 1: Vendor Specific Bulk (WinUSB)
                iface1 = struct.pack("<BBBBBBBBB",
                    9, 4,       # bLength, bDescriptorType=Interface
                    1,          # bInterfaceNumber
                    0,          # bAlternateSetting
                    2,          # bNumEndpoints
                    0xFF,       # bInterfaceClass = Vendor Specific
                    0x00,       # bInterfaceSubClass
                    0x00,       # bInterfaceProtocol
                    0           # iInterface
                )
                ep2_in  = struct.pack("<BBBBHB", 7, 5, 0x82, 0x02, 512, 0)  # Bulk IN
                ep2_out = struct.pack("<BBBBHB", 7, 5, 0x02, 0x02, 512, 0)  # Bulk OUT
                
                interfaces = iface0 + hid + ep1_in + ep1_out + iface1 + ep2_in + ep2_out
                total_len = 9 + len(interfaces)
                # Configuration descriptor
                cfg = struct.pack("<BBHBBBBB",
                    9,          # bLength
                    2,          # bDescriptorType = Configuration
                    total_len,  # wTotalLength (dynamic)
                    2,          # bNumInterfaces
                    1,          # bConfigurationValue
                    0,          # iConfiguration
                    0xC0,       # bmAttributes = Self-powered
                    250         # bMaxPower = 500mA
                )
                desc = cfg + interfaces
                logger.info(f"  -> Config Descriptor ({len(desc)} bytes, requested {length})")
                return desc[:length]
                
            elif desc_type == 0x03: # String Descriptor
                if desc_idx == 0: # Supported Languages
                    desc = struct.pack("<BBH", 4, 3, 0x0409) # English (US)
                elif desc_idx == 1: # iManufacturer
                    s = "Nintendo Co., Ltd.".encode("utf-16le")
                    desc = struct.pack("<BB", 2 + len(s), 3) + s
                elif desc_idx == 2: # iProduct
                    s = "Nintendo Switch Pro Controller".encode("utf-16le")
                    desc = struct.pack("<BB", 2 + len(s), 3) + s
                elif desc_idx == 3: # iSerialNumber
                    # Use a unique serial distinct from the physical controller (HA2F83JF)
                    # to prevent Windows PnP from confusing the two devices.
                    serial_str = f"SWITCH2EMU_{self.bus_id}"
                    s = serial_str.encode("utf-16le")
                    desc = struct.pack("<BB", 2 + len(s), 3) + s
                elif desc_idx == 0xEE: # MSFT100 OS String Descriptor
                    # Must be exactly 18 bytes
                    s = "MSFT100".encode("utf-16le") # 14 bytes
                    desc = struct.pack("<BB", 18, 3) + s + bytes([0xcd, 0x00]) # bVendorCode=0xcd, bPad=0
                    logger.info("  -> MSFT100 OS String Descriptor")
                else:
                    logger.debug(f"  -> Unknown string index {desc_idx:#x}")
                    desc = b""
                return desc[:length]
            
            elif desc_type == 0x22: # HID Report Descriptor (from Interface descriptor request context)
                # Vendor-defined: report 0x05 = 64-byte input, report 0x02 = 64-byte output
                report_desc = SWITCH_PRO_REPORT_DESCRIPTOR
                logger.info(f"  -> HID Report Descriptor ({len(report_desc)} bytes)")
                return report_desc[:length]
        
        # Interface-specific Get Descriptor (for HID report descriptor)
        if req_type == 0x81 and request == 0x06:
            desc_type = value >> 8
            if desc_type == 0x22: # HID Report Descriptor
                report_desc = SWITCH_PRO_REPORT_DESCRIPTOR
                logger.info(f"  -> Interface HID Report Descriptor ({len(report_desc)} bytes)")
                return report_desc[:length]
        
        # Vendor-specific MS OS Descriptors (device-to-host)
        if (req_type & 0x40) == 0x40 and request == 0xcd:
            if index == 0x0004: # Extended Compat ID Descriptor -> WINUSB for Interface 1
                # Header: dwLength(4) + bcdVersion(2) + wIndex(2) + bCount(1) + reserved(7) = 16 bytes
                # Section: bFirstInterfaceNumber(1) + reserved(1) + CompatibleID(8) + SubCompatibleID(8) + reserved(6) = 24 bytes
                # Total = 40 bytes
                header = struct.pack("<IHHB7s", 40, 0x0100, 4, 1, b"\x00" * 7)
                # Interface 1 gets WINUSB, Interface 0 (HID) gets no override
                section = struct.pack("<BB8s8s6s", 1, 1, b"WINUSB\x00\x00", b"\x00" * 8, b"\x00" * 6)
                result = (header + section)[:length]
                logger.info(f"  -> MS OS ExtCompatID Descriptor ({len(result)} bytes)")
                return result
                
            elif index == 0x0005: # Extended Properties Descriptor -> DeviceInterfaceGUID
                prop_name = "DeviceInterfaceGUID".encode("utf-16le") + b"\x00\x00"
                prop_data = "{6F13725E-EF0E-4FD3-AE5F-B2DE989EC825}".encode("utf-16le") + b"\x00\x00"
                prop_size = 4 + 4 + 2 + len(prop_name) + 4 + len(prop_data)
                total_size = 10 + prop_size
                header = struct.pack("<IHHH", total_size, 0x0100, 5, 1)
                prop = struct.pack("<IIH", prop_size, 1, len(prop_name)) + prop_name + struct.pack("<I", len(prop_data)) + prop_data
                result = (header + prop)[:length]
                logger.info(f"  -> MS OS ExtProperties Descriptor ({len(result)} bytes)")
                return result

        # GET_STATUS (request=0x00): return 2 bytes - bit0=self-powered, bit1=remote-wakeup
        if request == 0x00 and req_type in (0x80, 0x81, 0x82):
            # Device status: self-powered=1, remote-wakeup=0
            status_bytes = struct.pack("<H", 0x0001)
            logger.info(f"  -> GET_STATUS ({length} bytes requested) -> {status_bytes.hex()}")
            return status_bytes[:length]

        # Class requests (handled but no data returned)
        if req_type in (0x00, 0x01, 0x21) and request in (0x09, 0x0a, 0x0b):
            req_names = {0x09: "SetReport" if req_type == 0x21 else "SetConfiguration", 0x0a: "SetIdle", 0x0b: "SetInterface"}
            logger.info(f"  -> {req_names.get(request, f'ClassReq {request:#x}')} (no data)")
            if req_type == 0x21 and request == 0x09: # SET_REPORT
                report_id = value & 0xff
                if (report_id == 0x10 or report_id == 0x01) and len(out_data) > 0:
                    if self.on_rumble_callback:
                        self.on_rumble_callback(out_data)
            return b""

        logger.warning(f"  -> UNHANDLED: req_type={req_type:#04x}, req={request:#04x}, value={value:#06x}, index={index:#06x}, len={length}")
        return b""

    def _handle_bulk_command(self, cmd):
        c0 = cmd[0]
        arg1Hi = cmd[3] if len(cmd) > 3 else 0
        
        # Log all bulk commands to help diagnose gyro / init issues
        logger.info(f"Bulk CMD: {cmd[:min(len(cmd),16)].hex()} c0={c0:#04x} arg1Hi={arg1Hi:#04x}")
        
        reply = None
        
        if len(cmd) >= 16 and c0 == 0x02: # Flash Read Command
            reply = self._build_flash_read_reply(cmd)
        elif c0 == 0x03 and arg1Hi == 0x0d:
            reply = self._build_ack(cmd, 12)
            reply[8] = 0x01
        elif c0 == 0x15 and arg1Hi == 0x01: # MAC Address Query
            reply = self._build_ack(cmd, 17)
            reply[8] = 0x01
            reply[9] = 0x04
            reply[10] = 0x01
            reply[11:17] = self.mac_bytes
        elif c0 == 0x15 and (arg1Hi == 0x02 or arg1Hi == 0x03):
            reply = self._build_ack(cmd, 25 if arg1Hi == 0x02 else 9)
            reply[8] = 0x01
        elif c0 == 0x11:
            reply = self._build_ack(cmd, 37)
            reply[8] = 0x01
            reply[9:37] = bytes.fromhex("20 03 00 00 0a e8 1c 3b 79 7d 8b 3a 0a e8 9c 42 58 a0 0b 42 0a e8 9c 41 58 a0 0b 41")
        elif c0 == 0x01 and arg1Hi == 0x0c:
            reply = self._build_ack(cmd, 12)
            reply[8:12] = bytes.fromhex("61 12 50 10")
        elif c0 == 0x03 and arg1Hi == 0x01:
            reply = self._build_ack(cmd, 16)
            reply[10] = 0x40
            reply[11] = 0xf0
            reply[14] = 0x60
        else:
            reply = self._build_ack(cmd, 8)
            
        if reply:
            logger.info(f"Bulk REPLY: {bytes(reply).hex()}")
            self.bulk_response_queue.put(bytes(reply))


    def _build_ack(self, cmd, length):
        reply = bytearray(length)
        reply[0] = cmd[0]
        reply[1] = 0x01
        if length > 2 and len(cmd) > 2: reply[2] = cmd[2]
        if length > 3 and len(cmd) > 3: reply[3] = cmd[3]
        if length > 4 and len(cmd) > 4: reply[4] = cmd[4]
        if length > 5: reply[5] = 0xf8
        return reply

    def _build_flash_read_reply(self, cmd):
        # Decode read address
        address = cmd[12] | (cmd[13] << 8) | (cmd[14] << 16) | (cmd[15] << 24)
        
        data_len = 0x40
        if address == 0x13040:
            data_len = 0x10
        elif address == 0x13100:
            data_len = 0x18
        elif address == 0x13060:
            data_len = 0x20
            
        reply = bytearray(16 + data_len)
        data = bytearray(data_len)
        
        if address == 0x13000: # Serial number
            serial_str = f"HA2F83J{self.devnum}"
            serial = serial_str.encode("ascii")
            data[2:2+len(serial)] = serial
        elif address in [0x13080, 0x130c0]: # Stick calibration
            data[:] = [0xff] * data_len
            # Neutral 2048, Max 2048, Min 2048 calibration
            calib = bytes.fromhex("00 08 80 00 08 80 00 08 80") # packed pairs
            data[0x28:0x28+len(calib)] = calib
        elif address in [0x1fc040, 0x1fc080, 0x13060]:
            data[:] = [0xff] * data_len
        elif address == 0x13040:
            # Factory IMU calibration.  SDL3 subtracts the gyro bias floats at
            # +4/+8/+12 (rad/s) from every sample.  The gyro we forward is already
            # bias-corrected by the app, so report a zero bias; keep the first
            # float (26.494...) as the real block has it.
            data[:] = bytes.fromhex("16 f4 d3 41 00 00 00 00 00 00 00 00 00 00 00 00")
        elif address == 0x13100:
            data[:] = bytes.fromhex("00 00 00 00 00 00 00 00 00 00 00 00 2d 10 a7 3d e7 49 35 3c a4 2d 20 41")
            
        reply[0] = 0x02
        reply[1] = 0x01
        reply[2] = cmd[2]
        reply[3] = cmd[3]
        reply[5] = 0xf8
        reply[8] = data_len
        reply[12:16] = cmd[12:16] # copy address
        reply[16:] = data
        return reply


JOYCON_REPORT_DESC = bytes.fromhex(
    "05010905a1010601ff8521092175089531810285300930750895318102853109"
    "317508966901810285320932750896690181028533093375089669018102853f"
    "0509190129101500250175019510810205010939150025077504950181420509"
    "7504950181010501093009310933093416000027ffff00007510950481020601"
    "ff85010901750895319102851009107508953191028511091175089531910285"
    "120912750895319102858009807508953f9102858109817508953f8102858209827508953f9102c0"
)


SWITCH1_PRO_REPORT_DESCRIPTOR = bytes.fromhex(
    "050115000904a1018530050105091901290a150025017501950a550065008102"
    "0509190b290e150025017501950481027501950281030b01000100a1000b3000"
    "01000b310001000b320001000b35000100150027ffff0000751095048102c00b"
    "39000100150025073500463b0165147504950181020509190f29121500250175"
    "01950481027508953481030600ff852109017508953f8103858109027508953f"
    "8103850109037508953f9183851009047508953f9183858009057508953f9183"
    "858209067508953f9183c0"
)


# Eden/yuzu's direct Joy-Con/Pro driver integrates every 0x30 report as exactly 15 ms
# (Joycons::OnMotionUpdate hard-codes delta_timestamp = 15000 us).  It is the only host
# we know of that sends subcommand 0x41 (SetIMUSensitivity); SDL never does.
EDEN_DIRECT_SUBCMD = 0x41
EDEN_ASSUMED_REPORT_DT = 0.015
EDEN_MAX_REPORT_DT = 0.1
SWITCH1_IMU_FRAME_OFFSETS = (13, 25, 37)
# Rescaling keeps the integrated angle right but shows games dt/15 ms of the real angular
# rate (1/3 at 5 ms).  Links clearly faster than 15 ms therefore get one report per 15 ms
# of motion, unscaled; 15 ms links keep the rescale.  Two limits, so it does not flip.
EDEN_PACE_BELOW_DT = 0.012
EDEN_RESCALE_ABOVE_DT = 0.0135
EDEN_PACE_DT_SMOOTHING = 0.1


class PacedReport(bytes):
    """A 0x30 report that already holds exactly 15 ms of motion: never rescale it."""


def scale_switch1_gyro(report, factor):
    """Scale the three gyro triples of a 0x30 report in place (accel untouched)."""
    for off in SWITCH1_IMU_FRAME_OFFSETS:
        g = off + 6
        if len(report) < g + 6:
            break
        vals = struct.unpack_from('<3h', report, g)
        struct.pack_into('<3h', report, g,
                         *(max(-32768, min(32767, int(round(v * factor)))) for v in vals))
    return report


class USBIPJoyConServer(USBIPServer):
    def __init__(self, device_type="L", host="127.0.0.1", port=3240, on_rumble_callback=None, bus_id="1-1", mac_address=None):
        super().__init__(host=host, port=port, on_rumble_callback=on_rumble_callback, bus_id=bus_id, mac_address=mac_address)
        self.device_type = device_type
        self.product_id = 0x2006 if device_type == "L" else 0x2007
        self._timer = 0
        self._device_info_queried = False
        self._vibration_enabled = False
        self._imu_enabled = False
        # Eden direct-driver motion compensation (Pro only), see scale_switch1_gyro.
        self._eden_direct = False
        self._last_motion_report_t = None
        self._eden_watch = None
        self._pace_lock = threading.Lock()
        self._held_paced = False
        self._reset_pacing()
        
        # Subcommand reply queue
        self.subcmd_reply_queue = queue.Queue(maxsize=4)
        
        # Default standard 50-byte input report (0x30)
        self.last_state = bytearray(50)
        self.last_state[0] = 0x30
        self.last_state[2] = 0x9E if device_type == "L" else 0x8E
        # Neutral sticks: left=2048 (0x800), right=2048 (0x800)
        # Left stick (bytes 6-8):
        self.last_state[6] = 0x00
        self.last_state[7] = 0x08
        self.last_state[8] = 0x80
        # Right stick (bytes 9-11):
        self.last_state[9] = 0x00
        self.last_state[10] = 0x08
        self.last_state[11] = 0x80

    def start(self):
        super().start()
        
    def update_state(self, state_bytes):
        """JoyCon override: 不遞增 seq_num（由 EP1 IN 真正送出時遞增）

        Gyro consume-once (Joy-Con L/R only): the host re-serves the held last_state on
        every IN poll and integrates its gyro each time → angle overshoot.  So put the
        FULL report (with gyro) in input_queue, which the host drains exactly ONCE, but
        store a GYRO-ZEROED copy in last_state, so held re-polls integrate zero gyro.
        Accel and buttons are kept in the held copy (accel is a direct reading; zeroing
        only the gyro).  Combined with the build-side 66.7 Hz gyro rate-limit, the host
        integrates exactly the native gyro rate regardless of poll rate.  Pro is unchanged.
        """
        paced = isinstance(state_bytes, PacedReport)
        full = state_bytes if paced else bytes(state_bytes)
        held = full
        with self.lock:
            self.last_state = bytearray(held)
            self._held_paced = paced
        try:
            if self.input_queue.full():
                self.input_queue.get_nowait()
            self.input_queue.put_nowait(full)
        except Exception:
            pass

    def _stamp_timer_byte(self, report):
        """Set the 0x30 report timer byte (report[1]).

        Joy-Con (L/R) under the timer experiment: stamp REAL elapsed time (+1 per 5 ms),
        so held re-polls within a 5 ms tick carry the same value (host dt=0 → no
        re-integration) and fresh reports advance by real time (host dt = real elapsed).
        Otherwise: the original per-send incrementing counter.
        """
        report[1] = self.seq_num & 0xff
        self.seq_num += 3

    def _reset_urb_tracking(self):
        super()._reset_urb_tracking()
        self._stop_eden_direct(None)
        self._last_motion_report_t = None

    def _start_eden_direct(self):
        """0x41 from the Eden direct driver: compensate, and watch the process that sent
        it (hid_handle_owner) so the compensation ends when Eden closes."""
        first = not self._eden_direct
        self._eden_direct = True
        if self.device_type != "Pro" or not first:
            return
        self._reset_pacing()
        logger.info("Pro: SetIMUSensitivity (0x41) received (Eden/yuzu-style direct driver), "
                    "gyro rescaled to its fixed 15 ms per report")
        try:
            import hid_handle_owner
            watch = hid_handle_owner.OwnerWatch(
                vid=0x057E, pid=self.product_id, serial=f"PRO_{self.bus_id}",
                on_gone=self._on_eden_owner_gone)
            self._eden_watch = watch
            watch.start()
        except Exception:
            logger.debug("Eden owner watch unavailable", exc_info=True)

    def _stop_eden_direct(self, reason):
        watch, self._eden_watch = self._eden_watch, None
        if watch is not None:
            watch.stop()
        if self._eden_direct and reason:
            logger.info("Pro: %s -> 15 ms motion compensation off", reason)
        self._eden_direct = False
        self._reset_pacing()

    def _on_eden_owner_gone(self, reason, watch):
        if watch is self._eden_watch:
            self._stop_eden_direct(reason)

    def _reset_pacing(self):
        with self._pace_lock:
            self._pace_last_t = None
            self._pace_dt = EDEN_ASSUMED_REPORT_DT
            self._pacing = False
            self._pace_time = 0.0
            self._pace_gyro = [0.0, 0.0, 0.0]
            self._pace_buttons = [0, 0, 0]

    def pace_direct_report(self, state):
        """Pro + Eden direct driver on a fast link: one report per 15 ms of motion.

        Returns the report to send, or None while motion is still being collected.
        Without the direct driver the report comes back untouched.
        """
        if self.device_type != "Pro" or not self._eden_direct:
            return state
        now = time.perf_counter()
        with self._pace_lock:
            last, self._pace_last_t = self._pace_last_t, now
            dt = None if last is None else now - last
            if dt is None or not 0.0 <= dt <= EDEN_MAX_REPORT_DT:
                # First report or a gap: measure the interval again, rescale meanwhile.
                self._pacing = False
                self._pace_dt = EDEN_ASSUMED_REPORT_DT
            else:
                self._pace_dt += EDEN_PACE_DT_SMOOTHING * (dt - self._pace_dt)
                limit = EDEN_RESCALE_ABOVE_DT if self._pacing else EDEN_PACE_BELOW_DT
                self._pacing = self._pace_dt < limit

            # A button pressed in a held-back report stays pressed in the next one sent.
            held_buttons = self._pace_buttons
            buttons = [held_buttons[i] | state[3 + i] for i in range(3)]
            if not self._pacing:
                self._pace_time = 0.0
                self._pace_gyro = [0.0, 0.0, 0.0]
                self._pace_buttons = [0, 0, 0]
                if any(held_buttons):
                    state = bytearray(state)
                    state[3:6] = bytes(buttons)
                return state

            newest = struct.unpack_from('<3h', state, SWITCH1_IMU_FRAME_OFFSETS[-1] + 6)
            self._pace_time += dt
            for i in range(3):
                self._pace_gyro[i] += newest[i] * dt
            if self._pace_time < EDEN_ASSUMED_REPORT_DT - 1e-6:
                self._pace_buttons = buttons
                return None
            # Mean rate over the collected time; what exceeds 15 ms stays for the next one.
            rate = [g / self._pace_time for g in self._pace_gyro]
            self._pace_time = max(0.0, self._pace_time - EDEN_ASSUMED_REPORT_DT)
            self._pace_gyro = [r * self._pace_time for r in rate]
            self._pace_buttons = [0, 0, 0]
        out = bytearray(state)
        out[3:6] = bytes(buttons)
        gyro = [max(-32768, min(32767, int(round(r)))) for r in rate]
        for off in SWITCH1_IMU_FRAME_OFFSETS:
            struct.pack_into('<3h', out, off + 6, *gyro)
        return PacedReport(out)

    def _apply_eden_motion_timing(self, reply_data, paced=False):
        """Pro + Eden direct driver: rescale gyro so that Eden's fixed 15 ms per report
        integrates the real elapsed time.  Buttons, sticks, accel and report rate are
        unchanged, and nothing happens for SDL (which never sends 0x41)."""
        if self.device_type != "Pro" or not reply_data or reply_data[0] != 0x30:
            return reply_data
        now = time.perf_counter()
        last = self._last_motion_report_t
        self._last_motion_report_t = now
        if not self._eden_direct or paced:
            return reply_data
        dt = EDEN_ASSUMED_REPORT_DT if last is None else min(max(now - last, 0.0), EDEN_MAX_REPORT_DT)
        return bytes(scale_switch1_gyro(bytearray(reply_data), dt / EDEN_ASSUMED_REPORT_DT))

    def _get_device_desc(self):
        path = f"/sys/devices/virtual/usbip/{self.bus_id}".encode('ascii')
        busid_bytes = self.bus_id.encode('ascii')
        devnum = self.devnum
        return struct.pack(
            "!256s32sIIIHHHBBBBBB",
            path,
            busid_bytes,
            1,      # busnum
            devnum, # devnum
            3,      # speed = High Speed (480Mbps) -- bulk EP2 requires High Speed
            0x057e, # idVendor = Nintendo
            self.product_id, # idProduct
            0x0200, # bcdDevice = 2.00
            0x00,   # bDeviceClass
            0x00,   # bDeviceSubClass
            0x00,   # bDeviceProtocol
            0x01,   # bConfigurationValue
            0x01,   # bNumConfigurations
            0x02    # bNumInterfaces (HID + WinUSB bulk)
        )

    def _send_devlist(self, sock):
        reply_header = struct.pack("!HHI I", USBIP_VERSION, OP_REP_DEVLIST, 0, 1)
        dev_desc = self._get_device_desc()
        
        # 2 Interfaces
        iface0 = struct.pack("!BBBB", 0x03, 0x00, 0x00, 0x00) # Interface 0: HID
        iface1 = struct.pack("!BBBB", 0xFF, 0x00, 0x00, 0x00) # Interface 1: Vendor Specific (WinUSB)
        
        sock.sendall(reply_header + dev_desc + iface0 + iface1)

    def _handle_submit(self, sock, seqnum, devid, direction, ep, transfer_length, setup, out_data, start_frame=0, num_packets=0, iso_descriptors=b""):
        status = 0
        actual_length = 0
        reply_data = b""
        
        if ep == 0: # Control
            reply_data = self._handle_control_request(setup, transfer_length, out_data)
            actual_length = len(reply_data)
        elif ep == 1: # HID
            if direction == 1: # IN
                # Defer IN URB to background thread to avoid blocking Socket recv
                self._mark_urb_pending(seqnum)
                self.pending_in_urbs.put((sock, seqnum, devid, direction, ep))
                return
            else: # OUT
                if len(out_data) > 0:
                    self._handle_output_report(out_data)
                    actual_length = len(out_data)
                
                # Immediate ACK for OUT without data payload
                ret_header = struct.pack(
                    "!IIIII i IIII 8s",
                    USBIP_RET_SUBMIT, seqnum, devid, direction, ep, status, actual_length,
                    0, 0, 0, b"\x00" * 8
                )
                with self.send_lock:
                    sock.sendall(ret_header)
                return
        elif ep == 2: # WinUSB Bulk Interface
            if direction == 1: # IN
                try:
                    reply_data = self.bulk_response_queue.get_nowait()
                except queue.Empty:
                    reply_data = b""
                actual_length = len(reply_data)
            else: # OUT
                if len(out_data) > 0:
                    self._handle_bulk_command(out_data)
                    actual_length = len(out_data)
        else:
            status = -1
            
        ret_header = struct.pack(
            "!IIIII i IiiI 8s",
            USBIP_RET_SUBMIT, seqnum, devid, direction, ep, status, actual_length,
            start_frame, num_packets, 0, b"\x00" * 8
        )
        
        reply_iso_descriptors = b""
        if num_packets > 0 and len(iso_descriptors) == num_packets * 16:
            for i in range(num_packets):
                chunk = iso_descriptors[i*16:(i+1)*16]
                offset, length, act_len, pkt_status = struct.unpack("!IIII", chunk)
                if direction == 0: # OUT
                    act_len = length
                reply_iso_descriptors += struct.pack("!IIII", offset, length, act_len, pkt_status)
        
        with self.send_lock:
            payload = ret_header
            if num_packets > 0:
                payload += reply_iso_descriptors
            if direction == 1 and actual_length > 0:
                payload += reply_data
            sock.sendall(payload)

    def _process_deferred_in_urb(self, sock, seqnum, devid, direction, ep):
        status = 0
        reply_data = b""
        
        if ep == 1:
            try:
                reply_data = self.subcmd_reply_queue.get_nowait()
            except queue.Empty:
                paced = False
                try:
                    # Wait for actual new input. USBIP handles pending IN URBs naturally.
                    # This enforces the exact 15ms emission rate from virtual_controller.
                    reply_data_bytes = self.input_queue.get(timeout=0.1)
                    paced = isinstance(reply_data_bytes, PacedReport)
                    reply_data = bytearray(reply_data_bytes)
                    if len(reply_data) > 0 and reply_data[0] == 0x30:
                        self._stamp_timer_byte(reply_data)
                    reply_data = bytes(reply_data)
                except queue.Empty:
                    with self.lock:
                        if self.last_state[0] == 0x30:
                            self._stamp_timer_byte(self.last_state)
                        reply_data = bytes(self.last_state)
                        paced = self._held_paced
                reply_data = self._apply_eden_motion_timing(reply_data, paced)
        else:
            status = -1
            
        actual_length = len(reply_data)
        ret_header = struct.pack(
            "!IIIII i IIII 8s",
            USBIP_RET_SUBMIT, seqnum, devid, direction, ep, status, actual_length,
            0, 0, 0, b"\x00" * 8
        )
        
        try:
            with self.send_lock:
                sock.sendall(ret_header + reply_data)
        except Exception:
            pass

    def _handle_control_request(self, setup, transfer_length, out_data=b""):
        req_type, request, value, index, length = struct.unpack("<BBHHH", setup)
        logger.info(f"Joy-Con Control Request: req_type={req_type:#04x}, req={request:#04x}, value={value:#06x}, index={index:#06x}, len={length}")
        
        # Standard Device-to-Host Get Descriptor
        if req_type == 0x80 and request == 0x06:
            desc_type = value >> 8
            desc_idx = value & 0xff
            
            if desc_type == 0x01: # Device Descriptor
                desc = struct.pack(
                    "<BBHBBBBHHHBBBB",
                    18,     # bLength
                    1,      # bDescriptorType = Device
                    0x0200, # bcdUSB = USB 2.0
                    0x00,   # bDeviceClass
                    0x00,   # bDeviceSubClass
                    0x00,   # bDeviceProtocol
                    0x40,   # bMaxPacketSize0 = 64 bytes
                    0x057e, # idVendor = Nintendo
                    self.product_id, # idProduct
                    0x0200, # bcdDevice = 2.00
                    1,      # iManufacturer
                    2,      # iProduct
                    3,      # iSerialNumber
                    1       # bNumConfigurations
                )
                return desc[:length]
                
            elif desc_type == 0x02: # Config Descriptor (HID + WinUSB Bulk)
                iface0 = struct.pack("<BBBBBBBBB",
                    9, 4,       # bLength, bDescriptorType=Interface
                    0,          # bInterfaceNumber
                    0,          # bAlternateSetting
                    2,          # bNumEndpoints
                    0x03,       # bInterfaceClass = HID
                    0x00,       # bInterfaceSubClass (0=no boot)
                    0x00,       # bInterfaceProtocol (0=none)
                    0           # iInterface
                )
                hid = struct.pack("<BBHBBBH",
                    9,      # bLength
                    0x21,   # bDescriptorType = HID
                    0x0111, # bcdHID = 1.11
                    0x00,   # bCountryCode
                    1,      # bNumDescriptors
                    0x22,   # bDescriptorType = Report
                    len(JOYCON_REPORT_DESC) # wDescriptorLength
                )
                ep1_in  = struct.pack("<BBBBHB", 7, 5, 0x81, 0x03, 64, 4)  # Interrupt IN (1ms polling)
                ep1_out = struct.pack("<BBBBHB", 7, 5, 0x01, 0x03, 64, 4)  # Interrupt OUT (1ms polling)
                
                # Interface 1: Vendor Specific (WinUSB Bulk)
                iface1 = struct.pack("<BBBBBBBBB",
                    9, 4,       # bLength, bDescriptorType=Interface
                    1,          # bInterfaceNumber
                    0,          # bAlternateSetting
                    2,          # bNumEndpoints
                    0xFF,       # bInterfaceClass = Vendor Specific
                    0x00,       # bInterfaceSubClass
                    0x00,       # bInterfaceProtocol
                    0           # iInterface
                )
                ep2_in  = struct.pack("<BBBBHB", 7, 5, 0x82, 0x02, 512, 0)  # Bulk IN
                ep2_out = struct.pack("<BBBBHB", 7, 5, 0x02, 0x02, 512, 0)  # Bulk OUT
                
                interfaces = iface0 + hid + ep1_in + ep1_out + iface1 + ep2_in + ep2_out
                total_len = 9 + len(interfaces)
                
                cfg = struct.pack("<BBHBBBBB",
                    9,          # bLength
                    2,          # bDescriptorType = Configuration
                    total_len,  # wTotalLength
                    2,          # bNumInterfaces (HID + WinUSB)
                    1,          # bConfigurationValue
                    0,          # iConfiguration
                    0xA0,       # bmAttributes
                    250         # bMaxPower
                )
                desc = cfg + interfaces
                return desc[:length]
                
            elif desc_type == 0x03: # String Descriptor
                if desc_idx == 0: # Supported Languages
                    desc = struct.pack("<BBH", 4, 3, 0x0409)
                elif desc_idx == 1: # iManufacturer
                    s = "Nintendo Co., Ltd.".encode("utf-16le")
                    desc = struct.pack("<BB", 2 + len(s), 3) + s
                elif desc_idx == 2: # iProduct
                    if self.device_type == "Pro":
                        name = "Nintendo Switch Pro Controller"
                    else:
                        name = "Joy-Con (L)" if self.device_type == "L" else "Joy-Con (R)"
                    s = name.encode("utf-16le")
                    desc = struct.pack("<BB", 2 + len(s), 3) + s
                elif desc_idx == 3: # iSerialNumber
                    serial_str = f"PRO_{self.bus_id}" if self.device_type == "Pro" else f"JOYCON_{self.device_type}_{self.bus_id}"
                    s = serial_str.encode("utf-16le")
                    desc = struct.pack("<BB", 2 + len(s), 3) + s
                elif desc_idx == 0xEE: # MSFT100 OS String Descriptor (enables MS OS Descriptors)
                    # Must be exactly 18 bytes
                    s = "MSFT100".encode("utf-16le")  # 14 bytes
                    desc = struct.pack("<BB", 18, 3) + s + bytes([0xcd, 0x00])  # bVendorCode=0xcd, bPad=0
                    logger.info("  -> Joy-Con MSFT100 OS String Descriptor")
                else:
                    desc = b""
                return desc[:length]
            
            elif desc_type == 0x22: # HID Report Descriptor
                if self.device_type == "Pro":
                    return SWITCH1_PRO_REPORT_DESCRIPTOR[:length]
                else:
                    return JOYCON_REPORT_DESC[:length]
        
        if req_type == 0x81 and request == 0x06:
            desc_type = value >> 8
            if desc_type == 0x22: # HID Report Descriptor
                return JOYCON_REPORT_DESC[:length]
                
        if request == 0x00 and req_type in (0x80, 0x81, 0x82):
            return struct.pack("<H", 0x0001)[:length]
            
        if req_type == 0x21 and request == 0x09:
            # HID SET_REPORT (class, host-to-device) — route payload through output report handler.
            # Steam sends 0x80 handshake commands (and subcommands) this way.
            if len(out_data) > 0:
                logger.info(f"Joy-Con SET_REPORT via EP0: {out_data[:8].hex()}")
                self._handle_output_report(out_data)
            return b""
        if req_type in (0x00, 0x01, 0x21) and request in (0x0a, 0x0b):
            return b""

        # Vendor-specific MS OS Descriptors (device-to-host) — enables WinUSB for Interface 1
        if (req_type & 0x40) == 0x40 and request == 0xcd:
            if index == 0x0004: # Extended Compat ID Descriptor -> WINUSB for Interface 1
                header  = struct.pack("<IHHB7s", 40, 0x0100, 4, 1, b"\x00" * 7)
                section = struct.pack("<BB8s8s6s", 1, 1, b"WINUSB\x00\x00", b"\x00" * 8, b"\x00" * 6)
                result  = (header + section)[:length]
                logger.info(f"  -> Joy-Con MS OS ExtCompatID Descriptor ({len(result)} bytes)")
                return result
            elif index == 0x0005: # Extended Properties Descriptor -> DeviceInterfaceGUID
                prop_name = "DeviceInterfaceGUID".encode("utf-16le") + b"\x00\x00"
                prop_data = "{6F13725E-EF0E-4FD3-AE5F-B2DE989EC825}".encode("utf-16le") + b"\x00\x00"
                prop_size  = 4 + 4 + 2 + len(prop_name) + 4 + len(prop_data)
                total_size = 10 + prop_size
                header = struct.pack("<IHHH", total_size, 0x0100, 5, 1)
                prop   = struct.pack("<IIH", prop_size, 1, len(prop_name)) + prop_name + struct.pack("<I", len(prop_data)) + prop_data
                result = (header + prop)[:length]
                logger.info(f"  -> Joy-Con MS OS ExtProperties Descriptor ({len(result)} bytes)")
                return result

        logger.warning(f"Joy-Con Control Request UNHANDLED: req_type={req_type:#04x}, req={request:#04x}")
        return b""

    def _handle_bulk_command(self, cmd):
        """Override: simple ACK for all WinUSB Bulk OUT commands on Interface 1.
        Joy-Con does not use the Switch2 Bulk protocol — return a generic ACK.
        """
        logger.info(f"Joy-Con Bulk CMD: {cmd[:min(len(cmd), 16)].hex()}")
        reply = bytearray(8)
        if len(cmd) > 0: reply[0] = cmd[0]
        reply[1] = 0x01
        if len(cmd) > 2: reply[2] = cmd[2]
        if len(cmd) > 3: reply[3] = cmd[3]
        if len(cmd) > 4: reply[4] = cmd[4]
        reply[5] = 0xf8
        self.bulk_response_queue.put(bytes(reply))

    def _build_subcommand_reply(self, subcmd, ack=0x80, reply_data=None):
        r = bytearray(50)
        r[0] = 0x21
        self._timer = (self._timer + 1) & 0xFF
        r[1] = self._timer
        r[2] = 0x9E if self.device_type == "L" else 0x8E
        
        # Buttons
        r[3] = 0x00; r[4] = 0x00; r[5] = 0x00
        
        # Sticks neutral calibration
        r[6] = 0x00; r[7] = 0x08; r[8] = 0x80
        r[9] = 0x00; r[10] = 0x08; r[11] = 0x80
        
        r[12] = 0x00
        r[13] = ack
        r[14] = subcmd
        if reply_data:
            for i, b in enumerate(reply_data):
                if 15 + i < 50:
                    r[15 + i] = b
        return bytes(r)

    def _handle_output_report(self, data):
        logger.info(f"Joy-Con Output Report: len={len(data)}, data={data.hex()}")
        if len(data) < 2:
            return
        report_id = data[0]
        if report_id == 0x80:
            # USB handshake commands sent by Steam/hid-nintendo to initialize the controller.
            # These arrive on EP1 OUT and require an 81 xx response on EP1 IN.
            subcmd = data[1] if len(data) > 1 else 0x00
            # Not a signal to end the Eden compensation: SDL hosts that share the device
            # with Eden send 80 04 (ForceUSB) whenever input pauses for 100 ms, and
            # Eden's own close is detected by hid_handle_owner instead.
            logger.info(f"Joy-Con USB Handshake: 80 {subcmd:02x}")
            reply = bytearray(64)
            reply[0] = 0x81
            reply[1] = subcmd
            
            if subcmd == 0x01:
                # Request MAC address — reply with 81 01 + device type byte + 6-byte MAC (MSB first)
                # device type: 1=Joy-Con L, 2=Joy-Con R, 3=Pro Controller
                if self.device_type == "L":
                    reply[2] = 0x00
                    reply[3] = 0x01
                elif self.device_type == "R":
                    reply[2] = 0x00
                    reply[3] = 0x02
                else:
                    reply[2] = 0x00
                    reply[3] = 0x03
                if self.mac_bytes:
                    # mac_bytes is LSB-first; reply wants MSB-first (big-endian)
                    reply[4:10] = self.mac_bytes[::-1]
                self._enqueue_handshake_reply(bytes(reply))
            elif subcmd == 0x02:
                # Handshake — just ACK
                self._enqueue_handshake_reply(bytes(reply))
            elif subcmd == 0x03:
                # Set high-speed — just ACK
                self._enqueue_handshake_reply(bytes(reply))
            elif subcmd == 0x04:
                # Force USB (disable Bluetooth timeout) — just ACK
                self._enqueue_handshake_reply(bytes(reply))
            elif subcmd == 0x05:
                # Clear to send — no reply needed
                pass
            else:
                # Unknown 0x80 sub-command — send generic ACK
                self._enqueue_handshake_reply(bytes(reply))
        elif report_id == 0x01 and len(data) >= 11:
            if self.on_rumble_callback:
                self.on_rumble_callback(data)
            subcmd = data[10]
            self._dispatch_subcommand(subcmd, data)
        elif report_id == 0x10:
            if self.on_rumble_callback:
                self.on_rumble_callback(data)


    def _enqueue_handshake_reply(self, reply_bytes):
        """Put a USB handshake reply (0x81 xx) into the high-priority subcmd_reply_queue
        so it is sent on the next EP1 IN URB before any regular input state."""
        logger.info(f"Joy-Con USB Handshake REPLY: {reply_bytes.hex()}")
        if self.subcmd_reply_queue.full():
            try:
                self.subcmd_reply_queue.get_nowait()
            except queue.Empty:
                pass
        try:
            self.subcmd_reply_queue.put_nowait(reply_bytes)
        except queue.Full:
            pass

    def _dispatch_subcommand(self, subcmd, data):

        reply = None
        if subcmd == 0x00:
            reply = self._build_subcommand_reply(0x00)
        elif subcmd == 0x01:
            reply = self._build_subcommand_reply(0x01)
        elif subcmd == 0x02:
            self._device_info_queried = True
            
            if self.device_type == "L":
                dev_byte = 0x01
            elif self.device_type == "R":
                dev_byte = 0x02
            else: # Pro
                dev_byte = 0x03
                
            info = [
                0x03, 0x8B,
                dev_byte,
                0x02,
                0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
                0x01,
                0x01,
            ]
            if self.mac_bytes:
                info[4:10] = self.mac_bytes[::-1]
            reply = self._build_subcommand_reply(0x02, ack=0x82, reply_data=info)
        elif subcmd == 0x03:
            reply = self._build_subcommand_reply(0x03)
        elif subcmd == 0x04:
            reply = self._build_subcommand_reply(0x04, ack=0x83)
        elif subcmd == 0x08:
            reply = self._build_subcommand_reply(0x08)
        elif subcmd == 0x10:
            reply = self._handle_spi_read(data)
        elif subcmd == 0x21:
            nfc_reply = [0x01, 0x00, 0xFF, 0x00, 0x08, 0x00, 0x1B, 0x01]
            r = self._build_subcommand_reply(0x21, ack=0xA0, reply_data=nfc_reply)
            r[49] = 0xC8
            reply = r
        elif subcmd == 0x22:
            reply = self._build_subcommand_reply(0x22)
        elif subcmd == 0x30:
            reply = self._build_subcommand_reply(0x30)
        elif subcmd == 0x40:
            self._imu_enabled = (len(data) > 11 and data[11] == 0x01)
            reply = self._build_subcommand_reply(0x40)
        elif subcmd == EDEN_DIRECT_SUBCMD:
            self._start_eden_direct()
            reply = self._build_subcommand_reply(0x41)
        elif subcmd == 0x42:
            reply = self._build_subcommand_reply(0x42)
        elif subcmd == 0x43:
            reply = self._build_subcommand_reply(0x43)
        elif subcmd == 0x48:
            self._vibration_enabled = (len(data) > 11 and data[11] == 0x01)
            reply = self._build_subcommand_reply(0x48, ack=0x82)
        else:
            reply = self._build_subcommand_reply(subcmd)

        if reply:
            logger.info(f"Joy-Con Subcommand REPLY: subcmd={subcmd:#04x}, data={reply.hex()}")
            if self.subcmd_reply_queue.full():
                try: self.subcmd_reply_queue.get_nowait()
                except queue.Empty: pass
            try: self.subcmd_reply_queue.put_nowait(reply)
            except queue.Full: pass

    def _handle_spi_read(self, data):
        if len(data) < 16:
            return self._build_subcommand_reply(0x10, ack=0x90)
        addr = data[11] | (data[12] << 8)
        length = data[15]
        reply_data = [data[11], data[12], 0x00, 0x00, length]
        
        # Factory stick calibration (9 bytes, 3x 12-bit pairs packed little-endian):
        # center = 2048 (0x800) -> [0x00, 0x08, 0x80]
        # max_offset = min_offset = 2047 (0x7FF) -> [0xFF, 0xF7, 0x7F]  (Exactly matches our 0-4095 input range)
        # Left Stick layout: Max, Center, Min
        stick_calib_l = [
            0xFF, 0xF7, 0x7F,  # max offset (2047, 2047)
            0x00, 0x08, 0x80,  # center     (2048, 2048)
            0xFF, 0xF7, 0x7F,  # min offset (2047, 2047)
        ]
        # Right Stick layout: Center, Min, Max
        stick_calib_r = [
            0x00, 0x08, 0x80,  # center     (2048, 2048)
            0xFF, 0xF7, 0x7F,  # min offset (2047, 2047)
            0xFF, 0xF7, 0x7F,  # max offset (2047, 2047)
        ]
        stick_params = [
            0x0F, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
            0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00
        ]

        if 0x6000 <= addr < 0x6100:
            spi_memory = [0xFF] * 0x100

            # 0x6012: Device type (1=Joy-Con L, 2=Joy-Con R, 3=Pro Controller).
            # Eden/yuzu's direct Pro Controller driver reads this to tell a real Pro
            # from a 3rd-party pad; 0xFF makes it drop every input report.
            spi_memory[0x12] = {"L": 0x01, "R": 0x02}.get(getattr(self, "device_type", "Pro"), 0x03)

            # 0x6020: IMU calibration -- accel origin[3], accel coeff[3],
            #                            gyro origin[3],  gyro coeff[3]  (all int16 LE)
            #
            # THE Z ACCEL ORIGIN MUST STAY POSITIVE.  Measured on a Pro Controller:
            #
            #   origins (-45, -43, +341)  original   motion control stable
            #   origins ( 0,   0,    0)              motion control badly unstable
            #   origins (-45, -43,  -40)             motion control badly unstable
            #   origins (-45, -43,  +40)  current    <- keeps the sign, shrinks the error
            #
            # Note X and Y are negative in the original and have always been stable, so
            # negative origins are not the problem in general -- it is the Z sign
            # specifically.  Joy-Con was unaffected throughout; this is Pro-specific and
            # the mechanism (accel-only bytes destabilising the GYRO) is not understood.
            #
            # Why it is worth touching at all: a host derives the accel scale per axis as
            # (coeff - origin) / 4, so +341 makes it compute 4010.75 LSB/g instead of the
            # ~4096 the sensor actually uses.  Measured by resting the controller in each
            # orientation: X up 9.8, Y up 9.8, Z up (stick facing up) 10.0.  Gravity does
            # not depend on orientation, so that 2% is ours.  +40 keeps Z positive while
            # bringing the derived scale to 4086 (0.2% off instead of 2.1%).
            imu_calib = [0xD3, 0xFF, 0xD5, 0xFF, 0x28, 0x00, 0x00, 0x40, 0x00, 0x40, 0x00, 0x40,
                         0x19, 0x00, 0xDD, 0xFF, 0xDC, 0xFF, 0x3B, 0x34, 0x3B, 0x34, 0x3B, 0x34]
            spi_memory[0x20:0x20+len(imu_calib)] = imu_calib

            # 0x603D: Left Stick calibration
            spi_memory[0x3D:0x3D+len(stick_calib_l)] = stick_calib_l

            # 0x6046: Right Stick calibration
            spi_memory[0x46:0x46+len(stick_calib_r)] = stick_calib_r

            # 0x6050: Color data
            color_data = [0x32, 0x32, 0x32, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF]
            spi_memory[0x50:0x50+len(color_data)] = color_data

            # 0x6080: Sensor parameters
            val = 0xF1 if getattr(self, "device_type", "Pro") == "L" else (0x0F if getattr(self, "device_type", "Pro") == "R" else 0x00)
            sensor_calib = [0x5E, 0x01, 0x00, 0x00, val, 0x0F if getattr(self, "device_type", "Pro") == "L" else (0xF0 if getattr(self, "device_type", "Pro") == "R" else 0x00)]
            spi_memory[0x80:0x80+len(sensor_calib)] = sensor_calib
            spi_memory[0x86:0x86+len(stick_params)] = stick_params
            spi_memory[0x98:0x98+len(stick_params)] = stick_params

            offset = addr - 0x6000
            spi = spi_memory[offset:offset+length]
            if len(spi) < length:
                spi += [0xFF] * (length - len(spi))
        elif addr == 0x8010 or addr == 0x801B:
            # User calibration invalid magic -> fallback to factory calibration (0x603D / 0x6046).
            spi = [0xFF] * length
        else:
            spi = [0xFF] * length

        reply_data += spi
        return self._build_subcommand_reply(0x10, ack=0x90, reply_data=reply_data)


class USBIPJoyConLServer(USBIPJoyConServer):
    def __init__(self, host="127.0.0.1", port=3240, on_rumble_callback=None, bus_id="1-1", mac_address=None):
        super().__init__(device_type="L", host=host, port=port, on_rumble_callback=on_rumble_callback, bus_id=bus_id, mac_address=mac_address)


class USBIPJoyConRServer(USBIPJoyConServer):
    def __init__(self, host="127.0.0.1", port=3240, on_rumble_callback=None, bus_id="1-1", mac_address=None):
        super().__init__(device_type="R", host=host, port=port, on_rumble_callback=on_rumble_callback, bus_id=bus_id, mac_address=mac_address)


class USBIPProControllerServer(USBIPJoyConServer):
    def __init__(self, host="127.0.0.1", port=3240, on_rumble_callback=None, bus_id="1-1", mac_address=None):
        super().__init__(device_type="Pro", host=host, port=port, on_rumble_callback=on_rumble_callback, bus_id=bus_id, mac_address=mac_address)
        self.product_id = 0x2009

