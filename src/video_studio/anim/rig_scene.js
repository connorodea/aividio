// Poses rig SVGs for the headless renderer. All numbers come from Python (video_studio.anim.sheet), already
// clamped to each part's limits; this file only writes them onto the SVG. A frame depends on its index alone.
(function () {
  const scene = window.__rigScene;
  const rig = scene.rig;
  const [vbX, vbY, vbW, vbH] = rig.view_box;
  const NS = "http://www.w3.org/2000/svg";

  function prepare(svg) {
    svg.setAttribute("preserveAspectRatio", "xMidYMax meet");
    // Ids repeat when one page holds several copies of a rig, so every lookup stays inside its own copy.
    const find = (id) => svg.querySelector('[id="' + id + '"]');
    const root = document.createElementNS(NS, "g");
    const shadow = find("ground_shadow");
    for (const child of Array.from(svg.childNodes)) {
      if (child !== shadow) root.appendChild(child);
    }
    svg.appendChild(root);
    const pupils = [];
    const pupilsEl = rig.eyes.pupils ? find(rig.eyes.pupils) : null;
    if (pupilsEl) {
      for (const el of Array.from(pupilsEl.children)) {
        const box = el.getBBox();
        pupils.push({ el, cx: box.x + box.width / 2, cy: box.y + box.height / 2 });
      }
    }
    return {
      root,
      shadow,
      pupils,
      parts: rig.parts.map((part) => ({ part, el: find(part.id) })),
      mouths: Object.entries(rig.mouths).map(([shape, id]) => ({ shape, el: find(id) })),
      eyesOpen: find(rig.eyes.open),
      eyesClosed: find(rig.eyes.closed),
    };
  }

  function apply(copy, pose) {
    for (const { part, el } of copy.parts) {
      const deg = (pose.rotate && pose.rotate[part.id]) || 0;
      const move = (pose.translate && pose.translate[part.id]) || [0, 0];
      el.setAttribute(
        "transform",
        "translate(" + move[0] + " " + move[1] + ") rotate(" + deg + " " + part.pivot[0] + " " + part.pivot[1] + ")"
      );
    }
    for (const { shape, el } of copy.mouths) el.style.display = shape === pose.mouth ? "" : "none";
    copy.eyesOpen.style.display = pose.eyes === "closed" ? "none" : "";
    copy.eyesClosed.style.display = pose.eyes === "closed" ? "" : "none";
    for (const { el, cx, cy } of copy.pupils) {
      const s = pose.pupil_scale;
      el.setAttribute("transform", "translate(" + cx + " " + cy + ") scale(" + s + ") translate(" + -cx + " " + -cy + ")");
    }
    // Squash and stretch about the point where the character stands: bottom centre of the view box.
    const footX = vbX + vbW / 2;
    const footY = vbY + vbH;
    copy.root.setAttribute(
      "transform",
      "translate(" + (footX + pose.root_offset[0]) + " " + (footY + pose.root_offset[1]) + ") scale(" +
        pose.root_scale[0] + " " + pose.root_scale[1] + ") translate(" + -footX + " " + -footY + ")"
    );
    if (copy.shadow) {
      // A character that leaves the ground casts a smaller shadow.
      const lift = Math.max(0, -pose.root_offset[1]);
      const k = Math.max(0.6, 1 - lift / (vbH * 0.25));
      const box = copy.shadow.getBBox();
      const cx = box.x + box.width / 2;
      const cy = box.y + box.height / 2;
      copy.shadow.setAttribute(
        "transform",
        "translate(" + cx + " " + cy + ") scale(" + k + ") translate(" + -cx + " " + -cy + ")"
      );
    }
  }

  const copies = Array.from(document.querySelectorAll(".rig-cell")).map((cell, index) => ({
    copy: prepare(cell.querySelector("svg")),
    frames: scene.cells[index].frames,
  }));

  window.__vsSeek = (t) => {
    const frame = Math.round(t * scene.fps);
    for (const { copy, frames } of copies) apply(copy, frames[Math.min(frame, frames.length - 1)]);
  };
  window.__vsSeek(0);
})();
