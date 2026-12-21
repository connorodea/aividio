// JavaScript twin of math_model.py (VS-15-005). Used by the tests to cross-check the Python model and by
// nothing at render time: scenes read values.json and never compute model quantities in the browser.
export function forward(l1, l2, t1, t2) {
  const total = t1 + t2;
  return {
    x: l1 * Math.cos(t1) + l2 * Math.cos(total),
    y: l1 * Math.sin(t1) + l2 * Math.sin(total),
  };
}

export function jacobian(l1, l2, t1, t2) {
  const total = t1 + t2;
  const s1 = Math.sin(t1);
  const c1 = Math.cos(t1);
  const s12 = Math.sin(total);
  const c12 = Math.cos(total);
  return [
    [-l1 * s1 - l2 * s12, -l2 * s12],
    [l1 * c1 + l2 * c12, l2 * c12],
  ];
}

export function determinant(l1, l2, t1, t2) {
  const [[a, b], [c, d]] = jacobian(l1, l2, t1, t2);
  return a * d - b * c;
}

export function inverse(l1, l2, x, y, elbow = "up") {
  const cos2 = (x * x + y * y - l1 * l1 - l2 * l2) / (2 * l1 * l2);
  if (cos2 < -1 - 1e-12 || cos2 > 1 + 1e-12) {
    throw new RangeError("target is outside the arm's reach");
  }
  let t2 = Math.acos(Math.max(-1, Math.min(1, cos2)));
  if (elbow === "down") t2 = -t2;
  const t1 = Math.atan2(y, x) - Math.atan2(l2 * Math.sin(t2), l1 + l2 * Math.cos(t2));
  const wrapped = t1 - 2 * Math.PI * Math.round(t1 / (2 * Math.PI));
  return { t1: wrapped === -Math.PI ? Math.PI : wrapped, t2 };
}

export function isSingular(l1, l2, t2, tolerance = 1e-9) {
  return Math.abs(l1 * l2 * Math.sin(t2)) <= tolerance;
}
