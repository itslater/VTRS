from dotenv import load_dotenv
load_dotenv()
from PeekableQueue import PeekablePQ, AlertItem
from GPIOMonitor import RisingEdgeDetector
from AudioPlayer import AudioPlayer


from flask import Flask, jsonify
from flask_httpauth import HTTPBasicAuth
from werkzeug.security import generate_password_hash, check_password_hash
import paho.mqtt.client as mqtt
import requests
import threading
import logging
import os
from datetime import datetime, timezone
from queue import Empty
import time

#Logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("active911")

# ------------------------------------------------------------------ MQTT ---

#Host and port of MQTT broker
MQTT_HOST = os.environ.get("MQTT_HOST", "localhost")
MQTT_PORT = int(os.environ.get("MQTT_PORT", 1883))

#Status array for each device connected to MQTT Broker
device_status = {}
#Lock for status array
status_lock = threading.Lock()

def on_connect(client, userdata, flags, reason_code, properties):
    print(f"MQTT connected: {reason_code}")
    client.subscribe("devices/status")

def on_message(client, userdata, msg):
    device_id = msg.payload.decode()
    print(f"Device ID Received: {device_id}")
    with status_lock:
        device_status[device_id] = True

#Create the client for the flask server to use, getting username and password from environment file (see documentation)
mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="flask-server")
mqtt_client.username_pw_set(os.environ["MQTT_USER"], os.environ["MQTT_PASS"])
mqtt_client.on_connect = on_connect
mqtt_client.on_message = on_message
mqtt_client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=60)
mqtt_client.loop_start()

# ------------------------------------------------------------ Active911 ---
#Url for getting tokens
TOKEN_URL = "https://console.active911.com/interface/dev/api_access.php"
API_BASE = "https://access.active911.com/interface/open_api/api"

#Refresh token for getting API access (must be refreshed once a year)
REFRESH_TOKEN = os.environ["ACTIVE911_REFRESH_TOKEN"]
#Device id for the system (doesn't need to be touched)
DEVICE_ID = os.environ["ACTIVE911_DEVICE_ID"]

#Interval for polling active API
POLL_INTERVAL = 2.0

#Number of minutes that we look back
WINDOW_MINUTES = 5
#Expire after 30 seconds
EXPIRY_MARGIN = 30
DEFAULT_LIFETIME = 300
MAX_BACKOFF = 60
FORGET_AFTER = 3600
ALERT_PRIORITY = 0   # assumes lower number = served first; flip if your PQ is the other way

class Active911Error(requests.RequestException):
    """The API answered, but with an error message instead of data."""

session = requests.Session()
_token_lock = threading.Lock()
access_token = None
token_expires_at = 0.0

# Most recent alert text ("<address> - <description>"), readable from anywhere
alert_text = ""
alert_lock = threading.Lock()

#Parse expiry of token
def _parse_expiry(body):
    now = time.time()
    #If the body contains how long it is good for, just return now + that amount of time
    if body.get("expires_in") is not None:
        return now + float(body["expires_in"])
    #Check if the body says when it expires
    expiration = body.get("expiration")
    #If it does, try to return the expireation
    if expiration is not None:
        try:
            return float(expiration)
        except (TypeError, ValueError):
            pass
        #If we couldn't turn it into a float, turn the text into a date stamp
        text = str(expiration).strip()
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ"):
            try:
                return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc).timestamp()
            except ValueError:
                continue
        #Try to treutn the date stamp, throwing an error if we couldn't
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
        except ValueError:
            log.warning("Could not parse expiration %r; using default", expiration)
    #Return default information
    return now + DEFAULT_LIFETIME

#Refresh access token with refresh token
def refresh_access_token():
    global access_token, token_expires_at
    #Post that we want to resfresh the token
    r = session.post(TOKEN_URL, data={"refresh_token": REFRESH_TOKEN}, timeout=10)
    r.raise_for_status()
    body = r.json()
    #If we didn't get a token, throw an error
    if not isinstance(body, dict) or "access_token" not in body:
        if isinstance(body, dict):
            log.error("Unexpected token response. Keys: %s | error: %s",
                      list(body.keys()), str(body.get("error", ""))[:100])
        raise Active911Error("Token response had no access_token")
    #Get the token and expiration date
    access_token = body["access_token"]
    token_expires_at = _parse_expiry(body)
    #Say that we refreshed the token
    log.info("Token refreshed; valid for about %ds", int(token_expires_at - time.time()))

#Make sure that we still have a good token
def ensure_token(force=False):
    with _token_lock:
        if force or access_token is None or time.time() > token_expires_at - EXPIRY_MARGIN:
            refresh_access_token()

#Get data from the session
def api_get(path, **params):
    ensure_token()
    for attempt in range(2):
        #Send a get message to the api with authorization parameters
        r = session.get(
            f"{API_BASE}/{path}".rstrip("/"),
            headers={"Authorization": f"Bearer {access_token}"},
            params=params,
            timeout=5,
        )
        #If we got a rejection, refresh the token forecefully
        if r.status_code in (401, 403) and attempt == 0:
            log.warning("Auth rejected (%d); forcing token refresh", r.status_code)
            ensure_token(force=True)
            continue
        r.raise_for_status()
        data = r.json()
        #If we got an error, refresh token and continue, also stating which error we got
        if isinstance(data, dict) and "error" in data:
            if attempt == 0:
                log.warning("API returned error %r; forcing token refresh",
                            str(data["error"])[:100])
                ensure_token(force=True)
                continue
            raise Active911Error(f"API error: {str(data['error'])[:100]}")
        #Return the information that we got
        return data

#Unwrap the data we got
def unwrap(data):
    #If it isn't a dict object, return an empty object
    if not isinstance(data, dict):
        return {}
    #If we weren't successful, raise an error
    if data.get("result") not in (None, "success"):
        raise Active911Error(f"API result: {str(data.get('message', data))[:100]}")
    #Get the message and return it if it is a dict, otherwise just return data as a whole
    msg = data.get("message")
    return msg if isinstance(msg, dict) else data

#Get all the alert ids from the data we got
def get_alert_ids():
    data = unwrap(api_get(f"devices/{DEVICE_ID}/alerts", alert_minutes=WINDOW_MINUTES))
    return {str(a["id"]) for a in data.get("alerts", [])}

#Callback for new alerts
def on_new_alert(alert_id):
    """Fetch the alert's details, build the text, then queue an "Active" item."""
    log.info("NEW ALERT %s", alert_id)

    #Try to unwrap message and get all necessary information from it, backing off for each unsuccessful try
    def fetch_and_queue():
        global alert_text
        text = "Unknown address - details unavailable"   # fallback so the alert is never lost
        for delay in (0, 2, 5, 10):
            time.sleep(delay)
            try:
                data = unwrap(api_get(f"alerts/{alert_id}"))
            except requests.RequestException as e:
                log.error("Could not fetch details for alert %s: %s", alert_id, e)
                continue
            alert = data.get("alert")
            if not alert:
                continue
            address = alert.get("address") or "Unknown address"
            description = alert.get("description") or "No description"
            text = f"{address} - {description}"
            break
        #If never successful, say so
        else:
            log.warning("Alert %s: details still empty after retries", alert_id)

        #Set alert text and put it into queue for alerts
        with alert_lock:
            alert_text = text
        log.info("Alert %s: %s", alert_id, text)
        pq.put(AlertItem("Active", ALERT_PRIORITY, text))

    #Create a thread for above function
    threading.Thread(target=fetch_and_queue, daemon=True).start()

#Loop function for active 911
def monitor_active911(stop_event):
    seen = {}
    # Prime with existing alerts so old ones don't fire; retry until the API answers
    while not stop_event.is_set():
        try:
            now = time.monotonic()
            seen = {a: now for a in get_alert_ids()}
            break
        except requests.RequestException as e:
            log.error("Initial poll failed: %s", e)
            stop_event.wait(5)
    log.info("Monitoring device %s; ignoring %d existing alerts", DEVICE_ID, len(seen))

    backoff = POLL_INTERVAL
    while not stop_event.is_set():
        start = time.monotonic()
        #Get all ids from current check, put all new ones into alert queue, deleting ones we haven't seen in a while
        try:
            current = get_alert_ids()
            for alert_id in current - seen.keys():
                on_new_alert(alert_id)
            for alert_id in current:
                seen[alert_id] = start
            for alert_id in [a for a, t in seen.items() if start - t > FORGET_AFTER]:
                del seen[alert_id]
            backoff = POLL_INTERVAL
        except requests.RequestException as e:
            log.error("Poll failed: %s", e)
            backoff = min(backoff * 2, MAX_BACKOFF)
        stop_event.wait(max(0.0, backoff - (time.monotonic() - start)))

#------------------------------------------------------------------ Audio ---
#Uses gpio pin 24, which is physical pin 18
audio = AudioPlayer(device="plughw:CARD=Device,DEV=0", enable_pin=24)

# ----------------------------------------------------------------- Flask ---
app = Flask(__name__)
auth = HTTPBasicAuth()
pq = PeekablePQ()
stop = threading.Event()

SKIP_WINDOW_S = 30
skip_alert = 0
skip_lock = threading.Lock()
_bypass_timer = None
_skip_gen = 0

def _expire(gen):
    global skip_alert
    with skip_lock:
        if gen == _skip_gen:
            skip_alert = 0

#Sets a skip for bypassing
def set_skip(value, seconds=SKIP_WINDOW_S):
    global skip_alert, _bypass_timer, _skip_gen
    with skip_lock:
        skip_alert = value
        _skip_gen += 1
        if _bypass_timer is not None:
            _bypass_timer.cancel()
        _bypass_timer = threading.Timer(seconds, _expire, args=(_skip_gen,))
        _bypass_timer.daemon=True
        _bypass_timer.start()

def get_skip():
    with skip_lock:
        return skip_alert
    
users = {"VTRS_admin": generate_password_hash(os.environ["ADMIN_PASSWORD"])}

#Function for verifying credentials
@auth.verify_password
def verify_password(username, password):
    if username in users and check_password_hash(users[username], password):
        return username

#Requires login before accessing the site
@app.before_request
@auth.login_required
def require_login():
    pass

#What is shown if they connect to "/" at local ip and port
@app.route("/")
def home():
    return app.send_static_file("index.html")

#Route for the test button
@app.route("/button-one", methods=["POST"])
def button_one():
    print("Test button was pressed")
    #Put a test alert into queue when button pressed
    pq.put(AlertItem("Test", 2))
    return jsonify({"status": "ok", "message": "Triggering test alert"})

#Route for ping button
@app.route("/button-two", methods=["POST"])
def button_two():
    #Invalidate all devices currently in the list
    with status_lock:
        for device in device_status:
            device_status[device] = False
    print("Report button was pressed")
    #Put a ping item into the priority queue
    pq.put(AlertItem("Ping", 1))
    return jsonify({"status": "ok", "message": "Pinging connected devices"})

#Route when we look at /devices
@app.route("/devices")
def devices():
    #return all active devices
    with status_lock:
        active_devices = [device for device, status in device_status.items() if status]
    return jsonify({"devices": active_devices or ["None"]})


#Called every loops, monitors queue for items that need to be handled and route sthem to proper callback
def monitor_queue(pq, stop_event, poll_timeout=1.0):
    while not stop_event.is_set():
        #Try to get top item of queue
        try:
            task = pq.get(timeout=poll_timeout)
        #Skip if there is none
        except Empty:
            continue
        #Handle each item appropriately, publishing to mqtt and playing audio
        try:
            if task.name == "Test":
                print("Acting on test alert")
                mqtt_client.publish("alerts", "test", qos=1)
                audio.play("test_alert.wav")
                time.sleep(0.5)
            elif task.name == "Ping":
                mqtt_client.publish("devices/ping", "ping", qos=1)
                time.sleep(0.5)
            #Alert will be skipped if we have seen a Active 911 in the last 30 seconds
            elif task.name == "Alert":
                print("Acting on emergency alert")
                if get_skip() != 1:
                    mqtt_client.publish("alerts", "alert", qos=1)
                    #Sets the skip flag for the alert
                    set_skip(2)
                    audio.play("radio_disp.wav", front=True)
            elif task.name == "Emergency Doorbell":
                print("Acting on emergency doorbell")
                mqtt_client.publish("alerts", "e-door", qos=1)
                audio.play("Emergency_doorbell.wav")
            elif task.name == "Doorbell":
                print("Acting on doorbell")
                mqtt_client.publish("alerts", "door", qos=1)
                audio.play("doorbell-6.wav")
            #Alert skipped if we have seen radio alert in last 30 seconds
            elif task.name == "Active":
                print("Acting on active alert")
                if(get_skip() != 2): 
                    mqtt_client.publish("alerts", "alert", qos=1)
                    #Sets the skip flag for the alert
                    set_skip(1)
                    audio.play_sequence([("file", "alert-siren.wav"), ("tts", task.payload)], front=True)
        except Exception:
            log.exception("Error handling %s", task.name)  
        finally:
            pq.task_done()

#Initializes all the threads
def start_background():
    workers = [
        threading.Thread(target=monitor_queue, args=(pq, stop), daemon=True),
        threading.Thread(target=monitor_active911, args=(stop,), daemon=True),
    ]
    audio.start()
    for w in workers:
        w.start()
    for d in detectors:
        d.start()
    return workers


#----------------------------- GPIO ------------------------------------#

#Callbacks for each gpio
def on_doorbell(pin):
    pq.put(AlertItem("Doorbell", 2))

def on_emergency_doorbell(pin):
    pq.put(AlertItem("Emergency Doorbell", 2))

def on_radio_ping(pin):
    pq.put(AlertItem("Alert", 1))

def on_test(pin):
    pq.put(AlertItem("Test", 3))

detectors = [
    RisingEdgeDetector(17, on_doorbell),            # physical pin 11
    RisingEdgeDetector(22, on_emergency_doorbell),  # physical pin 15
    RisingEdgeDetector(23, on_radio_ping),          # physical pin 16
    RisingEdgeDetector(27, on_test),                # physical pin 13
]

#Main function
if __name__ == "__main__":
    #Start the background threads
    workers = start_background()
    try:
        #Start the flask application
        app.run(host="0.0.0.0", port=8000)
    #Shut everything down when we are finished
    finally:
        stop.set()
        if _bypass_timer is not None:
            _bypass_timer.cancel()
        audio.stop()
        for w in workers:
            w.join(timeout=5)
        for d in detectors:
            d.stop()
        mqtt_client.loop_stop()
        mqtt_client.disconnect()
