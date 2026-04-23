"""
WebSocket Router for real-time audio streaming.
Handles "/ws/audio" connection from ESP32; text commands and binary audio.

v2 additions:
  - Emotion engine integration (sends set_emotion packets to ESP32)
  - Binary PCM audio pushed back to ESP32 for MAX98357A speaker playback
  - Per-connection session state (no more global waiting_for_age)
  - Sensor data → emotion temperature mapping
"""

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from typing import List, Optional
import json
import re
import wave
from gtts import gTTS
from pydub import AudioSegment
import io
import asyncio

from server.services.ai_engine import get_ai_engine
from server.services.hardware_bridge import execute_frontend_command, get_hardware_bridge
from server.services.transcriber import Transcriber
from server.services.audio_processor import AudioProcessor
from server.services.emotion_engine import GusEmotionEngine   # ← NEW

router = APIRouter()
active_connections: List[WebSocket] = []

brain      = get_ai_engine()
transcriber = Transcriber()
bridge      = get_hardware_bridge()
processor   = AudioProcessor(sample_rate=16000, channels=1, bit_depth=16)


# ═══════════════════════════════════════════════════════════════
#  TTS → PCM helper
#  Converts text to raw 16-bit 16kHz mono PCM bytes that the
#  MAX98357A can play directly.
#
#  If you are using piper-tts or another local TTS:
#    pip install piper-tts
#  If you are using gTTS / ElevenLabs, swap the body of this
#  function — the interface stays the same.
# ═══════════════════════════════════════════════════════════════

async def text_to_pcm(text: str):
    try:
        # 1. Get MP3 from Google TTS
        tts = gTTS(text=text, lang='en', tld='co.in') # 'co.in' gives him an Indian accent!
        mp3_io = io.BytesIO()
        tts.write_to_fp(mp3_io)
        mp3_io.seek(0)
        
        # 2. Convert MP3 to Raw 16-bit 16kHz Mono PCM for the ESP32
        audio = AudioSegment.from_file(mp3_io, format="mp3")
        audio = audio.set_frame_rate(16000).set_channels(1).set_sample_width(2)
        
        
        return audio.raw_data
    except Exception as e:
        print(f"[TTS] Error: {e}")
        return None



async def send_audio_to_esp(websocket: WebSocket, text: str):
    """
    Convert text to PCM and stream it back to the ESP32 as binary WebSocket frames.
    The ESP32's MAX98357A will play it via I2S.
    Sends in 512-byte chunks to match the ESP32 DMA buffer size.
    """
    pcm = await text_to_pcm(text)
    if not pcm:
        # No TTS available — server-side fallback (dashboard or bridge)
        await bridge.send_command("SAY", text)
        return

    CHUNK = 512
    total_sent = 0
    for i in range(0, len(pcm), CHUNK):
        chunk = pcm[i:i + CHUNK]
        await websocket.send_bytes(chunk)
        total_sent += len(chunk)
        await asyncio.sleep(0.030)   # yield to event loop between chunks

    print(f"[TTS] ✅ Sent {total_sent} bytes of audio to ESP32 for '{text[:40]}...'")


# ═══════════════════════════════════════════════════════════════
#  WebSocket endpoint
# ═══════════════════════════════════════════════════════════════

@router.websocket("/audio")
async def websocket_audio_endpoint(websocket: WebSocket):
    await websocket.accept()
    active_connections.append(websocket)
    print(f"✅ Client Connected: {websocket.client}")

    # ── Per-connection session state (fixes the global variable bug) ──
    waiting_for_age = False
    emotion = GusEmotionEngine()   # each connection gets its own instance

    # ── VAD audio buffer ──
    audio_buffer  = bytearray()
    silence_frames = 0
    MAX_SILENCE_FRAMES = 25
    MIN_AUDIO_BYTES    = 16000

    try:
        while True:
            data = await websocket.receive()

            # ── CASE A: Binary Audio from mic ────────────────────────
            if "bytes" in data:
                chunk = data["bytes"]

                try:
                    _, metadata   = processor.process_audio_chunk(chunk)
                    is_silence    = metadata["is_silence"]
                except Exception:
                    is_silence = False

                # First non-silent chunk → show LISTENING emotion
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

                        # Convert raw PCM → WAV for Whisper
                        wav_io = io.BytesIO()
                        with wave.open(wav_io, 'wb') as wf:
                            wf.setnchannels(1)
                            wf.setsampwidth(2)
                            wf.setframerate(16000)
                            wf.writeframes(bytes(audio_buffer))
                        wav_data = wav_io.getvalue()

                        text = transcriber.transcribe_audio(wav_data)

                        if text:
                            print(f"🎤 Voice Heard: {text}")
                            lower_text = text.lower()

                            # Show THINKING while we compute a response
                            await websocket.send_json(emotion.on_thinking())

                            # ── 1. Waiting for age ────────────────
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

                            # ── 2. Mode: Child ────────────────────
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

                            # ── 3. Mode: Study ────────────────────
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

                            # ── 4. Mode: Alarm ────────────────────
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

                            # ── 5. Mode: Normal ───────────────────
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

                            # ── 6. General AI response ────────────
                            else:
                                ai_response = brain.process_user_input(text)
                                print(f"💡 AI Says: {ai_response}")

                                # Classify emotion from response text
                                await websocket.send_json(emotion.from_response(ai_response))
                                await websocket.send_json({"type": "ai_response", "text": ai_response})

                                # Animate speaking mouth while audio plays
                                await websocket.send_json(emotion.on_speaking())
                                await send_audio_to_esp(websocket, ai_response)

                                # Restore resting emotion after speaking
                                await websocket.send_json(emotion.on_mode_change(brain.current_mode))

                    audio_buffer.clear()
                    silence_frames = 0

            # ── CASE B: Text / JSON from frontend ────────────────────
            elif "text" in data:
                raw_text = data["text"]
                print(f"📩 Text received: {raw_text}")
                try:
                    message = json.loads(raw_text)
                    msg_type = message.get("type", "")

                    if msg_type == "command":
                        cmd_type = message.get("command")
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

                    elif msg_type == "sensor_data":
                        # Temperature → sleepiness emotion
                        temp = message.get("temp", 25.0)
                        emo_packet = emotion.from_temperature(temp)
                        if emo_packet:
                            await websocket.send_json(emo_packet)

                except json.JSONDecodeError:
                    ai_response = brain.process_user_input(raw_text)
                    await websocket.send_json(emotion.from_response(ai_response))
                    await websocket.send_json({"type": "ai_response", "text": ai_response})
                    await websocket.send_json(emotion.on_speaking())
                    await send_audio_to_esp(websocket, ai_response)
                    await websocket.send_json(emotion.on_mode_change(brain.current_mode))

    except WebSocketDisconnect:
        if websocket in active_connections:
            active_connections.remove(websocket)
        print(f"❌ Client Disconnected: {websocket.client}")
    except Exception as e:
        print(f"⚠️ WebSocket error: {e}")
        if websocket in active_connections:
            active_connections.remove(websocket)
