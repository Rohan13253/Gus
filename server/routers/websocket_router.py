"""
WebSocket Router — Gus v2.4
Fixes vs previous version:
  1. text_to_pcm() is sync (gTTS blocks) — wrapped in asyncio.to_thread
  2. send_audio_to_esp() now chunks by sentence to prevent ESP32 power brownouts!
  3. sensor_data handled correctly in CASE B
  4. All blocking calls (Whisper, LLM, TTS) run in thread pool
  5. finally block ensures connection always removed from active list
"""

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from typing import List
import json
import re
import wave
import io
import asyncio
from enum import Enum

from gtts import gTTS
from pydub import AudioSegment

from server.services.ai_engine import get_ai_engine
from server.services.hardware_bridge import execute_frontend_command, get_hardware_bridge
from server.services.transcriber import Transcriber
from server.services.audio_processor import AudioProcessor
from server.services.emotion_engine import GusEmotionEngine

router = APIRouter()
active_connections: List[WebSocket] = []

brain       = get_ai_engine()
transcriber = Transcriber()
bridge      = get_hardware_bridge()
processor   = AudioProcessor(sample_rate=16000, channels=1, bit_depth=16)


# ═══════════════════════════════════════════════════════════════
#  TTS  —  SYNC function, run via asyncio.to_thread
# ═══════════════════════════════════════════════════════════════

def _sync_text_to_pcm(text: str) -> bytes:
    tts = gTTS(text=text, lang='en', tld='co.in')
    mp3_io = io.BytesIO()
    tts.write_to_fp(mp3_io)
    mp3_io.seek(0)
    
    audio = AudioSegment.from_file(mp3_io, format="mp3")
    # Clean Mono, 16kHz
    audio = audio.set_frame_rate(16000).set_channels(1).set_sample_width(2)
    audio = audio.normalize()
    return audio.raw_data 

async def send_audio_to_esp(websocket: WebSocket, text: str):
    print(f"\n[Flow] Breaking response into safe sentences...")
    
    # 1. Split the massive paragraph into short, safe sentences
    sentences = re.split(r'(?<=[.!?]) +', text.strip())

    for index, sentence in enumerate(sentences):
        if not sentence.strip():
            continue

        print(f"🎙️ Generating TTS for Sentence {index + 1}: {sentence}")
        pcm = await asyncio.to_thread(_sync_text_to_pcm, sentence)
        if not pcm:
            continue

        CHUNK = 1024
        total_sent = 0

        # 2. Stream the short sentence safely
        for i in range(0, len(pcm), CHUNK):
            chunk = pcm[i:i + CHUNK]
            try:
                await websocket.send_bytes(chunk)
                total_sent += len(chunk)
                await asyncio.sleep(0.038) # Matches 16kHz playback speed perfectly
            except Exception as e:
                print(f"⚠️ Stream interrupted on sentence {index + 1}: {e}")
                return # Exit safely if ESP32 dropped

        print(f"[TTS] ✅ Sent Sentence {index + 1} ({total_sent} bytes)")

        # 3. THE LIFESAVER: The Breathing Room
        # Wait 1.5 seconds before sending the next sentence.
        # This prevents the Wi-Fi spike from overlapping with speaker power draw.
        print("⏳ Pausing for 1.5s to let ESP32 power stabilize...")
        await asyncio.sleep(0.8)

    print("[TTS] 🏁 Entire response finished.")

# ═══════════════════════════════════════════════════════════════
#  WebSocket endpoint
# ═══════════════════════════════════════════════════════════════

@router.websocket("/audio")
async def websocket_audio_endpoint(websocket: WebSocket):
    await websocket.accept()
    active_connections.append(websocket)
    print(f"✅ Client Connected: {websocket.client}")

    waiting_for_age    = False
    emotion            = GusEmotionEngine()
    audio_buffer       = bytearray()
    silence_frames     = 0
    MAX_SILENCE_FRAMES = 25
    MIN_AUDIO_BYTES    = 16000

    try:
        while True:
            data = await websocket.receive()

            # ── CASE A: Binary audio from mic ────────────────────────
            if "bytes" in data:
                chunk = data["bytes"]

                try:
                    _, metadata = processor.process_audio_chunk(chunk)
                    is_silence  = metadata["is_silence"]
                except Exception:
                    is_silence = False

                if not is_silence and len(audio_buffer) == 0:
                    await websocket.send_json(emotion.on_user_speaking())

                if not is_silence:
                    audio_buffer.extend(chunk)
                    silence_frames = 0
                else:
                    if len(audio_buffer) > 0:
                        silence_frames += 1
                        audio_buffer.extend(chunk)

                if silence_frames > MAX_SILENCE_FRAMES:
                    if len(audio_buffer) > MIN_AUDIO_BYTES:
                        print(f"🎙️  Utterance complete — {len(audio_buffer)} bytes")

                        wav_io = io.BytesIO()
                        with wave.open(wav_io, 'wb') as wf:
                            wf.setnchannels(1)
                            wf.setsampwidth(2)
                            wf.setframerate(16000)
                            wf.writeframes(bytes(audio_buffer))
                        wav_data = wav_io.getvalue()

                        text = await asyncio.to_thread(
                            transcriber.transcribe_audio, wav_data
                        )

                        if text and len(text.strip()) > 1:
                            print(f"🎤 Voice Heard: {text}")
                            lower_text = text.lower()
                            await websocket.send_json(emotion.on_thinking())

                            if waiting_for_age:
                                age_match = re.search(r"\d+", lower_text)
                                if age_match:
                                    age = int(age_match.group(0))
                                    brain.set_age(age)
                                    brain.set_mode("child")
                                    waiting_for_age = False
                                    await websocket.send_json(emotion.on_mode_change("child"))
                                    response_text = f"Got it! You are {age} years old. I am now Gus Junior! Ready to play?"
                                    await bridge.send_command("LED", "GREEN_BLINK")
                                    await websocket.send_json({"type": "ai_response", "text": response_text})
                                    await websocket.send_json(emotion.on_speaking())
                                    await send_audio_to_esp(websocket, response_text)
                                else:
                                    response_text = "I didn't catch that number. How old are you?"
                                    await websocket.send_json({"type": "ai_response", "text": response_text})
                                    await websocket.send_json(emotion.on_speaking())
                                    await send_audio_to_esp(websocket, response_text)

                            elif "child mode" in lower_text or "kids mode" in lower_text or "junior" in lower_text:
                                print("🤖 Intent: CHILD MODE")
                                if brain.user_age:
                                    brain.set_mode("child")
                                    await websocket.send_json(emotion.on_mode_change("child"))
                                    response_text = f"Switching to Child Mode for age {brain.user_age}!"
                                    await bridge.send_command("LED", "GREEN_BLINK")
                                    await websocket.send_json({"type": "ai_response", "text": response_text})
                                    await websocket.send_json(emotion.on_speaking())
                                    await send_audio_to_esp(websocket, response_text)
                                else:
                                    waiting_for_age = True
                                    response_text = "Sure thing! But first, how old are you?"
                                    await websocket.send_json({"type": "ai_response", "text": response_text})
                                    await websocket.send_json(emotion.on_speaking())
                                    await send_audio_to_esp(websocket, response_text)

                            elif "study" in lower_text or "focus" in lower_text:
                                print("🤖 Intent: STUDY")
                                waiting_for_age = False
                                brain.set_mode("study")
                                await bridge.send_command("LED", "BLUE")
                                await websocket.send_json(emotion.on_mode_change("study"))
                                response_text = "Study Mode Activated. I am now your strict tutor."
                                await websocket.send_json({"type": "ai_response", "text": response_text})
                                await websocket.send_json(emotion.on_speaking())
                                await send_audio_to_esp(websocket, response_text)

                            elif "alarm" in lower_text or "emergency" in lower_text or "security" in lower_text:
                                print("🤖 Intent: ALARM")
                                waiting_for_age = False
                                brain.set_mode("alarm")
                                await bridge.send_command("BUZZER", "ON")
                                await bridge.send_command("LED", "RED_BLINK")
                                await websocket.send_json(emotion.on_mode_change("alarm"))
                                await websocket.send_json({"type": "alert", "message": "SECURITY BREACH DETECTED"})
                                response_text = "ALARM TRIGGERED. Security protocols active."
                                await websocket.send_json({"type": "ai_response", "text": response_text})
                                await websocket.send_json(emotion.on_speaking())
                                await send_audio_to_esp(websocket, response_text)

                            elif "normal" in lower_text or "relax" in lower_text:
                                print("🤖 Intent: NORMAL")
                                waiting_for_age = False
                                brain.set_mode("normal")
                                await bridge.send_command("LED", "GREEN")
                                await websocket.send_json(emotion.on_mode_change("normal"))
                                response_text = "Returning to Normal Mode. Systems green."
                                await websocket.send_json({"type": "ai_response", "text": response_text})
                                await websocket.send_json(emotion.on_speaking())
                                await send_audio_to_esp(websocket, response_text)

                            else:
                                ai_response = await asyncio.to_thread(
                                    brain.process_user_input, text
                                )
                                print(f"💡 AI Says: {ai_response}")
                                await websocket.send_json(emotion.from_response(ai_response))
                                await websocket.send_json({"type": "ai_response", "text": ai_response})
                                await websocket.send_json(emotion.on_speaking())
                                await send_audio_to_esp(websocket, ai_response)
                                await websocket.send_json(emotion.on_mode_change(brain.current_mode))

                    audio_buffer.clear()
                    silence_frames = 0

            # ── CASE B: Text / JSON ──────────────────────────────────
            elif "text" in data:
                raw_text = data["text"]
                print(f"📩 Text received: {raw_text}")

                try:
                    message  = json.loads(raw_text)
                    msg_type = message.get("type", "")

                    if msg_type == "sensor_data":
                        temp = float(message.get("temp", 25.0))
                        hum  = float(message.get("hum",  50.0))
                        print(f"[Sensor] 🌡  {temp:.1f}°C  💧 {hum:.0f}%")
                        emo_packet = emotion.from_temperature(temp)
                        if emo_packet:
                            await websocket.send_json(emo_packet)

                    elif msg_type == "command":
                        cmd_type = message.get("command", "")
                        if cmd_type == "study_mode":
                            waiting_for_age = False
                            await bridge.send_command("LED", "BLUE")
                            brain.set_mode("study")
                            await websocket.send_json(emotion.on_mode_change("study"))
                        elif cmd_type == "trigger_alarm":
                            waiting_for_age = False
                            await bridge.send_command("BUZZER", "ON")
                            await bridge.send_command("LED", "RED_BLINK")
                            brain.set_mode("alarm")
                            await websocket.send_json(emotion.on_mode_change("alarm"))
                            await websocket.send_json({"type": "alert", "message": "MANUAL ALARM TRIGGERED"})
                        elif cmd_type == "normal_mode":
                            waiting_for_age = False
                            await bridge.send_command("LED", "GREEN")
                            brain.set_mode("normal")
                            await websocket.send_json(emotion.on_mode_change("normal"))
                        elif cmd_type == "privacy_mode":
                            waiting_for_age = False
                            await bridge.send_command("LED", "OFF")
                            brain.set_mode("privacy")
                            await websocket.send_json(emotion.on_mode_change("privacy"))
                        await websocket.send_json({"status": "ack", "msg": "Command Executed"})

                except json.JSONDecodeError:
                    ai_response = await asyncio.to_thread(
                        brain.process_user_input, raw_text
                    )
                    await websocket.send_json(emotion.from_response(ai_response))
                    await websocket.send_json({"type": "ai_response", "text": ai_response})
                    await websocket.send_json(emotion.on_speaking())
                    await send_audio_to_esp(websocket, ai_response)
                    await websocket.send_json(emotion.on_mode_change(brain.current_mode))

    except WebSocketDisconnect:
        print(f"❌ Client Disconnected: {websocket.client}")
    except Exception as e:
        print(f"⚠️ WebSocket error: {e}")
    finally:
        # Always clean up — even if an unexpected exception fires
        if websocket in active_connections:
            active_connections.remove(websocket)