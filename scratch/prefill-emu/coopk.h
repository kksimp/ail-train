#include <metal_stdlib>
using namespace metal;
kernel void t(device const float *x [[buffer(0)]], device float *out [[buffer(1)]], constant int &s [[buffer(2)]], uint tid [[thread_index_in_threadgroup]]) {
    threadgroup half a[16 * 40];
    threadgroup half b[16 * 40];
    threadgroup float c[16 * 40];
    for (int e = int(tid); e < 16 * 40; e += 32) { a[e] = half(x[e]); b[e] = half(x[640 + e]); c[e] = x[1280 + e]; }
    threadgroup_barrier(mem_flags::mem_threadgroup);
    coop_half16x16_a ma;
    coop_half16x16_b mb;
    coop_float16x16_acc acc = coop_float16x16_acc(0.5f);
#if LC >= 0
    coop_load(acc, c + OC, SC, LC);
#endif
    coop_load(ma, a + OA, SA, LA);
    coop_load(mb, b + OB, SB, LB);
    coop_multiply_accumulate(acc, ma, mb, acc);
    threadgroup_barrier(mem_flags::mem_threadgroup);
    coop_store(acc, c + OD, SD, LD);
    threadgroup_barrier(mem_flags::mem_threadgroup);
    for (int e = int(tid); e < 16 * 40; e += 32) out[e] = c[e];
}
