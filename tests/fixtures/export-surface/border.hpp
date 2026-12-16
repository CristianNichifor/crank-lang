#pragma once
#if !defined(__cplusplus) || __cplusplus < 202302L
#error "module.hpp needs C++23: compile with -std=c++23 or newer"
#endif
#include <cstddef>
#include <cstdint>
#include <expected>
#include <span>
#include "module.h"

namespace lib {
// lib.crk:1
#ifndef __wasm__
static_assert(sizeof(::Point) == 16);
static_assert(alignof(::Point) == 8);
static_assert(offsetof(::Point, x) == 0);
static_assert(offsetof(::Point, y) == 8);
#endif
// lib.crk:3
[[nodiscard]] inline ::Point flip(::Point p) {
    return ::flip(p);
}
// lib.crk:5
inline void scale(std::span<::Point> points, double int_) {
    ::scale(points.data(), points.size(), int_);
}
// lib.crk:9
[[nodiscard]] inline int16_t small(int8_t a, uint16_t b, bool c, size_t d, int16_t e) {
    return ::small(a, b, c, d, e);
}
// lib.crk:14
[[nodiscard]] inline int64_t total(std::span<const int16_t> values, std::span<const size_t> other) {
    return ::total(values.data(), values.size(), other.data(), other.size());
}
// lib.crk:21
inline void clear(std::span<uint8_t> data) {
    ::clear(data.data(), data.size());
}
// lib.crk:23
[[nodiscard]] inline bool is_even(uint8_t n) {
    return ::is_even(n);
}
}
