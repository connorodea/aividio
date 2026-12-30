"""
Schemas, Character Bible, and Classic MS Paint 28-Color Palette for `bls_engine`.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple


class CharacterID(str, Enum):
    GAZZA = "gazza"       # Burly heavy-browed Aussie bloke in red singlet & stubbies (original silhouette)
    DONNY = "donny"       # Reddish-ochre Outback Bunyip / Bush Yeti in battered yellow bucket hat & cork strings
    KIZZA = "kizza"       # Sunburnt mullet neighbour in blue check flannel & trucker cap
    BAZZ = "bazz"         # Bush mechanic in navy mechanic overalls, welding goggles on forehead & oil-stained beard
    CLAZZA = "clazza"     # Blue-tongued lizard/cane-toad mutant in purple footy guernsey (original bush creature)
    MAGPIE = "magpie"     # Ominous cosmic bush magpie / portal sentinel


class SeriesID(str, Enum):
    BUSH_MECHANICS = "bush_mechanics"       # Series 1: Gazza & Bazz's backyard shed/verandah inventions
    TUCKER_BOX_ODYSSEY = "tucker_box_odyssey"  # Series 2: Donny & Clazza's outback roadhouse / servo adventures
    COUNCIL_WARS = "council_wars"           # Series 3: Kizza vs. the boys over suburban shire bylaws & portals


class EmotionState(str, Enum):
    NEUTRAL = "neutral"
    SQUINT = "squint"
    WIDE_EYED = "wide_eyed"
    RAGE = "rage"
    STONED_BLISS = "stoned_bliss"
    COSMIC_AWE = "cosmic_awe"


class CameraShot(str, Enum):
    WIDE_ESTABLISHING = "wide_establishing"
    TWO_SHOT = "two_shot"
    CLOSEUP_LEFT = "closeup_left"
    CLOSEUP_RIGHT = "closeup_right"
    EXTREME_EYES = "extreme_eyes"
    COSMIC_ZOOM_OUT = "cosmic_zoom_out"


class SettingID(str, Enum):
    KITCHEN_TABLE = "kitchen_table"
    BACK_VERANDAH = "back_verandah"
    BUSH_CLEARING = "bush_clearing"
    SERVO_CARPARK = "servo_carpark"
    BEACH_HEADLAND = "beach_headland"
    COSMIC_VOID = "cosmic_void"


# Classic Windows XP / 7 MS Paint RGB Palette + Aussie Bush Tones (0 anti-aliasing)
MS_PAINT_PALETTE: Dict[str, Tuple[int, int, int]] = {
    "black": (0, 0, 0),
    "white": (255, 255, 255),
    "dark_grey": (84, 84, 84),
    "light_grey": (192, 192, 192),
    "red_singlet": (220, 28, 28),
    "dark_red": (136, 0, 21),
    "orange_sun": (255, 127, 39),
    "yellow_hat": (255, 242, 0),
    "amber_gold": (238, 180, 34),
    "bush_green": (34, 139, 34),
    "bush_dark": (18, 86, 24),
    "lime_clazza": (140, 210, 45),
    "sky_day": (112, 188, 248),
    "sky_dusk": (235, 110, 72),
    "sky_night": (14, 18, 42),
    "ocean_blue": (0, 112, 192),
    "flannel_blue": (42, 82, 158),
    "purple_void": (98, 28, 148),
    "magenta_nebula": (212, 44, 168),
    "skin_tan": (232, 178, 132),
    "skin_sunburnt": (224, 138, 108),
    "yowie_fur": (118, 74, 38),
    "yowie_fur_dark": (78, 46, 20),
    "dirt_ochre": (196, 132, 68),
    "wood_brown": (138, 88, 44),
    "wall_cream": (238, 230, 198),
    "bloodshot_pink": (255, 182, 182),
    "stubbie_amber": (168, 92, 20),
}


@dataclass
class CharacterProfile:
    char_id: str
    display_name: str
    archetype: str
    voice_pitch_semitones: float
    speaking_rate: float
    lowpass_hz: int
    gravel_drive: float
    catchphrases: List[str]
    primary_color: str
    secondary_color: str
    fish_voice_id: str = "fbc14faf0ae34ab5a87832ca467ef8b9"


CHARACTER_BIBLE: Dict[str, CharacterProfile] = {
    CharacterID.GAZZA.value: CharacterProfile(
        char_id="gazza",
        display_name="Gazza",
        archetype="Burly heavy-browed unit in a red singlet with zero patience for Kizza's antics",
        voice_pitch_semitones=-2.6,
        speaking_rate=0.92,
        lowpass_hz=3800,
        gravel_drive=1.30,
        catchphrases=["Hmph.", "Yeah nah.", "You're dreamin' mate.", "Get out of my yard, Kizza."],
        primary_color="red_singlet",
        secondary_color="skin_tan",
        fish_voice_id="fbc14faf0ae34ab5a87832ca467ef8b9",  # Aussie Sniper base
    ),
    CharacterID.DONNY.value: CharacterProfile(
        char_id="donny",
        display_name="Donny the Yowie",
        archetype="Philosophical shaggy bush Yowie in a yellow bucket hat who casually bends spacetime",
        voice_pitch_semitones=-1.2,
        speaking_rate=0.86,
        lowpass_hz=3900,
        gravel_drive=1.18,
        catchphrases=["wadiyatalkinabeet", "sniff", "Yeah mate, it's just frequency.", "Follow the magpie, Gaz."],
        primary_color="yowie_fur",
        secondary_color="yellow_hat",
        fish_voice_id="d2e75a3e3fd6419893057c02a375a113",  # Raspy stoner philosopher
    ),
    CharacterID.KIZZA.value: CharacterProfile(
        char_id="kizza",
        display_name="Kizza",
        archetype="High-strung neighbour who complains about council bins and gets launched into orbit",
        voice_pitch_semitones=1.8,
        speaking_rate=1.08,
        lowpass_hz=4500,
        gravel_drive=1.05,
        catchphrases=["Gazza! Your lawnmower's leaking dark matter!", "I'm calling the shire council!"],
        primary_color="flannel_blue",
        secondary_color="skin_sunburnt",
        fish_voice_id="fbc14faf0ae34ab5a87832ca467ef8b9",
    ),
    CharacterID.BAZZ.value: CharacterProfile(
        char_id="bazz",
        display_name="Bazz",
        archetype="Chain-smoking hi-vis tradie who treats interdimensional portals like a faulty alternator",
        voice_pitch_semitones=-3.8,
        speaking_rate=0.94,
        lowpass_hz=3300,
        gravel_drive=1.50,
        catchphrases=["Cashie job mate.", "She'll be right.", "Needs a bit of WD-40."],
        primary_color="yellow_hat",
        secondary_color="skin_tan",
        fish_voice_id="fbc14faf0ae34ab5a87832ca467ef8b9",
    ),
    CharacterID.CLAZZA.value: CharacterProfile(
        char_id="clazza",
        display_name="Clazza",
        archetype="Oddly polite lime-green bush mutant who absorbs all kinetic punishment",
        voice_pitch_semitones=3.2,
        speaking_rate=0.90,
        lowpass_hz=4300,
        gravel_drive=1.0,
        catchphrases=["Oh, lovely morning boys!", "My epidermis is tingling!"],
        primary_color="lime_clazza",
        secondary_color="purple_void",
        fish_voice_id="e686ae649ee44f219a108aacba206c1a",
    ),
}


@dataclass
class DialogueLine:
    speaker: str  # CharacterID value or "pause"
    text: str
    emotion: str = EmotionState.NEUTRAL.value
    pause_after_sec: float = 0.65
    sfx_cue: Optional[str] = None  # "sniff", "lighter_flick", "stubbie_crack", "magpie_warble", "cosmic_hum", "thud"


@dataclass
class SceneSpec:
    scene_index: int
    title: str
    setting: str  # SettingID value
    camera_shot: str  # CameraShot value
    music_mood: str  # "bush_cicadas", "verandah_acoustic", "servo_tension", "cosmic_odyssey"
    characters_present: List[str]
    lines: List[DialogueLine] = field(default_factory=list)
    ambient_hold_before_sec: float = 1.4
    ambient_hold_after_sec: float = 1.2


@dataclass
class EpisodeScript:
    episode_slug: str
    title: str
    logline: str
    scenes: List[SceneSpec]

    def to_dict(self) -> Dict:
        return asdict(self)

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        return path

    @classmethod
    def load(cls, path: Path) -> "EpisodeScript":
        raw = json.loads(path.read_text(encoding="utf-8"))
        scenes = []
        for s in raw.get("scenes", []):
            lines = [DialogueLine(**line_item) for line_item in s.get("lines", [])]
            s_copy = dict(s)
            s_copy["lines"] = lines
            scenes.append(SceneSpec(**s_copy))
        return cls(
            episode_slug=raw["episode_slug"],
            title=raw["title"],
            logline=raw.get("logline", ""),
            scenes=scenes,
        )
