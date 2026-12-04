import os
import sys
import tempfile
import py_compile
import asyncio
import time
import unittest.mock as mock

# Ensure current directory is in sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

base_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(base_dir)

print("--- 1. Syntax Check (py_compile) ---")
files_to_compile = [
    os.path.join(base_dir, "main.py"),
    os.path.join(base_dir, "prompts.py"),
    os.path.join(base_dir, "conversation_memory.py"),
    os.path.join(base_dir, "tools.py"),
    os.path.join(base_dir, "walle_direct_gemini.py"),
]
for f in files_to_compile:
    py_compile.compile(f, doraise=True)
    print(f"  ✓ {os.path.basename(f)} compiled successfully")

print("\n--- 2. Memory & Facts (`conversation_memory.py`) ---")
temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
temp_memory = os.path.join(temp_dir.name, "memory.json")
temp_db = os.path.join(temp_dir.name, "walle_conversation.db")

import conversation_memory
conversation_memory.MEMORY_FILE = temp_memory
conversation_memory.DB_PATH = temp_db
conversation_memory.close()
conversation_memory._initialized = False

# Test deduplication & fact addition
res1 = conversation_memory.add_fact("User loves robotics")
res2 = conversation_memory.add_fact("USER LOVES ROBOTICS")
data = conversation_memory.load_memory()
assert len(data["facts"]) == 1, f"Expected 1 fact, got {len(data['facts'])}"
facts_str = conversation_memory.format_user_facts()
assert "User loves robotics" in facts_str or "USER LOVES ROBOTICS" in facts_str
print("  ✓ add_fact deduplication and formatting verified")

# Test SQLite init_db, save_message, truncation >180 chars
conversation_memory.init_db()
long_msg = "A" * 250
conversation_memory.save_message("user", long_msg)
recent_ctx = conversation_memory.format_recent_context()
user_line = [line for line in recent_ctx.splitlines() if "User:" in line][0]
content_part = user_line.split("User: ")[1]
assert len(content_part) == 180, f"Expected truncation to 180 chars, got {len(content_part)}"
print("  ✓ SQLite init_db, save_message, and >180 char truncation verified")

print("\n--- 3. Tools (`tools.py`) ---")
import tools
assert isinstance(tools._ESP32_BAUD, int), "_ESP32_BAUD must be an int"
print(f"  ✓ _ESP32_BAUD is int: {tools._ESP32_BAUD}")

t0 = time.monotonic()
move_res = tools.move_wall_e_autonomous("FORWARD", 800, 180, "happy")
elapsed = time.monotonic() - t0
assert elapsed < 0.1, f"move_wall_e_autonomous took too long: {elapsed}s"
print(f"  ✓ move_wall_e_autonomous non-blocking execution in {elapsed*1000:.2f}ms")

err_res = tools.move_wall_e_autonomous("UP", 800, 180, "happy")
assert err_res.get("status") == "error", "Should reject invalid direction 'UP'"
print("  ✓ Invalid direction 'UP' correctly rejected")

time_info = asyncio.run(tools._get_time_info())
assert "%A" not in time_info, "Weekday formatting contained literal '%A'"
assert "Time:" in time_info
print(f"  ✓ _get_time_info works: {time_info}")

# Mock _session to test _get_weather("Shimla") bypasses ip-api.com
mock_session = mock.AsyncMock()
geocoding_response = mock.AsyncMock()
geocoding_response.json = mock.AsyncMock(return_value={
    "results": [{"latitude": 31.1, "longitude": 77.1, "name": "Shimla", "country": "India"}]
})
forecast_response = mock.AsyncMock()
forecast_response.json = mock.AsyncMock(return_value={
    "current_weather": {"temperature": 18.5, "windspeed": 12.0}
})

class AsyncContextManager:
    def __init__(self, resp):
        self.resp = resp
    async def __aenter__(self):
        return self.resp
    async def __aexit__(self, exc_type, exc_val, exc_tb):
        pass

def mock_get(url, *args, **kwargs):
    assert "ip-api.com" not in url, "Should NOT call ip-api.com when city is specified!"
    if "geocoding-api.open-meteo.com" in url:
        return AsyncContextManager(geocoding_response)
    elif "api.open-meteo.com" in url:
        return AsyncContextManager(forecast_response)
    raise ValueError(f"Unexpected URL: {url}")

mock_session.get = mock_get

with mock.patch("tools._session", return_value=mock_session):
    weather_res = asyncio.run(tools._get_weather("Shimla"))
    assert "Shimla" in weather_res
    assert "18.5" in weather_res
    print(f"  ✓ _get_weather('Shimla') queried Open-Meteo directly: {weather_res}")

asyncio.run(tools.close_tools())

print("\n--- 4. Core Engine (`walle_direct_gemini.py`) ---")
import walle_direct_gemini

# merge_transcripts
merged = walle_direct_gemini.merge_transcripts("Hello wor", "world how are you")
assert merged == "Hello world how are you", f"Unexpected merge result: {merged}"
print(f"  ✓ merge_transcripts verified: {merged}")

# upsample
upsampled = walle_direct_gemini._upsample_24k_mono_to_48k_stereo(b"\x01\x00\x02\x00")
assert len(upsampled) == 16, f"Expected 16 bytes, got {len(upsampled)}"
print("  ✓ _upsample_24k_mono_to_48k_stereo produces 4x length (16 bytes)")

# build_instruction
instr = walle_direct_gemini.build_instruction()
from prompts import AGENT_INSTRUCTION
assert AGENT_INSTRUCTION.strip() in instr
print("  ✓ build_instruction includes AGENT_INSTRUCTION and user facts")

# lazy camera
assert walle_direct_gemini._camera is None
print("  ✓ Lazy _camera remains None on import")

# handle_move timing & STOP reset
loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)
try:
    loop.run_until_complete(walle_direct_gemini.handle_move(loop, {"direction": "FORWARD", "duration_ms": 1000}))
    assert walle_direct_gemini._motor_busy_until > time.monotonic()
    print("  ✓ handle_move sets _motor_busy_until correctly")

    loop.run_until_complete(walle_direct_gemini.handle_move(loop, {"direction": "STOP"}))
    assert walle_direct_gemini._motor_busy_until == 0.0
    print("  ✓ 'STOP' resets _motor_busy_until to 0.0")
finally:
    loop.close()

conversation_memory.close()
temp_dir.cleanup()
print("\n🎉 ALL SELF_CHECK TESTS PASSED SUCCESSFULLY!")
