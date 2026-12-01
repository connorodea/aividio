# Claude Motion scene transitions

The Studio transition picker includes **Claude Motion · eased dissolve** and **Claude Motion · feathered iris**. Use `motion-dissolve` or `motion-iris` with `video-studio make --transition`. They run in the native FFmpeg renderer with the same scene clock as the voice and captions.

## Reuse a Claude Motion cue sheet

Claude Motion stores named timing markers in seconds in its timeline JSON. Its example has a 0.68-second flip window and a 0.55-second iris window. This command applies those durations to two consecutive cuts in an existing three-scene Studio timeline. Keep the resulting timeline beside the existing one so its asset paths resolve in the same workspace. Supply one window to reuse it across all cuts.

```sh
video-studio production motion-cuts timeline.json claude-motion/timeline.json motion-timeline.json \
  --window motion-dissolve s1.flipStart s1.flipEnd \
  --window motion-iris s4.irisIn s4.irisOut
```

A window supplies a transition duration. Its centre lands on the existing Studio scene boundary. The renderer shortens overlaps for short scenes. The command rejects a scene too short for two frames of transition. The output retains the original media, overlays, narration, captions and total duration. The selected transitions replace earlier picture transitions. The command writes a new file and leaves the input editable.

The two effects adapt the upstream smoothstep and expanding iris. Studio uses a feathered incoming picture for the iris. It scales the radius to the output canvas, including portrait and landscape. [Claude Motion source and example cue sheet](https://github.com/whaleyxbt/claude-motion/tree/6f80380b91858dad66524a5b34e027dad656d538) · [License notice](../THIRD_PARTY_NOTICES.md#claude-motion-scene-transitions)
