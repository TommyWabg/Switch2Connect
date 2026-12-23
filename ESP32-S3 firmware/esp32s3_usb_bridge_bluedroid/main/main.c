/*
 * Switch2Connect - A Python and ESP32-S3 bridge utility for Switch 2 controller inputs.
 * Copyright (C) 2026 TommyWabg
 *
 * This program is free software: you can redistribute it and/or modify
 * it under the terms of the GNU General Public License as published by
 * the Free Software Foundation, either version 3 of the License, or
 * (at your option) any later version.
 *
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 * GNU General Public License for more details.
 *
 * You should have received a copy of the GNU General Public License
 * along with this program.  If not, see <https://www.gnu.org/licenses/>.
 *
 * Contact Information:
 * Electronic Mail: tommyw9318@gmail.com
 */

// ESP32-S3 USB <-> BLE bridge for Switch 2 controllers — BLUEDROID variant.
//
// Goal: see whether Bluedroid's multi-task host (BTU/BTC) beats NimBLE's single-host-
// task ~33 rumble-writes/s/channel ceiling.  Same on-the-wire protocol & same USB-CDC
// command protocol as the NimBLE build, so the existing Python host drives it unchanged.
//
// MULTI-CONTROLLER MODEL (matches NimBLE's per-conn_handle isolation): one GATTC app
// interface (gattc_if) per channel.  Every GATTC event is tagged with its gattc_if, so
// connections with IDENTICAL GATT handle layouts (two Joy-Cons!) never get confused —
// the REG_FOR_NOTIFY event in particular carries no conn_id, so a single shared gattc_if
// could not tell the two apart (it reported the 2nd controller's subscribe against the
// 1st).  Per-channel gattc_if fixes that.

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "esp_idf_version.h"
#include "esp_log.h"
#include "nvs_flash.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"

#include "esp_bt.h"
#include "esp_bt_main.h"
#include "esp_bt_device.h"
#include "esp_gap_ble_api.h"
#include "esp_timer.h"
#include "esp_gattc_api.h"
#include "esp_gatt_defs.h"
#include "esp_gatt_common_api.h"

#include "tinyusb.h"
#include "tusb_cdc_acm.h"

static const char *TAG = "S3_BLUEDROID";

#define APP_FIRMWARE_VERSION      "4.0"
#define EXPECTED_FIRMWARE_PROFILE "tinyusb_direct"
#define EXPECTED_FIRMWARE_BUILD   "cdc_bridge_3"
#define CDC_LINE_STATE_DTR        0x01
#define NINTENDO_COMPANY_ID       0x0553
#define MAX_CH                    8     // one GATTC app per channel
#define REPORT_SIZE               64

// --- 5 ms (200 Hz) connection interval, the rate the Switch 2 console itself uses ---
// 5 ms is below the 7.5 ms Bluetooth spec minimum, so it needs an ESP-IDF whose S3
// controller has CONFIG_BT_CTRL_BLE_MIN_CONN_INTERVAL_ENABLE (v5.5.5 or later).
// One or two links use 5 ms, three use 7.5 ms, four use 10 ms (see multi_poll), more 15 ms.  A link that
// refuses the short interval, or gains nothing from it, goes back to a longer one.
#define ITVL_NORMAL               6     // 7.5 ms
#define ITVL_FAST                 4     // 5 ms
#define ITVL_FOUR                 8     // 10 ms, for four links
#define ITVL_LONG                 12    // 15 ms
#define ITVL_STEP                 24    // 30 ms, only for a moment on the way to or from 10 ms
// How many simultaneous links may run at 5 ms.  With more links than this, all of them
// use the 7.5 / 15 ms policy in reconcile_intervals().
#ifndef FAST_MAX_LINKS
#define FAST_MAX_LINKS            2
#endif
#if CONFIG_BT_CTRL_BLE_MIN_CONN_INTERVAL_ENABLE
#define FAST_SUPPORTED            1
#else
#define FAST_SUPPORTED            0
#warning "This ESP-IDF cannot go below 7.5 ms; the 5 ms interval is disabled (needs v5.5.5+)"
#endif
#define FAST_SETTLE_MS            3000  // quiet time after any connect/disconnect
#define FAST_WINDOW_MS            2000  // input-rate measuring window
#define FAST_MIN_HZ               150   // below this, 5 ms is no better than 7.5 ms (133 Hz)
#define FAST_SETUP_MS             10000 // a slot not ready this long after its request is ignored
#define FAST_STEP_MS              500   // links are upgraded one at a time, this far apart
#define FAST_RETRY_MS             2000  // wait before asking again after a refusal
#define FAST_JUDGE_MS             30000 // two links: decide this soon after the last one joined
#define FAST_SHARED_MIN_HZ        110   // two links: below this, 7.5 ms (133 Hz) would be better
#define MULTI_MIN_HZ              60    // three or four links: below this, 15 ms (67 Hz) is better
#define MULTI_WAIT_MS             3000  // wait this long for the answer to an interval request
#define FAST_OPEN_TRIES           2     // failed 5 ms connects before using 7.5 ms
#define FAST_TRIES                3     // refusals before giving up
#define FAST_DROP_MS              30000 // a timeout this soon after the switch blames 5 ms


// --- Switch 2 GATT UUIDs (128-bit; little-endian in esp_bt_uuid_t = string reversed) ---
#define UUID128(b0,b1,b2,b3,b4,b5,b6,b7,b8,b9,b10,b11,b12,b13,b14,b15) \
    { .len = ESP_UUID_LEN_128, .uuid = { .uuid128 = { \
        b15,b14,b13,b12,b11,b10,b9,b8,b7,b6,b5,b4,b3,b2,b1,b0 } } }
static const esp_bt_uuid_t UUID_NOTIFY_FD2 =
    UUID128(0xab,0x7d,0xe9,0xbe,0x89,0xfe,0x49,0xad,0x82,0x8f,0x11,0x8f,0x09,0xdf,0x7f,0xd2);
static const esp_bt_uuid_t UUID_NOTIFY_LEGACY =
    UUID128(0x74,0x92,0x86,0x6c,0xec,0x3e,0x46,0x19,0x82,0x58,0x32,0x75,0x5f,0xfc,0xc0,0xf8);
// NSO GameCube: model-specific input notify char (GATT handle 0x000E, Input Report 0x0A).
// This is NOT the same UUID as UUID_NOTIFY_LEGACY (7492866c…) — that one is the Pro
// Controller's 0x000E char (Input Report 0x09) and is absent on the GameCube.  The GCN's
// usable compact report (buttons@2-4, sticks@5-A, triggers@C/D) lives ONLY here, so the
// generic FD2 char (0x000A, Input Report 0x05) is the wrong byte layout for the GCN.
static const esp_bt_uuid_t UUID_NOTIFY_GC =
    UUID128(0x82,0x61,0xcb,0xa1,0x94,0x35,0x42,0x0c,0x84,0xd6,0xf0,0xc7,0x5a,0x2c,0x8e,0x4d);
// SW2 primary service (…fd0, NOT the input char …fd2).  Used to scope the GCN "enable
// every notify CCCD" behaviour to this service only — mirroring the WinRT GCN path, which
// subscribes to every notify characteristic in the ab7de9be… service.
static const esp_bt_uuid_t UUID_SVC_SW2 =
    UUID128(0xab,0x7d,0xe9,0xbe,0x89,0xfe,0x49,0xad,0x82,0x8f,0x11,0x8f,0x09,0xdf,0x7f,0xd0);
static const esp_bt_uuid_t UUID_ACK =
    UUID128(0xc7,0x65,0xa9,0x61,0xd9,0xd8,0x4d,0x36,0xa2,0x0a,0x53,0x15,0xb1,0x11,0x83,0x6a);
static const esp_bt_uuid_t UUID_CMD =
    UUID128(0x64,0x9d,0x4a,0xc9,0x8e,0xb7,0x4e,0x6c,0xaf,0x44,0x1e,0xa5,0x4f,0xe5,0xf0,0x05);
static const esp_bt_uuid_t UUID_RUMBLE_PRO =
    UUID128(0xcc,0x48,0x3f,0x51,0x92,0x58,0x42,0x7d,0xa9,0x39,0x63,0x0c,0x31,0xf7,0x2b,0x05);
static const esp_bt_uuid_t UUID_RUMBLE_JOYCON_R =
    UUID128(0xfa,0x19,0xb0,0xfb,0xcd,0x1f,0x46,0xa7,0x84,0xa1,0xbb,0xb0,0x9e,0x00,0xc1,0x49);
static const esp_bt_uuid_t UUID_RUMBLE_JOYCON_L =
    UUID128(0x28,0x93,0x26,0xcb,0xa4,0x71,0x48,0x5d,0xa8,0xf4,0x24,0x0c,0x14,0xf1,0x82,0x41);
static const esp_bt_uuid_t UUID_CCCD =
    { .len = ESP_UUID_LEN_16, .uuid = { .uuid16 = ESP_GATT_UUID_CHAR_CLIENT_CONFIG } };

// --- Mobapad M12 Pro (same UUIDs as the WinRT path in controller.py) ---
// The M12 Pro halves advertise the Joy-Con 2 PIDs and expose the normal SW2 service,
// but in "console" mode their input never arrives on FD2.  Instead the host switches
// them to their own protocol: write 01 00 to the session char, send feature 0x37
// init/enable on the normal command char, write 85 00 to a vendor descriptor on the
// native input char, then subscribe to that native char.  The firmware only records
// the handles here and runs the GATT writes when the host asks ("m12 <ch> ...");
// the host decides whether a pad is an M12 (standard input silent + native char present).
static const esp_bt_uuid_t UUID_M12_SESSION_CHAR =
    UUID128(0x00,0xc5,0xaf,0x5d,0x19,0x64,0x4e,0x30,0x8f,0x51,0x19,0x56,0xf9,0x6b,0xd2,0x82);
static const esp_bt_uuid_t UUID_M12_NATIVE_L =
    UUID128(0xcc,0x1b,0xbb,0xb5,0x73,0x54,0x4d,0x32,0xa7,0x16,0xa8,0x1c,0xb2,0x41,0xa3,0x2a);
static const esp_bt_uuid_t UUID_M12_NATIVE_R =
    UUID128(0xd5,0xa9,0xe0,0x1e,0x2f,0xfc,0x4c,0xca,0xb2,0x0c,0x8b,0x67,0x14,0x2b,0xf4,0x42);
static const esp_bt_uuid_t UUID_M12_ENABLE_DESC =
    UUID128(0x67,0x9d,0x55,0x10,0x5a,0x24,0x4d,0xee,0x95,0x57,0x95,0xdf,0x80,0x48,0x6e,0xcb);

// M12 setup steps (channel_t.m12_step).  Each GATT write waits for its completion
// event before the next one is issued (no back-to-back writes, like the GCN drain).
enum {
    M12_IDLE = 0,
    M12_FD2_OFF,       // "session": disable the silent FD2 CCCD (WinRT stop_notify parity)
    M12_SESSION,       // "session": write 01 00 to the session char
    M12_NATIVE_REG,    // "native":  waiting for REG_FOR_NOTIFY_EVT of the native char
    M12_NATIVE_DESC,   // "native":  write 85 00 to the vendor enable descriptor
    M12_NATIVE_CCCD,   // "native":  enable the native char's CCCD
};
// Non-fatal setup problems, reported to the host in the "m12" JSON "warn" field.
#define M12_WARN_SESSION_WRITE  0x01   // session char write failed
#define M12_WARN_NO_DESC        0x02   // native char has no 679d5510 descriptor
#define M12_WARN_DESC_WRITE     0x04   // descriptor write failed
#define M12_WARN_FD2_OFF        0x08   // FD2 CCCD disable failed
#define INPUT_SRC_M12           3      // input_src value: M12 native char

// --- per-controller channel: fixed slot, each owns one GATTC app interface ---
typedef struct {
    esp_gatt_if_t gattc_if;  // assigned once at REG_EVT (channel == app_id); permanent
    bool     used;           // a controller is connected on this slot
    bool     ready;          // discovered + input subscribed
    bool     connecting;
    uint16_t conn_id;
    esp_bd_addr_t bda;
    uint8_t  addr_type;
    uint16_t input_handle;
    uint16_t fd2_handle;     // canonical SW2 input notify (ab7de9be…), if present
    uint16_t legacy_handle;  // legacy input notify (74928 66c…), if present
    uint16_t ack_handle;
    uint16_t cmd_handle;
    uint16_t rumble_handle;
    uint16_t itvl;           // connection interval in 1.25 ms units (6=7.5ms, 12=15ms)
    uint8_t  input_src;      // which UUID set input_handle: 1=FD2, 2=legacy (diagnostic)
    bool     prefer_legacy;  // NSO GameCube: input is on the LEGACY char, not FD2
    // GCN only: every NOTIFY char handle in the SW2 service (collected during discovery).
    // For the GameCube we CCCD-enable all of them — like the WinRT path — so the controller
    // is happy to stream on 0x000E; NOTIFY_EVT still forwards only input_handle, so the extra
    // streams never reach the host parser.  CCCDs are written one at a time (cccd_idx) driven
    // by WRITE_DESCR_EVT to avoid back-to-back GATT-write congestion.
    uint16_t notify_handles[8];
    uint8_t  notify_count;
    uint8_t  cccd_idx;
    uint8_t  cccd_retry;
    bool     cccd_draining;
    bool     cccd_input_ready;
    bool     cccd_ack_ready;
    // Mobapad M12 Pro (see UUID_M12_*).  Handles are 0 when the char is absent.
    uint16_t m12_native_l;       // cc1bbbb5… native input (left half)
    uint16_t m12_native_r;       // d5a9e01e… native input (right half)
    uint16_t m12_session_handle; // 00c5af5d…282 session char
    bool     m12_session_rsp;    // session char supports write-with-response
    uint8_t  m12_step;           // M12_* setup step (M12_IDLE when no setup runs)
    uint8_t  m12_warn;           // M12_WARN_* bits of the current setup
    uint16_t m12_native;         // native char chosen by "m12 <ch> native <l|r>"
    uint16_t m12_wait_handle;    // attribute handle of the in-flight M12 write
    uint32_t setup_since;        // when the connection was requested
    bool     open_sent;          // the open was really issued for this slot
    bool     fast_gone;          // this link has ended although its slot is still in use
    // 5 ms interval (see fast_poll)
    volatile uint32_t rx_count;    // input notifications received on this link
    volatile bool     fast_active; // the controller confirmed 5 ms
    volatile bool     fast_failed; // the 5 ms update was refused; cdc_task goes back to 7.5 ms
    uint32_t fast_since;           // when 5 ms was confirmed
    uint32_t fast_win_start;       // current measuring window (0 = not started)
    uint32_t fast_win_count;       // rx_count at the start of the window
    uint8_t  fast_bad_windows;     // consecutive windows below FAST_MIN_HZ
    bool     fast_logged;          // first measured rate already reported
    uint8_t  fast_tries;           // refused 5 ms requests so far
    volatile uint8_t  fast_status; // HCI status of the last refusal
    volatile uint16_t fast_got;    // interval reported with it
    volatile bool     upd_done;    // an interval update (not to 5 ms) was answered: see multi_poll
    volatile uint8_t  upd_status;
    volatile uint16_t upd_itvl;
} channel_t;
static channel_t s_ch[MAX_CH];

static volatile uint32_t s_fast_after = 0;       // no 5 ms upgrade before this tick
static volatile bool s_fast_why = false;         // report once why links are not upgraded
// Set when 5 ms failed while several links shared the radio.  All links then use 7.5 ms, and
// only a link that is alone may use 5 ms, until every controller has disconnected.
static volatile uint8_t s_fast_limit = FAST_MAX_LINKS;   // lowered when that many cannot hold 5 ms
static volatile uint32_t s_fast_joined = 0;      // when the last controller became ready
static volatile bool s_three_ok = true;          // three links may use 7.5 ms
static volatile bool s_four_ok = true;           // four links may use 10 ms
static volatile int s_multi_ch = -1;             // link whose interval change is in progress
static volatile uint32_t s_multi_since = 0;      // last step of that change
static volatile uint8_t s_fast_open_fails = 0;   // consecutive failed connects at 5 ms
static inline int fast_limit(void) { return s_fast_limit; }
// "count" links could not share 5 ms: allow one less until every controller has disconnected.
static inline void fast_too_many(int count) {
    if (count >= 2 && s_fast_limit >= count) s_fast_limit = (uint8_t)(count - 1);
}
// Controllers that could not hold 5 ms on their own: they stay at 7.5 ms until the bridge restarts.
static esp_bd_addr_t s_slow_bda[MAX_CH];
static uint8_t s_slow_count = 0;
static bool bda_is_slow(const uint8_t *bda) {
    int n = s_slow_count < MAX_CH ? s_slow_count : MAX_CH;
    for (int i = 0; i < n; i++)
        if (memcmp(s_slow_bda[i], bda, sizeof(esp_bd_addr_t)) == 0) return true;
    return false;
}
static void bda_mark_slow(const uint8_t *bda) {
    if (bda_is_slow(bda)) return;
    memcpy(s_slow_bda[s_slow_count % MAX_CH], bda, sizeof(esp_bd_addr_t));
    s_slow_count = (s_slow_count + 1 < 2 * MAX_CH) ? s_slow_count + 1 : MAX_CH;
}



static volatile bool s_scan_mode = false;
static int s_pending_conn = -1;   // channel waiting to open once the scan has stopped
// 3rd-controller establishment: two links pinned at 7.5ms saturate the radio so the
// controller cannot even schedule a 3rd connection's SETUP (reason 0x100 CONN_CANCEL,
// regardless of the 3rd's requested interval).  Workaround: temporarily widen the
// existing links to 15ms to free radio time, defer the 3rd open until that settles,
// then restore the widened links to 7.5ms once the 3rd link is established.
static volatile uint32_t s_conn_open_after = 0;  // tick deadline to open a deferred pending conn (0 = open immediately)
static volatile uint8_t  s_widened_mask  = 0;    // links temporarily widened to 15ms; restored after the 3rd connects
static char s_own_mac[18] = "00:00:00:00:00:00";

// Deferred scan resume.  Starting a scan from inside a GATTC callback while another
// GAP op (a 2nd disconnect, a connect) is still in flight collides on the HCI command
// path and silently drops that op (symptom: only one of a merged pair disconnects).
// So callbacks NEVER start scanning directly — they set s_resume_scan and bump a
// "GAP busy" deadline; cdc_task starts the scan only once the bus has been quiet.
//
// gap_busy() uses ONLY-EXTEND semantics: it never shortens a deadline already in the
// future.  kick_disc_queue sets a 400 ms guard before each gap_disconnect; a
// DISCONNECT_EVT must NOT shorten that window or the next queued disconnect fires
// before the HCI path has settled.
static volatile bool     s_resume_scan = false;
static volatile uint32_t s_gap_busy_until = 0;   // ms tick until GAP is considered busy
static inline uint32_t now_ms(void) { return (uint32_t)xTaskGetTickCount(); }  // FREERTOS_HZ=1000
static inline void fast_hold(void) { s_fast_after = now_ms() + FAST_SETTLE_MS; s_fast_why = true; }
static inline void gap_busy(uint32_t ms) {
    uint32_t t = now_ms() + ms;
    // Only extend the deadline, never shorten it (cast keeps wrap-around safe).
    if ((int32_t)(t - s_gap_busy_until) > 0) s_gap_busy_until = t;
}

// Sequential disconnect queue.
// Bluedroid's HCI path can safely process only ONE gap_disconnect at a time.  Issuing
// several in a tight loop (the old do_disc_all) corrupts the BLE controller's internal
// state → crash on the 3rd controller or after a disc_all during an active session.
// Solution: callers set bits in s_disc_mask; kick_disc_queue() issues ONE disconnect,
// sets s_disc_in_flight, and the DISCONNECT_EVT completion clears it and calls
// kick_disc_queue() again for the next pending channel.
static volatile uint8_t s_disc_mask      = 0;      // bitmask: channels queued for disconnect
static volatile bool    s_disc_in_flight = false;   // true while a gap_disconnect is pending
static portMUX_TYPE     s_disc_mux = portMUX_INITIALIZER_UNLOCKED;

// Issue the next queued disconnect (if none is currently in flight).
// Safe to call from cdc_task (core 1) AND from DISCONNECT_EVT (BTC task, core 0).
static void kick_disc_queue(void) {
    portENTER_CRITICAL(&s_disc_mux);
    if (s_disc_in_flight || s_disc_mask == 0) {
        portEXIT_CRITICAL(&s_disc_mux);
        return;
    }
    // Find the lowest-indexed pending channel that is still in use.
    int ch = -1;
    for (int i = 0; i < MAX_CH; i++) {
        if (s_disc_mask & (1u << i)) {
            if (s_ch[i].used) { ch = i; break; }
            s_disc_mask &= ~(1u << i);  // already gone, clear and skip
        }
    }
    if (ch < 0) {
        // Queue drained; all channels already released — safe to resume scanning.
        bool was_last = (s_disc_mask == 0);
        portEXIT_CRITICAL(&s_disc_mux);
        if (was_last && s_scan_mode) s_resume_scan = true;
        return;
    }
    s_disc_mask      &= ~(1u << ch);
    s_disc_in_flight  = true;
    portEXIT_CRITICAL(&s_disc_mux);
    gap_busy(400);                        // hold off scan until this disconnect settles
    esp_ble_gap_disconnect(s_ch[ch].bda);
}

static int ch_by_if(esp_gatt_if_t gif) {
    for (int i = 0; i < MAX_CH; i++) if (s_ch[i].gattc_if == gif) return i;
    return -1;
}

static int ch_by_bda(esp_bd_addr_t bda) {
    for (int i = 0; i < MAX_CH; i++) {
        if (s_ch[i].used && memcmp(s_ch[i].bda, bda, sizeof(esp_bd_addr_t)) == 0) return i;
    }
    return -1;
}
static int ch_alloc(void) {
    for (int i = 0; i < MAX_CH; i++)
        if (s_ch[i].gattc_if != ESP_GATT_IF_NONE && !s_ch[i].used) return i;
    return -1;
}
static uint8_t ch_active_mask(void) {
    uint8_t m = 0; for (int i = 0; i < MAX_CH; i++) if (s_ch[i].used && s_ch[i].ready) m |= (1u << i);
    return m;
}
// Count slots in use (reserved/connecting) and fully ready (input subscribed).
// Used by the connection diagnostics so a 3rd-controller failure log shows how many
// links were already live when it was attempted.
static void ch_count(int *used, int *ready) {
    int u = 0, r = 0;
    for (int i = 0; i < MAX_CH; i++) if (s_ch[i].used) { u++; if (s_ch[i].ready) r++; }
    if (used)  *used  = u;
    if (ready) *ready = r;
}

// --- USB-CDC transport ---
static QueueHandle_t s_cmd_queue;   // inbound command lines
static QueueHandle_t s_ack_queue;   // ack/cmd notifications (P0)
static QueueHandle_t s_notify_queue; // handle-routed notifications for GCN/WinRT parity
static QueueHandle_t s_out_queue;   // outbound JSON lines from BLE callbacks
static volatile bool s_request_status = false;
static volatile bool s_host_lease_armed = false;
static volatile bool s_shutdown_ack_pending = false;
static volatile bool s_dtr_present = false;
static volatile uint32_t s_last_heartbeat_ms = 0;
static volatile uint32_t s_dtr_lost_ms = 0;
#define HOST_LEASE_TIMEOUT_MS 5000
#define DTR_LOSS_DEBOUNCE_MS 1000
typedef struct { char text[256]; } line_t;
typedef struct { uint8_t ch; uint8_t len; uint16_t handle; uint8_t data[REPORT_SIZE]; } in_report_t;
static char s_rx_buf[512];
static int  s_rx_len = 0;
static in_report_t s_in_shadow[MAX_CH];
static volatile bool s_in_dirty[MAX_CH];
static portMUX_TYPE s_in_mux = portMUX_INITIALIZER_UNLOCKED;

// --- Latest-only, congestion-aware Audio Haptic playout ---
typedef struct {
    uint8_t data[64];
    size_t len;
    uint32_t generation;
    bool dirty;
    bool active;
    bool congested;
} rumble_shadow_t;

static rumble_shadow_t s_rumble_shadow[MAX_CH];
static portMUX_TYPE s_rumble_mux = portMUX_INITIALIZER_UNLOCKED;
static TaskHandle_t s_rumble_task_h;
static int s_rumble_rr;

static void rumble_shadow_deactivate(int ch) {
    if (ch < 0 || ch >= MAX_CH) return;
    portENTER_CRITICAL(&s_rumble_mux);
    s_rumble_shadow[ch].active = false;
    s_rumble_shadow[ch].dirty = false;
    s_rumble_shadow[ch].congested = false;
    s_rumble_shadow[ch].len = 0;
    s_rumble_shadow[ch].generation++;
    portEXIT_CRITICAL(&s_rumble_mux);
}

static bool rumble_take_latest(int *out_ch, uint8_t *data, size_t *len,
                               uint32_t *generation) {
    bool found = false;
    portENTER_CRITICAL(&s_rumble_mux);
    for (int n = 0; n < MAX_CH; n++) {
        int ch = (s_rumble_rr + n) % MAX_CH;
        rumble_shadow_t *slot = &s_rumble_shadow[ch];
        if (!slot->active || !slot->dirty || slot->congested || slot->len == 0) continue;
        *out_ch = ch;
        *len = slot->len;
        *generation = slot->generation;
        memcpy(data, slot->data, slot->len);
        s_rumble_rr = (ch + 1) % MAX_CH;
        found = true;
        break;
    }
    portEXIT_CRITICAL(&s_rumble_mux);
    return found;
}

static void rumble_playout_task(void *arg) {
    (void)arg;
    TickType_t last_attempt = 0;
    while (1) {
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
        while (1) {
            int ch = -1;
            uint8_t data[64];
            size_t len = 0;
            uint32_t generation = 0;
            if (!rumble_take_latest(&ch, data, &len, &generation)) break;

            TickType_t now = xTaskGetTickCount();
            TickType_t minimum_gap = pdMS_TO_TICKS(15);
            TickType_t elapsed = now - last_attempt;
            if (last_attempt != 0 && elapsed < minimum_gap)
                vTaskDelay(minimum_gap - elapsed);

            esp_err_t result = ESP_ERR_INVALID_STATE;
            if (s_ch[ch].used && s_ch[ch].rumble_handle) {
                result = esp_ble_gattc_write_char(
                    s_ch[ch].gattc_if, s_ch[ch].conn_id, s_ch[ch].rumble_handle,
                    len, data, ESP_GATT_WRITE_TYPE_NO_RSP, ESP_GATT_AUTH_REQ_NONE);
            }
            last_attempt = xTaskGetTickCount();

            portENTER_CRITICAL(&s_rumble_mux);
            rumble_shadow_t *slot = &s_rumble_shadow[ch];
            if (result == ESP_OK && slot->active && slot->generation == generation)
                slot->dirty = false;
            else if (slot->active)
                slot->dirty = true;
            portEXIT_CRITICAL(&s_rumble_mux);

            // A failed queue attempt is retried at the same bounded cadence.  A
            // congestion event marks the channel unavailable until Bluedroid's
            // uncongested callback wakes this task again.
            if (result != ESP_OK) vTaskDelay(minimum_gap);
        }
    }
}

static bool cdc_host_ready(void) {
    return tud_cdc_connected() && (tud_cdc_get_line_state() & CDC_LINE_STATE_DTR);
}
static void safe_cdc_write(const uint8_t *data, uint32_t len) {
    uint32_t w = 0, t = 0;
    while (w < len && t < 100) {
        if (!cdc_host_ready()) { vTaskDelay(pdMS_TO_TICKS(1)); t++; continue; }
        uint32_t avail = tud_cdc_write_available();
        if (avail > 0) {
            uint32_t n = (len - w) > avail ? avail : (len - w);
            tud_cdc_write(data + w, n); tud_cdc_write_flush(); w += n; t = 0;
        } else { vTaskDelay(pdMS_TO_TICKS(1)); t++; }
    }
}
static void send_json(const char *s) { safe_cdc_write((const uint8_t *)s, strlen(s)); }  // cdc_task only
// out_json/out_debug: enqueue for cdc_task to send.  MUST be used from BLE callback
// (BTC task) context — calling safe_cdc_write there can block up to 100 ms and, under a
// flood of scan_results (a controller in pairing mode), stalls the BLE host -> crash.
static void out_json(const char *s) {
    if (!s_out_queue) return;
    line_t L; strncpy(L.text, s, sizeof(L.text) - 1); L.text[sizeof(L.text) - 1] = '\0';
    xQueueSend(s_out_queue, &L, 0);   // drop if full (back-pressure, never block)
}
static void out_debug(const char *msg) {
    char b[200]; snprintf(b, sizeof(b), "{\"cmd\":\"debug\",\"msg\":\"%s\"}\n", msg); out_json(b);
}
static void send_status_response(void) {
    char b[256];
    snprintf(b, sizeof(b),
        "{\"cmd\":\"status\",\"version\":\"%s\",\"profile\":\"%s\",\"build\":\"%s\","
        "\"ble_channels\":%u,\"mac\":\"%s\",\"features\":{\"wrpair\":1,\"shadow\":1,\"shadow_latest\":1,\"direct_rumble\":1,\"gatt_ready\":1,\"m12\":1}}\n",
        APP_FIRMWARE_VERSION, EXPECTED_FIRMWARE_PROFILE, EXPECTED_FIRMWARE_BUILD,
        (unsigned)ch_active_mask(), s_own_mac);
    send_json(b);
}
// CDC frame: 0xaa 0x55 <len=payload+1> <chan|0x80 if cmd> <payload...>
static void send_report_frame(uint8_t channel, const uint8_t *payload, uint8_t plen, bool is_cmd) {
    if (plen > REPORT_SIZE) plen = REPORT_SIZE;
    uint8_t hdr[4] = { 0xaa, 0x55, (uint8_t)(plen + 1),
                       (uint8_t)((channel + 1) | (is_cmd ? 0x80 : 0x00)) };
    safe_cdc_write(hdr, 4);
    safe_cdc_write(payload, plen);
}
// CDC v2 notify frame: 0xaa 0x55 <len=payload+3> <0x40|chan> <handle_le16> <payload...>
static void send_notify_handle_frame(uint8_t channel, uint16_t handle, const uint8_t *payload, uint8_t plen) {
    if (plen > REPORT_SIZE) plen = REPORT_SIZE;
    uint8_t hdr[6] = {
        0xaa, 0x55, (uint8_t)(plen + 3), (uint8_t)(0x40 | (channel + 1)),
        (uint8_t)(handle & 0xff), (uint8_t)(handle >> 8)
    };
    safe_cdc_write(hdr, sizeof(hdr));
    safe_cdc_write(payload, plen);
}
static int hexval(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

static void uuid_to_str(const esp_bt_uuid_t *uuid, char *out, size_t out_len) {
    if (!uuid || !out || out_len == 0) return;
    if (uuid->len == ESP_UUID_LEN_16) {
        snprintf(out, out_len, "%04x", uuid->uuid.uuid16);
        return;
    }
    if (uuid->len == ESP_UUID_LEN_128) {
        const uint8_t *u = uuid->uuid.uuid128;
        snprintf(out, out_len,
                 "%02x%02x%02x%02x-%02x%02x-%02x%02x-%02x%02x-%02x%02x%02x%02x%02x%02x",
                 u[15], u[14], u[13], u[12], u[11], u[10], u[9], u[8],
                 u[7], u[6], u[5], u[4], u[3], u[2], u[1], u[0]);
        return;
    }
    snprintf(out, out_len, "unknown");
}
static size_t parse_hex(const char *s, uint8_t *out, size_t max) {
    size_t n = 0;
    while (s[0] && s[1] && n < max) {
        int hi = hexval(s[0]), lo = hexval(s[1]);
        if (hi < 0 || lo < 0) break;
        out[n++] = (uint8_t)((hi << 4) | lo); s += 2;
    }
    return n;
}

static bool write_cccd_value(int ch, uint16_t handle, bool enable) {
    if (ch < 0 || ch >= MAX_CH || !s_ch[ch].used || handle == 0) return false;
    esp_gattc_descr_elem_t descr;
    uint16_t got = 1;
    if (esp_ble_gattc_get_descr_by_char_handle(s_ch[ch].gattc_if, s_ch[ch].conn_id,
                                                handle, UUID_CCCD, &descr, &got) == ESP_OK && got > 0) {
        uint8_t v[2] = { enable ? 0x01 : 0x00, 0x00 };
        esp_err_t err = esp_ble_gattc_write_char_descr(s_ch[ch].gattc_if, s_ch[ch].conn_id,
                                                       descr.handle, sizeof(v), v,
                                                       ESP_GATT_WRITE_TYPE_RSP, ESP_GATT_AUTH_REQ_NONE);
        return err == ESP_OK;
    }
    return false;
}

static uint16_t choose_input_handle(int ch, bool prefer_legacy, uint8_t *src) {
    if (src) *src = 0;
    if (ch < 0 || ch >= MAX_CH) return 0;
    if (prefer_legacy && s_ch[ch].legacy_handle) {
        if (src) *src = 2;
        return s_ch[ch].legacy_handle;
    }
    if (!prefer_legacy && s_ch[ch].fd2_handle) {
        if (src) *src = 1;
        return s_ch[ch].fd2_handle;
    }
    if (s_ch[ch].fd2_handle) {
        if (src) *src = 1;
        return s_ch[ch].fd2_handle;
    }
    if (s_ch[ch].legacy_handle) {
        if (src) *src = 2;
        return s_ch[ch].legacy_handle;
    }
    return 0;
}

#if ESP_IDF_VERSION_MAJOR == 5   // same condition as in main/CMakeLists.txt
// The controller reserves at least 5 slots (3.125 ms) of radio time per link.  Then two links do
// not fit into 5 ms, and three do not fit into 7.5 ms.  One exchange with a controller takes
// about 1.1 to 1.6 ms, so reserve less.  All starts are then 4 slots (2.5 ms) apart:
//   5 ms (8 slots)          two links at 0 and 4; 2 slots each, 3 while the second is placed
//   7.5, 10, 15, 30 ms (12, 16, 24, 48)  links at 0, 4, 8, ...; 4 slots each
// The controller also refuses to change the interval of an existing link to 12.5 ms or less
// while two or more links are up.  With the shorter reservations the links do fit, so our own
// 5, 7.5 and 10 ms requests skip that check.
// These functions are redirected at link time (--wrap, see main/CMakeLists.txt).  The field
// positions belong to the esp32c3/s3 controller library of ESP-IDF 5.5.x: check them before
// changing versions.
#define PLAN_SLOTS       4
#define PLAN_FAST_SLOTS  2
#define PLAN_WIDE_SLOTS  3
#define PLAN_FAST_ITVL   (ITVL_FAST * 2)          // in 625 us slots
typedef struct { uint32_t itvl_min, itvl_max, dur_min, dur_max; uint16_t conhdl; } plan_req_t;
typedef struct plan_elt {
    struct plan_elt *next;
    uint32_t itvl, offset, dur_min, dur_max;
    uint16_t conhdl;
} plan_elt_t;
typedef struct { uint16_t conhdl, itvl_min, itvl_max; } con_upd_cmd_t;   // start of the HCI command
extern plan_elt_t *sch_plan_env;                  // head of the controller's list of reservations
extern uint8_t r_lld_con_count_get(void);
extern uint8_t __real_r_sch_plan_req(plan_req_t *req);
extern void __real_r_sch_plan_set_hack(plan_elt_t *elt);
extern int __real_hci_le_con_upd_cmd_pre_handler(const con_upd_cmd_t *cmd, uint16_t opcode);
static volatile uint32_t s_plan_req_info = 0;     // last request: interval, slots, asked slots, result
static volatile uint32_t s_plan_set_info = 0;     // last placement: interval, original slots, offset
static bool plan_is_normal(uint32_t itvl) { 
    return itvl == ITVL_NORMAL * 2 || itvl == ITVL_FOUR * 2 || itvl == ITVL_LONG * 2 || itvl == ITVL_STEP * 2;
}
static void plan_fast_slots(uint32_t slots) {     // runs in the controller task, like the list's users
    for (plan_elt_t *e = sch_plan_env; e; e = e->next)
        if (e->itvl == PLAN_FAST_ITVL) e->dur_min = e->dur_max = slots;
}
uint8_t __wrap_r_sch_plan_req(plan_req_t *req) {
    uint32_t itvl = req->itvl_max, asked = req->dur_max, slots;
    if (req->itvl_min != itvl) return __real_r_sch_plan_req(req);
    if (itvl == PLAN_FAST_ITVL) {
        int others = 0;
        for (plan_elt_t *e = sch_plan_env; e; e = e->next)
            if (e->itvl == PLAN_FAST_ITVL && e->conhdl != req->conhdl) others++;
        slots = others >= 2 ? PLAN_FAST_SLOTS : PLAN_WIDE_SLOTS;
    } else if (plan_is_normal(itvl)) {
        slots = PLAN_SLOTS;                       // also keeps 4 slots free for each 5 ms link
    } else {
        return __real_r_sch_plan_req(req);
    }
    plan_fast_slots(slots);
    req->dur_min = req->dur_max = slots;
    uint8_t err = __real_r_sch_plan_req(req);
    plan_fast_slots(PLAN_FAST_SLOTS);
    s_plan_req_info = 0x80000000u | itvl << 24 | slots << 16 | (asked & 0xff) << 8 | err;
    return err;
}
void __wrap_r_sch_plan_set_hack(plan_elt_t *elt) {
    if (elt->itvl == PLAN_FAST_ITVL || plan_is_normal(elt->itvl)) {
        s_plan_set_info = 0x80000000u | elt->itvl << 24 | (elt->dur_min & 0xff) << 16 |
                          (elt->dur_max & 0xff) << 8 | (elt->offset & 0xff);
        elt->dur_min = elt->dur_max = elt->itvl == PLAN_FAST_ITVL ? PLAN_FAST_SLOTS : PLAN_SLOTS;
    }
    __real_r_sch_plan_set_hack(elt);
}
int __wrap_hci_le_con_upd_cmd_pre_handler(const con_upd_cmd_t *cmd, uint16_t opcode) {
    bool ours = cmd->itvl_min == cmd->itvl_max &&
                (cmd->itvl_min == ITVL_FAST || cmd->itvl_min == ITVL_NORMAL || cmd->itvl_min == ITVL_FOUR);
    if (ours && r_lld_con_count_get() >= 2) return 0;   // 0 = go on with the normal handler
    return __real_hci_le_con_upd_cmd_pre_handler(cmd, opcode);
}
static void plan_report(void) {                   // from cdc_task
    uint32_t q = s_plan_req_info, e = s_plan_set_info;
    if (!q && !e) return;
    s_plan_req_info = 0;
    s_plan_set_info = 0;
    char d[110];
    if (q) {
        snprintf(d, sizeof(d), "fast plan: interval %u slots: asked %u, using %u, result=%u",
                 (unsigned)(q >> 24 & 0x7f), (unsigned)(q >> 8 & 0xff), (unsigned)(q >> 16 & 0xff),
                 (unsigned)(q & 0xff));
        out_debug(d);
    }
    if (e) {
        snprintf(d, sizeof(d), "fast plan: interval %u slots: link min=%u max=%u offset=%u",
                 (unsigned)(e >> 24 & 0x7f), (unsigned)(e >> 16 & 0xff), (unsigned)(e >> 8 & 0xff),
                 (unsigned)(e & 0xff));
        out_debug(d);
    }
}
#else
static void plan_report(void) {}
#endif
// The 5 ms code looks only at links that really exist.  When two controllers ask to connect at
// the same moment, the second request replaces the first: the first slot stays "used" but is
// never opened, and the same controller then connects on another slot.
static bool link_live(int i) { return s_ch[i].used && s_ch[i].ready && !s_ch[i].fast_gone; }
static int live_count(void) {
    int n = 0;
    for (int i = 0; i < MAX_CH; i++) if (link_live(i)) n++;
    return n;
}
static int live_by_bda(const uint8_t *bda) {
    for (int i = 0; i < MAX_CH; i++)
        if (link_live(i) && memcmp(s_ch[i].bda, bda, sizeof(esp_bd_addr_t)) == 0) return i;
    return -1;
}
// True while a controller is really being connected or discovered.
static bool link_in_setup(uint32_t now) {
    if (s_pending_conn >= 0) return true;
    for (int i = 0; i < MAX_CH; i++)
        if (s_ch[i].used && !s_ch[i].ready && s_ch[i].open_sent &&
                now - s_ch[i].setup_since < FAST_SETUP_MS) return true;
    return false;
}

// May the link on this slot be opened at 5 ms?  Only if every other link has 5 ms as well.
static bool open_fast(int ch) {
#if FAST_SUPPORTED
    int others = 0;
    for (int i = 0; i < MAX_CH; i++) {
        if (i == ch || !s_ch[i].used || !s_ch[i].open_sent || s_ch[i].fast_gone) continue;
        if (!s_ch[i].ready && now_ms() - s_ch[i].setup_since >= FAST_SETUP_MS) continue;
        if (s_ch[i].itvl != ITVL_FAST || bda_is_slow(s_ch[i].bda)) return false;
        others++;
    }
    return others < fast_limit() && !bda_is_slow(s_ch[ch].bda);
#else
    return false;
#endif
}
// A connect at 5 ms did not succeed: after a few failures use 7.5 ms instead.
static void fast_open_failed(int ch) {
    if (s_ch[ch].itvl != ITVL_FAST || s_ch[ch].ready) return;
    if (++s_fast_open_fails < FAST_OPEN_TRIES) return;
    s_fast_open_fails = 0;
    if (live_count() > 0) fast_too_many(live_count() + 1);
    else bda_mark_slow(s_ch[ch].bda);
    out_debug("fast: connecting at 5ms failed, using a longer interval");
}

static esp_err_t request_interval(int ch, uint16_t itvl) {
    esp_ble_conn_update_params_t cp = {0};
    memcpy(cp.bda, s_ch[ch].bda, sizeof(esp_bd_addr_t));
    cp.min_int = itvl; cp.max_int = itvl; cp.latency = 0; cp.timeout = 400;
    return esp_ble_gap_update_conn_params(&cp);
}

// --- command handlers (cdc_task context) ---
static void do_conn(char *args) {
    char *save = NULL;
    char *type_s = strtok_r(args, " ", &save);
    char *mac_s  = strtok_r(NULL, " ", &save);
    if (!type_s || !mac_s) return;
    unsigned m[6];
    if (sscanf(mac_s, "%x:%x:%x:%x:%x:%x", &m[0],&m[1],&m[2],&m[3],&m[4],&m[5]) != 6) return;
    int ch = ch_alloc();
    if (ch < 0) { out_debug("conn req REJECTED: no free channel slot"); return; }
    int u0, r0; ch_count(&u0, &r0);
    s_ch[ch].used = true;          // reserve the slot
    s_ch[ch].ready = false;
    s_ch[ch].connecting = true;
    s_ch[ch].setup_since = now_ms();
    s_ch[ch].open_sent = false;
    s_ch[ch].fast_gone = false;
    s_ch[ch].fast_tries = 0;
    s_ch[ch].addr_type = (uint8_t)atoi(type_s);
    for (int i = 0; i < 6; i++) s_ch[ch].bda[i] = (uint8_t)m[i];
    s_ch[ch].prefer_legacy = false;
    s_ch[ch].notify_count = 0;      // fresh discovery — clear the GCN notify list / drain state
    s_ch[ch].cccd_idx = 0;
    s_ch[ch].cccd_retry = 0;
    s_ch[ch].cccd_draining = false;
    s_ch[ch].cccd_input_ready = false;
    s_ch[ch].cccd_ack_ready = false;
    s_ch[ch].m12_native_l = 0;
    s_ch[ch].m12_native_r = 0;
    s_ch[ch].m12_session_handle = 0;
    s_ch[ch].m12_session_rsp = false;
    s_ch[ch].m12_step = M12_IDLE;
    s_ch[ch].m12_warn = 0;
    s_ch[ch].m12_native = 0;
    s_ch[ch].m12_wait_handle = 0;
    {   // Diagnostic: which channel + how many links already live when this starts.
        char dbg[110];
        snprintf(dbg, sizeof(dbg),
            "conn req ch=%d mac=%02X:%02X:%02X:%02X:%02X:%02X type=%d (before: used=%d ready=%d)",
            ch, s_ch[ch].bda[0],s_ch[ch].bda[1],s_ch[ch].bda[2],
            s_ch[ch].bda[3],s_ch[ch].bda[4],s_ch[ch].bda[5], s_ch[ch].addr_type, u0, r0);
        out_debug(dbg);
    }
    // If two links are already live, the radio is saturated by their 7.5ms anchors and
    // the controller cannot schedule a 3rd connection's SETUP at all (CONN_CANCEL).
    // Temporarily widen those links to 15ms NOW to free radio time, and defer the 3rd
    // open until the widen has settled (the conn-param update takes effect a few
    // intervals later).  The widened links are restored to 7.5ms once the 3rd connects.
    // If two links are already live, the radio is saturated by their 7.5ms anchors and
    // the controller cannot schedule a 3rd connection's SETUP at all (CONN_CANCEL).
    // Temporarily widen those links to 15ms NOW to free radio time, and defer the 3rd
    // open until the widen has settled (the conn-param update takes effect a few
    // intervals later).  The widened links are restored once the 3rd connects.
    s_widened_mask = 0;
    s_conn_open_after = 0;
    // If the new link cannot use 5 ms, move the existing one back to 7.5 ms first.
    s_multi_ch = -1;
    fast_hold();
    bool slowed = false;
    bool keep_fast = open_fast(ch);
    for (int i = 0; i < MAX_CH; i++) {
        if (!keep_fast && i != ch && s_ch[i].used && s_ch[i].itvl == ITVL_FAST) {
            s_ch[i].itvl = ITVL_NORMAL;
            s_ch[i].fast_active = false;
            if (r0 < 2) request_interval(i, ITVL_NORMAL);   // r0 >= 2 widens it to 15ms below
            slowed = true;
        }
    }
    if (r0 >= 2 && !keep_fast) {
        uint16_t wide = ITVL_LONG;     // links at 10 ms go to 30 ms: 15 ms is not a multiple of it
        for (int i = 0; i < MAX_CH; i++)
            if (i != ch && s_ch[i].used && s_ch[i].ready && s_ch[i].itvl == ITVL_FOUR) wide = ITVL_STEP;
        for (int i = 0; i < MAX_CH; i++) {
            if (i != ch && s_ch[i].used && s_ch[i].ready && s_ch[i].itvl != wide) {
                esp_ble_conn_update_params_t cp = {0};
                memcpy(cp.bda, s_ch[i].bda, sizeof(esp_bd_addr_t));
                cp.min_int = wide; cp.max_int = wide; cp.latency = 0; cp.timeout = 400;
                s_widened_mask |= (1u << i);
                s_ch[i].itvl = wide;    // so that reconcile_intervals() really restores it
                esp_ble_gap_update_conn_params(&cp);
            }
        }
        s_conn_open_after = now_ms() + 250;   // let the widen settle before opening
        gap_busy(700);
        char dbg[80];
        snprintf(dbg, sizeof(dbg), "3rd+ link: widened mask=0x%02x to itvl=%u, defer open 250ms",
                 s_widened_mask, wide);
        out_debug(dbg);
    } else if (slowed) {
        s_conn_open_after = now_ms() + 250;   // let the 7.5 ms update settle before opening
        gap_busy(700);
    } else {
        gap_busy(300);
    }
    // Can't initiate while the scanner runs (ESP_GATT_CONGESTED). Stop the scan; the open
    // happens in SCAN_STOP_COMPLETE_EVT (immediate) or, for the deferred 3rd-link case,
    // from cdc_task once s_conn_open_after elapses.
    s_pending_conn = ch;
    esp_ble_gap_stop_scanning();
}

static void do_inputsrc(char *args) {  // inputsrc <ch> <fd2|legacy>
    char *save = NULL;
    char *ch_s = strtok_r(args, " ", &save);
    char *mode_s = strtok_r(NULL, " ", &save);
    if (!ch_s || !mode_s) return;
    int ch = atoi(ch_s);
    if (ch < 0 || ch >= MAX_CH || !s_ch[ch].used) return;

    bool prefer_legacy;
    if (strcmp(mode_s, "legacy") == 0) {
        prefer_legacy = true;
    } else if (strcmp(mode_s, "fd2") == 0) {
        prefer_legacy = false;
    } else {
        return;
    }

    s_ch[ch].prefer_legacy = prefer_legacy;
    uint8_t new_src = 0;
    uint16_t new_handle = choose_input_handle(ch, prefer_legacy, &new_src);
    if (!new_handle) {
        char dbg[96];
        snprintf(dbg, sizeof(dbg), "inputsrc ch=%d mode=%s pending (fd2=0x%04x legacy=0x%04x)",
                 ch, mode_s, s_ch[ch].fd2_handle, s_ch[ch].legacy_handle);
        out_debug(dbg);
        return;
    }

    // Retarget which stream we forward.  Do NOT disable the old handle's CCCD: for the GCN we
    // deliberately keep EVERY SW2 notify CCCD enabled (see enable_notifications), and other
    // controllers keep FD2 enabled — disabling here would fight that and can silently kill input.
    // Register the new handle (idempotent) as a safety net for a switch to a not-yet-enabled char;
    // for non-GCN, REG_FOR_NOTIFY_EVT then writes its CCCD. (Host no longer calls this; kept for
    // backward compatibility.)
    if (s_ch[ch].input_handle != new_handle)
        esp_ble_gattc_register_for_notify(s_ch[ch].gattc_if, s_ch[ch].bda, new_handle);
    s_ch[ch].input_handle = new_handle;
    s_ch[ch].input_src = new_src;

    char dbg[128];
    snprintf(dbg, sizeof(dbg), "inputsrc ch=%d mode=%s input=0x%04x(src=%u prefer_legacy=%d)",
             ch, mode_s, s_ch[ch].input_handle, s_ch[ch].input_src, s_ch[ch].prefer_legacy);
    out_debug(dbg);
}
// Steady-state interval policy.  This controller CANNOT sustain two 7.5ms links plus a
// third, so: 3+ established links all run at 15ms (itvl=12); with <=2 links everyone runs
// at 7.5ms (itvl=6).  Called after a link becomes ready and after a disconnect.  Bails
// while a connection is being established (the temporary widen owns that window) so it
// never fights the setup.  Each link's itvl is updated BEFORE the request so a failed
// request is not retried (no loop).  Links that fast_poll() moved to 5 ms are left there
// while no more than fast_limit() are connected, and so are links that multi_poll()
// moved to 7.5, 10 or 30 ms.
static void reconcile_intervals(void) {
    if (s_pending_conn >= 0 || s_widened_mask) return;
    for (int i = 0; i < MAX_CH; i++) if (s_ch[i].connecting) return;
    int ready = 0;
    for (int i = 0; i < MAX_CH; i++) if (s_ch[i].used && s_ch[i].ready) ready++;
    uint16_t target = (ready >= 3) ? 12 : 6;
    for (int i = 0; i < MAX_CH; i++) {
        if (s_ch[i].itvl == ITVL_FAST) {
            if (ready <= fast_limit()) continue;
            s_ch[i].fast_active = false;
        }
        if (ready == 3 && s_three_ok && s_ch[i].itvl == ITVL_NORMAL) continue;
        if (s_ch[i].itvl == ITVL_FOUR || s_ch[i].itvl == ITVL_STEP) continue;   // see change_step()
        if (s_ch[i].used && s_ch[i].ready && s_ch[i].itvl != target) {
            s_ch[i].itvl = target;
            esp_ble_conn_update_params_t cp = {0};
            memcpy(cp.bda, s_ch[i].bda, sizeof(esp_bd_addr_t));
            cp.min_int = target; cp.max_int = target; cp.latency = 0; cp.timeout = 400;
            esp_ble_gap_update_conn_params(&cp);
        }
    }
    char d[48]; snprintf(d, sizeof(d), "reconcile: %d links -> itvl=%d", ready, target);
    out_debug(d);
}
// Changing between 5 and 7.5 ms with two links goes through 15 ms.  The controller may apply a
// new start one old interval late.  15 ms is a multiple of both, so the links stay apart; with a
// direct change they can end up at the same start and take turns.
// Give up on 5 ms: all links return to 7.5 ms.  Alone, the controller is to blame and stays
// there; with two links only sharing 5 ms is ruled out, until every controller has disconnected.
static void fast_fall_back(int ch, const char *why, unsigned hz) {
    int links = live_count();
    if (links > 1) fast_too_many(links);
    else bda_mark_slow(s_ch[ch].bda);
    for (int i = 0; i < MAX_CH; i++) {
        if (!link_live(i) || s_ch[i].itvl != ITVL_FAST) continue;
        s_ch[i].fast_active = false;
        s_ch[i].fast_failed = false;
        s_ch[i].itvl = links > 1 ? 12 : ITVL_NORMAL;   // fast_poll() then goes on to 7.5 ms
        request_interval(i, s_ch[i].itvl);
    }
    s_fast_after = now_ms() + FAST_STEP_MS;
    char d[110];
    snprintf(d, sizeof(d), "fast ch=%d, %d links back to 7.5ms: %s (%u Hz)", ch, links, why, hz);
    out_debug(d);
}
// Next interval on the way from one to another.  A new start may be applied one old interval
// late, so the old interval has to be a multiple of the new one, or links end up on top of each
// other: 15 ms fits 5 and 7.5 ms; 30 ms fits all of them.
static uint16_t change_step(uint16_t from, uint16_t to) {
    if (from == to || from == ITVL_STEP) return to;
    if (from == ITVL_FOUR || to == ITVL_FOUR) return ITVL_STEP;
    return to;
}
// Three or more links.  They connect at 15 ms as before; once everything has settled, move them
// one after the other to 7.5 ms (three) or 10 ms (four), then measure the input rate.  If a
// request is refused or the rate is too low, that many links use 15 ms until every controller
// has disconnected.
static uint16_t multi_target(int links) {
    if (links == 3 && s_three_ok) return ITVL_NORMAL;
    if (links == 4 && s_four_ok) return ITVL_FOUR;
    return ITVL_LONG;
}
static void multi_fall_back(int ch, int links, const char *why, unsigned value) {
    if (links == 3) s_three_ok = false;
    if (links == 4) s_four_ok = false;
    s_multi_ch = -1;              // multi_poll() now moves them to 15 ms
    char d[110];
    snprintf(d, sizeof(d), "multi: ch=%d %s (%u), all %d links to 15ms", ch, why, value, links);
    out_debug(d);
}
static void multi_poll(uint32_t now, int links) {
    char d[96];
    uint16_t target = multi_target(links);
    int ch = s_multi_ch;
    if (ch >= 0) {                              // waiting for an answer
        if (!link_live(ch)) { s_multi_ch = -1; return; }
        bool ok = s_ch[ch].upd_done && s_ch[ch].upd_itvl == s_ch[ch].itvl;
        if (!s_ch[ch].upd_done && now - s_multi_since <= MULTI_WAIT_MS) return;
        s_multi_ch = -1;
        s_multi_since = now;
        if (!ok) {
            if (target == ITVL_LONG) s_ch[ch].itvl = ITVL_LONG;   // keep what it has, no retry
            else multi_fall_back(ch, links, s_ch[ch].upd_done ? "interval refused, status" : "no answer",
                                 s_ch[ch].upd_done ? s_ch[ch].upd_status : 0);
        }
        if (!ok || s_ch[ch].itvl == target) s_fast_after = now + FAST_STEP_MS;
        for (int i = 0; i < MAX_CH; i++) {
            s_ch[i].fast_win_start = 0;
            s_ch[i].fast_bad_windows = 0;
            s_ch[i].fast_logged = false;
        }
        return;
    }
    int next = -1;                              // finish a link that is halfway first
    for (int i = 0; i < MAX_CH; i++) {
        if (!link_live(i) || s_ch[i].itvl == target) continue;
        if (next < 0 || (s_ch[i].itvl == ITVL_STEP && s_ch[next].itvl != ITVL_STEP)) next = i;
    }
    if (next >= 0) {
        uint16_t itvl = change_step(s_ch[next].itvl, target);
        snprintf(d, sizeof(d), "multi: %d links, ch=%d itvl %u -> %u", links, next, s_ch[next].itvl, itvl);
        out_debug(d);
        s_ch[next].itvl = itvl;
        s_ch[next].fast_active = false;
        s_ch[next].fast_failed = false;
        s_ch[next].upd_done = false;
        s_multi_ch = next;
        s_multi_since = now;
        if (request_interval(next, itvl) != ESP_OK) {   // treated as refused at the next call
            s_ch[next].upd_status = 0xff;
            s_ch[next].upd_itvl = 0;
            s_ch[next].upd_done = true;
        }
        return;
    }
    if (target == ITVL_LONG) return;
    for (int i = 0; i < MAX_CH; i++) {          // all are at the target interval
        if (!link_live(i)) continue;
        uint32_t elapsed = now - s_ch[i].fast_win_start;
        if (s_ch[i].fast_win_start && elapsed < FAST_WINDOW_MS) continue;
        bool first = s_ch[i].fast_win_start == 0;
        unsigned hz = first ? 0 : (unsigned)((s_ch[i].rx_count - s_ch[i].fast_win_count) * 1000u / elapsed);
        s_ch[i].fast_win_start = now ? now : 1;
        s_ch[i].fast_win_count = s_ch[i].rx_count;
        if (first) continue;
        if (!s_ch[i].fast_logged) {
            s_ch[i].fast_logged = true;
            snprintf(d, sizeof(d), "multi: %d links, ch=%d itvl=%u input=%u Hz", links, i, target, hz);
            out_debug(d);
        }
        // Only decide soon after the change, never in the middle of a game.
        if (hz == 0 || hz >= MULTI_MIN_HZ || now - s_multi_since > FAST_JUDGE_MS) s_ch[i].fast_bad_windows = 0;
        else if (++s_ch[i].fast_bad_windows >= 2) { multi_fall_back(i, links, "low input rate, Hz", hz); return; }
    }
}
// 5 ms policy, run from cdc_task.  Upgrades settled links when at most fast_limit() are
// connected, then measures the real input rate and falls back if 5 ms brings nothing.
// Every controller model gets the same treatment.  While an M12 Pro runs its setup writes,
// all links stay at 7.5 ms; it may move to 5 ms once its own input stream has settled.
static void fast_poll(void) {
#if FAST_SUPPORTED
    uint32_t now = now_ms();
    int used;
    ch_count(&used, NULL);
    int ready = live_count();
    bool setup = link_in_setup(now);
    bool settled = !setup && !s_widened_mask && !s_disc_in_flight && !s_disc_mask &&
        (int32_t)(now - s_fast_after) >= 0;
    bool may_upgrade = settled && ready <= fast_limit();
    bool m12_setup = false, any_slow = false;   // one link that must stay slow keeps all slow
    for (int i = 0; i < MAX_CH; i++)
        if (link_live(i) && bda_is_slow(s_ch[i].bda)) any_slow = true;
    for (int i = 0; i < MAX_CH; i++)
        if (link_live(i) && s_ch[i].m12_step != M12_IDLE) m12_setup = true;
    if (m12_setup) fast_hold();   // restarts the settle time when the setup ends
    if (ready < 3) s_multi_ch = -1;
    else if (settled && !m12_setup) multi_poll(now, ready);
    bool pending = false;         // a 5 ms request is waiting for the controller's answer
    for (int i = 0; i < MAX_CH; i++)
        if (link_live(i) && s_ch[i].itvl == ITVL_FAST && !s_ch[i].fast_active) pending = true;
    if (s_fast_why && ready && !setup && !m12_setup && (int32_t)(now - s_fast_after) >= 0) {
        s_fast_why = false;
        char d[128];
        snprintf(d, sizeof(d), "fast check: used=%d ready=%d limit=%d slow=%d -> %s",
                 used, ready, fast_limit(), any_slow,
                 may_upgrade && !any_slow ? "5ms" : "no request");
        out_debug(d);
    }
    for (int i = 0; i < MAX_CH; i++) {
        if (!link_live(i)) continue;
        if (m12_setup) {
            if (s_ch[i].itvl == ITVL_FAST && ready == 1 && !setup) {
                s_ch[i].itvl = ITVL_NORMAL;
                s_ch[i].fast_active = false;
                s_ch[i].fast_failed = false;
                request_interval(i, ITVL_NORMAL);
            }
            continue;
        }
        if (s_ch[i].fast_failed) {
            char d[96];
            snprintf(d, sizeof(d), "fast ch=%d 5ms refused: status=0x%02x itvl=%u try=%u/%d",
                     i, s_ch[i].fast_status, s_ch[i].fast_got, s_ch[i].fast_tries + 1, FAST_TRIES);
            out_debug(d);
            if (++s_ch[i].fast_tries >= FAST_TRIES) { fast_fall_back(i, "refused", 0); break; }
            s_ch[i].fast_failed = false;
            s_ch[i].itvl = ITVL_NORMAL;
            s_fast_after = now + FAST_RETRY_MS;
            may_upgrade = false;
            continue;
        }
        if (s_ch[i].itvl != ITVL_FAST) {
            bool fast_ok = may_upgrade && !any_slow;
            uint16_t step = 0;              // an interval to use before, or instead of, 5 ms
            if (settled && ready <= 2) {
                if (s_ch[i].itvl == ITVL_FOUR) step = ITVL_STEP;
                else if (fast_ok && ready > 1 && s_ch[i].itvl == ITVL_NORMAL) step = ITVL_LONG;
                else if (!fast_ok && s_ch[i].itvl != ITVL_NORMAL) step = ITVL_NORMAL;
            }
            if (pending || !(fast_ok || step)) continue;
            may_upgrade = settled = false;  // one at a time: wait for this one's result first
            s_fast_after = now + FAST_STEP_MS;
            if (step) {
                s_ch[i].itvl = step;
                request_interval(i, step);
                break;
            }
            s_ch[i].itvl = ITVL_FAST;
            s_ch[i].fast_active = false;
            s_ch[i].fast_win_start = 0;
            s_ch[i].fast_bad_windows = 0;
            s_ch[i].fast_logged = false;
            s_fast_joined = now;            // judge the rate from here
            if (request_interval(i, ITVL_FAST) != ESP_OK) s_ch[i].fast_failed = true;
            continue;
        }
        if (!s_ch[i].fast_active) continue;
        if (s_ch[i].fast_win_start == 0) {
            s_ch[i].fast_win_start = now ? now : 1;
            s_ch[i].fast_win_count = s_ch[i].rx_count;
            continue;
        }
        uint32_t elapsed = now - s_ch[i].fast_win_start;
        if (elapsed < FAST_WINDOW_MS) continue;
        unsigned hz = (unsigned)((s_ch[i].rx_count - s_ch[i].fast_win_count) * 1000u / elapsed);
        s_ch[i].fast_win_start = now ? now : 1;
        s_ch[i].fast_win_count = s_ch[i].rx_count;
        if (!s_ch[i].fast_logged) {
            s_ch[i].fast_logged = true;
            char d[80];
            snprintf(d, sizeof(d), "fast ch=%d itvl=5ms input=%u Hz", i, hz);
            out_debug(d);
        }
        if (ready > 1 && (hz == 0 || now - s_fast_joined > FAST_JUDGE_MS)) {
            s_ch[i].fast_bad_windows = 0;   // never drop a controller in the middle of a game
            continue;
        }
        if (hz >= (ready > 1 ? FAST_SHARED_MIN_HZ : FAST_MIN_HZ)) s_ch[i].fast_bad_windows = 0;
        else if (++s_ch[i].fast_bad_windows >= 2) { fast_fall_back(i, "low input rate", hz); break; }
    }
#endif
}
static void restore_widened_links(void);   // forward decl (defined just below)
// Open the pending connection (s_pending_conn).  Scan must already be stopped.  Called
// from SCAN_STOP_COMPLETE_EVT (immediate, 1st/2nd link) and from cdc_task (deferred
// 3rd-link case, after the existing links were widened to 15ms and that has settled).
static void open_pending_conn(void) {
    int ch = s_pending_conn;
    if (ch < 0) return;
    s_pending_conn = -1;
    s_conn_open_after = 0;
    if (!s_ch[ch].used) return;   // slot was cleared meanwhile (e.g. ble disconnect)

    int other_ready = 0;
    for (int i = 0; i < MAX_CH; i++)
        if (i != ch && s_ch[i].used && s_ch[i].ready) other_ready++;

    // 3rd+ link connects at 15ms (itvl=12); multi_poll() shortens it later.
    // (enh_open + ce_len does NOT work on this chip — see v0.12.16; plain gattc_open.)
    s_ch[ch].itvl = open_fast(ch) && !s_widened_mask ? ITVL_FAST : other_ready >= 2 ? 12 : ITVL_NORMAL;
    esp_err_t pc = esp_ble_gap_set_prefer_conn_params(s_ch[ch].bda,
                        s_ch[ch].itvl, s_ch[ch].itvl, 0, 400);
    s_ch[ch].open_sent = true;
    esp_err_t oc = esp_ble_gattc_open(s_ch[ch].gattc_if, s_ch[ch].bda,
                        s_ch[ch].addr_type, true);
    int u1, r1; ch_count(&u1, &r1);
    char dbg[150];
    snprintf(dbg, sizeof(dbg),
        "open ch=%d itvl=%d type=%d set_prefer=%s gattc_open=%s (used=%d ready=%d other_ready=%d widened=0x%02x)",
        ch, s_ch[ch].itvl, s_ch[ch].addr_type,
        esp_err_to_name(pc), esp_err_to_name(oc), u1, r1, other_ready, s_widened_mask);
    out_debug(dbg);

    // If the open failed to even start, there will be no OPEN/DISCONNECT event to
    // restore from — undo the widen now so the existing links aren't left at 15ms.
    if (oc != ESP_OK) {
        esp_gatt_if_t keep = s_ch[ch].gattc_if;
        memset(&s_ch[ch], 0, sizeof(s_ch[ch]));
        s_ch[ch].gattc_if = keep;
        restore_widened_links();
        if (s_scan_mode) s_resume_scan = true;
    }
}
// End the temporary widen (3rd-link setup window) and apply the steady-state interval
// policy.  On SUCCESS (now 3 links) reconcile keeps everyone at 15ms; on ABORT (back to
// <=2 links) reconcile restores everyone to 7.5ms.  Single source of truth = reconcile.
static void restore_widened_links(void) {
    s_widened_mask = 0;
    reconcile_intervals();
}
static void do_disc(char *args) {
    int ch = atoi(args);
    if (ch >= 0 && ch < MAX_CH && s_ch[ch].used) {
        portENTER_CRITICAL(&s_disc_mux);
        s_disc_mask |= (1u << ch);
        portEXIT_CRITICAL(&s_disc_mux);
        kick_disc_queue();
    }
}
static void do_disc_all(void) {  // "ble disconnect": drop every live link (clear stale state)
    // If the scan was stopped for a pending conn but gattc_open hasn't fired yet, cancel it
    // so SCAN_STOP_COMPLETE doesn't open a connection we're about to discard anyway.
    if (s_pending_conn >= 0) {
        int pc = s_pending_conn; s_pending_conn = -1;
        esp_gatt_if_t keep = s_ch[pc].gattc_if;
        memset(&s_ch[pc], 0, sizeof(s_ch[pc]));
        s_ch[pc].gattc_if = keep;
    }
    // Enqueue every live channel for sequential disconnection.
    // Do NOT call gap_disconnect here — parallel disconnects corrupt the BLE
    // controller's HCI state and cause crashes (status=133 flooding → assert).
    // Scanning will resume automatically once the queue drains.
    s_resume_scan = false;  // kick_disc_queue will set this when done
    for (int i = 0; i < MAX_CH; i++) rumble_shadow_deactivate(i);
    portENTER_CRITICAL(&s_disc_mux);
    for (int i = 0; i < MAX_CH; i++)
        if (s_ch[i].used) s_disc_mask |= (1u << i);
    portEXIT_CRITICAL(&s_disc_mux);
    kick_disc_queue();  // start first disconnect; rest follow via DISCONNECT_EVT
}
static void do_wr(char *args) {  // wr <ch> <c|r> <hex>
    char *save = NULL;
    char *ch_s = strtok_r(args, " ", &save);
    char *k_s  = strtok_r(NULL, " ", &save);
    char *h_s  = strtok_r(NULL, " ", &save);
    if (!ch_s || !k_s || !h_s) return;
    int ch = atoi(ch_s);
    if (ch < 0 || ch >= MAX_CH || !s_ch[ch].used) return;
    uint8_t buf[96]; size_t len = parse_hex(h_s, buf, sizeof(buf));
    if (len == 0) return;
    uint16_t handle = (k_s[0] == 'c') ? s_ch[ch].cmd_handle : s_ch[ch].rumble_handle;
    if (handle == 0) return;
    if (k_s[0] == 'r') rumble_shadow_deactivate(ch);
    esp_ble_gattc_write_char(s_ch[ch].gattc_if, s_ch[ch].conn_id, handle, len, buf,
                             ESP_GATT_WRITE_TYPE_NO_RSP, ESP_GATT_AUTH_REQ_NONE);
}
static void do_rs(char *args) {  // rs <ch> <hex>
    char *save = NULL;
    char *ch_s = strtok_r(args, " ", &save);
    char *h_s  = strtok_r(NULL, " ", &save);
    if (!ch_s || !h_s) return;
    int ch = atoi(ch_s);
    if (ch < 0 || ch >= MAX_CH || !s_ch[ch].used || s_ch[ch].rumble_handle == 0) return;
    
    uint8_t data[64];
    size_t len = parse_hex(h_s, data, sizeof(data));
    if (len == 0) return;

    portENTER_CRITICAL(&s_rumble_mux);
    rumble_shadow_t *slot = &s_rumble_shadow[ch];
    memcpy(slot->data, data, len);
    slot->len = len;
    slot->generation++;
    slot->active = true;
    slot->dirty = true;
    portEXIT_CRITICAL(&s_rumble_mux);
    if (s_rumble_task_h) xTaskNotifyGive(s_rumble_task_h);
}
static void do_rd(char *args) {  // rd <ch> <hex> (immediate, non-Audio path)
    char *save = NULL;
    char *ch_s = strtok_r(args, " ", &save);
    char *h_s  = strtok_r(NULL, " ", &save);
    if (!ch_s || !h_s) return;
    int ch = atoi(ch_s);
    if (ch < 0 || ch >= MAX_CH || !s_ch[ch].used || s_ch[ch].rumble_handle == 0) return;
    uint8_t buf[64];
    size_t len = parse_hex(h_s, buf, sizeof(buf));
    if (len == 0) return;
    rumble_shadow_deactivate(ch);
    esp_ble_gattc_write_char(s_ch[ch].gattc_if, s_ch[ch].conn_id,
                             s_ch[ch].rumble_handle, len, buf,
                             ESP_GATT_WRITE_TYPE_NO_RSP, ESP_GATT_AUTH_REQ_NONE);
}
static void wr_one(int ch, char kind, const uint8_t *buf, size_t len) {
    if (ch < 0 || ch >= MAX_CH || !s_ch[ch].used || len == 0) return;
    uint16_t handle = (kind == 'c') ? s_ch[ch].cmd_handle : s_ch[ch].rumble_handle;
    if (handle == 0) return;
    esp_ble_gattc_write_char(s_ch[ch].gattc_if, s_ch[ch].conn_id, handle, len, (uint8_t *)buf,
                             ESP_GATT_WRITE_TYPE_NO_RSP, ESP_GATT_AUTH_REQ_NONE);
}
static void do_wrpair(char *args) {  // wrpair <ch_l> <ch_r> <kind> <hex_l> <hex_r>
    char *s = NULL;
    char *cl = strtok_r(args, " ", &s), *cr = strtok_r(NULL, " ", &s);
    char *k  = strtok_r(NULL, " ", &s);
    char *hl = strtok_r(NULL, " ", &s), *hr = strtok_r(NULL, " ", &s);
    if (!cl || !cr || !k || !hl || !hr) return;
    uint8_t bl[96], br[96];
    wr_one(atoi(cl), k[0], bl, parse_hex(hl, bl, sizeof(bl)));
    wr_one(atoi(cr), k[0], br, parse_hex(hr, br, sizeof(br)));
}
static void do_m12(char *args);   // Mobapad M12 Pro setup (defined with the GATT helpers)
static void handle_command(char *cmd) {
    if (strncmp(cmd, "status", 6) == 0)         { s_request_status = true; }
    else if (strcmp(cmd, "heartbeat") == 0)     {
        s_host_lease_armed = true;
        s_last_heartbeat_ms = now_ms();
    }
    else if (strcmp(cmd, "host shutdown") == 0) {
        s_scan_mode = false;
        s_resume_scan = false;
        esp_ble_gap_stop_scanning();
        s_host_lease_armed = false;
        s_shutdown_ack_pending = true;
        do_disc_all();
    }
    else if (strncmp(cmd, "scan on", 7) == 0)   {
        // The host sends "scan on" right after "disc <ch>" to re-arm detection.  Never
        // start the scan synchronously here: a gap_disconnect issued by do_disc is still
        // in flight on the HCI path and starting a scan on top of it collides and
        // silently drops the disconnect (symptom: the controller you asked to disconnect
        // stays connected while an unrelated link drops).  Defer to cdc_task, which only
        // resumes once GAP is quiet and no disconnect is in flight.
        s_scan_mode = true;
        if (now_ms() >= s_gap_busy_until && !s_disc_in_flight && s_disc_mask == 0) {
            s_resume_scan = false;
            esp_ble_gap_start_scanning(0);
        } else {
            s_resume_scan = true;
        }
    }
    else if (strncmp(cmd, "scan off", 8) == 0)  { s_scan_mode = false; s_resume_scan = false; esp_ble_gap_stop_scanning(); }
    else if (strncmp(cmd, "ble disconnect", 14) == 0) { do_disc_all(); }
    else if (strncmp(cmd, "auto", 4) == 0)      { /* host-driven conn only */ }
    else if (strncmp(cmd, "conn ", 5) == 0)     { do_conn(cmd + 5); }
    else if (strncmp(cmd, "inputsrc ", 9) == 0) { do_inputsrc(cmd + 9); }
    else if (strncmp(cmd, "m12 ", 4) == 0)      { do_m12(cmd + 4); }
    else if (strncmp(cmd, "disc ", 5) == 0)     { do_disc(cmd + 5); }
    else if (strncmp(cmd, "wrpair ", 7) == 0)   { do_wrpair(cmd + 7); }
    else if (strncmp(cmd, "wr ", 3) == 0)       { do_wr(cmd + 3); }
    else if (strncmp(cmd, "rd ", 3) == 0)       { do_rd(cmd + 3); }
    else if (strncmp(cmd, "rs ", 3) == 0)       { do_rs(cmd + 3); }
}

void tinyusb_cdc_rx_callback(int itf, cdcacm_event_t *event) {
    if (event->type != CDC_EVENT_RX) return;
    uint8_t tmp[128]; size_t n = 0;
    if (tinyusb_cdcacm_read(itf, tmp, sizeof(tmp), &n) != ESP_OK || n == 0) return;
    for (size_t i = 0; i < n; i++) {
        char c = (char)tmp[i];
        if (c == '\r') continue;
        if (c == '\n') {
            s_rx_buf[s_rx_len] = '\0';
            if (s_rx_len > 0 && s_cmd_queue) {
                line_t L; strncpy(L.text, s_rx_buf, sizeof(L.text) - 1); L.text[sizeof(L.text)-1] = '\0';
                xQueueSend(s_cmd_queue, &L, 0);
            }
            s_rx_len = 0;
        } else if (s_rx_len < (int)sizeof(s_rx_buf) - 1) {
            s_rx_buf[s_rx_len++] = c;
        }
    }
}

static void tinyusb_cdc_line_state_callback(int itf, cdcacm_event_t *event) {
    (void)itf;
    if (event->type != CDC_EVENT_LINE_STATE_CHANGED) return;
    s_dtr_present = event->line_state_changed_data.dtr;
    if (s_dtr_present) {
        s_dtr_lost_ms = 0;
    } else {
        s_dtr_lost_ms = now_ms();
    }
}
static void cdc_task(void *arg) {
    (void)arg;
    for (;;) {
        uint32_t now = now_ms();
        bool heartbeat_expired = s_host_lease_armed &&
            (int32_t)(now - s_last_heartbeat_ms) >= HOST_LEASE_TIMEOUT_MS;
        bool dtr_expired = s_host_lease_armed && !s_dtr_present && s_dtr_lost_ms != 0 &&
            (int32_t)(now - s_dtr_lost_ms) >= DTR_LOSS_DEBOUNCE_MS;
        if (heartbeat_expired || dtr_expired) {
            s_host_lease_armed = false;
            s_scan_mode = false;
            s_resume_scan = false;
            esp_ble_gap_stop_scanning();
            do_disc_all();
        }
        if (s_request_status) { s_request_status = false; send_status_response(); }
        // Deferred 3rd-link open: the existing links were widened to 15ms in do_conn;
        // open the 3rd once that has settled (scan is already stopped by then).
        if (s_pending_conn >= 0 && s_conn_open_after != 0 && now_ms() >= s_conn_open_after)
            open_pending_conn();
        // Deferred scan resume: only once the GAP bus is quiet, no open is pending, and
        // no channel is mid-connect — so it never pre-empts an in-flight disconnect/open.
        if (s_resume_scan && s_scan_mode && s_pending_conn < 0 && now_ms() >= s_gap_busy_until) {
            bool connecting = false;
            for (int i = 0; i < MAX_CH; i++) if (s_ch[i].connecting) connecting = true;
            if (!connecting) { s_resume_scan = false; esp_ble_gap_start_scanning(0); }
        }
        // Safety net: if a DISCONNECT_EVT was missed (very rare), retry the queue
        // so a stuck disconnect doesn't wedge the bridge until replug.
        if (!s_disc_in_flight && s_disc_mask && now_ms() >= s_gap_busy_until)
            kick_disc_queue();
        if (s_shutdown_ack_pending && !s_disc_in_flight && s_disc_mask == 0 &&
                ch_active_mask() == 0) {
            s_shutdown_ack_pending = false;
            send_json("{\"cmd\":\"shutdown_ack\",\"ble_channels\":0}\n");
        }
        plan_report();
        fast_poll();
        in_report_t ack;
        if (xQueueReceive(s_ack_queue, &ack, 0) == pdTRUE) send_report_frame(ack.ch, ack.data, ack.len, true);
        in_report_t ntf;
        // The GameCube path queues every notify characteristic, so drain several per pass.
        for (int n = 0; n < 8 && xQueueReceive(s_notify_queue, &ntf, 0) == pdTRUE; n++) send_notify_handle_frame(ntf.ch, ntf.handle, ntf.data, ntf.len);
        line_t out;
        if (xQueueReceive(s_out_queue, &out, 0) == pdTRUE) safe_cdc_write((const uint8_t *)out.text, strlen(out.text));
        line_t L;
        if (xQueueReceive(s_cmd_queue, &L, pdMS_TO_TICKS(1)) == pdTRUE) handle_command(L.text);
        for (int i = 0; i < MAX_CH; i++) {
            in_report_t r; bool dirty = false;
            portENTER_CRITICAL(&s_in_mux);
            if (s_in_dirty[i]) { r = s_in_shadow[i]; s_in_dirty[i] = false; dirty = true; }
            portEXIT_CRITICAL(&s_in_mux);
            if (dirty) {
                if (r.handle) send_notify_handle_frame(r.ch, r.handle, r.data, r.len);
                else send_report_frame(r.ch, r.data, r.len, false);
            }
        }
    }
}

// --- GATT discovery helpers ---
static void match_and_store_char(int ch, const esp_bt_uuid_t *uuid, uint16_t val_handle) {
    // Record both input notify characteristics; the actual input_handle is chosen in
    // SEARCH_CMPL_EVT once discovery is complete (order-independent).
    // FD2 (ab7de9be…, handle 0x000A, Input Report 0x05) is the canonical Switch 2 input
    // stream for the Pro 2 / Joy-Cons.  The NSO GameCube controller is the exception: its
    // usable report is Input Report 0x0A on its own model-specific char (8261cba1…, handle
    // 0x000E).  Parsing FD2 (0x05) with the GCN 0x0A byte layout puts the right stick on the
    // trigger byte and reads non-IMU bytes as gyro.  So when the GCN char is present we store
    // it as the input source and auto-prefer it (prefer_legacy) — matching what the WinRT path
    // does implicitly by subscribing to every notify char in the SW2 service.
    // NOTE: 7492866c… (UUID_NOTIFY_LEGACY) is the *Pro Controller's* 0x000E char, not the
    // GameCube's; it is stored here only for completeness and never auto-preferred.
    if (memcmp(uuid, &UUID_NOTIFY_FD2, sizeof(*uuid)) == 0)         s_ch[ch].fd2_handle = val_handle;
    else if (memcmp(uuid, &UUID_NOTIFY_GC, sizeof(*uuid)) == 0) {
        s_ch[ch].legacy_handle = val_handle;   // GCN model-specific input (Input Report 0x0A)
        s_ch[ch].prefer_legacy = true;         // the generic FD2 (0x05) is the wrong layout for the GCN
    }
    else if (memcmp(uuid, &UUID_NOTIFY_LEGACY, sizeof(*uuid)) == 0) s_ch[ch].legacy_handle = val_handle;
    else if (memcmp(uuid, &UUID_ACK, sizeof(*uuid)) == 0)      s_ch[ch].ack_handle = val_handle;
    else if (memcmp(uuid, &UUID_CMD, sizeof(*uuid)) == 0)      s_ch[ch].cmd_handle = val_handle;
    else if (memcmp(uuid, &UUID_RUMBLE_PRO, sizeof(*uuid)) == 0 ||
             memcmp(uuid, &UUID_RUMBLE_JOYCON_R, sizeof(*uuid)) == 0 ||
             memcmp(uuid, &UUID_RUMBLE_JOYCON_L, sizeof(*uuid)) == 0) s_ch[ch].rumble_handle = val_handle;
}
// Record a SW2-service NOTIFY characteristic handle for the GCN "enable all CCCDs" pass.
static void note_notify_handle(int ch, uint16_t handle) {
    if (handle == 0) return;
    for (int i = 0; i < s_ch[ch].notify_count; i++)
        if (s_ch[ch].notify_handles[i] == handle) return;   // dedup
    const uint8_t cap = (uint8_t)(sizeof(s_ch[ch].notify_handles) / sizeof(s_ch[ch].notify_handles[0]));
    if (s_ch[ch].notify_count >= cap) { out_debug("notify_handles full; SW2 notify char dropped"); return; }
    s_ch[ch].notify_handles[s_ch[ch].notify_count++] = handle;
}

static bool gcn_required_cccd(int ch, uint16_t handle) {
    return handle == s_ch[ch].input_handle || handle == s_ch[ch].ack_handle;
}

static void fail_gcn_ready(int ch, uint16_t handle, const char *reason) {
    char dbg[112];
    snprintf(dbg, sizeof(dbg),
             "GCN GATT ready failed ch=%d handle=0x%04x reason=%s",
             ch, handle, reason);
    out_debug(dbg);
    s_ch[ch].cccd_draining = false;
    portENTER_CRITICAL(&s_disc_mux);
    s_disc_mask |= (1u << ch);
    portEXIT_CRITICAL(&s_disc_mux);
    kick_disc_queue();
}
// Record a Mobapad M12 Pro characteristic.  Returns true when it is one of them.
static bool m12_match_char(int ch, const esp_gattc_char_elem_t *e) {
    if (memcmp(&e->uuid, &UUID_M12_NATIVE_L, sizeof(e->uuid)) == 0) {
        s_ch[ch].m12_native_l = e->char_handle; return true;
    }
    if (memcmp(&e->uuid, &UUID_M12_NATIVE_R, sizeof(e->uuid)) == 0) {
        s_ch[ch].m12_native_r = e->char_handle; return true;
    }
    if (memcmp(&e->uuid, &UUID_M12_SESSION_CHAR, sizeof(e->uuid)) == 0) {
        s_ch[ch].m12_session_handle = e->char_handle;
        s_ch[ch].m12_session_rsp = (e->properties & ESP_GATT_CHAR_PROP_BIT_WRITE) != 0;
        return true;
    }
    return false;
}
static void scan_service_chars(int ch, uint16_t start, uint16_t end, bool is_sw2,
                               const esp_bt_uuid_t *svc_uuid) {
    uint16_t count = 0;
    if (esp_ble_gattc_get_attr_count(s_ch[ch].gattc_if, s_ch[ch].conn_id, ESP_GATT_DB_CHARACTERISTIC,
                                     start, end, 0, &count) != ESP_OK || count == 0) return;
    esp_gattc_char_elem_t *elems = calloc(count, sizeof(esp_gattc_char_elem_t));
    if (!elems) return;
    uint16_t got = count;
    if (esp_ble_gattc_get_all_char(s_ch[ch].gattc_if, s_ch[ch].conn_id, start, end, elems, &got, 0) == ESP_OK)
        for (int i = 0; i < got; i++) {
            match_and_store_char(ch, &elems[i].uuid, elems[i].char_handle);
            // M12 chars are published to the host from whatever service holds them,
            // so the host's GATT view (MockService) can see them like WinRT does.
            bool is_m12 = m12_match_char(ch, &elems[i]);
            if (is_sw2 || is_m12) {
                char uuid_s[40];
                char svc_s[40];
                char props[8];
                int pi = 0;
                uuid_to_str(&elems[i].uuid, uuid_s, sizeof(uuid_s));
                uuid_to_str(svc_uuid, svc_s, sizeof(svc_s));
                if (elems[i].properties & ESP_GATT_CHAR_PROP_BIT_NOTIFY) props[pi++] = 'n';
                if (elems[i].properties & ESP_GATT_CHAR_PROP_BIT_WRITE_NR) props[pi++] = 'w';
                if (elems[i].properties & ESP_GATT_CHAR_PROP_BIT_WRITE) props[pi++] = 'W';
                if (elems[i].properties & ESP_GATT_CHAR_PROP_BIT_READ) props[pi++] = 'r';
                props[pi] = '\0';

                char msg[220];
                snprintf(msg, sizeof(msg),
                         "{\"cmd\":\"gatt_char\",\"channel\":%d,\"service\":\"%s\",\"handle\":%u,\"uuid\":\"%s\",\"props\":\"%s\"}\n",
                         ch, svc_s, elems[i].char_handle, uuid_s, props);
                out_json(msg);

                if (is_sw2 && (elems[i].properties & ESP_GATT_CHAR_PROP_BIT_NOTIFY))
                    note_notify_handle(ch, elems[i].char_handle);
            }
        }
    free(elems);
}
// Write the next pending CCCD in the GCN notify list, one at a time.  Each completion
// (WRITE_DESCR_EVT) advances to the next, so we never issue back-to-back descriptor writes.
static void cccd_drain_step(int ch) {
    while (s_ch[ch].cccd_idx < s_ch[ch].notify_count) {
        uint16_t handle = s_ch[ch].notify_handles[s_ch[ch].cccd_idx];
        if (write_cccd_value(ch, handle, true)) return;

        if (gcn_required_cccd(ch, handle)) {
            if (++s_ch[ch].cccd_retry < 3) continue;
            fail_gcn_ready(ch, handle, "cccd_write_not_queued");
            return;
        }

        char dbg[96];
        snprintf(dbg, sizeof(dbg), "GCN CCCD drain skipped ch=%d handle=0x%04x idx=%u/%u",
                 ch, handle, s_ch[ch].cccd_idx, s_ch[ch].notify_count);
        out_debug(dbg);
        s_ch[ch].cccd_idx++;
        s_ch[ch].cccd_retry = 0;
    }
    s_ch[ch].cccd_draining = false;
}
// Begin CCCD-enabling every collected SW2 notify char (GCN).  input_handle is moved to the
// front so the input stream is enabled first.
static void start_cccd_drain(int ch) {
    for (int i = 1; i < s_ch[ch].notify_count; i++) {
        if (s_ch[ch].notify_handles[i] == s_ch[ch].input_handle) {
            uint16_t t = s_ch[ch].notify_handles[0];
            s_ch[ch].notify_handles[0] = s_ch[ch].notify_handles[i];
            s_ch[ch].notify_handles[i] = t;
            break;
        }
    }
    s_ch[ch].cccd_idx = 0;
    s_ch[ch].cccd_retry = 0;
    s_ch[ch].cccd_draining = true;
    cccd_drain_step(ch);
}
// True for a GameCube channel that uses the "enable every SW2 notify CCCD" path.
static inline bool ch_uses_notify_all(int ch) {
    return s_ch[ch].prefer_legacy && s_ch[ch].notify_count > 0;
}
static void enable_notifications(int ch) {
    if (ch_uses_notify_all(ch)) {
        bool input_found = false, ack_found = false;
        for (int i = 0; i < s_ch[ch].notify_count; i++) {
            input_found |= s_ch[ch].notify_handles[i] == s_ch[ch].input_handle;
            ack_found |= s_ch[ch].notify_handles[i] == s_ch[ch].ack_handle;
        }
        if (!s_ch[ch].input_handle || !s_ch[ch].ack_handle || !input_found || !ack_found) {
            fail_gcn_ready(ch, 0, "required_notify_missing");
            return;
        }
        // GameCube: register for notify on EVERY SW2 notify char (input, ack, and any
        // model-specific/extra input chars), matching the WinRT GCN subscription.  Then the
        // sequential drain writes each CCCD in turn.  NOTIFY_EVT still forwards only
        // input_handle, so the extra streams never reach the host parser.
        for (int i = 0; i < s_ch[ch].notify_count; i++)
            esp_ble_gattc_register_for_notify(s_ch[ch].gattc_if, s_ch[ch].bda, s_ch[ch].notify_handles[i]);
        start_cccd_drain(ch);
        return;
    }
    if (s_ch[ch].ack_handle)   esp_ble_gattc_register_for_notify(s_ch[ch].gattc_if, s_ch[ch].bda, s_ch[ch].ack_handle);
    if (s_ch[ch].input_handle) esp_ble_gattc_register_for_notify(s_ch[ch].gattc_if, s_ch[ch].bda, s_ch[ch].input_handle);
}

static void publish_channel_ready(int ch, const char *event_name) {
    if (s_ch[ch].ready) return;
    fast_hold();
    s_fast_joined = now_ms();
    if (s_ch[ch].itvl == ITVL_FAST) s_fast_open_fails = 0;
    for (int i = 0; i < MAX_CH; i++) {   // measure again with the new number of links
        s_ch[i].fast_win_start = 0;
        s_ch[i].fast_bad_windows = 0;
        s_ch[i].fast_logged = false;
    }
    s_ch[ch].ready = true;
    {   // Update interval only after the required notification path is usable.
        uint16_t itvl = s_ch[ch].itvl ? s_ch[ch].itvl : 6;
        esp_ble_conn_update_params_t cp = {0};
        memcpy(cp.bda, s_ch[ch].bda, sizeof(esp_bd_addr_t));
        cp.min_int = itvl; cp.max_int = itvl; cp.latency = 0; cp.timeout = 400;
        esp_ble_gap_update_conn_params(&cp);
    }
    char b[112];
    snprintf(b, sizeof(b),
        "{\"cmd\":\"%s\",\"channel\":%d,\"mac\":\"%02X:%02X:%02X:%02X:%02X:%02X\"}\n",
        event_name, ch, s_ch[ch].bda[0],s_ch[ch].bda[1],s_ch[ch].bda[2],
        s_ch[ch].bda[3],s_ch[ch].bda[4],s_ch[ch].bda[5]);
    out_json(b);
    restore_widened_links();
    if (s_scan_mode) s_resume_scan = true;
}

// --- Mobapad M12 Pro setup (host-driven, see do_m12) ---
static uint16_t descr_handle(int ch, uint16_t char_handle, esp_bt_uuid_t uuid) {
    if (char_handle == 0) return 0;
    esp_gattc_descr_elem_t descr;
    uint16_t got = 1;
    if (esp_ble_gattc_get_descr_by_char_handle(s_ch[ch].gattc_if, s_ch[ch].conn_id, char_handle,
                                                uuid, &descr, &got) == ESP_OK && got > 0)
        return descr.handle;
    return 0;
}
static void m12_report(int ch, const char *stage, bool ok, const char *reason) {
    char b[200];
    snprintf(b, sizeof(b),
        "{\"cmd\":\"m12\",\"channel\":%d,\"stage\":\"%s\",\"ok\":%d,\"warn\":%u,"
        "\"input\":%u,\"session\":%u,\"reason\":\"%s\"}\n",
        ch, stage, ok ? 1 : 0, (unsigned)s_ch[ch].m12_warn, (unsigned)s_ch[ch].input_handle,
        (unsigned)s_ch[ch].m12_session_handle, reason ? reason : "");
    out_json(b);
}
static void m12_fail(int ch, const char *stage, const char *reason) {
    s_ch[ch].m12_step = M12_IDLE;
    s_ch[ch].m12_wait_handle = 0;
    m12_report(ch, stage, false, reason);
}
static bool m12_write_descr(int ch, uint16_t dh, uint8_t b0, uint8_t b1) {
    uint8_t v[2] = { b0, b1 };
    s_ch[ch].m12_wait_handle = dh;
    if (esp_ble_gattc_write_char_descr(s_ch[ch].gattc_if, s_ch[ch].conn_id, dh, sizeof(v), v,
                                       ESP_GATT_WRITE_TYPE_RSP, ESP_GATT_AUTH_REQ_NONE) == ESP_OK)
        return true;
    s_ch[ch].m12_wait_handle = 0;
    return false;
}
// Issue the GATT write of the current step.  A step with nothing to do (or whose write
// cannot be queued) records a warning where the WinRT path would just log, and moves on.
static void m12_run(int ch) {
    channel_t *c = &s_ch[ch];
    for (;;) {
        switch (c->m12_step) {
        case M12_FD2_OFF: {
            uint16_t dh = descr_handle(ch, c->fd2_handle, UUID_CCCD);
            if (dh && m12_write_descr(ch, dh, 0x00, 0x00)) return;
            if (dh) c->m12_warn |= M12_WARN_FD2_OFF;
            c->m12_step = M12_SESSION;
            continue;
        }
        case M12_SESSION: {
            if (c->m12_session_handle) {
                uint8_t v[2] = { 0x01, 0x00 };
                c->m12_wait_handle = c->m12_session_handle;
                if (esp_ble_gattc_write_char(c->gattc_if, c->conn_id, c->m12_session_handle,
                        sizeof(v), v,
                        c->m12_session_rsp ? ESP_GATT_WRITE_TYPE_RSP : ESP_GATT_WRITE_TYPE_NO_RSP,
                        ESP_GATT_AUTH_REQ_NONE) == ESP_OK)
                    return;
                c->m12_warn |= M12_WARN_SESSION_WRITE;
            }
            // WinRT skips the session write silently when the char is absent.
            c->m12_step = M12_IDLE;
            c->m12_wait_handle = 0;
            m12_report(ch, "session", true, c->m12_session_handle ? "" : "no_session_char");
            return;
        }
        case M12_NATIVE_DESC: {
            uint16_t dh = descr_handle(ch, c->m12_native, UUID_M12_ENABLE_DESC);
            if (dh && m12_write_descr(ch, dh, 0x85, 0x00)) return;
            c->m12_warn |= dh ? M12_WARN_DESC_WRITE : M12_WARN_NO_DESC;
            c->m12_step = M12_NATIVE_CCCD;
            continue;
        }
        case M12_NATIVE_CCCD: {
            uint16_t dh = descr_handle(ch, c->m12_native, UUID_CCCD);
            if (dh && m12_write_descr(ch, dh, 0x01, 0x00)) return;
            m12_fail(ch, "native", dh ? "cccd_write_not_queued" : "no_cccd");
            return;
        }
        default:
            return;
        }
    }
}
// Completion of the in-flight M12 write (WRITE_CHAR_EVT / WRITE_DESCR_EVT).
static void m12_write_done(int ch, esp_gatt_status_t status) {
    channel_t *c = &s_ch[ch];
    c->m12_wait_handle = 0;
    switch (c->m12_step) {
    case M12_FD2_OFF:
        if (status != ESP_GATT_OK) c->m12_warn |= M12_WARN_FD2_OFF;
        c->m12_step = M12_SESSION;
        m12_run(ch);
        break;
    case M12_SESSION:
        if (status != ESP_GATT_OK) c->m12_warn |= M12_WARN_SESSION_WRITE;
        c->m12_step = M12_IDLE;
        m12_report(ch, "session", true, "");
        break;
    case M12_NATIVE_DESC:
        if (status != ESP_GATT_OK) c->m12_warn |= M12_WARN_DESC_WRITE;
        c->m12_step = M12_NATIVE_CCCD;
        m12_run(ch);
        break;
    case M12_NATIVE_CCCD:
        if (status != ESP_GATT_OK) { m12_fail(ch, "native", "cccd_write_failed"); break; }
        // Forward the native stream from now on.  NOTIFY_EVT tags it with its handle
        // (CDC v2 frame) so the host routes it to the native-UUID callback.
        c->input_handle = c->m12_native;
        c->input_src = INPUT_SRC_M12;
        c->m12_step = M12_IDLE;
        m12_report(ch, "native", true, "");
        break;
    default:
        break;
    }
}
// m12 <ch> session        -> FD2 CCCD off, session char 01 00          -> {"cmd":"m12","stage":"session",...}
// m12 <ch> native <l|r>   -> descriptor 85 00, native CCCD on, forward -> {"cmd":"m12","stage":"native",...}
// The host sends the feature 0x37 init/enable commands (normal "wr c") between the two.
static void do_m12(char *args) {
    char *save = NULL;
    char *ch_s = strtok_r(args, " ", &save);
    char *stage_s = strtok_r(NULL, " ", &save);
    char *side_s = strtok_r(NULL, " ", &save);
    if (!ch_s || !stage_s) return;
    int ch = atoi(ch_s);
    if (ch < 0 || ch >= MAX_CH) return;
    bool native = (strcmp(stage_s, "native") == 0);
    if (!native && strcmp(stage_s, "session") != 0) return;
    const char *stage = native ? "native" : "session";
    if (!s_ch[ch].used || !s_ch[ch].ready) { m12_report(ch, stage, false, "not_ready"); return; }
    s_ch[ch].m12_wait_handle = 0;
    if (!native) {
        s_ch[ch].m12_warn = 0;
        s_ch[ch].m12_step = M12_FD2_OFF;
        m12_run(ch);
        return;
    }
    if (!side_s || (side_s[0] != 'l' && side_s[0] != 'r')) { m12_fail(ch, stage, "bad_side"); return; }
    uint16_t h = (side_s[0] == 'l') ? s_ch[ch].m12_native_l : s_ch[ch].m12_native_r;
    if (!h) { m12_fail(ch, stage, "no_native_char"); return; }
    s_ch[ch].m12_native = h;
    s_ch[ch].m12_step = M12_NATIVE_REG;
    // Bluedroid only delivers NOTIFY_EVT for registered handles.  The descriptor and
    // CCCD writes start from REG_FOR_NOTIFY_EVT (registration is processed first).
    if (esp_ble_gattc_register_for_notify(s_ch[ch].gattc_if, s_ch[ch].bda, h) != ESP_OK)
        m12_fail(ch, stage, "register_failed");
}

static void gattc_cb(esp_gattc_cb_event_t event, esp_gatt_if_t gattc_if,
                     esp_ble_gattc_cb_param_t *param) {
    if (event == ESP_GATTC_REG_EVT) {
        int slot = param->reg.app_id;   // app_id == channel index
        if (param->reg.status == ESP_GATT_OK && slot >= 0 && slot < MAX_CH) {
            s_ch[slot].gattc_if = gattc_if;
            ESP_LOGI(TAG, "GATTC app %d registered (if=%d)", slot, gattc_if);
        }
        return;
    }

    // ---- DISCONNECT: route by remote_bda, NOT by gattc_if ----------------------
    // Bluedroid may deliver DISCONNECT_EVT with ESP_GATT_IF_NONE (broadcast to every
    // app) or with a *mismatched* gattc_if.  The esp-idf gattc_multi_connect example
    // proves this: it identifies every DISCONNECT_EVT by memcmp(remote_bda), never by
    // gattc_if.  Using ch_by_if here would clear the WRONG channel (e.g. disconnecting
    // controller B drops controller A's slot) and, worse, leave the real channel's
    // s_disc_in_flight stuck → the sequential disconnect queue wedges and only the
    // first controller ever disconnects.  So look the channel up by its bonded address.
    if (event == ESP_GATTC_DISCONNECT_EVT) {
        int dch = ch_by_bda(param->disconnect.remote_bda);
        {   // Diagnostic: the BLE disconnect reason is the KEY clue for a failed 3rd link.
            // Common reasons: 0x08 supervision timeout, 0x13 remote terminated,
            // 0x16 local terminated, 0x22 LL response timeout, 0x28 LL instant passed,
            // 0x3B unacceptable conn params, 0x3E connection failed to be established.
            const uint8_t *d = param->disconnect.remote_bda;
            int ud, rd; ch_count(&ud, &rd);
            char dbg[140];
            snprintf(dbg, sizeof(dbg),
                "DISCONNECT_EVT bda=%02X:%02X:%02X:%02X:%02X:%02X reason=0x%02x ch=%d ready=%d (used=%d ready_cnt=%d)",
                d[0],d[1],d[2],d[3],d[4],d[5], param->disconnect.reason, dch,
                (dch >= 0 ? s_ch[dch].ready : -1), ud, rd);
            out_debug(dbg);
        }
        // Always free the connection control block (conn_id) or it leaks → later opens
        // fail with 133 and the stack asserts.
        esp_ble_gattc_close(gattc_if, param->disconnect.conn_id);

        fast_hold();
        int fch = live_by_bda(param->disconnect.remote_bda);
        if (fch >= 0) {
            // A supervision timeout (0x08) right after the switch means the link could not
            // hold 5 ms: keep this controller at 7.5 ms when it reconnects.
            if (s_ch[fch].fast_active && param->disconnect.reason == 0x08 &&
                    (now_ms() - s_ch[fch].fast_since < FAST_DROP_MS ||
                     now_ms() - s_fast_joined < FAST_DROP_MS)) {
                bool shared = live_count() > 1;
                if (shared) fast_too_many(live_count());
                else bda_mark_slow(s_ch[fch].bda);
                out_debug(shared ? "fast: timeout soon after 5ms with several links, fewer may share it now"
                                 : "fast: link timed out soon after 5ms, using 7.5ms from now on");
            }
            int links = live_count();
            if (links >= 3 && s_ch[fch].itvl == multi_target(links) && s_ch[fch].itvl != ITVL_LONG &&
                    param->disconnect.reason == 0x08 && now_ms() - s_multi_since < FAST_DROP_MS)
                multi_fall_back(fch, links, "timed out soon after the change", 0);
            s_ch[fch].fast_gone = true;
            s_ch[fch].fast_active = false;
            if (s_ch[fch].itvl == ITVL_FAST) s_ch[fch].itvl = ITVL_NORMAL;
            if (live_count() == 0) { s_fast_limit = FAST_MAX_LINKS; s_three_ok = s_four_ok = true; }
        }
        if (dch >= 0) {
            fast_open_failed(dch);
            rumble_shadow_deactivate(dch);
            if (!s_ch[dch].ready) {
                char b[100];
                snprintf(b, sizeof(b),
                    "{\"cmd\":\"connect_fail\",\"mac\":\"%02X:%02X:%02X:%02X:%02X:%02X\"}\n",
                    s_ch[dch].bda[0],s_ch[dch].bda[1],s_ch[dch].bda[2],
                    s_ch[dch].bda[3],s_ch[dch].bda[4],s_ch[dch].bda[5]);
                out_json(b);
            } else {
                char b[80]; snprintf(b, sizeof(b), "{\"cmd\":\"disconnected\",\"channel\":%d}\n", dch);
                out_json(b);
            }
            esp_gatt_if_t keep = s_ch[dch].gattc_if;
            memset(&s_ch[dch], 0, sizeof(s_ch[dch]));
            s_ch[dch].gattc_if = keep;
        }
        // If a 3rd-link attempt aborted (cancelled before becoming ready) and nothing is
        // still being established, stop the temporary widen.  Then reconcile intervals:
        // dropping from 3 links to 2 restores everyone to 7.5ms; an aborted 3rd also
        // restores the (temporarily widened) existing links to 7.5ms.  reconcile bails on
        // its own while a connection is still in progress.
        if (s_widened_mask) {
            bool connecting = false;
            for (int i = 0; i < MAX_CH; i++) if (s_ch[i].connecting) connecting = true;
            if (!connecting && s_pending_conn < 0) s_widened_mask = 0;
        }
        reconcile_intervals();
        // Advance the sequential disconnect queue regardless of whether a channel
        // matched — an unmatched event (already-cleared slot) must NOT leave the
        // in-flight flag set, or the queue wedges.
        portENTER_CRITICAL(&s_disc_mux);
        s_disc_in_flight = false;
        bool queue_empty = (s_disc_mask == 0);
        portEXIT_CRITICAL(&s_disc_mux);
        if (queue_empty && s_scan_mode) s_resume_scan = true;
        kick_disc_queue();
        return;
    }

    int ch = ch_by_if(gattc_if);
    if (ch < 0) return;

    switch (event) {
    case ESP_GATTC_OPEN_EVT:
        if (!s_ch[ch].used) break;

        if (param->open.status != ESP_GATT_OK) {
            // Emit connect_fail JSON (mirrors NimBLE's BLE_GAP_EVENT_CONNECT status!=0 path)
            // so the Python host clears its "connecting" state and stops retrying.
            // Without this the host retries endlessly → repeated open-fail cycles →
            // GATTC conn_id leak / BLE controller assert → crash.
            char b[100];
            snprintf(b, sizeof(b),
                "{\"cmd\":\"connect_fail\",\"mac\":\"%02X:%02X:%02X:%02X:%02X:%02X\"}\n",
                s_ch[ch].bda[0],s_ch[ch].bda[1],s_ch[ch].bda[2],
                s_ch[ch].bda[3],s_ch[ch].bda[4],s_ch[ch].bda[5]);
            out_json(b);
            int uo, ro; ch_count(&uo, &ro);
            char dbg[110];
            snprintf(dbg, sizeof(dbg),
                "OPEN_EVT FAIL ch=%d status=%d conn_id=%d (used=%d ready=%d)",
                ch, param->open.status, param->open.conn_id, uo, ro);
            out_debug(dbg);
            // CRUCIAL: a failed open still allocates a GATTC connection control block.
            // Must esp_ble_gattc_close() to release the conn_id, or it leaks and after a
            // few attempts esp_ble_gattc_open returns 133 and the stack asserts -> crash.
            fast_open_failed(ch);
            esp_ble_gattc_close(gattc_if, param->open.conn_id);
            esp_gatt_if_t keep = s_ch[ch].gattc_if;
            memset(&s_ch[ch], 0, sizeof(s_ch[ch]));
            s_ch[ch].gattc_if = keep;
            gap_busy(300);
            if (s_widened_mask && s_pending_conn < 0) restore_widened_links();
            if (s_scan_mode) s_resume_scan = true;
            break;
        }
        s_ch[ch].conn_id = param->open.conn_id;
        s_ch[ch].connecting = false;
        {   char dbg[90]; int uo, ro; ch_count(&uo, &ro);
            snprintf(dbg, sizeof(dbg), "OPEN_EVT OK ch=%d conn_id=%d (used=%d ready=%d) -> discovering",
                     ch, param->open.conn_id, uo, ro);
            out_debug(dbg); }
        esp_ble_gattc_send_mtu_req(gattc_if, param->open.conn_id);
        esp_ble_gattc_search_service(gattc_if, param->open.conn_id, NULL);
        break;

    case ESP_GATTC_SEARCH_RES_EVT: {
        const esp_bt_uuid_t *su = &param->search_res.srvc_id.uuid;
        bool is_sw2 = (su->len == ESP_UUID_LEN_128 &&
                       memcmp(su->uuid.uuid128, UUID_SVC_SW2.uuid.uuid128, ESP_UUID_LEN_128) == 0);
        scan_service_chars(ch, param->search_res.start_handle, param->search_res.end_handle, is_sw2, su);
        break;
    }

    case ESP_GATTC_SEARCH_CMPL_EVT: {
        // Choose the input stream now that all characteristics are known.  The NSO
        // GameCube controller (prefer_legacy) uses the LEGACY characteristic; every
        // other SW2 controller uses FD2.  Fall back to whichever is present.
        s_ch[ch].input_handle = choose_input_handle(ch, s_ch[ch].prefer_legacy, &s_ch[ch].input_src);
        char b[176];
        snprintf(b, sizeof(b), "discovered ch=%d input=0x%04x(src=%u prefer_legacy=%d notify=%u fd2=0x%04x legacy=0x%04x) ack=0x%04x cmd=0x%04x rumble=0x%04x",
                 ch, s_ch[ch].input_handle, s_ch[ch].input_src, s_ch[ch].prefer_legacy, s_ch[ch].notify_count,
                 s_ch[ch].fd2_handle, s_ch[ch].legacy_handle,
                 s_ch[ch].ack_handle, s_ch[ch].cmd_handle, s_ch[ch].rumble_handle);
        out_debug(b);
        if (s_ch[ch].m12_native_l || s_ch[ch].m12_native_r || s_ch[ch].m12_session_handle) {
            snprintf(b, sizeof(b), "M12 chars ch=%d native_l=0x%04x native_r=0x%04x session=0x%04x(rsp=%d)",
                     ch, s_ch[ch].m12_native_l, s_ch[ch].m12_native_r,
                     s_ch[ch].m12_session_handle, s_ch[ch].m12_session_rsp);
            out_debug(b);
        }
        snprintf(b, sizeof(b), "{\"cmd\":\"gatt_done\",\"channel\":%d}\n", ch);
        out_json(b);
        enable_notifications(ch);
        break;
    }

    case ESP_GATTC_REG_FOR_NOTIFY_EVT: {
        uint16_t h = param->reg_for_notify.handle;
        if (s_ch[ch].m12_step == M12_NATIVE_REG && h == s_ch[ch].m12_native) {
            if (param->reg_for_notify.status != ESP_GATT_OK) {
                m12_fail(ch, "native", "register_failed");
            } else {
                s_ch[ch].m12_step = M12_NATIVE_DESC;
                m12_run(ch);
            }
            break;
        }
        // Non-GCN: enable this char's CCCD immediately (unchanged).  GCN channels enable every
        // SW2 notify CCCD via the sequential drain instead (start_cccd_drain), so skip here to
        // avoid issuing a descriptor write on top of the drain's in-flight write.
        if (!ch_uses_notify_all(ch)) {
            esp_gattc_descr_elem_t descr; uint16_t got = 1;
            if (esp_ble_gattc_get_descr_by_char_handle(gattc_if, s_ch[ch].conn_id, h, UUID_CCCD,
                                                       &descr, &got) == ESP_OK && got > 0) {
                uint8_t v[2] = {0x01, 0x00};
                esp_ble_gattc_write_char_descr(gattc_if, s_ch[ch].conn_id, descr.handle, sizeof(v), v,
                                               ESP_GATT_WRITE_TYPE_RSP, ESP_GATT_AUTH_REQ_NONE);
            }
        }
        // Non-GCN controllers keep the established readiness contract. GameCube uses
        // a multi-CCCD drain, so REG_FOR_NOTIFY is too early: its command ACK CCCD may
        // still be disabled. WRITE_DESCR_EVT publishes true gatt_ready for that path.
        if (!ch_uses_notify_all(ch) && h == s_ch[ch].input_handle)
            publish_channel_ready(ch, "connected");
        break;
    }

    case ESP_GATTC_NOTIFY_EVT: {
        if (param->notify.handle == s_ch[ch].input_handle) s_ch[ch].rx_count++;
        uint8_t len = param->notify.value_len > REPORT_SIZE ? REPORT_SIZE : param->notify.value_len;
        if (ch_uses_notify_all(ch)) {
            in_report_t n;
            n.ch = ch; n.len = len; n.handle = param->notify.handle;
            memcpy(n.data, param->notify.value, len);
            if (s_notify_queue) xQueueSend(s_notify_queue, &n, 0);
        } else if (param->notify.handle == s_ch[ch].input_handle) {
            portENTER_CRITICAL(&s_in_mux);
            s_in_shadow[ch].ch = ch; s_in_shadow[ch].len = len;
            // M12 native input goes out as a handle-tagged (v2) frame so the host
            // routes it by UUID; FD2/legacy input keeps the plain frame.
            s_in_shadow[ch].handle = (s_ch[ch].input_src == INPUT_SRC_M12) ? param->notify.handle : 0;
            memcpy(s_in_shadow[ch].data, param->notify.value, len);
            s_in_dirty[ch] = true;
            portEXIT_CRITICAL(&s_in_mux);
        } else if (param->notify.handle == s_ch[ch].ack_handle && s_ack_queue) {
            in_report_t a; a.ch = ch; a.len = len; memcpy(a.data, param->notify.value, len);
            xQueueSend(s_ack_queue, &a, 0);
        }
        break;
    }

    case ESP_GATTC_WRITE_DESCR_EVT:
        if (s_ch[ch].m12_step != M12_IDLE && s_ch[ch].m12_wait_handle != 0 &&
                param->write.handle == s_ch[ch].m12_wait_handle) {
            m12_write_done(ch, param->write.status);
            break;
        }
        if (s_ch[ch].cccd_draining && s_ch[ch].cccd_idx < s_ch[ch].notify_count) {
            uint16_t completed = s_ch[ch].notify_handles[s_ch[ch].cccd_idx];
            if (param->write.status != ESP_GATT_OK && gcn_required_cccd(ch, completed)) {
                if (++s_ch[ch].cccd_retry < 3) {
                    cccd_drain_step(ch);
                } else {
                    fail_gcn_ready(ch, completed, "cccd_write_failed");
                }
                break;
            }
            if (param->write.status == ESP_GATT_OK) {
                if (completed == s_ch[ch].input_handle) s_ch[ch].cccd_input_ready = true;
                if (completed == s_ch[ch].ack_handle) s_ch[ch].cccd_ack_ready = true;
            }
            s_ch[ch].cccd_idx++;
            s_ch[ch].cccd_retry = 0;
            if (s_ch[ch].cccd_input_ready && s_ch[ch].cccd_ack_ready)
                publish_channel_ready(ch, "gatt_ready");
            cccd_drain_step(ch);
        }
        break;

    case ESP_GATTC_CONGEST_EVT:
        portENTER_CRITICAL(&s_rumble_mux);
        s_rumble_shadow[ch].congested = param->congest.congested;
        portEXIT_CRITICAL(&s_rumble_mux);
        if (!param->congest.congested && s_rumble_task_h)
            xTaskNotifyGive(s_rumble_task_h);
        break;

    case ESP_GATTC_WRITE_CHAR_EVT:
        if (s_ch[ch].m12_step == M12_SESSION && s_ch[ch].m12_wait_handle != 0 &&
                param->write.handle == s_ch[ch].m12_wait_handle) {
            m12_write_done(ch, param->write.status);
            break;
        }
        if (param->write.handle == s_ch[ch].rumble_handle &&
                param->write.status != ESP_GATT_OK) {
            portENTER_CRITICAL(&s_rumble_mux);
            if (s_rumble_shadow[ch].active)
                s_rumble_shadow[ch].dirty = true;
            portEXIT_CRITICAL(&s_rumble_mux);
            if (s_rumble_task_h) xTaskNotifyGive(s_rumble_task_h);
        }
        break;

    // ESP_GATTC_DISCONNECT_EVT is handled above (routed by remote_bda, not gattc_if).

    default: break;
    }
}

// --- GAP: scan + report Nintendo controllers ---
static esp_ble_scan_params_t s_scan_params = {
    .scan_type          = BLE_SCAN_TYPE_ACTIVE,
    .own_addr_type      = BLE_ADDR_TYPE_PUBLIC,
    .scan_filter_policy = BLE_SCAN_FILTER_ALLOW_ALL,
    // Aligned to the NimBLE build's general-scan params (ble_gap_disc_params):
    // itvl = window = 0x30 (30 ms, 100% duty cycle).  The previous 0x20/0x08
    // (20 ms / 5 ms = 25% duty) missed most advertisements.
    .scan_interval      = 0x30,
    .scan_window        = 0x30,
    // Report EVERY advertisement (no controller-side dedup): a controller that fails a
    // connect (e.g. bonded to another host, reconnecting without sync) must stay
    // re-discoverable.  Dedup cached its address and hid it forever.  The scan_result
    // flood is now harmless — it goes through the non-blocking out_queue.
    .scan_duplicate     = BLE_SCAN_DUPLICATE_DISABLE,
};
static bool adv_is_nintendo(uint8_t *adv) {
    uint8_t mlen = 0;
    uint8_t *mfg = esp_ble_resolve_adv_data(adv, ESP_BLE_AD_MANUFACTURER_SPECIFIC_TYPE, &mlen);
    return (mfg && mlen >= 2 && ((uint16_t)mfg[0] | ((uint16_t)mfg[1] << 8)) == NINTENDO_COMPANY_ID);
}
static void gap_cb(esp_gap_ble_cb_event_t event, esp_ble_gap_cb_param_t *param) {
    switch (event) {
    case ESP_GAP_BLE_UPDATE_CONN_PARAMS_EVT: {
        int ch = live_by_bda(param->update_conn_params.bda);
        if (ch < 0) ch = ch_by_bda(param->update_conn_params.bda);
        {   char dbg[110];
            snprintf(dbg, sizeof(dbg),
                "UPDATE_CONN_PARAMS ch=%d status=%d itvl=%d latency=%d timeout=%d",
                ch, param->update_conn_params.status, param->update_conn_params.conn_int,
                param->update_conn_params.latency, param->update_conn_params.timeout);
            out_debug(dbg); }
        if (ch >= 0 && s_ch[ch].used && s_ch[ch].itvl == ITVL_FAST) {
            // Never re-assert 5 ms: a refusal or a different result means fall back.
            if (param->update_conn_params.conn_int == ITVL_FAST) {   // 5 ms is in use
                if (!s_ch[ch].fast_active) s_ch[ch].fast_since = now_ms();
                s_ch[ch].fast_active = true;
            } else {
                s_ch[ch].fast_status = param->update_conn_params.status;
                s_ch[ch].fast_got = param->update_conn_params.conn_int;
                s_ch[ch].fast_failed = true;
            }
            break;
        }
        if (ch >= 0) {
            s_ch[ch].upd_status = param->update_conn_params.status;
            s_ch[ch].upd_itvl = param->update_conn_params.conn_int;
            s_ch[ch].upd_done = true;
        }
        // Only act on a SUCCESSFUL update (status==0).  A failed update (e.g. status 19
        // when the controller can't grant 7.5ms while 3 links are active) must NOT be
        // re-attempted here, or it loops forever re-requesting the same rejected value.
        // Also skip channels we INTENTIONALLY widened during a 3rd-link setup.
        if (ch >= 0 && s_ch[ch].used && param->update_conn_params.status == 0
                && !(s_widened_mask & (1u << ch))) {
            // Re-assert THIS channel's target interval if the negotiated one deviated
            // (e.g. a Nintendo L2CAP update request).  Use the per-channel target.
            uint16_t target = s_ch[ch].itvl ? s_ch[ch].itvl : 6;
            if (param->update_conn_params.conn_int != target) {
                esp_ble_conn_update_params_t cp = {0};
                memcpy(cp.bda, param->update_conn_params.bda, sizeof(esp_bd_addr_t));
                cp.min_int = target; cp.max_int = target; cp.latency = 0; cp.timeout = 400;
                esp_ble_gap_update_conn_params(&cp);
            }
        }
        break;
    }
    case ESP_GAP_BLE_SCAN_STOP_COMPLETE_EVT:
        // Immediate open for the 1st/2nd link.  The 3rd-link case (s_conn_open_after set)
        // is deferred: cdc_task opens it once the temporary widen of the existing links
        // has settled.
        if (s_pending_conn >= 0 && s_conn_open_after == 0)
            open_pending_conn();
        break;
    case ESP_GAP_BLE_SCAN_RESULT_EVT: {
        esp_ble_gap_cb_param_t *r = param;
        if (r->scan_rst.search_evt != ESP_GAP_SEARCH_INQ_RES_EVT) break;
        if (!s_scan_mode || !adv_is_nintendo(r->scan_rst.ble_adv)) break;
        const uint8_t *a = r->scan_rst.bda;

        char data_hex[63]; int dl = r->scan_rst.adv_data_len; if (dl > 31) dl = 31;
        for (int i = 0; i < dl; i++) sprintf(&data_hex[i*2], "%02X", r->scan_rst.ble_adv[i]);
        data_hex[dl*2] = '\0';
        char b[256];
        snprintf(b, sizeof(b),
            "{\"cmd\":\"scan_result\",\"mac\":\"%02X:%02X:%02X:%02X:%02X:%02X\",\"type\":%d,"
            "\"rssi\":%d,\"data\":\"%s\",\"directed\":0}\n",
            a[0],a[1],a[2],a[3],a[4],a[5], r->scan_rst.ble_addr_type, r->scan_rst.rssi, data_hex);
        out_json(b);
        break;
    }
    default: break;
    }
}

void app_main(void) {
    ESP_LOGI(TAG, "Bluedroid bridge %s", APP_FIRMWARE_VERSION);
    for (int i = 0; i < MAX_CH; i++) s_ch[i].gattc_if = ESP_GATT_IF_NONE;

    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase()); ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);

    s_cmd_queue = xQueueCreate(16, sizeof(line_t));
    s_ack_queue = xQueueCreate(16, sizeof(in_report_t));
    s_notify_queue = xQueueCreate(32, sizeof(in_report_t));
    s_out_queue = xQueueCreate(24, sizeof(line_t));

    tinyusb_config_t tusb_cfg = { 0 };
    ESP_ERROR_CHECK(tinyusb_driver_install(&tusb_cfg));
    tinyusb_config_cdcacm_t acm = {
        .usb_dev = TINYUSB_USBDEV_0, .cdc_port = TINYUSB_CDC_ACM_0,
        .rx_unread_buf_sz = 1024, .callback_rx = &tinyusb_cdc_rx_callback,
        .callback_line_state_changed = &tinyusb_cdc_line_state_callback,
    };
    ESP_ERROR_CHECK(tusb_cdc_acm_init(&acm));
    xTaskCreatePinnedToCore(cdc_task, "cdc_task", 4096, NULL, 10, NULL, 1);

    ESP_ERROR_CHECK(esp_bt_controller_mem_release(ESP_BT_MODE_CLASSIC_BT));
    esp_bt_controller_config_t bt_cfg = BT_CONTROLLER_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_bt_controller_init(&bt_cfg));
    ESP_ERROR_CHECK(esp_bt_controller_enable(ESP_BT_MODE_BLE));
    ESP_ERROR_CHECK(esp_bluedroid_init());
    ESP_ERROR_CHECK(esp_bluedroid_enable());

    const uint8_t *mac = esp_bt_dev_get_address();
    if (mac) snprintf(s_own_mac, sizeof(s_own_mac), "%02X:%02X:%02X:%02X:%02X:%02X",
                      mac[0],mac[1],mac[2],mac[3],mac[4],mac[5]);

    ESP_ERROR_CHECK(esp_ble_gap_register_callback(gap_cb));
    ESP_ERROR_CHECK(esp_ble_gattc_register_callback(gattc_cb));
    // Register one GATTC app per channel.  Non-fatal: if the Bluedroid app table is
    // smaller than MAX_CH, the extra channels just stay unusable (gattc_if == NONE).
    for (int i = 0; i < MAX_CH; i++) {
        esp_err_t e = esp_ble_gattc_app_register(i);
        if (e != ESP_OK) ESP_LOGW(TAG, "gattc app %d register failed: %s", i, esp_err_to_name(e));
    }
    ESP_ERROR_CHECK(esp_ble_gatt_set_local_mtu(247));
    esp_ble_gap_set_scan_params(&s_scan_params);

    xTaskCreatePinnedToCore(rumble_playout_task, "rumble_task", 4096, NULL, 5, &s_rumble_task_h, 0);

    ESP_LOGI(TAG, "Bluedroid up, MAC=%s, %d GATTC apps. Waiting for host.", s_own_mac, MAX_CH);
}
