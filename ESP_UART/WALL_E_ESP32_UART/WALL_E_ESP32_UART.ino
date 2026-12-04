#include <WebServer.h>
#include <WiFi.h>

// --- Network Configurations ---
const char *ssid = "WALL-E_AP";
const char *password = "password123";

IPAddress local_IP(192, 168, 4, 17);
IPAddress gateway(192, 168, 4, 1);
IPAddress subnet(255, 255, 255, 0);

WebServer server(80);

// --- L293D Motor Shield Shift Register Pins ---
#define DIR_CLK    16
#define DIR_EN     17
#define DIR_SER     5
#define DIR_LATCH  18

// PWM Pins for motor speed (All 4 motors)
#define PWM_M1     19
#define PWM_M2     23
#define PWM_M3     25
#define PWM_M4     26

#define PWM_FREQ   1000
#define PWM_RES    8

// --- Motor Default Timing & Speeds ---
#define MOTOR_SPEED         200  // Straight speed (0-255)
#define TURN_SPEED          170  // Turning speed (0-255)
#define DEFAULT_MOVE_MS    2000  // Forward/Backward default time (2s)
#define DEFAULT_TURN_MS     450  // Left/Right ~90 degree turn time (450ms)

// --- Hardwired UART2 link to Raspberry Pi ---
#define PI_RX_PIN  4    // ESP32 RX <- Pi GPIO14 (Pin 8)
#define PI_TX_PIN  27   // ESP32 TX -> Pi GPIO15 (Pin 10)
#define UART_BAUD  115200

// Dynamic Motor Auto-Stop Timer
unsigned long motorStartTime = 0;
unsigned long currentMotorDuration = 0;
bool motorRunning = false;

// --- System State & Circular Buffer for Logs ---
String currentEyeState = "IDLE";
String currentImageB64 = "";
const int MAX_LOGS = 20;
String logBuffer[MAX_LOGS];
int logIndex = 0;

// --- Static HTML Dashboard stored in Flash (PROGMEM) ---
static const char INDEX_HTML[] PROGMEM = R"rawliteral(<!DOCTYPE html><html><head>
<title>WALL-E Hardware Debug & Eye Display</title>
<meta name='viewport' content='width=device-width, initial-scale=1'>
<style>
body { font-family: 'Segoe UI', Arial, sans-serif; background-color: #121214; color: #f4f4f9; padding: 15px; margin: 0; }
.container { max-width: 850px; margin: 0 auto; }
h2 { color: #ff9f1c; text-align: center; margin-bottom: 15px; font-weight: 600; text-transform: uppercase; letter-spacing: 1px; }
.visor-box { background: #000; border: 3px solid #333; border-radius: 20px; padding: 25px; margin-bottom: 20px; box-shadow: 0 0 20px rgba(0,210,255,0.2); text-align: center; position: relative; }
.eye-frame { display: flex; justify-content: center; align-items: center; gap: 40px; height: 130px; }
.eye { width: 90px; height: 90px; background: #00d2ff; border-radius: 50%; box-shadow: 0 0 25px #00d2ff, inset 0 0 15px #fff; transition: all 0.2s ease-in-out; position: relative; }
.eye-status-tag { margin-top: 15px; font-family: monospace; font-size: 1.1em; color: #ff9f1c; letter-spacing: 2px; }
@keyframes talk { 0%, 100% { transform: scaleY(1); } 50% { transform: scaleY(0.3); } }
.state-EYES_TALKING .eye, .state-SPEAK .eye { animation: talk 0.25s infinite alternate; background: #00ff88; box-shadow: 0 0 25px #00ff88; }
.state-LISTEN .eye { transform: scale(1.15); background: #45f3ff; box-shadow: 0 0 35px #45f3ff; }
@keyframes pulse { 0% { opacity: 0.3; } 100% { opacity: 1; } }
.state-THINK .eye { animation: pulse 0.5s infinite alternate; background: #ffbe0b; box-shadow: 0 0 25px #ffbe0b; }
.state-HAPPY .eye { border-radius: 50% 50% 15% 15%; transform: scaleY(0.8); background: #ff007f; box-shadow: 0 0 25px #ff007f; }
.state-ANGRY .eye.left { transform: rotate(20deg) scaleY(0.7); background: #ff3333; box-shadow: 0 0 25px #ff3333; }
.state-ANGRY .eye.right { transform: rotate(-20deg) scaleY(0.7); background: #ff3333; box-shadow: 0 0 25px #ff3333; }
.state-SAD .eye.left { transform: rotate(-15deg) scaleY(0.7); background: #3a86ff; }
.state-SAD .eye.right { transform: rotate(15deg) scaleY(0.7); background: #3a86ff; }
.state-STOP .eye { background: #333; box-shadow: none; }
#console { background-color: #0b0c10; border: 1px solid #1f242d; border-radius: 10px; padding: 15px; height: 300px; overflow-y: auto; font-family: 'Courier New', monospace; font-size: 0.9em; box-shadow: inset 0 0 10px rgba(0,0,0,0.8); }
.log-entry { margin-bottom: 6px; line-height: 1.3; border-left: 3px solid #333; padding-left: 8px; }
.cmd-in { color: #00ff88; border-color: #00ff88; }
.cmd-exec { color: #ff9f1c; border-color: #ff9f1c; }
.sys-info { color: #00d2ff; border-color: #00d2ff; }
</style>
<script>
setInterval(function() {
  var xhttp = new XMLHttpRequest();
  xhttp.onreadystatechange = function() {
    if (this.readyState == 4 && this.status == 200) {
      var parts = this.responseText.split('|||');
      var state = parts[0] ? parts[0].trim() : 'IDLE';
      var logsHtml = parts.length > 1 ? parts[1] : '';
      var imgB64 = parts.length > 2 ? parts[2].trim() : '';
      var visor = document.getElementById('visor');
      visor.className = 'visor-box state-' + state;
      document.getElementById('state-text').innerText = 'STATE: ' + state;
      var imgContainer = document.getElementById('camera-preview');
      if (imgB64.length > 0) {
        imgContainer.innerHTML = "<img src='data:image/jpeg;base64," + imgB64 + "' style='width:160px; height:120px; border-radius:10px; border:2px solid #00d2ff; box-shadow: 0 0 15px rgba(0, 210, 255, 0.5);'>";
        imgContainer.style.display = 'block';
      } else {
        imgContainer.style.display = 'none';
        imgContainer.innerHTML = '';
      }
      var el = document.getElementById('console');
      var isScrolledToBottom = el.scrollHeight - el.clientHeight <= el.scrollTop + 2;
      el.innerHTML = logsHtml;
      if(isScrolledToBottom) { el.scrollTop = el.scrollHeight; }
    }
  };
  xhttp.open('GET', '/getStatus', true);
  xhttp.send();
}, 250);
</script></head><body><div class='container'>
<h2>WALL-E AI Companion Screen Preview</h2>
<div id='visor' class='visor-box state-IDLE'>
  <div class='eye-frame'><div class='eye left'></div><div class='eye right'></div></div>
  <div id='state-text' class='eye-status-tag'>STATE: IDLE</div>
</div>
<div id='camera-preview' style='display:none; text-align:center; margin-bottom:15px;'></div>
<div id='console'>Initializing Console...</div>
<footer style='text-align:center; margin-top:10px; color:#555; font-size:0.8em;'>ESP32 Live Screen Mirror | IP: 192.168.4.17</footer>
</div></body></html>)rawliteral";

void appendLog(String message) {
  unsigned long ms = millis();
  String timestamp = "[" + String(ms / 1000.0, 2) + "s] ";
  logBuffer[logIndex] = timestamp + message;
  logIndex = (logIndex + 1) % MAX_LOGS;
  Serial.println(timestamp + message);
}

void handleRoot() {
  server.send_P(200, "text/html", INDEX_HTML);
}

void handleGetStatus() {
  String logsHtml = "";
  for (int i = 0; i < MAX_LOGS; i++) {
    int idx = (logIndex + i) % MAX_LOGS;
    if (logBuffer[idx].length() > 0) {
      String line = logBuffer[idx];
      if (line.indexOf("UART2 Rx:") != -1 || line.indexOf("USB Rx:") != -1) {
        logsHtml += "<div class='log-entry cmd-in'>" + line + "</div>";
      } else if (line.indexOf("Executed:") != -1 || line.indexOf("Motor:") != -1) {
        logsHtml += "<div class='log-entry cmd-exec'>" + line + "</div>";
      } else {
        logsHtml += "<div class='log-entry sys-info'>" + line + "</div>";
      }
    }
  }
  String response = currentEyeState + "|||" + logsHtml + "|||" + currentImageB64;
  server.send(200, "text/plain", response);
}

void shiftWrite(uint8_t data) {
  digitalWrite(DIR_LATCH, LOW);
  shiftOut(DIR_SER, DIR_CLK, MSBFIRST, data);
  digitalWrite(DIR_LATCH, HIGH);
}

void setMotorSpeeds(int speed) {
  ledcWrite(PWM_M1, speed);
  ledcWrite(PWM_M2, speed);
  ledcWrite(PWM_M3, speed);
  ledcWrite(PWM_M4, speed);
}

void motorForward(unsigned long duration = DEFAULT_MOVE_MS, int speed = MOTOR_SPEED) {
  shiftWrite(0xD8);
  setMotorSpeeds(speed);
  currentMotorDuration = duration;
  motorStartTime = millis();
  motorRunning = true;
  appendLog("Motor: FORWARD (" + String(duration) + "ms)");
}

void motorBackward(unsigned long duration = DEFAULT_MOVE_MS, int speed = MOTOR_SPEED) {
  shiftWrite(0x27);
  setMotorSpeeds(speed);
  currentMotorDuration = duration;
  motorStartTime = millis();
  motorRunning = true;
  appendLog("Motor: BACKWARD (" + String(duration) + "ms)");
}

void motorLeft(unsigned long duration = DEFAULT_TURN_MS, int speed = TURN_SPEED) {
  shiftWrite(0xC6);
  setMotorSpeeds(speed);
  currentMotorDuration = duration;
  motorStartTime = millis();
  motorRunning = true;
  appendLog("Motor: LEFT turn (" + String(duration) + "ms)");
}

void motorRight(unsigned long duration = DEFAULT_TURN_MS, int speed = TURN_SPEED) {
  shiftWrite(0x39);
  setMotorSpeeds(speed);
  currentMotorDuration = duration;
  motorStartTime = millis();
  motorRunning = true;
  appendLog("Motor: RIGHT turn (" + String(duration) + "ms)");
}

void motorStop() {
  shiftWrite(0x00);
  setMotorSpeeds(0);
  motorRunning = false;
  appendLog("Motor: STOPPED");
}

void executeCommand(const char *cmd) {
  if (!cmd || cmd[0] == '\0') return;

  // 1. Handle Image Payload first
  if (strncmp(cmd, "IMG:", 4) == 0) {
    currentImageB64 = (cmd + 4);
    appendLog("Executed: Camera Frame Updated");
    return;
  } else if (strcmp(cmd, "IMG_CLEAR") == 0) {
    currentImageB64 = "";
    appendLog("Executed: Camera Frame Cleared");
    return;
  } else if (strcmp(cmd, "PING") == 0) {
    return;
  }

  // 2. Handle Packet Format -> DIRECTION:DURATION:SPEED
  char cmdCopy[128];
  strncpy(cmdCopy, cmd, sizeof(cmdCopy) - 1);
  cmdCopy[sizeof(cmdCopy) - 1] = '\0';

  char *firstColon = strchr(cmdCopy, ':');
  if (firstColon != nullptr) {
    *firstColon = '\0';
    char *dir = cmdCopy;
    char *rest = firstColon + 1;

    unsigned long dur = (strcmp(dir, "LEFT") == 0 || strcmp(dir, "RIGHT") == 0) ? DEFAULT_TURN_MS : DEFAULT_MOVE_MS;
    int spd = (strcmp(dir, "LEFT") == 0 || strcmp(dir, "RIGHT") == 0) ? TURN_SPEED : MOTOR_SPEED;

    char *secondColon = strchr(rest, ':');
    if (secondColon != nullptr) {
      *secondColon = '\0';
      long parsedDur = atol(rest);
      int parsedSpd = atoi(secondColon + 1);
      if (parsedDur > 0) dur = (unsigned long)constrain(parsedDur, 50, 10000);
      if (parsedSpd > 0) spd = constrain(parsedSpd, 0, 255);
    } else {
      long parsedDur = atol(rest);
      if (parsedDur > 0) dur = (unsigned long)constrain(parsedDur, 50, 10000);
    }

    if (strcmp(dir, "FORWARD") == 0) { motorForward(dur, spd); return; }
    else if (strcmp(dir, "BACKWARD") == 0) { motorBackward(dur, spd); return; }
    else if (strcmp(dir, "LEFT") == 0) { motorLeft(dur, spd); return; }
    else if (strcmp(dir, "RIGHT") == 0) { motorRight(dur, spd); return; }
    else if (strcmp(dir, "STOP") == 0) { motorStop(); return; }
  }

  // 3. Simple Motor Commands
  if (strcmp(cmd, "FORWARD") == 0) { motorForward(); return; }
  else if (strcmp(cmd, "BACKWARD") == 0) { motorBackward(); return; }
  else if (strcmp(cmd, "LEFT") == 0) { motorLeft(); return; }
  else if (strcmp(cmd, "RIGHT") == 0) { motorRight(); return; }
  else if (strcmp(cmd, "STOP") == 0) { motorStop(); return; }

  // 4. Eye State Commands
  if (strcmp(cmd, "EYES_TALKING") == 0 || strcmp(cmd, "SPEAK") == 0) currentEyeState = "EYES_TALKING";
  else if (strcmp(cmd, "EYES_NORMAL") == 0 || strcmp(cmd, "IDLE") == 0) currentEyeState = "IDLE";
  else if (strcmp(cmd, "EYES_THINKING") == 0 || strcmp(cmd, "THINK") == 0) currentEyeState = "THINK";
  else if (strcmp(cmd, "LISTEN") == 0) currentEyeState = "LISTEN";
  else if (strcmp(cmd, "HAPPY") == 0) currentEyeState = "HAPPY";
  else if (strcmp(cmd, "ANGRY") == 0) currentEyeState = "ANGRY";
  else if (strcmp(cmd, "SAD") == 0) currentEyeState = "SAD";
  else if (strcmp(cmd, "BOOT") == 0) currentEyeState = "IDLE";
  else {
    if (strlen(cmd) > 1) {
      appendLog(String("REJECTED unknown command -> '") + cmd + "'");
    }
    return;
  }

  appendLog("Executed: Eye State -> " + currentEyeState);
}

// --- Non-Blocking Byte-Level Serial Poller ---
static char uart2Buf[6144];
static size_t uart2Len = 0;

static char usbBuf[6144];
static size_t usbLen = 0;

void pollSerial(Stream &port, char *buf, size_t &len, size_t cap, const char *tag) {
  while (port.available() > 0) {
    int c = port.read();
    if (c < 0) break;

    if (c == '\n' || c == '\r') {
      if (len > 0) {
        buf[len] = '\0';
        // Process command
        if (strncmp(buf, "IMG:", 4) == 0) {
          currentImageB64 = (buf + 4);
          appendLog("Executed: Camera Frame Updated");
          port.println("ACK_IMG");
        } else if (strcmp(buf, "IMG_CLEAR") == 0) {
          currentImageB64 = "";
          port.println("ACK_IMG_CLEAR");
        } else if (strcmp(buf, "PING") == 0) {
          port.println("ACK_PONG");
        } else {
          if (strcmp(tag, "UART2") == 0) {
            appendLog(String("UART2 Rx: Received command -> '") + buf + "'");
          } else {
            appendLog(String("USB Rx: Received command -> '") + buf + "'");
          }
          executeCommand(buf);
          port.print("ACK_");
          port.println(buf);
        }
        len = 0;
      }
    } else {
      if (c >= 32 && c <= 126) {
        if (len + 1 < cap) {
          buf[len++] = (char)c;
        } else {
          // Buffer overflow protection: reset
          len = 0;
        }
      }
    }
  }
}

void setup() {
  Serial.begin(115200);

  Serial2.setRxBufferSize(8192);
  Serial2.begin(UART_BAUD, SERIAL_8N1, PI_RX_PIN, PI_TX_PIN);
  Serial2.setTimeout(35);

  currentImageB64.reserve(6144);

  appendLog("System Booting Up...");

  pinMode(DIR_CLK, OUTPUT);
  pinMode(DIR_EN, OUTPUT);
  pinMode(DIR_SER, OUTPUT);
  pinMode(DIR_LATCH, OUTPUT);

  digitalWrite(DIR_EN, LOW);
  shiftWrite(0x00);

  ledcAttach(PWM_M1, PWM_FREQ, PWM_RES);
  ledcAttach(PWM_M2, PWM_FREQ, PWM_RES);
  ledcAttach(PWM_M3, PWM_FREQ, PWM_RES);
  ledcAttach(PWM_M4, PWM_FREQ, PWM_RES);
  setMotorSpeeds(0);

  appendLog("Motor Shield Initialized");

  WiFi.softAPConfig(local_IP, gateway, subnet);
  WiFi.softAP(ssid, password);

  appendLog("Soft-AP Live at http://192.168.4.17");

  server.on("/", handleRoot);
  server.on("/getStatus", handleGetStatus);
  server.begin();
}

void loop() {
  server.handleClient();

  if (motorRunning && (millis() - motorStartTime >= currentMotorDuration)) {
    motorStop();
  }

  pollSerial(Serial2, uart2Buf, uart2Len, sizeof(uart2Buf), "UART2");
  pollSerial(Serial, usbBuf, usbLen, sizeof(usbBuf), "USB");
}
