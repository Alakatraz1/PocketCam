#include <cuda_fp16.h>
#include <cuda_runtime.h>
#include <pthread.h>

#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>

namespace {

pthread_mutex_t g_cuda_mtx = PTHREAD_MUTEX_INITIALIZER;
struct ScopedLock {
    explicit ScopedLock(pthread_mutex_t& m) : mtx_(m) { pthread_mutex_lock(&mtx_); }
    ~ScopedLock() { pthread_mutex_unlock(&mtx_); }
    pthread_mutex_t& mtx_;
};
bool g_initialized = false;

// Persistent VRAM cache (resized monotonically, reused across frames)
uint16_t* d_raw_u16 = nullptr;
size_t d_raw_u16_bytes = 0;

float* d_bayer_a = nullptr;
size_t d_bayer_a_bytes = 0;

float* d_bayer_b = nullptr;
size_t d_bayer_b_bytes = 0;

float* d_master_dark = nullptr;
size_t d_master_dark_bytes = 0;
int g_dark_h = 0;
int g_dark_w = 0;
bool g_has_dark = false;

float* d_lsm_gains = nullptr;
size_t d_lsm_bytes = 0;

float* d_rgb_f32 = nullptr;
size_t d_rgb_f32_bytes = 0;

uint16_t* d_strip_fp16 = nullptr;
size_t d_strip_fp16_bytes = 0;

uint8_t* d_mask_u8 = nullptr;
size_t d_mask_u8_bytes = 0;

float* d_strip_out_f32 = nullptr;
size_t d_strip_out_f32_bytes = 0;

int32_t* d_cov_i32 = nullptr;
size_t d_cov_i32_bytes = 0;

float* d_stack_weights = nullptr;
size_t d_stack_weights_bytes = 0;

float* d_stack_scales = nullptr;
size_t d_stack_scales_bytes = 0;

float* d_stack_offsets = nullptr;
size_t d_stack_offsets_bytes = 0;

// Timelapse persistent VRAM buffers
float* d_bg_coarse = nullptr;
size_t d_bg_coarse_bytes = 0;

uint8_t* d_u8_a = nullptr;
size_t d_u8_a_bytes = 0;

uint8_t* d_u8_b = nullptr;
size_t d_u8_b_bytes = 0;

uint8_t* d_trails_u8 = nullptr;
size_t d_trails_u8_bytes = 0;
int g_trails_h = 0;
int g_trails_w = 0;

uint8_t* d_out_4k_u8 = nullptr;
size_t d_out_4k_u8_bytes = 0;

template <typename T>
bool ensure_buf(T** ptr, size_t* cur_bytes, size_t need_bytes) {
    if (need_bytes == 0) return true;
    if (*ptr != nullptr && *cur_bytes >= need_bytes) return true;
    if (*ptr != nullptr) {
        cudaFree(*ptr);
        *ptr = nullptr;
        *cur_bytes = 0;
    }
    cudaError_t err = cudaMalloc(reinterpret_cast<void**>(ptr), need_bytes);
    if (err != cudaSuccess) {
        *ptr = nullptr;
        *cur_bytes = 0;
        return false;
    }
    *cur_bytes = need_bytes;
    return true;
}

__device__ __forceinline__ int clampi(int v, int lo, int hi) {
    return v < lo ? lo : (v > hi ? hi : v);
}

__device__ __forceinline__ float clampf(float v, float lo, float hi) {
    return v < lo ? lo : (v > hi ? hi : v);
}

// ---------------------------------------------------------------------------
// Kernel 1: 4-phase dynamic Black Level subtraction + Master Dark subtraction
// ---------------------------------------------------------------------------
__global__ void k_bayer_bl_dark(
    const uint16_t* __restrict__ raw_u16,
    const float* __restrict__ dark_hw,
    int has_dark,
    int h, int w,
    float bl0, float bl1, float bl2, float bl3,
    float inv0, float inv1, float inv2, float inv3,
    float* __restrict__ out_bayer
) {
    int x = blockIdx.x * blockDim.x + threadIdx.x;
    int y = blockIdx.y * blockDim.y + threadIdx.y;
    if (x >= w || y >= h) return;

    int phase = ((y & 1) << 1) | (x & 1);
    float bl = (phase == 0) ? bl0 : ((phase == 1) ? bl1 : ((phase == 2) ? bl2 : bl3));
    float inv = (phase == 0) ? inv0 : ((phase == 1) ? inv1 : ((phase == 2) ? inv2 : inv3));

    int idx = y * w + x;
    float v = (static_cast<float>(raw_u16[idx]) - bl) * inv;
    if (has_dark) {
        v -= dark_hw[idx];
    }
    out_bayer[idx] = v;
}

#define PC_SWAP(a, b) do { if ((a) > (b)) { float _t = (a); (a) = (b); (b) = _t; } } while (0)

__device__ __forceinline__ float median9(float* v) {
    // Minimal 19-comparator Batcher / optimal 9-element median network
    PC_SWAP(v[1], v[2]); PC_SWAP(v[4], v[5]); PC_SWAP(v[7], v[8]);
    PC_SWAP(v[0], v[1]); PC_SWAP(v[3], v[4]); PC_SWAP(v[6], v[7]);
    PC_SWAP(v[1], v[2]); PC_SWAP(v[4], v[5]); PC_SWAP(v[7], v[8]);
    PC_SWAP(v[0], v[3]); PC_SWAP(v[5], v[8]); PC_SWAP(v[4], v[7]);
    PC_SWAP(v[3], v[6]); PC_SWAP(v[1], v[4]); PC_SWAP(v[2], v[5]);
    PC_SWAP(v[4], v[7]); PC_SWAP(v[4], v[2]); PC_SWAP(v[6], v[4]);
    PC_SWAP(v[4], v[2]);
    return v[4];
}

// ---------------------------------------------------------------------------
// Kernel 2: Pre-demosaic Bayer hot/cold pixel filter + LensShadingMap flat-field
// CFA codes: 0=RGGB, 1=GRBG, 2=GBRG, 3=BGGR
// ---------------------------------------------------------------------------
__global__ void k_bayer_hotpixel_lsm(
    const float* __restrict__ in_bayer,
    const float* __restrict__ lsm_gains,
    int has_lsm, int lsm_w, int lsm_h, float center_g,
    int h, int w, int cfa_code, float sigma_thresh,
    float* __restrict__ out_bayer
) {
    int x = blockIdx.x * blockDim.x + threadIdx.x;
    int y = blockIdx.y * blockDim.y + threadIdx.y;
    if (x >= w || y >= h) return;

    float vals[9];
    float diffs[9];
    int k = 0;
    for (int dy = -2; dy <= 2; dy += 2) {
        int ny = y + dy;
        if (ny < 0) ny += 2;
        if (ny >= h) ny -= 2;
        for (int dx = -2; dx <= 2; dx += 2) {
            int nx = x + dx;
            if (nx < 0) nx += 2;
            if (nx >= w) nx -= 2;
            vals[k++] = in_bayer[ny * w + nx];
        }
    }
    float cur = vals[4];
    float sorted[9];
    for (int i = 0; i < 9; ++i) sorted[i] = vals[i];
    float med = median9(sorted);

    for (int i = 0; i < 9; ++i) diffs[i] = fabsf(vals[i] - med);
    float mad = 1.4826f * median9(diffs);
    float thresh = fmaxf(sigma_thresh * mad, 0.015f);

    float cross_sum = 0.0f;
    for (int dy = -1; dy <= 1; ++dy) {
        int ny = clampi(y + dy, 0, h - 1);
        for (int dx = -1; dx <= 1; ++dx) {
            int nx = clampi(x + dx, 0, w - 1);
            cross_sum += in_bayer[ny * w + nx];
        }
    }
    float cross_mean = cross_sum * (1.0f / 9.0f);
    float diff = cur - med;
    float cross_sub = cross_mean - med;
    bool is_hot = (diff > thresh) && (cross_sub < 0.25f * diff);
    bool is_cold = (diff < -thresh);
    float out_val = (is_hot || is_cold) ? med : cur;

    if (has_lsm && lsm_w > 1 && lsm_h > 1) {
        // Map (y&1, x&1) to Android LensShadingMap channel [R=0, Ge=1, Go=2, B=3]
        int phase = ((y & 1) << 1) | (x & 1);
        int ch = 0;
        if (cfa_code == 0) { // RGGB
            ch = phase;
        } else if (cfa_code == 1) { // GRBG
            static const int map1[4] = {1, 0, 3, 2};
            ch = map1[phase];
        } else if (cfa_code == 2) { // GBRG
            static const int map2[4] = {1, 3, 0, 2};
            ch = map2[phase];
        } else { // BGGR
            static const int map3[4] = {3, 2, 1, 0};
            ch = map3[phase];
        }

        float fx = (static_cast<float>(x >> 1)) * static_cast<float>(lsm_w - 1) / fmaxf(1.0f, static_cast<float>((w >> 1) - 1));
        float fy = (static_cast<float>(y >> 1)) * static_cast<float>(lsm_h - 1) / fmaxf(1.0f, static_cast<float>((h >> 1) - 1));
        int x0 = clampi(static_cast<int>(floorf(fx)), 0, lsm_w - 2);
        int y0 = clampi(static_cast<int>(floorf(fy)), 0, lsm_h - 2);
        float tx = clampf(fx - x0, 0.0f, 1.0f);
        float ty = clampf(fy - y0, 0.0f, 1.0f);

        float g00 = lsm_gains[(y0 * lsm_w + x0) * 4 + ch];
        float g10 = lsm_gains[(y0 * lsm_w + (x0 + 1)) * 4 + ch];
        float g01 = lsm_gains[((y0 + 1) * lsm_w + x0) * 4 + ch];
        float g11 = lsm_gains[((y0 + 1) * lsm_w + (x0 + 1)) * 4 + ch];
        float g_interp = ((1.0f - ty) * ((1.0f - tx) * g00 + tx * g10) + ty * ((1.0f - tx) * g01 + tx * g11)) / center_g;
        out_val *= clampf(g_interp, 0.5f, 4.0f);
    }

    out_bayer[y * w + x] = out_val;
}

__device__ __forceinline__ float rd_bayer(const float* __restrict__ b, int y, int x, int h, int w) {
    if (y < 0) y = -y;
    if (y >= h) y = 2 * h - 2 - y;
    if (x < 0) x = -x;
    if (x >= w) x = 2 * w - 2 - x;
    return b[y * w + x];
}

// Reconstruct Green at (y, x) via edge-aware directional interpolation
__device__ __forceinline__ float interp_green(const float* __restrict__ b, int y, int x, int h, int w, int is_green) {
    float c = rd_bayer(b, y, x, h, w);
    if (is_green) return c;
    float gl = rd_bayer(b, y, x - 1, h, w);
    float gr = rd_bayer(b, y, x + 1, h, w);
    float gu = rd_bayer(b, y - 1, x, h, w);
    float gd = rd_bayer(b, y + 1, x, h, w);

    float c_l2 = rd_bayer(b, y, x - 2, h, w);
    float c_r2 = rd_bayer(b, y, x + 2, h, w);
    float c_u2 = rd_bayer(b, y - 2, x, h, w);
    float c_d2 = rd_bayer(b, y + 2, x, h, w);

    float grad_h = fabsf(gl - gr) + fabsf(2.0f * c - c_l2 - c_r2);
    float grad_v = fabsf(gu - gd) + fabsf(2.0f * c - c_u2 - c_d2);

    float gh = 0.5f * (gl + gr) + 0.25f * (2.0f * c - c_l2 - c_r2);
    float gv = 0.5f * (gu + gd) + 0.25f * (2.0f * c - c_u2 - c_d2);
    if (fabsf(grad_h - grad_v) < 1e-6f) return 0.5f * (gh + gv);
    return (grad_h < grad_v) ? gh : gv;
}

// 0=R, 1=G, 2=B
__device__ __forceinline__ int pixel_color(int y, int x, int cfa_code) {
    int phase = ((y & 1) << 1) | (x & 1);
    if (cfa_code == 0) { // RGGB
        return (phase == 0) ? 0 : ((phase == 3) ? 2 : 1);
    } else if (cfa_code == 1) { // GRBG
        return (phase == 1) ? 0 : ((phase == 2) ? 2 : 1);
    } else if (cfa_code == 2) { // GBRG
        return (phase == 2) ? 0 : ((phase == 1) ? 2 : 1);
    } else { // BGGR
        return (phase == 3) ? 0 : ((phase == 0) ? 2 : 1);
    }
}

// ---------------------------------------------------------------------------
// Kernel 3: True 32-bit float Edge-Aware Demosaicing (Zero 16-bit Quantization)
// ---------------------------------------------------------------------------
__global__ void k_bayer_demosaic_ea_f32(
    const float* __restrict__ bayer,
    int h, int w, int cfa_code,
    float* __restrict__ out_rgb_f32
) {
    int x = blockIdx.x * blockDim.x + threadIdx.x;
    int y = blockIdx.y * blockDim.y + threadIdx.y;
    if (x >= w || y >= h) return;

    int col = pixel_color(y, x, cfa_code);
    float R, G, B;

    if (col == 1) {
        G = rd_bayer(bayer, y, x, h, w);
        int left_col = pixel_color(y, x - 1, cfa_code);
        float c_l = rd_bayer(bayer, y, x - 1, h, w) - interp_green(bayer, y, x - 1, h, w, 0);
        float c_r = rd_bayer(bayer, y, x + 1, h, w) - interp_green(bayer, y, x + 1, h, w, 0);
        float c_u = rd_bayer(bayer, y - 1, x, h, w) - interp_green(bayer, y - 1, x, h, w, 0);
        float c_d = rd_bayer(bayer, y + 1, x, h, w) - interp_green(bayer, y + 1, x, h, w, 0);
        float horiz = G + 0.5f * (c_l + c_r);
        float vert = G + 0.5f * (c_u + c_d);
        if (left_col == 0) {
            R = horiz;
            B = vert;
        } else {
            B = horiz;
            R = vert;
        }
    } else {
        G = interp_green(bayer, y, x, h, w, 0);
        float c_tl = rd_bayer(bayer, y - 1, x - 1, h, w) - interp_green(bayer, y - 1, x - 1, h, w, 0);
        float c_tr = rd_bayer(bayer, y - 1, x + 1, h, w) - interp_green(bayer, y - 1, x + 1, h, w, 0);
        float c_bl = rd_bayer(bayer, y + 1, x - 1, h, w) - interp_green(bayer, y + 1, x - 1, h, w, 0);
        float c_br = rd_bayer(bayer, y + 1, x + 1, h, w) - interp_green(bayer, y + 1, x + 1, h, w, 0);
        float other = G + 0.25f * (c_tl + c_tr + c_bl + c_br);
        float self_v = rd_bayer(bayer, y, x, h, w);
        if (col == 0) {
            R = self_v;
            B = other;
        } else {
            B = self_v;
            R = other;
        }
    }

    size_t out_idx = (static_cast<size_t>(y) * w + x) * 3;
    out_rgb_f32[out_idx + 0] = R;
    out_rgb_f32[out_idx + 1] = G;
    out_rgb_f32[out_idx + 2] = B;
}

// ---------------------------------------------------------------------------
// Kernel 4: Winsorized Kappa-Sigma Clipped Quality-Weighted Stack (GPU)
// ---------------------------------------------------------------------------
constexpr int MAX_STACK_FRAMES = 256;

__device__ float kth_smallest(float* a, int n, int k) {
    int l = 0, r = n - 1;
    while (l < r) {
        float pivot = a[l + ((r - l) >> 1)];
        int i = l, j = r;
        while (i <= j) {
            while (a[i] < pivot) ++i;
            while (a[j] > pivot) --j;
            if (i <= j) {
                float t = a[i];
                a[i] = a[j];
                a[j] = t;
                ++i;
                --j;
            }
        }
        if (j < k) l = i;
        if (k < i) r = j;
    }
    return a[k];
}

__device__ __forceinline__ float exact_median(float* a, int n) {
    if (n <= 0) return 0.0f;
    if (n & 1) return kth_smallest(a, n, n >> 1);
    float m1 = kth_smallest(a, n, (n >> 1) - 1);
    float m2 = kth_smallest(a, n, n >> 1);
    return 0.5f * (m1 + m2);
}

__global__ void k_winsorized_stack_strip(
    const uint16_t* __restrict__ strip_fp16, // [n, strip_h, w, 3]
    const uint8_t* __restrict__ mask_u8,     // [n, strip_h, w]
    int n_frames, int strip_h, int w,
    const float* __restrict__ weights,       // [n]
    const float* __restrict__ scales3,       // [n * 3]
    const float* __restrict__ offsets3,      // [n * 3]
    float kappa,
    float* __restrict__ out_rgb_f32,         // [strip_h, w, 3]
    int32_t* __restrict__ out_cov_i32        // [strip_h, w]
) {
    int x = blockIdx.x * blockDim.x + threadIdx.x;
    int sy = blockIdx.y * blockDim.y + threadIdx.y;
    if (x >= w || sy >= strip_h) return;

    size_t pix_stride = static_cast<size_t>(strip_h) * w;
    size_t p_idx = static_cast<size_t>(sy) * w + x;

    uint8_t valid_idx[MAX_STACK_FRAMES];
    int cov = 0;
    int n_lim = n_frames < MAX_STACK_FRAMES ? n_frames : MAX_STACK_FRAMES;
    for (int i = 0; i < n_lim; ++i) {
        if (mask_u8[static_cast<size_t>(i) * pix_stride + p_idx] > 0) {
            valid_idx[cov++] = static_cast<uint8_t>(i);
        }
    }
    out_cov_i32[p_idx] = cov;

    if (cov == 0) {
        out_rgb_f32[p_idx * 3 + 0] = 0.0f;
        out_rgb_f32[p_idx * 3 + 1] = 0.0f;
        out_rgb_f32[p_idx * 3 + 2] = 0.0f;
        return;
    }

    float orig[MAX_STACK_FRAMES];
    float work[MAX_STACK_FRAMES];
    float tmp[MAX_STACK_FRAMES];

    for (int c = 0; c < 3; ++c) {
        for (int k = 0; k < cov; ++k) {
            int i = valid_idx[k];
            uint16_t bits = strip_fp16[(static_cast<size_t>(i) * pix_stride + p_idx) * 3 + c];
            float v = __half2float(__ushort_as_half(bits));
            v = v * scales3[i * 3 + c] + offsets3[i * 3 + c];
            orig[k] = v;
            work[k] = v;
            tmp[k] = v;
        }
        if (cov == 1) {
            out_rgb_f32[p_idx * 3 + c] = orig[0];
            continue;
        }

        float med = exact_median(tmp, cov);
        for (int it = 0; it < 2; ++it) {
            for (int k = 0; k < cov; ++k) tmp[k] = fabsf(work[k] - med);
            float sig = fmaxf(1.4826f * exact_median(tmp, cov), 1e-6f);
            float lo = med - 1.5f * sig;
            float hi = med + 1.5f * sig;
            for (int k = 0; k < cov; ++k) {
                work[k] = fminf(hi, fmaxf(lo, work[k]));
                tmp[k] = work[k];
            }
            med = exact_median(tmp, cov);
        }

        for (int k = 0; k < cov; ++k) tmp[k] = fabsf(work[k] - med);
        float sig = fmaxf(1.4826f * exact_median(tmp, cov), 1e-6f);
        float gate = kappa * sig;

        float w_sum = 0.0f;
        float val_sum = 0.0f;
        for (int k = 0; k < cov; ++k) {
            if (fabsf(orig[k] - med) <= gate) {
                float wt = weights[valid_idx[k]];
                w_sum += wt;
                val_sum += wt * orig[k];
            }
        }
        out_rgb_f32[p_idx * 3 + c] = (w_sum > 1e-12f) ? (val_sum / w_sum) : med;
    }
}

// ---------------------------------------------------------------------------
// Kernel 5: Fused Timelapse Background Removal + Color Calibration + SCNR + Lupton sRGB
// ---------------------------------------------------------------------------
__device__ __forceinline__ float lin_to_srgb_f(float x) {
    x = clampf(x, 0.0f, 1.0f);
    return (x <= 0.0031308f) ? (x * 12.92f) : (1.055f * powf(x, 1.0f / 2.4f) - 0.055f);
}

__global__ void k_tl_postprocess_f32_to_u8(
    const float* __restrict__ rgb_f32,
    const float* __restrict__ bg_coarse,
    int bg_h, int bg_w,
    int h, int w,
    float ng_r, float ng_g, float ng_b,
    const float* __restrict__ ccm9, int use_ccm,
    float sky_r, float sky_g, float sky_b,
    float wb_r, float wb_b,
    float y_med, float y_sig,
    float black_pt, float beta, float white_pt, float inv_asinh_denom,
    uint8_t* __restrict__ out_u8
) {
    int x = blockIdx.x * blockDim.x + threadIdx.x;
    int y = blockIdx.y * blockDim.y + threadIdx.y;
    if (x >= w || y >= h) return;

    size_t idx = (static_cast<size_t>(y) * w + x) * 3;
    float r = rgb_f32[idx + 0];
    float g = rgb_f32[idx + 1];
    float b = rgb_f32[idx + 2];

    // Bilinear sample coarse TPS background dome
    float fx = (static_cast<float>(x) + 0.5f) * static_cast<float>(bg_w) / static_cast<float>(w) - 0.5f;
    float fy = (static_cast<float>(y) + 0.5f) * static_cast<float>(bg_h) / static_cast<float>(h) - 0.5f;
    int x0 = clampi(static_cast<int>(floorf(fx)), 0, bg_w - 1);
    int y0 = clampi(static_cast<int>(floorf(fy)), 0, bg_h - 1);
    int x1 = clampi(x0 + 1, 0, bg_w - 1);
    int y1 = clampi(y0 + 1, 0, bg_h - 1);
    float tx = clampf(fx - floorf(fx), 0.0f, 1.0f);
    float ty = clampf(fy - floorf(fy), 0.0f, 1.0f);

    float bg3[3];
    for (int c = 0; c < 3; ++c) {
        float b00 = bg_coarse[(y0 * bg_w + x0) * 3 + c];
        float b10 = bg_coarse[(y0 * bg_w + x1) * 3 + c];
        float b01 = bg_coarse[(y1 * bg_w + x0) * 3 + c];
        float b11 = bg_coarse[(y1 * bg_w + x1) * 3 + c];
        bg3[c] = (1.0f - ty) * ((1.0f - tx) * b00 + tx * b10) + ty * ((1.0f - tx) * b01 + tx * b11);
    }

    const float pedestal = 0.0015f;
    r = fmaxf(r - bg3[0] + pedestal, 0.0f) * ng_r;
    g = fmaxf(g - bg3[1] + pedestal, 0.0f) * ng_g;
    b = fmaxf(b - bg3[2] + pedestal, 0.0f) * ng_b;

    if (use_ccm) {
        float nr = fmaxf(ccm9[0] * r + ccm9[1] * g + ccm9[2] * b, 0.0f);
        float ng = fmaxf(ccm9[3] * r + ccm9[4] * g + ccm9[5] * b, 0.0f);
        float nb = fmaxf(ccm9[6] * r + ccm9[7] * g + ccm9[8] * b, 0.0f);
        r = nr; g = ng; b = nb;
    }

    r = fmaxf(r - sky_r + pedestal, 0.0f);
    g = fmaxf(g - sky_g + pedestal, 0.0f);
    b = fmaxf(b - sky_b + pedestal, 0.0f);

    r = fmaxf((r - pedestal) * wb_r + pedestal, 0.0f);
    b = fmaxf((b - pedestal) * wb_b + pedestal, 0.0f);

    // Background-masked SCNR
    float Y_scnr = 0.2126f * r + 0.7152f * g + 0.0722f * b;
    float bg_wgt = expf(-fmaxf(0.0f, Y_scnr - y_med) / (3.0f * fmaxf(y_sig, 1e-6f)));
    float scnr_g = fminf(g, 0.5f * (r + b));
    g = g * (1.0f - 0.75f * bg_wgt) + scnr_g * (0.75f * bg_wgt);

    // Lupton color-preserving arcsinh stretch
    r = fmaxf(r - black_pt, 0.0f);
    g = fmaxf(g - black_pt, 0.0f);
    b = fmaxf(b - black_pt, 0.0f);
    float I = 0.2126f * r + 0.7152f * g + 0.0722f * b;
    float I_st = asinhf(beta * I) * inv_asinh_denom;
    float ratio = I_st / fmaxf(I, 1e-7f);
    r *= ratio; g *= ratio; b *= ratio;

    float max_ch = fmaxf(r, fmaxf(g, b));
    if (max_ch > 1.0f) {
        float inv_m = 1.0f / max_ch;
        r *= inv_m; g *= inv_m; b *= inv_m;
    }

    out_u8[idx + 0] = static_cast<uint8_t>(clampf(roundf(lin_to_srgb_f(r) * 255.0f), 0.0f, 255.0f));
    out_u8[idx + 1] = static_cast<uint8_t>(clampf(roundf(lin_to_srgb_f(g) * 255.0f), 0.0f, 255.0f));
    out_u8[idx + 2] = static_cast<uint8_t>(clampf(roundf(lin_to_srgb_f(b) * 255.0f), 0.0f, 255.0f));
}

// ---------------------------------------------------------------------------
// Kernel 6: Fast YCbCr Chroma-Only Bilateral Filter + Star-Trails VRAM Accumulator
// ---------------------------------------------------------------------------
__device__ __forceinline__ void rgb_to_ycbcr(float r, float g, float b, float& y, float& cb, float& cr) {
    y  =  0.299f * r + 0.587f * g + 0.114f * b;
    cb = -0.168736f * r - 0.331264f * g + 0.5f * b;
    cr =  0.5f * r - 0.418688f * g - 0.081312f * b;
}

__global__ void k_tl_chroma_bilateral_trails(
    const uint8_t* __restrict__ in_u8,
    int h, int w, int update_trails,
    uint8_t* __restrict__ out_u8,
    uint8_t* __restrict__ trails_u8
) {
    int x = blockIdx.x * blockDim.x + threadIdx.x;
    int y = blockIdx.y * blockDim.y + threadIdx.y;
    if (x >= w || y >= h) return;

    size_t c_idx = (static_cast<size_t>(y) * w + x) * 3;
    float cr0 = in_u8[c_idx + 0];
    float cg0 = in_u8[c_idx + 1];
    float cb0 = in_u8[c_idx + 2];

    float y0, u0, v0;
    rgb_to_ycbcr(cr0, cg0, cb0, y0, u0, v0);

    const float inv_2sc2 = 1.0f / (2.0f * 18.0f * 18.0f);
    const float inv_2ss2 = 1.0f / (2.0f * 3.5f * 3.5f);

    float w_sum = 0.0f;
    float u_sum = 0.0f;
    float v_sum = 0.0f;

    for (int dy = -2; dy <= 2; ++dy) {
        int ny = clampi(y + dy, 0, h - 1);
        for (int dx = -2; dx <= 2; ++dx) {
            int nx = clampi(x + dx, 0, w - 1);
            size_t n_idx = (static_cast<size_t>(ny) * w + nx) * 3;
            float yy, uu, vv;
            rgb_to_ycbcr(in_u8[n_idx + 0], in_u8[n_idx + 1], in_u8[n_idx + 2], yy, uu, vv);
            float dc2 = (uu - u0) * (uu - u0) + (vv - v0) * (vv - v0);
            float ds2 = static_cast<float>(dx * dx + dy * dy);
            float wt = __expf(-(dc2 * inv_2sc2 + ds2 * inv_2ss2));
            w_sum += wt;
            u_sum += wt * uu;
            v_sum += wt * vv;
        }
    }

    float uf = u_sum / fmaxf(w_sum, 1e-6f);
    float vf = v_sum / fmaxf(w_sum, 1e-6f);

    // Reconstruct using untouched original Y0 -> zero star softening
    uint8_t r8 = static_cast<uint8_t>(clampf(roundf(y0 + 1.402f * vf), 0.0f, 255.0f));
    uint8_t g8 = static_cast<uint8_t>(clampf(roundf(y0 - 0.344136f * uf - 0.714136f * vf), 0.0f, 255.0f));
    uint8_t b8 = static_cast<uint8_t>(clampf(roundf(y0 + 1.772f * uf), 0.0f, 255.0f));

    out_u8[c_idx + 0] = r8;
    out_u8[c_idx + 1] = g8;
    out_u8[c_idx + 2] = b8;

    if (update_trails && trails_u8 != nullptr) {
        if (r8 > trails_u8[c_idx + 0]) trails_u8[c_idx + 0] = r8;
        if (g8 > trails_u8[c_idx + 1]) trails_u8[c_idx + 1] = g8;
        if (b8 > trails_u8[c_idx + 2]) trails_u8[c_idx + 2] = b8;
    }
}

// ---------------------------------------------------------------------------
// Kernel 7: High-Quality GPU Area Downsample to 4K Output Buffer
// ---------------------------------------------------------------------------
__global__ void k_resize_area_rgb24(
    const uint8_t* __restrict__ src_u8,
    int src_h, int src_w,
    int dst_h, int dst_w,
    uint8_t* __restrict__ dst_u8
) {
    int dx = blockIdx.x * blockDim.x + threadIdx.x;
    int dy = blockIdx.y * blockDim.y + threadIdx.y;
    if (dx >= dst_w || dy >= dst_h) return;

    float sx0 = static_cast<float>(dx) * static_cast<float>(src_w) / static_cast<float>(dst_w);
    float sx1 = static_cast<float>(dx + 1) * static_cast<float>(src_w) / static_cast<float>(dst_w);
    float sy0 = static_cast<float>(dy) * static_cast<float>(src_h) / static_cast<float>(dst_h);
    float sy1 = static_cast<float>(dy + 1) * static_cast<float>(src_h) / static_cast<float>(dst_h);

    int ix0 = clampi(static_cast<int>(floorf(sx0)), 0, src_w - 1);
    int ix1 = clampi(static_cast<int>(ceilf(sx1)), ix0 + 1, src_w);
    int iy0 = clampi(static_cast<int>(floorf(sy0)), 0, src_h - 1);
    int iy1 = clampi(static_cast<int>(ceilf(sy1)), iy0 + 1, src_h);

    float rs = 0.0f, gs = 0.0f, bs = 0.0f, wsum = 0.0f;
    for (int sy = iy0; sy < iy1; ++sy) {
        float wy = fminf(sy1, static_cast<float>(sy + 1)) - fmaxf(sy0, static_cast<float>(sy));
        if (wy <= 0.0f) continue;
        for (int sx = ix0; sx < ix1; ++sx) {
            float wx = fminf(sx1, static_cast<float>(sx + 1)) - fmaxf(sx0, static_cast<float>(sx));
            if (wx <= 0.0f) continue;
            float wt = wx * wy;
            size_t s_idx = (static_cast<size_t>(sy) * src_w + sx) * 3;
            rs += wt * src_u8[s_idx + 0];
            gs += wt * src_u8[s_idx + 1];
            bs += wt * src_u8[s_idx + 2];
            wsum += wt;
        }
    }
    float inv = 1.0f / fmaxf(wsum, 1e-6f);
    size_t d_idx = (static_cast<size_t>(dy) * dst_w + dx) * 3;
    dst_u8[d_idx + 0] = static_cast<uint8_t>(clampf(roundf(rs * inv), 0.0f, 255.0f));
    dst_u8[d_idx + 1] = static_cast<uint8_t>(clampf(roundf(gs * inv), 0.0f, 255.0f));
    dst_u8[d_idx + 2] = static_cast<uint8_t>(clampf(roundf(bs * inv), 0.0f, 255.0f));
}

} // namespace

extern "C" {

int pc_cuda_init(char* name_buf, int name_len, size_t* free_vram, size_t* total_vram) {
    ScopedLock lk(g_cuda_mtx);
    int dev_count = 0;
    if (cudaGetDeviceCount(&dev_count) != cudaSuccess || dev_count <= 0) {
        return 0;
    }
    if (cudaSetDevice(0) != cudaSuccess) {
        return 0;
    }
    cudaDeviceProp prop{};
    if (cudaGetDeviceProperties(&prop, 0) != cudaSuccess) {
        return 0;
    }
    if (name_buf && name_len > 0) {
        std::snprintf(name_buf, static_cast<size_t>(name_len), "%s", prop.name);
    }
    size_t free_b = 0, tot_b = 0;
    if (cudaMemGetInfo(&free_b, &tot_b) == cudaSuccess) {
        if (free_vram) *free_vram = free_b;
        if (total_vram) *total_vram = tot_b;
    }
    g_initialized = true;
    return 1;
}

int pc_cuda_mem_info(size_t* free_vram, size_t* total_vram) {
    ScopedLock lk(g_cuda_mtx);
    size_t free_b = 0, tot_b = 0;
    if (cudaMemGetInfo(&free_b, &tot_b) != cudaSuccess) return 0;
    if (free_vram) *free_vram = free_b;
    if (total_vram) *total_vram = tot_b;
    return 1;
}

int pc_cuda_set_master_dark(const float* dark_hw, int h, int w) {
    ScopedLock lk(g_cuda_mtx);
    if (!dark_hw || h <= 0 || w <= 0) {
        g_has_dark = false;
        g_dark_h = 0;
        g_dark_w = 0;
        return 1;
    }
    size_t bytes = static_cast<size_t>(h) * w * sizeof(float);
    if (!ensure_buf(&d_master_dark, &d_master_dark_bytes, bytes)) return 0;
    if (cudaMemcpy(d_master_dark, dark_hw, bytes, cudaMemcpyHostToDevice) != cudaSuccess) return 0;
    g_dark_h = h;
    g_dark_w = w;
    g_has_dark = true;
    return 1;
}

int pc_cuda_calibrate_bayer(
    const uint16_t* raw_u16,
    int h, int w, int cfa_code,
    const float* bl4, float white_level,
    const float* lsm_gains, int lsm_w, int lsm_h,
    float sigma_thresh,
    float* out_rgb_f32
) {
    ScopedLock lk(g_cuda_mtx);
    if (!raw_u16 || !out_rgb_f32 || h <= 0 || w <= 0) return 0;

    size_t px = static_cast<size_t>(h) * w;
    if (!ensure_buf(&d_raw_u16, &d_raw_u16_bytes, px * sizeof(uint16_t))) return 0;
    if (!ensure_buf(&d_bayer_a, &d_bayer_a_bytes, px * sizeof(float))) return 0;
    if (!ensure_buf(&d_bayer_b, &d_bayer_b_bytes, px * sizeof(float))) return 0;
    if (!ensure_buf(&d_rgb_f32, &d_rgb_f32_bytes, px * 3 * sizeof(float))) return 0;

    if (cudaMemcpy(d_raw_u16, raw_u16, px * sizeof(uint16_t), cudaMemcpyHostToDevice) != cudaSuccess) return 0;

    float b0 = bl4 ? bl4[0] : 64.0f;
    float b1 = bl4 ? bl4[1] : 64.0f;
    float b2 = bl4 ? bl4[2] : 64.0f;
    float b3 = bl4 ? bl4[3] : 64.0f;
    float inv0 = 1.0f / fmaxf(1.0f, white_level - b0);
    float inv1 = 1.0f / fmaxf(1.0f, white_level - b1);
    float inv2 = 1.0f / fmaxf(1.0f, white_level - b2);
    float inv3 = 1.0f / fmaxf(1.0f, white_level - b3);

    int has_dark = (g_has_dark && g_dark_h == h && g_dark_w == w) ? 1 : 0;
    dim3 blk(16, 16);
    dim3 grd((w + blk.x - 1) / blk.x, (h + blk.y - 1) / blk.y);

    k_bayer_bl_dark<<<grd, blk>>>(
        d_raw_u16, d_master_dark, has_dark, h, w,
        b0, b1, b2, b3, inv0, inv1, inv2, inv3, d_bayer_a
    );

    int has_lsm = 0;
    float center_g = 1.0f;
    if (lsm_gains && lsm_w > 1 && lsm_h > 1) {
        size_t lbytes = static_cast<size_t>(lsm_w) * lsm_h * 4 * sizeof(float);
        if (ensure_buf(&d_lsm_gains, &d_lsm_bytes, lbytes)) {
            if (cudaMemcpy(d_lsm_gains, lsm_gains, lbytes, cudaMemcpyHostToDevice) == cudaSuccess) {
                size_t mid_idx = (static_cast<size_t>(lsm_h / 2) * lsm_w + (lsm_w / 2)) * 4;
                center_g = fmaxf(1e-3f, 0.5f * (lsm_gains[mid_idx + 1] + lsm_gains[mid_idx + 2]));
                has_lsm = 1;
            }
        }
    }

    k_bayer_hotpixel_lsm<<<grd, blk>>>(
        d_bayer_a, d_lsm_gains, has_lsm, lsm_w, lsm_h, center_g,
        h, w, cfa_code, sigma_thresh, d_bayer_b
    );

    k_bayer_demosaic_ea_f32<<<grd, blk>>>(d_bayer_b, h, w, cfa_code, d_rgb_f32);

    if (cudaMemcpy(out_rgb_f32, d_rgb_f32, px * 3 * sizeof(float), cudaMemcpyDeviceToHost) != cudaSuccess) {
        return 0;
    }
    return 1;
}

int pc_cuda_winsorized_stack_strip(
    const uint16_t* strip_fp16,
    const uint8_t* mask_u8,
    int n_frames, int strip_h, int w,
    const float* weights,
    const float* scales3,
    const float* offsets3,
    float kappa,
    float* out_rgb_f32,
    int32_t* out_cov_i32
) {
    ScopedLock lk(g_cuda_mtx);
    if (!strip_fp16 || !mask_u8 || !weights || !scales3 || !offsets3 || !out_rgb_f32 || !out_cov_i32) {
        return 0;
    }
    if (n_frames <= 0 || n_frames > MAX_STACK_FRAMES || strip_h <= 0 || w <= 0) {
        return 0;
    }

    size_t pix = static_cast<size_t>(strip_h) * w;
    size_t s_bytes = static_cast<size_t>(n_frames) * pix * 3 * sizeof(uint16_t);
    size_t m_bytes = static_cast<size_t>(n_frames) * pix * sizeof(uint8_t);
    size_t w_bytes = static_cast<size_t>(n_frames) * sizeof(float);
    size_t p3_bytes = static_cast<size_t>(n_frames) * 3 * sizeof(float);
    size_t out_bytes = pix * 3 * sizeof(float);
    size_t cov_bytes = pix * sizeof(int32_t);

    if (!ensure_buf(&d_strip_fp16, &d_strip_fp16_bytes, s_bytes)) return 0;
    if (!ensure_buf(&d_mask_u8, &d_mask_u8_bytes, m_bytes)) return 0;
    if (!ensure_buf(&d_stack_weights, &d_stack_weights_bytes, w_bytes)) return 0;
    if (!ensure_buf(&d_stack_scales, &d_stack_scales_bytes, p3_bytes)) return 0;
    if (!ensure_buf(&d_stack_offsets, &d_stack_offsets_bytes, p3_bytes)) return 0;
    if (!ensure_buf(&d_strip_out_f32, &d_strip_out_f32_bytes, out_bytes)) return 0;
    if (!ensure_buf(&d_cov_i32, &d_cov_i32_bytes, cov_bytes)) return 0;

    if (cudaMemcpy(d_strip_fp16, strip_fp16, s_bytes, cudaMemcpyHostToDevice) != cudaSuccess) return 0;
    if (cudaMemcpy(d_mask_u8, mask_u8, m_bytes, cudaMemcpyHostToDevice) != cudaSuccess) return 0;
    if (cudaMemcpy(d_stack_weights, weights, w_bytes, cudaMemcpyHostToDevice) != cudaSuccess) return 0;
    if (cudaMemcpy(d_stack_scales, scales3, p3_bytes, cudaMemcpyHostToDevice) != cudaSuccess) return 0;
    if (cudaMemcpy(d_stack_offsets, offsets3, p3_bytes, cudaMemcpyHostToDevice) != cudaSuccess) return 0;

    dim3 blk(16, 8);
    dim3 grd((w + blk.x - 1) / blk.x, (strip_h + blk.y - 1) / blk.y);
    k_winsorized_stack_strip<<<grd, blk>>>(
        d_strip_fp16, d_mask_u8, n_frames, strip_h, w,
        d_stack_weights, d_stack_scales, d_stack_offsets, kappa,
        d_strip_out_f32, d_cov_i32
    );

    if (cudaMemcpy(out_rgb_f32, d_strip_out_f32, out_bytes, cudaMemcpyDeviceToHost) != cudaSuccess) return 0;
    if (cudaMemcpy(out_cov_i32, d_cov_i32, cov_bytes, cudaMemcpyDeviceToHost) != cudaSuccess) return 0;
    return 1;
}

int pc_cuda_reset_trails() {
    ScopedLock lk(g_cuda_mtx);
    if (d_trails_u8 && d_trails_u8_bytes > 0) {
        cudaMemset(d_trails_u8, 0, d_trails_u8_bytes);
    }
    g_trails_h = 0;
    g_trails_w = 0;
    return 1;
}

int pc_cuda_postprocess_timelapse(
    const float* tl_lin_f32,
    const float* bg_coarse_f32,
    int bg_h, int bg_w,
    int h, int w,
    int dst_h, int dst_w,
    float ng_r, float ng_g, float ng_b,
    const float* ccm9, int use_ccm,
    float sky_r, float sky_g, float sky_b,
    float wb_r, float wb_b,
    float y_med, float y_sig,
    float black_pt, float beta, float white_pt,
    int update_trails,
    uint8_t* out_4k_rgb24
) {
    ScopedLock lk(g_cuda_mtx);
    if (!tl_lin_f32 || !bg_coarse_f32 || !out_4k_rgb24 || h <= 0 || w <= 0 || dst_h <= 0 || dst_w <= 0) {
        return 0;
    }

    size_t px = static_cast<size_t>(h) * w;
    size_t f32_bytes = px * 3 * sizeof(float);
    size_t bg_bytes = static_cast<size_t>(bg_h) * bg_w * 3 * sizeof(float);
    size_t u8_bytes = px * 3 * sizeof(uint8_t);
    size_t dst_bytes = static_cast<size_t>(dst_h) * dst_w * 3 * sizeof(uint8_t);

    if (!ensure_buf(&d_rgb_f32, &d_rgb_f32_bytes, f32_bytes)) return 0;
    if (!ensure_buf(&d_bg_coarse, &d_bg_coarse_bytes, bg_bytes)) return 0;
    if (!ensure_buf(&d_u8_a, &d_u8_a_bytes, u8_bytes)) return 0;
    if (!ensure_buf(&d_u8_b, &d_u8_b_bytes, u8_bytes)) return 0;
    if (!ensure_buf(&d_out_4k_u8, &d_out_4k_u8_bytes, dst_bytes)) return 0;

    // Upload CCM via reusable d_lsm_gains buffer (>= 36 bytes)
    if (use_ccm && ccm9) {
        if (!ensure_buf(&d_lsm_gains, &d_lsm_bytes, 9 * sizeof(float))) return 0;
        if (cudaMemcpy(d_lsm_gains, ccm9, 9 * sizeof(float), cudaMemcpyHostToDevice) != cudaSuccess) return 0;
    }

    if (update_trails) {
        if (!ensure_buf(&d_trails_u8, &d_trails_u8_bytes, u8_bytes)) return 0;
        if (g_trails_h != h || g_trails_w != w) {
            cudaMemset(d_trails_u8, 0, u8_bytes);
            g_trails_h = h;
            g_trails_w = w;
        }
    }

    if (cudaMemcpy(d_rgb_f32, tl_lin_f32, f32_bytes, cudaMemcpyHostToDevice) != cudaSuccess) return 0;
    if (cudaMemcpy(d_bg_coarse, bg_coarse_f32, bg_bytes, cudaMemcpyHostToDevice) != cudaSuccess) return 0;

    float inv_denom = 1.0f / fmaxf(1e-6f, asinhf(beta * white_pt));
    dim3 blk(16, 16);
    dim3 grd((w + blk.x - 1) / blk.x, (h + blk.y - 1) / blk.y);

    k_tl_postprocess_f32_to_u8<<<grd, blk>>>(
        d_rgb_f32, d_bg_coarse, bg_h, bg_w, h, w,
        ng_r, ng_g, ng_b, d_lsm_gains, use_ccm,
        sky_r, sky_g, sky_b, wb_r, wb_b, y_med, y_sig,
        black_pt, beta, white_pt, inv_denom, d_u8_a
    );

    k_tl_chroma_bilateral_trails<<<grd, blk>>>(
        d_u8_a, h, w, update_trails, d_u8_b, d_trails_u8
    );

    dim3 grd_4k((dst_w + blk.x - 1) / blk.x, (dst_h + blk.y - 1) / blk.y);
    k_resize_area_rgb24<<<grd_4k, blk>>>(d_u8_b, h, w, dst_h, dst_w, d_out_4k_u8);

    if (cudaMemcpy(out_4k_rgb24, d_out_4k_u8, dst_bytes, cudaMemcpyDeviceToHost) != cudaSuccess) {
        return 0;
    }
    return 1;
}

int pc_cuda_get_trails(uint8_t* out_rgb24_full, int h, int w) {
    ScopedLock lk(g_cuda_mtx);
    if (!out_rgb24_full || !d_trails_u8 || g_trails_h != h || g_trails_w != w) return 0;
    size_t bytes = static_cast<size_t>(h) * w * 3 * sizeof(uint8_t);
    return (cudaMemcpy(out_rgb24_full, d_trails_u8, bytes, cudaMemcpyDeviceToHost) == cudaSuccess) ? 1 : 0;
}

} // extern "C"
