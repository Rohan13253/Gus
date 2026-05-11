"""
Gus Emotion Engine
"""
from enum import Enum
from typing import Optional

class Emotion(str, Enum):
    IDLE       = "EMO_IDLE"       # ADDED: The true default resting face
    HAPPY      = "EMO_HAPPY"
    EXCITED    = "EMO_EXCITED"
    THINKING   = "EMO_THINKING"
    CONFUSED   = "EMO_CONFUSED"
    SLEEPY     = "EMO_SLEEPY"
    LISTENING  = "EMO_LISTENING"
    SAD        = "EMO_SAD"
    SPEAKING   = "EMO_SPEAKING"
    STUDY      = "EMO_STUDY"
    CHILD      = "EMO_CHILD"
    ALARM      = "EMO_ALARM"
    ALERT      = "EMO_ALERT"
    PRIVACY    = "EMO_PRIVACY"

MODE_DEFAULT_EMOTION: dict[str, Emotion] = {
    "normal":  Emotion.IDLE,      # Changed to use the IDLE face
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
    # Removed "i'm sorry" and "unfortunately" so Gus doesn't look sad when just apologizing!
    (["sad", "that's tough", "heartbreaking", "terrible news"], Emotion.SAD), 
    (["wow", "amazing", "incredible", "fantastic", "excellent", "great job", "congratulations"], Emotion.EXCITED),
    (["hehe", "haha", "fun", "play", "game", "story", "let's play", "yay"], Emotion.CHILD),
    (["go on", "tell me more", "i'm listening", "please continue"], Emotion.LISTENING),
    (["sleep", "goodnight", "rest", "relax", "take it easy", "i'm tired"], Emotion.SLEEPY),
    (["the answer is", "by definition", "according to", "formula", "equation", "theorem"], Emotion.STUDY),
    (["hello", "hi", "hey", "good morning", "good afternoon", "welcome", "happy", "glad"], Emotion.HAPPY),
]

class GusEmotionEngine:
    def __init__(self) -> None:
        self.current_mode: str = "normal"
        self.current_emotion: Emotion = Emotion.IDLE

    def on_mode_change(self, mode: str) -> dict:
        self.current_mode = mode
        emotion = MODE_DEFAULT_EMOTION.get(mode, Emotion.IDLE)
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
        """
        Dynamically changes Gus's face based on room temperature.
        """
        if temp_c < 28.0:
            new_emo = Emotion.SLEEPY  # Cold room = Cozy/Sleepy
        elif temp_c >= 34.0:
            new_emo = Emotion.ALERT   # Very hot room = Alert/Sweaty
        else:
            new_emo = Emotion.IDLE    # Normal temp = Standard resting face
            
        if new_emo != self.current_emotion:
            self.current_emotion = new_emo
            return self._packet(new_emo)
        return None

    def _classify(self, text: str) -> Emotion:
        lower = text.lower()
        for keywords, emotion in _RULES:
            if any(kw in lower for kw in keywords):
                return emotion
        return MODE_DEFAULT_EMOTION.get(self.current_mode, Emotion.IDLE)

    @staticmethod
    def _packet(emotion: Emotion, animate: bool = False) -> dict:
        return {"type": "set_emotion", "emotion": emotion.value, "animate": animate}