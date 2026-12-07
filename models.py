from enum import StrEnum
from typing import Protocol

class LoopMode(StrEnum):
    OFF = "off"
    TRACK = "track"
    LIST = "list"

class PlaybackState(StrEnum):
    IDLE = "idle"
    LOADING = "loading"
    PLAYING = "playing"
    PAUSED = "paused"
    RECOVERING = "recovering"

class Track(Protocol):


