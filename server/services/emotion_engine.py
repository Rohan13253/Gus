"""
Gus Emotion Engine
"""
from enum import Enum
from typing import Optional

class Emotion(str, Enum):
    HAPPY      = "EMO_HAPPY"
    EXCITED    = "EMO_EXCITED"
    THINKING   = "EMO_THINKING"
    CONFUSED   = "EMO_CONFUSED"
    SLEEPY     = "EMO_SLEEPY"
    LISTENING  = "EMO_LISTENING"
    SAD        = "EMO_SAD"
    SPEAKING   = "EMO_SPEAKING"
    STUDY      = "EMO_STUDY"
    FOCUSED    = "EMO_FOCUSED"
    CHILD      = "EMO_CHILD"
    PLAYFUL    = "EMO_PLAYFUL"
    ALARM      = "EMO_ALARM"
    ALERT      = "EMO_ALERT"
    PRIVACY    = "EMO_PRIVACY"
    NORMAL     = "EMO_NORMAL"

MODE_DEFAULT_EMOTION: dict[str, Emotion] = {
    "normal":  Emotion.HAPPY,
    "study":   Emotion.STUDY,
    "child":   Emotion.CHILD,
    "alarm":   Emotion.ALARM,
    "privacy": Emotion.PRIVACY,
}

_RULES: list[tuple[list[str], Emotion]] = [
    (["alarm", "breach", "intruder", "security", "danger", "emergency"], Emotion.ALARM),
    (["warning", "caution", "careful", "alert"], Emotion.ALERT),
    (["let me think", "hmm", "interesting", "one moment", "calculating", "processing"], Emotion.THINKING),
    (["i'm not sure", "i'm confused", "unclear", "could you clarify", "what do you mean"], Emotion.CONFUSED),
    (["sorry to hear", "that's tough", "i'm sorry", "sad", "unfortunately"], Emotion.SAD),
    (["wow", "amazing", "incredible", "fantastic", "excellent", "great job", "congratulations"], Emotion.EXCITED),
    (["hehe", "haha", "fun", "play", "game", "story", "let's play", "yay"], Emotion.PLAYFUL),
    (["go on", "tell me more", "i'm listening", "please continue"], Emotion.LISTENING),
    (["sleep", "goodnight", "rest", "relax", "take it easy", "i'm tired"], Emotion.SLEEPY),
    (["the answer is", "by definition", "according to", "formula", "equation", "theorem"], Emotion.FOCUSED),
    (["hello", "hi", "hey", "good morning", "good afternoon", "welcome", "happy", "glad"], Emotion.HAPPY),
]

class GusEmotionEngine:
    def __init__(self) -> None:
        self.current_mode: str = "normal"
        self.current_emotion: Emotion = Emotion.HAPPY

    def on_mode_change(self, mode: str) -> dict:
        self.current_mode = mode
        emotion = MODE_DEFAULT_EMOTION.get(mode, Emotion.NORMAL)
        self.current_emotion = emotion
        return self._packet(emotion, animate=True)

    def on_user_speaking(self) -> dict:
        return self._packet(Emotion.LISTENING)

    def on_thinking(self) -> dict:
        return self._packet(Emotion.THINKING, animate=True)

    def on_speaking(self) -> dict:
        return self._packet(Emotion.SPEAKING, animate=True)

    def from_response(self, text: str) -> dict:
        emotion = self._classify(text)
        self.current_emotion = emotion
        return self._packet(emotion)

    def from_temperature(self, temp_c: float) -> Optional[dict]:
        if temp_c >= 32:
            new_emo = Emotion.SLEEPY
        else:
            return None
        if new_emo != self.current_emotion:
            self.current_emotion = new_emo
            return self._packet(new_emo)
        return None

    def _classify(self, text: str) -> Emotion:
        lower = text.lower()
        for keywords, emotion in _RULES:
            if any(kw in lower for kw in keywords):
                return emotion
        return MODE_DEFAULT_EMOTION.get(self.current_mode, Emotion.HAPPY)

    @staticmethod
    def _packet(emotion: Emotion, animate: bool = False) -> dict:
        return {"type": "set_emotion", "emotion": emotion.value, "animate": animate}
