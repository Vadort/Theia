// EBU R 103 v3.0 sur GPU (filtre FFmpeg program_opencl) : masque des pixels hors gamut RGB d'une trame.
//
// Même calcul, au pixel près, que la chaîne CPU de mam/pad.py (gamut_filter, moteur « cpu ») :
//   1. filtre passe-bas 1/16·[1 2 3 4 3 2 1] sur les lignes puis 1/4·[1 2 1] sur les colonnes, sur chaque plan de la
//      trame (luminance et chrominance à leur propre résolution), arrondi entier à chaque passe (vf_convolution :
//      demi vers le haut, bords en miroir) ;
//   2. compression dans la plage nominale, sans écrêtage : Y'c = 64 + k·Y', C = 512 + k·(C − 512), k = 876/1024,
//      tronquée à l'entier (vf_lut) ;
//   3. chrominance 4:2:2 ramenée à la résolution de la luminance (échantillons co-situés à gauche : copie sur les
//      colonnes paires, moyenne arrondie des deux voisins sur les colonnes impaires, comme zimg) ;
//   4. conversion BT.709 plage limitée → RGB plage complète 16 bits (R16 = R·65535) ; hors tolérance si R, G ou B
//      < 1280 ou > 62976, c'est-à-dire hors 20–984 en 10 bits après la compression du point 2.
//
// Entrées : trois plans 16 bits (Y, U, V) issus de format=yuv422p16le (code 10 bits décalé de 6 bits, bits de poids
// fort recopiés en bas : code = valeur >> 6). Sortie (taille et format du plan Y) : MASK (4096) si le pixel est hors
// tolérance, 0 sinon. Les 4 colonnes de chaque bord et la première et la dernière ligne sont retirées ensuite
// (crop), comme sur CPU.

__constant sampler_t S = CLK_NORMALIZED_COORDS_FALSE | CLK_ADDRESS_CLAMP_TO_EDGE | CLK_FILTER_NEAREST;
__constant float HT[7] = {1, 2, 3, 4, 3, 2, 1};
__constant float VT[3] = {1, 2, 1};
#define MASK 4096.0f
#define LO16 1280.0f
#define HI16 62976.0f

static int code10(__read_only image2d_t img, int x, int y) {
  return ((int)(read_imagef(img, S, (int2)(x, y)).x * 65535.0f + 0.5f)) >> 6;
}

static int mirror(int i, int n) {
  if (i < 0) i = -i;
  if (i >= n) i = 2 * (n - 1) - i;
  return i;
}

// Filtre séparable : lignes puis colonnes, arrondi à chaque passe.
static float lowpass(__read_only image2d_t img, int x, int y, int w, int h) {
  float col = 0.0f;
  for (int j = -1; j <= 1; j++) {
    int yy = mirror(y + j, h);
    float row = 0.0f;
    for (int i = -3; i <= 3; i++) row += HT[i + 3] * (float)code10(img, mirror(x + i, w), yy);
    col += VT[j + 1] * floor(row / 16.0f + 0.5f);
  }
  return floor(col / 4.0f + 0.5f);
}

static float chroma(__read_only image2d_t img, int cx, int y, int cw, int h, float k) {
  return floor(512.0f + (lowpass(img, cx, y, cw, h) - 512.0f) * k);
}

__kernel void r103(__write_only image2d_t dst, unsigned int index, __read_only image2d_t py,
                   __read_only image2d_t pu, __read_only image2d_t pv) {
  int x = get_global_id(0), y = get_global_id(1);
  int w = get_image_width(py), h = get_image_height(py), cw = get_image_width(pu);
  if (x >= w || y >= h) return;
  const float k = 876.0f / 1024.0f;
  float Y = floor(64.0f + lowpass(py, x, y, w, h) * k);
  int cx = x >> 1;
  float U = chroma(pu, cx, y, cw, h, k), V = chroma(pv, cx, y, cw, h, k);
  if (x & 1) {
    int cn = min(cx + 1, cw - 1);
    U = floor(0.5f * (U + chroma(pu, cn, y, cw, h, k)) + 0.5f);
    V = floor(0.5f * (V + chroma(pv, cn, y, cw, h, k)) + 0.5f);
  }
  float yn = (Y - 64.0f) / 876.0f, un = (U - 512.0f) / 896.0f, vn = (V - 512.0f) / 896.0f;
  const float kr = 0.2126f, kb = 0.0722f, kg = 1.0f - kr - kb;
  float r = rint((yn + 2.0f * (1.0f - kr) * vn) * 65535.0f);
  float b = rint((yn + 2.0f * (1.0f - kb) * un) * 65535.0f);
  float g = rint(((yn - kr * (yn + 2.0f * (1.0f - kr) * vn) - kb * (yn + 2.0f * (1.0f - kb) * un)) / kg) * 65535.0f);
  int out = r < LO16 || r > HI16 || g < LO16 || g > HI16 || b < LO16 || b > HI16;
  write_imagef(dst, (int2)(x, y), (float4)(out ? MASK / 65535.0f : 0.0f, 0.0f, 0.0f, 1.0f));
}
