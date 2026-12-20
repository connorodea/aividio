"""
Canonical Cast Registry (`Cast 1` – `Cast 4`) for `bls_engine` (`ff`).

Persists the 4 official 4-character MS Paint casts (16 characters total) and
maps `1..4` / `cast_1..cast_4` to their deterministic rig modules, settings,
archetypes, and voice profiles.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

REGISTRY_JSON_PATH = Path(__file__).resolve().parent / "cast_registry.json"

CANONICAL_CASTS: Dict[str, Dict[str, Any]] = {
    "cast_1": {
        "cast_id": "cast_1",
        "cast_number": 1,
        "title": "CAST 1 - OUTBACK CRYPTIDS",
        "series_slug": "outback_cryptids",
        "rig_module": "bls_engine.lineup_seg1",
        "setting": "Dusty Red-Earth Billabong Clearing at dusk (ochre dirt, eucalyptus silhouettes, tin esky)",
        "characters": [
            {
                "id": "macka",
                "name": "MACKA",
                "slot": 0,
                "archetype": "Shaggy slate-grey Bush Yowie in cork-string slouch hat & maroon singlet",
                "voice_style": "Deep gravelly baritone",
                "reference_line": "Yeah nah, waterhole's humming again.",
            },
            {
                "id": "skink",
                "name": "SKINK",
                "slot": 1,
                "archetype": "Turquoise-and-sand thorny devil lizard mutant with brow spikes, uneven yellow eyes & ripped orange hi-vis vest",
                "voice_style": "Raspy quick voice",
                "reference_line": "Told ya not to chuck batteries in it.",
            },
            {
                "id": "wombo",
                "name": "WOMBO",
                "slot": 2,
                "archetype": "Stocky barrel-chested brown wombat bloke in navy shearer singlet with nose Band-Aid & blue tin mug",
                "voice_style": "Slow drawl",
                "reference_line": "Tastes alright if ya boil it twice.",
            },
            {
                "id": "binny",
                "name": "BINNY",
                "slot": 3,
                "archetype": "Lanky white-and-black bin-chicken ibis mutant with curved dark beak, backwards green servo cap & trackie jacket",
                "voice_style": "Dry croak",
                "reference_line": "Dibsed that floating pie wrapper.",
            },
        ],
    },
    "cast_2": {
        "cast_id": "cast_2",
        "cast_number": 2,
        "title": "CAST 2 - ROADHOUSE CREW",
        "series_slug": "roadhouse_crew",
        "rig_module": "bls_engine.lineup_seg2",
        "setting": "Sun-Baked Highway Servo Diner Counter & Pie Warmer",
        "characters": [
            {
                "id": "stevo",
                "name": "STEVO",
                "slot": 0,
                "archetype": "Sunburnt long-haul truckie with thick horseshoe mo, mullet, speed-dealer sunnies on forehead & blue singlet",
                "voice_style": "Booming Aussie bloke (en-au+m3)",
                "reference_line": "Blew two tyres dodging a glowing roo.",
            },
            {
                "id": "shazza",
                "name": "SHAZZA",
                "slot": 1,
                "archetype": "No-nonsense roadhouse fry-cook with tall bleached bun, crooked horn-rim glasses, teal apron & steel tongs",
                "voice_style": "Dry deadpan fry-cook (en-au+f3)",
                "reference_line": "Sauce is sixty cents extra love.",
            },
            {
                "id": "grub",
                "name": "GRUB",
                "slot": 2,
                "archetype": "Rotund warty olive-brown cane-toad mechanic in grease-stained red overalls & wrench",
                "voice_style": "Low croaky mutter (en-au+croak)",
                "reference_line": "Alternator's fulla green ants mate.",
            },
            {
                "id": "fergo",
                "name": "FERGO",
                "slot": 3,
                "archetype": "Lanky sun-bleached surfie drifter with dreads, white zinc nose stripe, huge cosmic pupils & purple tie-dye tee",
                "voice_style": "Spaced-out surfie drawl (en-au+m7)",
                "reference_line": "The pie warmer just winked at me.",
            },
        ],
    },
    "cast_3": {
        "cast_id": "cast_3",
        "cast_number": 3,
        "title": "CAST 3 - SHED INVENTORS",
        "series_slug": "shed_inventors",
        "rig_module": "bls_engine.lineup_seg3",
        "setting": "Corrugated-Tin Backyard Shed with pegboard tools & glowing lawnmower core",
        "characters": [
            {
                "id": "brucey",
                "name": "BRUCEY",
                "slot": 0,
                "archetype": "Grizzled bush welder with bushy beard, brass welding goggles on forehead & leather apron over red flannel",
                "voice_style": "Gritty rumble",
                "reference_line": "Bolted a microwave to the Victa.",
            },
            {
                "id": "zappa",
                "name": "ZAPPA",
                "slot": 1,
                "archetype": "Frazzled white cockatoo-mutant inventor with spiky yellow sulphur crest, cracked spectacles & lab coat",
                "voice_style": "Twitchy nasal voice",
                "reference_line": "Technically it cuts grass yesterday.",
            },
            {
                "id": "chook",
                "name": "CHOOK",
                "slot": 2,
                "archetype": "Burly square-jawed ex-footy brickie with cauliflower ears, flat-top buzzcut & green-gold hoops jersey",
                "voice_style": "Flat baritone",
                "reference_line": "Long as it chills a six-pack.",
            },
            {
                "id": "tazza",
                "name": "TAZZA",
                "slot": 3,
                "archetype": "Compact scruffy black Tasmanian devil critter with white chest slash, jagged underbite fang & red beanie",
                "voice_style": "Gravelly rasp",
                "reference_line": "Stand back I'm pulling the cord.",
            },
        ],
    },
    "cast_4": {
        "cast_id": "cast_4",
        "cast_number": 4,
        "title": "CAST 4 - SHIRE RIVALS",
        "series_slug": "shire_rivals",
        "rig_module": "bls_engine.lineup_seg4",
        "setting": "Suburban Cul-De-Sac Fibro Fence, Wheelie Bin & Gumtree",
        "characters": [
            {
                "id": "neville",
                "name": "NEVILLE",
                "slot": 0,
                "archetype": "Crusty retired bylaw stickler in khaki safari shirt, sun visor, bushy grey brows & clipboard",
                "voice_style": "Clipped grumpy voice",
                "reference_line": "Your nature strip is levitating.",
            },
            {
                "id": "dougie",
                "name": "DOUGIE",
                "slot": 1,
                "archetype": "Relaxed bearded dad in terry-towelling yellow bucket hat, sky-blue polo & stubbie in hand",
                "voice_style": "Warm slow drawl",
                "reference_line": "Council only mows up to three feet.",
            },
            {
                "id": "kazza",
                "name": "KAZZA",
                "slot": 2,
                "archetype": "Deadpan bush-mystic neighbour with wild auburn frizz, crystal pendant & patchwork poncho",
                "voice_style": "Calm serene monotone",
                "reference_line": "Mercury's parked in your driveway.",
            },
            {
                "id": "swoop",
                "name": "SWOOP",
                "slot": 3,
                "archetype": "Tall bipedal black-and-white magpie ranger in tiny fluorescent council hi-vis vest & amber stare",
                "voice_style": "Metallic Aussie drawl",
                "reference_line": "Permits expired last Tuesday mate.",
            },
        ],
    },
}


def normalize_cast_key(cast_selector: str | int) -> str:
    raw = str(cast_selector).strip().lower().replace("-", "_").replace(" ", "_")
    if raw in {"1", "cast1", "cast_1", "outback_cryptids"}:
        return "cast_1"
    if raw in {"2", "cast2", "cast_2", "roadhouse_crew"}:
        return "cast_2"
    if raw in {"3", "cast3", "cast_3", "shed_inventors"}:
        return "cast_3"
    if raw in {"4", "cast4", "cast_4", "shire_rivals"}:
        return "cast_4"
    raise KeyError(f"Unknown cast selector '{cast_selector}'. Valid casts: cast_1, cast_2, cast_3, cast_4 (or 1..4).")


def get_cast(cast_selector: str | int) -> Dict[str, Any]:
    return CANONICAL_CASTS[normalize_cast_key(cast_selector)]


def list_casts(cast_selector: Optional[str] = None) -> List[Dict[str, Any]]:
    if cast_selector:
        return [get_cast(cast_selector)]
    return [CANONICAL_CASTS[f"cast_{i}"] for i in range(1, 5)]


def write_registry_json(out_path: Path = REGISTRY_JSON_PATH) -> Path:
    payload = {
        "schema_version": "1.0.0",
        "default_cast": "cast_1",
        "cast_count": 4,
        "character_count": 16,
        "casts": CANONICAL_CASTS,
    }
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return out_path
