"""Deterministic 3D GLB shot renderer on top of the existing sandboxed Chromium renderer.

Reuses ``video_studio.graphics.render.render_scene`` (Playwright headless Chromium,
SwiftShader WebGL, virtual clock, CSP/network sandbox, ffmpeg H.264 encode + ffprobe
verification) and the vendored MIT-licensed ``three.min.js`` (r158).

Supports four deterministic camera moves (``turntable``, ``dolly``, ``orbit``,
``reveal``), five lighting presets (``studio``, ``dramatic``, ``warm``, ``cool``,
``flat``), and glTF 2.0 binary (``.glb``) meshes with PBR metallic/roughness,
base color, emissive, double-sided, and alpha material factors.
"""

from __future__ import annotations

import base64
import json
import re
import struct
from importlib.resources import files
from pathlib import Path
from typing import Literal

from video_studio.graphics.render import DEFAULT_TIMEOUT_S, RenderResult, browser_status, render_scene
from video_studio.graphics.scene import MAX_DURATION_S, MAX_FPS, MAX_HEIGHT, MAX_HTML_CHARS, MAX_WIDTH, SceneSpec

CameraMove = Literal["turntable", "dolly", "orbit", "reveal"]
LightingPreset = Literal["studio", "dramatic", "warm", "cool", "flat"]

CAMERA_MOVES: tuple[CameraMove, ...] = ("turntable", "dolly", "orbit", "reveal")
LIGHTING_PRESETS: tuple[LightingPreset, ...] = ("studio", "dramatic", "warm", "cool", "flat")

# Vendored three.min.js (~652 KB) + inline player (~11 KB) + base64(GLB) must fit inside SceneSpec.MAX_HTML_CHARS.
MAX_GLB_BYTES = 240 * 1024
_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
_GLB_MAGIC = b"glTF"
_GLB_CHUNK_JSON = 0x4E4F534A


def validate_glb(glb_bytes: bytes) -> dict:
    """Validate a binary glTF 2.0 (.glb) payload and return its parsed JSON header."""
    if not isinstance(glb_bytes, bytes):
        raise ValueError("glb_bytes must be bytes")
    if len(glb_bytes) < 20:
        raise ValueError("GLB payload is too small to be a valid glTF 2.0 binary")
    if len(glb_bytes) > MAX_GLB_BYTES:
        raise ValueError(f"GLB payload exceeds {MAX_GLB_BYTES} byte limit ({len(glb_bytes)} bytes)")
    magic, version, declared_length = struct.unpack_from("<4sII", glb_bytes, 0)
    if magic != _GLB_MAGIC:
        raise ValueError("invalid GLB header magic (expected 'glTF')")
    if version != 2:
        raise ValueError(f"unsupported GLB version {version} (expected 2)")
    if declared_length < 20 or declared_length > len(glb_bytes):
        raise ValueError("GLB declared byte length is truncated or invalid")
    chunk_len, chunk_type = struct.unpack_from("<II", glb_bytes, 12)
    if chunk_type != _GLB_CHUNK_JSON or 20 + chunk_len > declared_length:
        raise ValueError("GLB missing valid JSON header chunk")
    try:
        header = json.loads(glb_bytes[20 : 20 + chunk_len].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("GLB JSON chunk could not be decoded") from exc
    if not isinstance(header, dict):
        raise ValueError("GLB JSON chunk must be an object")
    asset = header.get("asset")
    if not isinstance(asset, dict) or not str(asset.get("version", "")).startswith("2."):
        raise ValueError("GLB asset.version must be 2.x")
    meshes = header.get("meshes")
    if not isinstance(meshes, list) or not meshes:
        raise ValueError("GLB contains no meshes")
    return header


_PLAYER_JS = r"""
(() => {
  const cfg = JSON.parse(document.getElementById("model3d-data").textContent);
  const W = window.innerWidth;
  const H = window.innerHeight;
  const transparent = Boolean(window.__vsTransparent);

  const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: transparent, preserveDrawingBuffer: true });
  renderer.setPixelRatio(1);
  renderer.setSize(W, H);
  renderer.outputColorSpace = THREE.SRGBColorSpace;
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  renderer.toneMappingExposure = 1.1;
  renderer.setClearColor(new THREE.Color(cfg.background), transparent ? 0 : 1);
  document.body.appendChild(renderer.domElement);

  const scene = new THREE.Scene();
  if (!transparent) {
    scene.background = new THREE.Color(cfg.background);
  }

  // Build a deterministic procedural studio environment map so high-metallic PBR
  // surfaces (e.g. brushed steel) reflect realistic highlights without external HDR files.
  function buildEnvMap(preset) {
    const pmrem = new THREE.PMREMGenerator(renderer);
    const envScene = new THREE.Scene();
    const palettes = {
      studio:   { bg: 0x202733, top: 0xffffff, left: 0xdbe8ff, right: 0xffe8d6, floor: 0x161b24 },
      dramatic: { bg: 0x0b0e14, top: 0xfff0dd, left: 0x3b82f6, right: 0x111827, floor: 0x05070b },
      warm:     { bg: 0x241914, top: 0xffe8cc, left: 0xffc078, right: 0xfff4e6, floor: 0x1b120e },
      cool:     { bg: 0x101c2c, top: 0xd0ebff, left: 0x74c0fc, right: 0x4c6ef5, floor: 0x0c1522 },
      flat:     { bg: 0x5c6470, top: 0xffffff, left: 0xe5e9f0, right: 0xe5e9f0, floor: 0x4c5460 },
    };
    const pal = palettes[preset] || palettes.studio;
    envScene.background = new THREE.Color(pal.bg);
    const addPanel = (color, pos, rot, sx, sy) => {
      const m = new THREE.Mesh(
        new THREE.PlaneGeometry(sx, sy),
        new THREE.MeshBasicMaterial({ color, side: THREE.DoubleSide })
      );
      m.position.set(pos[0], pos[1], pos[2]);
      m.rotation.set(rot[0], rot[1], rot[2]);
      envScene.add(m);
    };
    addPanel(pal.top,   [0, 5, 0],   [Math.PI / 2, 0, 0],  8, 8);
    addPanel(pal.left,  [-5, 2, 2],  [0, Math.PI / 2, 0],  6, 5);
    addPanel(pal.right, [5, 1.5, -2],[0, -Math.PI / 2, 0], 6, 5);
    addPanel(pal.floor, [0, -5, 0],  [-Math.PI / 2, 0, 0], 10, 10);
    const target = pmrem.fromScene(envScene, 0.04);
    pmrem.dispose();
    return target.texture;
  }

  scene.environment = buildEnvMap(cfg.lighting);

  function addLights(preset) {
    const configs = {
      studio: {
        hemi: [0xf8fafc, 0x222936, 0.85],
        lights: [
          [0xffffff, 2.2, [6, 9, 7]],
          [0xdbeafe, 1.0, [-7, 4, 4]],
          [0xffffff, 1.2, [0, 5, -8]],
        ],
      },
      dramatic: {
        hemi: [0xcbd5e1, 0x0b0f17, 0.35],
        lights: [
          [0xfff3e0, 3.1, [5, 10, 4]],
          [0x3b82f6, 0.7, [-8, 2, 3]],
          [0x7dd3fc, 2.2, [-2, 6, -9]],
        ],
      },
      warm: {
        hemi: [0xfff4e6, 0x2b1d14, 0.8],
        lights: [
          [0xffd8a8, 2.6, [6, 8, 6]],
          [0xffa94d, 1.0, [-6, 3, 5]],
          [0xfff0d4, 1.4, [0, 5, -8]],
        ],
      },
      cool: {
        hemi: [0xe7f5ff, 0x101b2e, 0.8],
        lights: [
          [0xd0ebff, 2.5, [6, 8, 6]],
          [0x74c0fc, 1.1, [-6, 4, 4]],
          [0x99e9f2, 1.6, [1, 5, -8]],
        ],
      },
      flat: {
        hemi: [0xffffff, 0x94a3b8, 1.6],
        lights: [
          [0xffffff, 1.0, [6, 8, 6]],
          [0xffffff, 0.9, [-6, -4, -6]],
        ],
      },
    };
    const lc = configs[preset] || configs.studio;
    scene.add(new THREE.HemisphereLight(lc.hemi[0], lc.hemi[1], lc.hemi[2]));
    for (const [color, intensity, pos] of lc.lights) {
      const dl = new THREE.DirectionalLight(color, intensity);
      dl.position.set(pos[0], pos[1], pos[2]);
      scene.add(dl);
    }
  }
  addLights(cfg.lighting);

  // Decode base64 GLB 2.0 without fetch/blob URLs (strict sandbox compatible).
  function decodeBase64(b64) {
    const raw = atob(b64);
    const bytes = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i += 1) {
      bytes[i] = raw.charCodeAt(i);
    }
    return bytes;
  }

  const COMPONENT_ARRAY = {
    5120: Int8Array,
    5121: Uint8Array,
    5122: Int16Array,
    5123: Uint16Array,
    5125: Uint32Array,
    5126: Float32Array,
  };
  const TYPE_SIZE = { SCALAR: 1, VEC2: 2, VEC3: 3, VEC4: 4, MAT4: 16 };

  function readAccessor(gltf, binBytes, accessorIndex) {
    const acc = gltf.accessors[accessorIndex];
    const itemSize = TYPE_SIZE[acc.type];
    const Ctor = COMPONENT_ARRAY[acc.componentType];
    if (!itemSize || !Ctor) {
      throw new Error("Unsupported glTF accessor type");
    }
    const bv = gltf.bufferViews[acc.bufferView];
    const bpe = Ctor.BYTES_PER_ELEMENT;
    const baseOffset = (bv.byteOffset || 0) + (acc.byteOffset || 0);
    const stride = bv.byteStride || itemSize * bpe;
    const out = new Ctor(acc.count * itemSize);
    if (stride === itemSize * bpe) {
      const slice = binBytes.slice(baseOffset, baseOffset + acc.count * itemSize * bpe);
      out.set(new Ctor(slice.buffer, slice.byteOffset, acc.count * itemSize));
    } else {
      const dv = new DataView(binBytes.buffer, binBytes.byteOffset, binBytes.byteLength);
      const readVal = (off) => {
        if (acc.componentType === 5126) return dv.getFloat32(off, true);
        if (acc.componentType === 5123) return dv.getUint16(off, true);
        if (acc.componentType === 5125) return dv.getUint32(off, true);
        if (acc.componentType === 5122) return dv.getInt16(off, true);
        if (acc.componentType === 5121) return dv.getUint8(off);
        return dv.getInt8(off);
      };
      for (let i = 0; i < acc.count; i += 1) {
        const elemOff = baseOffset + i * stride;
        for (let k = 0; k < itemSize; k += 1) {
          out[i * itemSize + k] = readVal(elemOff + k * bpe);
        }
      }
    }
    return { array: out, itemSize, normalized: Boolean(acc.normalized) };
  }

  function buildMaterial(matDef) {
    if (!matDef) {
      return new THREE.MeshStandardMaterial({ color: 0xb8c4d4, metalness: 0.2, roughness: 0.5 });
    }
    const pbr = matDef.pbrMetallicRoughness || {};
    const base = Array.isArray(pbr.baseColorFactor) ? pbr.baseColorFactor : [1, 1, 1, 1];
    const color = new THREE.Color();
    color.setRGB(base[0], base[1], base[2], THREE.LinearSRGBColorSpace);
    const metalness = typeof pbr.metallicFactor === "number" ? Math.max(0, Math.min(1, pbr.metallicFactor)) : 1.0;
    const roughness = typeof pbr.roughnessFactor === "number" ? Math.max(0.04, Math.min(1, pbr.roughnessFactor)) : 1.0;
    const emissive = new THREE.Color(0x000000);
    if (Array.isArray(matDef.emissiveFactor) && matDef.emissiveFactor.length === 3) {
      emissive.setRGB(
        matDef.emissiveFactor[0],
        matDef.emissiveFactor[1],
        matDef.emissiveFactor[2],
        THREE.LinearSRGBColorSpace
      );
    }
    const alpha = typeof base[3] === "number" ? base[3] : 1.0;
    const alphaMode = matDef.alphaMode || "OPAQUE";
    const opts = {
      color,
      metalness,
      roughness,
      emissive,
      side: matDef.doubleSided ? THREE.DoubleSide : THREE.FrontSide,
      transparent: alphaMode === "BLEND" || alpha < 0.999,
      opacity: alpha,
    };
    if (alphaMode === "MASK") {
      opts.alphaTest = typeof matDef.alphaCutoff === "number" ? matDef.alphaCutoff : 0.5;
      opts.transparent = false;
    }
    return new THREE.MeshStandardMaterial(opts);
  }

  function parseGlb(b64) {
    const bytes = decodeBase64(b64);
    const dv = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    let offset = 12;
    let gltf = null;
    let binBytes = new Uint8Array(0);
    while (offset + 8 <= bytes.byteLength) {
      const chunkLen = dv.getUint32(offset, true);
      const chunkType = dv.getUint32(offset + 4, true);
      offset += 8;
      const chunkData = bytes.subarray(offset, offset + chunkLen);
      offset += chunkLen;
      if (chunkType === 0x4E4F534A) {
        gltf = JSON.parse(new TextDecoder("utf-8").decode(chunkData));
      } else if (chunkType === 0x004E4942) {
        binBytes = chunkData;
      }
    }
    if (!gltf) throw new Error("Missing glTF JSON chunk");
    const materials = (gltf.materials || []).map(buildMaterial);

    function buildMeshGroup(meshIndex) {
      const meshDef = gltf.meshes[meshIndex];
      const group = new THREE.Group();
      for (const prim of meshDef.primitives || []) {
        const geom = new THREE.BufferGeometry();
        const attrs = prim.attributes || {};
        if (attrs.POSITION !== undefined) {
          const pos = readAccessor(gltf, binBytes, attrs.POSITION);
          geom.setAttribute("position", new THREE.BufferAttribute(pos.array, pos.itemSize, pos.normalized));
        }
        if (attrs.NORMAL !== undefined) {
          const norm = readAccessor(gltf, binBytes, attrs.NORMAL);
          geom.setAttribute("normal", new THREE.BufferAttribute(norm.array, norm.itemSize, norm.normalized));
        }
        if (attrs.TEXCOORD_0 !== undefined) {
          const uv = readAccessor(gltf, binBytes, attrs.TEXCOORD_0);
          geom.setAttribute("uv", new THREE.BufferAttribute(uv.array, uv.itemSize, uv.normalized));
        }
        if (prim.indices !== undefined) {
          const idx = readAccessor(gltf, binBytes, prim.indices);
          geom.setIndex(new THREE.BufferAttribute(idx.array, 1));
        }
        if (attrs.NORMAL === undefined) {
          geom.computeVertexNormals();
        }
        const mat = prim.material !== undefined ? materials[prim.material] : buildMaterial(null);
        group.add(new THREE.Mesh(geom, mat));
      }
      return group;
    }

    function buildNode(nodeIndex) {
      const def = gltf.nodes[nodeIndex];
      const obj = def.mesh !== undefined ? buildMeshGroup(def.mesh) : new THREE.Group();
      if (Array.isArray(def.matrix) && def.matrix.length === 16) {
        const m = new THREE.Matrix4().fromArray(def.matrix);
        obj.applyMatrix4(m);
      } else {
        if (Array.isArray(def.translation)) obj.position.fromArray(def.translation);
        if (Array.isArray(def.rotation)) obj.quaternion.fromArray(def.rotation);
        if (Array.isArray(def.scale)) obj.scale.fromArray(def.scale);
      }
      for (const childIndex of def.children || []) {
        obj.add(buildNode(childIndex));
      }
      return obj;
    }

    const root = new THREE.Group();
    const sceneDef = (gltf.scenes || [])[gltf.scene || 0];
    if (sceneDef && Array.isArray(sceneDef.nodes)) {
      for (const ni of sceneDef.nodes) root.add(buildNode(ni));
    } else {
      for (let i = 0; i < (gltf.meshes || []).length; i += 1) root.add(buildMeshGroup(i));
    }
    return root;
  }

  const modelRoot = parseGlb(cfg.glb_b64);
  const box = new THREE.Box3().setFromObject(modelRoot);
  const center = new THREE.Vector3();
  const sphere = new THREE.Sphere();
  if (!box.isEmpty()) {
    box.getCenter(center);
    box.getBoundingSphere(sphere);
    modelRoot.position.sub(center);
  }
  const radius = Math.max(sphere.radius || 1.0, 0.001);
  scene.add(modelRoot);

  const fov = 36;
  const fovRad = (fov * Math.PI) / 180;
  const aspect = W / H;
  const fitFactor = aspect < 1 ? 1 / Math.max(aspect, 0.5) : 1.0;
  const baseDist = (radius / Math.sin(fovRad / 2)) * 1.38 * fitFactor;
  const camera = new THREE.PerspectiveCamera(fov, aspect, radius * 0.01, radius * 100);

  const duration = Math.max(cfg.duration_s, 0.001);
  const easeInOut = (u) => (u < 0.5 ? 2 * u * u : 1 - Math.pow(-2 * u + 2, 2) / 2);
  const easeOutCubic = (u) => 1 - Math.pow(1 - u, 3);

  function setCameraSpherical(azRad, elevRad, dist, targetY = 0) {
    const cosE = Math.cos(elevRad);
    camera.position.set(
      dist * cosE * Math.sin(azRad),
      targetY + dist * Math.sin(elevRad),
      dist * cosE * Math.cos(azRad)
    );
    camera.lookAt(0, targetY, 0);
  }

  window.__vsSeek = (t) => {
    const u = Math.max(0, Math.min(1, t / duration));
    if (cfg.move === "turntable") {
      const az = u * Math.PI * 2;
      const elev = (26 * Math.PI) / 180;
      setCameraSpherical(az, elev, baseDist);
    } else if (cfg.move === "dolly") {
      const k = easeInOut(u);
      const dist = baseDist * (1.42 - 0.52 * k);
      const az = ((22 + 18 * k) * Math.PI) / 180;
      const elev = ((20 + 6 * k) * Math.PI) / 180;
      setCameraSpherical(az, elev, dist);
    } else if (cfg.move === "orbit") {
      const k = easeInOut(u);
      const az = ((-45 + 185 * k) * Math.PI) / 180;
      const elev = ((12 + 34 * Math.sin(Math.PI * u)) * Math.PI) / 180;
      const dist = baseDist * (1.12 - 0.14 * Math.sin(Math.PI * u));
      setCameraSpherical(az, elev, dist);
    } else {
      // reveal: rises from low hero silhouette into a clean 3/4 view.
      const k = easeOutCubic(u);
      const az = ((-30 + 65 * k) * Math.PI) / 180;
      const elev = ((-10 + 34 * k) * Math.PI) / 180;
      const dist = baseDist * (1.35 - 0.35 * k);
      const targetY = radius * (0.28 * (1 - k));
      setCameraSpherical(az, elev, dist, targetY);
    }
    renderer.render(scene, camera);
  };
  window.__vsSeek(0);
})();
"""


def build_model3d_shot_scene(
    glb_bytes: bytes,
    *,
    move: CameraMove = "turntable",
    lighting: LightingPreset = "studio",
    seconds: float = 6.0,
    width: int = 1080,
    height: int = 1080,
    fps: int = 30,
    background: str = "#0f141e",
    transparent: bool = False,
) -> SceneSpec:
    """Build a self-contained, sandboxed ``SceneSpec`` for a Three.js 3D shot."""
    validate_glb(glb_bytes)
    if move not in CAMERA_MOVES:
        raise ValueError(f"unsupported camera move {move!r}; choose from {', '.join(CAMERA_MOVES)}")
    if lighting not in LIGHTING_PRESETS:
        raise ValueError(f"unsupported lighting preset {lighting!r}; choose from {', '.join(LIGHTING_PRESETS)}")
    if not _HEX_COLOR.match(background):
        raise ValueError("background must be a 6-digit hex color such as #0f141e")
    if not 0 < seconds <= MAX_DURATION_S:
        raise ValueError(f"seconds must be in (0, {MAX_DURATION_S:g}]")
    if not (2 <= width <= MAX_WIDTH and 2 <= height <= MAX_HEIGHT) or width % 2 or height % 2:
        raise ValueError("width and height must be even integers within renderer limits")
    if not 1 <= fps <= MAX_FPS:
        raise ValueError(f"fps must be between 1 and {MAX_FPS}")

    payload = {
        "glb_b64": base64.b64encode(glb_bytes).decode("ascii"),
        "move": move,
        "lighting": lighting,
        "duration_s": float(seconds),
        "background": background,
    }
    encoded_json = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).replace("<", "\\u003c")
    vendor_three = (
        files("video_studio.graphics").joinpath("vendor", "three.min.js").read_text(encoding="utf-8")
    ).replace("</script", "<\\/script")
    html = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        "<style>html,body{margin:0;height:100%;overflow:hidden}canvas{display:block}</style>"
        f"<script>\n{vendor_three}\n</script></head><body>"
        f'<script id="model3d-data" type="application/json">{encoded_json}</script>'
        f"<script>\n{_PLAYER_JS}\n</script></body></html>"
    )
    if len(html) > MAX_HTML_CHARS:
        raise ValueError(f"encoded 3D scene exceeds {MAX_HTML_CHARS} characters; reduce GLB mesh size")
    return SceneSpec(
        html=html,
        width=width,
        height=height,
        fps=fps,
        duration_s=seconds,
        transparent=transparent,
    )


def render_glb_shot(
    glb_bytes: bytes,
    out_path: Path,
    *,
    move: CameraMove = "turntable",
    lighting: LightingPreset = "studio",
    seconds: float = 6.0,
    width: int = 1080,
    height: int = 1080,
    fps: int = 30,
    background: str = "#0f141e",
    transparent: bool = False,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> RenderResult:
    """Render a GLB model to a deterministic MP4 (or PNG still when 1 frame) via Chromium."""
    spec = build_model3d_shot_scene(
        glb_bytes,
        move=move,
        lighting=lighting,
        seconds=seconds,
        width=width,
        height=height,
        fps=fps,
        background=background,
        transparent=transparent,
    )
    return render_scene(spec, out_path, timeout_s=timeout_s)


def shot_renderer_status() -> tuple[bool, str]:
    """Report whether headless Chromium is available to render 3D GLB shots."""
    return browser_status()
