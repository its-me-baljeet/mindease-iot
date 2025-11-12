# iot_sensor.py  -- MicroPython (ESP32)
# Upload this to your ESP32 (replace SSID/PASSWORD and API keys)

from machine import Pin, I2C
import time
import math
import network
import urequests
import ujson

# ---------- WIFI ----------
SSID = "f"
PASSWORD = "11111111"

wlan = network.WLAN(network.STA_IF)
wlan.active(True)
wlan.connect(SSID, PASSWORD)

print("Connecting to Wi-Fi...", end="")
for _ in range(20):
    if wlan.isconnected():
        break
    time.sleep(1)
    print(".", end="")
print("")

if not wlan.isconnected():
    print("❌ Wi-Fi connection failed")
    # continue running (you might want to reboot or retry)
else:
    print("Connected:", wlan.ifconfig())

# ---------- Config (sensor) ----------
I2C_SDA = 21
I2C_SCL = 22
ADDR = 0x57

SAMPLE_SLEEP = 0.05
SAMPLE_SIZE = 250
PRINT_INTERVAL_SAMPLES = 40
LED_AMPLITUDE = 0x30
MIN_PEAK_INTERVAL_MS = 350
PEAK_RMS_FACTOR = 0.5
SPO2_SMOOTH_N = 6
BPM_SMOOTH_N = 5
EMA_ALPHA = 0.3

# ---------- Backend Config (set your LAN IP + port!) ----------
API_URL = "http://10.234.99.169:3000/api/emotion/ingest"  # <-- add :3000
EMOTION_API_KEY = "7wM2UJYkKjrRa_JXtHKtEG5jbFzim7I45pvXH1xoVTo"  # emotion-only key header
API_KEY = "su7xQU2yL7PjqAy5LGeMxp1t6kZDLs6ddxdcBS2MLy0"  # optional if you use /api/iot/ingest
SEND_INTERVAL = 2.0  # seconds
last_send = 0

# ---------- Helpers ----------
def mean(data):
    return sum(data)/len(data) if data else 0

def stdev(data):
    if len(data) <= 1:
        return 0
    m = mean(data)
    var = sum((x-m)**2 for x in data)/(len(data)-1)
    return math.sqrt(var)

def http_post_json(url, body_dict, headers=None, max_retries=2):
    """
    POST JSON using urequests and return (status_code, text) or raise.
    Simple retry logic included.
    """
    payload = ujson.dumps(body_dict)
    attempt = 0
    while True:
        try:
            res = urequests.post(url, data=payload, headers=headers or {})
            try:
                text = res.text
            except Exception:
                try:
                    text = res.content
                except Exception:
                    text = "<no-body>"
            code = getattr(res, "status_code", getattr(res, "status", None))
            res.close()
            return code, text
        except Exception as e:
            attempt += 1
            print("HTTP send failed:", e)
            if attempt > max_retries:
                return None, str(e)
            # small backoff
            time.sleep(1 + attempt)

def post_reading(hr=None, spo2=None, emotion=None, confidence=None):
    """
    Send a unified payload (iot + emotion fields optional) to the server.
    Uses X-Emotion-Key header for authentication of emotion-posting endpoints.
    """
    headers = {
        "Content-Type": "application/json",
        "X-Emotion-Key": EMOTION_API_KEY
    }

    payload = {}
    if hr is not None:
        payload["heartRate"] = float(hr)
    if spo2 is not None:
        payload["spO2"] = float(spo2)
    if emotion is not None:
        payload["emotion"] = str(emotion)
    if confidence is not None:
        payload["confidence"] = float(confidence)

    payload["timestamp"] = int(time.time() * 1000)  # ms epoch

    code, text = http_post_json(API_URL, payload, headers=headers)
    if code is None:
        print("→ Failed to send (error):", text)
    else:
        print("→ Sent:", payload.get("heartRate"), payload.get("spO2"), "Response:", code)
        # log server response body for debugging when non-2xx
        if not (200 <= int(code) < 300):
            print("   server body:", text)

# ---------- I2C + MAX30102 helpers ----------
i2c = I2C(0, scl=Pin(I2C_SCL), sda=Pin(I2C_SDA))

def write_reg(reg, val):
    i2c.writeto_mem(ADDR, reg, bytes([val]))

def max30102_init(led_amp=LED_AMPLITUDE):
    # reset
    write_reg(0x09, 0x40)
    time.sleep(0.1)
    # mode: SpO2
    write_reg(0x09, 0x03)
    # SpO2 config
    write_reg(0x0A, 0x27)
    # LED amplitudes
    write_reg(0x0C, led_amp)
    write_reg(0x0D, led_amp)

def read_fifo():
    data = i2c.readfrom_mem(ADDR, 0x07, 6)
    red = (data[0]<<16 | data[1]<<8 | data[2]) & 0x03FFFF
    ir  = (data[3]<<16 | data[4]<<8 | data[5]) & 0x03FFFF
    return red, ir

# ---------- Init sensor ----------
print("Init sensor...")
max30102_init()
time.sleep(0.2)

print("Calibrating ambient IR (no finger)...")
baseline = []
for _ in range(50):
    _, ir = read_fifo()
    baseline.append(ir)
    time.sleep(0.05)
baseline_ir = mean(baseline)
finger_threshold = baseline_ir + 1500
print("Baseline IR:", int(baseline_ir), "| finger_threshold:", int(finger_threshold))

# ---------- Buffers & state ----------
ir_buf = []
red_buf = []
t_buf = []
bpm_beats = []
spo2_vals = []
last_peak_time = 0
ema_bpm = 0
ema_spo2 = 0

def hp_filter_latest(buf, window=30):
    if not buf:
        return 0
    w = buf[-window:] if len(buf) >= window else buf
    dc = mean(w)
    return buf[-1] - dc

def rms_of(buf, window=40):
    seg = buf[-window:] if len(buf) >= window else buf
    return stdev(seg)

# ---------- Main loop ----------
print("Ready. Place finger on sensor.")
counter = 0
while True:
    red, ir = read_fifo()
    t = time.ticks_ms()
    ir_buf.append(ir)
    red_buf.append(red)
    t_buf.append(t)
    if len(ir_buf) > SAMPLE_SIZE:
        ir_buf.pop(0); red_buf.pop(0); t_buf.pop(0)

    short_avg_ir = mean(ir_buf[-8:]) if len(ir_buf) >= 8 else mean(ir_buf)
    if ir < finger_threshold and short_avg_ir < finger_threshold:
        bpm_beats = []
        spo2_vals = []
        last_peak_time = 0
        print("⚠ No finger detected. IR:", ir, " IR_avg:", int(short_avg_ir))
        time.sleep(0.1)
        continue

    filt = hp_filter_latest(ir_buf, window=30)
    ir_rms = rms_of(ir_buf, window=40)
    peak_thresh = max(200, PEAK_RMS_FACTOR * ir_rms)

    is_peak = False
    if len(ir_buf) >= 3:
        s1 = hp_filter_latest(ir_buf[:-2] + [ir_buf[-3]], window=30)
        s2 = hp_filter_latest(ir_buf[:-1] + [ir_buf[-2]], window=30)
        s3 = filt
        if (s2 > s1) and (s2 > s3) and (s2 > peak_thresh):
            is_peak = True

    if is_peak:
        now = time.ticks_ms()
        if last_peak_time == 0 or time.ticks_diff(now, last_peak_time) > MIN_PEAK_INTERVAL_MS:
            if last_peak_time != 0:
                diff = time.ticks_diff(now, last_peak_time)
                bpm = 60000.0 / diff if diff > 0 else 0
                if 35 < bpm < 200:
                    bpm_beats.append(bpm)
                    if len(bpm_beats) > BPM_SMOOTH_N:
                        bpm_beats.pop(0)

            seg_len = 40 if len(ir_buf) >= 40 else len(ir_buf)
            seg_ir = ir_buf[-seg_len:]
            seg_red = red_buf[-seg_len:]
            ir_peak = max(seg_ir) if seg_ir else 0
            ir_trough = min(seg_ir) if seg_ir else 0
            red_peak = max(seg_red) if seg_red else 0
            red_trough = min(seg_red) if seg_red else 0
            ir_ac = ir_peak - ir_trough
            red_ac = red_peak - red_trough
            ir_dc = mean(seg_ir)
            red_dc = mean(seg_red)
            if ir_dc > 0 and red_dc > 0 and ir_ac > 50 and red_ac > 50:
                ratio = (red_ac / red_dc) / (ir_ac / ir_dc)
                spo2_est = 110.0 - 25.0 * ratio
                if 70 <= spo2_est <= 100:
                    spo2_vals.append(spo2_est)
                    if len(spo2_vals) > SPO2_SMOOTH_N:
                        spo2_vals.pop(0)
            last_peak_time = now

    counter += 1
    if counter >= PRINT_INTERVAL_SAMPLES:
        counter = 0
        bpm_display = round(mean(bpm_beats), 1) if bpm_beats else 0
        spo2_display = round(mean(spo2_vals), 1) if spo2_vals else 0

        if bpm_display > 0:
            ema_bpm = ema_bpm * (1-EMA_ALPHA) + bpm_display * EMA_ALPHA if ema_bpm else bpm_display
        else:
            ema_bpm = 0
        if spo2_display > 0:
            ema_spo2 = ema_spo2 * (1-EMA_ALPHA) + spo2_display * EMA_ALPHA if ema_spo2 else spo2_display
        else:
            ema_spo2 = 0

        ir_ac_rms = int(rms_of(ir_buf, 40))
        ir_dc_val = int(mean(ir_buf[-40:])) if len(ir_buf) >= 1 else 0
        print("❤ BPM:", round(ema_bpm,1),
              "| 🩸 SpO₂:", round(ema_spo2,1), "%",
              "| IR:", int(ir),
              "| IR_DC:", ir_dc_val,
              "IR_ACrms:", ir_ac_rms,
              "peak_thresh:", int(peak_thresh))

        # ---- Send to backend every few seconds ----
        if ema_bpm > 30 and ema_spo2 > 30:
            now_send = time.time()
            if now_send - last_send >= SEND_INTERVAL:
                last_send = now_send
                post_reading(round(ema_bpm, 1), round(ema_spo2, 1), None, None)

    time.sleep(SAMPLE_SLEEP)
