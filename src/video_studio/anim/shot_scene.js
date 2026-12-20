// Rig runtime for one shot (VS-14-003). Python (video_studio.anim.shot) decides everything discrete: which
// primitive runs in which frame window, which line a talk speaks, where a walk starts and ends. This file turns
// a frame index into a pose and writes it onto the SVG rigs. A frame depends on its index alone.
//
// The first half is pure maths with no DOM access, so plain `node` can run it in tests (globalThis.__shotPose).
// Angles are SVG degrees (positive turns clockwise on screen). Part offsets are view-box units. `x` is canvas px.
(function (root) {
  "use strict";

  const TAU = Math.PI * 2;
  const FALLBACK_MOUTHS = ["A", "C", "D", "C"]; // open/close cycle for a line that has no visemes
  const OPEN_MOUTH_LIFT = { C: -1.5, D: -2.5, E: -1.5 };

  const clamp = (value, low, high) => Math.min(Math.max(value, low), high);
  const easeInOut = (u) => {
    const v = clamp(u, 0, 1);
    return v * v * (3 - 2 * v);
  };
  // Runs past 1 and settles back: the overshoot that makes a gesture land instead of stopping dead.
  const easeOutBack = (u) => {
    const v = clamp(u, 0, 1) - 1;
    return 1 + 2.70158 * v * v * v + 1.70158 * v * v;
  };
  // Distance travelled (0..1) at constant speed with a soft start and stop over `ramp` of the time at each end.
  const trapezoid = (u, ramp) => {
    const v = clamp(u, 0, 1);
    const top = 1 / (1 - ramp);
    if (v < ramp) return (top * v * v) / (2 * ramp);
    if (v > 1 - ramp) return 1 - (top * (1 - v) * (1 - v)) / (2 * ramp);
    return top * (v - ramp / 2);
  };
  // 0 at the edge of a window, 1 inside it: a primitive fades in and out over `rampFrames`, so nothing pops.
  const envelope = (frame, seg, rampFrames) => {
    const ramp = Math.min(rampFrames, Math.floor((seg.end - seg.start) / 2));
    if (ramp <= 0) return 1;
    const fromEdge = Math.min(frame - seg.start, seg.end - 1 - frame);
    return easeInOut((fromEdge + 1) / (ramp + 1));
  };

  const restPose = (x) => ({
    rotate: {},
    translate: {},
    mouth: "X",
    eyes: "open",
    root_offset: [0, 0],
    root_scale: [1, 1],
    x,
  });
  const turn = (pose, part, deg) => {
    pose.rotate[part] = (pose.rotate[part] || 0) + deg;
  };
  const shift = (pose, part, dx, dy) => {
    const now = pose.translate[part] || [0, 0];
    pose.translate[part] = [now[0] + dx, now[1] + dy];
  };

  // Where the actor stands: walks move it, and it stays where the last finished walk left it.
  function xAt(actor, frame) {
    let x = actor.start_x;
    for (const seg of actor.body) {
      if (seg.primitive !== "walk" || frame < seg.start) continue;
      if (frame >= seg.end) x = seg.to_x;
      else x = seg.from_x + (seg.to_x - seg.from_x) * trapezoid((frame - seg.start) / (seg.end - seg.start), 0.2);
    }
    return x;
  }

  function idle(pose, seg, frame, fps) {
    const t = (frame - seg.start) / fps;
    const k = envelope(frame, seg, Math.round(fps / 4));
    const phase = Math.sin((TAU * t) / 1.5);
    const late = Math.sin((TAU * (t - 0.12)) / 1.5);
    // The body sinks onto planted legs; head and arms follow a beat later, which reads as weight.
    shift(pose, "body", 0, k * (3 + 3 * phase));
    turn(pose, "head", k * 1.6 * late);
    turn(pose, "arm_l", k * (3 + 3 * late));
    turn(pose, "arm_r", k * (-3 - 3 * late));
    turn(pose, "forearm_l", k * 2 * late);
    turn(pose, "forearm_r", k * -2 * late);
  }

  function walk(pose, seg, frame, fps) {
    const u = (frame - seg.start) / (seg.end - seg.start);
    const k = envelope(frame, seg, Math.round(fps / 6));
    // Steps follow the distance covered, not the clock, so the legs slow down when the body does.
    const phase = Math.PI * seg.steps * trapezoid(u, 0.2);
    const step = Math.min(seg.steps - 1, Math.floor(phase / Math.PI));
    const within = phase / Math.PI - step;
    const lift = Math.sin(Math.PI * within);
    const rock = Math.sin(phase);
    const direction = Math.sign(seg.to_x - seg.from_x);
    const leftLifts = step % 2 === 0;
    turn(pose, leftLifts ? "leg_l" : "leg_r", k * (leftLifts ? 18 : -18) * lift);
    shift(pose, leftLifts ? "leg_l" : "leg_r", 0, k * -14 * lift);
    turn(pose, leftLifts ? "leg_r" : "leg_l", k * (leftLifts ? -4 : 4) * lift);
    // The body rocks over the planted leg and leans a little into the direction of travel.
    turn(pose, "body", k * (5 * rock + 2.5 * direction));
    turn(pose, "head", k * -3 * rock);
    // Arms and forearms trail the rock: follow-through.
    const trail = Math.sin(phase - 0.5);
    const trailMore = Math.sin(phase - 1.0);
    turn(pose, "arm_l", k * (4 + 10 * trail));
    turn(pose, "arm_r", k * (-4 + 10 * trail));
    turn(pose, "forearm_l", k * 8 * trailMore);
    turn(pose, "forearm_r", k * 8 * trailMore);
    // Up at the middle of a step; a short squash when the foot lands.
    const landing = step > 0 && within < 0.3 ? (1 - within / 0.3) * (1 - within / 0.3) : 0;
    const squash = k * 0.035 * landing;
    const stretch = k * 0.012 * lift;
    pose.root_offset = [0, k * -7 * lift];
    pose.root_scale = [1 + squash - stretch * 0.5, 1 - squash + stretch];
  }

  // How far the arm is raised over a point: a small dip the other way, a raise that overshoots, a hold, a return.
  function pointAmount(u) {
    if (u < 0.12) return -0.1 * easeInOut(u / 0.12);
    if (u < 0.4) return -0.1 + 1.1 * easeOutBack((u - 0.12) / 0.28);
    if (u < 0.8) return 1;
    return 1 - easeInOut((u - 0.8) / 0.2);
  }

  function point(pose, seg, frame) {
    const a = pointAmount((frame - seg.start) / (seg.end - seg.start));
    const right = seg.side === "r";
    const sign = right ? -1 : 1;
    turn(pose, right ? "arm_r" : "arm_l", sign * 70 * a);
    turn(pose, right ? "forearm_r" : "forearm_l", sign * 22 * a);
    turn(pose, right ? "arm_l" : "arm_r", sign * -6 * a);
    turn(pose, "head", sign * -3 * a);
    turn(pose, "body", sign * -2 * a);
  }

  // The body primitive in charge at a frame: of those running, the one that started last. Null means at rest.
  function bodySegment(actor, frame, limit) {
    let found = null;
    for (let i = 0; i < limit; i += 1) {
      const seg = actor.body[i];
      if (frame >= seg.start && frame < seg.end && (found === null || seg.start >= found.start)) found = seg;
    }
    return found;
  }

  // `limit` hides later entries of actor.body: a hold shows the pose its actor had one frame before the hold
  // began, built from the entries before it (the list is sorted by start), so the look-up always ends.
  function bodyPose(actor, frame, fps, limit) {
    const seg = bodySegment(actor, frame, limit);
    if (seg !== null && seg.primitive === "hold") {
      const frozen = bodyPose(actor, seg.start - 1, fps, actor.body.indexOf(seg));
      frozen.held = true;
      return frozen;
    }
    const pose = restPose(xAt(actor, frame));
    if (seg === null) return pose;
    if (seg.primitive === "idle") idle(pose, seg, frame, fps);
    else if (seg.primitive === "walk") walk(pose, seg, frame, fps);
    else if (seg.primitive === "point") point(pose, seg, frame);
    else throw new Error("shot runtime: no pose function for primitive " + seg.primitive);
    pose.busy = seg.primitive !== "idle";
    return pose;
  }

  // The mouth shape of a talk at a frame: the last viseme at or before it, or the open/close cycle.
  function mouthAt(talk, frame, cycleStep) {
    for (const line of talk.lines) {
      if (frame < line.start || frame >= line.end) continue;
      if (line.cues === null) return FALLBACK_MOUTHS[Math.floor((frame - line.start) / cycleStep) % 4];
      let shape = "X";
      for (const cue of line.cues) {
        if (cue[0] > frame) break;
        shape = cue[1];
      }
      return shape;
    }
    return "X";
  }

  function talkOver(pose, actor, talk, frame, fps, cycleStep) {
    pose.mouth = mouthAt(talk, frame, cycleStep);
    if (pose.held) return; // a held body stays still; only the mouth moves
    const k = envelope(frame, talk, Math.round(fps / 4));
    const t = (frame - talk.start) / fps;
    turn(pose, "head", k * 2.2 * Math.sin((TAU * t) / 0.9));
    shift(pose, "head", 0, OPEN_MOUTH_LIFT[pose.mouth] || 0);
    if (pose.busy) return; // walking or pointing already uses the arms
    // The speaking hand comes up and keeps moving a little: a talking character never has dead arms.
    const right = actor.gesture_side === "r";
    const sign = right ? -1 : 1;
    turn(pose, right ? "arm_r" : "arm_l", sign * k * (24 + 6 * Math.sin((TAU * t) / 1.3)));
    turn(pose, right ? "forearm_r" : "forearm_l", sign * k * (62 + 12 * Math.sin((TAU * t) / 0.7 + 1)));
  }

  function blinkOver(pose, seg, frame) {
    if (frame >= seg.closed_start && frame < seg.closed_end) pose.eyes = "closed";
    if (pose.held) return;
    const mid = (seg.closed_start + seg.closed_end - 1) / 2;
    const reach = Math.max(1, (seg.closed_end - seg.closed_start) / 2 + 2);
    turn(pose, "head", 1.5 * easeInOut(1 - Math.abs(frame - mid) / reach));
  }

  function rawPoseAt(scene, actor, frame) {
    const pose = bodyPose(actor, frame, scene.fps, actor.body.length);
    for (const talk of actor.talk) {
      if (frame >= talk.start && frame < talk.end) talkOver(pose, actor, talk, frame, scene.fps, scene.cycle_step);
    }
    for (const seg of actor.blink) {
      if (frame >= seg.start && frame < seg.end) blinkOver(pose, seg, frame);
    }
    delete pose.held;
    delete pose.busy;
    return pose;
  }

  // Rotations held inside each part's rotate_deg; parts the rig lacks are dropped; an unknown mouth rests.
  function clampPose(rig, pose) {
    const rotate = {};
    const translate = {};
    for (const part of rig.parts) {
      if (part.id in pose.rotate) rotate[part.id] = clamp(pose.rotate[part.id], part.rotate_deg[0], part.rotate_deg[1]);
      if (part.id in pose.translate) translate[part.id] = pose.translate[part.id];
    }
    return Object.assign({}, pose, { rotate, translate, mouth: pose.mouth in rig.mouths ? pose.mouth : "X" });
  }

  const poseAt = (scene, actor, frame) => clampPose(actor.rig, rawPoseAt(scene, actor, frame));

  // Zoom runs at constant speed across the shot (a slow push that does not stop and start at each cut).
  function cameraAt(scene, frame) {
    const cam = scene.camera;
    const u = scene.frames > 1 ? clamp(frame / (scene.frames - 1), 0, 1) : 0;
    const zoom = cam.zoom_start + (cam.zoom_end - cam.zoom_start) * u;
    const [w, h] = scene.canvas;
    return { zoom, cx: w / 2 + (cam.pan_x * w) / 2, cy: h / 2 + (cam.pan_y * h) / 2 };
  }

  root.__shotPose = { cameraAt, clampPose, easeInOut, easeOutBack, envelope, mouthAt, poseAt, rawPoseAt, trapezoid, xAt };
  if (typeof document === "undefined") return;

  // ---- DOM half: write poses onto the rigs -------------------------------------------------------------------

  const scene = root.__shotScene;
  const NS = "http://www.w3.org/2000/svg";

  function prepare(svg, rig) {
    svg.setAttribute("preserveAspectRatio", "xMidYMax meet");
    // Ids repeat when one page holds several rigs, so every lookup stays inside its own SVG.
    const find = (id) => svg.querySelector('[id="' + id + '"]');
    const wrap = document.createElementNS(NS, "g");
    const shadow = find("ground_shadow");
    for (const child of Array.from(svg.childNodes)) {
      if (child !== shadow) wrap.appendChild(child);
    }
    svg.appendChild(wrap);
    let shadowCentre = null;
    if (shadow) {
      const box = shadow.getBBox();
      shadowCentre = [box.x + box.width / 2, box.y + box.height / 2];
    }
    return {
      wrap,
      shadow,
      shadowCentre,
      parts: rig.parts.map((part) => ({ part, el: find(part.id) })),
      mouths: Object.entries(rig.mouths).map(([shape, id]) => ({ shape, el: find(id) })),
      eyesOpen: find(rig.eyes.open),
      eyesClosed: find(rig.eyes.closed),
    };
  }

  // Every part, mouth, eye and root value is written on every frame, so nothing is left over from another frame.
  function apply(copy, rig, pose) {
    for (const { part, el } of copy.parts) {
      const deg = pose.rotate[part.id] || 0;
      const move = pose.translate[part.id] || [0, 0];
      el.setAttribute(
        "transform",
        "translate(" + move[0] + " " + move[1] + ") rotate(" + deg + " " + part.pivot[0] + " " + part.pivot[1] + ")"
      );
    }
    for (const { shape, el } of copy.mouths) el.style.display = shape === pose.mouth ? "" : "none";
    copy.eyesOpen.style.display = pose.eyes === "closed" ? "none" : "";
    copy.eyesClosed.style.display = pose.eyes === "closed" ? "" : "none";
    // Squash and stretch about the point where the character stands: bottom centre of the view box.
    const [vbX, vbY, vbW, vbH] = rig.view_box;
    const footX = vbX + vbW / 2;
    const footY = vbY + vbH;
    copy.wrap.setAttribute(
      "transform",
      "translate(" + (footX + pose.root_offset[0]) + " " + (footY + pose.root_offset[1]) + ") scale(" +
        pose.root_scale[0] + " " + pose.root_scale[1] + ") translate(" + -footX + " " + -footY + ")"
    );
    if (copy.shadow) {
      // A character that leaves the ground casts a smaller shadow.
      const k = Math.max(0.6, 1 - Math.max(0, -pose.root_offset[1]) / (vbH * 0.25));
      const [cx, cy] = copy.shadowCentre;
      copy.shadow.setAttribute(
        "transform",
        "translate(" + cx + " " + cy + ") scale(" + k + ") translate(" + -cx + " " + -cy + ")"
      );
    }
  }

  const world = document.getElementById("world");
  const actors = Array.from(document.querySelectorAll(".actor")).map((el, index) => ({
    el,
    actor: scene.actors[index],
    copy: prepare(el.querySelector("svg"), scene.actors[index].rig),
  }));

  root.__vsSeek = (t) => {
    const frame = Math.min(scene.frames - 1, Math.max(0, Math.round(t * scene.fps)));
    const cam = cameraAt(scene, frame);
    const [w, h] = scene.canvas;
    world.style.transform =
      "translate(" + w / 2 + "px," + h / 2 + "px) scale(" + cam.zoom + ") translate(" + -cam.cx + "px," + -cam.cy + "px)";
    for (const { el, actor, copy } of actors) {
      const pose = poseAt(scene, actor, frame);
      el.style.transform = "translateX(" + (pose.x - actor.home_x) + "px)";
      apply(copy, actor.rig, pose);
    }
  };
  root.__vsSeek(0);
})(typeof window !== "undefined" ? window : globalThis);
