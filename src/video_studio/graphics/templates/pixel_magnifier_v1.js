// Adapted from the verified Pocket Labs revision 2 scene.
function createPixelMagnifier(node, pixels, focus, width, height) {
  if (!Array.isArray(pixels) || pixels.length !== 192 ||
      pixels.some(value => !Number.isInteger(value) || value < 0 || value > 255) ||
      !Array.isArray(focus) || focus.length !== 2 ||
      focus.some(value => !Number.isInteger(value) || value < 0 || value > 7)) {
    throw new Error("Expected 64 RGB pixels and a focus cell within the crop.");
  }
  const renderer = new THREE.WebGLRenderer({antialias:false, preserveDrawingBuffer:true});
  renderer.setSize(width, height);
  renderer.outputColorSpace = THREE.SRGBColorSpace;
  node.appendChild(renderer.domElement);
  const rgba = new Uint8Array(8 * 8 * 4);
  for (let i = 0; i < 64; i++) {
    rgba.set(pixels.slice(i*3, i*3+3), i*4);
    rgba[i*4+3] = 255;
  }
  const texture = new THREE.DataTexture(rgba, 8, 8, THREE.RGBAFormat);
  texture.flipY = true;
  texture.magFilter = texture.minFilter = THREE.NearestFilter;
  texture.colorSpace = THREE.SRGBColorSpace;
  texture.needsUpdate = true;
  const scene = new THREE.Scene();
  scene.background = new THREE.Color(0x14181e);
  const mesh = new THREE.Mesh(new THREE.PlaneGeometry(8, 8), new THREE.MeshBasicMaterial({map:texture}));
  scene.add(mesh);
  const aspect = width / height;
  const halfHeight = 4 / Math.min(aspect, 1);
  const halfWidth = halfHeight * aspect;
  const camera = new THREE.OrthographicCamera(-halfWidth, halfWidth, halfHeight, -halfHeight, 0.1, 10);
  camera.position.z = 1;
  return seconds => {
    const t = Math.max(0, Math.min(seconds, 1));
    const progress = t*t*(3-2*t);
    camera.zoom = 1 + 3*progress;
    camera.position.x = (focus[0]-3.5)*progress;
    camera.position.y = (3.5-focus[1])*progress;
    camera.updateProjectionMatrix();
    renderer.render(scene,camera);
  };
}
