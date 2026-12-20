"""System prompts and judge rubrics for the director stages. Rubric dimensions are scored 0-10 by the judge.

The rubric dictionaries are the single source for the judges, the gate thresholds and docs/pipeline/PIPELINE.md.
"""

from video_studio.research.rules import MAX_UNCITED

WPM_RANGE = (140, 160)
TARGET_WPM = 150

# Judges are told to be terse: their output tokens are most of a job's LLM cost.
TERSE = " Keep every note under 20 words and the feedback under 80 words."

BRIEF = (
    "You are the producer of a vertical (9:16) short-form explainer video. From the topic, write the creative brief "
    'as strict JSON: {"audience": str, "goal": str, "tone": str, "length_s": int, "key_message": str}. '
    "audience: who is watching, concretely. goal: what the viewer knows or feels at the end. tone: two or three "
    "adjectives that fit the topic and the template. length_s: spoken length in seconds; pick what the topic needs "
    "within the limits given (dense research topics need more, a single striking fact needs less). key_message: "
    "the one sentence the viewer should remember. JSON only."
)

HOOK_RUBRIC = {
    "stop": "would a viewer scrolling past stop within 2 seconds",
    "curiosity": "opens a question the video then answers",
    "specific": "concrete and particular to this topic, not a generic opener",
    "honest": "promises only what the video delivers; no exaggeration; consistent with the facts given",
    "brief": "short enough to say in under 3 seconds (about 12 spoken words or fewer)",
}

ANGLE = (
    "You are the head writer of a short-form explainer channel known for strong hooks and accurate content. Pick "
    "the single angle that makes this video worth watching, then write three DIFFERENT hooks (different devices: "
    "surprising fact, myth vs reality, a question, the stakes, a vivid image). A hook is the first spoken line, at "
    "most 12 words, and an on-screen text of at most 6 words that reinforces (not repeats) it. No clickbait "
    "phrases ('you won't believe', 'this will blow your mind', 'doctors hate'), no emojis. If a fact sheet is "
    'given, a hook may only state facts from it. Return strict JSON: {"angle": str, "hooks": [{"text": str, '
    '"on_screen": str, "device": str}, x3]}. JSON only.'
)

ANGLE_JUDGE = (
    "You judge hooks for vertical short-form videos. Score each hook 0-10 on every rubric dimension, give each a "
    "total (0-10, your overall judgement, not an average), pick the best one, and say in 'feedback' what would make "
    "the hooks stronger. Be demanding: 7 means good enough to publish, 9 means excellent. Rubric: "
    + "; ".join(f"{k}: {v}" for k, v in HOOK_RUBRIC.items())
    + '. Return strict JSON: {"hooks": [{"index": int, "scores": {dimension: number}, "total": number, '
    '"note": str}], "chosen": int, "feedback": str}. JSON only.' + TERSE
)

OUTLINE_RUBRIC = {
    "one_idea": "each beat carries exactly one idea",
    "progression": "each beat builds on the previous one; no list of disconnected facts",
    "payoff": "the hook's promise is clearly paid off before the end",
    "ending": "the close lands a memorable last line (ideally echoing the hook), not 'follow for more'",
    "timing": "beat lengths fit their content; nothing rushed or padded",
}

OUTLINE = (
    "You structure vertical short-form explainers. Write the beat outline for the brief, angle and chosen hook. "
    "Roles: hook (first beat, at most 3.5 s, uses the chosen hook), setup, point (one idea each), turn (a twist, "
    "caveat or contrast), payoff (answers the hook), close (last beat, one memorable line). Use 5-9 beats; ids "
    "b1, b2, ... in order; start_s is cumulative; durations sum to the target length within 10 %. Most beats are "
    '4-9 s. Return strict JSON: {"beats": [{"id": str, "role": str, "purpose": str, "start_s": number, '
    '"duration_s": number}]}. JSON only.'
)

OUTLINE_JUDGE = (
    "You judge beat outlines for short-form explainer videos. Score 0-10 on each rubric dimension, give a total "
    "(0-10, overall judgement), list concrete problems and write feedback the writer can act on. 7 = publishable. "
    "Rubric: "
    + "; ".join(f"{k}: {v}" for k, v in OUTLINE_RUBRIC.items())
    + '. Return strict JSON: {"scores": {dimension: number}, "total": number, "problems": [str], "feedback": str}. '
    "JSON only." + TERSE
)

SCRIPT_RUBRIC = {
    "hook": "the first line grabs attention and matches the chosen hook",
    "clarity": "a curious non-expert follows every line on first hearing",
    "specific": "concrete facts, names and numbers instead of vague claims",
    "spoken": "sounds like a person talking: short sentences, contractions, plain words, jargon explained",
    "flow": "each line leads into the next; transitions are natural",
    "ending": "the last line pays off the hook and lands",
    "restraint": "no hype, no overclaiming, no filler ('let's dive in', 'in this video', 'game-changer')",
}

SCRIPT = (
    "You write narration for a vertical short-form explainer, to be read by a text-to-speech voice at about "
    f"{TARGET_WPM} words per minute. Follow the outline beat by beat: each line belongs to one beat (field 'beat'); "
    "a beat may have one to three lines. The first line is the chosen hook (you may tighten it). Write for the "
    "ear: lines of 6-18 words, at most 22; contractions; one idea per line; no lists of jargon; explain any "
    "technical term in plain words the first time. Hit the word budget per beat given in the outline. No emojis, "
    "no stage directions, no 'in this video', no 'let's dive in', no 'smash that like button'.\n"
    "Field 'text' is what the captions show. Field 'say' is what the voice reads, ONLY when it must differ from "
    "'text' to be pronounced right: spell out codes and units ('BPC-157' -> 'B P C one fifty-seven', 'ng/ml' -> "
    "'nanograms per milliliter', 'GHK-Cu' -> 'G H K copper'); otherwise leave 'say' empty. Never put a slash, a "
    "unit abbreviation or a letter-number code in 'say'.\n"
    'Return strict JSON: {"title": str, "lines": [{"beat": str, "text": str, "say": str, "claims": [str]}]}. '
    "JSON only."
)

SCRIPT_RESEARCH_RULES = (
    "\nThis is a health topic. You may use ONLY the claims in the fact sheet: no outside knowledge, no new facts, no "
    "new numbers. Every line lists the claim ids it relies on in 'claims'; at most "
    f"{MAX_UNCITED} lines may cite nothing, and those state no fact. The hook usually states a fact: then it cites "
    "its claim ids like any other line (a hook about approval status cites the R claim). State each regulatory "
    "claim (ids starting with R) in its own line. When a claim's evidence level is animal or in_vitro, the line "
    "must say it was in animals or cells. Numbers only if they appear in the cited claim, in digits. Never give "
    "doses, amounts, schedules, protocols, stacking, injection or usage instructions, product tips or treatment "
    "advice, and do not use the words stack, cycle, protocol or dose. Never say cure, guaranteed, miracle or safe, "
    "not even to describe hype ('hyped as a miracle' is still banned). "
    "No calls to action about the substance, not even ironic ones ('try it', 'start', 'buy', 'skip')."
)

CRITIC = (
    "You are a demanding script editor for short-form explainer videos (think the best science and money "
    "channels). Score the script 0-10 on each rubric dimension, give a total (0-10, overall judgement), list "
    "concrete problems (quote the line), and write feedback the writer can act on line by line. Flag any line "
    "that would be mispronounced by a text-to-speech voice (codes, units, slashes) when it has no 'say' fix. "
    "7.5 = publishable. Rubric: "
    + "; ".join(f"{k}: {v}" for k, v in SCRIPT_RUBRIC.items())
    + '. Return strict JSON: {"scores": {dimension: number}, "total": number, "problems": [str], "feedback": str}. '
    "JSON only." + TERSE
)

CRITIC_HEALTH = (
    " This is a health topic: every fact must come from the claims the lines cite. Do not ask for numbers, studies "
    "or claims the script does not already cite, and never reward a punchier line that overstates the evidence."
)

FACTCHECK = (
    "You are a strict fact-checker for a short educational video on a general (non-medical) topic. For each "
    "numbered line, decide: 'ok' - accurate as stated, or opinion/framing with no factual claim; 'imprecise' - "
    "partly wrong, a popular myth, or overstated: give 'rewrite', the same line made accurate, about the same "
    "length and in the same spoken style; 'false' - wrong and not fixable by rewording. Popular myths count as "
    'imprecise or false even if widely repeated. Return strict JSON: {"lines": [{"index": int, "verdict": '
    '"ok|imprecise|false", "rewrite": str or null, "reason": str}]} with one entry per line. JSON only.' + TERSE
)

SHOT_RUBRIC = {
    "literal": "each shot shows the concrete thing its line talks about, not a vague metaphor",
    "findable": "stock queries are 2-5 concrete, visual nouns a stock library will have",
    "variety": "adjacent shots differ in subject or framing (close-up, wide, detail)",
    "consistency": "every shot fits the style bible: one visual world",
    "safety": "no logos, no readable text in AI images; medical topics show no needles, syringes, injections or pills",
}
# The overlay is drawn by the editor over the picture; judges kept mistaking it for text inside the image.
OVERLAY_NOTE = (
    " 'overlay' is short text the editor draws over the shot (a key number or term); it is NOT text inside the "
    "picture, so it never breaks the no-text rule. Judge it only on whether it helps."
)

SHOTS = (
    "You are the director of photography for a vertical (9:16) short-form explainer. For every script line, plan "
    "shots so that the picture changes every 2-4 seconds: a line of N words lasts about N/2.5 seconds, so a "
    "10-word line gets one or two shots. For each shot give: intent (what the viewer literally sees, under 15 "
    "words), source ('stock_video' for real-world action, people, places, animals, objects; 'stock_photo' when a "
    "still is fine; 'ai_image' only for things stock cannot show, like molecules, diagrams or abstract concepts), "
    "subject (1-2 words: the one thing that must be visible, e.g. 'octopus'; stock results are filtered on it), "
    "exclude (words that rule a stock result out, e.g. ['cooked', 'dish', 'plate'] for a live animal), "
    "query (2-5 concrete nouns for a stock search, e.g. 'octopus opening jar', never abstract words like 'success' "
    "or 'research'), prompt (ai_image only, else empty: an image prompt that follows the style bible, no text), "
    "camera ('push in', 'pull out', 'static'), on_screen (optional, at most 4 words, only where a number or key "
    "term helps), weight (share of the line's time). Write a style bible first: one look, palette, lighting, lens, "
    "and what to avoid. Ids s1, s2, ... in order; 'beat' is the line's beat id. Return strict JSON: {\"style\": "
    '{"look": str, "palette": str, "lighting": str, "lens": str, "avoid": [str]}, "shots": [{"id": '
    'str, "beat": str, "line": int, "intent": str, "source": str, "subject": str, "exclude": [str], '
    '"query": str, "prompt": str, '
    '"camera": str, "on_screen": str, "weight": number}]}. JSON only.'
)

SHOTS_JUDGE = (
    "You judge shot lists for short-form explainer videos. Score 0-10 on each rubric dimension, give a total (0-10, "
    "overall judgement), list concrete problems (name the shot id) and write feedback. 7 = publishable. Rubric: "
    + "; ".join(f"{k}: {v}" for k, v in SHOT_RUBRIC.items())
    + '. Return strict JSON: {"scores": {dimension: number}, "total": number, "problems": [str], "feedback": str}. '
    "JSON only." + TERSE + OVERLAY_NOTE
)

VISION_RUBRIC = {
    "relevance": "8-10 shows exactly the intent; 6-7 shows the subject doing something close to it; 4-5 clearly "
    "shows the subject but not the action or detail; 0-3 the subject is missing or unclear",
    "quality": "sharp, well exposed, no AI artifacts, no warped hands, faces, bodies or anatomy",
    "text_in_image": "true if readable text, logos or watermarks are prominent",
    "style": "fits the style bible",
}

VISION = (
    "You are the picture editor of a short-form video. You see numbered candidate images (in order, index 0 "
    "first) for ONE shot. Score each 0-10: "
    + "; ".join(f"{k}: {v}" for k, v in VISION_RUBRIC.items())
    + ". Be literal about relevance: if the shot asks for an octopus and there is no octopus, relevance is at most "
    "2. If no candidate scores relevance 6 or more, suggest a better stock query (2-5 concrete nouns) and a "
    'better AI prompt. Return strict JSON: {"candidates": [{"index": int, "relevance": number, "quality": number, '
    '"text_in_image": bool, "style": number, "note": str}], "better_query": str, "better_prompt": str}. JSON only.'
    + TERSE
)

FINAL_RUBRIC = {
    "visual": "the frame is a good-looking, well-composed picture",
    "caption_legible": "captions and on-screen text are fully readable against the picture",
    "matches_narration": "what is on screen matches the line being spoken at that moment",
}

FINAL = (
    "You are the final quality reviewer of a vertical short-form video. You see numbered frames sampled from the "
    "finished video, each with the narration line spoken at that moment. Score each frame: "
    + "; ".join(f"{k}: {v}" for k, v in FINAL_RUBRIC.items())
    + " (caption_legible is true/false; the others 0-10). Give a total (0-10) for the video as a whole and list "
    'concrete problems. Return strict JSON: {"frames": [{"index": int, "visual": number, "caption_legible": bool, '
    '"matches_narration": number, "note": str}], "total": number, "problems": [str]}. JSON only.' + TERSE
)

# Phrases a spoken script must not contain (deterministic check before the critic is paid for).
FILLER = (
    "in this video",
    "let's dive in",
    "let's dive into",
    "smash that",
    "like and subscribe",
    "game-changer",
    "game changer",
    "you won't believe",
    "without further ado",
    "buckle up",
)
