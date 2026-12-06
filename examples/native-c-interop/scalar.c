#include <stdint.h>

/* Saturate so every pair of int32_t arguments has defined behavior. */
int32_t example_add(int32_t a, int32_t b) {
    int64_t sum = (int64_t)a + (int64_t)b;
    if (sum > INT32_MAX) return INT32_MAX;
    if (sum < INT32_MIN) return INT32_MIN;
    return (int32_t)sum;
}
