"""
Big Lez-Style Deadpan Aussie & Cosmic Lore Script Generator (`story_writer.py`)

Follows Jarrad Wright's exact structural rhythm:
- Scene 1 (Mundane Suburbia / Kitchen or Verandah): Long ambient hold, cicadas buzzing, deadpan small talk about a meat pie, council bins, or a lawnmower.
- Scene 2 (The Neighbour / Tradie Friction): Kizza or Bazz shows up with an absurd complaint or dodgy cashie scheme; Donny drops a completely unhinged interdimensional observation as if it's normal.
- Scene 3 (The Servo / Bush Escalation): A mundane errand turns weird when Donny's recipe or bush shortcut tears a hole in the local spacetime continuum.
- Scene 4 (Cosmic Guitar Odyssey & Deadpan Snap-Back): Acoustic fingerpicking + cosmic synth drone while staring into the void, followed by a deadpan 3-word closer ("Yeah nah, fair enough.").
"""
from __future__ import annotations

import re
from typing import List

from .schemas import (
    CameraShot,
    CharacterID,
    DialogueLine,
    EpisodeScript,
    EmotionState,
    SceneSpec,
    SettingID,
)


def slugify_title(title: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")
    return s or "bls_episode_01"


class BLSScriptGenerator:
    @classmethod
    def generate_episode(cls, topic_or_title: str, series_id: str = "tucker_box_odyssey") -> EpisodeScript:
        title = topic_or_title.strip() or "The Haunted Chiko Roll"
        slug = slugify_title(title)

        if series_id == "bush_mechanics":
            series_title = "Outback Shed Mechanics"
            scenes: List[SceneSpec] = [
                SceneSpec(
                    scene_index=1,
                    title="Scene 01 - Morning in the Corrugated Tin Shed",
                    setting=SettingID.BACK_VERANDAH.value,
                    camera_shot=CameraShot.TWO_SHOT.value,
                    music_mood="bush_cicadas",
                    characters_present=[CharacterID.BAZZ.value, CharacterID.DONNY.value],
                    ambient_hold_before_sec=1.8,
                    ambient_hold_after_sec=1.4,
                    lines=[
                        DialogueLine(
                            speaker=CharacterID.BAZZ.value,
                            text=f"Righto Barnaby, pass us the twelve-millimetre socket. This lawnmower alternator is humming about '{title}'.",
                            emotion=EmotionState.SQUINT.value,
                            pause_after_sec=0.95,
                            sfx_cue="stubbie_crack",
                        ),
                        DialogueLine(
                            speaker=CharacterID.DONNY.value,
                            text="Yeah mate. I poured two-stroke and mango chutney in the carburettor, and now the spark plug is bending time.",
                            emotion=EmotionState.STONED_BLISS.value,
                            pause_after_sec=1.10,
                            sfx_cue="sniff",
                        ),
                        DialogueLine(
                            speaker=CharacterID.BAZZ.value,
                            text="You what? That's a brand new Victa two-stroke, Barnaby. Just hit it with the shifting spanner.",
                            emotion=EmotionState.NEUTRAL.value,
                            pause_after_sec=0.85,
                        ),
                    ],
                ),
                SceneSpec(
                    scene_index=2,
                    title="Scene 02 - Kipper Inspects the Tucker Box",
                    setting=SettingID.KITCHEN_TABLE.value,
                    camera_shot=CameraShot.CLOSEUP_LEFT.value,
                    music_mood="bush_cicadas",
                    characters_present=[CharacterID.CLAZZA.value, CharacterID.DONNY.value],
                    ambient_hold_before_sec=1.2,
                    ambient_hold_after_sec=1.2,
                    lines=[
                        DialogueLine(
                            speaker=CharacterID.CLAZZA.value,
                            text="Oh, lovely morning Rusty! My frill-neck scales are vibrating like a washing machine on spin cycle!",
                            emotion=EmotionState.WIDE_EYED.value,
                            pause_after_sec=0.80,
                        ),
                        DialogueLine(
                            speaker=CharacterID.DONNY.value,
                            text="Don't touch the purple exhaust fumes, Kipper. That's pure Nullarbor wormhole.",
                            emotion=EmotionState.STONED_BLISS.value,
                            pause_after_sec=1.10,
                            sfx_cue="cosmic_hum",
                        ),
                    ],
                ),
                SceneSpec(
                    scene_index=3,
                    title="Scene 03 - Rusty on the Verandah",
                    setting=SettingID.SERVO_CARPARK.value,
                    camera_shot=CameraShot.WIDE_ESTABLISHING.value,
                    music_mood="servo_tension",
                    characters_present=[CharacterID.BAZZ.value, CharacterID.CLAZZA.value],
                    ambient_hold_before_sec=1.5,
                    ambient_hold_after_sec=1.3,
                    lines=[
                        DialogueLine(
                            speaker=CharacterID.BAZZ.value,
                            text="She'll be right. Nothing a cable tie and half a roll of gaffer tape can't fix.",
                            emotion=EmotionState.SQUINT.value,
                            pause_after_sec=0.90,
                            sfx_cue="lighter_flick",
                        ),
                        DialogueLine(
                            speaker=CharacterID.CLAZZA.value,
                            text="The wheelbarrow just floated over theHills Hoist, Rusty!",
                            emotion=EmotionState.WIDE_EYED.value,
                            pause_after_sec=0.95,
                            sfx_cue="magpie_warble",
                        ),
                    ],
                ),
                SceneSpec(
                    scene_index=4,
                    title="Scene 04 - Outback Epiphany",
                    setting=SettingID.COSMIC_VOID.value,
                    camera_shot=CameraShot.COSMIC_ZOOM_OUT.value,
                    music_mood="cosmic_odyssey",
                    characters_present=[CharacterID.DONNY.value, CharacterID.GAZZA.value],
                    ambient_hold_before_sec=1.6,
                    ambient_hold_after_sec=1.8,
                    lines=[
                        DialogueLine(
                            speaker=CharacterID.DONNY.value,
                            text="Look at that, mate. Every shed between here and Alice Springs is running on three-phase gravy.",
                            emotion=EmotionState.COSMIC_AWE.value,
                            pause_after_sec=1.20,
                            sfx_cue="cosmic_hum",
                        ),
                        DialogueLine(
                            speaker=CharacterID.GAZZA.value,
                            text="Yeah nah. Fair enough. Chuck another Chiko roll in the deep fryer.",
                            emotion=EmotionState.NEUTRAL.value,
                            pause_after_sec=1.40,
                        ),
                    ],
                ),
            ]
        elif series_id == "council_wars":
            series_title = "Shire Council Wars"
            scenes = [
                SceneSpec(
                    scene_index=1,
                    title="Scene 01 - Nature Strip Inspection",
                    setting=SettingID.SERVO_CARPARK.value,
                    camera_shot=CameraShot.WIDE_ESTABLISHING.value,
                    music_mood="bush_cicadas",
                    characters_present=[CharacterID.BAZZ.value, CharacterID.CLAZZA.value],
                    ambient_hold_before_sec=1.6,
                    ambient_hold_after_sec=1.3,
                    lines=[
                        DialogueLine(
                            speaker=CharacterID.BAZZ.value,
                            text=f"Righto Kipper, according to Shire Bylaw Seven, '{title}' is an unpermitted interdimensional structure on the nature strip.",
                            emotion=EmotionState.SQUINT.value,
                            pause_after_sec=0.95,
                            sfx_cue="stubbie_crack",
                        ),
                        DialogueLine(
                            speaker=CharacterID.CLAZZA.value,
                            text="Oh, good morning Ranger Damo! We thought it was just a yellow-lid recycling bin!",
                            emotion=EmotionState.WIDE_EYED.value,
                            pause_after_sec=0.90,
                        ),
                    ],
                ),
                SceneSpec(
                    scene_index=2,
                    title="Scene 02 - Barnaby Explains the Bin Frequency",
                    setting=SettingID.BACK_VERANDAH.value,
                    camera_shot=CameraShot.TWO_SHOT.value,
                    music_mood="bush_cicadas",
                    characters_present=[CharacterID.DONNY.value, CharacterID.GAZZA.value],
                    ambient_hold_before_sec=1.3,
                    ambient_hold_after_sec=1.2,
                    lines=[
                        DialogueLine(
                            speaker=CharacterID.DONNY.value,
                            text="Nah mate, if you put lawn clippings in the red bin on a full moon, the council truck drives straight into thefourth dimension.",
                            emotion=EmotionState.STONED_BLISS.value,
                            pause_after_sec=1.10,
                            sfx_cue="sniff",
                        ),
                        DialogueLine(
                            speaker=CharacterID.GAZZA.value,
                            text="Settle down mate. Just wheel it back behind the letterbox before the magpies start unionizing.",
                            emotion=EmotionState.RAGE.value,
                            pause_after_sec=1.00,
                            sfx_cue="magpie_warble",
                        ),
                    ],
                ),
                SceneSpec(
                    scene_index=3,
                    title="Scene 03 - Kipper's Counter Appeal",
                    setting=SettingID.KITCHEN_TABLE.value,
                    camera_shot=CameraShot.CLOSEUP_LEFT.value,
                    music_mood="servo_tension",
                    characters_present=[CharacterID.CLAZZA.value, CharacterID.KIZZA.value],
                    ambient_hold_before_sec=1.2,
                    ambient_hold_after_sec=1.2,
                    lines=[
                        DialogueLine(
                            speaker=CharacterID.CLAZZA.value,
                            text="I filled out Form Twelve in purple crayon, Barnaby, and now the letterbox is humming!",
                            emotion=EmotionState.WIDE_EYED.value,
                            pause_after_sec=0.95,
                            sfx_cue="cosmic_hum",
                        ),
                    ],
                ),
                SceneSpec(
                    scene_index=4,
                    title="Scene 04 - Cul-De-Sac Odyssey",
                    setting=SettingID.COSMIC_VOID.value,
                    camera_shot=CameraShot.COSMIC_ZOOM_OUT.value,
                    music_mood="cosmic_odyssey",
                    characters_present=[CharacterID.DONNY.value, CharacterID.GAZZA.value],
                    ambient_hold_before_sec=1.6,
                    ambient_hold_after_sec=1.8,
                    lines=[
                        DialogueLine(
                            speaker=CharacterID.DONNY.value,
                            text="Told ya mate. Even the shire rangers can't fine a wormhole.",
                            emotion=EmotionState.COSMIC_AWE.value,
                            pause_after_sec=1.20,
                        ),
                        DialogueLine(
                            speaker=CharacterID.GAZZA.value,
                            text="Yeah nah. Fair enough. Put the kettle on.",
                            emotion=EmotionState.NEUTRAL.value,
                            pause_after_sec=1.40,
                        ),
                    ],
                ),
            ]
        else:
            series_title = "The Nullarbor Roadhouse"
            scenes = [
                SceneSpec(
                    scene_index=1,
                    title="Scene 01 - Afternoon at the Nullarbor Roadhouse Counter",
                    setting=SettingID.BACK_VERANDAH.value,
                    camera_shot=CameraShot.TWO_SHOT.value,
                    music_mood="bush_cicadas",
                    characters_present=[CharacterID.GAZZA.value, CharacterID.DONNY.value],
                    ambient_hold_before_sec=1.8,
                    ambient_hold_after_sec=1.4,
                    lines=[
                        DialogueLine(
                            speaker=CharacterID.GAZZA.value,
                            text=f"Hmph. Look at the heat haze off the highway, Barnaby. What's going on with '{title}'?",
                            emotion=EmotionState.SQUINT.value,
                            pause_after_sec=0.95,
                            sfx_cue="stubbie_crack",
                        ),
                        DialogueLine(
                            speaker=CharacterID.DONNY.value,
                            text="Yeah mate. I left three Chiko rolls in the roadhouse pie warmer since 1998, and now they're broadcasting desert FM in B-flat.",
                            emotion=EmotionState.STONED_BLISS.value,
                            pause_after_sec=1.10,
                            sfx_cue="sniff",
                        ),
                        DialogueLine(
                            speaker=CharacterID.GAZZA.value,
                            text="You what? That's the top shelf of the Tucker Box, Barnaby. Truckies eat out of that.",
                            emotion=EmotionState.NEUTRAL.value,
                            pause_after_sec=0.85,
                        ),
                        DialogueLine(
                            speaker=CharacterID.DONNY.value,
                            text="Nah mate, trust the pickled mango relish. Once the batter crystallizes, it opens a shortcut straight past Kalgoorlie.",
                            emotion=EmotionState.STONED_BLISS.value,
                            pause_after_sec=1.20,
                            sfx_cue="lighter_flick",
                        ),
                    ],
                ),
                SceneSpec(
                    scene_index=2,
                    title="Scene 02 - Kipper's Frill-Neck Tingle at the Tapes Rack",
                    setting=SettingID.KITCHEN_TABLE.value,
                    camera_shot=CameraShot.CLOSEUP_LEFT.value,
                    music_mood="bush_cicadas",
                    characters_present=[CharacterID.GAZZA.value, CharacterID.KIZZA.value],
                    ambient_hold_before_sec=1.2,
                    ambient_hold_after_sec=1.2,
                    lines=[
                        DialogueLine(
                            speaker=CharacterID.KIZZA.value,
                            text="Barnaby! Oi, Barnaby! The cassette tapes are rewinding themselves and my frill-neck wings are flapping on their own!",
                            emotion=EmotionState.RAGE.value,
                            pause_after_sec=0.75,
                        ),
                        DialogueLine(
                            speaker=CharacterID.GAZZA.value,
                            text="Settle down, Kipper. It's just static electricity off the vinyl floor.",
                            emotion=EmotionState.SQUINT.value,
                            pause_after_sec=0.95,
                        ),
                        DialogueLine(
                            speaker=CharacterID.KIZZA.value,
                            text="The roadhouse magpies are singing Cold Chisel backwards on the diesel bowser, Barnaby!",
                            emotion=EmotionState.WIDE_EYED.value,
                            pause_after_sec=0.80,
                            sfx_cue="magpie_warble",
                        ),
                        DialogueLine(
                            speaker=CharacterID.GAZZA.value,
                            text="Yeah nah, stay behind the counter, Kipper, before you knock over the pickled egg jars.",
                            emotion=EmotionState.RAGE.value,
                            pause_after_sec=1.15,
                            sfx_cue="thud",
                        ),
                    ],
                ),
                SceneSpec(
                    scene_index=3,
                    title="Scene 03 - Rusty Checks the Roadhouse Generator on the Porch",
                    setting=SettingID.SERVO_CARPARK.value,
                    camera_shot=CameraShot.WIDE_ESTABLISHING.value,
                    music_mood="servo_tension",
                    characters_present=[CharacterID.BAZZ.value, CharacterID.CLAZZA.value],
                    ambient_hold_before_sec=1.5,
                    ambient_hold_after_sec=1.3,
                    lines=[
                        DialogueLine(
                            speaker=CharacterID.BAZZ.value,
                            text="Righto Kipper, hold my welding goggles steady. Someone jammed a radioactive Chiko roll in the diesel generator.",
                            emotion=EmotionState.SQUINT.value,
                            pause_after_sec=0.85,
                            sfx_cue="lighter_flick",
                        ),
                        DialogueLine(
                            speaker=CharacterID.CLAZZA.value,
                            text="Oh, lovely afternoon Rusty! The two-stroke fumes are making my lizard scales tingle like lemon sherbet!",
                            emotion=EmotionState.WIDE_EYED.value,
                            pause_after_sec=0.90,
                        ),
                        DialogueLine(
                            speaker=CharacterID.BAZZ.value,
                            text="Don't touch the teal sparks mate, that's outback three-phase current. Just tap it with the billy mug.",
                            emotion=EmotionState.NEUTRAL.value,
                            pause_after_sec=1.10,
                            sfx_cue="cosmic_hum",
                        ),
                    ],
                ),
                SceneSpec(
                    scene_index=4,
                    title="Scene 04 - The Nullarbor Cosmic Guitar Epiphany",
                    setting=SettingID.COSMIC_VOID.value,
                    camera_shot=CameraShot.COSMIC_ZOOM_OUT.value,
                    music_mood="cosmic_odyssey",
                    characters_present=[CharacterID.DONNY.value, CharacterID.GAZZA.value],
                    ambient_hold_before_sec=1.8,
                    ambient_hold_after_sec=2.0,
                    lines=[
                        DialogueLine(
                            speaker=CharacterID.DONNY.value,
                            text="sniff. Look at that, mate. Every roadhouse across the Nullarbor is connected by golden strings of deep-fryer oil.",
                            emotion=EmotionState.COSMIC_AWE.value,
                            pause_after_sec=1.30,
                            sfx_cue="cosmic_hum",
                        ),
                        DialogueLine(
                            speaker=CharacterID.GAZZA.value,
                            text="Hmph. We're four hundred light-years past Eucla, Barnaby.",
                            emotion=EmotionState.WIDE_EYED.value,
                            pause_after_sec=1.15,
                        ),
                        DialogueLine(
                            speaker=CharacterID.DONNY.value,
                            text="Yeah mate. Told ya. The corks on my bush hat don't lie.",
                            emotion=EmotionState.STONED_BLISS.value,
                            pause_after_sec=1.20,
                            sfx_cue="sniff",
                        ),
                        DialogueLine(
                            speaker=CharacterID.GAZZA.value,
                            text="Yeah nah. Fair enough. Grab us a Chiko roll on the way back.",
                            emotion=EmotionState.NEUTRAL.value,
                            pause_after_sec=1.50,
                        ),
                    ],
                ),
            ]

        return EpisodeScript(
            episode_slug=slug,
            title=f"{series_title} — {title}",
            logline=f"Original MS Paint animated episode ('{series_title}: {title}') featuring Barnaby the Red Bunyip, Kipper the Frill-Neck Lizard, and Rusty the Shed Mechanic.",
            scenes=scenes,
        )
