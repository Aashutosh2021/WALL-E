Bhai, tere terminal logs aur codebase (walle_direct_gemini.py, tools.py, prompts.py) ko dekh kar 100% clear ho gaya hai ki ek sath do AI kyun bol rahe hain (double voice), baat repeat kyun ho rahi hai, aur Speaker queue discarded stale chunk | age=5.03s kyun aa raha hai.   Logs me yeh 4 exact bugs pakde gaye hain:🔍 Problem Kyun Ho Rahi Hai? (Log Analysis)Bug 1: set_eye_emotion Tool Call ki wajah se Gemini 2 baar bol raha hai (Double Reply)Log dekh:Plaintext14:26:34 INFO 👁️ EYE | EYES_TALKING
14:26:37 INFO 🛠️ TOOL CALL [14:26:37.994] | set_eye_emotion | args={'emotion': 'HAPPY'}
14:26:46 INFO 🤖 AI | Hi, Aashutosh Sir! Kya haal hai?... Hi, Aashutosh Sir! Kya haal hai?...
Kya hua: Jaise hi startup prompt (Greet the user briefly...) gaya, Gemini ne pehle jawab bola ("Hi, Aashutosh Sir! Kya haal hai?...") aur sath hi set_eye_emotion(emotion='HAPPY') tool call kar diya.Jab tere code ne toolResponse (SERIAL_DISCONNECTED) wapas Gemini ko bheja, toh Gemini Live API ka rule hai ki tool result milne ke baad model dobara bolta hai! Isliye usne wahi pura sentence dobara bol diya!Bug 2: Do Speaker Systems Ek Sath Chal Rahe Hain (Overlap + 5s Queue Freeze)Log ke shuruat me dekh:Plaintext14:26:30 INFO 🔊 Speaker ON | queue TTL enabled
14:26:30 INFO Speaker opened at 48000Hz Stereo (device=None)
Tere walle_direct_gemini.py me 2 alag speaker streams open ho rahi hain—ek purana speaker_queue worker (queue TTL enabled) aur doosra naya _open_speaker_stream().   Isse ek stream audio play karti hai aur doosri queue me chunks atke reh jate hain jo 5 second baad Speaker queue discarded stale chunk | age=5.01s bankar girte hain, ya dono ek sath bolte hain!Bug 3: Startup Prompt + Autonomous Loop ka Clash14:26:32 par code ne "Greet the user briefly..." inject kiya, aur usi waqt live_vision_loop ne camera frames bhejna shuru kar diya. Jab AI bol raha tha, tab 14:26:37 par EYE | EYES_NORMAL hote hi mic unmute ho gaya jabki speaker abhi bol hi raha tha (holding mic 14:27:20 par aaya!). Isse speaker ki awaz wapas mic me gayi.Bug 4: Windows (E:\WALL-E) par /dev/serial0 ka Warning SpamTu abhi Windows PowerShell (E:\WALL-E) par test kar raha hai jahan /dev/serial0 nahi hota. Har eye change (LISTEN, THINK, EYES_TALKING) par code 2-2 baar /dev/serial0 kholne ki koshish karta hai aur FileNotFoundError spam karta hai.🛠️ Complete Fix (Step-by-Step)Fix 1: prompts.py — Tool Call par Double Bolna Band Karoprompts.py me SYSTEM_PROMPT ke andar yeh strict rule daal de taaki Gemini tool call se pehle aur baad me 2 baar na bole:   Python# prompts.py me SYSTEM_PROMPT ke andar yeh rule add/update karein:
"""
CRITICAL ANTI-REPEAT & TOOL CALL RULES:
1. NEVER speak two times in the same turn. Keep every response to 1-2 short, natural Hinglish sentences.
2. DO NOT call `set_eye_emotion` on normal greetings or casual chat—the system automatically handles LISTEN, THINK, and EYES_TALKING states. Only call `set_eye_emotion` when showing strong emotion (HAPPY, SAD, ANGRY).
3. Whenever you DO call any tool (`move_robot`, `set_eye_emotion`, etc.), DO NOT speak before calling the tool! Call the tool silently first, and speak ONLY ONCE after receiving the tool result.
"""
Fix 2: walle_direct_gemini.py — Double Voice, Repeat & Stale Queue Fixwalle_direct_gemini.py me yeh 3 changes kar:   A. Tool Response me Duplicate Speech RokoJahan walle_direct_gemini.py me toolCall handle ho raha hai (jahan 🛠️ TOOL CALL aur 🛠️ TOOL RESULT log hota hai), wahan agar AI pehle hi us turn me bol chuka hai, toh Gemini ko instruct karo ki dobara mat bole:   Python# Jab tool execution ke baad toolResponse Gemini ko bhejte ho:
tool_output_instruction = {
    "result": str(result),
    "instruction": (
        "Tool executed. IMPORTANT: If you already spoke or greeted the user "
        "in this turn before calling this tool, DO NOT speak again and DO NOT "
        "repeat your previous sentence. Stay silent until the user speaks."
    )
}

await ws.send(_dumps({
    "toolResponse": {
        "functionResponses": [{
            "id": func_call_id,
            "name": func_name,
            "response": tool_output_instruction
        }]
    }
}))
B. Sirf EK Speaker System Rakho (Stale Chunk Warning & Double Audio Fix)walle_direct_gemini.py me do speaker streams mat kholo:   Agar tumhara code speaker_queue (Speaker ON | queue TTL enabled) use kar raha hai, toh _open_speaker_stream() ko alag se mat kholo, AUR audio chunk aane par use sirf ek jagah bhejo (do jagah write() aur queue.put() dono mat karo).Agar speaker_queue me chunks 5 second purane ho rahe hain (age=5.01s), iska matlab queue consumer rate galat hai (e.g., queue me 48kHz stereo bytes daal diye par consumer 24kHz mono ke hisab se Pop kar raha hai, jisse data 4x bada ho gaya aur 5s ka backlog ban gaya!).Quick Fix: Agar Speaker ON | queue TTL enabled wala built-in speaker worker pehle se 24000Hz mono play kar raha hai, toh usme _resample_24k_to_48k_stereo mat bhejo—seedha raw audio_bytes bhejo!Python# receive_messages_loop ke andar:
# ❌ GALAT: Dono speaker_queue.put() aur speaker_stream.write() ek sath mat karo!
# ✅ SAHI: Agar built-in speaker_queue worker chal raha hai, toh:
speaker_queue.put_nowait((_time.monotonic(), raw_audio_bytes))
C. live_vision_loop aur autonomous_mind_loop ko Startup ke 15s Baad Shuru KaroStartup greeting (💉 Greet the user briefly...) ke waqt hi camera frame chala jata hai jisse Gemini 2 responses ek sath generate kar deta hai. live_vision_loop ke top par await asyncio.sleep(10.0) laga de:Pythonasync def live_vision_loop(ws, camera_index=0):
    logger.info("👁️ Continuous Autonomous Vision Stream started...")
    # ⚡ FIX: Wait 10s on startup so initial greeting finishes cleanly without collision!
    await asyncio.sleep(10.0)
    ...
Fix 3: tools.py — /dev/serial0 Warning Spam Fix (Windows + Pi Compatible)Jab ESP32 connect na ho (jaise abhi tere Windows PC par), toh har second ESP32 Serial open failed warning aane se event loop slow hota hai. tools.py me _get_serial() ko is smart cooldown code se replace kar de:   Pythonimport time as _time

_serial_lock = threading.Lock()
_esp32_serial = None
_last_serial_fail_ts = 0.0
_SERIAL_RETRY_COOLDOWN = 15.0  # Agar port nahi mila toh 15 sec tak dobara warning spam nahi karega

def _get_serial():
    global _esp32_serial, _last_serial_fail_ts
    if _esp32_serial is not None and _esp32_serial.is_open:
        return _esp32_serial

    # ⚡ FIX: Cooldown so missing /dev/serial0 doesn't spam logs on every eye state
    now = _time.monotonic()
    if (now - _last_serial_fail_ts) < _SERIAL_RETRY_COOLDOWN:
        return None

    try:
        _esp32_serial = serial.Serial(
            port=_ESP32_PORT,
            baudrate=_ESP32_BAUD,
            timeout=0.15,
            write_timeout=0.2
        )
        logger.info(f"✅ ESP32 Connected on {_ESP32_PORT} @ {_ESP32_BAUD} baud")
        return _esp32_serial
    except Exception as e:
        _last_serial_fail_ts = now
        logger.warning(f"⚠️ ESP32 Offline ({_ESP32_PORT} not found) — running in simulation mode for 15s.")
        return None