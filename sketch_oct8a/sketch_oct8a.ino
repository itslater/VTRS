#include <SPI.h>
#include <Ethernet.h>
#include <PubSubClient.h>
#include <FastLED.h>

//Pin on the Arduino that the LED's data pin should be connected to
#define LED_PIN 6
//Number of LEDs we are powering
#define NUM_LEDS 61
//Brightness of the leds
#define BRIGHTNESS 100
//Type of LEDS we are connected to
#define LED_TYPE WS2812B
//Color order of the LEDs
#define COLOR_ORDER GRB

//Array for each led that we are powering
CRGB leds[NUM_LEDS];

//Variable for the color orange
const CRGB ORANGE = CRGB(255, 165, 0);

//Enumeration of modes for led display types
enum Mode {OFF, MODE_911, MODE_EDOORBELL, MODE_DOORBELL, MODE_TEST};

//Variable for tracking current mode, initially set to off
Mode mode = OFF;

//Duration for leds of current mode
unsigned long duration = 0;
//Last second that we have tracked
long lastSecond = -1;

//Mac address for this device
byte mac[] = {0xA8, 0x61, 0x0A, 0xAE, 0x41, 0x61};

//Name for this device
//IMPORTANT: Must be changed for each separate device to ensure ping function works properly
//Otherwise, ping list will be populated with multiple of the same name
const char* DEVICE_ID = "sensor1";

//Ip address for this device
//Important: This should also be changed for each device, just increment the last number
IPAddress ip(10, 0, 0, 2);
//Gateway for raspberry pi
IPAddress gateway(10, 0, 0, 1);
//Subnet that we are communicating over
IPAddress subnet(255, 255, 255, 0);
//Ip address for raspberry pi
IPAddress MQTT_HOST(10, 0, 0, 1);
//Port that we are connecting to for Raspberry Pi
const int MQTT_PORT = 1883;
const char* MQTT_USER = "placeholder";
const char* MQTT_PASS = "placeholder";

//Redundant variable, keeping it in for documentation's sake
const int ALERT_PIN = 7;

//Pin that we connect the gas line disconnect to
const int COIL_PIN = 9;

//How long alerts should last
const unsigned long ALERT_DURATION_MS = 5000;

//How long we wait to reconnect if we get disconnected from Raspberry Pi
const unsigned long RECONNECT_INTERVAL_MS = 5000;

//Client variables for ethernet and mqtt respectively
EthernetClient ethClient;
PubSubClient mqtt(ethClient);

//Variables for keeping track of current alert
bool alertActive = false;
unsigned long alertStart = 0;
unsigned long lastReconnectAttempt = 0;

//Callback for when we get an mqtt message
void onMessage(char* topic, byte* payload, unsigned int length){
  //Array for the message
  char msg[32];
  //Length of the message
  unsigned int n = (length < sizeof(msg) - 1) ? length : sizeof(msg) - 1;
  //Copy the message into the array
  memcpy(msg, payload, n);
  //Null terminate the message
  msg[n] = '\0';
  //If we got a ping, publish the device id to the proper channel
  if(strcmp(topic, "devices/ping") == 0){
    Serial.println("Ping alert received");
    mqtt.publish("devices/status", DEVICE_ID);
  }

  //If we got a test alert, call callbacks
  else if(strcmp(topic, "alerts") == 0 && strcmp(msg, "test") == 0){
    Serial.println(F("Test alert received"));
    //digitalWrite(ALERT_PIN, HIGH);
    digitalWrite(COIL_PIN, HIGH);
    TestButton();
    //Start the alert and set start time
    alertActive = true;
    alertStart = millis();
  }

  //Same as test but for emergency doorbell
    else if(strcmp(topic, "alerts") == 0 && strcmp(msg, "e-door") == 0){
    Serial.println(F("Emergency Doorbell alert received"));
    //digitalWrite(ALERT_PIN, HIGH);
    digitalWrite(COIL_PIN, HIGH);
    EDoorbell();
    alertActive = true;
    alertStart = millis();
  }

  //Same as test but for regular doorbell
  else if(strcmp(topic, "alerts") == 0 && strcmp(msg, "door") == 0){
    Serial.println(F("Doorbell alert received"));
    digitalWrite(ALERT_PIN, HIGH);
    digitalWrite(COIL_PIN, HIGH);
    Doorbell();
    alertActive = true;
    alertStart = millis();
  }

  //Same as test but for emergency alerts
  else if(strcmp(topic, "alerts") == 0 && strcmp(msg, "alert") == 0){
    Serial.println(F("Alert received"));
    //digitalWrite(ALERT_PIN, HIGH);
    digitalWrite(COIL_PIN, HIGH);
    call911();
    alertActive = true;
    alertStart = millis();

  }

}

//Connects to the mqtt broker
bool connectMqtt(){
  //If we connected properly, subscribe to all the necessary channels and send a message to Pi that we are here
  if(mqtt.connect(DEVICE_ID, MQTT_USER, MQTT_PASS)){
    mqtt.subscribe("devices/ping");
    mqtt.subscribe("alerts");
    //Pass device id to Pi
    mqtt.publish("devices/status", DEVICE_ID);
    //Print that we are connected
    Serial.println("MQTT connected");
    return true;
  }
  //Print that we failed to connect, and what state we are in
  Serial.print("MQTT failed, rc=");
  Serial.println(mqtt.state());
  return false;
}

//Set up code that is run in the loop
void setup() {
  // Start serial comms
  Serial.begin(115200);
 // pinMode(ALERT_PIN, OUTPUT);
 //Set all pins to low
  pinMode(COIL_PIN, OUTPUT);
  //digitalWrite(ALERT_PIN, LOW);
  digitalWrite(COIL_PIN, LOW);

  //Set up all leds and print that we did so
  FastLED.addLeds<LED_TYPE, LED_PIN, COLOR_ORDER>(leds, NUM_LEDS);
  FastLED.setBrightness(BRIGHTNESS);
  FastLED.setMaxPowerInVoltsAndMilliamps(5, 1000);
  Serial.println("LEDS Ready");

  //Start ethernet client
  Serial.println("Starting ethernet...");
  Ethernet.begin(mac, ip, gateway, gateway, subnet);  // mac, ip, dns, gateway, subnet
  delay(1000);

  //If we don't have a shield, say so
  if (Ethernet.hardwareStatus() == EthernetNoHardware) {
    Serial.println(F("No Ethernet shield detected"));
  }
  //If the ethernet link is off, say so
  if (Ethernet.linkStatus() == LinkOFF) {
    Serial.println(F("Cable not connected / no link"));
  }
  //Print out IP
  Serial.print("IP: ");
  Serial.println(Ethernet.localIP());

//Set the mqtt server and callback
  mqtt.setServer(MQTT_HOST, MQTT_PORT);
  mqtt.setCallback(onMessage);
}

//What the arduino runs over and over again
void loop() {
  // put your main code here, to run repeatedly:
  //Maintain the ethernet connection
  Ethernet.maintain();
  //If we have run the alert for the proper amount of time, let it end
  if(alertActive && millis() - alertStart >= ALERT_DURATION_MS) {
    Serial.println("Letting alert pass");
    //digitalWrite(ALERT_PIN, LOW);
    digitalWrite(COIL_PIN, LOW);
    alertActive = false;
  }

  //if we are no longer connected to mqtt, attempt to reconnect if we have waited enough time
  if(!mqtt.connected()){
    if(millis() - lastReconnectAttempt > RECONNECT_INTERVAL_MS){
      lastReconnectAttempt = millis();
      connectMqtt();
    }
  }
  //Otherwise, check in on the mqtt
  else{
    mqtt.loop();
  }

  //Update alert variables
  updateAlert();
}


void call911(){
  startAlert(MODE_911, 10000UL);
}

void EDoorbell() {
  startAlert(MODE_EDOORBELL, 60000UL);
}

void Doorbell(){
  startAlert(MODE_DOORBELL, 10000UL);
}

void TestButton() {
  Serial.println("TestButton");
  startAlert(MODE_TEST, 10000UL);
}

//Start a new alert
void startAlert(Mode newMode, unsigned long newDuration) {
  //Set mode and duration to desired mode, reset lastSecond
  mode = newMode;
  duration = newDuration;
  lastSecond = -1;
}

//Function for updating alerts, runs every loop
void updateAlert() {
  //Don't care about result if we don't have active alert
  if(mode == OFF){
    return;
  }

  //Check how long alert has been active
  unsigned long elapsed = millis() - alertStart;
  
  //If we are past duration, end the alert
  if (elapsed >= duration) {
    mode = OFF;
    allOff();
    Serial.println("Turned lights off");
    return;
  }
  //Update last second if it is not the same as last time we checked
  long second = elapsed/1000;
  if (second == lastSecond){
    return;
  }
  lastSecond = second;

  //Configure leds based on alert type
  if (mode == MODE_911) {
    for(int i = 0; i < NUM_LEDS; i++){
      bool on = ((i + second) % 2 == 0);
      leds[i] = on ? CRGB::Red : CRGB::Black;
    }
  }

  else if (mode == MODE_EDOORBELL) {
    for(int i = 0 ; i < NUM_LEDS; i++) {
      leds[i] = (i % 2 == 0) ? ORANGE : CRGB::Red;
    }
  }

  else if (mode == MODE_DOORBELL) {
    fill_solid(leds, NUM_LEDS, ORANGE);
  }

  else if(mode == MODE_TEST) {
    fill_solid(leds, NUM_LEDS, CRGB::Blue);
  }

  FastLED.show();
}

//Turn all the LEDs off
void allOff() {
  fill_solid(leds, NUM_LEDS, CRGB::Black);
  FastLED.show();
}
