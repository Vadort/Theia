// Décor animé des écrans hors session : une planète vue du dessus, dont les courbes de niveau ondulent, et Theia (le logo)
// qui en fait le tour. Un seul programme WebGL, sans image ni bibliothèque. Sans carte graphique, il ne s'affiche pas : le
// décor fixe de la feuille de style le remplace. « Réduire les animations » : une seule image, sans mouvement.
const FRAME_MS = 1000 / 30;
const MAX_PIXELS = 2.6e6;                 // au-delà (écran 4K), le dessin est fait plus petit puis agrandi
const STACKED = 860;                      // même seuil que la feuille de style : décor au-dessus du formulaire

const VERTEX = 'attribute vec2 a;void main(){gl_Position=vec4(a,0.,1.);}';
const FRAGMENT = `precision highp float;
uniform vec2 R;      // taille en pixels
uniform vec3 C;      // centre de la planète et son rayon, en hauteurs d'écran
uniform float T;     // secondes
const float PI = 3.14159265;
float px;            // un pixel, en rayons de planète
float h2(vec2 p) { return fract(sin(dot(p, vec2(12.9898, 78.233))) * 43758.5453); }
float h3(vec3 p) { p = fract(p * .3183099 + .1); p *= 17.; return fract(p.x * p.y * p.z * (p.x + p.y + p.z)); }
float bruit(vec3 x) {
  vec3 i = floor(x), f = fract(x); f = f * f * f * (f * (f * 6. - 15.) + 10.);
  return mix(mix(mix(h3(i), h3(i + vec3(1, 0, 0)), f.x), mix(h3(i + vec3(0, 1, 0)), h3(i + vec3(1, 1, 0)), f.x), f.y),
    mix(mix(h3(i + vec3(0, 0, 1)), h3(i + vec3(1, 0, 1)), f.x), mix(h3(i + vec3(0, 1, 1)), h3(i + vec3(1, 1, 1)), f.x), f.y), f.z);
}
float relief(vec3 p) { return .78 * bruit(p) + .22 * bruit(p * 2.1 + 4.); }
float disque(vec2 q, float r) { return smoothstep(px, -px, length(q) - r); }
float trait(float d, float l) { return smoothstep(l + px, l - px, abs(d)); }
void main() {
  vec2 p = (gl_FragCoord.xy - .5 * R) / R.y, q = (p - C.xy) / C.z;
  px = 1.1 / (R.y * C.z);
  float d = length(q), an = atan(q.y, q.x);
  vec2 soleil = vec2(.92, .39);
  vec3 fond = vec3(.043, .059, .086), fin = vec3(.42, .52, .64), braise = vec3(1., .541, .239), argent = vec3(.79, .82, .86);
  vec3 c = mix(fond, vec3(.063, .086, .125), smoothstep(3.2, .6, d));
  // étoiles, absentes derrière le formulaire
  vec2 g = floor(q * 12.), f = fract(q * 12.) - .5; float e = h2(g);
  if (e > .955) c += smoothstep(2.75, 2.25, d) * vec3(.55, .62, .72) * (.5 + .35 * sin(T * 1.2 + e * 300.))
    * disque((f - vec2(h2(g + 3.), h2(g + 7.)) * .6 + .3) / 12., .0045 + .004 * h2(g + 1.));
  // cadran : cercle, orbite, graduations
  float orbite = 1.60;
  c += fin * .20 * trait(d - 1.27, .0022) * step(.5, fract(an * 30. / PI)) + fin * .34 * trait(d - orbite, .0030);
  float k = an * 60. / (2. * PI), gros = step(abs(fract(k / 5. + .5) - .5), .1);
  c += fin * (.28 + .34 * gros) * trait(abs(fract(k + .5) - .5) * 2. * PI / 60. * d, .0036) * step(1.755, d) * step(d, 1.785 + .045 * gros);
  // traînée de Theia, de plus en plus fine
  float a = .95 - T * .26, suite = mod(an - a, 2. * PI) / (2. * PI);
  vec2 theia = orbite * vec2(cos(a), sin(a));
  float w = .020 * pow(1. - min(suite / .62, 1.), 1.2);
  c = mix(c, mix(braise, vec3(.55, .20, .10), smoothstep(0., .5, suite)),
    smoothstep(w + px, w - px, abs(d - orbite)) * step(suite, .62) * step(.0004, w) * (1. - smoothstep(.15, .62, suite)));
  // planète vue du pôle : relief qui se déforme lentement, une courbe par niveau
  float dt = disque(q, 1.);
  if (d < 1.9) c += vec3(.16, .40, .62) * .16 * exp(-max(d - 1., 0.) * 7.) * (1. - dt);
  if (dt > 0.) {
    float lat = PI * .5 - d * 2.05, lon = an + T * .05;
    vec3 s = vec3(cos(lat) * cos(lon), cos(lat) * sin(lon), sin(lat));
    vec3 y = s * 1.5 + 21. + .42 * sin(T * vec3(.17, .13, .15) + vec3(0., 2., 4.)) + .10 * sin(s.zxy * 3. + T * .35);
    vec3 est = .015 * vec3(-sin(lon), cos(lon), 0.), nord = .015 * vec3(-sin(lat) * cos(lon), -sin(lat) * sin(lon), cos(lat));
    float n = relief(y), v = n * 12.;
    float pente = max(length(vec2(relief(y + est) - n, relief(y + nord) - n)) * 1200., .4);
    float ligne = smoothstep(.0105, .0045, abs(fract(v) - .5) / pente);
    vec3 t = mix(vec3(.070, .165, .265), vec3(.16, .36, .46), smoothstep(.25, .75, floor(v + .5) / 12.));
    t = mix(t, vec3(.52, .75, .80), ligne * .8);
    float o = dot(q, soleil) + .16 * d * d, jour = smoothstep(-px, px, o + .34), penombre = smoothstep(-px, px, o + .46);
    t *= mix(mix(.42, .70, penombre), 1., jour);
    c = mix(c, mix(t, vec3(.42, .66, .86), trait(d - .988, .012) * (.25 + .75 * jour)), dt);
  }
  // Theia : le logo (basalte, croissant de braise) et sa petite lune
  vec2 u = q - theia; float rt = .150;
  c = mix(c, fond, disque(u, rt + .035));
  vec3 b = mix(vec3(.165, .184, .220), vec3(.125, .140, .170),
    max(max(disque(u - vec2(-.03, -.045), .034), disque(u - vec2(-.06, .03), .018)), disque(u - vec2(.01, .055), .016)));
  b = mix(b, braise, disque(u, rt) * (1. - disque(u + soleil * .052, rt * .985)));
  c = mix(c, b, disque(u, rt)); c = mix(c, argent, trait(length(u) - rt, .0055));
  float m = -T * .9; vec2 lune = u - .235 * vec2(cos(m), sin(m));
  c = mix(c, fond, disque(lune, .046)); c = mix(c, argent, disque(lune, .031));
  gl_FragColor = vec4(c + (h2(gl_FragCoord.xy) - .5) / 255., 1.);
}`;

function program(gl) {
  const p = gl.createProgram();
  for (const [type, source] of [[gl.VERTEX_SHADER, VERTEX], [gl.FRAGMENT_SHADER, FRAGMENT]]) {
    const shader = gl.createShader(type);
    gl.shaderSource(shader, source);
    gl.compileShader(shader);
    gl.attachShader(p, shader);
  }
  gl.linkProgram(p);
  return gl.getProgramParameter(p, gl.LINK_STATUS) ? p : null;
}

/** Place de la planète pour une surface donnée : à gauche du formulaire, ou centrée dans la bande du haut (petit écran). */
export function planetPlace(width, height, stacked) {
  const ratio = width / height;
  if (stacked) return [0, 0, Math.min(0.262, ratio * 0.262)];
  return [ratio * -0.2025, 0, Math.min(0.262, ratio * 0.155)];
}

/** Anime le décor `sky` (élément `.auth-sky`) tant qu'il est affiché. */
export function animateSky(sky) {
  if (typeof document === 'undefined' || typeof requestAnimationFrame !== 'function' || typeof matchMedia !== 'function') return;
  const canvas = document.createElement('canvas');
  // Rendu logiciel (pas de carte graphique) refusé : l'animation occuperait le processeur du poste.
  const gl = canvas.getContext?.('webgl', { antialias: false, alpha: false, failIfMajorPerformanceCaveat: true, powerPreference: 'low-power' });
  const p = gl && program(gl);
  if (!p) return;
  gl.useProgram(p);
  gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer());
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW);
  const corner = gl.getAttribLocation(p, 'a');
  gl.enableVertexAttribArray(corner);
  gl.vertexAttribPointer(corner, 2, gl.FLOAT, false, 0, 0);
  const at = (name) => gl.getUniformLocation(p, name);
  const [size, place, time] = [at('R'), at('C'), at('T')];
  const still = matchMedia('(prefers-reduced-motion: reduce)');
  let shown = false; let last = -Infinity; let start = null; let drawn = ''; let count = 0; let frozen = still.matches;

  const frame = (now) => {
    if (!sky.isConnected) {
      if (shown) { gl.getExtension('WEBGL_lose_context')?.loseContext(); return; }   // écran quitté : tout est libéré
    } else if (canvas.clientWidth && now - last >= FRAME_MS - 2) {
      shown = true; start ??= now;
      // Poste trop lent (moins de 10 images par seconde au début) : la dernière image reste, sans mouvement.
      if (count === 40 && now - start > 4000 && !document.hidden) frozen = true;
      const { clientWidth: cw, clientHeight: ch } = canvas;
      const scale = Math.min(window.devicePixelRatio || 1, 2, Math.sqrt(MAX_PIXELS / (cw * ch)));
      const w = Math.round(cw * scale); const hgt = Math.round(ch * scale);
      if (!frozen || drawn !== `${w}x${hgt}`) {
        if (canvas.width !== w || canvas.height !== hgt) { canvas.width = w; canvas.height = hgt; gl.viewport(0, 0, w, hgt); }
        gl.uniform2f(size, w, hgt);
        gl.uniform3fv(place, planetPlace(w, hgt, window.innerWidth <= STACKED));
        gl.uniform1f(time, still.matches ? 0 : (now - start) / 1000);
        gl.drawArrays(gl.TRIANGLES, 0, 3);
        drawn = `${w}x${hgt}`; last = now; count += 1;
        sky.classList.add('is-live');
      }
    }
    requestAnimationFrame(frame);
  };
  canvas.addEventListener('webglcontextlost', () => { sky.classList.remove('is-live'); canvas.remove(); });
  sky.append(canvas);
  requestAnimationFrame(frame);
}
